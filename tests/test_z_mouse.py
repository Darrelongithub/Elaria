"""Clicking by sight: the right words, in the right window, once."""
import json

import pytest
from test_z_screen import FakeScreen, desk  # noqa: F401

from assistant import mouse


class Sighted(FakeScreen):
    """An app that names nothing: only its picture says what is there."""

    def __init__(self):
        super().__init__()
        self.apps = {"0xa": ("paint", []), "0xb": ("kate", [])}
        self.order = ["0xa", "0xb"]
        self.lines = [((10, 10, 60, 20), "Blue"), ((10, 50, 160, 20), "Delete everything"),
                      ((10, 90, 60, 20), "Copy"), ((200, 90, 60, 20), "Copy")]
        self.at, self.clicks, self.drift, self.covered, self.changes = (5, 5), [], 0, False, True

    def run(self, argv, data, timeout):
        if argv[:2] == ["hyprctl", "clients"]:
            return 0, json.dumps([{**w, "at": [100, 200], "size": [400, 300]}
                                  for w in json.loads(super().run(argv, data, timeout)[1])]).encode()
        if argv[:2] == ["hyprctl", "monitors"]:
            return 0, b'[{"activeWorkspace": {"id": 1}, "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1}]'
        if argv[:2] == ["hyprctl", "cursorpos"]:
            return 0, json.dumps({"x": self.at[0], "y": self.at[1]}).encode()
        if argv[:2] == ["hyprctl", "activewindow"] and self.covered and self.at != (5, 5):
            return 0, b'{"address": "0xb"}'
        return super().run(argv, data, timeout)

    def ready(self):
        return True

    def read_picture(self, png):
        return self.lines

    def photo(self, window):
        shot = len(self.clicks) if self.changes else 0
        return b"\x89PNG\r\n\x1a\n" + bytes(8) + (400).to_bytes(4, "big") + bytes([shot])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def go(self, across, down):
        self.at = (round(across * 1920) + self.drift, round(down * 1080))

    def click(self):
        self.clicks.append(self.at)


@pytest.fixture
def fake():
    return Sighted()


@pytest.fixture
def sighted(desk, fake, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mouse, "available", lambda: True)
    desk.screen.eye = type("Eye", (), {"ready": fake.ready, "read": staticmethod(fake.read_picture)})()
    desk.screen.mouse, desk.screen.photo = lambda: fake, fake.photo
    return desk


def test_it_clicks_the_words_it_read_and_puts_the_pointer_back(sighted, fake):
    assert sighted.handle("click blue in paint").text == "Clicked blue in Paint."
    assert fake.clicks == [(140, 220)] and fake.at == (5, 5)


def test_a_click_that_did_nothing_is_said_to(sighted, fake):
    fake.changes = False
    assert "nothing on it changed" in sighted.handle("click blue").text


@pytest.mark.parametrize(("change", "ask", "words"), [
    ({}, "click copy", "2 times"), ({}, "click green", "can't see"),
    ({"drift": 30}, "click blue", "didn't go"), ({"covered": True}, "click blue", "in front of"),
    ({"locked": True}, "click blue", "locked")])
def test_it_clicks_nothing_unless_all_is_right(sighted, fake, change, ask, words):
    vars(fake).update(change)
    made = sighted.handle(ask)
    assert not made.ok and words in made.text and not fake.clicks


def test_a_risky_click_waits_and_looks_again(sighted, fake):
    asked = sighted.handle("click delete everything")
    assert asked.asked and "Delete everything" in asked.text and not fake.clicks
    fake.lines[1] = ((10, 50, 160, 20), "Delete everything now")
    assert "different now" in sighted.handle("yes").text and not fake.clicks
    fake.lines[1] = ((10, 50, 160, 20), "Delete everything")
    sighted.handle("click delete everything")
    sighted.handle("yes")
    assert len(fake.clicks) == 1


def test_part_of_a_risky_line_is_risky_too(sighted, fake):
    assert sighted.handle("click everything").asked and not fake.clicks


def test_without_the_mouse_it_still_only_says_so(desk, fake):  # noqa: F811
    assert "doesn't show me its buttons" in desk.handle("click blue").text and not fake.clicks
