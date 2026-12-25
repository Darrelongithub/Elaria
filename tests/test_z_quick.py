"""Quicker: YouTube without a model, closing what she opened, shorter waits."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from assistant import tube
from assistant.browser import Refused
from assistant.calling import CallListener
from assistant.daemon import Daemon
from assistant.early_words import EarlyWords
from assistant.honesty import honest_reply


@pytest.fixture
def her(config):
    config.raw["desk"] = {**config.section("desk"), "enabled": True}
    d = Daemon(config)
    d.desk.inboxes = {"school": ["google-chrome", "--profile-directory=P", "https://mail.google.com/mail/?authuser=me@school.example"]}
    yield d
    d.store.close()


@pytest.mark.parametrize(("said", "what"), [
    ("Open YouTube and play me something.", ""), ("play something good", ""), ("play lofi beats on youtube", "lofi beats"),
    ("play me something about space", "space"), ("open youtube and play Sauti Sol", "Sauti Sol"),
    ("play music", None), ("play", None), ("play something on spotify", None), ("play that again on youtube", None),
    ("play me something interesting from my YouTube history", None)])
def test_what_to_play(said, what):
    assert tube.wanted(said) == what


class Page:
    """YouTube, as far as `tube` looks at it."""
    running = True

    def __init__(self, choices, plays=True):
        self.lock, self.went, self.left, self.choices, self.plays, self.taken = asyncio.Lock(), [], 0, choices, plays, True

    async def start(self): ...
    async def _allowed(self, url): ...

    async def leave(self):
        self.left += 1

    async def _ask(self, method, **given):
        if method == "Page.navigate":
            self.went.append(given["url"])
            return {}
        if given["expression"] == tube._CHOICES:
            return {"result": {"value": json.dumps(self.choices)}}
        return {"result": {"value": "playing" if self.plays else "wait"}}


CHOICES = [{"id": f"v{n}", "name": f"Video {n}", "seen": n == 0} for n in range(8)]


async def test_a_search_plays_the_first_new_result_and_leaves_the_tab_open():
    page = Page(CHOICES)
    assert await tube.play(page, "lofi beats") == "Video 1"
    assert page.went == ["https://www.youtube.com/results?search_query=lofi+beats", "https://www.youtube.com/watch?v=v1"] and page.left == 1


async def test_anything_comes_from_their_front_page():
    page = Page(CHOICES)
    assert await tube.play(page, "") in {f"Video {n}" for n in range(1, 7)} and page.went[0] == "https://www.youtube.com/"


async def test_she_does_not_claim_a_video_that_never_started(monkeypatch):
    async def soon(browser, code, enough, within):
        return await tube._value(browser, code)

    monkeypatch.setattr(tube, "_until", soon)
    with pytest.raises(Refused, match="hasn't started"):
        await tube.play(Page(CHOICES, plays=False), "")


class Windows:
    def __init__(self, *titles, sticks=False):
        self.all = [{"address": f"0x{n}", "class": "google-chrome", "title": t} for n, t in enumerate(titles)]
        self.keys, self.sticks = [], sticks

    def windows(self):
        return list(self.all)

    def key(self, window, mods, key):
        self.keys.append((window["title"], mods, key))
        if not self.sticks:
            self.all.remove(window)


def test_she_closes_the_mail_she_opened_and_only_that(her):
    her.desk.screen = Windows("News - Google Chrome", "Inbox (3) - me@school.example - School Mail - Google Chrome")
    assert her.desk.handle("Close my school email.").text == "Your school mail is closed."
    assert her.desk.screen.keys == [("Inbox (3) - me@school.example - School Mail - Google Chrome", ["CTRL"], "w")]
    assert "can't see your school mail" in her.desk.handle("close my school email").text and len(her.desk.screen.keys) == 1


def test_close_it_means_the_last_thing_opened(her):
    her.desk.screen = Windows("Cats - YouTube - Google Chrome")
    assert her.desk._tab_meant("it") is None
    her.desk.opened("YouTube", ["youtube"])
    assert her.desk.handle("close it").text == "YouTube is closed."


def test_a_tab_that_stays_is_not_called_closed(her, monkeypatch):
    monkeypatch.setattr("assistant.desk.time.sleep", lambda s: None)
    her.desk.screen = Windows("Cats - YouTube - Google Chrome", sticks=True)
    assert "still open" in her.desk.handle("close youtube").text


def test_a_command_she_knows_needs_only_a_short_pause(her):
    assert her._knows_at_once("Open my school email.") and her._knows_at_once("Mute.")
    assert not her._knows_at_once("Remind me to call the bank.") and not her._knows_at_once("Open blorptastic.") and not her._knows_at_once("Tell me a story.")
    assert CallListener.KNOWN_PAUSE_S < CallListener.SHORT_PAUSE_S < CallListener.PAUSE_S


async def test_playing_skips_the_job_loop(her, monkeypatch):
    async def play(browser, what):
        return "Cats"

    monkeypatch.setattr(tube, "play", play)
    monkeypatch.setattr(her.helper, "ready", lambda: True)
    her.helper.browser = SimpleNamespace(lock=asyncio.Lock())
    got = await her._ask({"text": "Open YouTube and play me something.", "speak": False})
    assert got["reply"] == "Playing Cats." and not her.helper.jobs


async def test_someone_beside_the_owner_cannot_join_in(her, monkeypatch):
    gate = her.wake_guard.gate
    monkeypatch.setattr(gate, "uncertain", 0.36)
    monkeypatch.setattr(gate, "high", 0.40)
    her.wake_guard.scorer = SimpleNamespace(score_owner=lambda voice: 0.38)
    her._talk = None
    assert await her._voice_passes(b"x")
    her._talk = "called"
    assert not await her._voice_passes(b"x")
    her.wake_guard.scorer = SimpleNamespace(score_owner=lambda voice: 0.41)
    assert await her._voice_passes(b"x")


def test_she_does_not_claim_a_deed_in_swahili_either():
    assert "nimefungua" not in honest_reply("Sawa, nimefungua.", "Elaria, si ufungue")["text"]
    assert not honest_reply("Mimi niko sawa, wewe je?", "Elaria, uko aje")["changed"]
    assert not honest_reply("Sijafungua kitu.", "umefungua?")["changed"]


def test_closing_waits_for_a_page_still_loading(her, monkeypatch):
    monkeypatch.setattr("assistant.desk.time.sleep", lambda s: her.desk.screen.all.__setitem__(
        slice(None), her.desk.screen.all or [{"address": "0x9", "class": "google-chrome", "title": "Inbox - me@school.example"}])
        if not her.desk.screen.keys else None)
    her.desk.screen = Windows()
    her.desk.opened("Your school mail", ["me@school.example"])
    assert her.desk.handle("close my school email").text == "Your school mail is closed."


class Live:
    """A transcriber that is sent `script`'s events after each pause."""

    def __init__(self, *script):
        self.script, self.queue = list(script), asyncio.Queue()

    async def activity_start(self): ...
    async def send_audio(self, pcm): ...

    async def activity_end(self):
        for kind, text in self.script.pop(0):
            self.queue.put_nowait(SimpleNamespace(type=kind, text=text))

    async def events(self):
        while True:
            yield await self.queue.get()


async def early(monkeypatch, *script):
    monkeypatch.setattr(EarlyWords, "SETTLE_S", 0.15)
    monkeypatch.setattr(EarlyWords, "LAST_S", 0.6)

    async def ready():
        return Live(*script)

    made = EarlyWords(asyncio.ensure_future(ready()))
    for _ in script:
        made.add([b"x" * 3200, None])
        await asyncio.sleep(0.02)
    return await made.words()


async def test_a_cough_after_the_words_does_not_lose_them(monkeypatch):
    assert await early(monkeypatch, [("final", "What time is it?")], []) == "What time is it?"


async def test_words_half_heard_or_unfinished_are_waited_for(monkeypatch):
    assert await early(monkeypatch, [("final", "Close Chrome.")], [("interim", "and op")]) == ""
    assert await early(monkeypatch, [("final", "Remind me to")], []) == ""


@pytest.mark.parametrize("lost", ["", "raises"])
async def test_a_second_try_starts_before_the_first_gives_up(her, monkeypatch, lost):
    monkeypatch.setattr(her, "SECOND_TRY_S", 0.05)

    async def slow():
        await asyncio.sleep(5)

    async def again(session_id, pcm, line=None, *, last_resort=True):
        return "Mute.", None

    async def broken():
        raise ConnectionError("no line")

    monkeypatch.setattr(her, "_wake_words", again)
    monkeypatch.setattr(her.speech.listener, "hear", lambda pcm, rate: "")
    got = await asyncio.wait_for(her._first_words(SimpleNamespace(words=broken if lost else slow), "s", b"x"), 1)
    assert got == ("Mute.", None)


@pytest.mark.parametrize(("heard", "taken"), [
    ("Volume 30.", "Volume 30."), ("Open YouTube and play me something.", "Open YouTube and play me something."),
    ("Close my skill, Lee mail.", ""), ("Close Firefox.", ""), ("Tell mum I'm late.", ""), ("", "")])
async def test_this_laptops_own_ears_are_only_for_simple_commands(her, monkeypatch, heard, taken):
    monkeypatch.setattr(her.speech.listener, "hear", lambda pcm, rate: heard)
    assert await her._heard_here(b"x") == taken


async def test_a_dead_line_still_gets_a_simple_command_done(her, monkeypatch):
    monkeypatch.setattr(her, "SECOND_TRY_S", 0.02)
    monkeypatch.setattr(her.speech.listener, "hear", lambda pcm, rate: "Mute.")

    async def never(*args, **more):
        await asyncio.sleep(5)

    monkeypatch.setattr(her, "_wake_words", never)
    assert await asyncio.wait_for(her._first_words(SimpleNamespace(words=never), "s", b"x"), 1) == ("Mute.", None)
