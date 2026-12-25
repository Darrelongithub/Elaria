"""Sums, dates and clock questions worked out by code, never guessed."""

from __future__ import annotations

import ast
import operator
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, DivisionByZero, InvalidOperation
from zoneinfo import ZoneInfo

_I = re.IGNORECASE
_ONES = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_BIG = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_NUMBER = "|".join([*_ONES, *_TENS, *_BIG])
_ASK = re.compile(r"^\s*(?:(?:so|hey|ok|okay|and|elaria|please)[\s,]+)*(?:(?:can|could) you\s+)?"
                  r"(?:what(?:'s|\s+is|s)|how much is|calculate|work out|compute|tell me)?\s*", _I)
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_MONTHS = {m: n for n, m in enumerate(
    "january february march april may june july august september october november december".split(), 1)}
_DAYS = {"new year": (1, 1), "new years": (1, 1), "new year's": (1, 1), "new year's day": (1, 1),
         "christmas": (12, 25), "christmas day": (12, 25), "valentine's": (2, 14),
         "valentine's day": (2, 14), "valentines": (2, 14), "halloween": (10, 31)}
_CITIES = {"nairobi": "Africa/Nairobi", "london": "Europe/London", "paris": "Europe/Paris",
           "berlin": "Europe/Berlin", "new york": "America/New_York", "los angeles": "America/Los_Angeles",
           "chicago": "America/Chicago", "toronto": "America/Toronto", "tokyo": "Asia/Tokyo",
           "dubai": "Asia/Dubai", "delhi": "Asia/Kolkata", "mumbai": "Asia/Kolkata", "beijing": "Asia/Shanghai",
           "shanghai": "Asia/Shanghai", "singapore": "Asia/Singapore", "sydney": "Australia/Sydney",
           "lagos": "Africa/Lagos", "cairo": "Africa/Cairo", "johannesburg": "Africa/Johannesburg",
           "kampala": "Africa/Kampala", "kigali": "Africa/Kigali", "dar es salaam": "Africa/Dar_es_Salaam",
           "addis ababa": "Africa/Addis_Ababa", "istanbul": "Europe/Istanbul", "moscow": "Europe/Moscow"}
#: unit -> (kind, how many of the base)
_UNITS = {}
for _kind, _table in {
    "length": {"km kilometre kilometres kilometer kilometers": "1000", "m metre metres meter meters": "1",
               "cm centimetre centimetres centimeter centimeters": "0.01", "mile miles": "1609.344",
               "foot feet ft": "0.3048", "inch inches": "0.0254"},
    "weight": {"kg kilo kilos kilogram kilograms": "1000", "g gram grams": "1",
               "lb lbs pound pounds": "453.59237", "ounce ounces oz": "28.349523125"},
}.items():
    for _names, _size in _table.items():
        for _name in _names.split():
            _UNITS[_name] = (_kind, Decimal(_size))


def in_figures(text: str) -> str:
    """"eighteen" and "two hundred and five" as figures."""
    def one(m):
        total = part = 0
        for w in re.findall(r"[a-z]+", m[0].lower()):
            if w in _ONES:
                part += _ONES[w]
            elif w in _TENS:
                part += _TENS[w]
            elif w == "hundred":
                part = (part or 1) * 100
            elif w in _BIG:
                total, part = total + (part or 1) * _BIG[w], 0
        return str(total + part)
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    tens, ones = "|".join(_TENS), "|".join(_ONES)
    small = rf"(?:(?:{tens})(?:[\s-](?:{ones}))?|(?:{ones}))"
    return re.sub(rf"\b{small}(?:\s+(?:hundred|thousand|million)(?:\s+(?:and\s+)?{small}\b)?)*\b", one, text, flags=_I)


def say(value: Decimal) -> str:
    whole = round(value, 2)
    text = f"{whole:,.2f}".rstrip("0").rstrip(".")
    return text if whole == value else f"About {text}"


def _sum(text: str) -> Decimal | None:
    t = re.sub(r"\s+", " ", text.strip().rstrip("?.!= "))
    n = r"(\d+(?:\.\d+)?)"
    t = re.sub(rf"{n}\s*(?:%|percent|per cent)\s+of\s+{n}", r"(\1/100*\2)", t, flags=_I)
    for words, sign in ((r"multiplied by|times|x|×", "*"), (r"divided by|over|÷", "/"),
                        (r"plus|add", "+"), (r"minus|take away|less", "-")):
        t = re.sub(rf"(?<=[\d)])\s*(?:\b(?:{words})\b|[×÷])\s*(?=[\d(])", sign, t, flags=_I)
    if len(t) > 80 or not re.fullmatch(r"[\d.+\-*/() ]+", t) or not re.search(r"[\d)]\s*[+\-*/]", t) or "**" in t:
        return None
    if re.fullmatch(r"\d{1,4}\s*([-/])\s*\d{1,2}(?:\s*\1\s*\d{1,4})?", t) and "/" in text + "-" and " " not in text.strip():
        return None                               # 24/12/2026 is a date
    try:
        return _walk(ast.parse(t.strip(), mode="eval").body)
    except (SyntaxError, ValueError, DivisionByZero, InvalidOperation, ZeroDivisionError):
        return None


def _walk(node) -> Decimal:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return Decimal(str(node.value))
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_walk(node.left), _walk(node.right))
    raise ValueError("not a sum")


def _clock(at: datetime) -> str:
    return f"{at:%I}".lstrip("0") + f":{at:%M}" + f" {at:%p}"


def _arrival(text: str) -> str | None:
    if not re.search(r"\b(?:arrive|get there|be there|finish|done|end)\b", text, _I):
        return None
    start = re.search(r"\b(?:leave|start|begin|set off|go)\s+at\s+(\d{1,2})(?:[:. ](\d{2}))?\s*(am|pm)?\b", text, _I)
    took = re.search(r"\b(?:takes?|lasts?|is)\s+(?:about\s+)?(?:(\d+)\s*(?:hours?|hrs?|h))?\s*(?:and\s+)?"
                     r"(?:(\d+)\s*(?:minutes?|mins?|m)?)?\b", text, _I)
    if not start or not took or not (took[1] or took[2]) or int(start[1]) > 23 or int(start[2] or 0) > 59:
        return None
    if not took[1] and not re.search(r"min", took[0], _I):
        return None
    hour = int(start[1]) % 12 + 12 if (start[3] or "").lower() == "pm" else (
        int(start[1]) % 12 if start[3] else int(start[1]))
    end = datetime(2000, 1, 1, hour, int(start[2] or 0)) + timedelta(
        hours=int(took[1] or 0), minutes=int(took[2] or 0))
    return f"At {_clock(end) if start[3] else _clock(end)[:-3]}."


def _until(text: str, today: date) -> str | None:
    m = re.fullmatch(r"how (?:many days|long)\s+(?:is it\s+|are there\s+|left\s+)?(?:un)?(?:til|till|to)\s+(.+?)[?.! ]*", text, _I)
    if not m:
        return None
    name = re.sub(r"^the\s+", "", m[1].lower().replace("’", "'"))
    when = _DAYS.get(name)
    if not when and (d := re.fullmatch(r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)|([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?)", name)):
        month = _MONTHS.get(d[2] or d[3])
        when = (month, int(d[1] or d[4])) if month else None
    if not when:
        return None
    for year in range(today.year, today.year + 5):
        try:
            then = date(year, *when)
        except ValueError:
            continue
        if then >= today:
            left = (then - today).days
            return ("That's today." if not left else "That's tomorrow." if left == 1 else
                    f"{left} days. It's on a {then:%A}.")
    return None


def _convert(text: str) -> str | None:
    unit = "|".join(sorted(_UNITS, key=len, reverse=True))
    m = (re.fullmatch(rf"(?:convert\s+)?(\d+(?:\.\d+)?)\s*({unit})\s+(?:in|to|into)\s+({unit})[?.! ]*", text, _I)
         or None)
    if m:
        n, a, b = Decimal(m[1]), m[2].lower(), m[3].lower()
    elif m := re.fullmatch(rf"how many\s+({unit})\s+(?:is|are|in)\s+(\d+(?:\.\d+)?)\s*({unit})[?.! ]*", text, _I):
        n, a, b = Decimal(m[2]), m[3].lower(), m[1].lower()
    elif m := re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(?:degrees\s+)?(c|celsius|f|fahrenheit)\s+(?:in|to)\s+"
                           r"(c|celsius|f|fahrenheit)[?.! ]*", text, _I):
        n, a, b = Decimal(m[1]), m[2][0].lower(), m[3][0].lower()
        if a == b:
            return None
        out = n * 9 / 5 + 32 if a == "c" else (n - 32) * 5 / 9
        return f"{say(out)} degrees {'Fahrenheit' if b == 'f' else 'Celsius'}."
    else:
        return None
    if _UNITS[a][0] != _UNITS[b][0]:
        return None
    return f"{say(n * _UNITS[a][1] / _UNITS[b][1])} {b}."


def _elsewhere(text: str, now: datetime) -> str | None:
    m = re.fullmatch(r"(?:what(?:'s| is)?\s+)?(?:the\s+)?time\s+(?:is\s+it\s+)?(?:right\s+now\s+)?in\s+([a-z ]+?)"
                     r"(?:\s+(?:right\s+)?now)?[?.! ]*", text.strip().replace("’", "'"), _I)
    zone = _CITIES.get(m[1].lower()) if m else None
    if not zone:
        return None
    there = now.astimezone(ZoneInfo(zone))
    day = "" if there.date() == now.date() else f" on {there:%A}"
    return f"It's {_clock(there)}{day} in {m[1].title()}."


def _which_day(text: str, today: date) -> str | None:
    """"What day is it tomorrow", "what's the date in 2 weeks"."""
    m = re.fullmatch(r"what(?:'s| is| was| will)?\s+(?:the\s+)?(?:date|day)(?:\s+(?:is|was|will)(?:\s+it)?(?:\s+be)?)?\s+"
                     r"(?:(?:on\s+)?(tomorrow|yesterday)|in\s+(\d{1,4})\s+(day|week)s?(?:'? time)?)[?.! ]*", text, _I)
    if not m:
        return None
    ahead = {"tomorrow": 1, "yesterday": -1}[m[1].lower()] if m[1] else int(m[2]) * (7 if m[3].lower() == "week" else 1)
    day = today + timedelta(days=ahead)
    return f"{day:%A}, {day:%B} {day.day}{'' if day.year == today.year else f', {day.year}'}."


def solve(text: str, now: datetime | None = None) -> str | None:
    """The answer to a sum, date or clock question, or None if it isn't plainly one."""
    now = now or datetime.now().astimezone()
    raw = " ".join(str(text or "").replace("’", "'").split())
    if not raw or len(raw) > 200:
        return None
    if there := _elsewhere(raw, now):
        return there
    figures = in_figures(raw)
    ask = _ASK.sub("", figures, count=1)
    if (value := _sum(ask)) is not None:
        return f"{say(value)}."
    return _convert(ask) or _until(ask, now.date()) or _which_day(figures, now.date()) or _arrival(figures)
