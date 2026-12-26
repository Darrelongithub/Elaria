"""Small everyday things done by code: lists and notes, a coin, browser tabs, new folders."""

from __future__ import annotations

import json
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path

_I = re.IGNORECASE
_LISTS = r"(?P<list>(?:shopping|grocery|groceries|to-?\s?do|todo|packing|reading|watch|wish|movie|book)(?:\s+list)?|[a-z]+\s+list|list)"


def _p(pattern: str) -> re.Pattern:
    return re.compile(rf"(?:{pattern})$", _I)


_ADD = _p(rf"(?:add|put)\s+(?P<what>(?!(?:this|that|it|them)\b).+?)\s+(?:to|on|onto|in)\s+(?:my|the)\s+{_LISTS}")
_OFF = _p(rf"(?:remove|take|cross|tick|delete)\s+(?P<what>.+?)\s+(?:from|off)\s+(?:of\s+)?(?:my|the)\s+{_LISTS}")
_ASK = _p(rf"(?:what(?:'s|\s+is|\s+do\s+i\s+have)\s+(?:on|in)|read(?:\s+me)?|show(?:\s+me)?|check)\s+(?:my|the)\s+{_LISTS}|what\s+do\s+i\s+need\s+(?:to\s+buy|from\s+the\s+shops?)")
_CLEAR = _p(rf"(?:clear|empty|wipe)\s+(?:my|the)\s+{_LISTS}")
_NOTE = _p(r"(?:make\s+a\s+note|take\s+a\s+note|note(?:\s+down)?|(?:write|jot)\s+down(?=\s+that\b|\s*:))(?:\s+that|\s+to\s+self|\s*:|\s+saying)?\s+(?P<what>(?!that$|this$|it$|down$).{3,})")
_NOTES = _p(r"(?:what(?:'s|\s+are|\s+is)\s+(?:in\s+)?|read(?:\s+me)?\s+|show(?:\s+me)?\s+|check\s+)my\s+(?:last\s+|latest\s+)?notes?")
_COIN, _DICE = _p(r"(?:flip|toss)\s+(?:a|the)\s+coin|heads\s+or\s+tails"), _p(r"(?:roll|throw)\s+(?:a|the|(?P<two>two|2))\s+(?:dice|die)")
_PICK = _p(r"(?:pick|choose|give\s+me|think\s+of)\s+a\s+(?:random\s+)?number\s+(?:between|from)\s+(?P<a>\d{1,9})\s+(?:and|to)\s+(?P<b>\d{1,9})")
_UP = _p(r"how\s+long\s+has\s+(?:my|the|this)\s+(?:laptop|computer|pc|machine)\s+been\s+(?:on|up|running)")
_FOLDER = _p(r"(?:make|create)\s+(?:me\s+)?(?:a\s+)?(?:new\s+)?folder\s+(?:called|named)\s+(?P<name>[\w][\w .'-]{0,59}?)(?:\s+(?:in|on|inside)\s+(?:my\s+|the\s+)?(?P<where>downloads|documents|desktop|pictures|music|videos)(?:\s+folder)?)?")
#: Browser things: what was said -> (keys, what to say).
_TABS = tuple((_p(said), *means) for said, means in (
    (r"(?:open\s+)?(?:a\s+)?new\s+tab", (["CTRL"], "t", "New tab.")),
    (r"(?:close|shut)\s+(?:this|the|that)\s+tab", (["CTRL"], "w", "Closed the tab.")),
    (r"(?:reopen|open|bring\s+back)\s+(?:the\s+|that\s+)?(?:last\s+|closed\s+)?tab(?:\s+(?:that\s+)?i\s+(?:just\s+)?closed|\s+again|\s+back)|reopen\s+(?:the\s+|that\s+)?(?:last\s+|closed\s+)*tab",
     (["CTRL", "SHIFT"], "t", "Brought it back.")),
    (r"(?:go\s+to\s+(?:the\s+)?)?next\s+tab|switch\s+tabs?", (["CTRL"], "Tab", "Next tab.")),
    (r"(?:go\s+to\s+(?:the\s+)?)?(?:previous|last)\s+tab", (["CTRL", "SHIFT"], "Tab", "Previous tab.")),
    (r"(?:refresh|reload)(?:\s+(?:the|this)\s+(?:page|tab|site)|\s+it)?", (["CTRL"], "r", "Refreshed.")),
    (r"go\s+back(?:\s+(?:a|one)\s+page|\s+to\s+the\s+(?:last|previous)\s+page)?", (["ALT"], "Left", "Went back.")),
    (r"go\s+forward(?:\s+(?:a|one)\s+page)?", (["ALT"], "Right", "Went forward.")),
    (r"zoom\s+in", (["CTRL"], "plus", "Zoomed in.")), (r"zoom\s+out", (["CTRL"], "minus", "Zoomed out.")),
    (r"(?:reset\s+(?:the\s+)?zoom|normal\s+zoom)", (["CTRL"], "0", "Zoom's back to normal."))))


def parse(ask: str, screen: bool = False) -> tuple[str, dict] | None:
    if m := _ADD.match(ask):
        return "add", {"list": name(m["list"]), "what": pieces(m["what"])}
    if m := _OFF.match(ask):
        return "off", {"list": name(m["list"]), "what": pieces(m["what"])}
    if m := _ASK.match(ask):
        return "read", {"list": name(m["list"] or "shopping")}
    if m := _CLEAR.match(ask):
        return "clear", {"list": name(m["list"])}
    if _NOTES.match(ask):
        return "read", {"list": "notes"}
    if m := _NOTE.match(ask):
        return "note", {"what": m["what"].strip()}
    if _COIN.match(ask):
        return "coin", {}
    if m := _DICE.match(ask):
        return "dice", {"n": 2 if m["two"] else 1}
    if m := _PICK.match(ask):
        return "pick", {"a": int(m["a"]), "b": int(m["b"])}
    if _UP.match(ask):
        return "up", {}
    if m := _FOLDER.match(ask):
        return "folder", {"name": m["name"].strip(" ."), "where": (m["where"] or "documents").title()}
    if screen:
        for rule, mods, key, done in _TABS:
            if rule.match(ask):
                return "tab", {"mods": mods, "key": key, "done": done}
    return None


_HERE = r"(?P<which>it|that|there|(?:the|that|my)\s+list)"
_MORE_TO = _p(rf"(?:also\s+)?(?:add|put)\s+(?P<what>(?!(?:this|that|it|them)\b).+?)\s+(?:to|on|onto|in)\s+{_HERE}(?:\s+(?:too|as\s+well))?")
_LESS = _p(rf"(?:remove|take|cross|tick|delete)\s+(?P<what>(?!(?:this|that|it|them|everything)\b).+?)\s+(?:from|off)\s+(?:of\s+)?{_HERE}")
_LESS_OFF = _p(r"(?:remove|cross\s+off|take\s+off|tick\s+off)\s+(?:the\s+)?(?P<what>[\w' -]{2,30}?)")
_WHATS_ON = _p(rf"(?:what(?:'s|\s+is)\s+(?:on|in)\s+|(?P<clear>clear|empty|wipe)\s+){_HERE}(?:\s+now)?")
_AND = _p(r"\s*(?:oh\s+|ok(?:ay)?\s+)?(?:(?:and|also|plus)\s+(?:also\s+|then\s+)?(?:add\s+)?|add\s+)(?:some\s+)?(?P<what>[a-z][\w' ,-]{1,60}?)[\s.!]*")
#: "And you?" after adding bread is not something to buy.
_NOT_A_THING = re.compile(r"\s*(?:you|u|me|i|i'm|he|she|they|we|it|its|it's|that|that's|this|there|then|now|so|what|when|where|why|who|how|which|if|is|are|was|do|does|did|can|could|will|would|"
                          r"tomorrow|today|tonight|yes|no|yeah|thanks|thank|please|the\s+(?:time|date|weather)|remind|open|close|play|pause|stop|turn|set|tell|show|give|make|call|text|send|clear|read|take|remove|write|"
                          r"find|search|look|start|go|get|let|never|not|nothing|just|a\s+(?:reminder|timer|alarm|note))\b", _I)


def follow_up(ask: str, last: str, hot: bool, adding: bool) -> tuple[str, dict] | None:
    """The same list again without its name: "and eggs", "take the bread off it".

    `hot`: the turn just before was about that list. "It" is only the list then.
    """
    for rule, do in ((_MORE_TO, "add"), (_LESS, "off"), (_WHATS_ON, "read")):
        if (m := rule.match(ask)) and (hot or m["which"].lower().endswith("list")):
            if do == "read":
                return ("clear" if m["clear"] else "read"), {"list": last}
            return do, {"list": last, "what": pieces(m["what"])}
    if hot and (m := _LESS_OFF.match(ask)) and not _NOT_A_THING.match(m["what"]):
        return "off", {"list": last, "what": pieces(m["what"])}
    if hot and adding and (m := _AND.match(ask)) and not _NOT_A_THING.match(m["what"]) and len(m["what"].split()) <= 8:
        return "add", {"list": last, "what": pieces(m["what"])}
    return None


def name(said: str) -> str:
    """"My groceries", "the shopping list" -> one name for one list."""
    said = re.sub(r"\s*list$", "", said.strip().lower()).strip()
    return {"": "shopping", "grocery": "shopping", "groceries": "shopping", "todo": "to-do", "to do": "to-do"}.get(said, said)


def pieces(said: str) -> list[str]:
    return [p for p in (re.sub(r"^(?:some|a|an|the)\s+", "", part.strip(" ."), flags=_I)
                        for part in re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", said)) if p][:30]


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class Lists:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _all(self) -> dict[str, list[str]]:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def _save(self, held: dict) -> None:
        fresh = self.path.with_suffix(".new")
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump(held, out, ensure_ascii=False)
        fresh.replace(self.path)

    def add(self, which: str, items: list[str]) -> str:
        held = self._all()
        have = held.setdefault(which, [])
        new = [i for i in items if i.casefold() not in {h.casefold() for h in have}]
        have.extend(new)
        self._save(held)
        if not new:
            return f"{_join(items).capitalize()} {'is' if len(items) == 1 else 'are'} already on your {which} list."
        return f"Added {_join(new)} to your {which} list."

    def off(self, which: str, items: list[str]) -> str:
        held = self._all()
        want = {i.casefold() for i in items}
        gone = [h for h in held.get(which, []) if h.casefold() in want]
        if not gone:
            return f"{_join(items).capitalize()} isn't on your {which} list."
        held[which] = [h for h in held[which] if h not in gone]
        self._save(held)
        return f"Took {_join(gone)} off your {which} list."

    def clear(self, which: str) -> str:
        held = self._all()
        had = held.pop(which, [])
        self._save(held)
        return f"Cleared your {which} list. It had {_join(had)}." if had else f"Your {which} list is already empty."

    def note(self, words: str, now: datetime) -> str:
        held = self._all()
        held.setdefault("notes", []).append(f"{now:%-d %B}: {words}")
        self._save(held)
        return f"Noted: {words}."

    def read(self, which: str) -> str:
        have = self._all().get(which, [])
        if which == "notes":
            more = f" That's the last 5 of {len(have)}." if len(have) > 5 else ""
            return ". ".join(have[-5:]) + "." + more if have else "You have no notes yet."
        return f"On your {which} list: {_join(have)}." if have else f"Your {which} list is empty."


def chance(do: str, **a) -> str:
    if do == "coin":
        return random.choice(("Heads.", "Tails."))
    if do == "dice":
        rolled = [random.randint(1, 6) for _ in range(a["n"])]
        return f"{rolled[0]}." if len(rolled) == 1 else f"{rolled[0]} and {rolled[1]}, so {sum(rolled)}."
    return f"{random.randint(*sorted((a['a'], a['b'])))}."


def uptime() -> str:
    mins = int(time.clock_gettime(time.CLOCK_BOOTTIME) // 60)
    parts = [f"{n} {w}{'' if n == 1 else 's'}" for n, w in ((mins // 1440, "day"), (mins // 60 % 24, "hour"), (mins % 60, "minute")) if n]
    return f"{_join(parts[:2]) if parts else 'Less than a minute'}."


def folder(home: Path, name: str, where: str) -> str:
    made = home / where / name
    if made.exists():
        return f"There's already a {name} in {where}."
    made.mkdir(parents=True)
    return f"Made a folder called {name} in {where}."
