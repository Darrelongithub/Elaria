"""Hands on the screen and WhatsApp: right control, right window, right consent.

`FakeScreen` stands in for the compositor and the accessibility child, so no
test can touch the real desktop.
"""
from __future__ import annotations

import json

import pytest

from assistant import screen as hands
from assistant.config import load_config
from assistant.desk import Desk
from assistant.honesty import limits_note
from assistant.store import Store
from assistant.whatsapp import WhatsApp


def control(name, role="button", **more):
    return {"name": name, "role": role, "press": 0, "field": False, "on": True,
            "checked": False, "focused": False, "at": [len(name), 0, 9, 9], **more}


def box(name, text="", **more):
    return control(name, "entry", field=True, press=None, text=text, **more)


class FakeScreen:
    def __init__(self):
        self.apps = {"0xa": ("kate", [control("Save"), control("Delete file"), control("Save as"),
                                      box("Search"), box("Notes", focused=True),
                                      {"name": "", "role": "password text", "secret": True}])}
        self.order, self.log, self.locked, self.clip = ["0xa"], [], False, b"mine"
        self.editable, self.focusable = True, True

    def run(self, argv, data, timeout):
        self.log.append(argv)
        if argv[0] == "pgrep":
            return (0 if self.locked else 1), b""
        if argv[:2] == ["hyprctl", "clients"]:
            return 0, json.dumps([
                {"address": a, "class": self.apps[a][0], "title": self.apps[a][0], "pid": n,
                 "focusHistoryID": self.order.index(a), "workspace": {"id": 1}, "mapped": True}
                for n, a in enumerate(self.apps)]).encode()
        if argv[:2] == ["hyprctl", "monitors"]:
            return 0, b'[{"activeWorkspace": {"id": 1}}]'
        if argv[:2] == ["hyprctl", "activewindow"]:
            return 0, json.dumps({"address": self.order[0]}).encode()
        if argv[0] == "wl-paste":
            return 0, b"text/plain" if "-l" in argv else self.clip
        if argv[0] == "wl-copy":
            self.clip = data or b""
            return 0, b""
        if argv[0] == "hyprctl" and 'key = "v"' in argv[2]:
            next(c for c in self.apps["0xa"][1] if c.get("focused"))["text"] += self.clip.decode()
        return 0, b"ok"

    def read(self, ask):
        controls = list(self.apps.values())[ask["pid"]][1]
        if ask["do"] == "list":
            return {"controls": [{k: v for k, v in c.items() if k != "text"} for c in controls]}
        self.log.append((ask["do"], ask["control"]["name"]))
        c = next((c for c in controls if c["name"] == ask["control"]["name"]), None)
        if c is None:
            return {"error": "gone"}
        if ask["do"] == "read":
            return {"text": c["text"]}
        if ask["do"] == "insert":
            if self.editable:
                c["text"] += ask["text"]
            elif self.focusable:
                for other in controls:
                    other["focused"] = other is c
            return {"ok": self.editable, "text": c["text"], "focused": self.focusable}
        return {"ok": True, "was": False, "checked": False}

    def pressed(self):
        return [entry[1] for entry in self.log if entry[0] == "press"]


@pytest.fixture
def fake():
    return FakeScreen()


@pytest.fixture
def desk(fake, tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[desk]\nenabled = true\nscreen = true\nwhatsapp = true\ncountry_code = "254"\n')
    monkeypatch.setenv("ASSIST_CONFIG", str(path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    config = load_config()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    made = Desk(config, Store(tmp_path / "t.db"), home=tmp_path)
    made.screen = hands.Screen(run=fake.run, sleep=lambda s: None, reader=fake.read)
    made.whatsapp = WhatsApp(config.data_dir, made.desktop, made.screen, country="254")
    made.whatsapp.sent = []
    made.whatsapp.send = lambda number, text: made.whatsapp.sent.append((number, text)) or "Sent."
    monkeypatch.setattr("assistant.desk.time.sleep", lambda s: None)
    return made


def test_presses_the_named_control_and_nothing_else(desk, fake):
    assert desk.handle("click Save").text == "Pressed Save in Kate."
    assert desk.handle("in kate, press save as").text == "Pressed Save as in Kate."
    assert fake.pressed() == ["Save", "Save as"]


def test_an_unknown_or_ambiguous_name_presses_nothing(desk, fake):
    fake.apps["0xa"][1].extend([control("Open file"), control("Open folder")])
    assert not desk.handle("click Print").ok
    assert "Which one?" in desk.handle("click Open").text
    assert fake.pressed() == []


@pytest.mark.parametrize("answer,pressed", [
    ("yes", ["Delete file"]), ("go ahead", ["Delete file"]), ("no", []),
    ("click Search", []), ("yes but not yet", [])])
def test_a_risky_press_waits_for_a_plain_yes(desk, fake, answer, pressed):
    assert desk.handle("click delete file").asked
    assert fake.pressed() == []
    desk.handle(answer)
    assert fake.pressed() == pressed
    desk.handle("yes")
    assert fake.pressed() == pressed, "one yes must not count twice"


def test_an_old_yes_does_nothing(desk, fake, monkeypatch):
    desk.handle("click delete file")
    asked_at, *rest = desk._waiting
    desk._waiting = (asked_at - 200, *rest)
    desk.handle("yes")
    assert fake.pressed() == []


@pytest.mark.parametrize("app", ["kitty", "org.keepassxc.KeePassXC", "elaria-console", "foot"])
def test_never_touches_a_terminal_a_vault_or_herself(desk, fake, app):
    fake.apps = {"0xb": (app, [control("Save"), box("Line", focused=True)])}
    fake.order = ["0xb"]
    for ask in ("click save", f"click save in {app.split('.')[-1]}", "type rm in the line box", "press enter"):
        made = desk.handle(ask)
        assert made is not None and not made.ok, ask
    assert fake.pressed() == [] and not any("dispatch" in entry for entry in fake.log)


def test_with_a_terminal_in_front_the_app_behind_it_is_used(desk, fake):
    fake.apps["0xb"] = ("kitty", [control("Save")])
    fake.order = ["0xb", "0xa"]
    assert desk.handle("click save").text == "Pressed Save in Kate."


def test_a_locked_screen_stops_everything(desk, fake):
    fake.locked = True
    assert "locked" in desk.handle("click save").text
    assert "locked" in desk.handle("type hello").text
    assert fake.pressed() == []


def test_types_in_the_named_box_and_reads_it_back(desk, fake):
    assert desk.handle("type budget 2027 in the search box").text == "Typed it in Search in Kate."
    assert fake.apps["0xa"][1][3]["text"] == "budget 2027"


def test_pasting_puts_the_clipboard_back(desk, fake):
    fake.editable = False
    assert desk.handle("type habari yako").ok
    assert fake.apps["0xa"][1][4]["text"] == "habari yako"
    assert fake.clip == b"mine"


def test_keys_go_only_to_a_window_that_is_in_front(desk, fake):
    fake.apps["0xb"] = ("gimp", [control("Paint")])
    fake.order = ["0xb", "0xa"]                 # and this compositor never changes it
    made = desk.handle("press escape in kate")
    assert not made.ok and "front" in made.text
    assert not any("send_shortcut" in str(entry) for entry in fake.log)


def test_text_that_did_not_arrive_is_not_claimed(desk, fake):
    fake.editable = fake.focusable = False
    made = desk.handle("type hello")
    assert not made.ok and "typed nothing" in made.text


def test_a_focused_password_box_is_refused(desk, fake):
    fake.apps["0xa"][1][5]["focused"] = True
    assert "password" in desk.handle("type hunter2").text


def test_a_chain_runs_in_order_and_stops_at_the_first_failure(desk, fake):
    made = desk.handle("click save and click print then click save as")
    assert not made.ok and fake.pressed() == ["Save"] and "skipped" in made.text or "last step" in made.text


def test_the_rest_of_a_chain_waits_for_the_yes(desk, fake):
    assert desk.handle("click delete file and click save").asked
    assert fake.pressed() == []
    assert desk.handle("yes").ok
    assert fake.pressed() == ["Delete file", "Save"]


def test_the_cancel_key_stops_a_chain(desk, fake):
    real = desk.screen.press
    desk.screen.press = lambda *a: (setattr(desk, "stops", desk.stops + 1), real(*a))[1]
    assert desk.handle("click save and click save as").text.endswith("Stopped.")
    assert fake.pressed() == ["Save"]


@pytest.mark.parametrize("ask", [
    "press on with the plan", "type of bird", "what's open source", "in short tell me a joke",
    "message me later", "text", "send it to me", "tell mum I love her", "write me a poem in English",
    "What does the save button do?"])
def test_ordinary_talk_touches_nothing(desk, fake, ask):
    desk.handle(ask)
    desk.handle("yes")
    assert fake.pressed() == [] and not any("dispatch" in entry for entry in fake.log)
    assert desk.whatsapp.sent == []
    assert not any("text" in c and c["text"] for c in fake.apps["0xa"][1])


# -- plans written by a model ---------------------------------------------------

@pytest.mark.parametrize("reply", [
    "", "sure!", '{"steps": [{"press": 9}], "done": false}', '{"steps": [{"press": -1}], "done": false}',
    '{"steps": [{"press": true}], "done": false}', '{"steps": [{"run": "rm"}], "done": false}',
    '{"steps": [{"key": "ctrl+w"}], "done": false}', '{"steps": [{"press": 0, "x": 1}], "done": false}',
    '{"steps": [{"write": 5, "in": 0}], "done": false}', '{"steps": [], "done": "yes"}', "[]"])
def test_a_malformed_plan_is_no_plan(reply):
    assert hands.read_plan(reply, 3) is None


def test_a_plan_goes_through_the_same_yes(desk, fake):
    window = desk.screen.window("kate")
    controls = desk.screen_controls(window, [])
    assert not any(c.get("secret") for c in controls)
    at = next(n for n, c in enumerate(controls) if c["name"] == "Delete file")
    assert desk.screen_steps(window, controls, [{"press": at}]).asked
    assert fake.pressed() == []


def test_private_words_and_secrets_stay_out_of_a_plan(desk, fake):
    fake.apps["0xa"][1][3]["text"] = "password: hunter2"
    fake.apps["0xa"][1].append(control("Project Falcon"))
    shown = hands.plan_prompt("x", "Kate", desk.screen_controls(desk.screen.window("kate"), ["falcon"]), [])
    assert "hunter2" not in shown and "Falcon" not in shown


# -- WhatsApp -------------------------------------------------------------------

@pytest.mark.parametrize("ask,text", [
    ("whatsapp mum: I'm late", "I'm late"), ("text mum I'm late", "I'm late"),
    ("send a whatsapp to mum saying I'm late", "I'm late"),
    ("send mum a message saying I'm late", "I'm late"),
    ("tell mum on whatsapp I'm late", "I'm late"), ("message my mum that I'm late", "I'm late")])
def test_every_way_of_asking_is_read_back_then_sent_once(desk, ask, text):
    desk.whatsapp.remember("Mum", "0712 345 678")
    asked = desk.handle(ask)
    assert asked.asked and "+254712345678" in asked.text and text in asked.text
    assert desk.whatsapp.sent == []
    assert desk.handle("yes").text.startswith("Sent to")
    desk.handle("yes")
    assert desk.whatsapp.sent == [("254712345678", text)]


@pytest.mark.parametrize("ask", [
    "Open whatsapp text 0712 345 678 how are you", "open whatsapp and text 0712345678 how are you",
    "text 0712345678 how are you", "Open WhatsApp, send a message to 0712 345 678 saying how are you",
    "whatsapp +254712345678: how are you"])
def test_a_number_can_be_dialled_in_one_breath(desk, ask):
    assert "+254712345678" in desk.handle(ask).text
    desk.handle("yes")
    assert desk.whatsapp.sent == [("254712345678", "how are you")]


def test_no_means_no(desk):
    desk.whatsapp.remember("Mum", "0712 345 678")
    desk.handle("whatsapp mum: hi")
    assert desk.handle("don't send it").text == "Okay, I left it."
    desk.handle("yes")
    assert desk.whatsapp.sent == []


def test_a_missing_number_is_asked_for_and_still_waits_for_the_yes(desk):
    assert "don't have a number" in desk.handle("whatsapp amina: hello").text
    assert "Send it?" in desk.handle("amina's number is +254 700 111 222").text
    assert desk.whatsapp.sent == []
    desk.handle("yes")
    assert desk.whatsapp.sent == [("254700111222", "hello")]


def test_contacts_are_private_and_numbers_are_checked(desk):
    assert "country code" in desk.handle("sam's number is 555 1234").text
    desk.handle("mum's number is 0712345678")
    assert desk.whatsapp.book.stat().st_mode & 0o777 == 0o600


def test_send_is_pressed_once_even_when_nothing_confirms_it(desk, fake, monkeypatch):
    app = WhatsApp(desk.whatsapp.book.parent, desk.desktop, desk.screen, country="254")
    fake.apps["0xa"] = ("chrome", [control("Send"), box("Type a message", "hi there", focused=True)])
    monkeypatch.setattr(app, "open", lambda path="": desk.screen.windows()[0])
    monkeypatch.setattr(app, "_mine", desk.screen.windows)
    with pytest.raises(hands.Refused, match="still in the box"):
        app.send("254712345678", "hi there")
    assert fake.pressed() == ["Send"]


def test_a_different_draft_is_never_sent(desk, fake, monkeypatch):
    app = WhatsApp(desk.whatsapp.book.parent, desk.desktop, desk.screen, country="254")
    fake.apps["0xa"] = ("chrome", [control("Send"), box("Type a message", "old draft hi there")])
    monkeypatch.setattr(app, "open", lambda path="": desk.screen.windows()[0])
    monkeypatch.setattr(app, "_mine", desk.screen.windows)
    with pytest.raises(hands.Refused, match="nothing was sent"):
        app.send("254712345678", "hi there", wait=0.05)
    assert fake.pressed() == []


def test_off_by_default_and_only_then_does_the_note_change(desk):
    assert load_config().section("desk")["enabled"] is True
    from assistant.config import DEFAULTS
    assert DEFAULTS["desk"]["screen"] is False and DEFAULTS["desk"]["whatsapp"] is False
    assert "WhatsApps" in limits_note(frozenset({"apps"}))
    assert "after the user says yes" in limits_note(frozenset({"apps", "whatsapp"}))
