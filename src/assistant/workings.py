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
_ASK = re.compile(r"^\s*(?:(?:so|hey|ok|okay|and|(?:tiema|elaria)|please)[\s,]+)*(?:(?:can|could) you\s+)?"
                  r"(?:what(?:'s|\s+is|s)|how much is|calculate|work out|compute|tell me)?\s*", _I)
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_MONTHS = {m: n for n, m in enumerate(
    "january february march april may june july august september october november december".split(), 1)}
_DAYS = {"new year": (1, 1), "new years": (1, 1), "new year's": (1, 1), "new year's day": (1, 1),
         "christmas": (12, 25), "christmas day": (12, 25), "valentine's": (2, 14),
         "valentine's day": (2, 14), "valentines": (2, 14), "halloween": (10, 31),
         "boxing": (12, 26), "christmas eve": (12, 24), "new year's eve": (12, 31), "new years eve": (12, 31),
         # Kenya's
         "labour": (5, 1), "madaraka": (6, 1), "mazingira": (10, 10), "mashujaa": (10, 20), "jamhuri": (12, 12)}
_WEEK = "monday tuesday wednesday thursday friday saturday sunday".split()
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
    "volume": {"litre litres liter liters l": "1", "ml millilitre millilitres milliliter milliliters": "0.001",
               "cup cups": "0.25", "tablespoon tablespoons tbsp": "0.015", "teaspoon teaspoons tsp": "0.005"},
    "time": {"second seconds": "1", "minute minutes": "60", "hour hours": "3600", "day days": "86400", "week weeks": "604800"},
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


def easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    return date(year, (h + k - 7 * m + 114) // 31, (h + k - 7 * m + 114) % 31 + 1)


def _find_day(name: str, today: date, way: int = 1) -> date | None:
    """"The 14th of February", "christmas next year", "last monday", "easter".

    With no year it is the nearest one ahead, or behind for `way` -1.
    """
    name = re.sub(r"^(?:on\s+)?(?:the\s+|this\s+)?", "", name.lower().strip(" ?.!"))
    if name in ("today", "now"):
        return today
    if name in ("tomorrow", "yesterday"):
        return today + timedelta(days=1 if name == "tomorrow" else -1)
    if m := re.fullmatch(rf"(next|last|coming)?\s*({'|'.join(_WEEK)})", name):
        gap = (_WEEK.index(m[2]) - today.weekday()) % 7 or 7
        back = m[1] == "last" or (not m[1] and way < 0)
        return today + timedelta(days=(gap - 7 or -7) if back else gap)
    year, said = None, re.fullmatch(r"(.+?),?\s+(?:(?:in\s+|of\s+)?(\d{4})|(next|last|this)\s+year)", name)
    if said:
        name = said[1]
        year = int(said[2]) if said[2] else today.year + {"next": 1, "last": -1, "this": 0}[said[3]]
    when = _DAYS.get(name) or _DAYS.get(name.removesuffix(" day"))
    if not when and (d := re.fullmatch(r"(?:(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)|([a-z]+)\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?)", name)):
        month = _MONTHS.get(d[2] or d[3])
        when = (month, int(d[1] or d[4])) if month else None
    moving = {"easter": 0, "easter sunday": 0, "good friday": -2, "easter monday": 1}.get(name)
    if (not when and moving is None) or (year is not None and not 1 <= year <= 9998):
        return None
    # Nine years reaches a 29 February from anywhere, 2100 included.
    for y in ([year] if year is not None else range(today.year, today.year + 9 * way, way)):
        try:
            then = easter(y) + timedelta(days=moving) if moving is not None else date(y, *when)
        except ValueError:
            continue
        if year is not None or (then - today).days * way >= 0:
            return then
    return None


def _count(n: int, thing: str) -> str:
    return f"{n:,} {thing}{'' if n == 1 else 's'}"


def _until(text: str, today: date) -> str | None:
    """How far off a day is, or how long ago, or between two."""
    if m := re.fullmatch(r"how (?:many (days|weeks)|long)\s+(?:is it\s+|are there\s+|are\s+|is\s+)?(?:between|from)\s+(.+?)\s+(?:and|to|until)\s+(.+)", text, _I):
        a, b = _find_day(m[2], today), _find_day(m[3], today)
        if a and b and b < a and not re.search(r"\d{4}|\byear\b", m[3]):
            b = _find_day(m[3], a)
        return _far(abs((b - a).days), m[1]) + "." if a and b else None
    m = re.fullmatch(r"how (?:many (days|weeks)|long)\s+(?:is it\s+|are there\s+|are\s+|has it been\s+|left\s+)?((?:un)?(?:til|till)|to|since)\s+(.+)", text, _I)
    if not m:
        return None
    way = -1 if m[2].lower() == "since" else 1
    then = _find_day(m[3], today, way)
    left = (then - today).days * way if then else -1
    if left < 0:
        return None
    if left < 2:
        return "That's today." if not left else "That's tomorrow." if way > 0 else "That was yesterday."
    return f"{_far(left, m[1])}. It {'was' if way < 0 else 'is'} on a {then:%A}.".replace("It is", "It's")


def _far(days: int, unit: str | None) -> str:
    if str(unit or "").lower() != "weeks" or days < 7:
        return _count(days, "day")
    return _count(days // 7, "week") + (f" and {_count(days % 7, 'day')}" if days % 7 else "")


def _convert(text: str) -> str | None:
    unit = "|".join(sorted(_UNITS, key=len, reverse=True))
    m = (re.fullmatch(rf"(?:convert\s+)?(\d+(?:\.\d+)?)\s*({unit})\s+(?:in|to|into)\s+({unit})[?.! ]*", text, _I)
         or None)
    if m:
        n, a, b = Decimal(m[1]), m[2].lower(), m[3].lower()
    elif m := re.fullmatch(rf"how many\s+({unit})\s+(?:is|(?:are\s+(?:there\s+)?)?in|are)\s+(an?|\d+(?:\.\d+)?)\s*({unit})[?.! ]*", text, _I):
        n, a, b = Decimal(1 if m[2][0] in "aA" else m[2]), m[3].lower(), m[1].lower()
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


def _spell(day: date, today: date) -> str:
    return f"{day:%A}, {day:%B} {day.day}{'' if day.year == today.year else f', {day.year}'}."


def _which_day(text: str, today: date) -> str | None:
    """"What day is it tomorrow", "what's the date in 2 weeks", "what day was christmas"."""
    text = re.sub(r"^(?:(?:remind|tell)\s+me|do you know)\s+(?=what|when)", "", text, flags=_I).rstrip(" ?.!")
    if re.fullmatch(r"what\s+week\s+(?:of\s+the\s+year\s+)?(?:is\s+it|are\s+we\s+in)(?:\s+now)?", text, _I):
        return f"Week {today.isocalendar().week}."
    if m := re.fullmatch(r"(?:is|was|will)\s+(\d{4})\s+(?:be\s+)?a\s+leap\s+year", text, _I):
        y = int(m[1])
        return f"{'Yes' if y % 4 == 0 and (y % 100 or y % 400 == 0) else 'No'}."
    if m := re.fullmatch(rf"how many days\s+(?:are\s+(?:there\s+)?in|does|in)\s+({'|'.join(_MONTHS)})(?:\s+(\d{{4}}))?(?:\s+have)?", text, _I):
        y, n = int(m[2] or today.year), _MONTHS[m[1].lower()]
        if not 1 <= y <= 9998:
            return None
        days = ((date(y + 1, 1, 1) if n == 12 else date(y, n + 1, 1)) - date(y, n, 1)).days
        return f"{days}{', or 29 in a leap year' if n == 2 and not m[2] and days == 28 else ''}."
    if m := re.fullmatch(r"what(?:'s| is| was| will)?\s+(?:the\s+)?(?:date|day)(?:\s+(?:is|was|will)(?:\s+it)?(?:\s+be)?)?\s+in\s+(\d{1,4})\s+(day|week)s?(?:'? time)?", text, _I):
        return _spell(today + timedelta(days=int(m[1]) * (7 if m[2].lower() == "week" else 1)), today)
    m = (re.fullmatch(r"(?:what(?:'s|\s+is|\s+was|\s+will)?\s+(?:the\s+)?(?:date|day(?:\s+of\s+the\s+week)?)|when)(?:'s)?(\s+(?:is|was|will|did|does))?(?:\s+it)?(?:\s+be)?"
                      r"(?:\s+(?:on|of))?\s+(.+?)(\s+(?:be|on|fall(?:\s+on)?|was|is))?(?:\s+on)?", text, _I))
    if not m:
        return None
    past = bool(re.search(r"\b(?:was|did)\b", text, _I))
    then = _find_day(m[2], today, -1 if past else 1)
    return _spell(then, today) if then else None


def _in_hours(text: str, now: datetime) -> str | None:
    m = re.fullmatch(r"what(?:'s|\s+is)?\s+(?:the\s+)?time\s+(?:will\s+it\s+be\s+|is\s+it\s+)?in\s+(?:(\d{1,3})\s+(hour|minute)s?|(half an|an) hour)(?:'? time)?[?.! ]*", text, _I)
    if m:
        mins = {"half an": 30, "an": 60}[m[3].lower()] if m[3] else int(m[1]) * (60 if m[2].lower() == "hour" else 1)
        then = now + timedelta(minutes=mins)
        return f"{_clock(then)}{'' if then.date() == now.date() else f' on {then:%A}'}."
    if m := re.fullmatch(r"how (?:long|many hours)\s+(?:is it\s+|are\s+(?:there\s+)?|left\s+)?(?:un)?(?:til|till|to)\s+(midnight|midday|noon)[?.! ]*", text, _I):
        left = ((0 if m[1].lower() == "midnight" else 12) * 60 - now.hour * 60 - now.minute) % 1440
        parts = [_count(n, w) for n, w in ((left // 60, "hour"), (left % 60, "minute")) if n]
        return f"{' and '.join(parts) or 'Right now'}."
    return None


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
    if (value := _sum(ask)) is not None and abs(value) < Decimal(10) ** 20:
        return f"{say(value)}."
    plain = ask.rstrip(" ?.!")
    if m := re.fullmatch(r"(?:the\s+)?square root of (\d{1,12})", plain, _I):
        return f"{say(Decimal(m[1]).sqrt())}."
    if (m := re.fullmatch(r"(?:split|share|divide)\s+(\d+(?:\.\d+)?)\s+(?:between|among|by|into)\s+(\d{1,6})(?:\s+(?:people|ways|of us|friends|parts))?", plain, _I)) and int(m[2]):
        return f"{say(Decimal(m[1]) / int(m[2]))}{' each' if not re.search(r' by ', plain) else ''}."
    today = now.date()
    return _convert(ask) or _in_hours(figures, now) or _until(plain, today) or _which_day(figures, today) or _arrival(figures)
