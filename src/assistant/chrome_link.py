"""Working in the user's normal Chrome, where they are already signed in.

Chrome won't let a program drive the everyday profile, so a small extension
(`browser/elaria-chrome`) opens a tab of its own and passes on what this file
asks, for that tab only. It talks through Chrome's native messaging to
`python -m assistant.chrome_link`, which hands the words to the daemon over a
private socket. All the rules stay in `browser.py`; the extension decides nothing.

She has no way to see or touch the tabs the user opened.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import struct
import sys
import threading
from pathlib import Path

from .browser import Browser, Refused

NAME = "com.elaria.chrome"
EXTENSION_ID = "mienkajdmpbpeodpgmcmdhmnlejehifg"
MOST = 64 * 1024 * 1024


class SignedInBrowser(Browser):
    """The same page, the same rules, in a tab of the user's own Chrome."""

    signed_in = True

    def __init__(self, line: Path, **more):
        super().__init__(line.parent, **more)
        self.line = line
        self.taken = False
        self._server = None
        self._writer: asyncio.StreamWriter | None = None
        self._tab = False

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    @property
    def running(self) -> bool:
        return self.connected and self._tab

    async def listen(self) -> None:
        self.line.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._joined, path=str(self.line), limit=MOST)
        # Not a umask: that is the whole process's, and other threads are making
        # files now. `_joined` turns away other users in the meantime.
        self.line.chmod(0o600)

    async def _joined(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _pid, uid, _gid = struct.unpack("3i", writer.get_extra_info("socket").getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid() or self.connected:      # one Chrome at a time
            writer.close()
            return
        self._writer = writer
        try:
            while line := await reader.readline():
                with contextlib.suppress(ValueError):
                    heard = json.loads(line)
                    if heard.get("gone"):
                        self._tab, self.taken = False, self.taken or heard["gone"] == "user"
                        self._over()
                    else:
                        self._heard(heard)
        except (OSError, ValueError):
            pass
        finally:
            self._writer, self._tab = None, False
            self._over()
            writer.close()

    def _send(self, asked: dict) -> None:
        self._writer.write(json.dumps(asked).encode() + b"\n")

    async def start(self) -> None:
        if self.running:
            return
        if self.taken:
            raise Refused("the user stopped you using Chrome. Leave the browser alone and say so")
        if not self.connected:
            raise Refused("Chrome isn't open, or Elaria's extension isn't in it. Try the laptop command "
                          "\"open chrome\" once, then this again; if it still fails, say so")
        self._tab, self._session, self._world, self._items = True, "", None, []
        try:
            await self._ask("tab.open")
            self._page = (await self._ask("Page.getFrameTree"))["frameTree"]["frame"]["id"]
            await self._watch()
        except Refused:
            self._tab = False
            raise

    async def _finish(self, how: str) -> None:
        if self.running:
            with contextlib.suppress(Refused):
                await self._ask(how, within=5)
        self._tab, self._world, self._items, self.playing = False, None, [], False

    async def leave(self) -> None:
        """Let go of the tab; it is the user's now."""
        await self._finish("tab.leave")

    async def close(self) -> None:
        await self._finish("tab.close")

    async def stop(self) -> None:
        await self.close()
        if self._writer is not None:
            self._writer.close()
        if self._server is not None:
            self._server.close()
        self.line.unlink(missing_ok=True)


def install(line: Path, *, home: Path | None = None, folder: Path | None = None,
            name: str = NAME, extension: str = EXTENSION_ID) -> Path:
    """Tell Chrome which program Elaria's extension, and no other, may talk to."""
    folder = folder or (home or Path.home()) / ".config/google-chrome/NativeMessagingHosts"
    folder.mkdir(parents=True, exist_ok=True)
    runner = folder / f"{name}.sh"
    quoted = str(line).replace("'", "'\\''")
    runner.write_text(f"#!/bin/sh\nexec '{sys.executable}' -m assistant.chrome_link '{quoted}'\n")
    runner.chmod(0o700)
    (folder / f"{name}.json").write_text(json.dumps({
        "name": name, "description": "Elaria on this laptop", "path": str(runner), "type": "stdio",
        "allowed_origins": [f"chrome-extension://{extension}/"]}, indent=2))
    return folder


def connect_by_hand(line: Path) -> int:
    """What this can do for the user, and the part only they can."""
    extension = Path(__file__).resolve().parents[2] / "browser" / "elaria-chrome"
    if not (extension / "manifest.json").is_file():
        print(f"The extension is missing from {extension}.")
        return 1
    install(line)
    print("Chrome now knows Elaria. Three steps are yours, in your normal Chrome:\n"
          "  1. Open chrome://extensions\n"
          "  2. Switch on Developer mode (top right)\n"
          f"  3. Press \"Load unpacked\" and choose {extension}\n"
          "Chrome will warn that it can read and change all websites. She only uses tabs she opens,\n"
          "and Chrome shows a bar at the top while she does. Press Cancel on it to stop her.")
    return 0


def main() -> int:
    """Started by Chrome: its framed messages on one side, the daemon's lines on the other."""
    daemon = socket.socket(socket.AF_UNIX)
    try:
        daemon.connect(sys.argv[1])
    except OSError:
        return 1                    # Elaria isn't running; the extension tries again
    out = sys.stdout.buffer

    def to_chrome() -> None:
        with contextlib.suppress(OSError), daemon.makefile("rb") as lines:
            for line in lines:
                out.write(struct.pack("=I", len(line) - 1) + line[:-1])
                out.flush()
        os._exit(0)

    threading.Thread(target=to_chrome, daemon=True).start()
    while len(head := sys.stdin.buffer.read(4)) == 4:
        size = struct.unpack("=I", head)[0]
        if size > MOST:
            break
        daemon.sendall(json.dumps(json.loads(sys.stdin.buffer.read(size))).encode() + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
