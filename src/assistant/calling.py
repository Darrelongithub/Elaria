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


#: The microphone level (0 to 1, as `pactl` shows it) her ears were tuned at.
TUNED_AT = 0.69


def makeup(level: float | None) -> float:
    """How much louder to make the sound when something turned the microphone down.

    At 0.46 she heard 9 of 19 recorded calls, and all 19 with this. The level is
    a cube, as sound servers count it. Never quieter, and never more than 6 times:
    past that it is mostly noise.
    """
    return 1.0 if not level or level >= TUNED_AT else min(6.0, (TUNED_AT / level) ** 3)


def louder(frame: bytes, gain: float) -> bytes:
    if gain <= 1.01:
        return frame
    import numpy as np

    return np.clip(np.frombuffer(frame, "<i2").astype(np.float32) * gain, -32768, 32767).astype("<i2").tobytes()


class CallListener:
    #: Loudness of the cleaned sound that counts as a voice.
    VOICE_RMS = 0.004
    #: A hit needs this much voice around it: noise alone can fool the spotter.
    CALL_VOICE_S = 0.2
    #: Faint sounds over a humming room can look like her name. The quietest
    #: real call recorded peaked at 0.040; what set her off peaked under 0.023.
    CALL_PEAK = 0.025
    #: Frames between looks at the last second, and how much to keep before a hit.
    LOOK_EVERY, KEEP_S = 4, 2.0
    #: The end of her name, and her own tone, are not the request.
    TONE_S = 0.5
    #: How long to wait for the first word; the pause that ends a request; the most.
    FIRST_WORD_S, PAUSE_S, MOST_S = 8.0, 1.6, 60.0
    #: The pause that is enough once the words so far sound like a whole request.
    SHORT_PAUSE_S = 0.8
    #: And when they are, word for word, something she can do at once.
    KNOWN_PAUSE_S = 0.5
    #: People further off, or a television, are this much quieter than whoever
    #: is at the laptop. Without it a room with company never falls silent.
    FURTHER_OFF = 0.3
    #: A pause this long is worth turning into words while we wait for more.
    BREATH_S = 0.4
    #: Less voice than this is a cough.
    WORD_S = 0.3
    #: Too little to know a voice by, so her name is counted in.
    ENOUGH_S = 1.3

    def __init__(self, spotter, cleaner, *, threshold: float = 0.7, window_s: float = 1.0):
        self.spotter, self.cleaner = spotter, cleaner
        self.threshold, self._window = float(threshold), bytes_for(window_s)
        self.request = b""
        #: How loud the last speaker was, for `open` to know them again by.
        self.near = 0.0
        #: The last six seconds of the room, and how loud is loud in it.
        self._room: deque[float] = deque(maxlen=200)
        self._counted, self._bar = 0, self.STILL
        self.reset()

    def open(self, wait_s: float, *, near: float = 0.0, tone_s: float = 0.0) -> None:
        """The floor is theirs without a call: they were already talking to her.

        `near` is how loud they were; `tone_s` leaves room for a tone of hers.
        """
        self.forget()
        self.listening = True
        self._patience, self._tone, self._known = wait_s, tone_s, near

    @property
    def waited(self) -> float:
        return self._elapsed

    @property
    def spoke(self) -> bool:
        return self._said >= self.WORD_S

    def reset(self) -> None:
        self.listening = False
        self._patience, self._tone, self._known = self.FIRST_WORD_S, self.TONE_S, 0.0
        #: Set from outside when the words so far sound complete.
        self.complete = self.known = False
        self._began = 0.0
        self._before = bytearray()
        self._heard = bytearray()
        self._voice: deque[bool] = deque(maxlen=round(1.5 / FRAME_S))
        self._peaks: deque[float] = deque(maxlen=round(1.5 / FRAME_S))
        self._sent, self._open = None, False
        self._since = 0
        self._elapsed = self._said = self._silent = 0.0
        self._first = self._last = None
        self._straight_on = False
        self._levels: deque[float] = deque(maxlen=round(10 / FRAME_S))

    #: Cleaning can't make a sound louder, and her name must peak at CALL_PEAK
    #: to be looked at: with nothing over this, there is no call to miss.
    #: The room is 0.002 to 0.008 with people about, and 0.018 in heavy rain
    #: (2026-12-26). At 0.020 recorded calls were heard exactly as at 0.010.
    STILL = 0.020
    #: In a steady din only what stands out of it by this much can be a call,
    #: up to STILL_MOST (the quietest real call peaked at 0.040). On recorded
    #: calls in rain-level noise: 8 of 13 heard against 4 with the filter always
    #: on, a third less work, and no more false alarms (2026-12-26).
    STANDS_OUT, STILL_MOST = 2.0, 0.035
    #: Go on cleaning this long after a sound (longer than the 1.5 s a call is
    #: judged by), and go back this far before one: the filter needs a moment
    #: to know the room, and a name can start softly.
    HOLD_S, RUN_UP_S = 1.6, 0.5
    #: Seconds of stillness so far, and whether the filter is resting.
    _stillness, _asleep = 0.0, False

    def still(self, frame: bytes) -> bool:
        """Take in a frame of a still room, or False if it needs `feed`.

        Cleaning every frame all day cost a third of a core (2026-12-25).
        """
        level = frame_rms(frame)
        self._room.append(level)
        self._counted += 1
        if self._counted % 16 == 0 and len(self._room) >= 60:
            usual = sorted(self._room)[len(self._room) // 2]
            self._bar = max(self.STILL, min(self.STILL_MOST, self.STANDS_OUT * usual))
        self._stillness = 0.0 if self.listening or level >= self._bar else self._stillness + FRAME_S
        if self._stillness < self.HOLD_S:
            return False
        self._asleep = True
        self._peaks.append(0.0)
        self._wait(frame, False)
        return True

    def _run_up(self, size: int) -> None:
        """Clean what came just before the sound, as if it had never rested."""
        self._asleep = False
        past = bytes(self._before[-bytes_for(self.RUN_UP_S):])
        levels = [frame_rms(self.cleaner.feed(past[at:at + size])) for at in range(0, len(past), size)]
        for heard in (self._voice, self._peaks):
            for _ in range(min(len(heard), len(levels))):
                heard.pop()
        self._voice.extend(level >= self.VOICE_RMS for level in levels)
        self._peaks.extend(levels)

    def _speaking(self, frame: bytes) -> bool:
        if self._asleep:
            self._run_up(len(frame))
        level = frame_rms(self.cleaner.feed(frame))
        if not self.listening:
            self._peaks.append(level)
            return level >= self.VOICE_RMS
        if level >= self.VOICE_RMS:
            self._levels.append(level)
        # The speaker is the loud part of what was heard since her name.
        ranked = sorted(self._levels)
        near = ranked[int(len(ranked) * 0.9)] if len(ranked) >= 10 else 0.0
        self.near = near or self._known
        # They may have moved since last time, so that counts for half.
        return level >= max(self.VOICE_RMS, near * self.FURTHER_OFF,
                            self._known * self.FURTHER_OFF / 2)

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
                or sum(self._voice) * FRAME_S < self.CALL_VOICE_S
                or max(self._peaks) < self.CALL_PEAK):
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
        self._sent, self._open = None, False
        self._levels.clear()
        return "called"

    def _listen(self, frame: bytes, voice: bool) -> str | None:
        self._heard += frame
        self._elapsed += FRAME_S
        if self._elapsed <= self._tone:
            # Still talking when the tone is over: "Elaria, what time is it?"
            self._straight_on = voice or (self._straight_on and self._silent < 0.2)
            self._silent = 0.0 if voice else self._silent + FRAME_S
        elif voice:
            self._said += FRAME_S
            self._silent, self.complete, self.known = 0.0, False, False
            if self._first is None:
                self._began = self._elapsed
                straight = self._straight_on and self._elapsed <= self._tone + 0.25
                self._first = 0 if straight else len(self._heard) - len(frame)
            self._last = len(self._heard)
        else:
            self._silent += FRAME_S
        if self.spoke:
            pause = self.PAUSE_S if not self.complete else self.KNOWN_PAUSE_S if self.known else self.SHORT_PAUSE_S
            if self._silent >= pause or self._elapsed - self._began >= self.MOST_S:
                return self._finish("asked")
            return None
        if self._elapsed >= self._patience and self._silent >= self.WORD_S:
            return self._finish("nothing")
        if self._first is None or self._silent >= self.PAUSE_S:
            # A cough is not the start of a request, and a long wait is not kept.
            self._first = self._last = None
            self._said = 0.0
            if self._elapsed > self._tone + 0.25:
                del self._heard[:-bytes_for(1.0)]
        return None

    def _so_far(self) -> bytes:
        # A little either side, or the first and last sounds are clipped.
        pad = bytes_for(0.3)
        return bytes(self._heard[max(0, self._first - pad):self._last + pad])

    def _to_judge(self, heard: bytes) -> bytes:
        """What the voice lock listens to: her name too, if that was all they said."""
        short = self._said < self.ENOUGH_S
        return (bytes(self._before[-bytes_for(1.2):]) if short else b"") + heard

    def whole_voice(self) -> bytes:
        """What will be judged if they are done now, or b"" while they talk."""
        # `_so_far` keeps 0.3 s after the last sound: from then on it stands still.
        if not self.listening or not self.spoke or self._silent < 0.33:
            return b""
        return self._to_judge(self._so_far())

    def early_voice(self) -> bytes:
        """Enough of the request to judge the voice while they talk, or b""."""
        if not self.listening or self._said < self.WORD_S or (
                self._said < self.ENOUGH_S and self._silent < self.BREATH_S):
            return b""
        return self._to_judge(self._so_far())

    def fresh(self) -> list[bytes | None]:
        """What was said since the last time this was asked; None marks a pause."""
        if not self.listening or self._last is None:
            return []
        out: list[bytes | None] = []
        if not self._open and (self._sent is None or self._last > self._sent):
            pad = bytes_for(0.3)
            self._sent = (max(0, self._first - pad) if self._sent is None
                          else max(self._sent, self._last - pad))
            self._open = True
        if self._open:
            out.append(bytes(self._heard[self._sent:]))
            self._sent = len(self._heard)
            if self._silent >= self.BREATH_S:
                out.append(None)
                self._open = False
        return out

    def _finish(self, event: str) -> str:
        if event == "asked":
            self.request = self._so_far()
            self.voice = self._to_judge(self.request)
        self.reset()
        return event

    def forget(self) -> None:
        """Drop everything, finished request included."""
        self.request = self.voice = b""
        self.reset()

    voice: bytes = b""
