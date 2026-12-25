"""Reading the owner's unread Gmail, through the Chrome they are signed in to.

A small extension of its own (`browser/elaria-mail`), put in each Chrome profile
that has an account to read, fetches Gmail's unread feed and nothing else can be
asked of it: no sending, deleting or pressing. No password is ever held here.

Only accounts named in `[mail] read` are looked into; for any other account just
the address is seen, to know it is not one of them. Mail about banks, codes or
anything `knows` calls private is counted and held back, so it reaches no model.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import struct
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

NAME = "com.elaria.mail"
EXTENSION_ID = "fhjjonedfjedjabiidenhmdecimngphd"
MOST = 64 * 1024 * 1024
_ATOM = "{http://purl.org/atom/ns#}"
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_HELD = re.compile(
    r"\b(?:verification|security|login|sign-?in|one[- ]time|access|confirmation|auth\w*)\s+(?:code|alert|attempt|pin)s?\b|\bOTP\b|\b2fa\b|"
    r"\b(?:pass(?:word|code)|pin)\b|\b(?:code|pin)\s*(?:is|:)\s*\w*\d|new (?:sign-?in|login|device)|reset your|"
    r"\bbank(?:ing)?\b|\bm-?pesa\b|\bpaypal\b|\b(?:account )?statement\b|\b(?:credit|debit) card\b|\bloan\b|\btransaction\b", re.IGNORECASE)


@dataclass(frozen=True)
class Letter:
    account: str
    sender: str
    address: str
    subject: str
    preview: str
    sent: str
    number: str


def read_feed(text: str) -> tuple[str, int, list[Letter]] | None:
    """(whose, how many unread, the newest twenty) from Gmail's feed, or None."""
    if "<!DOCTYPE" in text[:500] or "<!ENTITY" in text:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    def part(entry, name: str) -> str:
        return " ".join((entry.findtext(_ATOM + name) or "").split())

    whose = _ADDRESS.search(part(root, "title"))
    if root.tag != _ATOM + "feed" or whose is None:
        return None
    account, letters = whose[0].lower(), []
    for entry in root.findall(_ATOM + "entry"):
        author, link = entry.find(_ATOM + "author"), entry.find(_ATOM + "link")
        number = re.search(r"message_id=([0-9a-f]+)", link.get("href", "") if link is not None else "")
        letters.append(Letter(account, part(author, "name") if author is not None else "",
                              part(author, "email").lower() if author is not None else "",
                              part(entry, "title"), part(entry, "summary"), part(entry, "issued"), number[1] if number else ""))
    count = part(root, "fullcount")
    return account, int(count) if count.isdigit() else len(letters), letters


class Mailbox:
    """Every Chrome profile that has the extension, and the accounts in it."""

    WAIT_S = 20.0

    def __init__(self, line: Path, wanted=(), *, personal: Callable[[str], bool] = lambda text: False):
        self.line, self.personal = line, personal
        self.wanted = tuple(str(a).strip().lower() for a in wanted if str(a).strip())
        self._server = None
        self._profiles: list[asyncio.StreamWriter] = []
        self._answers: dict[int, tuple[asyncio.StreamWriter, asyncio.Future]] = {}
        self._number = 0

    @property
    def profiles(self) -> int:
        return len(self._profiles)

    async def listen(self) -> None:
        self.line.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._joined, path=str(self.line), limit=MOST)
        self.line.chmod(0o600)

    async def _joined(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        _pid, uid, _gid = struct.unpack("3i", writer.get_extra_info("socket").getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid() or len(self._profiles) >= 8:
            writer.close()
            return
        self._profiles.append(writer)
        try:
            while line := await reader.readline():
                with contextlib.suppress(ValueError, AttributeError):
                    heard = json.loads(line)
                    asked_of, waiting = self._answers.get(heard.get("id"), (None, None))
                    if asked_of is writer and not waiting.done():
                        waiting.set_result(heard.get("result") or {})
        except (OSError, ValueError):
            pass
        finally:
            self._profiles.remove(writer)
            for asked_of, waiting in list(self._answers.values()):
                if asked_of is writer and not waiting.done():
                    waiting.set_result({})
            writer.close()

    async def _get(self, profile: asyncio.StreamWriter, path: str) -> str:
        self._number += 1
        number = self._number
        waiting = asyncio.get_running_loop().create_future()
        self._answers[number] = (profile, waiting)
        try:
            profile.write(json.dumps({"id": number, "path": path}).encode() + b"\n")
            got = await asyncio.wait_for(waiting, self.WAIT_S)
        except (TimeoutError, OSError):
            return ""
        finally:
            self._answers.pop(number, None)
        return str(got.get("text") or "") if got.get("status") == 200 else ""

    async def _feeds(self, profile) -> dict[str, tuple[int, list[Letter]]]:
        found: dict[str, tuple[int, list[Letter]]] = {}
        for n in range(10):
            feed = read_feed(await self._get(profile, f"/mail/u/{n}/feed/atom"))
            if feed is None or feed[0] in found:         # past the last, Gmail shows the first again
                break
            found[feed[0]] = (feed[1], feed[2])
        return found

    async def _all(self) -> dict[str, tuple[int, list[Letter]]]:
        every: dict[str, tuple[int, list[Letter]]] = {}
        for feeds in await asyncio.gather(*(self._feeds(p) for p in list(self._profiles))):
            every |= feeds
        return every

    async def accounts(self) -> list[str]:
        """The addresses she could be told to read."""
        return sorted(await self._all())

    async def unread(self) -> tuple[list[Letter], int, list[str]]:
        """(what may be read, how many were held back, accounts that couldn't be reached)."""
        every = await self._all() if self.wanted else {}
        letters = [one for a in self.wanted for one in every.get(a, (0, []))[1]]
        clear = [one for one in letters if not self.private(one)]
        return clear, len(letters) - len(clear), [a for a in self.wanted if a not in every]

    def private(self, one: Letter) -> bool:
        said = f"{one.sender} {one.address.replace('@', ' ').replace('.', ' ')} {one.subject} {one.preview}"
        return bool(_HELD.search(said)) or self.personal(said)

    async def stop(self) -> None:
        for profile in list(self._profiles):
            profile.close()
        if self._server is not None:
            self._server.close()
        self.line.unlink(missing_ok=True)


def connect_by_hand(line: Path) -> int:
    from .chrome_link import install

    extension = Path(__file__).resolve().parents[2] / "browser" / "elaria-mail"
    if not (extension / "manifest.json").is_file():
        print(f"The extension is missing from {extension}.")
        return 1
    install(line, name=NAME, extension=EXTENSION_ID)
    print("Do this in each Chrome profile that has mail she should read:\n"
          "  1. Open chrome://extensions\n"
          "  2. Switch on Developer mode (top right)\n"
          f"  3. Press \"Load unpacked\" and choose {extension}\n"
          "It can read Gmail and nothing else: no sending, no deleting.\n"
          "Then `assist mail accounts` lists what she can see, and [mail] read says which she may read.")
    return 0
