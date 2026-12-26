"""Her voice, a little lower or slower, made on this laptop just before it is heard.

The rendered sound is never changed on disk: only what goes to the speakers is.
`pitch` is in semitones (below 0 is lower); `pace` is 1.0 as she was made, less is slower.
"""
from __future__ import annotations

import numpy as np

PITCH, PACE = (-6.0, 4.0), (0.7, 1.3)


def tidy(pitch, pace) -> tuple[float, float]:
    pitch, pace = float(pitch), float(pace)
    if pitch != pitch or pace != pace:
        raise ValueError("not a number")
    return round(min(max(pitch, PITCH[0]), PITCH[1]), 2), round(min(max(pace, PACE[0]), PACE[1]), 3)


class Shade:
    """16-bit mono in, 16-bit mono out, a piece at a time. `end()` gives what is left."""

    def __init__(self, pitch: float = 0.0, pace: float = 1.0, rate: int = 24000):
        pitch, pace = tidy(pitch, pace)
        self.step = 2 ** (pitch / 12)               # reading slower lowers the voice, and slows it
        self.stretch = self.step / pace             # what is left to do to the length
        self.plain = pitch == 0 and pace == 1
        self._hop, self._seek = int(rate * 0.015), int(rate * 0.008)
        self._odd = b""
        self._in = np.zeros(0, np.float32)
        self._at, self._last, self._tail = 0.0, None, np.zeros(self._hop, np.float32)
        self._rest, self._phase = np.zeros(1, np.float32), 1.0
        ramp = np.arange(self._hop, dtype=np.float32) / self._hop
        self._up = 0.5 - 0.5 * np.cos(np.pi * ramp)

    def feed(self, pcm: bytes) -> bytes:
        if self.plain:
            return pcm
        pcm = self._odd + pcm
        whole = len(pcm) // 2 * 2
        self._odd = pcm[whole:]
        return self._resample(self._longer(np.frombuffer(pcm[:whole], "<i2").astype(np.float32)))

    def end(self) -> bytes:
        if self.plain:
            return b""
        out = self._longer(np.zeros(self._seek * 2 + self._hop * 3, np.float32))
        return self._resample(np.concatenate([out, np.zeros(3, np.float32)]))

    def _longer(self, new: np.ndarray) -> np.ndarray:
        """Overlapping slices laid closer or further apart, each lined up with the one before."""
        if abs(self.stretch - 1) < 0.01:
            return new
        hop, seek, made = self._hop, self._seek, []
        self._in = np.concatenate([self._in, new])
        while int(self._at) + seek + 2 * hop <= len(self._in):
            begin = int(self._at)
            if self._last is not None:
                low = max(0, begin - seek)
                want = self._in[self._last: self._last + hop]
                field = self._in[low: begin + seek + hop]
                match = np.correlate(field, want, "valid")
                power = np.convolve(field * field, np.ones(hop, np.float32), "valid")
                begin = low + int(np.argmax(match / np.sqrt(power + 1.0)))
            piece = self._in[begin: begin + 2 * hop]
            made.append(self._tail + piece[:hop] * (self._up if self._last is not None else 1))
            self._tail = piece[hop:] * (1 - self._up)
            self._last = begin + hop
            self._at += hop / self.stretch
        drop = min(int(self._at) - seek, self._last or 0)
        if drop > 0:
            self._in, self._at, self._last = self._in[drop:], self._at - drop, self._last - drop
        return np.concatenate(made) if made else np.zeros(0, np.float32)

    def _resample(self, new: np.ndarray) -> bytes:
        line = np.concatenate([self._rest, new])
        spots = np.arange(self._phase, len(line) - 2, self.step)
        if not len(spots):
            self._rest = line
            return b""
        i = spots.astype(int)
        t = (spots - i).astype(np.float32)
        a, b, c, d = line[i - 1], line[i], line[i + 1], line[i + 2]
        out = b + 0.5 * t * (c - a + t * (2 * a - 5 * b + 4 * c - d + t * (3 * (b - c) + d - a)))
        then = spots[-1] + self.step
        cut = max(0, min(int(then) - 1, len(line) - 1))
        self._rest, self._phase = line[cut:], then - cut
        return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()


def shaded(pcm: bytes, rate: int, pitch: float, pace: float) -> bytes:
    shade = Shade(pitch, pace, rate)
    return shade.feed(pcm) + shade.end()
