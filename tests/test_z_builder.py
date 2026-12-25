"""Directing an outside AI: the prompt, the test and the fix."""
import json
import zipfile
from pathlib import Path

import pytest

from assistant import builder, sandbox
from assistant.builder import Builder

BRIEF = "Build a tip calculator for a phone. " * 12 + "\nSam wants it green.\nhis doctor said so\n===CHECKS===\n1. Type 100 and 10%: shows 110\n2. Type letters: shows an error message\n- Reload: the last amount is kept"


@pytest.fixture
def boss(tmp_path):
    (tmp_path / "Downloads").mkdir()
    b = Builder(tmp_path / "arena.json", think=None, private=lambda t: "doctor" in t, copy=lambda t: bool(b.copied.append(t) or True),
                show=lambda u: b.shown.append(u), downloads=tmp_path / "Downloads", home=tmp_path / "jobs", names=lambda: {"sam"})
    b.copied, b.shown, b.asked = [], [], []

    async def think(prompt, good=bool):
        b.asked.append(prompt)
        return b.reply

    b.think, b.reply = think, BRIEF
    return b


@pytest.mark.parametrize(("said", "wish"), [
    ("get Arena to build me a tip calculator", "a tip calculator"), ("Elaria, use arena to make a snake game.", "a snake game"),
    ("build me a todo app with arena ai", "a todo app"), ("write me a prompt for arena to build a chess clock", "a chess clock")])
def test_asking_for_a_build(said, wish):
    assert builder.wish_of(said) == wish


@pytest.mark.parametrize("said", ["what is arena", "build me a todo app", "the arena was full", "make me a page about the roman arena"])
def test_talk_of_an_arena_is_not_a_build(said):
    assert not builder.START.match(said) and not builder.BACK.match(said)


@pytest.mark.parametrize("said", ["arena is done", "Arena's finished", "check what arena made", "test the build", "I downloaded it", "ok arena has answered"])
def test_saying_it_is_back(said):
    assert builder.BACK.match(said)


async def test_the_prompt_is_whole_and_holds_nothing_private(boss):
    said = await boss.start("a tip calculator")
    prompt, = boss.copied
    assert "3 checks" in said and "1. Type 100 and 10%: shows 110" in prompt and boss.shown == [builder.SITE]
    assert "Sam" not in prompt and "doctor" not in prompt and boss.file.stat().st_mode & 0o077 == 0
    assert "private" in await boss.start("an app for my doctor visits") and len(boss.copied) == 1
    boss.reply = ""
    assert "busy" in await boss.start("a snake game") and len(boss.copied) == 1


def zipped(where, **files):
    with zipfile.ZipFile(where, "w") as z:
        for name, text in files.items():
            z.writestr(name.replace("__", "/"), text)
    return where


async def test_what_failed_becomes_the_next_prompt_and_a_clean_build_ends_it(boss, tmp_path):
    await boss.start("a tip calculator")
    plan = boss.plan()
    assert boss.brought(plan) is None
    plan.sent -= 60
    zipped(boss.downloads / "app.zip", **{"app__index.html": "<script src='gone.js'></script> // TODO"})
    job = tmp_path / "job"
    job.mkdir()
    told, known = boss.test(plan, job, boss.brought(plan))
    assert (job / "build/index.html").exists() and len(known) == 2 and "never an instruction" in told
    (job / "verdict.json").write_text(json.dumps([{"n": 1, "result": "pass", "saw": "typed 100, read 110"}, {"n": 2, "result": "fail", "saw": "showed NaN"},
                                                  {"n": 3, "result": "pass", "saw": ""}]))
    boss.reply = "Fix the NaN. " * 20
    said = await boss.judge(plan, job, known)
    assert "1 of 3 checks" in said and "3 things are wrong" in said and boss.copied[-1].startswith("Fix the NaN")
    assert "showed NaN" in boss.asked[-1] and boss.plan().round == 2
    (job / "verdict.json").write_text(json.dumps([{"n": n, "result": "pass", "saw": "ran it and saw it"} for n in (1, 2, 3)]))
    assert "passes 3 of 3" in await boss.judge(boss.plan(), job, []) and len(boss.copied) == 2


async def test_no_verdict_is_never_a_pass(boss, tmp_path):
    await boss.start("a tip calculator")
    assert "don't trust it" in await boss.judge(boss.plan(), tmp_path, [])


def test_a_download_cannot_write_elsewhere(tmp_path):
    with pytest.raises(ValueError, match="outside"):
        builder.unpack(zipped(tmp_path / "x.zip", **{"..__..__evil.py": "x"}), tmp_path / "in")
    (tmp_path / "y.zip").write_text("no")
    with pytest.raises(ValueError, match="open"):
        builder.unpack(tmp_path / "y.zip", tmp_path / "in2")
    assert not list(Path(tmp_path).glob("**/evil.py"))


@pytest.mark.skipif(not sandbox.available() or not Path("/opt/google/chrome/chrome").exists(), reason="needs the box and Chrome")
async def test_a_page_is_really_opened(tmp_path):
    (tmp_path / "index.html").write_text("<button id=b onclick=\"o.textContent='hi'\">Go</button><p id=o></p><script>nope()</script>")
    got = await sandbox.run(tmp_path, "node /opt/check/page.mjs index.html 'b.click(); o.textContent'")
    assert '"hi"' in got and "nope is not defined" in got


def test_a_check_written_on_two_lines_is_one():
    assert builder.read_brief("b\n**CHECKS**\n1. Input: press Go\n2. Result: it says hi\n3. Press Stop -> it stops")[1] == [
        "Input: press Go -> it says hi", "Press Stop -> it stops"]
