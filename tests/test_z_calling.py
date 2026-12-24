"""Anyone can call her; she waits for them; only the owner is answered."""
from __future__ import annotations

import array
import asyncio
import math

import pytest

from assistant.calling import FRAME_S, CallListener
from assistant.daemon import Daemon
from assistant.denoise import MODEL, Denoiser


def tone(level, n=480):
    return array.array("h", (int(level * math.sin(i * 0.3)) for i in range(n))).tobytes()


NAME, TALK, HUM = tone(5000), tone(3000), tone(120)


class Spotter:
    def score_window(self, pcm):
        return 0.9 if max(array.array("h", pcm)) > 4500 else 0.1


class Plain:
    def feed(self, pcm):
        return pcm


def play(frames):
    caller, events = CallListener(Spotter(), Plain()), []
    for n, frame in enumerate(frames):
        event = caller.feed(frame)
        if event:
            events.append((event, round(n * FRAME_S, 1)))
    return caller, events


def seconds(frame, s):
    return [frame] * round(s / FRAME_S)


CALL = seconds(HUM, 2) + seconds(NAME, 0.6)


def test_after_her_name_there_is_time_to_think_and_to_pause():
    talk = seconds(HUM, 5) + seconds(TALK, 1) + seconds(HUM, 1.2) + seconds(TALK, 1)
    caller, events = play(CALL + talk + seconds(HUM, 3))
    assert [e for e, _ in events] == ["called", "asked"]
    assert events[1][1] == pytest.approx(2.6 + 8.2 + 1.6, abs=0.2)
    assert len(caller.request) / 32000 == pytest.approx(3.2 + 0.6, abs=0.1)     # both halves


def test_a_request_in_the_same_breath_keeps_its_first_words():
    caller, events = play(CALL + seconds(TALK, 2) + seconds(HUM, 3))
    assert [e for e, _ in events] == ["called", "asked"]
    assert len(caller.request) / 32000 >= 2.2
    assert max(array.array("h", caller.request[-3200:])) < 3000


def test_people_talking_further_off_do_not_keep_her_listening():
    others = seconds(tone(600), 12)
    _, events = play(CALL + seconds(TALK, 2) + others)
    assert [e for e, _ in events][:2] == ["called", "asked"]
    assert events[1][1] == pytest.approx(2.6 + 2 + 1.6, abs=0.3)


def test_silence_after_her_name_ends_quietly_and_she_can_be_called_again():
    caller, events = play(CALL + seconds(HUM, 10) + CALL)
    assert [e for e, _ in events] == ["called", "nothing", "called"]
    assert caller.request == b""


def test_noise_that_fools_the_spotter_is_not_a_call_without_a_voice():
    class Deaf(Plain):
        def feed(self, pcm):
            return b"\0" * len(pcm)

    caller = CallListener(Spotter(), Deaf())
    assert not any(caller.feed(f) for f in CALL * 3)


@pytest.fixture
def daemon(config, monkeypatch):
    d = Daemon(config)
    d.asked, d.sent, d.tones = [], [], []

    async def ask(params):
        d.asked.append(params["text"])

    async def words(session_id, pcm, line=None):
        d.sent.append(pcm)
        return "what time is it", None

    async def chime(*, yes=True):
        d.tones.append(yes)

    async def line(called):
        assert await called

    d._ask, d._wake_words, d._wake_chime, d._wake_line = ask, words, chime, line
    yield d
    d.store.close()


@pytest.mark.parametrize("score, answered", [(0.5, True), (0.05, False), (None, False)])
def test_the_voice_lock_is_on_the_request_not_the_call(daemon, score, answered):
    class Scorer:
        def score_owner(self, pcm):
            return score

    daemon.wake_guard.scorer = Scorer()

    async def go():
        caller = CallListener(Spotter(), Plain())
        for frame in CALL + seconds(HUM, 1) + seconds(TALK, 2) + seconds(HUM, 2):
            await daemon._call_feed(caller, frame)
        await daemon._call_task

    asyncio.run(go())
    assert daemon.tones == ([True] if answered else [True, False])
    assert daemon.asked == (["what time is it"] if answered else [])
    assert bool(daemon.sent) is answered            # a stranger's audio goes nowhere


def test_the_cleaner_is_steady_and_a_missing_model_changes_nothing(tmp_path):
    missing = Denoiser(tmp_path / "none.onnx")
    assert not missing.available and missing.feed(TALK) == TALK
    if not MODEL.exists():
        pytest.skip("noise model not installed")
    cleaner = Denoiser()
    out = [cleaner.feed(HUM) for _ in range(100)]
    assert all(len(frame) == len(HUM) for frame in out)
    assert max(array.array("h", b"".join(out[60:]))) < 60


def test_learning_her_name_keeps_only_takes_with_a_voice_and_keeps_them_private(config):
    from assistant.cli import _hotword_learn

    takes = iter([TALK * 70, b"\0" * 960 * 70])
    assert _hotword_learn(config, record=lambda config, s: next(takes),
                          ask=lambda text: "", takes=2) in (0, 1)
    folder = config.data_dir / "persona" / "name-takes"
    assert folder.stat().st_mode & 0o777 == 0o700
    assert len(list(folder.glob("*.wav"))) <= 1
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in folder.glob("*.wav"))
