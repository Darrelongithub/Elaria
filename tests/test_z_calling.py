"""Anyone can call her; she waits for them; only the owner is answered."""
from __future__ import annotations

import array
import asyncio
import math

import pytest

from assistant.calling import FRAME_S, CallListener
from assistant.daemon import Daemon
from assistant.denoise import MODEL, Denoiser


def tone(level, n=480):
    return array.array("h", (int(level * math.sin(i * 0.3)) for i in range(n))).tobytes()


NAME, TALK, HUM = tone(5000), tone(3000), tone(120)


class Spotter:
    def score_window(self, pcm):
        return 0.9 if max(array.array("h", pcm)) > 4500 else 0.1


class Plain:
    def feed(self, pcm):
        return pcm


def play(frames):
    caller, events = CallListener(Spotter(), Plain()), []
    for n, frame in enumerate(frames):
        event = caller.feed(frame)
        if event:
            events.append((event, round(n * FRAME_S, 1)))
    return caller, events


def seconds(frame, s):
    return [frame] * round(s / FRAME_S)


CALL = seconds(HUM, 2) + seconds(NAME, 0.6)


def test_after_her_name_there_is_time_to_think_and_to_pause():
    talk = seconds(HUM, 5) + seconds(TALK, 1) + seconds(HUM, 1.0) + seconds(TALK, 1)
    caller, events = play(CALL + talk + seconds(HUM, 3))
    assert [e for e, _ in events] == ["called", "asked"]
    assert events[1][1] == pytest.approx(2.6 + 8.0 + CallListener.PAUSE_S, abs=0.2)
    assert len(caller.request) / 32000 == pytest.approx(3.0 + 0.6, abs=0.1)     # both halves


def test_a_request_in_the_same_breath_keeps_its_first_words():
    caller, events = play(CALL + seconds(TALK, 2) + seconds(HUM, 3))
    assert [e for e, _ in events] == ["called", "asked"]
    assert len(caller.request) / 32000 >= 2.2
    assert max(array.array("h", caller.request[-3200:])) < 3000


def test_people_talking_further_off_do_not_keep_her_listening():
    others = seconds(tone(600), 12)
    _, events = play(CALL + seconds(TALK, 2) + others)
    assert [e for e, _ in events][:2] == ["called", "asked"]
    assert events[1][1] == pytest.approx(2.6 + 2 + CallListener.PAUSE_S, abs=0.3)


def test_silence_after_her_name_ends_quietly_and_she_can_be_called_again():
    caller, events = play(CALL + seconds(HUM, 10) + CALL)
    assert [e for e, _ in events] == ["called", "nothing", "called"]
    assert caller.request == b""


def test_noise_that_fools_the_spotter_is_not_a_call_without_a_voice():
    class Deaf(Plain):
        def feed(self, pcm):
            return b"\0" * len(pcm)

    caller = CallListener(Spotter(), Deaf())
    assert not any(caller.feed(f) for f in CALL * 3)


@pytest.fixture
def daemon(config, monkeypatch):
    d = Daemon(config)
    d.asked, d.sent, d.tones = [], [], []

    async def ask(params):
        d.asked.append(params["text"])

    async def words(session_id, pcm, line=None, *, last_resort=True):
        d.sent.append(pcm)
        return "what time is it", None

    async def chime(*, yes=True):
        d.tones.append(yes)

    async def line(called):
        assert await called

    d._ask, d._wake_words, d._wake_chime, d._wake_line = ask, words, chime, line
    yield d
    d.store.close()


@pytest.mark.parametrize("score, answered", [(0.5, True), (0.05, False), (None, False)])
def test_the_voice_lock_is_on_the_request_not_the_call(daemon, score, answered):
    class Scorer:
        def score_owner(self, pcm):
            return score

    daemon.wake_guard.scorer = Scorer()

    async def go():
        caller = CallListener(Spotter(), Plain())
        for frame in CALL + seconds(HUM, 1) + seconds(TALK, 2) + seconds(HUM, 2):
            await daemon._call_feed(caller, frame)
        await daemon._call_task

    asyncio.run(go())
    assert daemon.tones == ([True] if answered else [True, False])
    assert daemon.asked == (["what time is it"] if answered else [])
    assert bool(daemon.sent) is answered            # a stranger's audio goes nowhere


def test_the_cleaner_is_steady_and_a_missing_model_changes_nothing(tmp_path):
    missing = Denoiser(tmp_path / "none.onnx")
    assert not missing.available and missing.feed(TALK) == TALK
    if not MODEL.exists():
        pytest.skip("noise model not installed")
    cleaner = Denoiser()
    out = [cleaner.feed(HUM) for _ in range(100)]
    assert all(len(frame) == len(HUM) for frame in out)
    assert max(array.array("h", b"".join(out[60:]))) < 60


def test_learning_her_name_keeps_only_takes_with_a_voice_and_keeps_them_private(config):
    from assistant.cli import _hotword_learn

    takes = iter([TALK * 70, b"\0" * 960 * 70])
    assert _hotword_learn(config, record=lambda config, s: next(takes),
                          ask=lambda text: "", takes=2) in (0, 1)
    folder = config.data_dir / "persona" / "tiema-takes"
    assert folder.stat().st_mode & 0o777 == 0o700
    assert len(list(folder.glob("*.wav"))) <= 1
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in folder.glob("*.wav"))


def test_a_faint_sound_is_not_a_call_however_sure_the_spotter_is():
    class Sure:
        def score_window(self, pcm):
            return 1.0

    faint, loud = tone(900), tone(2000)
    for frame, event in ((faint, None), (loud, "called")):
        caller = CallListener(Sure(), Plain())
        got = [caller.feed(f) for f in seconds(HUM, 1) + seconds(frame, 1)]
        assert next((e for e in got if e), None) == event


def test_pieces_sent_early_are_the_request_and_nothing_else():
    caller, pieces = CallListener(Spotter(), Plain()), []
    for n, frame in enumerate(CALL + seconds(HUM, 1) + seconds(TALK, 2) + seconds(HUM, 0.8)
                              + seconds(TALK, 1) + seconds(HUM, 2)):
        event = caller.feed(frame)
        if n * FRAME_S > 4.6:           # the lock takes a moment to open
            pieces += caller.fresh()
        if event == "asked":
            break
    assert pieces.count(None) == 2 and pieces[-1] is None
    sent = b"".join(p for p in pieces if p)
    assert sent[:32000] == caller.request[:32000]       # nothing before the lock is lost
    assert 3.0 + 0.6 <= len(sent) / 32000 <= 3.0 + 0.6 + 1.1


class Line:
    """A transcriber: words for each stretch of sound, once it ends."""

    def __init__(self, words):
        self.words, self.sent, self.out = list(words), b"", asyncio.Queue()

    async def activity_start(self):
        pass

    async def send_audio(self, pcm):
        self.sent += pcm

    async def activity_end(self):
        from types import SimpleNamespace
        if self.words:
            self.out.put_nowait(SimpleNamespace(type="final", text=self.words.pop(0)))

    async def events(self):
        while True:
            yield await self.out.get()

    async def close(self):
        pass


def test_early_words_are_all_the_words_or_none(monkeypatch):
    from assistant.early_words import EarlyWords

    monkeypatch.setattr(EarlyWords, "LAST_S", 0.2)

    async def go(words):
        async def ready():
            return Line(words)
        early = EarlyWords(asyncio.ensure_future(ready()))
        early.add([TALK, TALK, None])
        await asyncio.sleep(0.01)
        early.add([TALK, None])
        return await early.words()

    assert asyncio.run(go(["what time", "is it"])) == "what time is it"
    assert asyncio.run(go(["what time"])) == ""             # a lost piece: ask again properly


@pytest.mark.parametrize("score, sent", [(0.5, True), (0.05, False)])
def test_words_go_out_early_only_once_the_voice_lock_has_passed(daemon, score, sent):
    line = Line(["what time is it"])
    warmed = []

    class Scorer:
        def score_owner(self, pcm):
            assert line.sent == b"" or score > 0.25
            return score

    async def open_line(called):
        assert await called
        return line

    daemon.wake_guard.scorer, daemon._wake_line = Scorer(), open_line
    daemon.speech.warm_line = lambda: warmed.append(1)

    async def go():
        caller = CallListener(Spotter(), Plain())
        for frame in CALL + seconds(HUM, 1) + seconds(TALK, 3) + seconds(HUM, 2):
            await daemon._call_feed(caller, frame)
            await asyncio.sleep(0.001)
        await daemon._call_task

    asyncio.run(go())
    assert bool(line.sent) is sent and bool(warmed) is sent
    assert daemon.asked == (["what time is it"] if sent else [])
    assert daemon.sent == []                                # no second, slower listen


def test_a_warm_voice_line_is_used_once_and_a_dead_one_falls_back():
    from assistant.gemini_client import _WarmLines

    dialled, closed = [], []

    class Manager:
        async def __aenter__(self):
            dialled.append(1)
            return "session"

        async def __aexit__(self, *exc):
            closed.append(1)

    async def work(session):
        return session

    lines = _WarmLines()
    lines.open("flare", Manager)
    lines.open("flare", Manager)                            # already open: no more dialling
    assert lines.run("flare", work, 2) == "session"
    assert lines.run("flare", work, 2) == "session"
    with pytest.raises(LookupError):
        lines.run("flare", work, 2)
    assert len(dialled) == 2
    with pytest.raises(LookupError):
        lines.run("another voice", work, 2)


# -- conversation: no name needed once they are talking --------------------
class Voices:
    """The lock knows the owner by loudness here: TALK passes, others do not."""

    def score_owner(self, pcm):
        return 0.9 if max(array.array("h", pcm)) > 2500 else 0.0


def converse(daemon, *steps):
    """Play sound, or run a step, through the daemon's own frame path."""
    async def go():
        daemon._caller = caller = CallListener(Spotter(), Plain())
        for step in steps:
            if callable(step):
                await step()
                continue
            for frame in step:
                await daemon._call_feed(caller, frame)
                if daemon._call_task is not None and not daemon._call_task.done():
                    await daemon._call_task
        return caller
    return asyncio.run(go())


ASK = seconds(TALK, 1.5) + seconds(HUM, 1.8)


@pytest.fixture
def talker(daemon):
    daemon.wake_guard.scorer = Voices()
    daemon.wake_guard.armed = True
    daemon._require_ipc_owner = lambda: None
    return daemon


def press(daemon, action="toggle"):
    async def step():
        daemon.pressed = await daemon._talk_switch({"action": action})
    return step


def test_after_an_answer_the_next_request_needs_no_name(talker):
    converse(talker, CALL, ASK, seconds(HUM, 3), ASK, seconds(HUM, 3), ASK)
    assert len(talker.asked) == 3 and talker.tones == [True]


def test_the_conversation_ends_by_itself_and_says_so(talker):
    converse(talker, CALL, ASK, seconds(HUM, 7), ASK)
    assert len(talker.asked) == 1 and talker.tones == [True, False]
    assert talker._talk is None


def test_other_people_are_neither_answered_nor_scolded_in_a_conversation(talker):
    other = seconds(tone(2000), 1.5) + seconds(HUM, 1.8)
    converse(talker, CALL, ASK, other, ASK)
    assert len(talker.asked) == 2 and talker.tones == [True]


def test_people_talking_do_not_keep_a_conversation_open_for_ever(talker):
    other = seconds(tone(2000), 1.5) + seconds(HUM, 1.8)
    converse(talker, CALL, ASK, other * 5, seconds(HUM, 1))
    assert talker._talk is None and len(talker.asked) == 1


def test_goodbye_ends_it_without_asking_a_model(talker):
    async def words(session_id, pcm, line=None, *, last_resort=True):
        return "Thanks, that's all.", None

    talker._wake_words = words
    converse(talker, CALL, ASK, ASK)
    assert talker.asked == [] and talker._talk is None


@pytest.mark.parametrize("text, ends", [
    ("That's all.", True), ("Okay, stop listening, Elaria.", True), ("Bye!", True),
    ("That's all I know about it.", False), ("Say goodbye to Sam for me", False),
    ("Is that everything on my list?", False)])
def test_only_a_plain_goodbye_is_a_goodbye(text, ends):
    from assistant.daemon import _GOODBYE

    assert bool(_GOODBYE.match(text)) is ends


def test_the_button_starts_and_stops_a_conversation(talker):
    converse(talker, seconds(HUM, 1), press(talker), seconds(HUM, 60), ASK)
    assert len(talker.asked) == 1 and talker._talk == "button"
    converse(talker, press(talker), ASK)
    assert talker.pressed == {"talking": False} and len(talker.asked) == 1
    assert talker.tones == [True, False]


def test_switching_off_while_they_talk_drops_what_was_said(talker):
    caller = converse(talker, press(talker, "on"), seconds(HUM, 1), seconds(TALK, 1),
                      press(talker, "off"), seconds(HUM, 2))
    assert talker.asked == [] and not caller.listening and caller.request == b""


def test_a_long_wait_keeps_one_second_of_sound(talker):
    caller = converse(talker, press(talker, "on"), seconds(HUM, 100))
    assert caller.listening and len(caller._heard) <= 32000


@pytest.mark.parametrize("text, done", [
    ("What time is it?", True), ("Remind me to call the bank tomorrow.", True),
    ("Remind me to.", False), ("What about the", False), ("Open the browser and.", False),
    ("Um.", False), ("I was thinking...", False)])
def test_she_waits_longer_when_a_sentence_is_unfinished(text, done):
    from assistant.early_words import sounds_finished

    assert sounds_finished(text) is done


def test_she_stops_listening_when_somebody_else_keeps_talking(daemon):
    class Scorer:
        def score_owner(self, pcm):
            return 0.05

    daemon.wake_guard.scorer = Scorer()

    async def go():
        caller, taken = CallListener(Spotter(), Plain()), 0
        for frame in CALL + seconds(TALK, 20):
            await daemon._call_feed(caller, frame)
            await asyncio.sleep(0.001)          # the check runs beside the talking
            taken += caller.listening
        await asyncio.sleep(0.05)
        return taken * FRAME_S

    assert asyncio.run(go()) < 8                # it used to be the whole 20 seconds
    assert daemon.tones == [True, False]
    assert not daemon.asked and not daemon.sent


@pytest.mark.parametrize("how", ["times out", "raises"])
def test_when_the_internet_drops_she_says_so_and_waits(daemon, how):
    class Scorer:
        def score_owner(self, pcm):
            return 0.5

    said = []

    async def lost(session_id, pcm, line=None, *, last_resort=True):
        if how == "raises":
            raise TimeoutError
        daemon._words_lost = True
        return "", None

    async def speak(text):
        said.append(text)

    daemon.wake_guard.scorer = Scorer()
    daemon._wake_words, daemon._speak_in_background = lost, speak
    asyncio.run(daemon._call_answer(TALK * 60, TALK * 60, None))
    assert len(said) == 1 and "internet" in said[0]
    assert daemon._talk == "called" and daemon._talk_left == daemon.ANSWER_S
    assert daemon.tones == []


def test_a_stranger_never_hears_about_the_internet(daemon):
    class Scorer:
        def score_owner(self, pcm):
            raise RuntimeError

    said = []

    async def speak(text):
        said.append(text)

    daemon.wake_guard.scorer, daemon._speak_in_background = Scorer(), speak
    asyncio.run(daemon._call_answer(TALK * 60, TALK * 60, None))
    assert said == [] and daemon.tones == [False]
