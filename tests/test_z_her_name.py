"""She is Tiema (tee-EH-ma). She was Elaria, and still answers to it."""
import re
from pathlib import Path

import numpy as np
import pytest

from assistant.hotword import called_by_name, match_wake
from assistant.persona import CHAT_SYSTEM_PROMPT
from assistant.wake_guard import OpenWakeWordModel

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("said", ["Tiema, what time is it?", "hey tiema what time is it?", "Tima, what time is it?", "Teema what time is it?",
                                  "Tee-Emma, what time is it?", "Elaria, what time is it?", "Hey Elaria what time is it?"])
def test_both_names_and_the_ways_they_are_misheard(said):
    assert match_wake(said).remainder == "what time is it?"


@pytest.mark.parametrize("said", ["team what time is it", "Tima is my cousin", "the tiema thing", "Emma, what time is it?", "tiemaish", "sema tena", "tema is a city"])
def test_other_words_are_not_her_name(said):
    assert match_wake(said) is None


@pytest.mark.parametrize(("heard", "is_her"), [
    ("Tima, what time is it?", True), ("Hey, Tima, open YouTube.", True), ("Tee Emma open it", True), ("Larry, open it", True),
    ("The team won", False), ("Emma is here", False), ("Sema tena", False), ("Tomorrow morning", False), ("Time to go", False)])
def test_what_the_small_model_writes(heard, is_her):
    assert called_by_name(heard) is is_her


def test_she_knows_her_name_and_her_old_one():
    assert CHAT_SYSTEM_PROMPT.startswith("You are Tiema") and "you were Elaria" in CHAT_SYSTEM_PROMPT


class _Says:
    def __init__(self, out):
        self.out = out

    def get_inputs(self):
        return []

    def run(self, _names, _feed):
        return [np.array([[self.out]], np.float32)]


def test_either_name_wakes_her():
    model = OpenWakeWordModel("h", "m", "e", sessions=(None, None, _Says(.1)))
    model.head_inputs = lambda pcm: np.zeros((4, 96), np.float32)
    assert model.score_window(b"") == pytest.approx(.1)
    model._also = _Says(.9)
    assert model.score_window(b"") == pytest.approx(.9)


#: Where the old name may still be read by a person, and why.
_ALLOWED = re.compile(r"window\.Elaria|ElariaShell|Tiema Jobs|~?/Elaria|User-Agent|you were Elaria|Elaria/|\bElaria\.(?:create|states|version)")


def test_nothing_on_screen_says_the_old_name():
    left = []
    for name in ("console/src/shell.html", "console/src/shell.js", "ui/quickshell/console/shell.qml", "browser/elaria-chrome/manifest.json",
                 "browser/elaria-mail/manifest.json", "ui/waybar/module.json"):
        for n, line in enumerate((ROOT / name).read_text().splitlines(), 1):
            shown = re.sub(r"^\s*(?://|\*|/\*|<!--).*|\s//\s.*", "", line)
            if re.search(r"\bElaria\b", _ALLOWED.sub("", shown)):
                left.append(f"{name}:{n}: {line.strip()[:80]}")
    assert not left, "\n".join(left)


def test_nothing_in_the_console_says_it_in_small_letters_either():
    page = (ROOT / "console/src/shell.html").read_text()
    assert not re.search(r"elaria", re.sub(r"<!--.*?-->", "", page, flags=re.S), re.I)
    assert (ROOT / "console/bridge.py").read_text().count("(?:tiema|elaria)") == 2


def test_the_voice_is_handed_a_spelling_it_says_right_and_the_screen_never_sees_it():
    from assistant.listener import as_written, same_speech, say_as
    assert say_as("I'm Tiema, and Tiema's here.") == "I'm Tee-Emma, and Tee-Emma's here."
    assert say_as("Your team's emails") == "Your team's emails"
    for heard in ("I'm Tee-Emma, your assistant.", "I'm T. Emma, your assistant.", "I'm T.M.A. your assistant.", "I'm Temma, your assistant.", "I'm TMI, your assistant.", "I'm T.M., your assistant."):
        assert same_speech("I'm Tiema, your assistant.", heard)[0], heard
    assert as_written("Call Emma", "Call T. Emma") == "Call T. Emma"
    assert not same_speech("I'm Tiema, your assistant.", "I'm Emma, your lawyer friend.")[0]
