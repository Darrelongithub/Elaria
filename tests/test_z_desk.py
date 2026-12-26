"""Plain-code desktop work: understood, done, checked, and never guessed at.

`FakeMachine` answers every command, so nothing here can touch the real one.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime

import pytest

from assistant.config import load_config
from assistant.desk import Desk, Desktop, HomeIndex, next_due, parse_when
from assistant.honesty import limits_note, no_path_request
from assistant.store import Store

NOW = datetime(2026, 12, 24, 14, 0)          # a Thursday


class FakeMachine:
    def __init__(self):
        self.volume, self.muted, self.bright = 48, False, 60
        self.playing, self.stuck, self.windows, self.ran = "Playing", False, 1, []
        self.classes = {}

    def __call__(self, argv, timeout=5.0):
        self.ran.append(argv)
        tool, rest = argv[0], argv[1:]
        if tool == "wpctl":
            if rest[0] == "set-volume" and not self.stuck:
                self.volume = int(rest[2].rstrip("%"))
            if rest[0] == "set-mute":
                self.muted = rest[2] == "1"
            return 0, f"Volume: {self.volume / 100:.2f}{' [MUTED]' if self.muted else ''}"
        if tool == "brightnessctl":
            if rest[0] == "set":
                self.bright = int(rest[1].rstrip("%"))
            return 0, f"intel,backlight,100,{self.bright}%,255"
        if tool == "playerctl":
            if self.playing is None:
                return 1, "No players found"
            if rest[0] in ("play", "pause"):
                self.playing = "Playing" if rest[0] == "play" else "Paused"
            return 0, self.playing
        if tool == "git":
            return 0, "aaa\nbbb"
        if tool == "hyprctl" and rest[0] == "clients":
            return 0, json.dumps([{"address": str(i)} for i in range(self.windows)] + [
                {"address": a, "class": c} for a, c in self.classes.items()])
        if tool == "hyprctl" and "window.close" in rest[1]:
            if not self.stuck:
                self.classes.pop(rest[1].split("address:")[1].split('"')[0], None)
            return 0, "ok"
        if tool == "hyprctl":
            self.windows += 1
            return 0, "ok"
        if argv[0] == "xdg-mime":
            return 0, "org.kde.dolphin.desktop"
        raise AssertionError(f"unexpected command {argv}")


@pytest.fixture
def desk(tmp_path):
    home = tmp_path / "home"
    for path in ("Documents/Essay draft.docx", "Documents/RCS 101 Digital Logics.docx",
                 "Downloads/Interstellar.1080p.mkv", "Downloads/client_secret_1.json",
                 "Downloads/installer.sh", "Elaria/.git/logs/HEAD", "Elaria/pyproject.toml",
                 ".ssh/essay_key"):
        target = home / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x")
    apps = tmp_path / "apps"
    apps.mkdir()
    (apps / "firefox.desktop").write_text("[Desktop Entry]\nName=Firefox\nExec=firefox\n")
    (apps / "hidden.desktop").write_text("[Desktop Entry]\nName=Ghost\nNoDisplay=true\n")
    store = Store(tmp_path / "t.db")
    made = Desk(_Config(tmp_path), store, home=home, now=lambda: NOW,
                desktop=Desktop(run=FakeMachine(), app_dirs=[apps]))
    yield made
    store.close()


class _Config:
    def __init__(self, folder, enabled=True):
        self.data_dir, self.enabled = folder / "data", enabled

    def section(self, name):
        return {"enabled": self.enabled} if name == "desk" else {}


def said(desk, text):
    result = desk.handle(text)
    assert result is not None, f"not understood: {text}"
    return result


def test_off_by_default_and_then_untouched(tmp_path):
    assert load_config().section("desk")["enabled"] is False
    machine = FakeMachine()
    store = Store(tmp_path / "t.db")
    off = Desk(_Config(tmp_path, False), store, home=tmp_path, desktop=Desktop(run=machine))
    assert off.handle("volume 30") is None and not machine.ran
    store.close()


@pytest.mark.parametrize("text,volume", [
    ("volume 30", 30), ("Set the volume to 30%.", 30), ("Elaria, turn the volume up", 58),
    ("turn it down by 8", 40), ("increase the volume by 200", 100),
    ("could you please lower the volume a bit?", 38)])
def test_volume(desk, text, volume):
    assert said(desk, text).text == f"Volume {volume}%."
    assert desk.desktop.run.volume == volume


def test_a_change_that_did_not_take_is_not_reported_as_done(desk):
    desk.desktop.run.stuck = True
    result = said(desk, "volume 30")
    assert not result.ok and "still 48%" in result.text


def test_brightness_never_goes_black(desk):
    assert said(desk, "brightness 0").text == "Brightness 5%."


def test_media(desk):
    assert said(desk, "pause the music").text == "Paused."
    desk.desktop.run.playing = None
    assert not said(desk, "play").ok


@pytest.mark.parametrize("text", [
    "what does volume mean", "I opened the door and left", "how do I open a jar?",
    "tell me about brightness in stars", "play me a story about a dragon",
    "stop", "find the derivative of x squared and explain it to me", "who is Einstein",
    "what are the laws of motion?", "open the discussion with a joke about cats and dogs",
    "remember to call mum", "best university in kenya"])
def test_conversation_is_left_alone(desk, text):
    result = desk.handle(text)
    assert result is None or not result.ok
    assert not [c for c in desk.desktop.run.ran if c[:2] == ["hyprctl", "dispatch"]]


def test_open_app_reports_the_window(desk):
    assert said(desk, "open firefox please").text == "Firefox is open."
    assert ["hyprctl", "dispatch", 'hl.dsp.exec_cmd("gtk-launch firefox")'] in desk.desktop.run.ran
    assert not said(desk, "open ghost").ok


def test_steps_run_together_and_are_all_reported(desk):
    result = said(desk, "open firefox and set the volume to 20, then mute")
    assert result.steps == 3 and result.ok
    assert "Firefox is open." in result.text and "Volume 20%." in result.text


def test_one_unknown_part_means_nothing_runs(desk):
    assert desk.handle("volume 20 and write me a poem") is None
    assert desk.desktop.run.volume == 48


def test_playbook_saved_run_and_deleted(desk):
    said(desk, "open firefox and volume 25")
    assert said(desk, "save that as study mode").ok
    desk.desktop.run.volume = 90
    assert "Volume 25%." in said(desk, "study mode").text
    assert "study mode" in said(desk, "list my playbooks").text
    assert said(desk, "delete the study mode playbook").ok
    assert desk.handle("study mode") is None


def test_find_open_and_refuse_to_run_scripts(desk):
    assert "Essay draft.docx in Documents" in said(desk, "find my essay").text
    assert said(desk, "open it").text.startswith("Essay draft.docx is open")
    assert "won't open it" in said(desk, "open installer.sh").text
    assert not said(desk, "find my zebra thesis").ok
    assert said(desk, "find my essay and open it").text.startswith("Essay draft.docx is open")


def test_near_misses_are_offered_as_near_misses(desk):
    text = said(desk, "do you know where my digital logics homework is?").text
    assert text.startswith("Nothing has every word") and "RCS 101" in text


def test_index_is_private_and_skips_hidden_and_secret(desk):
    index = desk.index.ensure()
    names = [f["name"] for f in index.files]
    assert "essay_key" not in names
    assert os.stat(index.path).st_mode & 0o777 == 0o600
    assert "client_secret" not in said(desk, "what's in my Downloads folder?").text
    assert not said(desk, "find client").ok


def test_the_request_he_made_seven_times(desk):
    text = said(desk, "Look through ~/Downloads, tell me what's there, and group it by "
                      "what it seems to be for").text
    assert text.startswith("Downloads: 3 files") and "Films and video: 1" in text


def test_projects_and_work_come_from_disk(desk):
    (desk.home / "Elaria copy/.git").mkdir(parents=True)     # the same commits again
    assert "Elaria" in said(desk, "What projects do I have?").text
    work = said(desk, "What did I work on this week?").text
    assert work.count("(2 commits)") == 1


def test_index_survives_a_damaged_file(tmp_path):
    (tmp_path / "i.json").write_text("{broken")
    assert HomeIndex(tmp_path / "i.json", tmp_path).ensure().built > 0


@pytest.mark.parametrize("text,due", [
    ("in 10 minutes", (24, 14, 10)), ("in half an hour", (24, 14, 30)),
    ("in an hour and a half", (24, 15, 30)), ("in 1 hour and 5 minutes", (24, 15, 5)),
    ("at 5", (24, 17, 0)), ("at 1", (25, 1, 0)), ("at 5:30 pm", (24, 17, 30)),
    ("at 17:45", (24, 17, 45)), ("tomorrow at 8", (25, 8, 0)), ("tomorrow at 3", (25, 15, 0)),
    ("tonight", (24, 20, 0)), ("on friday at 9 am", (25, 9, 0)),
    ("next thursday at noon", (31, 12, 0)), ("at 6:30 a.m.", (25, 6, 30))])
def test_times(text, due):
    when, rest = parse_when("call mum " + text, NOW)
    assert (when.day, when.hour, when.minute) == due
    assert rest.split()[:2] == ["call", "mum"]


@pytest.mark.parametrize("text", ["call mum", "at 25:00", "at 13 pm", "today", "in 0 minutes",
                                  "buy 2 loaves"])
def test_no_moment_means_none(text):
    assert parse_when(text, NOW)[0] is None


@pytest.mark.parametrize("text,reply,stored", [
    ("remind me to call mum at 5", "I'll remind you at 5:00 PM: call mum.", "call mum"),
    ("Remind me in 20 minutes to check the rice", "I'll remind you at 2:20 PM: check the rice.",
     "check the rice"),
    ("set a timer for 10 minutes", "Timer set, it ends at 2:10 PM.", "timer done"),
    ("set a 5 minute timer", "Timer set, it ends at 2:05 PM.", "timer done"),
    ("remind me tomorrow at 9 about the essay", "I'll remind you tomorrow at 9:00 AM: the essay.",
     "the essay")])
def test_reminders(desk, text, reply, stored):
    assert said(desk, text).text == reply
    assert [r["text"] for r in desk.store.reminders()] == [stored]


def test_alarm_is_morning_and_says_its_limit(desk):
    text = said(desk, "wake me up at 7").text
    assert text.startswith("Alarm set tomorrow at 7:00 AM.") and "awake" in text


def test_only_a_missing_time_is_asked_for(desk):
    first = said(desk, "remind me to call mum")
    assert first.asked and not desk.store.reminders()
    assert said(desk, "5 pm").text == "I'll remind you at 5:00 PM: call mum."


@pytest.mark.parametrize("ask, every, first, what", [
    ("remind me every day at 8 to stretch", "0123456", "2026-12-25 08:00", "stretch"),
    ("every day at 7 pm remind me to feed the cat", "0123456", "2026-12-24 19:00", "feed the cat"),
    ("remind me to take my pills every morning", "0123456", "2026-12-25 08:00", "take my pills"),
    ("remind me every day at 8 in the evening to read", "0123456", "2026-12-24 20:00", "read"),
    ("remind me every Monday and Friday at 10am to run", "04", "2026-12-25 10:00", "run"),
    ("wake me up every weekday at 6", "01234", "2026-12-25 06:00", "wake up"),
    ("remind me to rest on weekends at noon", "56", "2026-12-26 12:00", "rest"),
    ("remind me every 2 hours to drink water", "+7200", "2026-12-24 16:00", "drink water"),
    ("set a daily alarm for 6:30", "0123456", "2026-12-25 06:30", "wake up"),
])
def test_repeating_reminders(desk, ask, every, first, what):
    result = said(desk, ask)
    assert result is not None and result.ok, result
    row, = desk.store.reminders()
    assert (row["every"], f"{datetime.fromtimestamp(row['due']):%Y-%m-%d %H:%M}", row["text"]) \
        == (every, first, what)


@pytest.mark.parametrize("ask", [
    "remind me every other day at 8 to stretch", "remind me every month to pay rent",
    "remind me every day at 8 until Friday to stretch", "remind me every minute to blink",
    "remind me weekly to back up"])
def test_a_repeat_she_cannot_keep_is_refused_not_faked(desk, ask):
    assert not said(desk, ask).ok
    assert not desk.store.reminders()


def test_a_repeat_with_no_time_asks_and_keeps_the_repeat(desk):
    assert said(desk, "remind me every weekday to stretch").text == "What time?"
    assert said(desk, "9 am").text == (
        "I'll remind you every weekday at 9:00 AM, first tomorrow at 9:00 AM: stretch.")
    assert said(desk, "what reminders do I have?").text == "1 set: stretch every weekday at 9:00 AM."
    assert said(desk, "remind me at 5 to check every file").ok      # nothing repeats here
    assert desk.store.reminders()[0]["every"] is None


def test_a_series_moves_on_and_skips_what_was_missed(desk):
    said(desk, "remind me every weekday at 9 am to stretch")
    row, = desk.store.reminders()
    first = datetime.fromtimestamp(row["due"])                      # Friday
    assert next_due("01234", first, datetime(2026, 12, 25, 9, 0, 1)) == datetime(2026, 12, 28, 9)
    assert next_due("01234", first, datetime(2027, 1, 6, 12)) == datetime(2027, 1, 7, 9)
    assert next_due("+7200", first, datetime(2026, 12, 25, 14)) == datetime(2026, 12, 25, 15)
    desk.store.repeat_reminder(row["id"], datetime(2026, 12, 28, 9).timestamp(), "done")
    assert desk.store.last_reminder()["text"] == "stretch"
    assert [r["id"] for r in desk.store.reminders()] == [row["id"]]
    assert said(desk, "cancel my stretch reminder").ok and not desk.store.reminders()


def test_closing_an_app_closes_only_its_own_window(desk):
    machine = desk.desktop.run
    machine.classes = {"0xa1": "firefox", "0xb2": "kitty"}
    assert said(desk, "close firefox").text == "Firefox is closed."
    assert machine.classes == {"0xb2": "kitty"}
    assert said(desk, "close firefox").text == "Firefox isn't open."
    machine.classes = {"0xa1": "firefox", "0xa2": "firefox", "0xb2": "kitty"}
    assert "2 windows" in said(desk, "quit the firefox app").text and len(machine.classes) == 3
    assert said(desk, "close all firefox windows").ok and machine.classes == {"0xb2": "kitty"}
    machine.classes, machine.stuck = {"0xa1": "firefox"}, True
    assert "still open" in said(desk, "close firefox").text
    assert desk.parse("close the deal") is None


def test_a_window_without_a_real_address_is_never_targeted(desk):
    desk.desktop.close([""])
    assert not any("close" in " ".join(argv) for argv in desk.desktop.run.ran)


def test_list_and_cancel(desk):
    said(desk, "remind me at 5 to call mum")
    said(desk, "remind me at 6 to cook")
    assert said(desk, "what reminders do I have?").text.startswith("2 set: call mum")
    assert said(desk, "cancel the reminder to cook").text == "Cancelled: cook."
    assert said(desk, "cancel all my reminders").text == "Cancelled: call mum."
    assert said(desk, "list my reminders").text == "No reminders set."


def test_the_model_is_told_the_truth_about_the_desk():
    able = frozenset({"reminders", "sound", "apps", "files"})
    assert "Never say you lack access to files" in limits_note(able)
    assert "set reminders, alarms" in limits_note()
    assert "set reminders, alarms" not in limits_note(able)
    assert "did nothing" in no_path_request("open the blue thing window", able=able).reply


def test_task_log_counts_only_this_requests_model_calls(tmp_path):
    store = Store(tmp_path / "t.db")
    store.log_task(ts="t", message_id=None, via="local-desk", ms=12.0,
                   after_call=store.last_llm_call_id(), questions=0, ok=True)
    assert store.task_log()[0]["model_calls"] == 0
    store.close()


def test_the_popup_never_shows_what_the_reminder_says():
    import subprocess

    from assistant.initiative import notify_reminder

    ran = []

    def fake(argv, **_kw):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert notify_reminder(fake) == "" and "what was my reminder" in ran[0][-1]
    assert notify_reminder(lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no bus"))


def test_what_the_reminder_was(desk):
    desk.store.add_reminder(NOW.timestamp(), "call mum")
    desk.store.close_reminders([1], "done")
    assert said(desk, "What was my reminder?").text == "Call mum, set for 2:00 PM."


def test_overdue_reminders_are_still_waiting_after_a_restart(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_reminder(time.time() - 60, "tea")
    store.close()
    again = Store(tmp_path / "t.db")
    assert [r["text"] for r in again.reminders(due_by=time.time())] == ["tea"]
    again.close()


@pytest.mark.parametrize("text,name", [
    ("summarise my essay", "Essay draft.docx"), ("Read my essay and tell me if it's any good",
     "Essay draft.docx"), ("what does my essay say?", "Essay draft.docx"),
    ("explain digital logics", None), ("read me a poem", None), ("what does that say", None),
    ("summarise the french revolution", None), ("read ~/.ssh/essay_key", None),
    ("read ~/../../etc/passwd", None)])
def test_which_file_is_meant(desk, text, name):
    found = desk.file_question(text)
    assert (found and found["name"]) == name


def test_private_files_and_passwords_are_not_sent(tmp_path):
    from assistant.desk import file_prompt, readable_text

    secret = tmp_path / "passwords.txt"
    secret.write_text("x")
    assert "won't send" in readable_text({"path": str(secret), "name": secret.name}, [])[1]
    notes = tmp_path / "notes.txt"
    notes.write_text("wifi password: hunter2 and milk")
    text, problem = readable_text({"path": str(notes), "name": notes.name}, [])
    assert not problem and "hunter2" not in text and "milk" in text
    assert "won't send" in readable_text({"path": str(notes), "name": "notes.txt"},
                                         [str(tmp_path)])[1]
    assert "only the first part" in file_prompt("x", "n", "y" * 70_000)


def test_clean_speech_skips_the_model_and_stumbles_do_not():
    from assistant.cleanup import already_clean

    assert already_clean("No, that deadline was yesterday, so email them tonight.")
    assert not already_clean("Um, that deadline was was yesterday.")
    assert not already_clean("that deadline was yesterday so email them tonight")


def test_what_is_spoken_is_short_and_sayable():
    from assistant.desk import aloud

    assert aloud("Darrel_CV.docx in Documents, last changed today; B.pdf in Downloads.") == (
        "Darrel CV in Documents, last changed today. The rest is on screen.")
    assert aloud("Downloads: 3 files.\n- Code: 1\n- Music: 2") == (
        "Downloads: 3 files. The rest is on screen.")
    assert aloud("Two lines.\nBoth kept.\n(From a_b.pdf.)") == "Two lines.\nBoth kept."


def test_one_shared_word_does_not_hide_a_guess(tmp_path):
    """BUG-A5."""
    from assistant.embeddings import make_embedder
    from assistant.memory import Memory

    store = Store(tmp_path / "t.db")
    stamp = datetime.now().astimezone().isoformat()
    store.add_fact(ts=stamp, kind="preference", text="drinks black coffee every morning")
    store.add_fact(ts=stamp, kind="preference", text="revises physics in the morning library",
                   source="inferred", confidence=0.8)
    store.add_fact(ts=stamp, kind="preference", text="drinks coffee every evening",
                   source="inferred", confidence=0.8)
    found = [h.text for h in Memory(store, make_embedder(load_config())).recall("morning coffee")]
    assert "revises physics in the morning library" in found
    assert "drinks coffee every evening" not in found
    store.close()


def test_running_code_check_says_when_a_restart_is_due(monkeypatch):
    from assistant import cli

    class Config:
        socket_path = "x"

    monkeypatch.setattr(cli, "call", lambda *a, **k: {"uptime_s": 10 ** 9})
    assert "restart" in cli._running_code_check(Config())["detail"]
    monkeypatch.setattr(cli, "call", lambda *a, **k: {"uptime_s": 0.0})
    assert "restart" not in cli._running_code_check(Config())["detail"]


def test_a_full_rate_limit_is_said_in_words(config, running_daemon):
    from assistant.gemini_client import RateLimitError
    from assistant.ipc import call

    daemon, _server = running_daemon

    async def full(*_a, **_k):
        raise RateLimitError("429 RESOURCE_EXHAUSTED {'error': …}")

    daemon._generate = full
    out = call(config.socket_path, "ask", {"text": "tell me about owls"}, timeout=10.0)
    assert out["via"] == "local-rate-limited" and "429" not in out["reply"]
    assert call(config.socket_path, "tasks", {}, timeout=5.0)["tasks"][0]["ok"] == 0
