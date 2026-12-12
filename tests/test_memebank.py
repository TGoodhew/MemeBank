import io
import json
import random

import pytest
from PIL import Image, ImageDraw, ImageFont

from memebank import images
from memebank.core import MemeBank, images_in, same_text
from memebank.search import keyword_rank, search
from memebank.store import LocalStore
from memebank.tagger import Tags
from memebank.triggers import classify, parse_command, split_tags

BOT = "UBOT123"


# ---------------------------------------------------------------- helpers
def png(seed: int, size=(400, 300)) -> bytes:
    rnd = random.Random(seed)
    im = Image.new("RGB", (16, 12))
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(16 * 12)])
    im = im.resize(size, Image.NEAREST)
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def template_meme(caption: str, fmt="PNG") -> bytes:
    """One picture with different top text, like two memes made from the same template."""
    with Image.open(io.BytesIO(png(7, (800, 600)))) as im:
        im = im.convert("RGB")
    ImageDraw.Draw(im).text((40, 20), caption, fill="white", font=ImageFont.load_default(size=44),
                            stroke_width=3, stroke_fill="black")
    out = io.BytesIO()
    im.save(out, fmt)
    return out.getvalue()


class FakeTagger:
    def __init__(self, by_caption=None, picks=None, fail_pick=False):
        self.by_caption = by_caption or {}
        self.picks = picks
        self.fail_pick = fail_pick
        self.tag_calls = 0
        self.pick_calls = []
        self.interpret_calls = []
        self.meant = {}  # what interpret() says a loosely worded message means (None: Claude unreachable)

    def tag(self, image, media_type, caption=""):
        assert media_type in ("image/png", "image/jpeg") and len(image) < 5_000_000
        self.tag_calls += 1
        for key, tags in self.by_caption.items():
            if key in caption.lower():
                return tags
        return Tags("Generic meme", "A meme.", "", ["meme"])

    def interpret(self, message):
        self.interpret_calls.append(message)
        if self.meant is None:
            raise RuntimeError("API down")
        return {"command": "search", "number": None, "tags": [], "query": message, "sure": True, **self.meant}

    def pick(self, query, catalogue):
        self.pick_calls.append((query, catalogue))
        if self.fail_pick:
            raise RuntimeError("API down")
        return self.picks(query) if callable(self.picks) else (self.picks or [])


class FakeClient:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(**kw):
            self.calls.append((name, kw))
            if name == "chat_getPermalink":
                return {"permalink": f"https://x.slack.com/p{kw['message_ts']}"}
            return {"ok": True}
        return f

    def named(self, name):
        return [kw for n, kw in self.calls if n == name]


def slack_msg(ts, text, file_id=None, user="UTONY"):
    m = {"ts": ts, "text": text, "user": user}
    if file_id:
        m["files"] = [{"id": file_id, "mimetype": "image/png", "url_private_download": f"https://files/{file_id}",
                       "name": "image.png"}]
    return m


@pytest.fixture
def setup(tmp_path):
    blobs = {"F1": png(1), "F2": png(2), "F3": png(3), "F1RESIZED": png(1, (800, 600)),
             "T1": template_meme("SOCIALISM WORKS ON PAPER"), "T2": template_meme("WHEN THE BUILD PASSES"),
             "T1JPEG": template_meme("SOCIALISM WORKS ON PAPER", "JPEG")}
    tagger = FakeTagger(
        by_caption={
            "castro": Tags("Fidel island socialism", "Castro smoking a cigar.", "HAD HIS OWN ISLAND",
                           ["fidel castro", "cuba", "socialism", "cigar"]),
            "baguette": Tags("Baguette diplomacy", "A man in a beret with bread.", "",
                             ["paris", "beret", "baguette"]),
            "template one": Tags("Socialism on paper", "A template meme.", "SOCIALISM WORKS ON PAPER", ["socialism"]),
            "template two": Tags("Build passes", "A template meme.", "WHEN THE BUILD PASSES", ["software"]),
            "repost of one": Tags("Socialism on paper", "A template meme.", "Socialism works on paper!", ["socialism"]),
        },
    )
    store = LocalStore(str(tmp_path))
    bank = MemeBank(store, tagger, "xoxb-test", admin_user_ids=["UADMIN"],
                    fetch=lambda url, token: blobs[url.rsplit("/", 1)[1]])
    return bank, store, tagger, FakeClient()


# ---------------------------------------------------------------- triggers
@pytest.mark.parametrize("text,has_img,dm,expect", [
    ("A meme for the meme bank <@U6UTZEXAB|kevin>", True, False, ("bank", "")),
    ("Did I post this as a meme bank image <@U6UTZEXAB> because if I didn't I should have...", True, False, ("confirm", "")),
    ("A few issues away from a fully operational ~death star~ meme bank", True, False, ("confirm", "")),  # a screenshot
    ("This meme needs to be added again to the meme bank <@U6UTZEXAB|kevin>", True, False, ("bank", "")),
    ("Store this in the meme bank", True, False, ("bank", "")),
    ("add it to the memebank please", True, False, ("bank", "")),
    ("lol :bank:", True, False, ("bank", "")),
    ("meme bank deposit", True, False, ("bank", "")),
    ("put this one in the meme bank", True, False, ("bank", "")),
    ("Is this already in the meme bank?", True, False, ("confirm", "")),  # "in the meme bank" without a verb
    ("Did I post this to the meme bank?", True, False, ("confirm", "")),
    ("Please don't add this to the meme bank", True, False, ("confirm", "")),  # a refusal isn't a deposit
    ("This isn't for the meme bank", True, False, ("confirm", "")),
    ("Not for the meme bank. Just funny", True, False, ("confirm", "")),
    ("Don't laugh. A meme for the meme bank", True, False, ("bank", "")),  # the negation is in another sentence
    ("Did I add this to the meme bank?", True, False, ("confirm", "")),  # a question about an earlier deposit
    ("Has this been added to the meme bank?", True, False, ("confirm", "")),
    ("Please don’t add this to the meme bank", True, False, ("confirm", "")),  # curly apostrophe, as phones type it
    ("This isn’t for the meme bank", True, False, ("confirm", "")),
    ("A meme for the meme bank <https://x.com/a/status/1|x.com/a/status/1>", True, False, ("bank", "")),  # dots in a URL
    ("Has this been added to the meme bank <https://x.com/a/status/1|x.com/a/status/1> ?", True, False, ("confirm", "")),
    ("Has this been added to the meme bank https://x.com/a ?", True, False, ("confirm", "")),
    ("I added it, but not to the meme bank", True, False, ("confirm", "")),  # the negation is inside the phrase
    ("I didn't add this to the meme bank", True, False, ("confirm", "")),  # any n't contraction
    ("I wouldn't add this to the meme bank", True, False, ("confirm", "")),
    ("Did I add this to the meme bank", True, False, ("confirm", "")),  # a question without the ?
    ("Has this been added to the meme bank", True, False, ("confirm", "")),
    ("A meme for the meme bank, but don't bank it yet.", True, False, ("confirm", "")),  # negation after the phrase
    ("This is not\nfor the meme bank", True, False, ("confirm", "")),  # a line break doesn't end the sentence
    ("No caption needed :bank:", True, False, ("bank", "")),  # the emoji banks, whatever the words say
    ("Don't add that. Store this in the meme bank.", True, False, ("bank", "")),  # each sentence on its own
    ("Store this in the meme bank. Don't laugh.", True, False, ("bank", "")),
    ("A meme for the meme bank <@U6UTZEXAB|kevin>", False, False, None),  # link not unfurled yet: not a question
    ("This is why the meme bank is important", False, False, None),
    ("just a cat picture", True, False, None),
    ("Hey meme bank, could you find me the France meme?", False, False, ("ask", "could you find me the France meme?")),
    ("yo memebank what have you got on cats", False, False, ("ask", "what have you got on cats")),
    ("Meme bank: random", False, False, ("ask", "random")),
    ("meme bank is great", False, False, None),
    (f"<@{BOT}> find the socialism one", False, False, ("ask", "find the socialism one")),
    (f"<@{BOT}> here you go", True, False, ("bank", "")),
    (f"hey <@{BOT}> random", False, False, ("ask", "random")),  # the greeting is for the bot (#58)
    (f"<@{BOT}> hi, random", False, False, ("ask", "random")),
    (f"<@{BOT}> hey", False, False, ("ask", "")),
    (f"<@{BOT}> hi-fi memes", False, False, ("ask", "hi-fi memes")),  # a word, not a greeting
    (f"<@{BOT}> yo-yo memes", False, False, ("ask", "yo-yo memes")),
    ("find the castro one", False, True, ("ask", "find the castro one")),
    ("no words needed", True, True, ("bank", "")),
    # pasted from the bot's "Did you mean `hey meme bank, ...`?", code formatting and all
    ("`hey meme bank, tag this functionally useless`", False, False, ("ask", "tag this functionally useless")),
    ("```hey meme bank, random```", False, False, ("ask", "random")),
    (f"<@{BOT}> `tag this too real`", False, False, ("ask", "tag this too real")),
])
def test_classify(text, has_img, dm, expect):
    t = classify(text, has_img, BOT, is_dm=dm)
    assert (None if t is None else (t.kind, t.rest)) == expect


@pytest.mark.parametrize("rest,name,number,query", [
    ("", "help", None, ""),
    ("help", "help", None, ""),
    ("random", "random", None, ""),
    ("surprise me!", "random", None, ""),
    ("stats", "stats", None, ""),
    ("how many memes do you have?", "stats", None, ""),
    ("#12", "get", 12, ""),
    ("show me #7", "get", 7, ""),
    ("number 3", "get", 3, ""),
    ("forget #4", "forget", 4, ""),
    ("restore #4", "restore", 4, ""),
    ("undo forget 4", "restore", 4, ""),
    ("bring back meme #4", "restore", 4, ""),
    ("retag 9", "retag", 9, ""),
    ("tag #12 ilhan omar, squad", "tag", 12, "ilhan omar, squad"),
    ("add tags to #3: Cabin Trip", "tag", 3, "Cabin Trip"),
    ("tag meme 5 with kevin", "tag", 5, "kevin"),
    ("untag #12 squad", "untag", 12, "squad"),
    ("tag #12", "tag", 12, ""),  # not "tag #1 with 2"
    ("untag #12", "untag", 12, ""),
    ('Tag it "Trump screamer" and "Beanie Girl"', "tag", None, '"Trump screamer" and "Beanie Girl"'),
    ("tag this one with cabin trip", "tag", None, "cabin trip"),
    ("add tags: kevin", "tag", None, "kevin"),
    ("tag #12 without context", "tag", 12, "without context"),
    # "this"/"it" instead of a number: the meme the thread is about (#56)
    ("forget this", "forget", None, ""),
    ("delete that one", "forget", None, ""),
    ("forget it", "search", None, "forget it"),  # "never mind", not a removal
    ("delete it", "forget", None, ""),  # ...but these are
    ("remove it", "forget", None, ""),
    ("withdraw that one", "forget", None, ""),
    ("restore it", "restore", None, ""),
    ("bring back this one", "restore", None, ""),
    ("retag this", "retag", None, ""),
    ("redo it", "retag", None, ""),
    ("untag this cabin trip", "untag", None, "cabin trip"),
    ("untag it: squad", "untag", None, "squad"),
    ("untag cabin trip", "untag", None, "cabin trip"),
    ("untag italy", "untag", None, "italy"),  # not "untag it" + "aly"
    # natural tag wording and hashtags (#57)
    ("add a tag #tooReal", "tag", None, "#tooReal"),
    ("add the tag too real", "tag", None, "too real"),
    ("add tags cabin trip and team lunch", "tag", None, "cabin trip and team lunch"),
    ("tag this #tooReal #mondays", "tag", None, "#tooReal #mondays"),
    ("tag it as too real", "tag", None, "too real"),
    ('tag this one with "rock and roll"', "tag", None, '"rock and roll"'),
    ("tag #tooReal", "tag", None, "#tooReal"),
    ("tag #2020s", "tag", None, "#2020s"),  # a hashtag, not meme #2020
    ("tag #12-monkeys", "tag", None, "#12-monkeys"),  # ...and so is this, not meme #12 with "monkeys"
    ("untag #2020-s", "untag", None, "#2020-s"),
    ("add #tooReal", "tag", None, "#tooReal"),
    ("add #tooReal to #12", "tag", 12, "#tooReal"),
    ("add the tag too real to 12", "tag", 12, "too real"),
    ("add #tooReal to this one", "tag", None, "#tooReal"),
    ("tag #12 as #tooReal", "tag", 12, "#tooReal"),
    ("tag <#C0123456789|tooreal>", "tag", None, "#tooreal"),  # Slack made it a channel link
    ("#tooReal", "tag", None, "#tooReal"),
    ("remove the tag #tooReal", "untag", None, "#tooReal"),
    ("remove tag too real from #12", "untag", 12, "too real"),
    ("untag this #tooReal", "untag", None, "#tooReal"),
    ("drop the #tooReal tag", "untag", None, "#tooReal"),
    ("take #tooReal off", "untag", None, "#tooReal"),
    ("remove #tooReal from this", "untag", None, "#tooReal"),
    ("delete the cabin trip tag from meme 7", "untag", 7, "cabin trip"),
    # a meme named at the end wins, and the tag's own words stay whole (#64)
    ("add a tag 12 monkeys to #7", "tag", 7, "12 monkeys"),
    ("remove tag 12 monkeys from #7", "untag", 7, "12 monkeys"),
    ("remove the tag day off from #12", "untag", 12, "day off"),
    ("add the tag day off to #12", "tag", 12, "day off"),
    ("untag this laser tag", "untag", None, "laser tag"),
    ("untag tag team", "untag", None, "tag team"),
    ("take the tag cabin trip off", "untag", None, "cabin trip"),
    ("add tags to #3", "tag", 3, ""),
    # tags with the word "tag" in them, with the meme named at the end (#68)
    ("add tags tag team to #7", "tag", 7, "tag team"),
    ("add a tag tag team to #7", "tag", 7, "tag team"),
    ("untag tag team from #7", "untag", 7, "tag team"),
    ("remove the tag laser tag from #12", "untag", 12, "laser tag"),
    ("remove tag tag team from #7", "untag", 7, "tag team"),
    ("untag cabin trip from it", "untag", None, "cabin trip"),
    ("remove the tags from #12", "untag", 12, ""),  # no tag named: the bank asks which
    # "with"/"as" after the meme, like tagging does
    ("untag #14 with doh", "untag", 14, "doh"),
    ("untag this with doh", "untag", None, "doh"),
    ("untag it as doh", "untag", None, "doh"),
    ("untag #14 the tag doh", "untag", 14, "doh"),
    ("untag this, the tag doh", "untag", None, "doh"),
    ("untag #14: with doh", "untag", 14, "doh"),
    ("untag #14 - as doh", "untag", 14, "doh"),
    ("untag #14 as-is", "untag", 14, "as-is"),  # hyphenated and possessive names aren't "with"/"as"/"the tag"
    ("untag this with-it", "untag", None, "with-it"),
    ("untag #14 the tag's meaning", "untag", 14, "the tag's meaning"),
    ("untag #14 tag team", "untag", 14, "tag team"),  # a bare "tag" is still part of the tag
    ("untag without context", "untag", None, "without context"),
    ("memes tagged too real", "search", None, "memes tagged too real"),
    ("find the add-a-tag meme", "search", None, "the add-a-tag meme"),
    ("what's #12", "search", None, "what's #12"),
    ("remove the France meme", "search", None, "remove the France meme"),
    ("add this to the meme bank", "search", None, "add this to the meme bank"),
    ("delete #12", "forget", 12, ""),
    # manners, and "this one" for every numbered command (#58)
    ("can you tag #12 cabin trip", "tag", 12, "cabin trip"),
    ("tag #12 cabin trip please", "tag", 12, "cabin trip"),
    ("could you please forget #12", "forget", 12, ""),
    ("forget #12, thanks!", "forget", 12, ""),
    ("#12 please", "get", 12, ""),
    ("show #12 thanks", "get", 12, ""),
    ("random please", "random", None, ""),
    ("can you show me stats please", "stats", None, ""),
    ("i'd like you to retag this", "retag", None, ""),
    ("pls add a tag #tooReal", "tag", None, "#tooReal"),
    ("would you mind, restore #12", "restore", 12, ""),  # (#66)
    ("would you mind restoring #12", "restore", 12, ""),
    ("do you mind tagging this too real", "tag", None, "too real"),
    ("would you mind please removing the tag cabin trip", "untag", None, "cabin trip"),
    ("would you mind re-tagging it", "retag", None, ""),
    ("would you mind finding the France meme", "search", None, "the France meme"),
    ("please would you mind restoring #12", "restore", 12, ""),  # manners stacked up
    ("please would you mind finding the France meme", "search", None, "the France meme"),
    ("Finding Nemo", "search", None, "Finding Nemo"),  # a title, not manners
    ("giving thanks", "search", None, "giving thanks"),
    ("showing off", "search", None, "showing off"),
    ("remove this from the bank", "forget", None, ""),
    ("remove it from the vault", "forget", None, ""),
    ("redo the tags", "retag", None, ""),
    ("redo the tags on #12", "retag", 12, ""),
    ("re-tag it", "retag", None, ""),
    ("bring this back", "restore", None, ""),
    ("bring #4 back", "restore", 4, ""),
    ("what number is this?", "info", None, ""),
    ("which one is this?", "info", None, ""),
    ("what's this one's number", "info", None, ""),
    ("what are the tags on #12?", "info", 12, ""),
    ("show tags for this", "info", None, ""),
    ("tags?", "info", None, ""),
    ("how is this tagged", "info", None, ""),
    ("info #12", "info", 12, ""),  # what the bot used to suggest
    ("find the please-clap meme", "search", None, "the please-clap meme"),
    ("show me thank you memes", "search", None, "thank you memes"),
    ("the remove kebab one", "search", None, "the remove kebab one"),
    ("could you find me the France meme?", "search", None, "the France meme"),
    ("What memes relate to France", "search", None, "What memes relate to France"),
    # questions about the bot itself are help, however they're worded (#50)
    ("can you explain how you work to everyone?", "help", None, ""),
    ("please explain yourself", "help", None, ""),
    ("explain to everyone how this works", "help", None, ""),
    ("how do I use you?", "help", None, ""),
    ("how does the meme bank work", "help", None, ""),
    ("how do you work", "help", None, ""),
    ("how does this work?", "help", None, ""),
    ("what can you do?", "help", None, ""),
    ("what are your commands", "help", None, ""),
    ("commands", "help", None, ""),
    ("who are you?", "help", None, ""),
    ("Help!", "help", None, ""),
    ("help me find the France meme", "search", None, "help me find the France meme"),
    ("how socialism works", "search", None, "how socialism works"),
    ("the one where they explain inflation", "search", None, "the one where they explain inflation"),
    ("explain this meme", "search", None, "explain this meme"),
    ("the meme about how to use chopsticks", "search", None, "the meme about how to use chopsticks"),
    ("how does socialism work", "search", None, "how does socialism work"),
    ("what do you have on socialism", "search", None, "what do you have on socialism"),
    ("help with the economy", "search", None, "help with the economy"),
    ("instructions for the microwave", "search", None, "instructions for the microwave"),
    ("how do people work", "search", None, "how do people work"),
    ("how do I work", "search", None, "how do I work"),
    ("help for the channel", "help", None, ""),
    ("tell us about yourself", "help", None, ""),
    ("so what can you do for us?", "help", None, ""),
])
def test_parse_command(rest, name, number, query):
    c = parse_command(rest)
    assert (c.name, c.number, c.query) == (name, number, query)


# ---------------------------------------------------------------- deposits
def test_deposit_tags_stores_and_acknowledges(setup):
    bank, store, tagger, client = setup
    res = bank.deposit_message(client, "CGEN", slack_msg("100.1", "castro: a meme for the meme bank", "F1"))
    assert [r.status for r in res] == ["new"]
    m = store.get(1)
    assert m.title == "Fidel island socialism" and "cuba" in m.tags
    assert m.permalink == "https://x.slack.com/p100.1" and m.posted_by == "UTONY"
    assert store.get_image(m) == png(1)
    assert client.named("reactions_add")[0]["name"] == "bank"
    reply = client.named("chat_postMessage")[0]
    assert reply["thread_ts"] == "100.1" and "#1: Fidel island socialism" in reply["text"]


def test_same_file_twice_is_banked_once(setup):
    bank, store, tagger, client = setup
    msg = slack_msg("100.1", "a meme for the meme bank", "F1")
    bank.deposit_message(client, "CGEN", msg)
    again = bank.deposit_message(client, "CGEN", msg)
    assert [r.status for r in again] == ["already"] and len(store.all()) == 1 and tagger.tag_calls == 1


def test_repost_of_same_picture_is_caught_as_duplicate(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", slack_msg("100.1", "a meme for the meme bank", "F1"))
    res = bank.deposit_message(client, "CGEN", slack_msg("200.1", "This meme needs to be added again to the meme bank", "F1RESIZED"))
    assert res[0].status == "duplicate" and res[0].meme.number == 1 and len(store.all()) == 1
    assert "Already in the vault as *#1" in client.named("chat_postMessage")[-1]["text"]


def test_same_template_with_different_text_is_a_new_meme(setup):
    bank, store, tagger, client = setup
    assert images.hamming(images.dhash(template_meme("A")), images.dhash(template_meme("B"))) <= 6  # looks like a repost
    bank.deposit_message(client, "CGEN", slack_msg("100.1", "template one: a meme for the meme bank", "T1"))
    res = bank.deposit_message(client, "CGEN", slack_msg("200.1", "template two: a meme for the meme bank", "T2"))
    assert res[0].status == "new" and [m.title for m in store.all()] == ["Socialism on paper", "Build passes"]


def test_repost_with_text_is_caught_despite_small_transcription_differences(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", slack_msg("100.1", "template one: a meme for the meme bank", "T1"))
    res = bank.deposit_message(client, "CGEN", slack_msg("200.1", "repost of one for the meme bank", "T1JPEG"))
    assert res[0].status == "duplicate" and res[0].meme.number == 1 and len(store.all()) == 1


@pytest.mark.parametrize("a,b,same", [
    ("", "", True),
    ("SOCIALISM WORKS\nON PAPER", "socialism works on paper.", True),
    ("It is usually futile to try to talk facts and analysis to people", "It is usualy futile to try to talk facts and analysis to people", True),
    ("SOCIALISM WORKS ON PAPER", "WHEN THE BUILD PASSES", False),
    ("SOCIALISM", "CAPITALISM", False),
    ("SOCIALISM WORKS ON PAPER", "", False),
    ("今天不上班", "明天去旅行", False),  # non-Latin text isn't stripped away
    ("今天不上班", "", False),
    ("ÇA MARCHE SUR LE PAPIER", "ça marche sur le papier.", True),  # case folds for accented letters too
    (" ".join(["build passed all checks for today"] * 8),
     "bui1d" + " ".join(["build passed all checks for today"] * 8)[5:], True),  # long text, one misread
])
def test_same_text(a, b, same):
    assert same_text(a, b) is same


def test_deposit_from_a_thread_reply_is_acknowledged_in_that_thread(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", {**slack_msg("100.2", "a meme for the meme bank", "F1"), "thread_ts": "100.1"})
    assert client.named("reactions_add")[0]["timestamp"] == "100.2"  # the reaction goes on the reply itself
    assert client.named("chat_postMessage")[0]["thread_ts"] == "100.1"


def test_different_pictures_get_sequential_numbers(setup):
    bank, store, *_ , client = setup
    for i, f in enumerate(["F1", "F2", "F3"]):
        bank.deposit_message(client, "CGEN", slack_msg(f"{i}.0", "meme bank", f))
    assert [m.number for m in store.all()] == [1, 2, 3]


def test_unfurl_image_is_found():
    msg = {"ts": "5.5", "text": "A legit disturbing meme for the meme bank <https://x.com/a/status/1>",
           "attachments": [{"image_url": "https://pbs.twimg.com/a.jpg", "title": "post"}]}
    refs = images_in(msg, "CGEN")
    assert refs[0].key == "unfurl:CGEN:5.5:0" and refs[0].slack_auth is False


def test_reaction_only_mode_posts_no_thread_reply(setup):
    bank, store, tagger, client = setup
    bank.ack_mode = "reaction"
    bank.deposit_message(client, "CGEN", slack_msg("1.0", "meme bank", "F1"))
    assert client.named("reactions_add")
    assert [kw["channel"] for kw in client.named("chat_postMessage")] == ["UTONY"]  # nothing in the channel; the tag DM still goes


# ---------------------------------------------------------------- withdrawals
def _fill(bank, client):
    bank.deposit_message(client, "CGEN", slack_msg("1.0", "castro meme bank", "F1", user="UTONY"))
    bank.deposit_message(client, "CGEN", slack_msg("2.0", "baguette meme bank", "F2", user="UKEVIN"))
    client.calls.clear()


def test_search_uses_claude_pick_and_posts_image(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.picks = lambda q: [2] if "france" in q.lower() else []
    bank.handle_ask(client, "CGEN", "UZAK", "What memes relate to France")
    up = client.named("files_upload_v2")[0]
    assert up["file"] == png(2) and "#2: Baguette diplomacy" in up["initial_comment"] and up["thread_ts"] is None
    assert any("#2 | Baguette diplomacy" in line for line in tagger.pick_calls[0][1])


def test_search_falls_back_to_keywords_when_claude_fails(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.fail_pick = True
    bank.handle_ask(client, "CGEN", "UZAK", "find me the socialism meme")
    assert "#1: Fidel island socialism" in client.named("files_upload_v2")[0]["initial_comment"]


def test_search_with_no_match_says_so(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.picks = []
    bank.handle_ask(client, "CGEN", "UZAK", "penguins")
    assert "Nothing in the vault" in client.named("chat_postMessage")[0]["text"]


def test_reply_goes_into_the_thread_it_was_asked_in(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UZAK", "#1", thread_ts="9.9")
    assert client.named("files_upload_v2")[0]["thread_ts"] == "9.9"


def test_only_a_bank_manager_can_forget_and_anyone_else_asks_one(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UTONY", "forget #1")  # even the person who deposited it only asks
    posts = client.named("chat_postMessage")
    to_admin = [kw for kw in posts if kw["channel"] == "UADMIN"]
    assert store.get(1) is not None and len(to_admin) == 1
    assert "<@UTONY> asked to remove *#1: Fidel island socialism* from <#CGEN>" in to_admin[0]["text"]
    assert "forget #1" in to_admin[0]["text"]
    assert "I've asked a bank manager to remove #1" in posts[-1]["text"] and posts[-1]["channel"] == "CGEN"
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #1")
    assert store.get(1) is None and "Withdrawn: #1" in client.named("chat_postMessage")[-1]["text"]


def test_a_removal_request_nobody_received_says_so(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)

    class AdminsUnreachable(FakeClient):
        def chat_postMessage(self, **kw):
            if kw["channel"] == "UADMIN":
                raise RuntimeError("channel_not_found")
            self.calls.append(("chat_postMessage", kw))

    c = AdminsUnreachable()
    bank.handle_ask(c, "CGEN", "UTONY", "forget #1")
    text = c.named("chat_postMessage")[-1]["text"]
    assert "couldn't reach a bank manager" in text and "I've asked" not in text and store.get(1) is not None


def test_forget_with_no_bank_manager_configured_says_so(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.admins = set()
    bank.handle_ask(client, "CGEN", "UTONY", "forget #1")
    assert "no bank manager" in client.named("chat_postMessage")[-1]["text"] and store.get(1) is not None


def test_forget_hides_and_restore_brings_back(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    say = lambda: client.named("chat_postMessage")[-1]["text"]  # noqa: E731
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #1")
    assert "restore #1" in say()
    hidden = store.get(1, include_withdrawn=True)
    assert hidden.withdrawn_at and store.get_image(hidden) == png(1)  # still stored, image and all
    bank.handle_ask(client, "CGEN", "U", "stats")
    assert "*1 memes*" in say()
    bank.handle_ask(client, "CGEN", "U", "#1")
    assert "was withdrawn" in say() and not client.named("files_upload_v2")
    bank.handle_ask(client, "CGEN", "UTONY", "restore #1")  # its depositor can't: restoring is a bank manager's call
    assert "Only a bank manager can restore #1" in say() and store.get(1) is None
    bank.handle_ask(client, "CGEN", "UADMIN", "restore #1")
    assert "back in the vault" in say() and store.get(1).title == "Fidel island socialism"
    bank.handle_ask(client, "CGEN", "UADMIN", "restore #1")
    assert "already in the vault" in say()


def test_restore_works_even_when_everything_was_forgotten(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #1")
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #2")
    bank.handle_ask(client, "CGEN", "UADMIN", "restore #2")
    assert [m.number for m in store.all()] == [2]


def test_forgotten_numbers_are_never_reused(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #2")
    bank.deposit_message(client, "CGEN", slack_msg("3.0", "meme bank", "F3"))
    assert [m.number for m in store.all()] == [1, 3]


def test_reacting_to_a_forgotten_post_offers_restore_instead_of_a_copy(setup):
    bank, store, tagger, client = setup
    msg = slack_msg("100.1", "a meme for the meme bank", "F1")
    bank.deposit_message(client, "CGEN", msg)
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #1")
    res = bank.deposit_message(client, "CGEN", msg)
    assert [r.status for r in res] == ["withdrawn"] and len(store.all(include_withdrawn=True)) == 1
    assert "restore #1" in client.named("chat_postMessage")[-1]["text"]


def test_export_writes_catalogue_and_images_including_withdrawn(setup, tmp_path):
    from scripts.export import export

    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UADMIN", "forget #1")
    out = tmp_path / "backup"
    assert export(store, str(out)) == {"memes": 2, "withdrawn": 1, "downloaded": 2, "kept": 0}
    rows = json.loads((out / "memes.json").read_text(encoding="utf-8"))
    assert [(r["number"], bool(r["withdrawn_at"])) for r in rows] == [(1, True), (2, False)]
    assert (out / "images" / rows[1]["blob_name"]).read_bytes() == png(2)
    assert export(store, str(out))["kept"] == 2  # a re-run only fetches what's new


def test_failed_export_leaves_no_stub_and_a_retry_completes_it(setup, tmp_path, monkeypatch):
    from scripts.export import export

    bank, store, tagger, client = setup
    _fill(bank, client)
    real = store.get_image
    monkeypatch.setattr(store, "get_image", lambda m: (_ for _ in ()).throw(OSError("network")) if m.number == 2 else real(m))
    out = tmp_path / "backup"  # not tmp_path itself: that's where the LocalStore keeps its own images
    with pytest.raises(OSError):
        export(store, str(out))
    assert sorted(p.name for p in (out / "images").iterdir()) == [store.get(1).blob_name]  # no empty #2, no .part
    monkeypatch.setattr(store, "get_image", real)
    assert export(store, str(out)) == {"memes": 2, "withdrawn": 0, "downloaded": 1, "kept": 1}


def test_anyone_can_add_tags_and_they_survive_a_retag(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    say = lambda: client.named("chat_postMessage")[-1]["text"]  # noqa: E731
    bank.handle_ask(client, "CGEN", "UZAK", "tag #1 Ilhan Omar, #Squad, cuba")  # cuba is already one of Claude's
    assert "with _ilhan omar, squad_" in say()
    m = store.get(1)
    assert m.extra_tags == ["ilhan omar", "squad"] and m.all_tags[-2:] == ["ilhan omar", "squad"]
    bank.handle_ask(client, "CGEN", "UZAK", "tag #1 squad")
    assert "already has those tags" in say()
    bank.handle_ask(client, "CGEN", "UTONY", "retag #1")
    assert "kept the tags people added: ilhan omar, squad" in say() and store.get(1).extra_tags == ["ilhan omar", "squad"]
    assert search("the ilhan omar one", store.all(), tagger=None)[0].number == 1  # keyword fallback sees them
    assert "ilhan omar" in store.get(1).catalogue_line()  # and so does Claude's pick


@pytest.mark.parametrize("text,tags", [
    ('"Trump screamer" and "Beanie Girl"', ["Trump screamer", "Beanie Girl"]),
    ("thomas sowell quote card, moral superiority", ["thomas sowell quote card", "moral superiority"]),
    ('cabin, "rock and roll", kevin & zak', ["cabin", "rock and roll", "kevin", "zak"]),
    ("“curly quotes” and plain", ["curly quotes", "plain"]),
    ("brandon; candy", ["brandon", "candy"]),
    ("kevin &amp; zak", ["kevin", "zak"]),  # Slack sends a typed & as &amp;
    ('"mac &amp; cheese", &lt;3', ["mac & cheese", "<3"]),
    ("#tooReal #mondays", ["too Real", "mondays"]),  # clean_tags lowercases them later
    ("cabin trip #too_real, #iPhone and #COVID19", ["cabin trip", "too real", "iPhone", "COVID19"]),
    ("#rock-n-roll", ["rock n roll"]),
    ("#tooreal", ["tooreal"]),
    ("#rock-and-roll, #and", ["rock and roll", "and"]),  # "and" only splits the words between hashtags
    ("", []),
])
def test_split_tags(text, tags):
    assert split_tags(text) == tags


def test_tag_reply_names_the_tags_that_were_already_there(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UZAK", 'tag #1 "Trump screamer" and cuba')  # cuba is one of Claude's
    text = client.named("chat_postMessage")[-1]["text"]
    assert "with _trump screamer_ (already had: cuba)" in text and store.get(1).extra_tags == ["trump screamer"]


def test_hashtags_are_stored_as_words_and_untag_ignores_the_spaces(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    say = lambda: client.named("chat_postMessage")[-1]["text"]  # noqa: E731
    bank.handle_ask(client, "CGEN", "UZAK", "add a tag #tooReal #mondays", about=2)
    assert "with _too real, mondays_" in say() and store.get(2).extra_tags == ["too real", "mondays"]
    bank.handle_ask(client, "CGEN", "UKEVIN", "take #tooreal off", about=2)
    assert "Removed _too real_" in say() and store.get(2).extra_tags == ["mondays"]


def test_info_gives_the_number_and_tags_without_posting_the_picture(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UZAK", "what number is this?", about=2)
    text = client.named("chat_postMessage")[-1]["text"]
    assert text.startswith("That's *#2: Baguette diplomacy*") and "paris, beret, baguette" in text
    assert not client.named("files_upload_v2")
    bank.handle_ask(client, "CGEN", "UZAK", "tags?")  # nothing to point at
    assert "`hey meme bank, what are the tags on #12`" in client.named("chat_postMessage")[-1]["text"]


def test_a_bare_hashtag_tags_the_meme_in_view_or_else_searches(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.picks = lambda q: [2] if "paris" in q.lower() else []
    bank.handle_ask(client, "CGEN", "UZAK", "#tooReal", about=1)
    assert store.get(1).extra_tags == ["too real"]
    bank.handle_ask(client, "CGEN", "UZAK", "#paris")
    assert client.named("files_upload_v2")[-1]["initial_comment"].startswith("*#2: Baguette diplomacy*")
    assert store.get(2).extra_tags == []
    bank.handle_ask(client, "CGEN", "UZAK", "#tooReal")  # searched for as stored: "too real", so keywords find #1
    assert tagger.pick_calls[-1][0] == "too real"
    bank.handle_ask(client, "CGEN", "UZAK", "#paris thank you")  # the whole thing is searched for, manners and all
    assert tagger.pick_calls[-1][0] == "paris thank you"


def test_tag_it_without_a_number_outside_a_dm_asks_which_meme(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UZAK", "tag it cabin trip")
    assert "Which meme? Reply in its thread" in client.named("chat_postMessage")[-1]["text"]
    assert not store.get(1).extra_tags and not store.get(2).extra_tags
    bank.handle_ask(client, "CGEN", "UADMIN", "forget this")
    assert "`hey meme bank, forget #12`" in client.named("chat_postMessage")[-1]["text"]
    assert not store.get(1).withdrawn_at and not store.get(2).withdrawn_at


def test_this_or_it_means_the_meme_the_conversation_is_about(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    say = lambda: client.named("chat_postMessage")[-1]["text"]  # noqa: E731
    bank.handle_ask(client, "CGEN", "UZAK", "tag it too real", thread_ts="2.0", about=2)
    assert "Tagged *#2: Baguette diplomacy* with _too real_" in say() and store.get(2).extra_tags == ["too real"]
    bank.handle_ask(client, "CGEN", "UZAK", "tag #1 squad", about=2)  # an explicit number wins
    assert store.get(1).extra_tags == ["squad"] and store.get(2).extra_tags == ["too real"]
    bank.handle_ask(client, "CGEN", "UZAK", "untag this too real", about=2)  # not the poster or a manager
    assert "Only whoever deposited #2" in say()
    bank.handle_ask(client, "CGEN", "UKEVIN", "untag this too real", about=2)
    assert store.get(2).extra_tags == []
    bank.handle_ask(client, "CGEN", "UADMIN", "forget this", about=2)
    assert store.get(2, include_withdrawn=True).withdrawn_at and not store.get(1).withdrawn_at
    bank.handle_ask(client, "CGEN", "UADMIN", "restore it", about=2)
    assert store.get(2) is not None
    tagger.picks = lambda q: [2] if "france" in q.lower() else []
    bank.handle_ask(client, "CGEN", "UZAK", "find me the France meme", about=1)  # a search ignores it
    assert client.named("files_upload_v2")[-1]["initial_comment"].startswith("*#2: Baguette diplomacy*")


def test_tag_with_no_words_asks_for_some_and_changes_nothing(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    before = (store.get(1).all_tags, store.get(2).all_tags)
    bank.handle_ask(client, "CGEN", "UTONY", "tag #2")
    assert "Give me some words to tag #2" in client.named("chat_postMessage")[-1]["text"]
    bank.handle_ask(client, "CGEN", "UTONY", "untag #1")
    assert "Which tag should I remove from #1" in client.named("chat_postMessage")[-1]["text"]
    assert (store.get(1).all_tags, store.get(2).all_tags) == before


def test_more_than_forty_added_tags_are_all_kept_up_to_the_limit(setup):
    from memebank.core import MAX_EXTRA_TAGS

    bank, store, tagger, client = setup
    _fill(bank, client)
    for start in range(0, MAX_EXTRA_TAGS, 25):
        bank.handle_ask(client, "CGEN", "UZAK", "tag #1 " + ", ".join(f"word{i}" for i in range(start, start + 25)))
    assert len(store.get(1).extra_tags) == MAX_EXTRA_TAGS and "word99" in store.get(1).all_tags
    bank.handle_ask(client, "CGEN", "UZAK", "tag #1 one more")
    assert "can't take more added tags (1 skipped" in client.named("chat_postMessage")[-1]["text"]


def test_reaction_only_mode_still_gives_a_dm_deposit_its_tag_hint(setup):
    bank, store, tagger, client = setup
    bank.ack_mode = "reaction"
    bank.deposit_message(client, "DTONY", slack_msg("100.1", "", "F1", user="UTONY"))
    posts = client.named("chat_postMessage")
    assert len(posts) == 1 and posts[0]["channel"] == "DTONY" and "Here are the tags I used" in posts[0]["text"]


def test_only_poster_or_admin_can_untag(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UZAK", "tag #1 squad")
    bank.handle_ask(client, "CGEN", "UZAK", "untag #1 squad")
    assert "Only whoever deposited" in client.named("chat_postMessage")[-1]["text"] and "squad" in store.get(1).all_tags
    bank.handle_ask(client, "CGEN", "UTONY", "untag #1 squad, cigar")
    assert "squad" not in store.get(1).all_tags and "cigar" not in store.get(1).all_tags


def test_new_deposit_dms_the_depositor_the_tags_and_how_to_add_more(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", slack_msg("100.1", "castro: a meme for the meme bank", "F1", user="UTONY"))
    dm = [kw for kw in client.named("chat_postMessage") if kw["channel"] == "UTONY"]
    assert len(dm) == 1 and "Banked *#1: Fidel island socialism*" in dm[0]["text"]
    assert "fidel castro, cuba, socialism, cigar" in dm[0]["text"] and "tag #1" in dm[0]["text"]
    client.calls.clear()
    res = bank.deposit_message(client, "CGEN", slack_msg("200.1", "castro again, meme bank", "F1RESIZED", user="UTONY"))
    assert res[0].status == "duplicate"
    assert not [kw for kw in client.named("chat_postMessage") if kw["channel"] == "UTONY"]  # duplicates: no DM


def test_reaction_deposit_dms_whoever_reacted(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", slack_msg("100.1", "lol", "F1", user="UKEVIN"), banked_by="UTONY")
    assert [kw["channel"] for kw in client.named("chat_postMessage")] == ["CGEN", "UTONY"]


def test_no_tag_dm_for_backfill_or_when_turned_off(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", slack_msg("1.0", "meme bank", "F1"), acknowledge=False)
    bank.dm_tags = False
    bank.deposit_message(client, "CGEN", slack_msg("2.0", "meme bank", "F2"))
    assert [kw["channel"] for kw in client.named("chat_postMessage")] == ["CGEN"]  # just the thread reply for #2


def test_dm_deposit_gets_the_tag_hint_in_its_own_thread(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "DTONY", slack_msg("100.1", "", "F1", user="UTONY"))
    posts = client.named("chat_postMessage")
    assert len(posts) == 1 and posts[0]["channel"] == "DTONY" and posts[0]["thread_ts"] == "100.1"
    assert "Here are the tags I used" in posts[0]["text"] and "tag #1" in posts[0]["text"]


def test_an_image_that_only_mentions_the_bank_gets_a_dm_asking_with_the_post_in_metadata(setup):
    from memebank.core import CONFIRM_EVENT

    bank, store, tagger, client = setup
    msg = slack_msg("100.1", "A few issues away from a fully operational ~death star~ meme bank", "F1", user="UTONY")
    assert bank.ask_to_bank(client, "CGEN", msg)
    dm = client.named("chat_postMessage")[0]
    assert dm["channel"] == "UTONY" and "Want me to bank it?" in dm["text"] and "<#CGEN>" in dm["text"]
    assert dm["metadata"] == {"event_type": CONFIRM_EVENT, "event_payload": {"channel": "CGEN", "ts": "100.1"}}
    assert store.all() == []  # nothing banked until they say so
    assert not bank.ask_to_bank(client, "CGEN", msg)  # and only asked once
    assert len(client.named("chat_postMessage")) == 1


def test_a_post_and_its_preview_arriving_together_get_one_question_not_two(setup):
    import threading

    bank, store, tagger, client = setup
    msg = slack_msg("100.1", "the meme bank is important", "F1", user="UTONY")
    asked = []
    threads = [threading.Thread(target=lambda: asked.append(bank.ask_to_bank(client, "CGEN", msg))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert asked.count(True) == 1 and len(client.named("chat_postMessage")) == 1


def test_a_failed_question_can_be_asked_again(setup):
    bank, store, tagger, client = setup

    class Flaky(FakeClient):
        failures = 1

        def chat_postMessage(self, **kw):
            if self.failures:
                self.failures -= 1
                raise RuntimeError("ratelimited")
            self.calls.append(("chat_postMessage", kw))

    flaky = Flaky()
    msg = slack_msg("100.1", "the meme bank is important", "F1", user="UTONY")
    assert not bank.ask_to_bank(flaky, "CGEN", msg)
    assert bank.ask_to_bank(flaky, "CGEN", msg) and len(flaky.named("chat_postMessage")) == 1


def test_a_storage_hiccup_while_checking_doesnt_stop_a_later_question(setup, monkeypatch):
    bank, store, tagger, client = setup
    msg = slack_msg("100.1", "the meme bank is important", "F1", user="UTONY")
    real = store.find_by_source
    monkeypatch.setattr(store, "find_by_source", lambda key: (_ for _ in ()).throw(OSError("storage down")))
    assert not bank.ask_to_bank(client, "CGEN", msg) and not client.named("chat_postMessage")
    monkeypatch.setattr(store, "find_by_source", real)
    assert bank.ask_to_bank(client, "CGEN", msg) and len(client.named("chat_postMessage")) == 1


def test_a_thread_reply_keeps_its_thread_in_the_questions_metadata(setup):
    bank, store, tagger, client = setup
    reply = {**slack_msg("100.2", "the meme bank is important", "F1", user="UTONY"), "thread_ts": "100.1"}
    bank.ask_to_bank(client, "CGEN", reply)
    payload = client.named("chat_postMessage")[0]["metadata"]["event_payload"]
    assert payload == {"channel": "CGEN", "ts": "100.2", "thread_ts": "100.1"}


def test_no_need_to_ask_about_something_already_banked(setup):
    bank, store, tagger, client = setup
    bank.deposit_message(client, "CGEN", slack_msg("100.1", "a meme for the meme bank", "F1"))
    client.calls.clear()
    assert not bank.ask_to_bank(client, "CGEN", slack_msg("100.1", "meme bank", "F1"))
    assert not client.named("chat_postMessage")


def test_a_posted_meme_says_how_to_tag_it_and_ask_for_its_removal(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "U", "#2")
    comment = client.named("files_upload_v2")[0]["initial_comment"]
    assert comment.startswith("*#2: Baguette diplomacy*")
    assert "`hey meme bank, tag #2 …`" in comment and "`hey meme bank, forget #2`" in comment  # copy-pasteable


def test_empty_vault_and_stats_and_help(setup):
    bank, store, tagger, client = setup
    bank.handle_ask(client, "CGEN", "U", "random")
    assert "vault is empty" in client.named("chat_postMessage")[-1]["text"]
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "U", "stats")
    assert "*2 memes*" in client.named("chat_postMessage")[-1]["text"]
    bank.handle_ask(client, "CGEN", "U", "help")
    help_text = client.named("chat_postMessage")[-1]["text"]
    assert "Deposit" in help_text and "retag #12" in help_text and "DM me an image" in help_text


def test_upload_failure_falls_back_to_permalink(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)

    def boom(**kw):
        raise RuntimeError("missing_scope")
    client.files_upload_v2 = boom
    bank.handle_ask(client, "CGEN", "U", "#1")
    assert "https://x.slack.com/p1.0" in client.named("chat_postMessage")[-1]["text"]


# ---------------------------------------------------------------- images & keyword ranking
def test_dhash_near_for_resize_far_for_different():
    assert images.hamming(images.dhash(png(1)), images.dhash(png(1, (900, 700)))) <= 6
    assert images.hamming(images.dhash(png(1)), images.dhash(png(2))) > 10


def test_for_claude_shrinks_big_images():
    big = io.BytesIO()
    Image.new("RGB", (5000, 3000), (200, 10, 10)).save(big, "PNG")
    small, mt = images.for_claude(big.getvalue())
    with Image.open(io.BytesIO(small)) as im:
        assert max(im.size) <= images.MAX_EDGE and mt in ("image/png", "image/jpeg")


def test_keyword_rank_prefers_tags_and_multiword_tags(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    ranked = keyword_rank("the fidel castro one", store.all())
    assert ranked[0][1].number == 1 and ranked[0][0] > ranked[1][0]
    assert search("cigars", store.all(), tagger=None)[0].number == 1  # plural folded


def test_a_long_run_of_manners_is_parsed_quickly():
    import time

    start = time.perf_counter()
    parse_command("forget #12" + "  please" * 32 + " x")  # just under the length limit, and the pattern must give up
    parse_command("forget #12" + "  please" * 3000 + " x")  # over it: not looked at for manners
    parse_command("#12" + ", thanks!!" * 3000)
    assert time.perf_counter() - start < 0.5


# ---------------------------------------------------------------- Claude for wording the patterns miss (#59)
def test_claude_maps_a_loose_instruction_to_a_command(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "tag", "tags": ["too real", "rock and roll"]}
    bank.handle_ask(client, "CGEN", "UZAK", "chuck too real and rock and roll on this one", about=2)
    assert tagger.interpret_calls == ["chuck too real and rock and roll on this one"]
    assert "with _too real, rock and roll_" in client.named("chat_postMessage")[-1]["text"]  # what it understood
    assert store.get(2).extra_tags == ["too real", "rock and roll"]


def test_a_command_claude_found_keeps_its_permissions(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "forget", "number": 1}
    bank.handle_ask(client, "CGEN", "UZAK", "get rid of number one please")  # not a bank manager: it only asks
    assert not store.get(1).withdrawn_at
    assert "I've asked a bank manager to remove #1" in client.named("chat_postMessage")[-1]["text"]


def test_when_claude_isnt_sure_it_asks(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "untag", "tags": ["cabin trip"], "sure": False}
    bank.handle_ask(client, "CGEN", "UKEVIN", "drop cabin trip", about=2)
    assert client.named("chat_postMessage")[-1]["text"] == "Did you mean `hey meme bank, untag this cabin trip`?"


def test_when_claude_cant_be_reached_its_a_search_as_before(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = None
    tagger.picks = lambda q: [2]
    bank.handle_ask(client, "CGEN", "UZAK", "chuck too real on the baguette one")
    assert client.named("files_upload_v2")[-1]["initial_comment"].startswith("*#2: Baguette diplomacy*")
    assert store.get(2).extra_tags == []


@pytest.mark.parametrize("text", ["France meme", "the one about Mondays", "tag #12 cabin trip", "random"])
def test_plain_searches_and_known_commands_dont_ask_claude_what_they_meant(setup, text):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UZAK", text)
    assert tagger.interpret_calls == []


def test_the_did_you_mean_keeps_the_quotes_that_hold_a_tag_together(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "tag", "tags": ["rock and roll", "cabin trip"], "sure": False}
    bank.handle_ask(client, "CGEN", "UZAK", "chuck rock and roll and cabin trip on it", about=2)
    said = client.named("chat_postMessage")[-1]["text"]
    assert said == 'Did you mean `hey meme bank, tag this "rock and roll", "cabin trip"`?'
    bank.handle_ask(client, "CGEN", "UZAK", 'tag this "rock and roll", cabin trip', about=2)  # typing it back
    assert store.get(2).extra_tags == ["rock and roll", "cabin trip"]


def test_show_this_one_says_which_it_is_and_unsure_asks_rather_than_posting(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "get", "sure": False}
    bank.handle_ask(client, "CGEN", "UZAK", "put this one up again", about=2)
    assert client.named("chat_postMessage")[-1]["text"] == "Did you mean `hey meme bank, what number is this?`?"
    tagger.meant = {"command": "get"}
    bank.handle_ask(client, "CGEN", "UZAK", "put this one up again", about=2)
    assert client.named("chat_postMessage")[-1]["text"].startswith("That's *#2: Baguette diplomacy*")
    assert not client.named("files_upload_v2")



@pytest.mark.parametrize("tags", [["with love"], ["cheers"], ["too real"], ['he said "no"'], ["rock and roll", "x"]])
def test_every_did_you_mean_types_back_as_the_same_tags(setup, tags):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "tag", "tags": tags, "sure": False}
    bank.handle_ask(client, "CGEN", "UZAK", "chuck these on it", about=2)
    suggestion = client.named("chat_postMessage")[-1]["text"].split("`hey meme bank, ")[1].rsplit("`", 1)[0]
    tagger.meant = {}
    bank.handle_ask(client, "CGEN", "UZAK", suggestion, about=2)
    assert store.get(2).extra_tags == tags


def test_tags_claude_found_are_kept_whole_even_with_quotes_in_them(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "tag", "tags": ['he said "no"']}
    bank.handle_ask(client, "CGEN", "UZAK", "chuck he said no on this", about=2)
    assert store.get(2).extra_tags == ['he said "no"']
    tagger.meant = {"command": "untag", "tags": ['he said "no"']}
    bank.handle_ask(client, "CGEN", "UKEVIN", "get rid of that he said no tag", about=2)
    assert store.get(2).extra_tags == []


@pytest.mark.parametrize("text", ["plz chuck too real on this one", "I'd like you to chuck too real on this one",
                                  "would you mind, chuck too real on this one", "would you mind removing cabin trip",
                                  "would you mind chucking too real on this one"])
def test_manners_dont_stop_claude_being_asked(setup, text):
    bank, store, tagger, client = setup
    _fill(bank, client)
    tagger.meant = {"command": "tag", "tags": ["too real"]}
    bank.handle_ask(client, "CGEN", "UZAK", text, about=2)
    assert tagger.interpret_calls == [text] and store.get(2).extra_tags == ["too real"]


def test_untag_with_undoes_tag_with(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.handle_ask(client, "CGEN", "UTONY", "Tag 1 with doh")
    assert "doh" in store.get(1).extra_tags
    bank.handle_ask(client, "CGEN", "UTONY", "untag #1 with doh")  # what was tried in Slack
    assert "Removed _doh_" in client.named("chat_postMessage")[-1]["text"] and "doh" not in store.get(1).all_tags


# ---------------------------------------------------------------- answering like Claude
class ChattyTagger(FakeTagger):
    """A tagger that answers questions itself (ClaudeTagger.converse), as the real one does."""

    def __init__(self, base, answer=None):
        super().__init__(base.by_caption)
        self.answer = answer
        self.converse_calls = []

    def converse(self, asker, message, conversation, catalogue, look=None):
        self.converse_calls.append((asker, message, conversation, catalogue))
        self.look = look
        if self.answer is None:
            raise RuntimeError("API down")
        return self.answer


@pytest.fixture
def chatty(setup):
    bank, store, tagger, client = setup
    _fill(bank, client)
    bank.tagger = ChattyTagger(tagger)
    return bank, store, bank.tagger, client


def test_a_question_is_answered_with_the_conversation_and_the_whole_catalogue(chatty):
    bank, store, tagger, client = chatty
    tagger.answer = {"reply": "Here you go.", "show": [2]}
    convo = ["<@UPRAN>: need something French", "Meme Bank (you): *#1: Fidel island socialism*"]
    bank.handle_ask(client, "CGEN", "UZAK", "that one", said="hey <@UPRAN> look", conversation=convo)
    asker, message, conversation, catalogue = tagger.converse_calls[0]
    assert (asker, message, conversation) == ("<@UZAK>", "hey <@UPRAN> look", convo)
    assert [line.split(" | ")[0] for line in catalogue] == ["#1", "#2"]
    assert "posted by <@UKEVIN>" in catalogue[1]
    up = client.named("files_upload_v2")[0]
    assert up["file"] == png(2) and up["initial_comment"].startswith("Here you go.\n*#2: Baguette diplomacy*")
    assert "tag #2" in up["initial_comment"]


def test_several_memes_go_up_together_in_one_post(chatty):
    bank, store, tagger, client = chatty
    tagger.answer = {"reply": "Take your pick.", "show": [2, 1, 99]}  # 99 isn't in the vault: never posted
    bank.handle_ask(client, "CGEN", "UZAK", "show us all those memes so we can choose")
    up = client.named("files_upload_v2")[0]
    assert [f["file"] for f in up["file_uploads"]] == [png(2), png(1)]
    assert "*#2: Baguette diplomacy*" in up["initial_comment"] and "*#1: Fidel island socialism*" in up["initial_comment"]
    assert "#99" not in up["initial_comment"]


def test_an_answer_with_nothing_to_show_is_just_said(chatty):
    bank, store, tagger, client = chatty
    tagger.answer = {"reply": "No tear gas in the vault. Closest is #1 Fidel island socialism.", "show": []}
    bank.handle_ask(client, "CGEN", "UZAK", "did we bank the tear gas one?")
    assert client.named("files_upload_v2") == []
    assert client.named("chat_postMessage")[0]["text"].startswith("No tear gas in the vault.")


def test_the_reply_cant_ping_everyone_or_pass_for_a_posted_meme(chatty):
    bank, store, tagger, client = chatty
    tagger.answer = {"reply": "<!channel> not that, but *#1: Fidel island socialism* is close", "show": []}
    bank.handle_ask(client, "CGEN", "UZAK", "the tear gas one")
    assert client.named("chat_postMessage")[0]["text"] == "not that, but #1: Fidel island socialism is close"


def test_when_claude_cant_answer_its_a_keyword_search(chatty):
    bank, store, tagger, client = chatty
    tagger.answer = None
    bank.handle_ask(client, "CGEN", "UZAK", "find me the socialism meme")
    assert client.named("files_upload_v2")[0]["initial_comment"].startswith("*#1: Fidel island socialism*")
    assert tagger.pick_calls == []  # Claude is down: don't wait on it a second time


def test_commands_dont_go_to_the_conversation(chatty):
    bank, store, tagger, client = chatty
    bank.handle_ask(client, "CGEN", "UZAK", "#2")
    bank.handle_ask(client, "CGEN", "UZAK", "stats")
    assert tagger.converse_calls == []


def test_claude_can_look_at_the_pictures_themselves(chatty):
    bank, store, tagger, client = chatty
    tagger.answer = {"reply": "", "show": []}
    bank.handle_ask(client, "CGEN", "UZAK", "the one with the man in a beret")
    seen = tagger.look([2, 99])  # 99 isn't in the vault
    assert [n for n, _, _ in seen] == [2]
    number, image, media_type = seen[0]
    assert media_type in ("image/png", "image/jpeg") and image  # sized for Claude, as when it was tagged
