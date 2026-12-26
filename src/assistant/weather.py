"""The weather, from Open-Meteo: free, no key, and told only which town."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from datetime import date, timedelta
from urllib.parse import urlencode

_I = re.IGNORECASE
_WEEK = "monday tuesday wednesday thursday friday saturday sunday".split()
_WHEN = rf"(?P<when>right\s+now|now|today|tonight|tomorrow|this\s+week|this\s+weekend|(?:on\s+|this\s+|next\s+)?(?:{'|'.join(_WEEK)}))"
_WHERE = r"(?:in|for|at)\s+(?P<where>(?!the\b|my\b|a\b|\d)[^\W\d_][^\W\d_' -]*(?:[ '-][^\W\d_]+){0,3}?)"
_END = rf"(?:\s+(?:like|outside|going\s+to\s+be))*(?:\s+(?:for\s+)?{_WHEN})?(?:\s+{_WHERE})?(?:\s+(?:for\s+)?{_WHEN.replace('when', 'when2')})?"
_ASKS = (
    ("weather", rf"(?:(?:what(?:'s|s|\s+is|\s+will)?|how(?:'s|s|\s+is)?|check|tell\s+me|give\s+me)\s+)?(?:the\s+)?(?:weather|forecast)(?:\s+(?:forecast|be))?{_END}"),
    ("rain", rf"(?:is\s+it\s+(?:going\s+to\s+|gonna\s+)|will\s+it\s+|is\s+it\s+)rain(?:ing)?{_END}|(?:will|do)\s+i\s+need\s+(?:an\s+umbrella|a\s+jacket){_END.replace('when', 'w3').replace('where', 'p3')}"),
    ("weather", rf"how\s+(?:hot|cold|warm)\s+(?:is\s+it|will\s+it\s+be)(?=$|\s+(?:outside|today|now|right|tomorrow|tonight|in|on)){_END}|(?:is|will)\s+it\s+(?:be\s+)?(?:hot|cold|sunny|cloudy){_END.replace('when', 'w3').replace('where', 'p3')}"),
)
_RULES = tuple((what, re.compile(rf"(?:{rule})$", _I)) for what, rule in _ASKS)
_SKY = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "foggy", 48: "foggy", 51: "light drizzle", 53: "drizzle",
        55: "steady drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 71: "light snow", 73: "snow", 75: "heavy snow",
        80: "showers", 81: "heavy showers", 82: "very heavy showers", 95: "thunderstorms", 96: "thunderstorms and hail", 99: "thunderstorms and hail"}


def parse(ask: str) -> dict | None:
    for what, rule in _RULES:
        if m := rule.match(ask):
            said = {k: v for k, v in m.groupdict().items() if v}
            when = next((said[k] for k in ("when", "when2", "w3", "w32") if k in said), "")
            return {"what": what, "when": re.sub(r"^(?:on|this|next)\s+(?!week)|\s+", lambda x: " " if x[0].isspace() else "", when.lower()).strip(),
                    "where": said.get("where") or said.get("p3") or ""}
    return None


_THEN = re.compile(rf"(?:(?:and|what|how)\s+)*(?:about\s+|and\s+)?(?:(?:for|on)\s+)?(?:{_WHEN}|{_WHERE.replace('for|at', 'for|at|about')}|(?:about|and)\s+(?P<bare>[^\W\d_]{{3,20}}))", _I)


def follow_up(ask: str, last: dict) -> dict | None:
    """"What about Sunday", "and in Mombasa", straight after the weather."""
    m = _THEN.fullmatch(ask)
    if m is None or not re.match(r"(?:and|what|how|in|on|for)\b", ask, _I):
        return None
    when = re.sub(r"^(?:on|this|next)\s+(?!week)", "", (m["when"] or "").lower())
    where = m["where"] or ""
    if m["bare"] or not (when or where):
        return None
    return {"what": last["what"], "when": when or last["when"], "where": where or last["where"]}


def home_town() -> str:
    """The town the clock is set to; nothing nearer is known or sent."""
    try:
        return os.readlink("/etc/localtime").rsplit("/", 1)[-1].replace("_", " ")
    except OSError:
        return ""


def _get(url: str, **asked) -> dict:
    request = urllib.request.Request(f"{url}?{urlencode(asked)}", headers={"User-Agent": "Elaria"})
    with urllib.request.urlopen(request, timeout=6) as reply:
        return json.loads(reply.read(200_000))


def _day(when: str, today: date) -> date:
    if when == "tomorrow":
        return today + timedelta(days=1)
    if when == "this weekend":
        when = "saturday" if today.weekday() < 5 else ""
    return today + timedelta(days=(_WEEK.index(when) - today.weekday()) % 7) if when in _WEEK else today


_kept: dict[str, tuple[float, str, dict]] = {}


def _look(place: str, get) -> tuple[str, dict] | None:
    """(the town's name, its forecast), kept ten minutes; None when there is no such place."""
    held = _kept.get(place.casefold())
    if held and time.monotonic() - held[0] < 600:
        return held[1], held[2]
    found = (get("https://geocoding-api.open-meteo.com/v1/search", name=place, count=1, language="en").get("results") or [None])[0]
    if found is None:
        return None
    sky = get("https://api.open-meteo.com/v1/forecast", latitude=round(found["latitude"], 2), longitude=round(found["longitude"], 2),
              current="temperature_2m,weather_code", timezone="auto", forecast_days=7,
              daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max")
    _kept[place.casefold()] = time.monotonic(), str(found["name"]), sky
    return str(found["name"]), sky


def report(what: str, when: str, where: str, *, get=_get) -> tuple[str, bool]:
    """(what to say, whether it worked)"""
    place = where or home_town()
    if not place:
        return "Which town? Say: weather in Nairobi.", False
    try:
        found = _look(place, get)
        if found is None:
            return f"I can't find a place called {place}.", False
        town, sky = found
        days, now = sky["daily"], sky["current"]
        today = date.fromisoformat(days["time"][0])
        day = _day(when, today)
        n = days["time"].index(day.isoformat())
        high, low = round(days["temperature_2m_max"][n]), round(days["temperature_2m_min"][n])
        chance, kind = int(days["precipitation_probability_max"][n] or 0), _SKY.get(days["weather_code"][n], "mixed")
        named = {"0": "today", "1": "tomorrow"}.get(str((day - today).days), f"on {day:%A}")
        if when == "this week":
            wet = [f"{date.fromisoformat(d):%A}" for d, p in zip(days["time"], days["precipitation_probability_max"], strict=True) if (p or 0) >= 60]
            rain = f"Rain is likely on {', '.join(wet)}." if 0 < len(wet) < 7 else "Rain is likely every day." if wet else "No day looks very wet."
            return (f"{town} this week: {round(min(days['temperature_2m_min']))} to {round(max(days['temperature_2m_max']))} degrees. {rain}"), True
        if what == "rain":
            word = "Very likely" if chance >= 80 else "Probably" if chance >= 55 else "Maybe" if chance >= 30 else "Unlikely"
            return f"{word}: {chance} percent chance of rain in {town} {named}.", True
        if n == 0:
            return (f"{town}: {round(now['temperature_2m'])} degrees and {_SKY.get(now['weather_code'], 'mixed')} now. "
                    f"Today goes up to {high}, with a {chance} percent chance of rain."), True
        return f"{town} {named}: {kind}, {low} to {high} degrees, {chance} percent chance of rain.", True
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return "I couldn't get the weather just now.", False
