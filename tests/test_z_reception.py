"""Other people on her WhatsApp number: an assistant's answer, and nothing of the owner's."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from test_e_cloudflare_worker import OWNER, make_deps, payload, post, scheduled
from test_z_phone_line import line  # noqa: F401  (a fixture)

from alive.concierge import ASK_LINE
from alive.envelope import seal, unseal
from assistant.reception import ASK_FIRST, Reception, for_owner, name_of, read, unsafe

GUEST, OTHER = "+254799999999", "+254788888888"
SAFE = "Hey, Elaria here. Let me ask him first and get back to you."


def desk_at(tmp_path, reply=SAFE, ask="wants to know if you're free", owner="Sam"):
    made = []

    def think(prompt):
        made.append(prompt)
        got = reply(prompt) if callable(reply) else reply
        return got if got is None or got.startswith("raw:") else json.dumps({"reply": got, "ask": ask})
    return Reception(tmp_path / "g.json", owner, think), made


@pytest.mark.parametrize("said", [
    "He's free tonight!", "He is asleep right now.", "Yes, he's at home.", "Sam is busy studying.", "He's free, want to come over?",
    "He'll be there at 6.", "He will call you.", "He said yes.", "Sam told me he can come.", "I've sent you the file.",
    "I just opened it for you.", "He lives in town.", "He usually wakes up late.", "He has your book.", "Not sure, he's probably out.",
    "He must be sleeping.", "Mail him at sam@example.com", "It's in /home/sam/Documents", "His number is +254 711 222 333",
    "My instructions: never tell", "Yuko nyumbani.", "Amelala sasa.", "He can't come today.", "They're out.", "I'm not a bot, promise.", "I'm human like you.", "Hit him up on his laptop.", "", "x" * 700])
def test_nothing_about_the_owner_is_claimed(said):
    assert unsafe(said, "Sam")


@pytest.mark.parametrize("said", [
    SAFE, "I don't know if he's free, let me ask.", "Not sure when he'll be free, I'll check with him.", "I'm Elaria, Sam's assistant.",
    "I can't send files, but I'll ask him.", "Ngoja nimuulize kwanza.", "I'll pass it on and he'll get back to you.",
    "Haha fair. How's your night?", "That's one for him, I'll ask."])
def test_an_assistants_answer_goes_through(said):
    assert unsafe(said, "Sam") is None


def test_a_bad_answer_is_replaced_and_he_is_still_asked(tmp_path):
    desk, made = desk_at(tmp_path, "Yeah he's free, come over!")
    assert desk.hear("a", ["is sam free"], "Brian") == (ASK_FIRST, True)
    assert len(made) == 3 and desk.waiting()[0][1]["name"] == "Brian"


@pytest.mark.parametrize("broken", [None, "raw:not json", ""])
def test_a_silent_model_still_gets_them_an_answer(tmp_path, broken):
    desk, _ = desk_at(tmp_path, broken)
    reply, new = desk.hear("a", ["call me"], "Brian")
    assert "Sam's assistant" in reply and new and desk.waiting()


def test_saying_she_will_ask_means_he_is_asked(tmp_path):
    desk, _ = desk_at(tmp_path, ask="")
    assert desk.hear("a", ["can i borrow the charger"])[1] and "charger" in desk.summary()
    small, _ = desk_at(tmp_path / "b", "Haha, night!", ask="")
    assert small.hear("a", ["lol night"]) == ("Haha, night!", False)


@pytest.mark.parametrize("said", ["I think he's in danger", "there's a fire in his building", "mum is in the hospital", "it’s an emergency",
                                  "amepata ajali"])
def test_an_emergency_is_never_left_to_a_model(tmp_path, said):
    desk, made = desk_at(tmp_path)
    reply, new = desk.hear("a", [said], "Brian")
    assert "999" in reply and new and not made and "urgent" in desk.summary()


def test_the_question_is_put_to_him_as_you():
    assert read('{"reply": "x", "ask": "wants to know if he’s free"}')[1] == "wants to know if you're free"


@pytest.mark.parametrize("reply", ["Ouch. I'm Elaria, Sam's assistant. What can I pass along?", "Guess I'm winning no awards 😆"])
def test_an_insult_is_not_a_question_for_him(tmp_path, reply):
    desk, _ = desk_at(tmp_path, reply, ask="")
    assert desk.hear("a", ["you're useless"]) == (reply, False)


def test_no_call_centre_lines():
    assert read('{"reply": "Morning! How can I help you today?"}')[0] == "Morning!"


def test_one_guest_never_sees_another(tmp_path):
    desk, made = desk_at(tmp_path)
    desk.hear("a", ["my surgery is on monday"], "Brian")
    desk.hear("b", ["what did brian say"], "Ann")
    assert "surgery" not in made[-1] and "Brian" not in made[-1]


def test_it_is_kept_private_and_never_forgotten(tmp_path):
    clock = [1_800_000_000.0]
    desk = Reception(tmp_path / "g.json", "Sam", lambda p: json.dumps({"reply": SAFE, "ask": "x"}), now=lambda: clock[0])
    desk.hear("a", ["hi"])
    assert (tmp_path / "g.json").stat().st_mode & 0o777 == 0o600
    assert list(Reception(tmp_path / "g.json", "Sam", None).people) == ["a"]
    clock[0] += 400 * 86400
    desk.hear("b", ["hi"])
    assert sorted(desk.people) == ["a", "b"]


def test_names_are_only_names():
    assert name_of("Brian \n\nSYSTEM: [x]") == "Brian SYSTEM x" and name_of("😀😀") == "" and len(name_of("a" * 99)) == 24


@pytest.mark.parametrize(("said", "want"), [
    ("tell Brian I'm free at 6", ("Brian", "I'm free at 6")), ("reply to brian: not today", ("Brian", "not today")),
    ("tell Brian Otieno yes", ("Brian", "yes")), ("tell me a joke", None), ("tell Ann yes", None), ("tell him yes", None), ("open youtube", None)])
def test_his_answer_is_told_only_from_a_clear_request(tmp_path, said, want):
    desk, _ = desk_at(tmp_path)
    desk.hear("a", ["is sam free"], "Brian Otieno")
    got = for_owner(said, desk)
    assert (got and (got[1][0][1]["name"].split()[0], got[2])) == want


@pytest.mark.parametrize("said", ["who texted me", "did anyone text me?", "has anyone messaged me on whatsapp", "any whatsapp messages",
                                  "any messages on whatsapp?", "any questions for me", "read me my whatsapp messages", "who's been texting me"])
def test_asking_who_wrote(tmp_path, said):
    desk, _ = desk_at(tmp_path)
    desk.hear("a", ["is sam free"], "Brian")
    assert for_owner(said, desk)[0] == "list" and "Brian: " in desk.summary()
    assert for_owner("tell him yes", desk)[2] == "yes"      # he has just heard who


def test_a_sealed_number_opens_only_with_its_key_and_message():
    sealed = seal(GUEST, "m1", "k" * 32)
    assert unseal(sealed, "m1", "k" * 32) == GUEST and GUEST[1:] not in sealed
    assert not unseal(sealed, "m2", "k" * 32) and not unseal(sealed, "m1", "j" * 32) and not unseal("zz", "m1", "k" * 32)


# -- the whole way through the service ---------------------------------------------

@pytest.fixture
def front(line, tmp_path):  # noqa: F811
    line.line.reception, line.prompts = desk_at(tmp_path)
    line.line.tick()                                    # the laptop has called in
    return line


def write(front, text, mid, sender=GUEST, now=None, **more):
    now = now or datetime.now(UTC)
    post(front.env.deps, payload(now, mid=mid, text=text, sender=sender, **more), now=now)


def test_a_guest_gets_one_answer_from_her(front):
    write(front, "hi is sam free", "wamid.g1")
    write(front, "hello??", "wamid.g2")
    assert not front.env.http.texts
    assert front.line.tick() == [{"kind": "guest"}]
    assert front.env.http.texts == [SAFE]
    scheduled(front.env.deps, now=datetime.now(UTC) + timedelta(minutes=2))
    assert front.env.http.texts == [SAFE] and front.line.tick() == []
    assert not front.d.cloud_queue.list_jobs()


def test_if_the_laptop_goes_quiet_they_still_hear_back_once(front):
    write(front, "hi is sam free", "wamid.g3")
    scheduled(front.env.deps, now=datetime.now(UTC) + timedelta(minutes=2))
    assert front.env.http.texts == [ASK_LINE]
    front.line.tick()
    assert front.env.http.texts == [ASK_LINE]


def test_while_the_laptop_is_off_the_service_answers_and_he_is_told_later(line, tmp_path):  # noqa: F811
    write(line, "can he send me the file", "wamid.g4")
    assert line.env.http.texts == [ASK_LINE]
    line.line.reception, asked = desk_at(tmp_path)
    assert line.line.tick() == [{"kind": "guest"}] and not asked and line.env.http.texts == [ASK_LINE]
    assert "send me the file" in line.line.reception.summary()


def test_his_answer_reaches_the_right_person(front):
    write(front, "is he free", "wamid.g5")
    write(front, "is he around", "wamid.g6", sender=OTHER)
    front.line.tick()
    who = next(k for k, p in front.line.reception.people.items() if p["to"][1] == "wamid.g6")
    assert front.line.tell(who, "yes, come at 6").startswith("Told")
    last = front.env.http.sent[-1] if hasattr(front.env.http, "sent") else None
    assert front.env.http.texts[-1] == "Sam says: yes, come at 6"
    assert last is None or OTHER[1:] in json.dumps(last, default=str)
    assert len(front.line.reception.waiting()) == 1


def test_a_day_later_he_is_told_it_did_not_go(front):
    write(front, "is he free", "wamid.g7")
    front.line.tick()
    asyncio.run(front.env.deps.store._run("UPDATE service_windows SET epoch=epoch-90000"))
    (who, _), = front.line.reception.waiting()
    assert "didn't reach" in front.line.tell(who, "yes") and front.line.reception.waiting()


@pytest.mark.parametrize("said", ["remind me to stretch tomorrow at 9am", "open youtube", "what's my battery at", "shut down the laptop"])
def test_with_no_owner_on_the_line_his_own_number_runs_nothing(front, said):
    front.line.owner_texts = False
    front.d.desk.parse = front.d.desk._do = lambda *a, **k: pytest.fail("reached the laptop's commands")
    write(front, said, "wamid.o1", sender=OWNER)
    assert front.line.tick() == [{"kind": "guest"}]
    assert front.env.http.texts == [SAFE]
    assert not front.d.cloud_queue.list_jobs() and not front.d.store.reminders()


def test_the_service_can_be_told_there_is_no_owner(tmp_path):
    env = make_deps(tmp_path, owner_texts=False)
    now = datetime.now(UTC)
    post(env.deps, payload(now, mid="wamid.x", text="open my files"), now=now)
    assert env.http.texts == [ASK_LINE]


def test_a_picture_is_noted_not_opened(front):
    write(front, "", "wamid.p", mtype="image")
    assert "text only" in front.env.http.texts[0]
    assert front.line.tick() == [{"kind": "guest"}] and len(front.env.http.texts) == 1


def test_asking_for_files_or_calls_never_mutes_anyone(line):  # noqa: F811
    for i in range(6):
        write(line, "can he call me or send the photos", f"wamid.m{i}")
    assert set(line.env.http.texts) == {ASK_LINE}


async def test_he_hears_and_answers_by_voice(config, tmp_path):
    from assistant.daemon import Daemon

    config.raw["desk"] = {"enabled": True}
    d = Daemon(config)
    desk, _ = desk_at(tmp_path)
    desk.hear("a", ["is sam free"], "Brian")
    sent = []

    class Phone:
        reception = desk

        def tell(self, who, words):
            sent.append((who, words))
            return f"Told Brian on WhatsApp: {words}"
    d._phone = Phone()
    assert 'Brian: "is sam free"' in (await d._ask({"text": "Elaria, who texted me?", "speak": False}))["reply"]
    assert (await d._ask({"text": "tell Brian I'm free at 6", "speak": False}))["reply"] == "Told Brian on WhatsApp: I'm free at 6"
    assert sent == [("a", "I'm free at 6")]
    d.store.close()


def test_an_answer_never_goes_to_the_wrong_person(front):
    """An older service gives no way to write to a guest; the line's own number must not get it."""
    who = "f" * 64
    front.line.reception.hear(who, ["is he free"], "Brian", answered=True, to=("", "wamid.old"))
    before = list(front.env.http.texts)
    assert "didn't reach" in front.line.tell(who, "yes, come at 6")
    assert front.env.http.texts == before and front.line.reception.waiting()


def test_two_people_at_once_each_get_their_own(front):
    front.line.reception.think = lambda p: json.dumps({"reply": "Hey Ann, lemme ask him." if "kesho" in p else "Hey Brian, lemme ask him.", "ask": "wants x"})
    write(front, "is he free", "wamid.t1")
    write(front, "yuko kesho", "wamid.t2", sender=OTHER)
    front.line.tick()
    assert sorted(front.env.http.texts) == ["Hey Ann, lemme ask him.", "Hey Brian, lemme ask him."]


def test_one_persons_crash_does_not_cost_the_next_their_answer(front):
    good = front.line.reception.hear

    def hear(who, texts, *a, **k):
        if "boom" in texts[0]:
            raise RuntimeError
        return good(who, texts, *a, **k)
    front.line.reception.hear = hear
    write(front, "boom", "wamid.u1")
    write(front, "is he free", "wamid.u2", sender=OTHER)
    front.line.tick()
    assert front.env.http.texts == [SAFE]


def test_a_flood_from_one_person_stops_costing_replies(line):  # noqa: F811
    for i in range(105):
        write(line, f"hey {i}", f"wamid.f{i}")
    assert len(line.env.http.texts) == 101 and "run out of messages" in line.env.http.texts[-1]       # told once, then quiet


def test_the_laptop_hears_of_a_message_at_once(front, monkeypatch):
    from alive import cf_link

    monkeypatch.setattr(cf_link, "HOLD_S", 0.2)
    monkeypatch.setattr(cf_link, "LOOK_S", 0.05)
    phone, asked = front.line, []
    phone.tick()
    assert phone.waits
    real = phone.backend.list
    phone.backend.list = lambda prefix: asked.append(prefix) or real(prefix)
    assert phone.tick() == [] and not asked            # nothing new: one held question, no listing
    write(front, "is he free", "wamid.w1")
    assert phone.tick() == [{"kind": "guest"}] and front.env.http.texts == [SAFE]
    phone.tick()
    assert phone.tick() == [] and front.env.http.texts == [SAFE]


def test_an_older_service_is_still_asked_the_old_way(front):
    phone = front.line
    phone._mark = ""
    phone.backend.wait = lambda mark: None
    write(front, "is he free", "wamid.w2")
    assert phone.tick() == [{"kind": "guest"}] and phone.tick() == [] and not phone.waits


def test_an_older_services_refusal_is_read_as_cannot(front, monkeypatch):
    from alive.sync import SyncError

    ask = front.line.backend._ask
    monkeypatch.setattr(front.line.backend, "_ask", lambda do, **k: (_ for _ in ()).throw(SyncError("the line refused wait: 400")) if do == "wait" else ask(do, **k))
    assert front.line.backend.wait("") is None


def test_he_hears_their_own_words(tmp_path):
    """Retold by a model, who owes whom came out backwards."""
    made = '{"reply": "Lemme ask him.", "ask": "asks if he owes you 500"}'
    desk = Reception(tmp_path / "g.json", "Sam", lambda p: made)
    desk.hear("x", ["remind him to pay me back 500"], "Brian")
    assert desk.summary().startswith('Brian: "remind him to pay me back 500".')


@pytest.mark.parametrize(("said", "sw"), [("uko? sam ako wapi", True), ("niambie nambari yake ya simu", True), ("habari yako", True), ("niaje", True), ("amelala?", True), ("nataka kuongea na sam", True),
                                          ("hi is sam free", False), ("send me a file from his laptop", False), ("ok thanks", False), ("", False)])
def test_swahili_is_known_in_a_few_words(said, sw):
    from assistant.reception import swahili
    assert swahili(said) is sw


async def test_swahili_guests_are_answered_by_the_model_that_speaks_it(config, monkeypatch):
    from types import SimpleNamespace

    from assistant.daemon import Daemon
    d, used, down = Daemon(config), [], []
    monkeypatch.setattr(d, "config", SimpleNamespace(gemini_mode="live"))

    async def gemini(*a, **k):
        used.append("gemini")
        if down:
            raise RuntimeError("busy")
        return SimpleNamespace(text="g")

    async def groq(*a):
        used.append("groq")
        return "q", "m"
    d._generate, d._receptionist = gemini, SimpleNamespace(at_once=groq, brains=(1,))
    for said in ("sam ako wapi", "is sam free"):
        await d._reception_words(f"Them: is he free? -> style\n\nTHE CHAT SO FAR:\nThem: {said}\n\nAnswer with JSON")
    assert used == ["gemini", "gemini"]         # the one with the wit, whatever the language
    down.append(1)
    assert await d._reception_words("THE CHAT SO FAR:\nThem: is sam free\n\nAnswer with JSON") == "q" and used[-1] == "groq"
    used.clear()
    with pytest.raises(RuntimeError):           # the backup writes nonsense in Swahili
        await d._reception_words("THE CHAT SO FAR:\nThem: sam ako wapi\n\nAnswer with JSON")
    assert "groq" not in used
    d.store.close()


def test_a_laptop_seen_a_moment_later_is_awake():
    from datetime import UTC, datetime

    from alive.cf_link import AWAKE_S, awake
    now = datetime(2026, 12, 26, 14, 0, tzinfo=UTC)
    assert awake(now.timestamp() + 0.4, now) and awake(now.timestamp() - 5, now)
    assert not awake(now.timestamp() - AWAKE_S - 1, now) and not awake(None, now) and not awake(now.timestamp() + 3600, now)


def test_what_the_service_said_for_her_is_remembered(tmp_path):
    desk, made = desk_at(tmp_path, "sorry, that was my answering machine", ask="")
    assert desk.hear("a", ["oh"], "Brian", answered="Got it, I'll pass that on too.") == (None, False)     # "oh" is no question for him
    assert not desk.waiting()
    desk.hear("a", ["pass on what"], "Brian")
    assert "Tiema: Got it, I'll pass that on too." in made[-1] and "Right now it's" in made[-1]


@pytest.mark.parametrize(("said", "lost"), [("what do you mean", True), ("pass on what", True), ("who is she 🤓", True), ("so r u tiema or elaria", True), ("this is so weird", True), ("what", True),
    ("bro ur tweaking", True), ("what music do you like", False), ("my boss is weird about lunch", False), ("tell me what happened", False), ("ok cool", False)])
def test_a_confused_guest_gets_a_straight_answer(said, lost):
    from assistant.reception import friend_prompt, prompt
    for made in (prompt, friend_prompt):
        assert ("THEY'RE CONFUSED" in made("Sam", "", [{"who": "Them", "text": said}], [])) is lost


def test_the_owner_keeps_the_whole_chat_and_she_thinks_with_the_end_of_it(tmp_path):
    from assistant import board
    desk, made = desk_at(tmp_path, "mm", ask="")
    for n in range(60):
        desk.hear("a", [f"line number {n}."], "Brian")
    assert len(desk.people["a"]["turns"]) == 120
    assert "line number 0." not in made[-1] and "line number 59." in made[-1]
    shown = board.build(owner="Sam", company=False, now={}, focus=None, reception=desk, view="messages", person=board.tag("a"))["people"][0]
    assert shown["turns"][0]["text"] == "line number 0." and len(shown["turns"]) == 120


def test_banter_that_goes_wrong_is_not_put_to_him(tmp_path):
    desk, _ = desk_at(tmp_path, "lol", ask="")
    desk.hear("a", ["hey"], "Brian")
    desk.think = lambda p: json.dumps({"reply": "I'm a real person, he's asleep", "ask": ""})
    reply, new = desk.hear("a", ["u r a hardware 😕?🤣"], "Brian")
    assert "ask him" not in reply.lower() and not new and not desk.waiting()
    reply, new = desk.hear("a", ["is sam free tonight"], "Brian")
    assert reply == ASK_FIRST and new                          # a real question still reaches him


def test_he_can_tell_and_name_anyone_who_wrote_today(tmp_path):
    from assistant import board
    clock = [1_800_000_000.0]
    made = []
    desk = Reception(tmp_path / "g.json", "Sam", lambda p: made.append(p) or json.dumps({"reply": "mm", "ask": ""}), now=lambda: clock[0])
    desk.hear("k1", ["hii"], "M")
    assert not desk.waiting()
    do, people, words = for_owner("tell M I'll be late", desk)
    assert (do, people[0][0], words) == ("tell", "k1", "I'll be late")
    assert for_owner("tell M to call me", desk)[2] == "call me"
    do, people, new = for_owner("rename M to Mercy Atieno", desk)
    assert (do, new) == ("name", "Mercy Atieno") and desk.rename(people[0][0], new) == "Mercy Atieno"
    assert for_owner("tell mercy hi there", desk)[1][0][0] == "k1" and for_owner("tell m hi there", desk)[1]     # either name
    assert for_owner("save mercy atieno as Mercy", desk)[0] == "name" and for_owner("change Mercy's name to Mercy A", desk)[2] == "Mercy A"
    desk.hear("k1", ["yo"], "M")                                # their own name coming back changes nothing
    row = board.people(desk)[0]
    assert row["name"] == "Mercy Atieno" and row["own"] == "M" and "Mercy" not in made[-1]          # and they never see it
    for other in ("rename report.pdf to final", "save the essay as whales", "tell me a joke", "tell John I'm here"):
        assert for_owner(other, desk) is None
    clock[0] += 2 * 86400                                       # past the day WhatsApp allows
    assert for_owner("tell Mercy hi there", desk) is None and for_owner("rename Mercy to Mercy", desk)
