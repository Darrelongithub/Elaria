"""What she learned from the owner's old chats, and what stays out of it."""
from __future__ import annotations

import time

import pytest

from assistant.daemon import Daemon
from assistant.knows import Knows, build

NOW = time.time()


def talk(title, *said, role="user"):
    return title, [(role, NOW, text) for text in said]


FILLER = [talk(f"Homework {i}", f"question number {i} about the {w} chapter of the book we were given")
          for i, w in enumerate("river metal cloud engine garden planet window bridge forest ocean".split() * 30)]


def test_she_remembers_what_the_question_is_about(tmp_path):
    made = build(tmp_path, [*FILLER, talk("Music", "I am learning the marimba because the drums keep annoying everyone")])
    known = Knows(tmp_path)
    assert made["kept"] == 301
    assert "drums keep annoying everyone" in known.recall("help me with my marimba")[0][1]
    assert known.recall("what is a marimba") == []          # not about them
    assert known.recall("how do i open the window") == []
    assert (tmp_path / "chats.db").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("private", [
    "the doctor said my zebra results are back tomorrow", "i told her about the zebra and she said nothing",
    "mum found out about the zebra yesterday evening", "my zebra password is hunter2 please remember it for me",
    "call the zebra people on 0712 345 678 before friday", "zebra key sk-abcdefghijklmnopqrstuvwxyz0123456789",
    "Zorblat and the zebra were at the park all day long"])
def test_private_things_never_reach_the_index(tmp_path, private):
    (tmp_path / "private-words.txt").write_text("Zorblat\n")
    build(tmp_path, [*FILLER, talk("Zebra", private)])
    assert Knows(tmp_path).recall("tell me about my zebra") == []


def test_what_was_said_around_something_private_goes_with_it(tmp_path):
    turns = [f"ordinary talk about the zebra enclosure number {i}" for i in range(60)]
    turns[30] = "honestly i have been so depressed lately"
    build(tmp_path, [talk("Zoo", *turns)])
    import sqlite3
    kept = [r[0] for r in sqlite3.connect(tmp_path / "chats.db").execute("SELECT body FROM said")]
    assert turns[29] not in kept and turns[34] not in kept and turns[10] in kept and turns[50] in kept


async def test_only_the_owner_alone_gets_the_knowing_her(config, tmp_path, monkeypatch):
    d, seen = Daemon(config), []
    d.governor.profile = d.governor.profile or {"humour": {}}
    folder = config.data_dir / "knows"
    folder.mkdir()
    (folder / "about.md").write_text("Plays the zither.")
    (folder / "style.md").write_text("Be dry.")

    async def generate(prompt, **k):
        seen.append(prompt)
        raise RuntimeError("enough")

    monkeypatch.setattr(d, "_generate", generate)
    for company in (False, True):
        monkeypatch.setattr(d.disclosure, "company", lambda c=company: c)
        try:
            await d._ask({"text": "what do you make of all that then", "speak": False})
        except RuntimeError:
            pass
    d.store.close()
    assert "zither" in seen[0] and "Be dry." in seen[0]
    assert len(seen) > 1 and not any("zither" in s or "Be dry." in s for s in seen[1:])


def test_serious_moments_get_no_style_notes(tmp_path):
    (tmp_path / "about.md").write_text("Plays the zither.")
    (tmp_path / "style.md").write_text("Be dry.")
    note = Knows(tmp_path).note("i feel awful", serious=True)
    assert "zither" in note and "dry" not in note
    assert Knows(tmp_path / "none").note("hello") == ""


@pytest.mark.parametrize("told", ["its for finding people to play cards with", "It's an app that makes a plan for you",
                                  "bro i just found a guy who writes scripts", "she made me build the whole site",
                                  "i was looking for something to watch", "they want a website"])
def test_something_told_is_not_an_order(told):
    from assistant.helper import TELLING
    assert TELLING.match(told)


@pytest.mark.parametrize("asked", ["find people to play cards with", "i need you to find me a chess club", "can you look for flights",
                                   "i want a list of chess clubs", "i have a test tomorrow so make me a quiz",
                                   "i'm bored, i need you to find something"])
def test_a_request_is_still_one(asked):
    from assistant.helper import TELLING
    assert not TELLING.match(asked)


async def test_stop_is_answered_truthfully(config, monkeypatch):
    d = Daemon(config)
    assert (await d._job_for("stop the job", [], offline=False))[0] == "No job is running."
    assert await d._job_for("stop", [], offline=False) is None
    d.helper.jobs[1] = object()

    async def stop():
        d.helper.jobs.clear()
        return 1
    monkeypatch.setattr(d.helper, "stop", stop)
    assert (await d._job_for("stop", [], offline=False))[0] == "Stopped it."
    d.store.close()
