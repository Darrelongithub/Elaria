"""An all-day ear that costs next to nothing while nobody speaks."""
import array
import asyncio
import random
from types import SimpleNamespace

import pytest

from assistant.calling import CallListener, louder, makeup
from assistant.daemon import Daemon
from assistant.listener import is_swahili
from assistant.tts import SpeechService

_R = random.Random(4)


def frames(seconds, loud):
    return [array.array("h", (_R.randint(-loud, loud) for _ in range(480))).tobytes() for _ in range(int(seconds / 0.03))]


class Cleaner:
    def __init__(self):
        self.fed = []

    def feed(self, frame):
        self.fed.append(frame)
        return frame


class Spotter:
    def __init__(self):
        self.looks = 0

    def score_window(self, pcm):
        self.looks += 1
        return 1.0


def test_a_still_room_is_not_cleaned():
    ear = CallListener(Spotter(), Cleaner())
    for frame in frames(4, 60):
        ear.still(frame) or ear.feed(frame)
    assert len(ear.cleaner.fed) * 0.03 <= ear.HOLD_S + 0.03 and not ear.spotter.looks


def test_the_first_sound_wakes_it_with_a_run_up_and_nothing_is_missed():
    ear = CallListener(Spotter(), Cleaner())
    hush, call = frames(4, 60), frames(1, 6000)
    for frame in hush:
        ear.still(frame) or ear.feed(frame)
    before = len(ear.cleaner.fed)
    assert not ear.still(call[0])
    ear.feed(call[0])
    assert b"".join(ear.cleaner.fed[before:]) == b"".join(hush)[-int(ear.RUN_UP_S * 32000):] + call[0]
    assert any(not ear.still(f) and ear.feed(f) == "called" for f in call[1:])


def test_it_never_rests_while_they_have_the_floor():
    ear = CallListener(Spotter(), Cleaner())
    ear.open(8.0)
    assert not any(ear.still(frame) for frame in frames(3, 10))


def test_a_soft_start_counts_as_part_of_the_call():
    ear = CallListener(Spotter(), Cleaner())
    for frame in frames(4, 60) + frames(0.3, 500):       # murmured: under STILL, but a voice
        ear.still(frame) or ear.feed(frame)
    assert ear._asleep
    loud = frames(0.03, 6000)[0]
    assert not ear.still(loud)
    ear.feed(loud)
    assert sum(ear._voice) >= 10 and len(ear._voice) == len(ear._peaks)


@pytest.mark.parametrize(("text", "is_it"), [
    ("Sawa, nimefungua.", True), ("Hata haijafika hapo, lakini tutaona kesho.", True), ("Hiyo ni lugha gani tena?", True),
    ("Your school mail is open.", False), ("The amended analysis is in the animal folder.", False), ("Muted.", False),
    ("Playing Mambo Number Five.", False), ("Say hi to Wanjiku na Otieno for me when you see them.", False)])
def test_kiswahili_is_told_from_english(text, is_it):
    assert is_swahili(text) is is_it


@pytest.mark.parametrize(("heard", "fine"), [
    (" Sawa ni me fungua", True), ("Hapana, siwezi kufanya hivyo.", False), ("Sawa", False), ("", False)])
def test_a_swahili_reply_is_checked_by_ears_that_know_it(config, heard, fine):
    ears = SimpleNamespace(available=True, hear_swahili=lambda pcm, rate: heard, hear=lambda *a, **k: "sauer lemme fengua")
    speech = SpeechService(config, listener=ears)
    assert speech._render_verdict("Sawa, nimefungua.", {"pcm": b"x", "transcription": "", "sample_rate": 24000})[0] is fine


def test_a_microphone_turned_down_is_made_up_for():
    assert makeup(None) == makeup(0.69) == makeup(1.0) == 1.0
    assert 3.3 < makeup(0.46) < 3.4 and makeup(0.05) == 6.0
    loud = louder(b"\x00\x40\x10\x00", 3.0)
    assert loud == b"\xff\x7f\x30\x00"              # clipped, never wrapped round
    assert louder(b"\x01\x00", 1.0) == b"\x01\x00"


async def test_her_ears_follow_the_microphone_level(config, monkeypatch):
    d = Daemon(config)
    monkeypatch.setattr("assistant.desk.run_command", lambda argv, *a: (0, "Volume: front-left: 30069 /  46% / -20.30 dB"))
    task = asyncio.create_task(d._mic_level_loop("mic"))
    for _ in range(100):
        await asyncio.sleep(0.02)
        if d._mic_gain > 1:
            break
    task.cancel()
    d.store.close()
    assert 3.3 < d._mic_gain < 3.4


def test_a_finished_press_gives_the_microphone_back(config):
    """She ignored her name from the first push-to-talk until a restart."""
    d = Daemon(config)
    d._speaking_until = 0.0
    d._ptt_session_id, d._ptt_released_at = "one", None
    assert d._wake_capture_busy() == "ptt"          # just pressed
    d._ptt_released_at = 5.0
    d._ptt_finishing = {"one"}
    assert d._wake_capture_busy() == "ptt"          # still being written down
    d._ptt_finishing = set()
    assert d._wake_capture_busy() is None
    d._ptt_released_at, d._ptt_results = None, {"one": {}}
    assert d._wake_capture_busy() is None           # ended by itself
    d.store.close()


def test_steady_rain_is_not_a_call_but_a_call_over_it_is():
    ear = CallListener(Spotter(), Cleaner())
    for frame in frames(12, 1000):                  # 0.018 all the time
        ear.still(frame) or ear.feed(frame)
    assert ear._asleep and len(ear.cleaner.fed) * 0.03 < 6
    assert any(not ear.still(f) and ear.feed(f) == "called" for f in frames(1, 3000))


def test_the_bar_never_passes_the_quietest_real_call():
    ear = CallListener(Spotter(), Cleaner())
    for frame in frames(12, 9000):
        ear.still(frame) or ear.feed(frame)
    assert ear._bar == ear.STILL_MOST < 0.040
