"""What she learns from being used, and what she must not."""
import json

import pytest

from assistant.daemon import Daemon
from assistant.learned import Learned

KNOWN = {"open spotify", "play spotify", "volume 40", "open spotify and mute", "mute"}


def can(text):
    return text.lower() in KNOWN


@pytest.fixture
def mind(tmp_path):
    return Learned(tmp_path / "learned.json", personal=lambda t: "doctor" in t)


@pytest.mark.parametrize("said", [
    "from now on keep it short", "Elaria, stop calling me boss", "don't call me sir", "be funnier", "never say as an AI", "always answer in one sentence",
    "your answers are too long", "talk less", "I prefer you give me the answer first", "next time ask me before making a file",
    "don't say sorry every time", "be a bit more sarcastic", "from now on, call me chief"])
def test_being_told_how_they_like_things(mind, said):
    assert mind.taught(said, can) == "Got it. I'll stick to that."
    assert len(mind.rules().splitlines()) == 1 and "laria" not in mind.rules()


@pytest.mark.parametrize("said", [
    "never mind", "don't tell me you broke it", "I always wanted a dog", "never seen that before", "from now on remind me to drink water at 5",
    "stop", "stop the music", "always wondered why the sky is blue", "be there at 5", "what do you prefer", "next time we play I'll win",
    "don't say that", "i like it when it rains", "be careful with that file", "keep it", "tell me more"])
def test_talk_is_not_a_rule(mind, said):
    assert mind.taught(said, can) is None and mind.rules() == ""


def test_private_rules_are_not_kept(mind):
    assert "private" in mind.taught("from now on ask about my doctor", can) and mind.rules() == ""


def test_a_phrase_of_their_own_works_at_once_and_after_a_restart(mind):
    assert "study time" in mind.taught("When I say study time, open spotify and mute", can)
    assert Learned(mind.file).means("Elaria, study time please") == "open spotify and mute"
    assert mind.means("is it study time yet") == "is it study time yet"
    assert mind.taught("forget what study time means", can) == "Forgotten." and mind.means("study time") == "study time"
    assert mind.file.stat().st_mode & 0o077 == 0


def test_a_phrase_can_stand_for_a_question(mind):
    assert "Got it" in mind.taught("when I say how loud, what's the volume", lambda t: t == "what's the volume")
    assert mind.means("how loud") == "what's the volume"


def test_a_phrase_can_neither_hide_a_command_nor_promise_the_impossible(mind):
    assert "already" in mind.taught("when I say mute, open spotify", can)
    assert "don't know how" in mind.taught("when I say magic, you fly to the moon", can)
    assert mind.means("magic") == "magic"


def test_a_correction_is_done_now_and_learned_the_second_time(mind):
    assert mind.corrected("no, I meant spotify", "open spottily", can) == "open spotify"
    assert mind.means("open spottily") == "open spottily"
    mind.corrected("I said open spotify", "open spottily", can)
    assert mind.means("open spottily") == "open spotify"


@pytest.mark.parametrize("before", ["mute", "close it now", "i was telling you about a long day at school with my friends"])
def test_some_things_are_corrected_but_never_learned(mind, before):
    for _ in range(3):
        assert mind.corrected("no i meant open spotify", before, can) == "open spotify"
    assert mind.means(before) == before


def test_talk_that_only_sounds_like_a_correction_is_left_alone(mind):
    assert mind.corrected("i meant what i said about the film", "open spottily", can) is None


def test_loose_words_are_known_after_two_times_until_they_object(mind):
    mind.picked("its way too loud in here bro", ["volume 40"])
    assert mind.known("its way too loud in here bro") is None
    mind.picked("its way too loud in here", ["volume 40"])
    assert mind.known("Its way too loud, in here") == ["volume 40"]
    mind.wrong("its way too loud in here")
    assert mind.known("its way too loud in here") is None
    for _ in range(3):
        mind.picked("open that again", ["open spotify"])
    assert mind.known("open that again") is None


def test_what_was_learned_can_be_heard_and_undone(mind):
    assert "Nothing yet" in mind.taught("what have you learned about me", can)
    mind.taught("be funnier", can)
    mind.taught("when i say vibes, open spotify", can)
    told = mind.taught("what have you learned", can)
    assert "be funnier" in told and "vibes" in told
    assert "vibes" in mind.taught("forget the last thing you learned", can) and mind.means("vibes") == "vibes"
    assert "funnier" in mind.taught("forget that rule", can) and mind.rules() == ""


def test_a_damaged_file_is_not_the_end(tmp_path):
    (tmp_path / "learned.json").write_text("[oops")
    assert Learned(tmp_path / "learned.json").means("hello") == "hello"


@pytest.fixture
def her(config):
    config.raw["desk"] = {**config.section("desk"), "enabled": True}
    d = Daemon(config)
    d.governor.profile = d.governor.profile or {"humour": {}}
    yield d
    d.store.close()


async def test_a_rule_reaches_her_next_answer_and_no_model_is_asked_to_take_it(her, monkeypatch):
    prompts = []

    async def generate(prompt, **k):
        prompts.append(prompt)
        raise RuntimeError("enough")

    monkeypatch.setattr(her, "_generate", generate)
    got = await her._ask({"text": "from now on answer in one sentence", "speak": False})
    assert got["reply"].startswith("Got it") and prompts == []
    try:
        await her._ask({"text": "why do lions sleep so much", "speak": False})
    except RuntimeError:
        pass
    assert "answer in one sentence" in prompts[0]
    assert "answer in one sentence" in her.helper.rules()


async def test_her_real_commands_can_be_taught_and_corrected(her, monkeypatch):
    from assistant.desk import Result
    done = []
    monkeypatch.setattr(her.desk, "perform", lambda steps, **k: done.append([s.kind for s in steps]) or Result("Done."))
    assert her._can_do("mute") and not her._can_do("study time") and not her._can_do("it's a nice day")
    told = await her._ask({"text": "when I say study time, mute", "speak": False})
    assert "study time" in told["reply"]
    before = len(done)
    await her._ask({"text": "study time", "speak": False})
    assert done[before:] == [["mute"]]
    her._said_last = (her._said_last[0], "moot")
    await her._ask({"text": "no, I meant mute", "speak": False})
    assert done[-1] == ["mute"] and json.loads(her.learned.file.read_text())["mistakes"]["moot"]["times"] == 1
