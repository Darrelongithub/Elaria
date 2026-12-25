"""F2: the voice lock on and off, or "nobody called you" while she is busy."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from assistant.calling import CallListener
from assistant.daemon import Daemon
from assistant.ladder import BindEntry
from assistant.tts import SpeechService


@pytest.fixture
def her(config, monkeypatch):
    monkeypatch.setattr("assistant.initiative.notify_lock", lambda on: None)
    d = Daemon(config)
    d._require_ipc_owner = lambda: None

    async def quiet(*, yes=True): ...

    d._wake_chime = quiet
    d.wake_guard.scorer = SimpleNamespace(score_owner=lambda voice: 0.0)
    d._speaking_until = 0.0
    yield d
    d.store.close()


async def test_f2_lets_anyone_in_and_locks_again(her):
    assert not await her._voice_passes(b"x")
    assert await her._lock_switch({}) == {"locked": False, "dismissed": False}
    assert await her._voice_passes(b"x")
    assert (await her._lock_switch({}))["locked"] and not await her._voice_passes(b"x")


def test_the_lock_is_on_when_she_starts(her):
    assert her._lock_on is True


@pytest.mark.parametrize("busy", ["listening", "conversation", "thinking", "talking"])
async def test_f2_while_she_is_busy_dismisses_her_and_keeps_the_lock(her, monkeypatch, busy):
    cut = []
    monkeypatch.setattr(her.speech, "interrupt_speech", lambda: cut.append(1))
    her._caller = SimpleNamespace(listening=busy == "listening")
    if busy == "conversation":
        her._talk = "called"
    if busy == "talking":
        her._speaking_until = time.monotonic() + 5
    if busy == "thinking":
        her._call_task = asyncio.create_task(asyncio.sleep(5))
    assert await her._lock_switch({}) == {"locked": True, "dismissed": True}
    await asyncio.sleep(0)
    assert cut and her._talk is None and (busy != "thinking" or her._call_task.cancelled())


async def test_only_the_owner_can_switch_it(her):
    def refuse():
        raise PermissionError

    her._require_ipc_owner = refuse
    with pytest.raises(PermissionError):
        await her._lock_switch({"action": "off"})
    assert her._lock_on


async def test_the_last_check_is_done_in_the_pause_but_only_for_that_very_voice(her):
    asked = []

    def score(voice):
        asked.append(voice)
        return 0.9

    her.wake_guard.scorer = SimpleNamespace(score_owner=score)
    her._judge_ahead(SimpleNamespace(whole_voice=lambda: b"one"))
    assert await her._whole_passes(b"one") and asked == [b"one"]
    her._judge_ahead(SimpleNamespace(whole_voice=lambda: b"one"))
    assert await her._whole_passes(b"one and two") and b"one and two" in asked


def test_what_is_judged_early_is_what_is_judged():
    caller = CallListener(None, None)
    caller.open(5.0)
    voice, hush = b"\x10\x27" * 480, b"\0\0" * 480
    for _ in range(60):
        caller._listen(voice, True)
    assert caller.whole_voice() == b""
    early = b""
    while caller.listening:
        event = caller._listen(hush, False)
        early = early or caller.whole_voice()
        if event:
            break
    assert event == "asked" and early == caller.voice


def test_a_whole_file_being_played_can_be_cut_off(config):
    speech = SpeechService(config)
    took = []

    def play():
        start = time.monotonic()
        took.append(speech._play_file(["sleep", "5"], capture_output=True, timeout=9).returncode)
        took.append(time.monotonic() - start)

    thread = threading.Thread(target=play)
    thread.start()
    while not speech._file_players:
        time.sleep(0.01)
    assert speech.interrupt_speech()["interrupted"]
    thread.join(3)
    assert took[0] != 0 and took[1] < 2


def test_what_was_still_being_made_is_not_played(config, monkeypatch):
    speech, played = SpeechService(config), []

    def make(text, on_chunk=None):
        speech.interrupt_speech()
        return SimpleNamespace(synth_mark=1.0, audio_path="x.wav", cached=True, played=False, error=None)

    monkeypatch.setattr(speech, "voice_route", lambda: ("gemini", ""))
    monkeypatch.setattr(speech, "_stream_player", lambda session: None)
    monkeypatch.setattr(speech, "synthesize", make)
    monkeypatch.setattr(speech, "_play_with_detail", lambda *a, **k: played.append(a) or {"played": True})
    assert speech.speak("hello").error == "speech interrupted" and not played


def test_the_lock_switch_is_the_one_plain_f2_allowed():
    from assistant.ladder import Ladder

    def press(lock):
        return Ladder._bare_f2([BindEntry("f2", False, False, "f2", lock=lock)])[0]

    assert press(False) and not press(True)


def test_a_voice_that_runs_on_is_dropped_and_asked_again():
    """The words were right and the sound was 44 s long for one short sentence."""
    from assistant import gemini_client as gc

    calls = []

    def message(seconds, last):
        part = SimpleNamespace(inline_data=SimpleNamespace(data=b"\1\0" * int(24000 * seconds), mime_type="audio/pcm;rate=24000"))
        return SimpleNamespace(usage_metadata=None, server_content=SimpleNamespace(
            model_turn=SimpleNamespace(parts=[part]), output_transcription=SimpleNamespace(text="Hello." if last else "", finished=False),
            interrupted=False, turn_complete=last, generation_complete=False))

    class Session:
        def __init__(self, seconds):
            self.seconds = seconds

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_): ...
        async def send_client_content(self, **_): ...

        async def receive(self):
            for n in range(self.seconds):
                yield message(1, n == self.seconds - 1)

    def connect(**_):
        calls.append(1)
        return Session(44 if len(calls) == 1 else 1)

    transport = object.__new__(gc._SdkTransport)
    transport._client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=connect)))
    transport._warm = gc._WarmLines()
    transport._voice_config = lambda voice: None
    made = transport.generate_audio("live", "Hello.", "Flare")
    assert len(calls) == 2 and len(made["pcm"]) == 48000


async def test_f2_also_stops_the_job_a_mistaken_call_began(her, monkeypatch):
    monkeypatch.setattr(her.speech, "interrupt_speech", lambda: None)
    now = time.monotonic()
    her._speaking_until, her._called_at = now + 5, now - 3
    mine, older = (SimpleNamespace(began=now - ago, stopped=False, task=None) for ago in (1, 90))
    her.helper.jobs = {1: older, 2: mine}
    assert (await her._lock_switch({}))["dismissed"]
    assert mine.stopped and not older.stopped
    her._speaking_until, her._called_at = time.monotonic() + 5, now - 60
    await her._lock_switch({})
    assert not older.stopped
    her.helper.jobs = {}


class Minds:
    """`Brain._ask` with set delays: seconds to answer, or None to fail at once."""

    def __init__(self, monkeypatch, **slow):
        from assistant import agent

        monkeypatch.setattr(agent.Brain, "LATE_S", 0.05)
        self.brain = agent.Brain([{"model": m, "url": agent.GOOGLE} for m in slow])
        self.asked, self.cancelled = [], []

        async def ask(one, messages, tools, patience):
            name = one["model"]
            self.asked.append(name)
            try:
                if slow[name] is None:
                    self.brain._rest[name] = time.monotonic() + 60
                    return None
                await asyncio.sleep(slow[name])
            except asyncio.CancelledError:
                self.cancelled.append(name)
                raise
            return {"role": "assistant", "content": name, "_by": name}

        self.brain._ask = ask

    async def think(self, tools=("a tool",)):
        return (await asyncio.wait_for(self.brain.think([{"role": "user", "content": "x"}], list(tools)), 2))["content"]


async def test_a_model_that_hangs_is_overtaken_and_rested(monkeypatch):
    minds = Minds(monkeypatch, stuck=30, quick=0.01)
    assert await minds.think() == "quick" and minds.cancelled == ["stuck"]
    assert await minds.think() == "quick" and minds.asked == ["stuck", "quick", "quick"]


async def test_nobody_else_is_asked_when_the_first_is_in_time(monkeypatch):
    minds = Minds(monkeypatch, first=0.01, second=0.01)
    assert await minds.think() == "first" and minds.asked == ["first"]


async def test_a_page_gets_longer_before_another_is_asked(monkeypatch):
    minds = Minds(monkeypatch, writing=0.2, other=0.01)
    assert await minds.think(tools=()) == "writing" and minds.asked == ["writing"]


async def test_one_that_fails_is_followed_by_the_next(monkeypatch):
    minds = Minds(monkeypatch, broken=None, fine=0.01)
    assert await minds.think() == "fine"


@pytest.mark.parametrize(("url", "fine"), [
    ("https://www.youtube.com", True), ("https://youtube.com/", True), ("http://youtube.com", False),
    ("https://youtube.com/redirect?q=secret", False), ("https://youtube.com.evil.example", False),
    ("https://www.reddit.com", False)])
def test_a_site_they_named_may_be_opened_at_its_front_door(url, fine):
    from assistant.agent import Work

    assert Work._named(SimpleNamespace(asked="Open YouTube and find me a talk on bees"), url) is fine


async def test_the_surest_is_brought_in_early_and_a_failure_is_replaced_at_once(monkeypatch):
    minds = Minds(monkeypatch, stuck=30, second=30, third=30, fourth=30, surest=0.03)
    assert await minds.think() == "surest" and minds.asked == ["stuck", "second", "surest"]
    minds = Minds(monkeypatch, stuck=30, broken=None, fine=0.01)
    monkeypatch.setattr(type(minds.brain), "LATE_S", 0.3)
    began = time.monotonic()
    assert await minds.think() == "fine" and time.monotonic() - began < 0.5


async def test_sending_her_away_takes_the_orb_away_too(her):
    her._caller = SimpleNamespace(listening=False)
    await her._emit_capture_state("armed", reason="request heard")      # thinking
    her._call_task = asyncio.create_task(asyncio.sleep(5))
    assert her._orb_up()
    assert (await her._lock_switch({}))["dismissed"] and not her._orb_up()


async def test_f2_is_about_her_while_the_orb_is_up_and_just_after(her):
    await her._emit_capture_state("open", reason="called by name")
    assert await her._lock_switch({}) == {"locked": True, "dismissed": True}
    assert await her._lock_switch({}) == {"locked": True, "dismissed": True}    # pressed twice
    await her._emit_capture_state("open", reason="called by name")
    await her._emit_capture_state("armed", reason="nothing asked")              # she left just before the press
    assert await her._lock_switch({}) == {"locked": True, "dismissed": True}
    her._left_at -= 10
    her._speaking_until = 0.0
    assert await her._lock_switch({}) == {"locked": False, "dismissed": False}
    assert await her._lock_switch({}) == {"locked": True, "dismissed": False}   # the lock itself has no wait
