"""Call her, get a tone, take your time. Then the voice lock.

The owner's design (2026-12-24): anybody's "Elaria" gets her attention; whose
voice it was decides whether the request is acted on. So nothing here grants
anything. It turns frames into three events, and `Daemon` does the rest:

    called   her name was heard: play the tone, the floor is theirs
    asked    they spoke and finished: `request` holds the audio, unverified
    nothing  they said nothing

Two ears. The raw sound goes to the name spotter, the voice check and the
transcriber, which all do worse on cleaned sound (measured). The cleaned sound
only answers "is somebody talking?", which raw sound cannot in a noisy room.
Audio lives in RAM and is dropped at every exit.
"""
from __future__ import annotations

from collections import deque

from .capture import frame_rms
from .wake_buffers import bytes_for

FRAME_S = 0.03


class CallListener:
    #: Loudness of the cleaned sound that counts as a voice.
    VOICE_RMS = 0.004
    #: A hit needs this much voice around it: noise alone can fool the spotter.
    CALL_VOICE_S = 0.2
    #: Frames between looks at the last second, and how much to keep before a hit.
    LOOK_EVERY, KEEP_S = 4, 2.0
    #: The end of her name, and her own tone, are not the request.
    TONE_S = 0.5
    #: How long to wait for the first word; the pause that ends a request; the most.
    FIRST_WORD_S, PAUSE_S, MOST_S = 8.0, 1.6, 30.0
    #: People further off, or a television, are this much quieter than whoever
    #: is at the laptop. Without it a room with company never falls silent.
    FURTHER_OFF = 0.3
    #: Less voice than this is a cough.
    WORD_S = 0.3
    #: Too little to know a voice by, so her name is counted in.
    ENOUGH_S = 1.3

    def __init__(self, spotter, cleaner, *, threshold: float = 0.7, window_s: float = 1.0):
        self.spotter, self.cleaner = spotter, cleaner
        self.threshold, self._window = float(threshold), bytes_for(window_s)
        self.request = b""
        self.reset()

    def reset(self) -> None:
        self.listening = False
        self._before = bytearray()
        self._heard = bytearray()
        self._voice: deque[bool] = deque(maxlen=round(1.5 / FRAME_S))
        self._since = 0
        self._elapsed = self._said = self._silent = 0.0
        self._first = self._last = None
        self._straight_on = False
        self._levels: deque[float] = deque(maxlen=round(10 / FRAME_S))

    def _speaking(self, frame: bytes) -> bool:
        level = frame_rms(self.cleaner.feed(frame))
        if not self.listening:
            return level >= self.VOICE_RMS
        if level >= self.VOICE_RMS:
            self._levels.append(level)
        # The speaker is the loud part of what was heard since her name.
        ranked = sorted(self._levels)
        near = ranked[int(len(ranked) * 0.9)] if len(ranked) >= 10 else 0.0
        return level >= max(self.VOICE_RMS, near * self.FURTHER_OFF)

    def feed(self, frame: bytes) -> str | None:
        voice = self._speaking(frame)
        return self._listen(frame, voice) if self.listening else self._wait(frame, voice)

    def _wait(self, frame: bytes, voice: bool) -> str | None:
        self._before += frame
        del self._before[:-bytes_for(self.KEEP_S)]
        self._voice.append(voice)
        self._since += 1
        # No voice, no look: this is also what keeps an all-day ear cheap.
        if (self._since < self.LOOK_EVERY or len(self._before) < self._window
                or sum(self._voice) * FRAME_S < self.CALL_VOICE_S):
            return None
        self._since = 0
        if self.spotter.score_window(bytes(self._before[-self._window:])) < self.threshold:
            return None
        self.listening = True
        self.request = b""
        self._elapsed = self._said = self._silent = 0.0
        self._first = self._last = None
        self._straight_on = False
        self._heard = bytearray()
        self._levels.clear()
        return "called"

    def _listen(self, frame: bytes, voice: bool) -> str | None:
        self._heard += frame
        self._elapsed += FRAME_S
        if self._elapsed <= self.TONE_S:
            # Still talking when the tone is over: "Elaria, what time is it?"
            self._straight_on = voice or (self._straight_on and self._silent < 0.2)
            self._silent = 0.0 if voice else self._silent + FRAME_S
        elif voice:
            self._said += FRAME_S
            self._silent = 0.0
            if self._first is None:
                straight = self._straight_on and self._elapsed <= self.TONE_S + 0.25
                self._first = 0 if straight else len(self._heard) - len(frame)
            self._last = len(self._heard)
        else:
            self._silent += FRAME_S
        spoke = self._said >= self.WORD_S
        if (spoke and self._silent >= self.PAUSE_S) or self._elapsed >= self.MOST_S:
            return self._finish("asked" if spoke else "nothing")
        if not spoke and self._elapsed >= self.FIRST_WORD_S and self._silent >= self.WORD_S:
            return self._finish("nothing")
        return None

    def _finish(self, event: str) -> str:
        if event == "asked":
            # A little either side, or the first and last sounds are clipped.
            pad = bytes_for(0.3)
            heard = bytes(self._heard[max(0, self._first - pad):self._last + pad])
            short = self._said < self.ENOUGH_S
            self.request = heard
            #: What the voice lock listens to.
            self.voice = (bytes(self._before[-bytes_for(1.2):]) if short else b"") + heard
        self.reset()
        return event

    def forget(self) -> None:
        """Drop everything, finished request included."""
        self.request = self.voice = b""
        self.reset()

    voice: bytes = b""
