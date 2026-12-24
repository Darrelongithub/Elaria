"""Whole jobs in the background: what counts as one, what it may touch, how it ends."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from assistant import helper, laptop_tool, tooluse
from assistant.daemon import Daemon
from assistant.desk import Desk, Result
from assistant.helper import Helper, is_job, spoken
from assistant.store import Store

JOBS = """
open a YouTube tab and play for me something from my history that you think is interesting
I want you to research for me everything that you can find about World War II
research the best laptops for students and make me a table
make an animation for me about the solar system
write me a report on renewable energy in Kenya
look into cheap flights to Mombasa in January
compare the ThinkPad X1 and the MacBook Air for me
create a simple website for my cousin's bakery
find me something interesting to watch on YouTube
ask Claude to plan my week
yo Claude, tell Claude to draft an email to my landlord
put together a study guide on photosynthesis
"""
NOT_JOBS = """
open youtube
volume up
how do I research a topic
what is an animation
I made a website yesterday
remind me to write the report at 5
circle the word total
tell me a joke
what do you think about World War II
should I create a website for my shop
find my report
play some music
"""


@pytest.mark.parametrize("text", JOBS.strip().splitlines())
def test_work_is_a_job(text):
    assert is_job(text)


@pytest.mark.parametrize("text", NOT_JOBS.strip().splitlines())
def test_small_things_are_not(text):
    assert not is_job(text)


def allowed(args):
    start = args.index("--allowedTools") + 1
    return [a for a in args[start:args.index("--append-system-prompt")] if not a.startswith("--")]


def test_a_job_gets_no_shell_no_connectors_and_no_say_in_it(tmp_path):
    made = Helper({"enabled": True, "browser": True}, home=tmp_path).arguments("research World War II")
    assert "Bash" not in " ".join(made) and not any("claude-in-chrome" in a for a in allowed(made))
    assert {"--restricted", "--strict-mcp-config", "--no-chrome"} <= set(made)
    assert made[made.index("--permission-prompts") + 1] == "none"
    assert "bypass" not in " ".join(made).lower()


def test_the_browser_only_when_asked_for_and_never_to_click(tmp_path):
    said = "open a youtube tab from my history"
    assert "--no-chrome" in Helper({"enabled": True, "browser": False}, home=tmp_path).arguments(said)
    tools = allowed(Helper({"enabled": True, "browser": True}, home=tmp_path).arguments(said))
    assert any(t.endswith("__navigate") for t in tools)
    assert not any(t.endswith(("__computer", "__form_input", "__javascript_tool", "__browser_batch", "__file_upload"))
                   for t in tools)


def test_her_keys_are_not_handed_over(monkeypatch):
    monkeypatch.setenv("ELARIA_GROQ_API_KEY", "x")
    monkeypatch.setenv("SOME_TOKEN", "x")
    assert not {"ELARIA_GROQ_API_KEY", "SOME_TOKEN"} & set(Helper.environment())


def stand_in(tmp_path, body):
    script = tmp_path / "claude"
    script.write_text(f"#!{sys.executable}\nimport json,sys,time,pathlib\nask=sys.stdin.read()\n{body}\n")
    script.chmod(0o755)
    return str(script)


def result(text, **more):
    return f"print(json.dumps({{'type':'result','subtype':'success','result':{text!r},**{more!r}}}),flush=True)"


@pytest.fixture
def her(config, tmp_path, monkeypatch):
    config.raw["desk"] = {"enabled": True}

    def make(body):
        config.raw["helper"] = {"enabled": True, "command": stand_in(tmp_path, body)}
        d = Daemon(config)
        d.said = []

        async def speak(text, params):
            d.said.append(text)
            return {}

        d._maybe_speak_reply = speak
        return d
    return make


async def until(check):
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


async def test_she_answers_at_once_and_reports_when_done(her):
    d = her("pathlib.Path('ww2.html').write_text('x')\n" + result("It's **done**. I made a page."))
    reply = await d._ask({"text": "research World War II and make me a page about it", "speak": True})
    assert reply["reply"].startswith("On it.")
    await until(lambda: not d.helper.jobs and len(d.said) == 2)
    assert d.said[-1] == "It's done . I made a page." or d.said[-1] == "It's done. I made a page."
    opened = []
    d.desk._do_path = lambda path, name, others=0: opened.append(name) or Result("Open.")
    await d._ask({"text": "open it", "speak": False})
    assert opened == ["ww2.html"]
    d.store.close()


async def test_progress_and_stop(her):
    d = her("print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use','name':'WebSearch',"
            "'input':{'query':'pyramids'}}]}}),flush=True)\ntime.sleep(60)")
    await d._ask({"text": "research the pyramids for me and write a report", "speak": False})
    await until(lambda: d.helper.jobs and "pyramids" in d.helper.progress())
    reply = await d._ask({"text": "how's it going?", "speak": False})
    assert "searching for pyramids" in reply["reply"]
    reply = await d._ask({"text": "stop the job", "speak": False})
    assert reply["reply"] == "Stopped it."
    await until(lambda: not d.helper.jobs)
    d.store.close()


@pytest.mark.parametrize("body, words", [
    ("sys.exit(1)", "broke off"),
    ("print(json.dumps({'type':'result','subtype':'error','is_error':True,'result':'usage limit reached'}))", "limit"),
    ("print(json.dumps({'type':'result','subtype':'success','is_error':True,'result':'Please log in'}))", "sign in"),
])
async def test_a_failure_is_said_as_a_failure(tmp_path, body, words):
    h = Helper({"enabled": True, "command": stand_in(tmp_path, body)}, home=tmp_path)
    job = h.begin("research x")
    made = await h.run(job)
    assert not made.ok and words in made.said
    assert not job.folder.exists()          # nothing saved, nothing left behind


async def test_only_a_running_job_may_use_the_laptop(her, tmp_path):
    d = her("time.sleep(1)")
    d._require_ipc_owner = lambda: None
    with pytest.raises(PermissionError):
        await d._desk_do({"command": "volume up", "folder": str(tmp_path)})
    job = d.helper.begin("research x")
    d.desk._do = lambda step: Result(step.kind)
    assert (await d._desk_do({"command": "volume up", "folder": str(job.folder)}))["ok"]
    d.store.close()


def test_what_a_job_may_do_to_the_laptop(tmp_path):
    on = {"desk": {"enabled": True}, "policy": {}}
    d = Desk(SimpleNamespace(data_dir=tmp_path, section=lambda n: on.get(n, {})), Store(tmp_path / "t.db"), home=tmp_path,
             desktop=SimpleNamespace(app=lambda n: ("firefox", "Firefox") if n == "firefox" else None))
    d._do = lambda step: Result(step.kind)
    (tmp_path / "page.html").write_text("x")
    (tmp_path / "run.sh").write_text("x")
    assert d.for_job("open page.html", tmp_path).text == "path"
    assert d.for_job("volume 30", tmp_path).ok
    for command in ("close firefox", "cancel all my reminders", "open run.sh", "rm -rf ~", ""):
        assert not d.for_job(command, tmp_path).ok, command


def test_the_tool_speaks_the_protocol():
    call = {"id": 2, "method": "tools/call", "params": {"name": "laptop", "arguments": {"command": "volume 30"}}}
    made = laptop_tool.answer(call, lambda c: {"text": f"did {c}", "ok": True})
    assert made["result"] == {"content": [{"type": "text", "text": "did volume 30"}], "isError": False}
    assert laptop_tool.answer({"id": 1, "method": "tools/list"}, None)["result"]["tools"][0]["name"] == "laptop"
    assert laptop_tool.answer({"method": "notifications/initialized"}, None) is None


def test_the_translator_can_call_it_a_job():
    assert tooluse.wants_job(json.dumps({"commands": [], "ask": "", "job": True}))
    assert not tooluse.wants_job('{"commands": [], "job": "yes"}') and not tooluse.wants_job("no")


def test_spoken_is_speakable():
    assert "http" not in spoken("Done, see [this](https://a.b) and https://c.d/e") and "*" not in spoken("**hi**")
    assert len(spoken("A sentence here. " * 80)) <= 451


def test_off_unless_switched_on(tmp_path):
    assert not Helper({}, home=tmp_path).ready() and helper.HOW_GOES.match("how's it going?")
