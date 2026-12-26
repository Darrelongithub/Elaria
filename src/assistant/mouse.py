"""A mouse of her own, for apps that don't name their buttons.

She reads the words in one window, goes to the ones asked for and clicks once.
The pointer is a virtual device made for that click and removed after it. Before
clicking it is checked that the pointer arrived and that the right window is in
front; afterwards the window is looked at again, so she can say what happened.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import struct
import subprocess
import time
from pathlib import Path

DEVICE = Path("/dev/uinput")
_MOST = 65_535
_SYN, _KEY, _ABS, _LEFT = 0, 1, 3, 0x110
_SET_EV, _SET_KEY, _SET_ABS = 0x40045564, 0x40045565, 0x40045567
_SETUP, _ABS_SETUP, _CREATE, _DESTROY = 0x405C5503, 0x401C5504, 0x5501, 0x5502


def available() -> bool:
    return os.access(DEVICE, os.W_OK)


class Mouse:
    """`with Mouse() as m: m.go(0.5, 0.5); m.click()`; places are parts of the whole desktop."""

    def __enter__(self) -> Mouse:
        self._out = os.open(DEVICE, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            for what, value in ((_SET_EV, _KEY), (_SET_EV, _ABS), (_SET_KEY, _LEFT), (_SET_ABS, 0), (_SET_ABS, 1)):
                fcntl.ioctl(self._out, what, value)
            for axis in (0, 1):
                fcntl.ioctl(self._out, _ABS_SETUP, struct.pack("<Hxx6i", axis, 0, 0, _MOST, 0, 0, 0))
            fcntl.ioctl(self._out, _SETUP, struct.pack("<HHHH80sI", 3, 0x1, 0x1, 1, b"elaria-mouse", 0))
            fcntl.ioctl(self._out, _CREATE)
        except BaseException:
            os.close(self._out)
            raise
        time.sleep(0.4)         # the desktop needs a moment to notice it
        return self

    def __exit__(self, *_) -> None:
        with contextlib.suppress(OSError):
            fcntl.ioctl(self._out, _DESTROY)
        os.close(self._out)

    def _send(self, *events: tuple[int, int, int]) -> None:
        for kind, code, value in (*events, (_SYN, 0, 0)):
            os.write(self._out, struct.pack("@llHHi", 0, 0, kind, code, value))

    def go(self, across: float, down: float) -> None:
        self._send(*((_ABS, axis, round(min(max(part, 0.0), 1.0) * _MOST)) for axis, part in enumerate((across, down))))
        time.sleep(0.08)

    def click(self) -> None:
        self._send((_KEY, _LEFT, 1))
        time.sleep(0.05)
        self._send((_KEY, _LEFT, 0))


def photo(window: dict) -> bytes:
    """One window as it is on the screen now, as PNG, never saved."""
    (x, y), (w, h) = window["at"], window["size"]
    return subprocess.run(["grim", "-l", "1", "-g", f"{x},{y} {w}x{h}", "-"], capture_output=True, timeout=10, check=True).stdout
