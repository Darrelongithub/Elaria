"""Loose speech to tools, exact sums, and finding words on the screen."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from assistant import sight, tooluse
from assistant.desk import Desk, Step
from assistant.store import Store
from assistant.workings import solve

NOW = datetime(2026, 12, 24, 15, 30).astimezone()


@pytest.fixture
def desk(tmp_path):
    on = {"desk": {"enabled": True}, "policy": {}}
    config = SimpleNamespace(data_dir=tmp_path, section=lambda name: on.get(name, {}))
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    desktop = SimpleNamespace(app=lambda n: ("firefox", "Firefox") if n.lower() == "firefox" else None)
    d = Desk(config, Store(tmp_path / "t.db"), home=home, desktop=desktop, now=lambda: NOW)
    d.did = []
    d._do = lambda step: d.did.append(step) or SimpleNamespace(
        text="Done.", ok=True, asked=False, again=False)
    return d


def test_every_example_shown_to_the_model_is_understood(desk):
    for forms, _ in tooluse.COMMANDS:
        for form in forms.split(" | "):
            assert desk.parse(form), form


@pytest.mark.parametrize("said, command, kind", [
    ("it's too loud", "volume down", "level"),
    ("don't let me forget to call the bank at four", "remind me at 4pm to call the bank", "remind"),
    ("I need to wake up at half past seven tomorrow", "wake me up at 7:30am tomorrow", "remind"),
])
def test_grounded_commands_run(desk, said, command, kind):
    assert desk.picked([command], said).text == "Done."
    assert [s.kind for s in desk.did] == [kind]


@pytest.mark.parametrize("said, command", [
    ("remind me about the gym", "remind me at 6pm to go to the gym"),    # invented time
    ("remind me at 5", "remind me at 5pm to pay rent"),                  # invented task
    ("find my essay", "find passwords"),
    ("do something", "rm -rf ~"),
    ("open it", "format the disk"),
])
def test_invented_or_unknown_commands_do_nothing(desk, said, command):
    assert desk.picked([command], said) is None
    assert desk.did == []


def test_closing_an_app_waits_for_a_yes(desk):
    asked = desk.picked(["close firefox"], "shut firefox")
    assert asked.asked and desk.did == []
    desk.handle("yes")
    assert [s.kind for s in desk.did] == ["close"]


def test_one_bad_command_stops_the_lot(desk):
    assert desk.picked(["volume down", "find passwords"], "it's too loud") is None
    assert desk.did == []


def test_whatsapp_needs_your_words_and_goes_alone():
    parse = lambda c: [Step("whatsapp", {"do": "message"})] if c.startswith("whatsapp") else [Step("mute")]
    assert tooluse.check(["whatsapp mum: i'm running late"], "tell mum I'm running late", parse)
    assert tooluse.check(["whatsapp mum: i love you"], "tell mum I'm running late", parse) is None
    assert tooluse.check(["whatsapp mum: late", "mute"], "tell mum late and mute", parse) is None


@pytest.mark.parametrize("reply", ["", "no", "[]", '{"commands": "volume down"}',
                                   '{"commands": ["a","b","c","d","e"]}', '{"commands": ["a\\nb"]}'])
def test_odd_model_output_is_nothing(reply):
    assert tooluse.read(reply) == ([], "")


@pytest.mark.parametrize("text", ["what do you think about music", "tell me a joke about files",
                                  "how are you", "explain how an alarm works"])
def test_plain_chat_costs_no_extra_call(text):
    assert not tooluse.sounds_like_a_job(text)


@pytest.mark.parametrize("text", ["have I got any alarms coming up", "it's too loud",
                                  "are there any reminders", "shut those windows"])
def test_jobs_are_noticed(text):
    assert tooluse.sounds_like_a_job(text)


@pytest.mark.parametrize("text, answer", [
    ("what's 18 percent of 2500 plus 35?", "485."), ("what is twelve times nine", "108."),
    ("If I leave at 2:40 and the trip takes 1 hour 35, when do I arrive?", "At 4:15."),
    ("leave at two thirty pm takes 45 minutes when will i get there", "At 3:15 PM."),
    ("how many days until new year", "8 days. It's on a Friday."),
    ("30 celsius in fahrenheit", "86 degrees Fahrenheit."),
    ("10 divided by 0", None), ("what is 24/12/2026", None), ("what's up", None),
    ("what is 911", None), ("call me at 5", None),
])
def test_sums_and_dates(text, answer):
    assert solve(text, NOW) == answer


#: As people say it, not as the code would like it.
CIRCLE_BLUEPRINT = """
Look at my screen right now and find me the word blueprint and circle it.
Circle for me the text blueprint on this page.
Find me the word blueprint on the screen.
Yes, you are to find the text blueprint.
circle blueprint on my screen
circle the word blueprint
can you circle the word blueprint for me please
could you please highlight blueprint on this page
find the word blueprint and highlight it
find blueprint and circle it
find blueprint on this page and circle it for me
I want you to circle the word blueprint
I need you to find the word blueprint on my screen
where does it say blueprint on my screen
where is the word blueprint on this page
show me where it says blueprint on the screen
show me the word blueprint on this page
point at the word blueprint
point to where it says blueprint
put a circle around the word blueprint
draw a circle around blueprint on my screen
read my screen and find the word blueprint
look at the screen, find the word "blueprint" and mark it
okay now circle the text that says blueprint
are you able to circle the word blueprint on this website
Elaria, on this page, circle the word blueprint
Suckle the word blueprint.
Sakal Dwaad blueprint
Elara, saklawa the blueprint.
underline the word blueprint here
"""

NOT_ON_SCREEN = """
find budget.xlsx
find my essay about blueprints
circle back to that later
what is the word for tired
sickle cell disease
cycle to work tomorrow
I will cycle the long route
mark the exam as done
what's on my screen
click the save button
read me the news
show me my downloads
find me that pdf about networks
where is my charger
what does the word blueprint mean
tell me about circles
ring mum on the phone
point taken
look at my screen
highlight of my day was lunch
"""


@pytest.mark.parametrize("text", CIRCLE_BLUEPRINT.strip().splitlines())
def test_every_way_of_asking_for_the_ring(text):
    assert (sight.parse(text) or "").lower() == "blueprint"


@pytest.mark.parametrize("text", NOT_ON_SCREEN.strip().splitlines())
def test_other_requests_are_left_alone(text):
    assert sight.parse(text) is None


@pytest.mark.parametrize("text, words", [
    ("highlight the text open source for me", "open source"),
    ("where does it say total on my screen", "total"),
    ("Yes, you are to find the text blues blueprint.", "blues blueprint"),
    ("Circle for me the text the on this page.", "the"), ("circle the word it", "it"),
    ("circle it", None), ("circle the word", None), ("find the text on this page", None),
    ("circle the phrase thank you for coming on this page", "thank you for coming"),
])
def test_words_to_circle(text, words):
    assert sight.parse(text) == words


def test_ring_goes_round_the_word_on_a_scaled_screen():
    sent = []
    eye = SimpleNamespace(ready=lambda: True, read=lambda png: [
        ((100, 200, 400, 20), "take the blueprint, u know"), ((100, 400, 90, 20), "blueprint")])
    found, said = sight.circle("Blueprint", eye, SimpleNamespace(send=lambda *a: sent.append(a)),
                               look=lambda: ("eDP-1", 2.0, b""))
    assert found and "1 more time" in said
    verb, output, x, y, w, h, *_ = sent[0]
    assert (verb, output) == ("pointAt", "eDP-1")
    assert 110 < x < 125 and 98 <= y <= 100 and 65 < w < 85 and h == 13


def test_missing_word_draws_nothing():
    eye = SimpleNamespace(ready=lambda: True, read=lambda png: [((0, 0, 50, 9), "hello")])
    found, said = sight.circle("blueprint", eye, None, look=lambda: ("eDP-1", 1.0, b""))
    assert not found and "isn't in them" in said


def test_an_old_i_cant_is_not_repeated_to_a_model():
    assert tooluse.denies("I still can't check your alarms since I can’t reach your clock app.")
    assert tooluse.denies("I don't have access to your system controls.")
    assert not tooluse.denies("Cloudflare can't run that, so use a VPS.")


def test_a_slip_beside_the_word_still_finds_it():
    sent = []
    eye = SimpleNamespace(ready=lambda: True, read=lambda png: [((0, 0, 90, 9), "a blueprint")])
    found, said = sight.circle("blues blueprint", eye, SimpleNamespace(send=lambda *a: sent.append(a)),
                               look=lambda: ("eDP-1", 1.0, b""))
    assert found and sent and '"blueprint"' in said


@pytest.mark.parametrize("text, yes", [("Try again, please.", True), ("look again", True), ("can you try it again", True),
                                       ("try again tomorrow with the exam", False), ("look", False)])
def test_try_again_looks_again(text, yes):
    assert bool(sight.AGAIN.match(text)) is yes


@pytest.mark.parametrize("reply, commands", [
    ("It looks like you meant circle the word blueprint. Just say circle the word blueprint and "
     "the system will do it.", ["circle the word blueprint"]),
    ('Try "volume 30".', ["volume 30"]),
    ("I had a good day.", []),
])
def test_a_command_she_recites_is_noticed(reply, commands):
    assert tooluse.told_to_say(reply) == commands


def test_circling_is_spoken_from_lines_made_ready():
    from assistant.desk import SAID_OFTEN, aloud

    assert aloud('There, I\'ve circled "blueprint".') in SAID_OFTEN
    assert aloud('There, I\'ve circled "a". It\'s on the screen 2 more times; that\'s the top one.') in SAID_OFTEN
