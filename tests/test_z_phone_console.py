"""The owner's own number as her console: everything voice does, asked about the same way."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_e_cloudflare_worker import payload, post
from test_z_phone_line import line  # noqa: F401  (a fixture)

GUEST = "+254799999999"


@pytest.fixture
def console(line):  # noqa: F811
    d = line.d
    line.line.console = lambda said, mid: asyncio.run(d._phone_console(said, mid))
    d._phone = line.line
    line.line.tick()
    return line


def send(line, text, mid, *, forwarded=False, now=None, **more):  # noqa: F811
    now = now or datetime.now(UTC)
    body = payload(now, mid=mid, text=text, **more)
    if forwarded:
        body["entry"][0]["changes"][0]["value"]["messages"][0]["context"] = {"forwarded": True}
    post(line.env.deps, body, now=now)
    line.line.tick()
    return line.env.http.texts[-1] if line.env.http.texts else ""


def test_ordinary_commands_run_at_once(console):
    assert send(console, "add milk to my shopping list", "wamid.1").startswith("Added milk")
    assert "milk" in send(console, "what's on my shopping list", "wamid.2")
    assert send(console, "what's 12 times 12", "wamid.3") == "144."
    assert {j["status"] for j in console.d.cloud_queue.list_jobs()} == {"done"}


def test_what_asks_first_at_the_laptop_asks_first_here(console, monkeypatch):
    from assistant import laptop

    done = []
    monkeypatch.setattr(laptop, "power", lambda run, how: (done.append(how) or "Restarting.", True))
    assert send(console, "restart my laptop", "wamid.4").endswith("Reply yes or no.") and not done
    send(console, "no", "wamid.5")
    assert not done
    send(console, "restart my laptop", "wamid.6")
    send(console, "yes", "wamid.7")
    assert done == ["again"]


def test_forwarded_and_late_messages_are_not_commands(console):
    assert "forwarded" in send(console, "add poison to my shopping list", "wamid.8", forwarded=True)
    post(console.env.deps, payload(datetime.now(UTC) - timedelta(hours=1), mid="wamid.9", text="add old to my shopping list"), now=datetime.now(UTC))
    console.line.tick()
    assert "a while ago" in console.env.http.texts[-1]
    assert "empty" in send(console, "what's on my shopping list", "wamid.10")


def test_a_guest_never_reaches_it(console):
    console.line.console = lambda *a: pytest.fail("a guest at the console")
    send(console, "add milk to my shopping list", "wamid.11", sender=GUEST)


def test_mail_files_and_the_screen_stay_on_the_laptop(console):
    async def ask(params):
        return {"reply": "SECRET", "via": params["text"]}
    console.d._ask = ask
    for n, via in enumerate(("gemini-file", "gemini-screen")):
        assert "SECRET" not in send(console, via, f"wamid.12{n}")
    assert "mail" in send(console, "brief me", "wamid.13")


def test_a_reminder_set_there_comes_back_there(console):
    d = console.d
    send(console, "remind me to stretch in 1 minute", "wamid.14")
    d.store.add_reminder(time.time(), "said at the laptop")
    d._maybe_speak_reply = lambda *a, **k: asyncio.sleep(0)

    async def deliver():
        for r in d.store.reminders():
            await d._deliver_reminder(r)
    before = len(console.env.http.texts)
    import assistant.initiative as initiative
    kept, initiative.notify_reminder = initiative.notify_reminder, lambda *a, **k: ""
    try:
        asyncio.run(deliver())
    finally:
        initiative.notify_reminder = kept
    assert console.env.http.texts[before:] == ["Stretch."]


def test_work_started_there_reports_and_asks_there(console):
    d, spoken = console.d, []
    d._maybe_speak_reply = lambda text, how: (how["speak"] and spoken.append(text)) or asyncio.sleep(0)

    send(console, "flip a coin", "wamid.16")

    async def go():
        async def job():
            answer = asyncio.create_task(d._job_asks(SimpleNamespace(number=1, stopped=False), "Press Pay?"))
            await asyncio.sleep(0.3)
            d._job_question.set_result(True)
            assert await answer
            await d._tell("All done.")
        d._phone_turn.set("wamid.15")
        await asyncio.create_task(job())
    asyncio.run(go())
    assert console.env.http.texts[-2:] == ["Press Pay? Reply yes or no.", "All done."] and not spoken
    asyncio.run(d._tell("From the laptop."))
    assert spoken == ["From the laptop."]


def test_it_is_off_until_switched_on(config):
    assert config.section("whatsapp_line").get("console") is False


@pytest.mark.parametrize(("personal", "told"), [(True, "details are on the laptop"), (False, "RESULT")])
def test_a_job_that_read_his_things_keeps_them_on_the_laptop(console, personal, told):
    from assistant import helper
    d = console.d
    send(console, "flip a coin", "wamid.20")
    job = SimpleNamespace(number=1, stopped=False, personal=personal, folder=d.config.socket_path.parent, began=time.monotonic())

    async def run(_job):
        return helper.Outcome(True, "RESULT", [])
    d.helper = SimpleNamespace(run=run, brain=SimpleNamespace(used=[]))

    async def go():
        d._phone_turn.set("wamid.21")
        await d._finish_job(job)
    asyncio.run(go())
    assert told in console.env.http.texts[-1] and ("RESULT" in console.env.http.texts[-1]) is not personal


@pytest.mark.parametrize("said", ["what windows are open", "what can you click in firefox"])
def test_the_screen_is_not_described_on_the_phone(console, monkeypatch, said):
    from assistant import screen
    from assistant.desk import Step

    made = screen.parse(said)
    assert made and made[0] in ("windows", "look")
    monkeypatch.setattr(console.d.desk, "parse", lambda text: [Step("screen", {"do": made[0], **made[1]})])
    assert "stays on the laptop" in send(console, said, "wamid.22")
