"""Noticing a Slack connection that won't hold, and restarting."""
import base64
import hashlib
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from slack_sdk import WebClient
from slack_sdk.socket_mode.builtin import SocketModeClient

from memebank.connection import ConnectionWatch, log_connection_details, restart_when_stuck


class FakeClient:
    def __init__(self):
        self.session = None

    def session_id(self):
        return self.session

    def is_connected(self):
        return self.session is not None


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def rig():
    client, clock = FakeClient(), Clock()
    watch = ConnectionWatch(client, clock)

    def see(*sessions):  # one check every 10 s, finding each of these sessions (None: not connected)
        for session in sessions:
            clock.now += 10
            client.session = session
            watch.check()
    return watch, see


def test_a_connection_counts_once_it_has_held_between_checks(rig):
    watch, see = rig
    assert not watch.connected()
    see("a")
    assert not watch.connected()
    see("a")
    assert watch.connected() and watch.offline_seconds() == 0


def test_catching_a_doomed_connection_in_its_moment_of_life_is_not_connected(rig):
    # 2026-12-19: the hourly heartbeat happened to look during that moment, and the gone-quiet alert called it fixed
    watch, see = rig
    see("a", "a", *[f"doomed-{n}" for n in range(30)])
    assert not watch.connected()
    assert watch.offline_seconds() == 300


def test_an_ordinary_reconnect_stays_connected(rig):
    watch, see = rig
    see("a", "a", None, None, "b")
    assert watch.connected()
    see("b")
    assert watch.offline_seconds() == 0


def slack_server(drop: bool):
    """Stands in for Slack: hands out a WebSocket and says hello, then pings and hangs up (drop) or answers pings."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):  # apps.connections.open
            body = json.dumps({"ok": True, "url": f"ws://127.0.0.1:{self.server.server_port}/socket"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
            self.end_headers()
            self.close_connection = True
            self.frame(0x1, b'{"type": "hello", "num_connections": 1}')
            if drop:
                return  # the client's first ping is still unread, so this resets the connection
            while head := self.rfile.read(2):  # client frames are masked, and its pings are short
                mask = self.rfile.read(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(head[1] & 0x7F)))
                if head[0] & 0x0F == 0x9:
                    self.frame(0xA, data)

        def frame(self, opcode: int, data: bytes):
            self.wfile.write(bytes([0x80 | opcode, len(data)]) + data)
            self.wfile.flush()

        def handle(self):
            try:
                super().handle()
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run_against(server, seconds: float, after: float):
    """The real Slack client and the real watch, sped up. Returns whether it ended up connected, and any exit codes."""
    client = SocketModeClient(app_token="xapp-test", ping_interval=0.1, logger=logging.getLogger("test.socket"),
                              web_client=WebClient(base_url=f"http://127.0.0.1:{server.server_port}/api/"))
    log_connection_details(client)
    watch, exits = ConnectionWatch(client), []
    thread = threading.Thread(target=restart_when_stuck, args=(watch, 0.5, after, exits.append), daemon=True)
    try:
        client.connect()
        thread.start()
        thread.join(seconds)
        return watch.connected(), list(exits)
    finally:
        client.close()
        server.shutdown()
        thread.join(after + 5)  # offline now, so it gives up by itself rather than running on into other tests
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def keep_logging_open(monkeypatch):
    monkeypatch.setattr(logging, "shutdown", lambda: None)


def test_restarts_when_slack_drops_every_connection(caplog):
    caplog.set_level(logging.INFO, logger="memebank.connection")
    connected, exits = run_against(slack_server(drop=True), seconds=20, after=2)
    assert exits == [1]
    assert not connected
    assert "No Slack connection has held" in caplog.text


def test_leaves_a_good_connection_alone(caplog):
    caplog.set_level(logging.INFO, logger="memebank.connection")
    connected, exits = run_against(slack_server(drop=False), seconds=4, after=2)
    assert exits == []
    assert connected
    assert caplog.text.count("Slack said hello: num_connections=1") == 1


def test_a_failing_check_does_not_stop_the_watch():
    class Broken(FakeClient):
        def is_connected(self):
            raise RuntimeError("surprise")
    exits = []
    restart_when_stuck(ConnectionWatch(Broken()), every=0.01, after=0.05, exit_process=exits.append)
    assert exits == [1]


def test_logs_why_slack_disconnected(caplog):
    class Client:
        on_message_listeners, on_error_listeners, on_close_listeners = [], [], []
    caplog.set_level(logging.INFO, logger="memebank.connection")
    log_connection_details(Client)
    say = Client.on_message_listeners[0]
    say('{"type": "disconnect", "reason": "too_many_websockets"}')
    for other in ["not json", "[]", '{"type": "events_api", "payload": {"text": "private"}}']:
        say(other)
    Client.on_close_listeners[0](1000, "bye")

    def pong():
        raise BrokenPipeError(32, "Broken pipe")
    try:
        pong()
    except OSError as e:
        Client.on_error_listeners[0](e)
    assert [r.getMessage().split(",")[0] for r in caplog.records] == [
        "Slack asked to disconnect: reason=too_many_websockets", "Slack closed the connection: code=1000",
        "Slack connection broke: BrokenPipeError: [Errno 32] Broken pipe (in test_logs_why_slack_disconnected > pong)"]
