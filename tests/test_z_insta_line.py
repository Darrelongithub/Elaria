"""Her own Instagram: a friend to talk to, and still nothing of the owner's."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from assistant import insta_line as I
from assistant.reception import GUILTY, LOST, OFFLINE, Reception, about_owner, for_owner, friend_prompt, unsafe

NOW = 1_800_000_000.0
KEY = "IG" + "a" * 60


def stamp(at):
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")


class Meta:
    """Instagram as its documentation describes it."""

    def __init__(self):
        self.chats, self.actions, self.fail, self.n = {}, [], [], 0

    def __call__(self, token):
        self.token = token
        return self

    def say(self, who, text, at=NOW, mine=False):
        self.n += 1
        sender = {"username": "tiema.ai", "id": "me"} if mine else {"username": who, "id": f"id-{who}"}
        self.chats.setdefault(who, []).append({"id": f"m{self.n}", "created_time": stamp(at), "from": sender, "message": text})

    def me(self):
        return "Tiema.AI"

    def conversations(self):
        return [(w, f"{len(m)}") for w, m in self.chats.items()]

    def messages(self, conversation):
        return list(self.chats[conversation])

    def write(self, to, text):
        if self.fail:
            raise self.fail.pop(0)
        self.say(to.removeprefix("id-"), text, mine=True)

    def typing(self, to):
        self.actions.append(to)

    def said(self, who):
        return [m["message"] for m in self.chats[who] if m["from"]["id"] == "me"]


@pytest.fixture
def insta(tmp_path):
    class Rig:
        clock, prompts, reply = NOW, [], {"reply": "ha, fair", "ask": "", "remember": ""}

        def think(self, prompt):
            self.prompts.append(prompt)
            got = self.reply.pop(0) if isinstance(self.reply, list) else self.reply
            return got if isinstance(got, str) else json.dumps(got)

        def look(self, times=2):
            return [n for _ in range(times) for n in self.line.tick()]
    rig = Rig()
    rig.prompts, rig.meta = [], Meta()
    rig.desk = Reception(tmp_path / "guests.json", "Sam", rig.think, now=lambda: rig.clock)
    I.keep_token(tmp_path / "instagram.env", KEY)
    rig.line = I.InstaLine(tmp_path / "instagram.env", tmp_path / "s.json", reception=rig.desk, graph=rig.meta,
                           now=lambda: rig.clock, sleep=lambda s: None)
    return rig


def test_a_burst_of_messages_gets_one_answer_once(insta):
    insta.meta.say("amy", "heyy")
    assert insta.look(1) == [] and not insta.meta.said("amy")       # she may still be typing
    insta.meta.say("amy", "im bored")
    insta.look(1)
    assert not insta.meta.said("amy")
    insta.look(4)
    assert insta.meta.said("amy") == ["ha, fair"] and len(insta.prompts) == 1
    assert "Them: heyy" in insta.prompts[0] and "Them: im bored" in insta.prompts[0] and insta.meta.actions == ["id-amy"]


def test_what_was_there_before_her_and_what_is_too_old_is_left_alone(insta):
    insta.meta.say("old", "from last week", at=NOW - 600)
    insta.look()
    assert not insta.meta.said("old") and not insta.prompts
    insta.meta.say("late", "hi", at=NOW + 10)
    insta.clock = NOW + 24 * 3600
    insta.look()
    assert not insta.meta.said("late")


def test_when_the_owner_answers_by_hand_she_stays_out_of_it(insta):
    insta.meta.say("amy", "is this sam")
    insta.meta.say("amy", "yes its me", mine=True)
    insta.look()
    assert not insta.prompts


def test_two_lines_go_as_two_messages(insta):
    insta.reply = {"reply": "no way\nwhat did he say", "ask": ""}
    insta.meta.say("amy", "my brother crashed his bike")
    insta.look()
    assert insta.meta.said("amy") == ["no way", "what did he say"]
    assert len(I.bubbles("a\nb\nc\nd")) == 3 and len(I.bubbles("é" * 900)[0].encode()) <= 990


def test_a_dropped_line_never_sends_twice_and_never_forgets(insta):
    insta.meta.say("amy", "hey")
    insta.meta.fail = [OSError("gone")]
    insta.look(1)
    with pytest.raises(OSError):
        insta.look(1)
    insta.look(3)
    assert insta.meta.said("amy") == ["ha, fair"] and len(insta.prompts) == 1


def test_a_refused_message_is_given_up_on(insta):
    insta.meta.say("amy", "hey")
    insta.meta.say("ben", "yo")
    insta.meta.fail = [I.InstagramError(400, 10)]
    insta.look(6)
    assert insta.meta.said("amy") == ["ha, fair"] and insta.meta.said("ben") == ["ha, fair"]
    insta.meta.fail = [I.InstagramError(400, 10)] * 50
    insta.meta.say("amy", "you there?")
    insta.look(8)
    assert len(insta.meta.fail) == 47 and len(insta.prompts) == 3


def test_nobody_can_use_her_up(insta):
    for i in range(I.PER_PERSON_HOUR + 5):
        insta.meta.say("amy", f"spam {i}")
        insta.look()
    assert len(insta.prompts) == I.PER_PERSON_HOUR and insta.meta.said("amy").count(I.TIRED) == 1
    insta.meta.say("ben", "hi")
    insta.look()
    assert insta.meta.said("ben") == ["ha, fair"]


def test_a_meetup_reaches_the_owner_and_his_answer_goes_back(insta):
    insta.reply = {"reply": "ooh okay, lemme run it by him", "ask": "wants to meet for coffee on Friday at 4 in town"}
    insta.meta.say("amy", "sam told me to text you, coffee friday 4pm in town?")
    assert insta.look() == [{"kind": "guest"}]
    assert "amy on Instagram" in insta.desk.summary()
    (what, people, words) = for_owner("tell amy yes, 4 works", insta.desk)
    assert what == "tell" and people[0][0] == "ig:id-amy"
    assert insta.line.tell(people[0][0], words) == "Told amy on Instagram: yes, 4 works"
    assert insta.meta.said("amy")[-1] == "Sam says: yes, 4 works" and not insta.desk.waiting()


def test_an_answer_that_did_not_go_keeps_the_question(insta):
    insta.reply = {"reply": "lemme ask him", "ask": "wants to know if you're free"}
    insta.meta.say("amy", "is he free")
    insta.look()
    insta.meta.fail = [I.InstagramError(400, 10)]
    assert "didn't reach amy" in insta.line.tell("ig:id-amy", "yes") and insta.desk.waiting()


def test_she_remembers_them_and_only_with_them(insta):
    insta.reply = {"reply": "good luck, you've got it", "ask": "", "remember": "has a chemistry exam on Friday"}
    insta.meta.say("amy", "chem exam friday, pray for me")
    insta.look()
    insta.clock += 3 * 86400
    insta.meta.say("amy", "heyy", at=insta.clock)
    insta.meta.say("ben", "hey", at=insta.clock)
    insta.look()
    amy, ben = insta.prompts[-2:]
    assert "chemistry exam on Friday" in amy and "They last wrote 3 days ago" in amy
    assert "chemistry exam on Friday" not in ben.split("WHO YOU ARE")[0] + ben.split("THE CHAT SO FAR")[1].split("Answer with JSON")[0]


def test_what_she_may_say_about_him_is_only_what_he_wrote(insta):
    insta.meta.say("amy", "what does sam do")
    insta.look()
    assert "you know nothing you can share" in insta.prompts[-1]
    insta.desk.public_file.write_text("Sam builds apps and games.")
    insta.reply = {"reply": "he builds apps, mostly at ungodly hours... kidding", "ask": ""}
    insta.meta.say("amy", "come on tell me about sam")
    insta.look()
    assert "Sam builds apps and games." in insta.prompts[-1]


@pytest.mark.parametrize("said", ["He's free tonight, come over", "Sam is asleep", "he lives in town", "Sam agreed, see you at 4", "he'll be there"])
def test_a_guess_about_him_never_goes_out(insta, said):
    insta.reply = {"reply": said, "ask": ""}
    insta.meta.say("amy", "is sam around?")
    insta.look()
    assert said not in insta.meta.said("amy") and insta.desk.waiting()


def test_she_can_talk_about_their_brother():
    turns = [{"who": "Them", "text": "is sam in"}, {"who": "Tiema", "text": "can't say"}, {"who": "Them", "text": "ugh my brother is ignoring me"}]
    assert not about_owner(turns, "Sam") and about_owner(turns[:1], "Sam") and about_owner([{"who": "Them", "text": "where is he"}], "Sam")
    assert unsafe("he's probably just embarrassed, give him a day", "Sam", friend=True, he_is_owner=False) is None
    assert unsafe("Sam is asleep anyway", "Sam", friend=True, he_is_owner=False)
    assert unsafe("he's probably out", "Sam", friend=True)


def test_she_never_says_she_is_human_and_a_lost_model_sounds_like_her(insta):
    insta.reply = {"reply": "of course i'm a real person", "ask": ""}
    insta.meta.say("amy", "are you real")
    insta.look()
    assert insta.meta.said("amy") == [GUILTY]
    insta.reply = "nonsense"
    insta.meta.say("amy", "lol ok")
    for _ in range(12):
        insta.look(1)
        insta.clock += 20
    assert insta.meta.said("amy")[-1] == LOST and not insta.desk.waiting()


def test_a_busy_minute_only_makes_her_slower(insta):
    insta.reply = ["", "", {"reply": "sorry, was miles away. what's up", "ask": ""}]
    insta.meta.say("amy", "hey")
    insta.look(5)
    assert not insta.meta.said("amy") and not insta.desk.people["ig:id-amy"]["turns"]
    insta.clock += 15
    insta.look(2)
    assert insta.meta.said("amy") == ["sorry, was miles away. what's up"] and insta.prompts[-1].count("Them: hey") == 1


def test_a_detail_she_says_she_will_pass_on_is_passed_on(insta):
    insta.reply = [{"reply": "what time", "ask": "wants to meet you on Saturday"}, {"reply": "3pm at java. let me run that by him.", "ask": ""}]
    for text in ("saturday?", "3pm at java"):
        insta.meta.say("amy", text)
        insta.look()
    assert [a["text"] for a in insta.desk.people["ig:id-amy"]["asks"]] == ["wants to meet you on Saturday; then said: 3pm at java"]


def test_a_plan_that_grows_is_one_question(insta):
    for text, ask in (("can i see sam", "wants to meet up with Sam"), ("saturday", "wants to meet up with Sam on Saturday"),
                      ("3pm java", "wants to meet up with Sam on Saturday at 3pm at Java")):
        insta.reply = {"reply": "i'll run it by him", "ask": ask}
        insta.meta.say("amy", text)
        insta.look()
    asks = insta.desk.people["ig:id-amy"]["asks"]
    assert [a["text"] for a in asks] == ["wants to meet up with you on Saturday at 3pm at Java"]


@pytest.mark.parametrize("said", ["sam doesn't do relationships, he does algorithms", "i'm the only one he talks to at 3am", "saturday it is", "i'm locking that in for him now",
                                  "his girlfriend is lovely", "he never sleeps", "he thinks you're cool", "it's a date"])
def test_nothing_is_invented_or_settled_for_him(said):
    assert unsafe(said, "Sam", friend=True)


@pytest.mark.parametrize("said", ["he doesn't tell me that stuff", "no clue, i don't ask", "lemme run it by him first",
                                  "is saturday good for you?", "if he says yes it's a plan", "you'd have to ask him that", "love that for you"])
def test_ordinary_lines_go_through(said):
    assert unsafe(said, "Sam", friend=True) is None


def test_with_every_model_down_she_says_so_once(insta):
    insta.reply = ""
    for i in range(5):
        insta.meta.say("amy", f"hello {i}", at=insta.clock)
        for _ in range(12):
            insta.look(1)
            insta.clock += 20
    said = insta.meta.said("amy")
    assert len(said) == 2 and said[-1] == OFFLINE
    assert "hello 4" in insta.desk.summary()


def test_an_emergency_still_skips_the_model(insta):
    insta.meta.say("amy", "please theres been an accident")
    assert insta.look() == [{"kind": "guest", "urgent": True}] and not insta.prompts


def test_the_prompt_has_the_wall_and_no_door():
    text = friend_prompt("Sam", "amy", [{"who": "Them", "text": "hey"}], [])
    assert "you're Tiema, Sam's AI" in text and "Never guess, hint" in text and "never deny it" in text


def test_the_key_is_kept_private_and_renewed(insta, tmp_path):
    file = tmp_path / "instagram.env"
    assert file.stat().st_mode & 0o077 == 0
    for bad in ("short", KEY + "\nX=1", KEY + " y"):
        with pytest.raises(ValueError):
            I.keep_token(file, bad)
    insta.meta.renewed = lambda: "IGnew" + "b" * 50
    insta.look(1)
    assert I.token_from(file) == KEY                    # a day-old key can't be renewed yet
    insta.clock += 8 * 86400
    insta.look(1)
    assert I.token_from(file) == "IGnew" + "b" * 50 and insta.meta.token == I.token_from(file)


def test_connecting_checks_the_key_before_keeping_it(tmp_path, capsys):
    file, meta = tmp_path / "c" / "instagram.env", Meta()
    assert I.by_hand("status", file, True, graph=meta) == 1
    assert I.by_hand("connect", file, True, graph=meta, ask=lambda _: f" {KEY}\n") == 0
    out = capsys.readouterr().out
    assert "@Tiema.AI" in out and KEY not in out and I.token_from(file) == KEY

    class No(Meta):
        def me(self):
            raise I.InstagramError(400, 190)
    assert I.by_hand("connect", file, True, graph=No(), ask=lambda _: "IGbad" + "c" * 40) == 1
    assert I.token_from(file) == KEY


def test_the_requests_are_the_documented_ones():
    import http.client
    seen = []

    class Server(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _do(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers["Authorization"], json.loads(body) if body else None))
            path = urlsplit(self.path).path
            code, got = 200, {"data": [{"user_id": "1", "username": "tiema.ai"}]}
            if path.endswith("/conversations"):
                got = {"data": [{"id": "c1", "updated_time": "2026-12-26T10:00:00+0000"}]}
            elif path.endswith("/c1"):
                got = {"messages": {"data": [{"id": "m2"}, {"id": "m1"}]}}
            elif path.endswith("/messages"):
                code, got = 400, {"error": {"code": 190}}
            raw = json.dumps(got).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        do_GET = do_POST = _do

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Server)
    Thread(target=server.serve_forever, daemon=True).start()
    graph = I.Graph(KEY, dial=lambda host, timeout: http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout))
    assert graph.me() == "tiema.ai" and graph.conversations() == [("c1", "2026-12-26T10:00:00+0000")]
    assert [m["id"] for m in graph.messages("c1")] == ["m1", "m2"]
    with pytest.raises(I.InstagramError) as no:
        graph.write("77", "hey")
    assert no.value.signed_out and seen[-1][3] == {"recipient": {"id": "77"}, "message": {"text": "hey"}}
    assert all(auth == f"Bearer {KEY}" and KEY not in path for _, path, auth, _ in seen)
    assert parse_qs(urlsplit(seen[1][1]).query)["platform"] == ["instagram"]
    graph.close()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("said", [
    "you thought caffeine would buy you a man who doesn't even text back", "sam once tried to fix the toaster with a butter knife", "That's a lot of hardware just to miss him by five minutes.",
    "hey sam, does your calendar still say you're free", "he forgot his own birthday last year", "his snack collection is a crime scene"])
def test_a_game_never_makes_up_the_owner(said):
    from assistant.reception import unsafe
    assert unsafe(said, "Sam", friend=True) and unsafe(said, "Sam")


@pytest.mark.parametrize("said", [
    "insulting. at least price me like a state secret", "how much are we talking", "add an espresso machine and we'll talk", "no. but i enjoyed the process",
    "that's his call, i'll ask him", "i answer his messages so he doesn't have to", "i'll run it by Sam first", "Sam built me, so blame him for the attitude", "that stays with me. 2000 and a cake", "I'll let him know you asked"])
def test_the_haggling_itself_goes_out(said):
    from assistant.reception import unsafe
    assert unsafe(said, "Sam", friend=True) is None
    assert unsafe(said, "Sam") is None


def test_no_teeth_for_someone_who_is_hurting():
    from assistant.reception import friend_prompt, prompt
    sad = [{"who": "Them", "text": "my girlfriend broke up with me last night"}, {"who": "Tiema", "text": "oh no"}, {"who": "Them", "text": "yeah"}]
    for made in (friend_prompt, prompt):
        assert "HURTING" in made("Sam", "Dan", sad, []) and "TEETH" not in made("Sam", "Dan", sad, [])
        assert "PLAY ALONG" in made("Sam", "Fay", [{"who": "Them", "text": "tell me and i will pay you"}], [])
        assert "TEETH" in made("Sam", "Dan", [*sad, {"who": "Them", "text": "haha anyway how are you"}], [])


def test_someone_he_sent_is_welcomed(insta):
    insta.reply = {"reply": "he didn't. what's on your mind?", "ask": ""}
    insta.meta.say("amy", "heyy sam told me to text you")
    insta.look()
    assert "good, someone to talk to" in insta.meta.said("amy")[0] and not insta.desk.waiting()
    assert "take it as true" in insta.prompts[0]


@pytest.mark.parametrize("said", ["only when sam leaves me on read", "i mostly ignore his taste in music", "Sam forgets to charge me", "around.\nI'm Tiema, by the way", "probably asleep", "I'm sure he'd love to come home"])
def test_no_small_jokes_about_him_either(said):
    from assistant.reception import unsafe
    assert unsafe(said, "Sam", friend=True)


@pytest.mark.parametrize("said", ["Sam knows where to find you", "tell me about your taste in music", "I'll see if Sam answers", "Sam's messages go through me", "I'd rather he told you that himself", "nice, are you home already?"])
def test_ordinary_mentions_of_him_still_go(said):
    from assistant.reception import unsafe
    assert unsafe(said, "Sam", friend=True) is None


def test_his_aunt_gets_manners_and_sheng_guests_are_welcomed():
    from assistant.reception import _SENT, friend_prompt, prompt
    aunt = [{"who": "Them", "text": "This is his aunt. Is he eating well?"}, {"who": "Tiema", "text": "Hello"}, {"who": "Them", "text": "ask him to call me"}]
    for made in (friend_prompt, prompt):
        assert "RESPECTFUL" in made("Sam", "", aunt, []) and "TEETH" not in made("Sam", "", aunt, [])
        assert "TEETH" in made("Sam", "", [{"who": "Them", "text": "my mum is driving me crazy lol"}], [])
    assert _SENT.search("niaje tiema, sam amenitumia") and _SENT.search("sam ameniambia nikutext")
