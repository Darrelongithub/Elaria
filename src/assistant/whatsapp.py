"""WhatsApp messages from this laptop, through WhatsApp's own web page.

Elaria keeps a browser window of her own for it, with its own login, so the
user's browser is never touched. A message goes out only after the user has
seen who it is for and said yes; Send is pressed once and never retried.
Numbers live in one private local file and are never sent to a model.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import quote

from .screen import Refused, Screen, pick, words

_I = re.IGNORECASE
SITE = "https://web.whatsapp.com/"
_WHO = r"(?:my\s+)?(?P<who>\+?\d[\d\s-]{6,}\d|[^\W\d_][\w'’-]*(?:\s+[^\W\d_][\w'’-]*){0,2}?)"
_SEP = r"(?:\s*[:,]\s*|\s+(?:saying|to\s+say|that\s+says|and\s+say|and\s+tell\s+(?:him|her|them))\s+(?:that\s+)?)"
_WORD = r"(?:whats\s?app|text|message|dm)"


def _p(pattern: str) -> re.Pattern:
    return re.compile(rf"^(?:{pattern})$", _I | re.DOTALL)


_SEND = tuple(map(_p, (
    rf"{_WORD}\s+{_WHO}{_SEP}(?P<text>.+)",
    rf"send\s+(?:an?\s+)?(?:quick\s+)?{_WORD}(?:\s+message)?\s+to\s+{_WHO}(?:{_SEP}(?P<text>.+))?",
    rf"send\s+{_WHO}\s+(?:an?\s+)?(?:quick\s+)?{_WORD}(?:\s+message)?(?:{_SEP}(?P<text>.+))?",
    rf"tell\s+{_WHO}\s+on\s+whats\s?app(?:\s+that)?\s+(?P<text>.+)",
    rf"send\s+(?P<text>[\"“].+[\"”])\s+to\s+{_WHO}(?:\s+on\s+whats\s?app)",
    rf"whats\s?app\s+{_WHO}",
)))
_BARE = _p(rf"{_WORD}\s+(?:my\s+)?(?P<rest>.+)")
_OPENED = _p(r"(?:open|launch|go\s+to|on|in|using|use)\s+(?:my\s+)?whats\s?app(?:\s+web)?\s*(?:,|\band\b|\bthen\b|\bto\b|\s)+\s*"
             rf"(?P<rest>(?:{_WORD}|send|tell)\s+.+)")
#: "text 0712 345 678 how are you": the digits end where the words begin.
_DIALLED = _p(rf"{_WORD}\s+(?P<who>\+?\d[\d\s-]{{6,}}\d)[\s,:]+(?:saying\s+|that\s+)?(?P<text>[^\d\s].*)")
_NUMBER = _p(r"(?:save\s+|remember\s+(?:that\s+)?)?(?:my\s+)?(?P<who>[^\W\d_][\w'’ -]{0,30}?)(?:'s|’s|s')\s+(?:whats\s?app\s+|phone\s+)?"
             r"number\s+(?:is|as)\s+(?P<num>\+?[\d\s()-]{7,20})")
_FORGET = _p(r"(?:forget|delete|remove)\s+(?:my\s+)?(?P<who>[^\W\d_][\w'’ -]{0,30}?)(?:'s|’s|s')\s+(?:phone\s+)?number")
_LISTED = _p(r"(?:who|whose\s+numbers?)\s+(?:can\s+you\s+(?:whats\s?app|text|message)|do\s+you\s+have)|"
             r"(?:list|show)\s+(?:me\s+)?(?:my\s+)?contacts")


class WhatsApp:
    def __init__(self, data_dir: Path, desktop, screen: Screen, *, country: str = "", site: str = SITE):
        self.book = Path(data_dir) / "contacts.json"
        self.profile = Path(data_dir) / "whatsapp-window"
        self.desktop, self.screen = desktop, screen
        self.country = re.sub(r"\D", "", str(country))
        self.site = site

    # -- people -------------------------------------------------------------

    def contacts(self) -> dict[str, str]:
        try:
            return json.loads(self.book.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, book: dict) -> None:
        fresh = self.book.with_suffix(".new")
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump(book, out, ensure_ascii=False, indent=1)
        os.replace(fresh, self.book)

    def number(self, spoken: str) -> str | None:
        digits = re.sub(r"\D", "", spoken)
        if spoken.strip().startswith("+") and 8 <= len(digits) <= 15:
            return digits
        if digits.startswith("00") and 10 <= len(digits) <= 17:
            return digits[2:]
        if self.country and digits.startswith(self.country) and len(digits) >= 11:
            return digits
        if self.country and digits.startswith("0") and 9 <= len(digits) <= 11:
            return self.country + digits[1:]
        return None

    def remember(self, who: str, spoken: str) -> str:
        number = self.number(spoken)
        if not number:
            raise Refused("That number needs its country code, like +254 712 345 678.")
        book = self.contacts()
        old = book.get(words(who))
        book[words(who)] = number
        self._save(book)
        return (f"Saved {who}'s number as +{number}."
                + (f" It was +{old}." if old and old != number else ""))

    def forget(self, who: str) -> str:
        book = self.contacts()
        if book.pop(words(who), None) is None:
            raise Refused(f"I don't have a number for {who}.")
        self._save(book)
        return f"Forgot {who}'s number."

    def listed(self) -> str:
        names = [n.title() for n in sorted(self.contacts())]
        return f"I have numbers for {', '.join(names)}." if names else (
            "Nobody yet. Say \"Mum's number is 0712 345 678\" and I'll save it.")

    # -- understanding ------------------------------------------------------

    def parse(self, ask: str) -> tuple[str, dict] | None:
        # "Open WhatsApp, text Sam hi" is one request: the window opens to send it.
        if (m := _OPENED.match(ask)) and (inner := self.parse(m["rest"])):
            return inner
        if m := _NUMBER.match(ask):
            return "number", {"who": m["who"], "num": m["num"]}
        if (m := _FORGET.match(ask)) and words(m["who"]) in self.contacts():
            return "forget", {"who": m["who"]}
        if _LISTED.match(ask):
            return "listed", {}
        book = self.contacts()
        # "text mum I'm late": no comma, so only a saved name can end the name.
        if m := _BARE.match(ask):
            said = m["rest"]
            if words(said) in book:
                return "message", {"who": words(said), "text": ""}
            for name in sorted(book, key=len, reverse=True):
                hit = re.match(r"\W*".join(map(re.escape, name.split())) + r"\b[\s,:]*", said, _I)
                if hit and said[hit.end():].strip():
                    text = re.sub(r"^(?:saying|to\s+say|that\s+says|that)\s+(?:that\s+)?", "",
                                  said[hit.end():].strip(), flags=_I)
                    return "message", {"who": name, "text": text}
        if m := _DIALLED.match(ask):
            return "message", {"who": m["who"], "text": m["text"].strip("\"“”")}
        for pattern in _SEND:
            if m := pattern.match(ask):
                if words(m["who"]) in ("me", "it", "this", "that", "them", "someone", "back", "messages"):
                    return None
                text = (m.groupdict().get("text") or "").strip().strip("\"“”")
                return "message", {"who": m["who"].strip(), "text": text}
        return None

    def lookup(self, who: str) -> str | None:
        return self.number(who) if re.match(r"[+\d]", who) else self.contacts().get(words(who))

    # -- the window ---------------------------------------------------------

    def _mine(self) -> list[dict]:
        """Windows of the browser running on our own profile, and no other."""
        mine = []
        for window in self.screen.windows():
            try:
                line = Path(f"/proc/{int(window['pid'])}/cmdline").read_bytes()
            except (OSError, KeyError, ValueError):
                continue
            # Chrome rewrites its command line with spaces for separators.
            if re.search(re.escape(f"--user-data-dir={self.profile}".encode()) + rb"(?:[\0 ]|$)", line):
                mine.append(window)
        return mine

    def open(self, path: str = "") -> dict:
        browser = next(filter(None, map(shutil.which, (
            "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "brave-browser"))), None)
        if browser is None:
            raise Refused("I need Chrome or Chromium for WhatsApp, and can't find one.")
        self.profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        # WhatsApp runs in one page at a time, so the old one goes first.
        self.desktop.close([w["address"] for w in self._mine()])
        problem = self.desktop.launch([
            browser, f"--user-data-dir={self.profile}", "--force-renderer-accessibility",
            "--no-first-run", "--no-default-browser-check", f"--app={self.site}{path}"])
        if problem not in ("", "quiet"):
            raise Refused(f"The WhatsApp window didn't open: {problem[:100]}")
        for _ in range(20):
            if mine := self._mine():
                return mine[0]
            self.screen.sleep(0.25)
        raise Refused("The WhatsApp window didn't open, so nothing was sent.")

    def send(self, number: str, text: str, *, wait: float = 20.0) -> str:
        """Press Send once, for exactly this text, and say what was seen after."""
        self.screen._unlocked()
        address = self.open(f"send?phone={number}&text={quote(text)}")["address"]
        stop = time.monotonic() + wait
        while time.monotonic() < stop:
            self.screen.sleep(0.5)
            window = next((w for w in self._mine() if w["address"] == address), None)
            if window is None:
                raise Refused("The WhatsApp window was closed, so nothing was sent.")
            controls = self.screen.ask("list", window).get("controls") or []
            names = " | ".join(words(c["name"]) for c in controls)
            if re.search(r"log in with phone|link with phone|scan the qr|stay logged in", names):
                raise NotLinked("WhatsApp needs linking first: in the window I opened, scan the code with "
                                "your phone (WhatsApp, Settings, Linked devices). Then say \"send it\".")
            button = [c for c in pick(controls, "send") if words(c["name"]) == "send" and "button" in c["role"]]
            box = self._holding(window, controls, text)
            if len(button) == 1 and box:
                self.screen.press(window, button[0])
                for _ in range(16):
                    self.screen.sleep(0.4)
                    now = self.screen.ask("list", window).get("controls")
                    if now and not self._holding(window, now, text):
                        return "Sent."
                raise Refused("I pressed Send, but the message is still in the box. Check WhatsApp before trying again.")
        raise NotLinked("WhatsApp hasn't opened that chat yet, so nothing was sent. If the window looks "
                        "ready, say \"send it\" and I'll try again. The number may not be on WhatsApp.")

    def _holding(self, window: dict, controls: list[dict], text: str) -> bool:
        """Is the whole message, and nothing else, waiting in a box?"""
        for box in controls:
            if box.get("field") and "search" not in words(box["name"]):
                held = self.screen.ask("read", window, control={
                    k: box.get(k) for k in ("name", "role", "at")}).get("text")
                if "".join(str(held or "").split()) == "".join(text.split()):
                    return True
        return False


class NotLinked(Refused):
    """Nothing was sent, and it is worth another try on the user's word."""
