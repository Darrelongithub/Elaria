"""She stays on the subject, knows when things were said, and thinks about sums."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from assistant import persona
from assistant.persona import needs_working_out, turns_that_matter

NOW = datetime(2026, 12, 24, 14, 42).astimezone()


def turn(minutes_ago, text, role="user"):
    return {"role": role, "text": text, "ts": (NOW - timedelta(minutes=minutes_ago)).isoformat()}


OLD = [turn(66, "I don't know what to do with this girl."), turn(65, "What happened?", "assistant")]
FRESH = [turn(3, "How long does rice take?"), turn(3, "About fifteen minutes.", "assistant")]


def test_an_hour_old_remark_is_not_part_of_a_new_subject():
    assert turns_that_matter(OLD, "How are you doing?", NOW) == []
    assert turns_that_matter(OLD + FRESH, "And pasta?", NOW) == FRESH


def test_looking_back_brings_the_old_turns_with_their_times():
    kept = turns_that_matter(OLD + FRESH, "What did I say earlier?", NOW)
    assert [t["text"] for t in kept] == [t["text"] for t in OLD + FRESH]
    assert kept[0]["when"] == "Thu 24 Dec 13:36" and "when" not in kept[-1]


def test_a_named_subject_is_found_far_back_and_only_that():
    turns = [turn(300, "Can I pick up a perfume?"), turn(300, "Depends, is it a gift?", "assistant")]
    turns += [turn(290 - i, f"filler line {i}") for i in range(60)] + FRESH
    kept = turns_that_matter(turns, "What did I say earlier today about a perfume?", NOW)
    assert [t["text"] for t in kept[:2]] == ["Can I pick up a perfume?", "Depends, is it a gift?"]
    assert kept[-2:] == FRESH and len(kept) == 4


def test_turns_without_a_time_are_kept():
    turns = [{"role": "user", "text": "hello"}]
    assert turns_that_matter(turns, "hi", NOW) == turns
    assert turns_that_matter(OLD + turns, "do you remember", NOW)[0]["when"]


@pytest.mark.parametrize("text, think", [
    ("A bat and a ball cost 1.10 together, what does the ball cost?", True),
    ("What's 15 percent of 2400?", True), ("How many days until 3 January?", True),
    ("How are you doing?", False), ("Should I learn Rust or Go?", False),
    ("Open two windows", False)])
def test_only_sums_wait_for_the_slower_thinking(text, think):
    assert needs_working_out(text) is think


def test_she_is_told_to_think_and_not_to_invent():
    prompt = persona.CHAT_SYSTEM_PROMPT
    for rule in ("THINK FIRST", "misheard", "drop it", "Never make up", "none are in front of you"):
        assert rule in prompt


@pytest.fixture
def desk(tmp_path, config):
    from assistant.desk import Desk
    from assistant.store import Store

    config.section("desk")["enabled"] = True

    class Desktop:
        def app(self, name):
            return {"chrome": ("google-chrome", "Google Chrome"),
                    "firefox": ("firefox", "Firefox")}.get(name.lower())

    store = Store(tmp_path / "desk.db")
    yield Desk(config, store, home=tmp_path, desktop=Desktop())
    store.close()


@pytest.mark.parametrize("text, url, app", [
    ("Open Chrome YouTube.", "https://www.youtube.com", "google-chrome"),
    ("open YouTube in Chrome", "https://www.youtube.com", "google-chrome"),
    ("Open Chrome and go to YouTube", "https://www.youtube.com", None),
    ("open firefox gmail", "https://mail.google.com", "firefox"),
    ("open youtube", "https://www.youtube.com", None),
    ("play lofi beats on YouTube", "https://www.youtube.com/results?search_query=lofi+beats", None),
    ("search YouTube for how to tie a tie",
     "https://www.youtube.com/results?search_query=how+to+tie+a+tie", None)])
def test_a_browser_and_a_site_in_one_breath(desk, text, url, app):
    last = desk.parse(text)[-1]
    assert last.kind == "url" and last.args["url"] == url
    if app:
        assert last.args["app"] == app


def test_an_unknown_name_is_still_said_to_be_unknown(desk):
    assert desk.parse("open chrome flurbington")[0].kind == "unknown"
    assert desk.parse("open chrome")[0].kind == "app"


# -- a slow model is not waited for ----------------------------------------
def race(first, second, after_s=0.02):
    """Each model is (seconds until it starts, seconds until done, error or None)."""
    import asyncio

    from assistant.gemini_client import GeminiClient

    asked, started, dropped = [], [], []

    async def ask(name, spoke):
        asked.append(name)
        begin, end, error = {"main": first, "backup": second}[name]
        try:
            await asyncio.sleep(begin)
            if error:
                raise error
            spoke()
            await asyncio.sleep(end)
        except asyncio.CancelledError:
            dropped.append(name)
            raise
        return {"text": name}

    async def go():
        return await GeminiClient._first_to_speak(
            ["main", "backup"], after_s, ask, lambda: started.append(1))

    try:
        said = asyncio.run(go())["text"]
    except Exception as exc:
        said = type(exc).__name__
    return said, asked, len(started), dropped


class Busy(Exception):
    code = 503


def test_a_quick_model_is_the_only_one_asked():
    assert race((0, 0.05, None), (0, 0, None)) == ("main", ["main"], 1, [])


def test_a_slow_model_loses_to_the_backup_and_is_dropped():
    assert race((1, 0, None), (0.01, 0, None)) == ("backup", ["main", "backup"], 1, ["main"])


def test_the_first_model_still_wins_if_it_starts_first():
    said, asked, started, dropped = race((0.05, 0.01, None), (1, 0, None))
    assert (said, asked, started, dropped) == ("main", ["main", "backup"], 1, ["backup"])


def test_a_busy_model_hands_over_at_once_and_a_busy_backup_is_survived():
    assert race((0, 0, Busy("503 UNAVAILABLE")), (0, 0, None), after_s=5)[0] == "backup"
    assert race((0.05, 0, None), (0, 0, Busy("503 UNAVAILABLE")))[0] == "main"
    assert race((0, 0, Busy("503 UNAVAILABLE")), (0, 0, Busy("503")))[0] == "Busy"
