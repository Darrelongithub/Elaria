"""Phrase hotword layer — start-anchored wake matching on transcripts (§13.4).

Adopted from the external hotword submission (HOTWORD-REVIEW.md A1), with its
conflicting parts deliberately absent: no acoustic/energy trigger (a loud sound
must never open a command session — speaker-verified activation stays the only
authority), no fixed-sleep auto-stop.

The whole layer is pure text matching: zero tokens, zero network. It sits in
front of `intents.route()` on the ask/talk path so a wake phrase addresses her
without changing the grammar underneath:

    "Tiema, status"           -> strip wake -> "status"  -> local intent
    "Tiema, cost"             -> strip wake -> "cost"    -> local intent
    "Tiema"                   -> check-in (the settled terse greeting)
    "What can you do, Tiema"  -> NO match (mid-sentence mentions never trigger)
    "Tiemaish ideas"          -> NO match (word boundary required)

Start-anchoring is the whole safety property: a false local match answers with
total confidence, so the wake phrase only counts at the very start of the turn.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Longest first so "hey tiema" wins over "tiema". She was Elaria until
# 2026-12-26, and still answers to it.
WAKE_PHRASES: tuple[str, ...] = (
    "hey tiema", "ok tiema", "hi tiema", "tiema",
    "hey elaria", "ok elaria", "hi elaria", "elaria")

# After the phrase: end of string, or a separator (never a word character —
# "Tiemaish" must not wake).
_SEPARATORS = ",.!?;:—-\"'()[]{} \t"


@dataclass(frozen=True)
class WakeMatch:
    phrase: str          # the wake phrase that matched (lowercased)
    remainder: str       # what is left after stripping the phrase + separators
    is_checkin: bool     # "Tiema" (or "hey Tiema") alone: a check-in, not a command


#: What the transcriber has written for her name, from real sessions. The ones
#: that are also people's names only count when a comma shows they are addressed.
_MISHEARD = re.compile(
    r"(?:(?:hey|ok|okay|hi)[\s,]+)?(?:(?:tiemma|tiyema|teema|teemma|tee[\s-]?emma|ellaria|elariah|alaria|ilaria|elarya)\b|"
    r"(?:tima|tema|tiama|teama|t[\s-]emma|hilaria|hillaria|elijah|eliria)(?=\s*[,:!?]))", re.IGNORECASE)


#: Her name as a small local model writes it: "Tima", "Tee-Emma"; and for the old
#: one "Larry", "Hilaria", "hail area". "Team", "Emma", "Maria" and "area" don't fit.
_CALLED = re.compile(
    r"(?:^|[.!?]\s+)\W*(?:(?:hey|hi|ok|okay)\W+)?t(?:i|y|e|ee|ea)[\s-]?y?[aei]?m{1,2}ah?\b|"
    r",\s*(?:(?:hey|hi|ok|okay)\W+)?ti?e?ma\b|"
    r"(?:^|[.!?]\s+)\W*(?:(?:hey|hi|ok|okay)\W+)?h?[aeiou]*l+\s?[aeiouy]+r+[aeiouy]+\b"
    r"|(?:^|[.!?]\s+)\W*(?:(?:hey|hi|ok|okay)\W+)?hail\s+area\b"
    # "Testing, Tiema, can you hear me?": mid-sentence, only spelled as a name.
    r"|,\s*(?:(?:hey|hi|ok|okay)\W+)?h?[aei]l+[ae]ria\b", re.IGNORECASE)


def phrase_of(heard: str) -> str:
    """Which of her names a misheard one was."""
    return "tiema" if re.search(r"\bt", heard, re.IGNORECASE) else "elaria"


def called_by_name(heard: str) -> bool:
    """Does a sentence in a rough transcript begin by calling her?

    The acoustic spotter also fires on "Maria" and "area". This is the check
    that somebody was talking to her and not about something else.
    """
    return bool(_CALLED.search(str(heard or "")))


def match_wake(text: str) -> WakeMatch | None:
    """Start-anchored wake match, or None. Mid-sentence mentions never trigger."""
    stripped = (text or "").strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    for phrase in WAKE_PHRASES:
        if not lowered.startswith(phrase):
            continue
        tail = stripped[len(phrase):]
        if tail and tail[0].isalnum():
            continue  # "Tiemaish …" — not a wake phrase
        remainder = tail.lstrip(_SEPARATORS).strip()
        return WakeMatch(phrase=phrase, remainder=remainder,
                         is_checkin=not remainder)
    misheard = _MISHEARD.match(stripped)
    if misheard:
        remainder = stripped[misheard.end():].lstrip(_SEPARATORS).strip()
        return WakeMatch(phrase=phrase_of(misheard[0]), remainder=remainder,
                         is_checkin=not remainder)
    return None


def effective_text(text: str) -> str:
    """The turn to route/answer: wake phrase stripped, original otherwise.

    A wake phrase is addressing her, not content: "Tiema, status" must reach
    the intent ladder as "status" (zero Gemini calls). Non-wake turns pass
    through untouched.
    """
    match = match_wake(text)
    return match.remainder if match is not None else text
