"""The commands he gives in Kiswahili, put into the English her desk already does.

Only whole, plain commands; anything else is conversation and is left alone.
Kiswahili hours start at dawn: saa moja asubuhi is 7 AM, saa mbili usiku 8 PM.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

_I = re.IGNORECASE
_NUMBERS = {w: n for n, w in enumerate("sifuri moja mbili tatu nne tano sita saba nane tisa kumi".split())} | {
    "kumi na moja": 11, "kumi na mbili": 12, "kumi na tano": 15, "ishirini": 20, "thelathini": 30, "arobaini": 40, "arobaini na tano": 45, "hamsini": 50}
_N = r"(?:\d{1,3}|" + "|".join(sorted(_NUMBERS, key=len, reverse=True)) + ")"
_PART = r"alfajiri|asubuhi|mchana|alasiri|jioni|usiku"
_DAY = r"leo|kesho"
_AT = re.compile(rf"\b(?:(?P<day>{_DAY})\s+)?(?:(?P<part0>{_PART})\s+)?saa\s+(?P<hour>{_N})(?:\s+(?P<more>na\s+nusu|na\s+robo|kasorobo|kasoro\s+robo|na\s+dakika\s+(?P<minutes>{_N})))?"
                 rf"(?:\s+(?:ya\s+|za\s+)?(?P<part>{_PART}))?(?:\s+(?:ya\s+)?(?P<day2>{_DAY}))?\b", _I)
_IN = re.compile(rf"\b(?:baada\s+ya\s+|ndani\s+ya\s+)(?P<unit>dakika|masaa|saa)\s+(?P<n>{_N})\b", _I)
_REMIND = re.compile(r"^(?:ni|u?ni)?kumbushe\s+(.+)$", _I)
_START = re.compile(r"^(?:(?:tafadhali|tiema|elaria|hebu|sasa|naomba)[\s,]+)+|[\s,]+tafadhali$", _I)

_SAME = [(re.compile(rf"^(?:{said})$", _I), do) for said, do in (
    (r"(?:sasa\s+)?(?:ni\s+)?saa\s+ngapi(?:\s+(?:sasa|saa\s+hii))?", "what time is it"),
    (r"(?:leo\s+(?:ni\s+)?)?tarehe\s+(?:ngapi|gani)(?:\s+leo)?", "what's the date"),
    (r"(?:futa|ondoa|ghairi)\s+vikumbusho\s+vy(?:angu|ote)(?:\s+vyote)?", "cancel all my reminders"),
    (r"(?:futa|ondoa|ghairi)\s+kikumbusho(?:\s+(?:changu|hicho|hiki|cha\s+mwisho))?", "cancel my reminder"),
    (r"(?:nionyeshe|nisomee|niambie|nina|kuna)\s+vikumbusho(?:\s+(?:vyangu|gani))*", "what reminders do i have"),
    (r"(?:simamisha|zima|sitisha)\s+(?:muziki|wimbo)", "pause the music"),
    (r"(?:cheza|weka|washa)\s+(?:muziki|nyimbo)", "play some music"),
    (r"(?:weka\s+)?wimbo\s+(?:unaofuata|mwingine)", "next song"),
    (r"(?:ongeza|pandisha)\s+sauti(?:\s+kidogo)?", "turn it up"),
    (r"(?:punguza|shusha)\s+sauti(?:\s+kidogo)?", "turn it down"),
    (r"zima\s+sauti", "mute"), (r"washa\s+sauti", "unmute"),
    (r"(?:(?:ni)?ambie\s+)?hali\s+ya\s+hewa(?:\s+(?:ya\s+)?leo)?(?:\s+(?:ni\s+gani|ikoje|iko\s*je))?", "what's the weather today"),
    (r"(?:(?:ni)?ambie\s+)?hali\s+ya\s+hewa\s+(?:ya\s+)?kesho(?:\s+(?:ni\s+gani|ikoje|itakuwaje))?", "what's the weather tomorrow"),
    (r"(?:piga|chukua)\s+(?:picha\s+ya\s+skrini|screenshot)", "take a screenshot"),
)]
_WITH = [(re.compile(rf"^(?:{said})\s+(.+)$", _I), do) for said, do in (
    (r"fungua", "open"), (r"funga", "close"), (r"cheza", "play"))]


def _number(word: str) -> int:
    return int(word) if word.isdigit() else _NUMBERS[" ".join(word.lower().split())]


def _clock(m: re.Match, now: datetime) -> datetime | None:
    said = _number(m["hour"])
    if not 1 <= said <= 12:
        return None
    part = (m["part"] or m["part0"] or "").lower()
    hour = (said + 6) % 12                    # on an English clock face
    more = (m["more"] or "").lower()
    shift = 30 if "nusu" in more else -15 if "kasoro" in more else 15 if "robo" in more else _number(m["minutes"]) if m["minutes"] else 0
    if part in ("asubuhi", "alfajiri"):
        night = False
    elif part in ("mchana", "alasiri", "jioni"):
        night = True
    elif part == "usiku":
        night = said < 6 or said == 12       # saa sita usiku is midnight, then the small hours
    else:
        night = None
    day = (m["day"] or m["day2"] or "").lower()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day == "kesho")
    times = [start + timedelta(hours=hour + 12 * half, minutes=shift) for half in ((0, 1) if night is None else (int(night),))]
    if day:
        return next((t for t in times if t > now), None)
    times += [t + timedelta(days=1) for t in times]
    return next(t for t in times if t > now)


def english(text: str, now: datetime | None = None) -> str | None:
    """The same command in English, or None if it isn't one of these."""
    said = " ".join(str(text or "").replace("’", "'").split()).strip(" .?!")
    said = _START.sub("", said).strip(" ,")
    if not said or len(said) > 200:
        return None
    for shape, do in _SAME:
        if shape.match(said):
            return do
    if m := _REMIND.match(said):
        what, now = m[1], now or datetime.now()
        if i := _IN.search(what):
            when, cut = f"in {_number(i['n'])} {'minutes' if i['unit'].lower() == 'dakika' else 'hours'}", i.span()
        elif (a := _AT.search(what)) and (due := _clock(a, now)):
            day = "tomorrow" if due.date() == now.date() + timedelta(days=1) else "today"
            when, cut = f"{day} at {due:%-I:%M %p}", a.span()
        else:
            return None
        what = " ".join(f"{what[:cut[0]]} {what[cut[1]:]}".split()).strip(" ,")
        return f"remind me to {what} {when}" if what else None
    if m := re.match(r"^badili(?:sha)?\s+jina\s+la\s+(?:faili\s+)?(.+?)\s+(?:kuwa|liwe|iwe)\s+(.+)$", said, _I):
        return f"rename {m[1]} to {m[2]}"
    for shape, do in _WITH:
        if m := shape.match(said):
            return f"{do} {'it' if re.fullmatch(r'hiyo|hii|hicho|hiki|hilo|hili|ile|hapo', m[1], _I) else m[1]}"
    return None


def _hour(at: datetime) -> str:
    """8 PM as "saa 2:00 usiku"."""
    part = ("usiku" if at.hour < 4 or at.hour >= 19 else "alfajiri" if at.hour < 6 else "asubuhi" if at.hour < 12 else "mchana" if at.hour < 16 else "jioni")
    return f"saa {(at.hour - 6) % 12 or 12}{f':{at:%M}' if at.minute else ''} {part}"


def back(reply: str) -> str:
    """The desk's commonest answers, in the language he asked in. The rest stay as they are."""
    if m := re.fullmatch(r"I'll remind you (tomorrow )?at (\d{1,2}:\d\d [AP]M): (.+)\.", reply):
        return f"Nitakukumbusha {'kesho ' if m[1] else ''}{_hour(datetime.strptime(m[2], '%I:%M %p'))}: {m[3]}."  # noqa: DTZ007
    if m := re.fullmatch(r"It's (\d{1,2}:\d\d [AP]M)\.", reply):
        return f"Ni {_hour(datetime.strptime(m[1], '%I:%M %p'))}."  # noqa: DTZ007
    if m := re.fullmatch(r"Cancelled: (.+)\.", reply):
        return f"Nimefuta kikumbusho: {m[1]}."
    if re.fullmatch(r"No reminders(?: \w+)* (?:is|are)? ?set\.|No reminders set\.", reply):
        return "Hakuna vikumbusho."
    return reply
