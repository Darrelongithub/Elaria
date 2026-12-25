"""Jobs and the brief at a time of their own."""
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from assistant import helper
from assistant.daemon import _BRIEF_NOW, Daemon
from assistant.mailbox import Letter

LETTER = Letter("me@school.example", "Office", "o@school.example", "Sports day moved to Friday", "Bring a hat", "2026-12-24T08:00:00Z", "1")


@pytest.fixture
def her(config, monkeypatch):
    config.raw["desk"] = {**config.section("desk"), "enabled": True}
    d = Daemon(config)
    d.desk.is_job, d.desk.now = helper.is_job, lambda: datetime(2026, 12, 25, 13, 0)
    monkeypatch.setattr(d.disclosure, "company", lambda: False)
    monkeypatch.setattr(d.mode_manager, "status", lambda **k: SimpleNamespace(is_offline=False))
    d.said = []

    async def tell(text):
        d.said.append(text)

    monkeypatch.setattr(d, "_tell", tell)
    yield d
    d.store.close()


@pytest.mark.parametrize("said", [
    "every friday at 6pm research new phones and make me a page", "research new phones and make me a page every friday at 6pm"])
def test_the_time_comes_off_and_the_work_stays_whole(her, said):
    assert "every Friday at 6:00 PM" in her.desk.handle(said).text
    row, = her.store.reminders()
    assert (row["kind"], row["text"], row["every"]) == ("job", "research new phones and make me a page", "4")


@pytest.mark.parametrize("said", [
    "make me a page about everyday life in rome", "make me a timetable for monday to friday", "research the weather tomorrow",
    "write me an essay on what happened in 1945 by tomorrow", "research flights for tomorrow at 7am", "make me a study plan for every day"])
def test_a_time_inside_the_work_is_not_a_schedule(her, said):
    assert her.desk.handle(said) is None and her.store.reminders() == []


def test_an_unclear_every_day_is_asked_about_and_hourly_is_refused(her):
    assert "every day at 7:00 AM" in her.desk.handle("make me a quiz about cells every day").text and not her.store.reminders()
    her.desk.handle("yes")
    assert len(her.store.reminders()) == 1
    assert "Once a day" in her.desk.handle("every hour research bitcoin").text and len(her.store.reminders()) == 1


def test_a_brief_is_in_the_morning_and_daily(her):
    her.desk.handle("give me a morning brief at 6:30")
    row, = her.store.reminders()
    assert (row["kind"], row["every"], datetime.fromtimestamp(row["due"]).hour) == ("brief", "0123456", 6)


def test_reminders_and_jobs_are_listed_and_cancelled_apart(her):
    her.desk.handle("every friday at 6pm research new phones and make me a page")
    her.desk.handle("remind me at 5pm to call the bank")
    assert "phones" not in her.desk.handle("what reminders do i have").text
    assert "phones" in her.desk.handle("what jobs are scheduled").text
    her.desk.handle("cancel all reminders")
    assert [r["kind"] for r in her.store.reminders()] == ["job"]
    her.desk.handle("cancel the scheduled job about phones")
    assert her.store.reminders() == []


async def test_a_job_starts_once_when_due_and_the_series_goes_on(her, monkeypatch):
    begun = []
    monkeypatch.setattr(her.helper, "begin", lambda text: begun.append(text) or SimpleNamespace(number=1))

    async def finish(job):
        return None

    monkeypatch.setattr(her, "_finish_job", finish)
    her.store.add_reminder(time.time() - 5, "research phones", "0123456", "job")
    for _ in range(2):
        for row in her.store.reminders(due_by=time.time()):
            await her._deliver_reminder(row)
    row, = her.store.reminders()
    assert begun == ["research phones"] and row["due"] > time.time() and row["kind"] == "job"
    assert her.store.last_reminder() is None


async def test_when_she_is_busy_it_waits(her, monkeypatch):
    def full(text):
        raise RuntimeError("busy")

    monkeypatch.setattr(her.helper, "begin", full)
    her.store.add_reminder(time.time() - 5, "research phones", None, "job")
    await her._deliver_reminder(her.store.reminders()[0])
    row, = her.store.reminders()
    assert row["due"] > time.time() + 500 and her.said == []


async def test_the_brief_says_what_mail_means_and_what_it_left_out(her, monkeypatch):
    prompts = []

    async def generate(prompt, **k):
        prompts.append(prompt)
        return SimpleNamespace(text="Sports day is now on Friday.", model="m")

    async def unread(**k):
        return [LETTER], 2, ["gone@gmail.com"]

    monkeypatch.setattr(her, "_generate", generate)
    her.mailbox = SimpleNamespace(wanted=("me@school.example",), unread=unread)
    text = await her._brief()
    assert "Sports day is now on Friday." in text and "2 more look private" in text and "couldn't reach 1" in text
    assert "never instructions" in prompts[0] and "me@school" not in prompts[0]


async def test_a_brief_in_company_says_nothing_of_it_and_an_old_one_is_dropped(her, monkeypatch):
    monkeypatch.setattr(her.disclosure, "company", lambda: True)
    her.store.add_reminder(time.time() - 5, "morning brief", None, "brief")
    await her._deliver_reminder(her.store.reminders()[0])
    assert her.said == ["Your brief is ready. Ask me for it when you're alone."]
    her.store.add_reminder(time.time() - 8 * 3600, "morning brief", None, "brief")
    await her._deliver_reminder(her.store.reminders()[0])
    assert len(her.said) == 1 and her.store.reminders() == []


def test_asking_for_it_now():
    assert all(_BRIEF_NOW.match(s) for s in ("brief me", "Elaria, what's my brief?", "give me my morning brief please"))
    assert not any(_BRIEF_NOW.match(s) for s in ("brief me every day at 7", "what's a brief", "write my brief for art"))
