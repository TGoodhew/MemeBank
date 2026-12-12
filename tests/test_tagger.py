"""ClaudeTagger's requests and answers, against a fake Anthropic client (no network)."""
import json
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from memebank.tagger import (CHAT_SCHEMA, CHAT_SYSTEM, FALLBACK_BETA, INTERPRET_SCHEMA, LOOK_TOOL, MAX_LOOKS, PICK_SCHEMA,
                             TAG_SCHEMA, ClaudeTagger, TaggerError)


class FakeAnthropic:
    def __init__(self, answer=None, stop_reason="end_turn", error=None):
        self.requests = []
        self.answer, self.stop_reason, self.error = answer, stop_reason, error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.requests.append(kw)
        if self.error:
            raise self.error
        content = [SimpleNamespace(type="thinking", thinking="")]  # thinking comes first, with its text omitted
        if self.answer is not None:
            content.append(SimpleNamespace(type="text", text=json.dumps(self.answer)))
        return SimpleNamespace(stop_reason=self.stop_reason, stop_details=None, content=content)


TAGS = {"title": "Fidel island socialism", "description": "Castro with a cigar.", "text_in_image": "HAD HIS OWN ISLAND",
        "tags": ["Cuba", "#socialism", "cuba", "fidel  castro"]}


def tagger(client, model="claude-sonnet-5-5"):
    return ClaudeTagger("sk-ant-test", tag_model=model, search_model=model, client=client)


def test_tag_asks_for_json_not_a_forced_tool_call():
    client = FakeAnthropic(TAGS)
    t = tagger(client).tag(b"png-bytes", "image/png", caption="a meme for the meme bank")
    req = client.requests[0]
    assert "tool_choice" not in req and "tools" not in req
    assert req["output_config"] == {"format": {"type": "json_schema", "schema": TAG_SCHEMA}}
    assert req["messages"][0]["content"][0]["type"] == "image"
    assert "meme for the meme bank" in req["messages"][0]["content"][1]["text"]
    assert (t.title, t.text_in_image) == ("Fidel island socialism", "HAD HIS OWN ISLAND")
    assert t.tags == ["cuba", "socialism", "fidel castro"]  # cleaned: lower-cased, no '#', deduped


def test_refusal_fallback_only_on_models_that_have_it():
    sonnet, haiku = FakeAnthropic(TAGS), FakeAnthropic(TAGS)
    tagger(sonnet).tag(b"x", "image/png")
    tagger(haiku, "claude-haiku-5-5").tag(b"x", "image/png")
    assert sonnet.requests[0]["fallbacks"] == "default" and sonnet.requests[0]["betas"] == [FALLBACK_BETA]
    assert "fallbacks" not in haiku.requests[0] and "betas" not in haiku.requests[0]


def test_pick_returns_numbers_best_first_at_most_five():
    client = FakeAnthropic({"numbers": [7, 3, 9, 1, 2, 8]})
    assert tagger(client).pick("the france one", ["#7 ...", "#3 ..."]) == [7, 3, 9, 1, 2]
    req = client.requests[0]
    assert req["output_config"]["format"]["schema"] == PICK_SCHEMA and "the france one" in req["messages"][0]["content"]


@pytest.mark.parametrize("client,says", [
    (FakeAnthropic(None, stop_reason="refusal"), "declined"),
    (FakeAnthropic(None, stop_reason="max_tokens"), "cut off"),
    (FakeAnthropic(None), "wasn't readable"),
    (FakeAnthropic(error=anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))),
     "couldn't be reached"),
])
def test_failures_become_short_messages_for_the_channel(client, says):
    with pytest.raises(TaggerError, match=says) as e:
        tagger(client).tag(b"x", "image/png")
    assert "invalid_request_error" not in str(e.value) and "{" not in str(e.value)


def test_interpret_asks_the_search_model_and_tidies_the_answer():
    client = FakeAnthropic({"command": "tag", "number": 0, "tags": ["#tooReal", "Too Real"], "query": "", "sure": True})
    t = ClaudeTagger("sk-ant-test", tag_model="claude-haiku-5-5", search_model="claude-sonnet-5-5", client=client)
    meant = t.interpret("chuck #tooReal on this one")
    req = client.requests[0]
    assert req["model"] == "claude-sonnet-5-5"
    assert req["output_config"] == {"format": {"type": "json_schema", "schema": INTERPRET_SCHEMA}}
    assert "<message>\nchuck #tooReal on this one\n</message>" in req["messages"][0]["content"]
    assert meant == {"command": "tag", "number": None, "tags": ["tooreal", "too real"], "query": "", "sure": True}


def test_interpret_treats_an_unknown_command_as_a_search():
    client = FakeAnthropic({"command": "launch", "number": 3, "tags": [], "query": "x", "sure": True})
    assert tagger(client).interpret("launch it")["command"] == "search"



def test_a_message_too_long_to_send_whole_is_a_search_without_asking():
    client = FakeAnthropic({"command": "tag", "number": None, "tags": ["x"], "query": "", "sure": True})
    long = "chuck too real on " + "the one with the cat and the ladder, " * 40 + "#12"
    assert len(long) > 1000
    assert tagger(client).interpret(long)["command"] == "search" and client.requests == []


def test_converse_caches_the_catalogue_and_sends_the_conversation():
    client = FakeAnthropic({"reply": "  Here.  ", "show": [7, 7, 3, 1, 2, 4, 5, 6, 8]})
    t = ClaudeTagger("sk-ant-test", tag_model="claude-haiku-5-5", search_model="claude-sonnet-5-5", client=client)
    said = t.converse("<@UTONY>", "show us those", ["<@UPRAN>: taxes?", "Meme Bank (you): *#7: Tax*"],
                      ["#7 | Tax", "#3 | Gov"])
    req = client.requests[0]
    assert req["model"] == "claude-sonnet-5-5" and req["output_config"]["format"]["schema"] == CHAT_SCHEMA
    assert req["system"][0]["text"] == CHAT_SYSTEM and "cache_control" not in req["system"][0]
    assert req["system"][1] == {"type": "text", "text": "<catalogue>\n#7 | Tax\n#3 | Gov\n</catalogue>",
                                "cache_control": {"type": "ephemeral"}}
    content = req["messages"][0]["content"]
    assert "<conversation>\n<@UPRAN>: taxes?\nMeme Bank (you): *#7: Tax*\n</conversation>" in content
    assert "<@UTONY> says to you:\n<message>\nshow us those\n</message>" in content
    assert said == {"reply": "Here.", "show": [7, 3, 1, 2, 4, 5]}  # deduped, at most six


def test_converse_with_no_conversation_says_so():
    client = FakeAnthropic({"reply": "", "show": []})
    tagger(client).converse("Someone", "hi", [], ["#1 | x"])
    assert "(nothing recent)" in client.requests[0]["messages"][0]["content"]


class LookingAnthropic(FakeAnthropic):
    """Claude asks to look at some memes (once per entry in looks), then answers."""

    def __init__(self, looks, answer):
        super().__init__(answer)
        self.looks = list(looks)

    def create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})  # as it was when sent
        if self.looks:
            numbers = self.looks.pop(0)
            call = SimpleNamespace(type="tool_use", id=f"toolu_{len(self.requests)}", name="look_at_memes",
                                   input={"numbers": numbers})
            return SimpleNamespace(stop_reason="tool_use", stop_details=None,
                                   content=[SimpleNamespace(type="thinking", thinking=""), call])
        return SimpleNamespace(stop_reason="end_turn", stop_details=None,
                               content=[SimpleNamespace(type="text", text=json.dumps(self.answer))])


def pictures(numbers):
    return [(n, f"png-{n}".encode(), "image/png") for n in numbers if n < 50]


def test_claude_looks_at_the_pictures_before_answering():
    client = LookingAnthropic([[7, 3, 7]], {"reply": "Not that one; #3 is close.", "show": [3]})
    said = tagger(client).converse("<@UTONY>", "did we bank the tear gas one?", [], ["#7 | x", "#3 | y"],
                                   look=pictures)
    assert said == {"reply": "Not that one; #3 is close.", "show": [3]}
    first, second = client.requests
    assert first["tools"] == [LOOK_TOOL] and second["tools"] == [LOOK_TOOL]
    sent_back = second["messages"][1]
    assert sent_back["role"] == "assistant"
    assert [b.type for b in sent_back["content"]] == ["thinking", "tool_use"]  # whole: thinking kept
    result = second["messages"][2]["content"][0]
    assert result["tool_use_id"] == "toolu_1" and "is_error" not in result
    kinds = [(b["type"], b.get("text")) for b in result["content"]]
    assert kinds == [("text", "#7:"), ("image", None), ("text", "#3:"), ("image", None)]  # #7 once
    assert result["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "cG5nLTc="}


def test_without_a_way_to_look_there_is_no_tool():
    client = FakeAnthropic({"reply": "hi", "show": []})
    tagger(client).converse("Someone", "hi", [], ["#1 | x"])
    assert "tools" not in client.requests[0]


def test_numbers_not_in_the_bank_are_an_error_claude_can_fix():
    client = LookingAnthropic([[99]], {"reply": "", "show": []})
    tagger(client).converse("Someone", "the beret one", [], ["#1 | x"], look=pictures)
    result = client.requests[1]["messages"][2]["content"][0]
    assert result["is_error"] is True and result["content"][0]["text"] == "Not in the bank: #99"


def test_after_the_last_look_claude_has_to_answer():
    client = LookingAnthropic([[1]] * MAX_LOOKS, {"reply": "", "show": []})
    tagger(client).converse("Someone", "x", [], ["#1 | x"], look=pictures)
    assert ["tool_choice" in r for r in client.requests] == [False] * MAX_LOOKS + [True]
    final = client.requests[-1]
    assert final["tool_choice"] == {"type": "none"} and final["tools"] == [LOOK_TOOL]  # still listed: earlier turns used it
    last = final["messages"][-1]["content"][0]["content"][-1]
    assert last == {"type": "text", "text": "No more looks: answer now."}
    greedy = LookingAnthropic([[1]] * (MAX_LOOKS + 1), {"reply": "", "show": []})
    with pytest.raises(TaggerError, match="kept looking"):
        tagger(greedy).converse("Someone", "x", [], ["#1 | x"], look=pictures)


def test_asking_to_see_nothing_ends_the_looking():
    client = LookingAnthropic([[]], {"reply": "That's #76.", "show": [76]})
    said = tagger(client).converse("Someone", "the cowboy hat one", [], ["#76 | x"], look=pictures)
    assert said == {"reply": "That's #76.", "show": [76]}
    result = client.requests[1]["messages"][2]["content"][0]
    assert "is_error" not in result
    assert [b["text"] for b in result["content"]] == ["No numbers, so nothing to look at.", "No more looks: answer now."]
    assert client.requests[1]["tool_choice"] == {"type": "none"}


def test_pictures_that_wont_load_are_an_error_not_a_crash():
    def broken(numbers):
        raise OSError("blob storage down")

    client = LookingAnthropic([[1]], {"reply": "Can't see it right now.", "show": []})
    said = tagger(client).converse("Someone", "x", [], ["#1 | x"], look=broken)
    result = client.requests[1]["messages"][2]["content"][0]
    assert result["is_error"] is True and said["reply"] == "Can't see it right now."
