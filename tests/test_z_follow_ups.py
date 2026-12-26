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


@pytest.mark.parametrize(("said", "word"), [("what model are you", "Gemini"), ("elaria, are you chatgpt?", "Gemini"), ("who made you", "You did, Sam."), ("are you recording me", "Google"),
                                            ("do you record everything i say", "Google"), ("are you a robot", "AI")])
def test_what_she_is_comes_from_facts(said, word):
    from assistant.intents import about_herself
    assert word in about_herself(said, "Sam")


@pytest.mark.parametrize("said", ["who made the iphone", "what model is my laptop", "are you listening to music", "are you real mad at me", "are you recording the screen", "what are you doing"])
def test_other_questions_are_not_about_what_she_is(said):
    from assistant.intents import about_herself
    assert about_herself(said, "Sam") is None


@pytest.mark.parametrize(("said", "looks"), [("what if i told you i already know go", False), ("when i said that i was joking", False), ("what did i say about my family", True), ("what do you know about my health", True)])
def test_supposing_is_not_looking_back(tmp_path, said, looks):
    from assistant.knows import Knows
    assert Knows(tmp_path).looks_back(said) is looks


def test_the_weather_goes_on(real, monkeypatch):
    from assistant import weather
    asked = []
    monkeypatch.setattr(weather, "report", lambda what, when, where: asked.append((what, when, where)) or ("ok", True))
    for said in ("is it going to rain tomorrow", "what about sunday", "and in mombasa", "what about the match"):
        real.handle(said)
    assert asked == [("rain", "tomorrow", ""), ("rain", "sunday", ""), ("rain", "sunday", "mombasa")]


def test_add_and_read_back_is_one_request(real):
    said = real.handle("add milk to my test list and tell me what's on it")
    assert "Added milk" in said.text and "On your test list: milk" in said.text


def test_the_first_headline_means_something():
    from assistant import lookup
    page = "".join(f"<item><title>{t} - BBC</title><source url='x'>BBC</source></item>" for t in ("Rain floods the city roads", "Shilling holds against dollar"))
    lookup.news("", feed=lambda u: page)
    assert lookup.headline_meant("tell me more about the first one").endswith("Rain floods the city roads")
    assert lookup.headline_meant("what's the third one") is None and lookup.headline_meant("tell me more") is None


@pytest.mark.parametrize(("said", "on"), [("who scored", True), ("and when was it", True), ("why", True), ("how old is he", True), ("how tall is mount kenya", False), ("who are you", False),
                                          ("what's my name", False), ("tell me a joke", False), ("what time is it", False)])
def test_a_question_that_leans_on_the_last_lookup(said, on):
    from assistant import lookup
    got = lookup.goes_on(said, "who won the final")
    assert (got is not None) is on and (not on or got.endswith("(who won the final)"))


def test_an_offer_to_look_it_up_is_dropped_after_an_answer():
    assert without_filler("It's 5,199 meters. You can ask me to look up the height in feet if you need it.") == "It's 5,199 meters."
    kept = "I can't check that now. You can ask me to look up the score."
    assert without_filler(kept) == kept


async def test_the_first_thing_asked_comes_from_the_history(config):
    from assistant.daemon import Daemon
    d = Daemon(config)
    d.sessions.append("user", "is it raining")
    d.sessions.append("user", "play music")
    assert "is it raining" in d._first_asked("what was the first thing i asked you today")
    assert "play music" in d._first_asked("What was the last thing I said?")
    assert d._first_asked("what was the first thing") is None
    d.store.close()


@pytest.mark.parametrize(("said", "job"), [("remind me what i said about the chapters", False), ("can you remind me who won", False), ("remind me when to leave in 20 minutes", True)])
def test_remind_me_what_is_a_question(said, job):
    from assistant import tooluse
    assert tooluse.sounds_like_a_job(said) is job


@pytest.mark.parametrize(("said", "goal"), [("use it in a sentence", False), ("use that and explain", False), ("in the calculator, work out 12 times 9", True)])
def test_it_is_not_a_window(said, goal):
    from assistant import screen
    assert bool(screen._GOAL.match(said)) is goal


def test_a_number_nobody_said_is_not_learned(tmp_path):
    from assistant.learned import Learned
    from assistant.workings import in_figures
    made = Learned(tmp_path / "learned.json")
    for _ in range(3):
        made.picked("bump it up some", ["volume 30"])
        made.picked("sound at thirty", ["volume 30"])
    assert made.known("bump it up some") is None
    assert "30" in in_figures("sound at thirty") and made.known("sound at thirty") == ["volume 30"]


async def test_a_lookup_is_leaned_on_only_by_the_next_turn(config):
    from assistant.daemon import Daemon
    d = Daemon(config)
    d._looked_up = (time.monotonic(), "who is the president: X.")
    await d._ask({"text": "what time is it", "speak": False})
    assert d._looked_up[1] == ""
    d.store.close()


def test_writing_a_message_is_not_sending_one():
    from assistant.honesty import limits_note
    assert "reply with the message itself" in limits_note(frozenset({"files"}))


@pytest.mark.parametrize(("said", "words"), [
    ("write him a message for me", True), ("make it nicer", True), ("make it a bit more formal", True), ("draft an apology to my teacher for being late", True), ("can you write a caption for a sunset photo", True),
    ("write him a message and send it", False), ("whatsapp mum I'm late", False), ("make it louder", False), ("make it 3 hours", False), ("write an essay on whales", False), ("make a website", False)])
def test_asked_for_words(said, words):
    from assistant import tooluse
    assert tooluse.words_only(said) is words


def test_close_it_means_the_folder_just_opened(real, tmp_path, monkeypatch):
    (tmp_path / "Trips").mkdir(exist_ok=True)
    open_now, ran = {"0xa1"}, []

    class Screen:
        made = []

        def folder_opener(self): return "dolphin"
        def windows(self): return set(open_now)
        def launch(self, argv):
            ran.append(argv)
            open_now.add("0xb2")
            self.made = ["0xb2"]
            return ""

        def close(self, windows):
            open_now.difference_update(windows)
            return 0

    monkeypatch.setattr(real, "desktop", Screen())
    assert real._do_path(str(tmp_path / "Trips"), "Trips").text == "Trips is open."
    step = real.parse("close it")[0]
    assert ran == [["dolphin", str(tmp_path / "Trips")]] and step.kind == "close_shown"
    assert real._do_close_shown(**step.args) == "Trips is closed." and open_now == {"0xa1"}
    assert real._file_last is None


def test_a_terminal_is_not_a_place_to_see_a_folder(monkeypatch):
    from assistant.desk import Desktop

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/thunar" if name == "thunar" else None)
    assert Desktop(run=lambda *a: (0, "kitty-open.desktop"), app_dirs=[]).folder_opener() == "thunar"
    assert Desktop(run=lambda *a: (0, "org.gnome.Nautilus.desktop"), app_dirs=[]).folder_opener() == "xdg-open"


def test_a_page_of_blanks_does_not_hold_her_up(real):
    import time

    began = time.perf_counter()
    for start in ("next", "move", "tell"):
        real.parse(start + " " * 9000 + "x")
    assert real.parse("open " + "a" * 5000) is None and time.perf_counter() - began < 1


@pytest.mark.parametrize("said", ["remind me at 5pm and 6pm to stretch", "remind me to stretch at 5pm and at 6pm"])
def test_two_times_are_two_reminders(real, said):
    real.handle(said)
    held = real.store.reminders()
    assert [r["text"] for r in held] == ["stretch", "stretch"] and held[1]["due"] - held[0]["due"] == 3600
