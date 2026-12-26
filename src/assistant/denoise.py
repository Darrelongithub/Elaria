"""Takes the room out of the microphone: speech stays, fans and traffic go.

GTCRN (MIT, Xiaobin Rong, 2024), a 0.5 MB streaming network on this laptop's
CPU. 16 kHz mono s16 in, the same number of bytes out, 32 ms late. If the
model is missing the audio passes through untouched: a noisy ear beats none.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

MODEL = Path(__file__).resolve().parents[2] / "models" / "gtcrn_simple.onnx"
MODEL_SHA256 = "b4718df6228e7bdf1a8a435cf98f838636eb2fd331acabf86ba87c5192ebcb87"
_HOP, _SIZE = 256, 512


class Denoiser:
    """One continuous stream. Give every microphone its own."""

    def __init__(self, path: str | Path = MODEL):
        self.why_not = ""
        self._session = None
        try:
            import numpy as np
            import onnxruntime

            blob = Path(path).read_bytes()
            if hashlib.sha256(blob).hexdigest() != MODEL_SHA256:
                raise ValueError("the noise model is not the one this was built with")
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = options.inter_op_num_threads = 1
            self._session = onnxruntime.InferenceSession(
                blob, options, providers=["CPUExecutionProvider"])
            self._window = np.sqrt(np.hanning(_SIZE + 1)[:-1]).astype(np.float32)
        except Exception as exc:
            self.why_not = f"{type(exc).__name__}: {exc}"[:160]
        self.reset()

    @property
    def available(self) -> bool:
        return self._session is not None

    def reset(self) -> None:
        """Forget the audio so far."""
        if self._session is None:
            return
        import numpy as np

        self._waiting = b""
        self._ready = b"\0" * (_HOP * 2)            # so output never runs dry
        self._past = np.zeros(_SIZE, np.float32)
        self._tail = np.zeros(_HOP, np.float32)
        self._state = {"conv_cache": np.zeros((2, 1, 16, 16, 33), np.float32),
                       "tra_cache": np.zeros((2, 3, 1, 1, 16), np.float32),
                       "inter_cache": np.zeros((2, 1, 33, 16), np.float32)}

    def feed(self, pcm: bytes) -> bytes:
        if self._session is None:
            return pcm
        import numpy as np

        self._waiting += pcm
        while len(self._waiting) >= _HOP * 2:
            hop = np.frombuffer(self._waiting[:_HOP * 2], "<i2").astype(np.float32) / 32768
            self._waiting = self._waiting[_HOP * 2:]
            self._past = np.concatenate([self._past[_HOP:], hop])
            spec = np.fft.rfft(self._past * self._window)
            mix = np.stack([spec.real, spec.imag], -1).astype(np.float32)[None, :, None, :]
            out, conv, tra, inter = self._session.run(None, {"mix": mix, **self._state})
            self._state = {"conv_cache": conv, "tra_cache": tra, "inter_cache": inter}
            wave = np.fft.irfft(out[0, :, 0, 0] + 1j * out[0, :, 0, 1]) * self._window
            done, self._tail = wave[:_HOP] + self._tail, wave[_HOP:].astype(np.float32)
            self._ready += (np.clip(done, -1, 0.99997) * 32768).astype("<i2").tobytes()
        # The first few frames can come up short while a hop fills.
        short = max(0, len(pcm) - len(self._ready))
        given = b"\0" * short + self._ready[:len(pcm) - short]
        self._ready = self._ready[len(pcm) - short:]
        return given
