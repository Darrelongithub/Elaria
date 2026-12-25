"""The laptop itself: read, never guessed, and nothing drastic without a yes."""
import os
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from assistant import laptop
from assistant import screen as hands
from assistant.desk import Desk, Desktop
from assistant.store import Store
from assistant.workings import solve


class Machine:
    def __init__(self, **says):
        self.ran, self.says = [], says

    def __call__(self, argv, timeout=5.0):
        self.ran.append(argv)
        if argv[:2] == ["bluetoothctl", "power"]:
            self.says["bluetoothctl show"] = f"Powered: {'yes' if argv[2] == 'on' else 'no'}"
        if argv[:3] == ["nmcli", "radio", "wifi"]:
            if len(argv) > 3:
                self.wifi = argv[3]
            return 0, {"on": "enabled", "off": "disabled"}[getattr(self, "wifi", "on")]
        if argv[0] == "pgrep":
            return (0, "1") if self.says.get("locked") else (1, "")
        return next(((0, out) for start, out in self.says.items() if " ".join(argv).startswith(start)), (0, ""))

    def did(self, word):
        return [a for a in self.ran if word in " ".join(a)]


class _Config:
    def __init__(self, tmp):
        self.data_dir = tmp

    def section(self, name):
        return {"enabled": True} if name == "desk" else {}


@pytest.fixture
def made(tmp_path):
    machine = Machine()
    desk = Desk(_Config(tmp_path), Store(tmp_path / "t.db"), home=tmp_path, desktop=Desktop(run=machine, app_dirs=[]))
    return desk, machine


@pytest.mark.parametrize(("said", "what"), [
    ("what's my battery at", "battery"), ("am i charging?", "battery"), ("how much battery do i have left", "battery"),
    ("how long will the battery last", "battery"), ("how much storage do i have left", "storage"), ("what's eating my ram", "memory"),
    ("how hot is my laptop", "heat"), ("why is my laptop so slow", "slow"), ("what song is this?", "song"),
    ("elaria, what's playing right now", "song"), ("am i online", "wifi?"), ("which wifi am i on", "wifi?"),
    ("say that again", "again"), ("what did you say?", "again"), ("turn wifi off", "switch"), ("turn on bluetooth please", "switch"),
    ("lock my laptop", "lock"), ("lock the screen", "lock"), ("restart my laptop", "power"), ("shut down", "power"),
    ("shut the laptop down", "power"), ("log out", "power"), ("close this window", "close this"),
    ("go to the next workspace", "side"), ("snooze that for ten minutes", "snooze")])
def test_everyday_words_reach_the_laptop(made, said, what):
    (step,) = made[0].parse(said)
    assert (step.kind, step.args["do"]) == ("laptop", what)


@pytest.mark.parametrize("said", [
    "how do i restart a stopped docker container", "what's the battery made of in a tesla", "why is the sky blue",
    "shut up", "log the result", "what is the memory of water", "lock in the date with mum", "how many days until we finish",
    "say it to her again", "what's 5", "restart the song", "the battery died yesterday", "what day is it"])
def test_other_talk_is_left_alone(said):
    assert laptop.parse(said) is None


def test_battery_says_what_the_system_says(tmp_path):
    pack = tmp_path / "BAT0"
    pack.mkdir()
    for name, value in {"capacity": 50, "status": "Discharging", "energy_now": 20_000_000, "power_now": 8_000_000}.items():
        (pack / name).write_text(str(value))
    assert laptop.battery(tmp_path) == "Battery's at 50 percent, about 2 hours and 30 minutes left."
    (pack / "status").write_text("Charging")
    assert laptop.battery(tmp_path) == "Battery's at 50 percent and charging."
    assert laptop.battery(tmp_path / "none") == "I can't see a battery."


@pytest.mark.parametrize("said", ["shut down", "restart my laptop", "log out", "turn wifi off"])
def test_nothing_drastic_happens_without_a_yes(made, said):
    desk, machine = made
    assert desk.handle(said).asked
    assert not machine.ran
    assert desk.handle("no").text == "Okay, I left it."
    assert not machine.ran


def test_a_yes_shuts_down_after_she_has_spoken(made):
    desk, machine = made
    desk.handle("shut down")
    assert desk.handle("yes").text == "Shutting down."
    (ran,) = machine.did("poweroff")
    assert ran[0] == "systemd-run" and "--on-active=5" in ran
    assert "--timer-property=AccuracySec=100ms" in ran      # else it may come a minute late


def test_logging_out_names_the_desktop_session(made):
    desk, machine = made
    me = os.getuid()
    machine.says["loginctl list-sessions"] = f"9 {me} x - 11 manager - no -\n2 {me} x seat0 10 user tty2 no -"
    desk.handle("log out")
    assert desk.handle("yes").ok
    assert machine.did("terminate-session")[0][-1] == "2"


def test_a_switch_is_read_back(made):
    desk, machine = made
    assert desk.handle("turn on bluetooth").text == "Bluetooth is on."
    desk.handle("turn wifi off")
    assert desk.handle("yes").text == "Wi-Fi is off."


def test_a_lock_that_did_not_start_is_not_called_locked(made, monkeypatch):
    desk, machine = made
    monkeypatch.setattr(time, "sleep", lambda s: None)
    desk.screen = SimpleNamespace(dispatch=lambda lua: None)
    assert not desk.handle("lock my laptop").ok
    desk.screen = SimpleNamespace(dispatch=lambda lua: machine.says.update(locked="yes"))
    assert desk.handle("lock my laptop").text == "Locked."


def test_close_this_closes_the_one_in_front(made, monkeypatch):
    desk, _ = made
    closed = []
    desk.screen = SimpleNamespace(window=lambda name, any_kind: {"address": "0xab"}, title=lambda w: "Files")
    monkeypatch.setattr(desk.desktop, "close", lambda which: closed.extend(which) or 0)
    assert desk.handle("close this window").text == "Closed Files."
    assert closed == ["0xab"]


def test_snooze_brings_back_what_just_rang(made):
    desk, _ = made
    assert not desk.handle("snooze").ok
    row = desk.store.add_reminder(time.time() - 60, "check the food")
    desk.store.close_reminders([row], "done")
    assert desk.handle("snooze for 5 minutes").ok
    (again,) = desk.store.reminders()
    assert again["text"] == "check the food"
    assert 280 < again["due"] - datetime.now().timestamp() < 310


def test_what_is_playing():
    row = "playerctl -a metadata"
    assert laptop.song(Machine(**{row: "Paused\tOld\tA\nPlaying\tNew Song\tB"})) == "That's New Song by B."
    assert laptop.song(Machine()) == "Nothing is playing that I can see."


def test_the_newest_download_is_opened_not_listed(made, tmp_path, monkeypatch):
    desk, _ = made
    (tmp_path / "Downloads").mkdir()
    for name, age in (("old.pdf", 500), ("new.pdf", 5)):
        (tmp_path / "Downloads" / name).write_text("x")
        os.utime(tmp_path / "Downloads" / name, (time.time() - age,) * 2)
    opened = []
    monkeypatch.setattr(desk, "_do_path", lambda path, name: opened.append(name) or "Opened.")
    assert desk.handle("open the last thing i downloaded").ok
    assert opened == ["new.pdf"]


@pytest.mark.parametrize(("said", "answer"), [
    ("what day is it tomorrow", "Monday, December 21."), ("what's the date in 2 weeks", "Sunday, January 3, 2027."),
    ("what day was yesterday", "Saturday, December 19.")])
def test_other_days_are_counted(said, answer):
    assert solve(said, datetime(2026, 12, 20, 9).astimezone()) == answer


def test_vs_code_is_called_by_its_name():
    assert hands.Screen.title({"class": "com.microsoft.VSCode"}) == "VS Code"
    assert hands.Screen.title({"class": "firefox"}) == "Firefox"
