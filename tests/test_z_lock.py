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
