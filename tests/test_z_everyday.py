"""Everyday requests, as people say them, through her whole request path.

Each phrase goes through `Daemon._ask` in the isolated test home; what she would
do is recorded and nothing is done. A phrase either reaches its tool in plain
code, or reaches the translating model call (`tooluse`), never bare chat.
"""
from datetime import datetime
from types import SimpleNamespace

import dataclasses
import pytest

from assistant import sight, workings
from assistant.daemon import Daemon
from assistant.desk import Result

#: expected step -> phrases. All of these must work without any model.
AT_ONCE = {
    "level": ["volume up", "set the volume to 40", "lower the volume a bit", "volume 30",
              "crank up the volume", "turn the sound down", "reduce the volume to 20", "turn it up",
              "put the volume at fifty percent", "make it louder", "it's too loud", "make the screen brighter",
              "dim the screen", "brightness 50", "turn down the brightness", "my screen is too bright"],
    "mute": ["mute", "mute the sound", "unmute it"],
    "media": ["pause", "pause the music", "play the music", "next song", "skip this song", "stop the music",
              "resume", "play the previous track", "put on some music"],
    "screenshot": ["take a screenshot", "screenshot this", "take a picture of my screen", "screenshot please"],
    "app": ["open spotify", "launch chrome", "open up chrome for me", "can you start spotify",
            "I want you to open spotify"],
    "url": ["open youtube", "go to gmail", "search youtube for lofi beats", "open chrome and go to github",
            "look up how to tie a tie on youtube", "play some afrobeats on youtube", "google cheap flights"],
    "close": ["close spotify", "quit chrome", "shut chrome"],
    "remind": ["remind me at 5 to call the bank", "remind me to call the bank at 5", "set an alarm for 6 am",
               "wake me up at 7 tomorrow", "set a timer for ten minutes", "timer 5 minutes",
               "don't let me forget the meeting at 3pm", "in twenty minutes remind me to check the oven"],
    "reminders": ["what reminders do I have", "do I have any alarms", "have I got any alarms coming up"],
    "cancel": ["cancel my alarm", "delete all my reminders", "turn off the timer"],
    "find": ["where is my essay", "find my CV", "where did I save the budget"],
    "list": ["what's in my downloads", "show me my downloads"],
    "latest": ["open my latest download", "what's my newest file"],
    "projects": ["what are my projects", "what am I working on"],
    "worked": ["what did I work on yesterday"],
    "screen": ["scroll down", "what windows are open", "switch to chrome", "go to workspace 3", "press escape",
               "click save", "make this full screen", "type hello world", "what windows do I have open"],
    "circle:total": ["circle the word total", "circle for me the text total on this page",
                     "find the word total and highlight it"],
}
#: Too loose for a pattern: the translating call must at least be made.
TRANSLATED = ["I can barely hear this", "I need to be up by six tomorrow", "that song again, but quieter",
              "get rid of that alarm I made", "can you do something about the brightness",
              "is anything set for tonight"]
ANSWERED = {
    "local-clock": ["what time is it", "what's the date", "what day is it today", "what's the time now"],
    "local-workings": ["what's 15 percent of 80", "how many days until christmas", "what time is it in london",
                       "12 times 12", "convert 10 miles to km"],
    "local-intent": ["what can you do"],
}
CHAT = ["how are you", "tell me a joke", "what do you think about pineapple on pizza", "I'm tired",
        "who won the 2018 world cup", "should I learn rust or go", "what does volume mean in maths",
        "open source is great isn't it", "I need to find myself", "the word is love"]


@pytest.fixture
def her(config, monkeypatch):
    config.raw["desk"] = {"enabled": True, "screen": True}
    config.raw["nus_pointer"] = {"enabled": True}
    d = Daemon(config)
    d.did, d.models = [], []
    d.desk.desktop.app = lambda name: {
        "spotify": ("spotify", "Spotify"), "chrome": ("google-chrome", "Chrome")}.get(name.lower())
    d.desk._do = lambda step: d.did.append(step.kind) or Result("OK.")
    d.desk.file_question = lambda text: None
    monkeypatch.setattr(sight, "circle", lambda words, *a, **k: (d.did.append(f"circle:{words}"), (True, "There."))[1])

    async def generate(prompt, **_):
        d.models.append("translate" if prompt.startswith("You turn what someone said") else "chat")
        return SimpleNamespace(text='{"commands": [], "ask": ""}' if d.models[-1] == "translate" else "Hm.",
                               model="test", fixture=None)

    async def point(query, **_):
        d.did.append("point")
        return SimpleNamespace(pointed=False, reply="-", target_name="", as_receipt=dict)

    d._generate, d._execute_point = generate, point
    yield d
    d.store.close()


def each(table):
    return [pytest.param(want, said, id=said) for want, many in table.items() for said in many]


@pytest.mark.parametrize("want, said", each(AT_ONCE))
async def test_done_without_a_model(her, want, said):
    reply = await her._ask({"text": said, "speak": False})
    assert (her.did, her.models) == ([want], []), reply["reply"]


@pytest.mark.parametrize("said", TRANSLATED)
async def test_loose_ones_are_translated(her, said):
    await her._ask({"text": said, "speak": False})
    assert "translate" in her.models or her.did


@pytest.mark.parametrize("via, said", each(ANSWERED))
async def test_facts_come_from_code(her, via, said):
    reply = await her._ask({"text": said, "speak": False})
    assert reply["via"] == via and not her.models and not her.did


@pytest.mark.parametrize("said", CHAT)
async def test_talk_stays_talk(her, said):
    reply = await her._ask({"text": said, "speak": False})
    assert not her.did and her.models[-1:] == ["chat"], reply["reply"]


@pytest.mark.parametrize("quick, asked", [(("volume up", "fast"), 0), (None, 1)])
async def test_the_quick_model_translates_and_gemini_is_the_backup(her, quick, asked):
    class Quick:
        async def at_once(self, prompt):
            return ('{"commands": ["volume up"], "ask": ""}', "fast") if quick else None

    her._translator = Quick()
    her.config = dataclasses.replace(her.config, gemini_mode="live")
    done = await her._pick_for("I can barely hear this song", [], offline=False)
    assert her.models.count("translate") == asked
    assert (done is not None) == bool(quick)


@pytest.mark.parametrize(("asked", "answer"), [
    ("remind me what day christmas was on", "Friday, December 25."), ("what day was christmas", "Friday, December 25."),
    ("what day is christmas next year", "Saturday, December 25, 2027."), ("what day of the week is new year's day", "Friday, January 1, 2027."),
    ("when is easter", "Sunday, March 28, 2027."), ("when was easter", "Sunday, April 5."), ("when is good friday", "Friday, March 26, 2027."),
    ("what day is the 14th of february", "Sunday, February 14, 2027."), ("what day was 1 january 2000", "Saturday, January 1, 2000."),
    ("what date is next friday", "Friday, January 1, 2027."), ("what was the date last monday", "Monday, December 21."),
    ("what date was last saturday", "Saturday, December 19."), ("when is boxing day", "Saturday, December 26."),
    ("when is the 29th of february", "Tuesday, February 29, 2028."), ("what day is jamhuri day", "Sunday, December 12, 2027."),
    ("how many days since christmas", "That was yesterday."), ("how many days since 1 january", "359 days. It was on a Thursday."),
    ("how many weeks until 1 march", "9 weeks and 2 days. It's on a Monday."), ("how many days between 3 january and 5 march", "61 days."),
    ("is 2028 a leap year", "Yes."), ("is 2100 a leap year", "No."), ("how many days in february", "28, or 29 in a leap year."),
    ("how many days are in april", "30."), ("what week of the year is it", "Week 52."), ("how many minutes in a day", "1,440 minutes."),
    ("what time will it be in 3 hours", "1:30 PM."), ("how long until midnight", "13 hours and 30 minutes."),
    ("split 4500 between 3", "1,500 each."), ("square root of 144", "12."), ("2 cups in ml", "500 ml."),
    ("how many days until christmas", "364 days. It's on a Saturday.")])
def test_dates_are_worked_out_not_guessed(asked, answer):
    assert workings.solve(asked, datetime(2026, 12, 26, 10, 30).astimezone()) == answer


@pytest.mark.parametrize("asked", [
    "when is my exam", "what day is the party", "when was the war", "what day is it", "when is he coming", "how long until the food is ready",
    "how many days since we talked", "when is the 31st of february", "what day works for you", "split the bill", "when is lunch",
    "what day was the best", "how many days in a row", "when did christmas start", "divide 5 by 0", "how many weeks in lbs", "when was nairobi founded"])
def test_other_questions_are_not_dates(asked):
    assert workings.solve(asked, datetime(2026, 12, 26, 10, 30).astimezone()) is None
