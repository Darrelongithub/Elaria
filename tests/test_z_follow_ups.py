"""The turn after: "and eggs", "take it off", and never "done" for something not done."""
import time

import pytest

from assistant import handy
from assistant.honesty import honest_reply
from assistant.persona import character_note, without_filler


@pytest.mark.parametrize(("said", "want"), [
    ("and eggs", ("add", ["eggs"])), ("and some brown sugar", ("add", ["brown sugar"])), ("also milk and tea", ("add", ["milk", "tea"])), ("add rice", ("add", ["rice"])),
    ("take bread off it", ("off", ["bread"])), ("remove the bread", ("off", ["bread"])), ("take the bread off the list", ("off", ["bread"])),
    ("add salt to it", ("add", ["salt"])), ("put salt on there too", ("add", ["salt"])), ("what's on it", ("read", None)), ("clear it", ("clear", None))])
def test_right_after_a_list(said, want):
    do, args = handy.follow_up(said, "shopping", True, True)
    assert (do, args.get("what"), args["list"]) == (*want, "shopping")


@pytest.mark.parametrize("said", ["and you", "and then what", "and tomorrow", "and what's the time", "also remind me to call mum", "eggs", "how are you", "and how old is he",
                                  "also open youtube", "and that's it", "add a reminder", "remove it", "and I'm tired", "thanks"])
def test_not_about_the_list(said):
    assert handy.follow_up(said, "shopping", True, True) is None


def test_it_is_the_list_only_straight_after():
    assert handy.follow_up("clear it", "shopping", False, True) is None and handy.follow_up("and eggs", "shopping", False, True) is None
    assert handy.follow_up("and eggs", "shopping", True, False) is None
    assert handy.follow_up("take eggs off the list", "test", False, False) == ("off", {"list": "test", "what": ["eggs"]})


def test_a_whole_conversation_about_a_list(tmp_path):
    lists = handy.Lists(tmp_path / "l.json")
    from assistant.desk import Desk
    d = Desk.__new__(Desk)
    d._list_last = ("test", "add", time.monotonic(), True)
    d.screen = None
    d.whatsapp = None
    assert d._parse_one("and eggs").args == {"do": "add", "list": "test", "what": ["eggs"]}
    assert d._parse_one("take bread off it").args == {"do": "off", "list": "test", "what": ["bread"]}
    assert d._parse_one("add milk to my list").args["list"] == "test"
    assert d._parse_one("add milk to my shopping list").args["list"] == "shopping"
    d._list_last = ("test", "add", time.monotonic() - 700, True)
    assert d._parse_one("add milk to my list").args["list"] == "shopping"
    assert lists.read("test")


@pytest.mark.parametrize(("asked", "reply"), [("take bread off it", "Done, bread's gone."), ("take that away", "Done."), ("hook up my printer", "Okay, all done.")])
def test_done_is_never_said_for_nothing(asked, reply):
    got = honest_reply(reply, asked)
    assert got["changed"] and "one" not in got["text"].lower().split()[:1]


@pytest.mark.parametrize(("asked", "reply"), [("are you done", "Done."), ("i finished my essay", "Nice, that's a big one off the pile."), ("how do i know a steak is cooked", "When it's done, it springs back.")])
def test_ordinary_uses_of_done_stay(asked, reply):
    assert not honest_reply(reply, asked)["changed"]


def test_filler_goes_and_answers_stay():
    assert without_filler("Bell died at seventy-five. I'm right here with you, Sam.") == "Bell died at seventy-five."
    assert without_filler("I'm right here with you.") == "I'm right here with you."
    text = "Line one.\nLine two."
    assert without_filler(text) == text


def test_an_idea_is_not_measured_against_old_ones():
    assert "on its own merits" in character_note({"voice": {}}, None)


@pytest.mark.parametrize(("said", "job"), [
    ("i want to build an app that splits bills with friends", False), ("i'm thinking of making a website for my shop", False), ("so i wanna write a story about mars", False),
    ("i might make a plan for the week", False), ("i want you to build an app that splits bills", True), ("i want to write an essay on whales so can you draft it", True),
    ("i would like a report on whales, make me a report on whales", True), ("build an app that splits bills", True), ("i want to build a website, please make a page for it", True)])
def test_an_idea_is_not_an_order(said, job):
    from assistant import helper
    assert helper.is_job(said) is job


@pytest.mark.parametrize(("said", "heavy"), [
    ("how old was he when he died", False), ("and when he died", False), ("where was she when she died", False), ("he died", True), ("my brother is in hospital", True),
    ("he died and i don't know what to do", True), ("how do i cope now that he died", True), ("she just died", True)])
def test_history_is_not_grief(said, heavy):
    from assistant.persona import reads_heavy
    assert reads_heavy(said) is heavy


@pytest.fixture
def real(tmp_path):
    from test_z_reminders import NOW, Desk, Desktop, Store, _Config
    heard = {"v": 30}

    def run(argv, *_a, **_k):
        if argv[:2] == ["wpctl", "set-volume"]:
            heard["v"] = int(argv[3].rstrip("%"))
        return 0, f"Volume: {heard['v'] / 100:.2f}" if argv[:2] == ["wpctl", "get-volume"] else ""
    made = Desk(_Config(tmp_path), Store(tmp_path / "t.db"), home=tmp_path, now=lambda: NOW, desktop=Desktop(run=run, app_dirs=[]))
    made.heard = heard
    yield made
    made.store.close()


def test_a_change_of_mind_about_the_volume(real):
    for said, level in (("set the volume to 30", 30), ("a bit louder", 40), ("a bit more", 50), ("set it back to 30", 30), ("a little quieter", 20), ("back to 45", 45)):
        assert real.handle(said).ok, said
        assert real.heard["v"] == level, said
    real.handle("what time is it in general")
    assert real.parse("a bit more") is None          # something else was said in between


def test_a_change_of_mind_about_a_reminder(real):
    import datetime as dt
    real.handle("remind me to drink water in 2 hours")
    before = real.store.reminders()[0]["due"]
    said = real.handle("actually make it 3 hours")
    (left,) = real.store.reminders()
    assert said.ok and left["text"] == "drink water" and left["due"] - before == 3600
    real.handle("change it to 9pm")
    (left,) = real.store.reminders()
    assert dt.datetime.fromtimestamp(left["due"]).hour == 21
    assert real.handle("cancel that").text == "Cancelled: drink water." and not real.store.reminders()


def test_cancel_one_of_the_listed_reminders(real):
    real.handle("remind me to drink water in 2 hours")
    real.handle("remind me to call mum in 3 hours")
    real.handle("what reminders do i have")
    assert real.handle("cancel the water one").text == "Cancelled: drink water."
    assert [r["text"] for r in real.store.reminders()] == ["call mum"]


@pytest.mark.parametrize("said", ["actually i'm tired", "make it funny", "change it", "set it up", "thanks", "actually no", "3 hours is a long time", "cancel my gym membership"])
def test_other_things_said_after_a_reminder(real, said):
    real.handle("remind me to drink water in 2 hours")
    assert (real.parse(said) or [None])[0] is None or real.parse(said)[0].kind not in ("amend", "cancel")


def test_she_only_knows_the_hour_when_it_matters():
    from assistant.persona import clock_note
    assert ":" not in clock_note("tell me a joke") and "local time" in clock_note("should i go to sleep")


def test_close_it_closes_what_was_just_opened(real, monkeypatch):
    monkeypatch.setattr(real, "_opened", lambda name, argv: f"{name} is open.")
    real._do_app("org.kde.kcalc", "KCalc")
    assert real.parse("close it")[0].args["id"] == "org.kde.kcalc"
    real.opened("YouTube", ["youtube"])              # opened later, so "it" is the page
    step = real.parse("close it")[0]
    assert step.kind == "shut" and step.args["name"] == "YouTube"


@pytest.mark.parametrize("said", ["what's on my screen", "what is on my screen right now", "what am i looking at", "what do you see on my screen"])
def test_what_is_on_the_screen(said):
    from assistant import screen
    assert screen.parse(said) == ("front", {})


@pytest.mark.parametrize(("said", "used"), [("tell me a joke", False), ("another one", False), ("who's better messi or ronaldo", False), ("i think you're wrong", False), ("why is the sky blue", False),
                                            ("should i take the job", True), ("i got my exam results", True), ("what do you know about me", True), ("any tips", True)])
def test_what_she_knows_of_him_is_used_only_about_him(tmp_path, said, used):
    from assistant.knows import Knows
    (tmp_path / "knows").mkdir()
    for folder in (tmp_path, tmp_path / "knows"):
        (folder / "about.md").write_text("Keeps bees.")
    k = next(k for k in (Knows(tmp_path / "knows"), Knows(tmp_path)) if k._file("about.md"))
    assert ("Keeps bees" in k.note(said)) is used
