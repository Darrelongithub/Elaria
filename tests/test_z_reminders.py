"""Reminders as people really say them, and never "I can't set reminders"."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from assistant.daemon import Daemon
from assistant.desk import Desk, Desktop
from assistant.honesty import limits_note, undersold
from assistant.store import Store

NOW = datetime(2026, 12, 26, 12, 0)


class _Config:
    def __init__(self, tmp):
        self.data_dir = tmp

    def section(self, name):
        return {"enabled": True} if name == "desk" else {}


@pytest.fixture
def desk(tmp_path):
    made = Desk(_Config(tmp_path), Store(tmp_path / "t.db"), home=tmp_path, now=lambda: NOW,
                desktop=Desktop(run=lambda *a: (0, ""), app_dirs=[]))
    yield made
    made.store.close()


@pytest.mark.parametrize(("said", "what", "at"), [
    ("obvious obvious Elaria, circle the word on my screen.Elaria. Remind me something today at 2:20. DNI mounts.I want to see.",
     "something", "26 14:20"),
    ("Elaria. Remind me to buy milk tomorrow at 9am.", "buy milk", "27 09:00"),
    ("Yeah so basically I was saying. Remind me to call mum at 6pm.", "call mum", "26 18:00"),
    ("open youtube. actually no. remind me to eat at 1pm", "eat", "26 13:00"),
    ("could you like remind me at 8pm to sleep", "sleep", "26 20:00"),
    ("i need a reminder for the dentist at 4pm", "the dentist", "26 16:00"),
    ("reminder at 6pm call dad", "call dad", "26 18:00"),
    ("make a reminder that says buy bread at 5pm", "buy bread", "26 17:00")])
def test_it_is_set_however_it_is_said(desk, said, what, at):
    assert desk.handle(said).ok
    (row,) = desk.store.reminders()
    assert (row["text"], f"{datetime.fromtimestamp(row['due']):%d %H:%M}") == (what, at)


@pytest.mark.parametrize("said", ["remind me what we talked about", "remind me again what that was", "you remind me of my brother",
                                  "remind me how that works", "He was late. She said that reminds me of home. It was at 5."])
def test_what_is_not_one_reminder_sets_nothing(desk, said):
    desk.handle(said)
    assert not desk.store.reminders()


def test_two_in_one_breath_are_two(desk):
    assert desk.handle("Remind me to eat at 5pm. Remind me to sleep at 9 p.m. Remind me to read at 10pm.").ok
    assert [r["text"] for r in desk.store.reminders()] == ["eat", "sleep", "read"]


@pytest.mark.parametrize(("said", "what"), [
    ("remind me at 5pm to call Dr. Smith", "call Dr. Smith"), ("remind me at 5 p.m. to eat", "eat"),
    ("remind me at 5pm to open report.pdf", "open report.pdf"), ("Remind me to eat at 5pm. I was hungry yesterday.", "eat")])
def test_a_reminder_is_not_cut_or_run_on(desk, said, what):
    assert desk.handle(said).ok
    assert [r["text"] for r in desk.store.reminders()] == [what]


def test_what_she_can_do_she_says_she_can(desk):
    assert desk.handle("can you set reminders?").text.startswith("Yep")


ABLE = frozenset({"reminders", "files", "screen"})


@pytest.mark.parametrize("reply", [
    "I can't set reminders or see your screen, but just tell me what word you want me to look at.",
    "Sorry, I can’t remind you about that.", "I'm unable to create an alarm for you.", "I cannot see your screen."])
def test_a_false_i_cant_is_caught(reply):
    assert undersold(reply, ABLE).startswith("I can do that")
    assert undersold(reply) is None


@pytest.mark.parametrize("reply", ["I can't make phone calls.", "You can't set a price on that.", "I can set reminders.",
                                   "I can't believe you forgot. Want a reminder?"])
def test_a_true_one_is_left_alone(reply):
    assert undersold(reply, ABLE) is None


def test_the_model_is_not_told_she_cannot():
    here, phone = limits_note(ABLE), limits_note(frozenset({"reminders"}))
    assert "power the laptop off" not in here and "restarts or shuts down" in here
    assert "set reminders, alarms or timers" not in phone and "opens files" not in phone


async def test_the_whole_way_through(config):
    config.raw["desk"] = {"enabled": True}
    d = Daemon(config)

    async def model(prompt, **k):
        return SimpleNamespace(text="I can't set reminders, sorry.", model="m", fixture=None)
    d._generate = model
    said = await d._ask({"text": "tell me something about otters", "speak": False})
    assert said["reply"].startswith("I can do that")
    d.store.close()
