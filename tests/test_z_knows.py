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
            await d._ask({"text": "what should i make of all that then", "speak": False})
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


def _with_private(tmp_path):
    (tmp_path / "private-words.txt").write_text("Zorblat\n")
    build(tmp_path, [*FILLER, talk("Zebra", "the doctor said my results are back tomorrow"),
                     talk("Zoo", "Zorblat and i were at the park all day long"), talk("Keys", "my doctor portal password is hunter2")])
    return Knows(tmp_path)


@pytest.mark.parametrize("asked, holds", [("what did i say about my health", "results are back"), ("do you remember what i wrote about Zorblat", "at the park"),
                                          ("what do you know about my health", "results are back")])
def test_private_things_are_found_for_the_owner(tmp_path, asked, holds):
    count, page = _with_private(tmp_path).private_answer(asked)
    assert count == 1 and holds in page.read_text() and "hunter2" not in page.read_text()
    assert page.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("asked", ["how is my health", "what did i just say about my health", "what did i ask you to do about my health",
                                   "remind me about the doctor", "what did i write about elephants"])
def test_but_only_when_they_ask_what_they_once_said(tmp_path, asked):
    assert _with_private(tmp_path).private_answer(asked) is None


async def test_what_is_private_reaches_no_model_and_no_history(config, monkeypatch):
    folder = config.data_dir / "knows"
    folder.mkdir(parents=True)
    known, d, opened = _with_private(folder), Daemon(config), []
    monkeypatch.setattr(d.desk.desktop, "launch", lambda argv: opened.append(argv))

    async def never(*a, **k):
        raise AssertionError("a model was asked")

    monkeypatch.setattr(d, "_generate", never)
    got = await d._ask({"text": "what did i say about my health", "speak": False})
    assert [argv[1:] for argv in opened] == [[str(folder / "found.txt")]] and "on your screen" in got["reply"]
    assert "results" not in str(d.sessions.history(limit=9)) + str(got)
    monkeypatch.setattr(d.disclosure, "company", lambda: True)
    assert "alone" in (await d._ask({"text": "what did i say about my health", "speak": False}))["reply"]
    assert len(opened) == 1
    # The one door to a model never holds it either.
    assert "results" not in known.note("what did i say about my health and the doctor")
    d.store.close()


def test_old_chats_are_never_lent_to_a_job(tmp_path):
    import zipfile

    from assistant.borrowed import Library
    with zipfile.ZipFile(tmp_path / "export.zip", "w") as zipped:
        zipped.writestr("conversations.json", "[]")
    with zipfile.ZipFile(tmp_path / "homework.zip", "w") as zipped:
        zipped.writestr("essay.txt", "x")
    library = Library(None)
    assert library._private(str(tmp_path / "export.zip")) and library._private("/x/conversations-000.json")
    assert not library._private(str(tmp_path / "homework.zip"))
