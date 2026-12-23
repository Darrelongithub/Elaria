"""The microphone hears you from the key press, and knows a quiet room from speech."""
from __future__ import annotations

import asyncio
import random
import struct

import pytest

from assistant.capture import EarlyFrames
from assistant.hotword import match_wake
from assistant.transcribe import SilenceLadder


def frame(level: float, rng) -> bytes:
    return struct.pack("<480h", *(int(rng.gauss(0, level * 32768)) for _ in range(480)))


class Source:
    def __init__(self, count, error=None):
        self.count, self.error = count, error

    async def frames(self):
        for i in range(self.count):
            yield bytes([i])
        if self.error:
            raise self.error


def test_frames_spoken_before_anyone_reads_are_kept_in_order():
    async def run():
        early = EarlyFrames(Source(5))
        await asyncio.sleep(0.02)               # the connection is still opening
        early.halt()
        await asyncio.sleep(0)
        kept = []
        while early.waiting():
            kept.append(early.take())
        await early.aclose()
        return kept
    assert asyncio.run(run()) == [bytes([i]) for i in range(5)]


def test_a_broken_microphone_is_still_an_error_after_the_good_frames():
    async def run():
        early, got = EarlyFrames(Source(2, OSError("gone"))), []
        with pytest.raises(OSError, match="gone"):
            async for item in early:
                got.append(item)
        return got
    assert len(asyncio.run(run())) == 2


def longest_silence(levels, **kw):
    rng = random.Random(1)
    ladder, longest = SilenceLadder(1000.0, **kw), 0.0
    for level in levels:
        ladder.observe(frame(level, rng), 0.03)
        longest = max(longest, ladder._silent_s)
    return longest


def test_a_noisy_room_is_silence():
    assert longest_silence([0.013] * 400) > 10      # louder than the fixed 0.01 gate


def test_speech_in_a_noisy_room_is_still_speech():
    talking = ([0.08] * 25 + [0.013] * 8) * 12
    assert longest_silence([0.013] * 60 + talking) < 2.5


def test_steady_loud_speech_never_becomes_the_room():
    assert longest_silence(([0.06] * 28 + [0.02] * 5) * 15) < 1.0


@pytest.mark.parametrize("heard,rest", [
    ("Ellaria what day is it", "what day is it"), ("Hilaria, status", "status"),
    ("Elijah, what time is it?", "what time is it?"), ("hey Ilaria, cost", "cost")])
def test_misheard_name_still_reaches_her(heard, rest):
    assert match_wake(heard).remainder == rest


@pytest.mark.parametrize("text", ["Elijah is my cousin", "Hilaria sent the notes",
                                  "tell Elijah, please", "Ellarians are odd"])
def test_other_people_are_not_her(text):
    assert match_wake(text) is None


def test_her_own_name_does_not_mute_her():
    from assistant.listener import same_speech

    assert same_speech("Elaria changed today.", "Alaria changed today.")[0]
    assert not same_speech("Darrel changed today.", "Alaria changed today.")[0]


@pytest.mark.parametrize("said,heard", [
    ("The meeting is on Thursday.", "The meeting is on Tuesday."),
    ("I moved the file.", "I removed the file."), ("I can send it.", "I can't send it."),
    ("It's 6 AM.", "It's 6 PM."), ("Pay 50 now.", "Pay 15 now.")])
def test_a_different_meaning_is_never_the_same_speech(said, heard):
    from assistant.listener import same_speech

    assert not same_speech(said, heard)[0]


def test_a_live_session_that_never_opens_or_closes_costs_seconds(monkeypatch):
    from assistant import gemini_client as gc

    monkeypatch.setattr(gc, "LIVE_CONNECT_S", 0.05)
    monkeypatch.setattr(gc, "LIVE_CLOSE_S", 0.05)

    class Stuck:
        def __init__(self, opens):
            self.opens = opens

        async def __aenter__(self):
            if not self.opens:
                await asyncio.sleep(60)
            return "session"

        async def __aexit__(self, *_):
            await asyncio.sleep(60)

    async def use(opens):
        async with gc._live_session(Stuck(opens)) as session:
            return session

    assert asyncio.run(asyncio.wait_for(use(True), 2)) == "session"
    with pytest.raises(gc.LiveStalled):
        asyncio.run(asyncio.wait_for(use(False), 2))


def test_her_voice_has_its_own_rate_limit(config, tmp_path):
    from assistant import gemini_client as gc
    from assistant.store import Store

    store = Store(tmp_path / "r.db")
    client = gc.GeminiClient(config, store)
    assert gc.quota_family("gemini-3.8-live") == "voice-live"
    assert gc.quota_family("gemini-3.5-transcribe-live") == "transcribe-live"
    assert client._limiter._rpm("gemini-3.8-live") == gc.VOICE_LIVE_RPM
    assert client._limiter._rpm("gemini-3.8-flash") <= 5
    store.close()
