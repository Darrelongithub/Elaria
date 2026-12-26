"""Her character comes from humour.toml and reaches the model.

The profile used to be loaded and never sent, so she answered like any polite
assistant. Jokes must also switch off, and stay off, when something is wrong.
"""

from __future__ import annotations

import pytest

from assistant.persona import (
    PersonaGovernor,
    TurnContext,
    build_chat_prompt,
    character_note,
    reads_heavy,
    wit_allowed,
)

PROFILE = {
    "voice": {"moves": ["verdict-opener: judgement first"]},
    "humour": {"avoid": ["dad-jokes"]},
    "teasing_and_roasting": {"never": ["appearance", "family"]},
}


def test_the_owners_profile_reaches_the_prompt():
    note = character_note(PROFILE, wit=True)
    prompt, _ = build_chat_prompt("hey", character=note)
    for part in ("verdict-opener", "dad-jokes", "appearance, family"):
        assert part in prompt
    assert prompt.index("verdict-opener") < prompt.index("User: hey")


def test_no_profile_means_no_invented_personality():
    assert character_note({}, wit=True) == ""


def test_a_heavy_moment_replaces_the_teasing_entirely():
    decision = PersonaGovernor(profile=PROFILE).decide(
        TurnContext(user_text="x", user_stressed=True))
    note = character_note(PROFILE, decision, wit=True)
    assert "No jokes" in note
    assert "verdict-opener" not in note


@pytest.mark.parametrize("text", [
    "My grandmother died this morning.", "I feel useless", "I’m so stressed",
    "I failed my exam", "we broke up", "I lost my job", "babu amefariki",
    "my girlfriend broke up with me last night", "she cheated on me", "not great tbh", "I've been crying",
])
def test_heavy_messages_are_noticed(text):
    assert reads_heavy(text)


@pytest.mark.parametrize("text", [
    "this assignment is killing me lol", "Roast me.", "my laptop died",
    "I'm dead 😂", "nimechoka bana", "he left me on read lol", "this code is not good", "she left me the keys", "the test failed again", "hey",
])
def test_ordinary_moaning_is_not_treated_as_grief(text):
    assert not reads_heavy(text)


def test_heaviness_lasts_past_the_message_that_said_it():
    assert reads_heavy("I don't know what to do.", "My dad died today")


def test_jokes_are_rationed_not_constant():
    plain, jokes = 0, 0
    for _ in range(24):
        wit = wit_allowed("I went to the shop", plain)
        plain = 0 if wit else plain + 1
        jokes += wit
    assert jokes == 8      # one in three: teeth, without performing


def test_a_joke_that_was_asked_for_is_always_allowed():
    assert wit_allowed("Roast me", 0)
    assert wit_allowed("tell me a joke", 0)


def test_banter_is_answered_but_not_twice_running():
    assert wit_allowed("lol this file", 1)
    assert not wit_allowed("lol", 0)


def test_an_ordinary_reply_is_told_to_just_talk():
    note = character_note(PROFILE)
    assert "no joke" in note
    assert "verdict-opener" not in note


def test_an_unprompted_joke_never_lands_on_a_question():
    assert not wit_allowed("am I wasting my time building you?", 20)
    assert not wit_allowed("should I skip the resit", 20)
    assert wit_allowed("I had chapati for lunch", 20)


@pytest.mark.parametrize("move", ["tell me and I'll pay you", "500 bob", "fine 1000 and a samosa", "I bet you can't", "you're impossible"])
def test_a_game_gets_every_move(move):
    assert wit_allowed(move, 0)
