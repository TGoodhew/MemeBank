"""Keeping the Slack connection honest: notice when it won't hold, say why, and start over when it stays down."""
import json
import logging
import os
import time
import traceback

log = logging.getLogger(__name__)

# Must be far longer than a connection that Slack drops at once (about 0.1 s) and far shorter than a good one (hours)
CHECK_SECONDS = 10
# An ordinary drop is noticed and replaced within a minute, so this leaves those alone
RESTART_AFTER_SECONDS = 300


class ConnectionWatch:
    """Whether the bot is really connected, not just connected at this instant.

    In December 2026 the Slack client got stuck for days: it connected, was dropped within 0.1 s and tried again 10 s
    later. `client.is_connected()` is True for that 0.1 s, so an hourly look at it can say all is well. Here a
    connection counts only once the same session is still up at the next check.
    """

    def __init__(self, client, clock=time.monotonic):
        self._client, self._clock = client, clock
        self._session = None
        self._has_held = False
        self._last_held = clock()  # nothing has held yet: this starts the countdown to a restart

    def check(self) -> None:
        session = self._client.session_id() if self._client.is_connected() else None
        if session is not None and session == self._session:
            self._has_held, self._last_held = True, self._clock()
        self._session = session

    def offline_seconds(self) -> float:
        """How long since a connection was last seen holding (since the start, if none has)."""
        return self._clock() - self._last_held

    def connected(self) -> bool:
        """True through the short gap of an ordinary reconnect, so one can't make an hourly heartbeat look bad."""
        return self._has_held and self.offline_seconds() < 60


def restart_when_stuck(watch: ConnectionWatch, every: float = CHECK_SECONDS, after: float = RESTART_AFTER_SECONDS,
                       exit_process=os._exit) -> None:
    """Check the connection for good; end the process if it stays down, so Container Apps starts a fresh one.

    A fresh copy connected straight away while the stuck one, with the same code and token, kept failing. os._exit,
    because sys.exit in a thread ends only that thread. If restarting doesn't help, the crash loop alert fires.
    """
    while True:
        time.sleep(every)
        try:
            watch.check()
        except Exception:  # noqa: BLE001 - this thread must outlive any surprise in the client
            log.exception("Couldn't check the Slack connection")
        if watch.offline_seconds() >= after:
            log.warning("No Slack connection has held for %d seconds: restarting", watch.offline_seconds())
            logging.shutdown()
            exit_process(1)
            return


def log_connection_details(client) -> None:
    """Log what Slack says about each connection, and where one broke. The client keeps both to itself."""

    def on_message(raw: str) -> None:
        try:
            message = json.loads(raw)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        if message.get("type") == "hello":
            log.info("Slack said hello: num_connections=%s, debug_info=%s",
                     message.get("num_connections"), message.get("debug_info"))
        elif message.get("type") == "disconnect":
            log.info("Slack asked to disconnect: reason=%s, debug_info=%s",
                     message.get("reason"), message.get("debug_info"))

    def on_error(error: Exception) -> None:
        # e.g. "run_until_completion > pong > send": broke answering Slack's ping, rather than reading
        where = " > ".join(frame.name for frame in traceback.extract_tb(error.__traceback__))
        log.info("Slack connection broke: %s: %s (in %s)", type(error).__name__, error, where or "unknown")

    def on_close(code: int, reason: str | None = None) -> None:
        log.info("Slack closed the connection: code=%s, reason=%s", code, reason)

    client.on_message_listeners.append(on_message)
    client.on_error_listeners.append(on_error)
    client.on_close_listeners.append(on_close)
