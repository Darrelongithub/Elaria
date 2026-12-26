"""What the owner teaches her by using her.

Four things, each kept only when code can see it is meant:

    rules     "from now on keep it short": how to talk and work, in their words
    phrases   "when I say study time, open Spotify": said once, meant for good
    mistakes  "no, I meant Spotify": the second same correction makes it stick
    commands  loose words a model has twice turned into the same harmless command

Rules reach her models, so nothing private is kept as one. None of it can loosen
anything: what needs a yes is decided elsewhere, and a learned phrase goes through
the same checks as if it had been said in full.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path

from .workings import in_figures

_I = re.IGNORECASE
_LEAD = r"^\s*(?:(?:hey|ok|okay|(?:tiema|elaria)|please|and|so|also|but|bro|yo)[\s,]+)*"
_HOW = (r"(?:call|say|ask|tell|use|give|make|answer|reply|talk|speak|add|keep|read|check|start|end|repeat|mention|be|write|save|"
        r"explain|swear|joke|include|round|put|show|greet|remind me of|sound|laugh|apologi[sz]e|finish)")
_RULE = re.compile(
    _LEAD + rf"(?:(?:from now on|going forward|in (?:the )?future|next time)[\s,]+(?:please\s+|you\s+(?:should|must|can)\s+)?(?:just\s+|always\s+|never\s+|don'?t\s+|do not\s+|stop\s+)?{_HOW}(?:ing)?\b.+|"
    rf"(?:always|never)\s+{_HOW}\b.+|(?:don'?t|do not)\s+(?:ever\s+)?(?:call me|ask me|say|end|start|repeat|mention|read|use)\s+\S+.*\b(?:anymore|any more|again|ever|every|when|unless|before|after|while)\b.*|"
    r"(?:don'?t|do not)\s+(?:ever\s+)?call me\s+\S.*|"
    r"stop\s+(?:calling me|saying|asking me|telling me|using|repeating|being|ending|starting|apologi[sz]ing)\b.*|"
    r"be\s+(?:(?:a\s+(?:bit|little)\s+)?(?:more|less)\s+\w+.*|shorter|brief(?:er)?|funnier|nicer|quicker|honest|blunt|direct).{0,40}|talk\s+(?:less|more)\b.{0,40}|"
    r"keep\s+(?:it|your (?:answers|replies))\s+(?:short|brief|simple)\w*.{0,40}|(?:your|the)\s+(?:answers|replies)\s+are\s+too\s+(?:long|short)\W*|"
    r"i\s+(?:prefer|like it when|hate it when|don'?t like it when)\s+you\b.+)$", _I)
_NOT_RULE = re.compile(r"\b(?:remind(?!\s+me\s+of)|reminder|alarm|timer|password|pin|tell me (?:you|that you|he|she|they|it))\b", _I)
_PHRASE = re.compile(
    _LEAD + r"(?:when(?:ever)?|if)\s+i\s+say\s+[\"“']?(?P<said>[^,\"”]{2,40}?)[\"”']?(?:\s*,\s*|\s+)(?:then\s+)?"
    r"(?:(?:i\s+mean|it\s+means|that\s+means|you\s+should|i\s+want\s+you\s+to|you)\s+|(?=(?:open|play|close|start|run|set|turn|mute|unmute|show|switch|pause|make|go|what's|search|find|take)\b))"
    r"(?P<means>.{3,160}?)[\s.!]*$", _I)
_MEANT = re.compile(_LEAD + r"(?:(?:no|nah|nope|not that)[\s,.]+)*(?:i\s+(?:meant|said|was saying|mean))\s+(?:to\s+(?:say\s+)?)?(?P<means>.{2,120}?)[\s.!]*$", _I)
_LIST = re.compile(_LEAD + r"what (?:have you|did you|you(?:'ve| have)) learn(?:ed|t)?(?:\s+(?:from|about) me| so far| lately)*[\s?.!]*$|"
                   + _LEAD + r"what (?:are my rules|rules did i give you|have i taught you|did i teach you)[\s?.!]*$", _I)
_UNDO = re.compile(_LEAD + r"(?:forget|undo|drop|remove|unlearn)\s+(?:the\s+)?(?:last\s+)?(?:(?:that|this)\s+)?(?:rule|lesson|thing (?:you|i) (?:just )?(?:learned|learnt|taught you))[\s.!]*$|"
                   + _LEAD + r"unlearn that[\s.!]*$", _I)
_UNSAY = re.compile(_LEAD + r"forget what [\"“']?(?P<said>.{2,40}?)[\"”']? means[\s.!]*$", _I)
_POINTS = re.compile(r"\b(?:it|that|this|those|these|them|him|her|again|same|now|today|tomorrow|tonight|yesterday|\d+)\b", _I)
_MOST = 30


def plain(text: str) -> str:
    """How two sayings are compared: words only, without her name or a please."""
    words = re.findall(r"[\w']+", text.lower().replace("’", "'"))
    return " ".join(w for w in words if w not in ("tiema", "elaria", "please", "hey", "ok", "okay", "yo", "bro"))


#: Asks for a change from wherever it is now.
_RELATIVE = re.compile(r"\b(?:louder|quieter|softer|brighter|dimmer|darker|higher|lower|more|less|up|down|another|back|again|(?:a|little)\s+bit)\b", re.IGNORECASE)


class Learned:
    TWICE = 2

    def __init__(self, file: Path, *, personal: Callable[[str], bool] = lambda text: False):
        self.file, self.personal = file, personal
        self._all: dict | None = None

    def _have(self) -> dict:
        if self._all is None:
            try:
                kept = json.loads(self.file.read_text())
            except (OSError, ValueError):
                kept = {}
            kept = kept if isinstance(kept, dict) else {}
            self._all = {"rules": list(kept.get("rules") or []), "order": list(kept.get("order") or []),
                         **{k: dict(kept.get(k) or {}) for k in ("phrases", "mistakes", "commands")}}
        return self._all

    def _save(self) -> None:
        have = self._have()
        for part in ("mistakes", "commands"):               # tries that never came to anything
            for old in list(have[part])[:-200]:
                del have[part][old]
        self.file.parent.mkdir(parents=True, exist_ok=True)
        draft = self.file.with_suffix(".new")
        draft.touch(mode=0o600)
        draft.write_text(json.dumps(have, indent=1, ensure_ascii=False))
        os.replace(draft, self.file)

    # -- what is said to her about it -------------------------------------------

    def taught(self, text: str, can_do: Callable[[str], bool]) -> str | None:
        """Her answer if this was teaching, else None."""
        said = " ".join(text.replace("’", "'").split())
        have = self._have()
        if _LIST.match(said):
            return self._told()
        if _UNDO.match(said):
            return self._undo()
        if m := _UNSAY.match(said):
            gone = have["phrases"].pop(plain(m["said"]), None)
            self._save()
            return "Forgotten." if gone else f"I hadn't learned anything for \"{m['said']}\"."
        if m := _PHRASE.match(said):
            key, means = plain(m["said"]), m["means"].strip()
            if not key or plain(means) == key:
                return None
            if can_do(m["said"]):
                return f"\"{m['said']}\" already means something to me, so pick other words."
            if not can_do(means):
                return f"I'd like to, but I don't know how to \"{means}\" as one command yet."
            have["phrases"][key] = means
            self._remember("phrases", key)
            return f"Got it. When you say {m['said']}, I'll {means}."
        if len(said) <= 200 and _RULE.match(said) and not _NOT_RULE.search(said):
            if self.personal(said):
                return "That one is private, and my rules go to Google with every question, so I haven't kept it."
            rule = re.sub(_LEAD, "", said, flags=_I).rstrip(" .!")
            have["rules"] = [r for r in have["rules"] if plain(r["said"]) != plain(rule)][-_MOST + 1:]
            have["rules"].append({"said": rule, "on": date.today().isoformat()})
            self._remember("rules", rule)
            return "Got it. I'll stick to that."
        return None

    def _remember(self, part: str, key: str) -> None:
        have = self._have()
        have["order"] = [o for o in have["order"] if o != [part, key]][-60:] + [[part, key]]
        self._save()

    def _undo(self) -> str:
        have = self._have()
        while have["order"]:
            part, key = have["order"].pop()
            if part == "rules":
                left = [r for r in have["rules"] if r["said"] != key]
                gone, have["rules"] = len(left) < len(have["rules"]), left
            else:
                gone = have[part].pop(key, None) is not None
            if gone:
                self._save()
                return f"Okay, I've dropped \"{key}\"."
        return "There's nothing to drop."

    def _told(self) -> str:
        have = self._have()
        parts = [r["said"] for r in have["rules"]] + [f"\"{k}\" means {v}" for k, v in have["phrases"].items()]
        parts += [f"\"{k}\" means {v['means']}" for k, v in have["mistakes"].items() if v["times"] >= self.TWICE]
        if not parts:
            return "Nothing yet. Tell me things like \"from now on, keep it short\" or \"when I say study time, open Spotify\"."
        return "Here's what you've taught me:\n- " + "\n- ".join(parts)

    def rules(self) -> str:
        """For her prompts, newest last because the newest wins."""
        have = self._have()["rules"][-_MOST:]
        return "\n".join(f"- {r['said']}" for r in have)

    # -- what she picks up on the way ---------------------------------------------

    def means(self, text: str) -> str:
        """What they mean by it, if that was learned; else the text itself."""
        have, key = self._have(), plain(text)
        if key in have["phrases"]:
            return have["phrases"][key]
        slip = have["mistakes"].get(key)
        return slip["means"] if slip and slip["times"] >= self.TWICE else text

    def corrected(self, text: str, before: str, can_do: Callable[[str], bool]) -> str | None:
        """"No, I meant Spotify": the request to do now. Learned if it was a mishearing."""
        m = _MEANT.match(" ".join(text.replace("’", "'").split()))
        if m is None:
            return None
        means = m["means"].strip()
        self._have()["commands"].pop(plain(before), None)
        if not can_do(means):
            # "I meant Spotify" after "open spottily": the verb they had still stands.
            verb = re.match(r"\s*(open|play|close|start|show|switch to|go to|search for)\b", before, _I)
            means = f"{verb[1]} {means}" if verb and can_do(f"{verb[1]} {means}") else ""
        if not means:
            return None
        key = plain(before)
        # A real command said by mistake keeps its meaning; so does anything long or pointing.
        if key and len(key.split()) <= 8 and not can_do(before) and not _POINTS.search(before) and plain(means) != key:
            self._count("mistakes", key, means)
        return means

    def _count(self, part: str, key: str, means) -> None:
        have = self._have()
        old = have[part].pop(key, None)
        times = old["times"] + 1 if old and old["means"] == means else 1
        have[part][key] = {"means": means, "times": times}
        if part == "mistakes" and times == self.TWICE:
            self._remember(part, key)
        else:
            self._save()

    def picked(self, text: str, commands: list[str]) -> None:
        """A model turned these words into these harmless commands, and it worked."""
        key = plain(text)
        # "A bit louder" came back as "volume 30": right that once, wrong ever after.
        unsaid = _RELATIVE.search(text) and set(re.findall(r"\d+", " ".join(commands))) - set(re.findall(r"\d+", in_figures(text)))
        if key and not unsaid and 1 < len(key.split()) <= 12 and not _POINTS.search(text):
            self._count("commands", key, list(commands))

    def known(self, text: str) -> list[str] | None:
        """The commands for these words without asking a model, once seen twice."""
        seen = self._have()["commands"].get(plain(text))
        return list(seen["means"]) if seen and seen["times"] >= self.TWICE else None

    def wrong(self, text: str) -> None:
        """They objected right after it: learn it again from nothing."""
        gone = [part for part in ("commands", "mistakes") if self._have()[part].pop(plain(text), None)]
        if gone:
            self._save()
