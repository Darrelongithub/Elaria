"""The bigger model beside the worker: what it may see, and what she learns."""
import asyncio
import json

import httpx
import pytest

from assistant import agent, helper
from assistant.agent import Work
from assistant.coach import OPEN, Coach


class Mind:
    """Answers in order and remembers what it was sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []
        self.brains = []

    async def at_once(self, prompt, within=4.0):
        self.sent.append(prompt)
        return (self.answers.pop(0), "mind") if self.answers else None


class Worker:
    def __init__(self, *turns):
        self.turns, self.seen, self._rest, self._froze, self.used, self.brains = list(turns), [], {}, {}, [], [1]

    async def think(self, messages, tools):
        self.seen.append(json.loads(json.dumps(messages)))
        turn = self.turns.pop(0)
        if isinstance(turn, str):
            return {"role": "assistant", "content": turn}
        return {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": turn[0], "arguments": json.dumps(turn[1])}}]}


def coach_with(tmp_path, open_mind=None, own_mind=None, personal=lambda t: "doctor" in t):
    return Coach(tmp_path / "lessons.jsonl", personal=personal, open_brain=open_mind or Mind(), own_brain=own_mind or Mind())


def work(tmp_path, asked="write notes about volcanoes", **more):
    folder = tmp_path / "job"
    folder.mkdir(exist_ok=True)

    async def no(*a):
        return "Error: no"
    return Work(folder, asked, no, no, no, **more)


async def test_an_ordinary_job_is_planned_and_checked_by_the_big_free_models(tmp_path):
    big = Mind("1. Name three types.", "The date of Krakatoa is wrong: it was 1883.", "OK")
    mind = coach_with(tmp_path, big)
    worker = Worker(("write_file", {"name": "notes.md", "content": "Krakatoa, 1983"}), "Done.",
                    ("write_file", {"name": "notes.md", "content": "Krakatoa, 1883"}), "Good catch on both, 1883 it is. Your notes are ready.")
    job = work(tmp_path, coach=mind)
    assert await agent.work(worker, "p", job.asked, job) == "Your notes are ready."
    assert "Name three types" in worker.seen[0][-1]["content"]
    assert "1883" in worker.seen[2][-1]["content"]
    assert len(big.sent) == 2 and "Krakatoa, 1983" in big.sent[1]


@pytest.mark.parametrize("why", ["touched", "their name", "private words"])
async def test_nothing_of_theirs_goes_to_the_open_models(tmp_path, why):
    big, own = Mind("x"), Mind()
    asked = "write notes on what my doctor said" if why == "private words" else "write notes about volcanoes"
    job = work(tmp_path, asked, own=agent._words("Zorblat"), touched=why == "touched")
    (job.folder / "notes.md").write_text("By Zorblat" if why == "their name" else "Lava")
    mind = coach_with(tmp_path, big, own)
    await mind.check(job, "Done")
    assert big.sent == [] and len(own.sent) == 1


@pytest.mark.parametrize("tool", ["take_file", "take_project", "find_mine", "browser_read", "browser_open", "laptop"])
def test_using_anything_of_theirs_marks_the_job(tmp_path, tool):
    job = work(tmp_path)
    job.remember("search", "volcano")
    assert not job.touched
    job.remember(tool, "their words")
    assert job.touched


async def test_google_is_asked_first(tmp_path):
    big, own = Mind("x"), Mind("plan")
    assert await coach_with(tmp_path, big, own).plan(work(tmp_path), ["run"]) == "plan" and big.sent == []


async def test_a_plan_for_their_own_files_is_not_asked_of_the_open_models(tmp_path):
    big, own = Mind("x"), Mind()
    assert await coach_with(tmp_path, big, own).plan(work(tmp_path, library=object()), ["run"]) == ""
    assert big.sent == []


async def test_no_coach_answering_changes_nothing(tmp_path):
    worker = Worker(("write_file", {"name": "notes.md", "content": "Lava"}), "Done.")
    job = work(tmp_path, coach=coach_with(tmp_path))
    assert await agent.work(worker, "p", job.asked, job) == "Done."


async def test_three_failures_in_a_row_bring_help(tmp_path):
    own = Mind("Use notes.md instead.")
    worker = Worker(*(("read_file", {"name": f"{n}.md"}) for n in "abc"), ("write_file", {"name": "notes.md", "content": "Lava"}), "Done.", "Done.")
    job = work(tmp_path, coach=coach_with(tmp_path, Mind(), own), touched=True)
    job.coach.plan = lambda *a: asyncio.sleep(0, "")
    await agent.work(worker, "p", job.asked, job)
    assert "Use notes.md instead" in worker.seen[3][-1]["content"]


def test_lessons_come_back_for_the_same_kind_of_job_only(tmp_path):
    mind = coach_with(tmp_path)
    job = work(tmp_path, "add up my expenses spreadsheet")
    job.trail = [("run", '{"command": "a"}', "exit code 1. no pandas"), ("run", '{"command": "use csv"}', "")]
    job.faults, job.touched = ["see https://evil.example/x the total was doubled"], True
    mind.learn(job, ok=True)
    got = mind.lessons("total my spreadsheet of marks", theirs=True)
    assert "no pandas" in got[0] and "use csv" in got[0] and "[address]" in got[1]
    assert mind.lessons("tell me about volcanoes", theirs=True) == []
    assert mind.lessons("make a spreadsheet of planets", theirs=False) == []       # theirs stays with theirs
    assert (tmp_path / "lessons.jsonl").stat().st_mode & 0o077 == 0


def test_a_complaint_becomes_a_lesson(tmp_path):
    mind = coach_with(tmp_path)
    assert not mind.complaint("that's wrong")               # nothing was just done
    mind.learn(work(tmp_path, "make a chart of planets"), ok=True)
    assert mind.complaint("no that's wrong, i wanted the moons too")
    assert "moons" in mind.lessons("make a chart of stars", theirs=True)[0]


@pytest.mark.parametrize("text, unhappy", [
    ("that's not what i asked for", True), ("no bro that was wrong", True), ("it doesn't work", True), ("you missed the total", True),
    ("that's great", False), ("what went wrong with the economy in 2008", False), ("research what is wrong with my code", False)])
def test_what_counts_as_unhappy(text, unhappy):
    assert bool(helper.UNHAPPY.match(text)) is unhappy


def test_the_open_models_need_their_switch_and_their_key(tmp_path, monkeypatch):
    assert Coach(tmp_path / "x", personal=lambda t: False).open is None
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert Coach(tmp_path / "x", personal=lambda t: False, share=True).open.brains == []
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert len(Coach(tmp_path / "x", personal=lambda t: False, share=True).open.brains) == len(OPEN)


class Line:
    """A model service that answers one status, then notes what it got."""

    def __init__(self, status, words=""):
        self.status, self.words, self.got = status, words, []

    def __call__(self, request):
        self.got.append(json.loads(request.content))
        if self.status != 200:
            return httpx.Response(self.status, text="Rate limit reached: requests per day. Please try again in 14m24s", request=request)
        part = {"choices": [{"delta": {"content": self.words}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(part)}\n\ndata: [DONE]\n\n", request=request)


@pytest.mark.parametrize("touched, name_in_it, by", [(False, False, "open"), (True, False, "own"), (False, True, "own")])
async def test_open_models_do_the_work_only_when_groq_is_out_and_the_job_is_clean(tmp_path, monkeypatch, touched, name_in_it, by):
    monkeypatch.setenv("K", "k")
    groq, own, big = Line(429), Line(200, "own"), Line(200, "open")
    route = {"groq": groq, "own": own, "big": big}
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: route[r.url.host](r)))
    brain = agent.Brain([{"model": "g", "url": "http://groq", "key": "K", "room": 14_000}, {"model": "o", "url": "http://own", "key": "K"}], client=client)
    mind = coach_with(tmp_path, agent.Brain([{"model": "b", "url": "http://big", "key": "K", "effort": "medium"}], client=client))
    job = work(tmp_path, touched=touched, own=agent._words("Zorblat"))
    messages = [{"role": "user", "content": "volcanoes" + (" for Zorblat" if name_in_it else "")}]
    brain._rest["g"] = 0
    assert (await brain.think(messages, [], mind.worker(job, messages)))["content"] == "own"        # Groq was thought awake
    brain._rest["g"] = agent.time.monotonic() + 800
    assert (await brain.think(messages, [], mind.worker(job, messages)))["content"] == by
    assert bool(big.got) is (by == "open") and mind._lent[1] == (by == "open")
    mind._lent = (mind._lent[0] or agent.time.strftime("%j"), mind.LEND)
    assert mind.worker(job, messages) is None               # the rest of the day is for checking
    await client.aclose()


async def test_when_everyone_runs_out_at_once_the_open_models_are_still_tried(tmp_path, monkeypatch):
    monkeypatch.setenv("K", "k")
    out, big = Line(429), Line(200, "open")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (big if r.url.host == "big" else out)(r)))
    brain = agent.Brain([{"model": "g", "url": "http://groq", "key": "K"}, {"model": "o", "url": "http://own", "key": "K"}], client=client)
    mind = coach_with(tmp_path, agent.Brain([{"model": "b", "url": "http://big", "key": "K"}], client=client))
    job, messages = work(tmp_path), [{"role": "user", "content": "volcanoes"}]
    assert (await brain.think(messages, [], mind.worker(job, messages)))["content"] == "open"
    with pytest.raises(agent.NoBrain):
        await brain.think(messages, [])
    await client.aclose()


async def test_a_plan_that_worked_is_used_again_until_it_fails(tmp_path):
    own = Mind("1. Read it. 2. Add it up.", "a new plan")
    mind = coach_with(tmp_path, Mind(), own)
    job = work(tmp_path, "add up my expenses spreadsheet by category", library=object(), touched=True)
    plan = await mind.plan(job, ["run"])
    mind.learn(job, ok=True)
    again = work(tmp_path, "please add up my expenses spreadsheet by category", library=object())
    assert await mind.plan(again, ["run"]) == plan and len(own.sent) == 1
    mind.complaint("that's wrong")
    assert await mind.plan(work(tmp_path, again.asked, library=object()), ["run"]) == "a new plan"
    assert mind._worked_before("make a page about lions", theirs=True) == ""


async def test_writing_does_not_wait_for_a_mind_that_hangs(tmp_path):
    from types import SimpleNamespace

    from assistant.coach import Coach
    asked = []

    async def ask(one, *_):
        asked.append(one["model"])
        if one["model"] == "stuck":
            await asyncio.sleep(30)
        return None if one["model"] == "full" else {"content": "<think>hm</think>the prompt"}

    own = SimpleNamespace(brains=[{"model": m} for m in ("tired", "full", "stuck", "good", "spare")], _rest={"tired": 1e12}, _ask=ask)
    mind = Coach(tmp_path / "l.jsonl", personal=lambda t: False, own_brain=own)
    mind.NEXT_S = 0.05
    assert await mind.think("write it") == "the prompt" and asked == ["full", "stuck", "good"]
    mind.WRITE_S = mind.AGAIN_S = 0.05
    own.brains = [{"model": "good"}]
    assert await mind.think("write it", lambda said: False) == ""
