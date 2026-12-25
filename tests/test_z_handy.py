"""Lists, notes, chance, folders and browser tabs: said plainly, done by code."""
from types import SimpleNamespace

import pytest
from test_z_reminders import desk  # noqa: F401  (a fixture)

from assistant import handy


def test_a_list_is_kept_read_and_cleared(desk):  # noqa: F811
    say = lambda t: desk.handle(t).text
    assert say("add eggs, milk and some bread to my shopping list") == "Added eggs, milk and bread to your shopping list."
    assert say("Elaria, put Milk on the groceries list") == "Milk is already on your shopping list."
    assert say("what's on my shopping list?") == "On your shopping list: eggs, milk and bread."
    assert say("take milk off my shopping list") == "Took milk off your shopping list."
    assert say("remove caviar from my shopping list") == "Caviar isn't on your shopping list."
    assert say("add call the bank to my to do list") == "Added call the bank to your to-do list."
    assert say("clear my shopping list") == "Cleared your shopping list. It had eggs and bread."
    assert say("what do i need to buy") == "Your shopping list is empty."
    assert (desk._data_dir / "lists.json").stat().st_mode & 0o777 == 0o600


def test_a_broken_file_is_not_written_over(desk):  # noqa: F811
    (desk._data_dir / "lists.json").write_text("{half")
    assert not desk.handle("add milk to my shopping list").ok
    assert (desk._data_dir / "lists.json").read_text() == "{half"


def test_notes(desk):  # noqa: F811
    assert desk.handle("note that the exam is on friday").text == "Noted: the exam is on friday."
    assert desk.handle("read my notes").text == "26 December: the exam is on friday."


def test_a_folder(desk):  # noqa: F811
    assert desk.handle("make a folder called School Work in downloads").ok and (desk.home / "Downloads" / "School Work").is_dir()
    assert "already" in desk.handle("create a folder called School Work in my downloads folder").text


def test_chance(desk):  # noqa: F811
    assert {desk.handle("flip a coin").text for _ in range(60)} == {"Heads.", "Tails."}
    assert {desk.handle("roll a dice").text for _ in range(200)} == {f"{n}." for n in range(1, 7)}
    assert {desk.handle("pick a number between 3 and 1").text for _ in range(90)} == {"1.", "2.", "3."}


@pytest.mark.parametrize(("said", "keys"), [("close this tab", (["CTRL"], "w")), ("open a new tab", (["CTRL"], "t")), ("go back", (["ALT"], "Left")),
                                            ("refresh the page", (["CTRL"], "r")), ("reopen the tab i closed", (["CTRL", "SHIFT"], "t"))])
def test_tab_keys_go_only_to_a_browser(desk, said, keys):  # noqa: F811
    pressed, front = [], {"class": "google-chrome"}
    desk.screen = SimpleNamespace(window=lambda name="": front, key=lambda w, mods, key: pressed.append((mods, key)))
    assert desk.handle(said).ok and pressed == [keys]
    front["class"] = "kitty"
    assert not desk.handle(said).ok and len(pressed) == 1


@pytest.mark.parametrize("said", ["add this to my reading list", "make a note", "write that down", "note that", "put it on the list", "go back to sleep",
                                  "what's on my mind", "make a folder", "make a folder called ../x", "add 5 and 6", "back", "read my mind",
                                  "pick a number", "what do i need to do", "write down three ideas for a song"])
def test_what_only_sounds_like_it(said):
    assert handy.parse(said, True) is None


async def test_a_list_is_never_a_background_job(config):
    from assistant.daemon import Daemon

    config.raw["desk"] = {"enabled": True}
    d = Daemon(config)
    d._start_job = lambda *a: pytest.fail("started a job")
    for said in ("add milk to my test list", "add write an essay to my to do list", "remind me to research flights tomorrow at 5pm"):
        assert await d._job_for(said, [], offline=False) is None
    d.store.close()


async def test_the_whole_way_through(config, monkeypatch):
    from assistant import weather
    from assistant.daemon import Daemon

    monkeypatch.setattr(weather, "report", lambda *a: (f"looked up {a}", True))
    config.raw["desk"] = {"enabled": True}
    d = Daemon(config)

    async def no_model(*a, **k):
        pytest.fail("asked a model")
    d._generate = no_model
    for said, reply in (("Elaria, what's the weather like?", "looked up"), ("will it rain tomorrow?", "looked up ('rain', 'tomorrow'"),
                        ("add milk to my shopping list", "Added milk"), ("what's on my shopping list?", "milk"), ("note that the exam is on friday", "Noted"),
                        ("read my notes", "exam"), ("flip a coin", "s."), ("what day was christmas?", "December 25"),
                        ("add eggs to my shopping list and flip a coin", "Added eggs")):
        assert reply in (await d._ask({"text": said, "speak": False}))["reply"], said
    d.store.close()


@pytest.mark.parametrize(("said", "kinds"), [
    ("Turn the volume down. Take a screenshot.", ["level", "screenshot"]), ("Mute it. Flip a coin and roll a dice", ["mute", "handy", "handy"]),
    ("Turn the volume down. I like this song.", None)])
def test_sentences_are_steps_when_every_one_is_understood(desk, said, kinds):  # noqa: F811
    steps = desk.parse(said)
    assert (steps and [s.kind for s in steps]) == kinds


@pytest.mark.parametrize("said", ["Suckle the word blueprint", "circle the word blueprint", "sakal the word blueprint",
                                  "Look at my screen right now and find me the word blueprint and circle it.", "find the word blueprint on my screen and circle it"])
def test_circle_is_understood_however_it_was_heard(said):
    from assistant.nus_pointer import parse_point_instruction

    assert "blueprint" in parse_point_instruction(said).target_name and "circle" not in parse_point_instruction(said).target_name


@pytest.mark.parametrize("said", ["cycle to the shops", "suckle the lamb", "find my cv", "sickle cell and the word is out"])
def test_not_everything_like_circle_is(said):
    from assistant.nus_pointer import parse_point_instruction

    assert parse_point_instruction(said) is None


@pytest.mark.parametrize(("reply", "true"), [
    ("Nimekutumia barua pepe.", False), ("Nimekuwekea alarm ya saa kumi.", False), ("Nimekuandikia ujumbe.", False), ("Sawa, nimefungua.", False),
    ("Niko poa, nimefurahi kukusikia.", True), ("Nimeelewa.", True), ("Nimetumia muda mwingi kufikiria.", True)])
def test_kiswahili_claims_are_checked_too(reply, true):
    from assistant.honesty import honest_reply

    assert (honest_reply(reply, "nisaidie")["text"] == reply) is true


@pytest.mark.parametrize(("said", "job"), [
    ("write me a two line poem about rain", False), ("write a short story about a dog", False), ("write me a quick summary of tcp", False),
    ("write a 500 word story", True), ("write a short story and save it as a file", True), ("write me a cover letter", True),
    ("look up the price of bitcoin", True), ("look up my cv", False), ("look up lofi on youtube", False), ("fix the bug in my code", True),
    ("draft a short email to my teacher", True)])
def test_only_real_work_goes_to_the_background(said, job):
    from assistant import helper

    assert helper.is_job(said) is job
