"""Things the owner really said that she once got wrong, and their near misses."""
import json
from types import SimpleNamespace

import pytest

from assistant import helper, mailbox
from assistant.daemon import Daemon


@pytest.fixture
def her(config):
    config.raw["desk"] = {**config.section("desk"), "enabled": True}
    d = Daemon(config)
    d.governor.profile = d.governor.profile or {"humour": {}}
    yield d
    d.store.close()


@pytest.mark.parametrize("said", ["Open YouTube and play me something.", "play me something", "put on a good documentary", "Play something on YouTube"])
def test_choosing_something_to_play_is_work(said):
    assert helper.is_job(said)


@pytest.mark.parametrize("said", ["play", "play music", "I can't find anything", "did you find anything", "pause it"])
def test_what_is_not(said):
    assert not helper.is_job(said)


async def test_what_the_rules_cannot_place_is_thought_about_before_giving_up(her, monkeypatch):
    prompts = []

    async def generate(prompt, **k):
        prompts.append(prompt)
        return SimpleNamespace(text=json.dumps({"commands": ["what reminders do i have"], "ask": ""}), model="m", fixture=None)

    monkeypatch.setattr(her, "_generate", generate)
    got = await her._ask({"text": "open the reminders thingy", "speak": False})
    assert len(prompts) == 1 and "reminders" in got["reply"].lower() and "can't find" not in got["reply"]


async def test_if_thinking_finds_nothing_she_still_says_so(her, monkeypatch):
    async def generate(prompt, **k):
        return SimpleNamespace(text='{"commands": [], "ask": ""}', model="m", fixture=None)

    monkeypatch.setattr(her, "_generate", generate)
    assert "can't find" in (await her._ask({"text": "open blorptastic", "speak": False}))["reply"]


async def test_talk_between_people_gets_no_answer_aloud(her, monkeypatch):
    spoken, prompts = [], []

    async def generate(prompt, **k):
        prompts.append(prompt)
        return SimpleNamespace(text="NOT FOR ME", model="m", fixture=None)

    async def speak(text, params):
        spoken.append(bool(params.get("speak")))

    monkeypatch.setattr(her, "_generate", generate)
    monkeypatch.setattr(her, "_maybe_speak_reply", speak)
    got = await her._ask({"text": "Wamkelekile buye ngo ndimamkele", "speak": True, "session_id": "wake-1"})
    assert "WAS THAT FOR YOU" in prompts[-1]
    assert got["via"] == "local-not-for-her" and spoken == [False]
    # Her name in it, or typed or texted: it was for her, so she says she missed it.
    for how in ({"text": "Elaria, unendaji", "session_id": "wake-1"}, {"text": "Wamkelekile buye"}):
        got = await her._ask({**how, "speak": True})
        assert got["via"] == "local-not-caught" and "Say it again" in got["reply"]
    assert "WAS THAT FOR YOU" not in prompts[-1] and spoken[1:] == [True, True]


def test_an_inbox_opens_where_it_is_signed_in(her, tmp_path):
    for profile, address in (("Default", "me@gmail.com"), ("Profile 1", "me@school.example")):
        (tmp_path / profile).mkdir()
        (tmp_path / profile / "Preferences").write_text(json.dumps({"account_info": [{"email": address}]}))
    her.desk.inboxes = mailbox.doors({"school": "Me@school.example", "gone": "x@y.z"}, tmp_path)
    assert her.desk.inboxes["school"][1] == "--profile-directory=Profile 1" and "gone" not in her.desk.inboxes
    step, = her.desk.parse("open my school email")
    assert step.kind == "inbox"
