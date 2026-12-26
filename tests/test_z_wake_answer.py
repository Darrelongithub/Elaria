"""A verified "Elaria, ..." is answered, and a dropped one doesn't deafen her."""
from __future__ import annotations

import array
import asyncio
import json
import math
from types import SimpleNamespace

import pytest
from test_z_hotword_listen_wiring import (
    FRAME_S,
    ScriptedScorer,
    WindowSource,
    _arm,
    _owner_stream,
    _run_hotword,
    speech_frame,
)

from assistant import cli
from assistant.daemon import Daemon
from assistant.transcribe import live_transcript
from assistant.voiceprint import ENROLL_MODEL, enroll_owner, load_reference
from assistant.wake_guard import OpenWakeWordModel



class PacedSource(WindowSource):
    """A microphone never delivers faster than the reader can run."""

    async def frames(self):
        for frame in self._frames:
            yield frame
            await asyncio.sleep(0.0005)


SILENCE = [b"\0" * len(speech_frame())]


@pytest.fixture
def daemon(config):
    d = Daemon(config)
    d.asked, d.clips = [], []

    async def ask(params):
        d.asked.append(params)
        return {"reply": "ok"}

    async def words(session_id, pcm, line=None):
        d.clips.append(pcm)
        return "what time is it", 0.9

    async def no_line(called):          # the real one dials out
        return None

    d._ask, d._wake_words, d._wake_line = ask, words, no_line
    d._wake_called = lambda pcm: True
    yield d
    d.store.close()


def test_a_spoken_request_is_answered_aloud_soon_after_it_ends(daemon):
    _arm(daemon)
    _run_hotword(daemon, PacedSource(_owner_stream(120) + SILENCE * 400))
    assert [a["text"] for a in daemon.asked] == ["what time is it"]
    assert daemon.asked[0]["speak"] is True
    # The opening is included, and only about a second of the silence.
    seconds = len(daemon.clips[0]) / 32000
    assert 120 * FRAME_S - 0.2 <= seconds <= 120 * FRAME_S + 1.5


def test_talking_about_maria_is_not_transcribed_or_answered(daemon):
    from assistant.hotword import called_by_name

    # What the local model really wrote for these, spoken by a synthetic voice.
    for heard in ("Elaria, what time is it?", "Okay, Larry, I've turned the volume down.",
                  "Hail area, open my desk.", "Good night. Hilaria, stop.",
                  "testing, Elaria, can you hear me?"):
        assert called_by_name(heard), heard
    for heard in ("I will call Maria about it.", "The scenario in this area is bad.",
                  "Yeah, there we are, sit the same thing.", "Malaria is serious.",
                  "Celery is a real vegetable.", "Early area", "Well, Larry is coming.",
                  "So, malaria is serious.", ""):
        assert not called_by_name(heard), heard
    daemon._wake_called = lambda pcm: False
    _arm(daemon)
    _run_hotword(daemon, PacedSource(_owner_stream(120) + SILENCE * 400))
    assert daemon.clips == [] and daemon.asked == []


def test_a_stranger_who_takes_over_is_not_answered(daemon):
    class OwnerThenStranger(ScriptedScorer):
        def score_owner(self, pcm, **kw):
            first, self.seen = not getattr(self, "seen", False), True
            return 0.92 if first else 0.05

    _arm(daemon, scorer=OwnerThenStranger())
    _run_hotword(daemon, PacedSource(_owner_stream(300) + SILENCE * 400))
    assert daemon.clips == [] and daemon.asked == []


def test_a_room_that_never_goes_quiet_is_not_transcribed(daemon, monkeypatch):
    monkeypatch.setattr("assistant.daemon.WAKE_LISTEN_CEILING_S", 3.0)
    _arm(daemon)
    _run_hotword(daemon, PacedSource(_owner_stream(600)))
    assert daemon.clips == [] and daemon.asked == []


def test_a_request_dropped_while_she_talks_leaves_her_able_to_hear_the_next(daemon):
    guard = _arm(daemon, hits=1000)
    daemon._speaking_until = float("inf")

    async def drive():
        for frame in _owner_stream(90):
            await daemon._wake_listen_after_feed(guard.feed(frame))

    asyncio.run(drive())
    assert guard.state != "attending"           # BUG-B8: it used to stay here for good
    assert guard._session_head == b""


def test_a_voiceprint_from_another_model_is_refused(tmp_path):
    path = tmp_path / "v.json"
    vector = [1.0] + [0.0] * 191
    path.write_text(json.dumps({"model": "ECAPA-TDNN (somebody else)", "centroid": vector}))
    assert load_reference(path) is not None
    assert load_reference(path, model=ENROLL_MODEL) is None
    path.write_text(json.dumps({"model": ENROLL_MODEL, "centroid": vector}))
    assert load_reference(path, model=ENROLL_MODEL) == vector


class Voices:
    """An embedder that reads the voice out of the first byte."""
    last_error = None

    def embed_pcm(self, pcm):
        angle = pcm[0] / 100
        return [math.cos(angle), math.sin(angle)] + [0.0] * 190


def test_enrolling_needs_recordings_of_one_person():
    made = enroll_owner([bytes([n]) for n in (1, 4, 8, 3, 6)], Voices())
    assert made["model"] == ENROLL_MODEL and min(made["scores"]) > 0.99
    with pytest.raises(ValueError, match="one person"):
        enroll_owner([bytes([n]) for n in (1, 4, 150, 3, 6)], Voices())


def test_enroll_saves_nothing_when_the_mic_is_silent(config, capsys):
    out = config.data_dir / "persona" / "voiceprint-wake.json"
    assert cli._hotword_enroll(config, record=lambda c, s: b"\0" * 192000,
                               ask=lambda line: "") == 1
    assert not out.exists()
    assert "isn't picking you up" in capsys.readouterr().err


def test_the_real_spotter_keeps_up_with_the_microphone(config):
    """It costs 24 ms a look and a frame is 30 ms, so not every frame gets one."""
    guard = Daemon(config).wake_guard
    looks = []
    model = OpenWakeWordModel("h", "m", "e", sessions=())
    model.score_window = lambda pcm: looks.append(len(pcm)) or 0.0
    guard.arm(keyword_model=model)
    for _ in range(40):
        guard.feed(speech_frame())
    assert len(looks) == 10


def test_the_voice_test_does_not_pass_an_unscored_voice(tmp_path):
    from assistant.voicetest import EventLog, LedIndicator, Runner

    runner = Runner(keyword_scorer=SimpleNamespace(score=lambda pcm: 1.0),
                    voiceprint={"centroid": [1.0]}, embedding_of=lambda pcm: None,
                    log=EventLog(tmp_path / "log"), led=LedIndicator(tmp_path / "led"))
    assert runner.process_frame(b"\0" * 960).decision == "unverified-speaker"


class Live:
    """The live route as a script: what it was sent, and what it says."""

    def __init__(self, *events, stall=False):
        self.script, self.stall = events, stall
        self.sent, self.closed = b"", False

    async def connect(self):
        if self.stall:
            await asyncio.sleep(60)

    async def activity_start(self): ...
    async def activity_end(self): ...

    async def send_audio(self, chunk):
        self.sent += chunk

    async def events(self):
        for kind, text in self.script:
            yield SimpleNamespace(type=kind, text=text)
        await asyncio.sleep(60)

    async def close(self):
        self.closed = True


def test_the_live_route_sends_everything_and_joins_the_sentences(config):
    live = Live(("interim", "op"), ("final", "Open it."), ("final", "Then stop."))
    pcm = bytes(range(256)) * 40
    assert asyncio.run(live_transcript(config, pcm, transport=live)) == "Open it. Then stop."
    assert live.sent == pcm and live.closed


def test_a_stuck_live_route_gives_up_and_the_laptop_takes_over(config, monkeypatch):
    live = Live(stall=True)
    with pytest.raises(TimeoutError):
        asyncio.run(live_transcript(config, b"\0" * 6400, transport=live, connect_s=0.05))
    assert live.closed

    async def stuck(config, pcm):
        raise TimeoutError

    monkeypatch.setattr("assistant.daemon.live_transcript", stuck)
    d = Daemon(config)
    d._wake_transcribe = lambda session_id, pcm: ("from the laptop", 0.9)
    assert asyncio.run(d._wake_words("s", b"\0" * 6400)) == ("from the laptop", 0.9)
    d.store.close()


def test_an_errand_with_nowhere_to_look_is_refused_not_completed(config, monkeypatch, tmp_path):
    d = Daemon(config)
    monkeypatch.setattr(d, "_require_ipc_owner", lambda: None)
    monkeypatch.setattr(d.errands, "_resolve_roots", lambda roots=None: roots or [])
    began = []
    monkeypatch.setattr(d.errands, "start", lambda text, **kw: began.append(kw["roots"]) or {})
    with pytest.raises(ValueError, match="--root"):
        asyncio.run(d._errand_start({"instruction": "find my lease"}))
    asyncio.run(d._errand_start({"instruction": "find my lease", "roots": [str(tmp_path)]}))
    assert began == [[str(tmp_path)]]
    d.store.close()


def test_a_quiet_voice_is_heard_to_the_end_of_the_sentence(daemon):
    """Peaks of 0.05-0.10 are this laptop's normal; they used to count as silence."""
    quiet = [speech_frame(1000)] * 200                      # peak 0.03, six seconds
    _arm(daemon)
    _run_hotword(daemon, PacedSource(quiet + SILENCE * 400))
    assert len(daemon.clips) == 1
    assert len(daemon.clips[0]) / 32000 >= 200 * FRAME_S - 0.2


def test_the_transcriber_is_opened_early_only_for_her_name(config, monkeypatch):
    opened = []

    class Early(Live):
        async def connect(self):
            opened.append(self)

    monkeypatch.setattr("assistant.asr.make_live_transport",
                        lambda config: Early(("final", "Open it."), ("turn_complete", "")))
    d = Daemon(config)
    d.dictation._connectivity = lambda: None

    async def go(name_heard):
        called = asyncio.ensure_future(asyncio.sleep(0, name_heard))
        line = asyncio.ensure_future(d._wake_line(called))
        await asyncio.sleep(0.01)
        early = list(opened)
        assert all(live.sent == b"" for live in early)      # nothing leaves yet
        words = await d._wake_words("s", b"\1" * 6400, line) if name_heard else None
        await d._drop_line(line)
        return early, words

    assert asyncio.run(go(False)) == ([], None)
    early, words = asyncio.run(go(True))
    assert words == ("Open it.", None) and opened == early and len(early) == 1
    assert early[0].sent and early[0].closed
    d.store.close()


def test_an_empty_room_is_not_examined_but_a_quiet_voice_is():
    from assistant.wake_guard import WakeGuard

    class Spotter:
        name, SKIPS_A_QUIET_ROOM = "spotter", True
        looks = 0

        def score_window(self, pcm):
            self.looks += 1
            return 0.0

    spotter = Spotter()
    guard = WakeGuard(settings={})
    guard.keyword_model, guard.armed = spotter, True
    room, voice = speech_frame(100), speech_frame(160)      # a fan; barely above it
    for _ in range(200):
        guard.feed(room)
    before = spotter.looks
    for _ in range(100):
        guard.feed(room)
    assert spotter.looks == before
    guard.feed(voice)
    assert spotter.looks == before + 1


class Hears:
    """Knows the owner by loudness 3000; anything else is a stranger."""

    def __init__(self):
        self.seconds = []

    def available(self):
        return True

    def score_owner(self, pcm):
        import array

        self.seconds.append(round(len(pcm) / 32000, 1))
        loud = [abs(s) for s in array.array("h", pcm)]
        return 0.5 if loud and sum(loud) / len(loud) > 1000 and max(loud) <= 3300 else 0.05


def _called(scorer, name, after):
    from assistant.wake_guard import WakeGuard

    guard = WakeGuard(settings={"ecapa_high": 0.33, "ecapa_uncertain": 0.25}, scorer=scorer)
    quiet = speech_frame(20)
    for frame in [quiet] * 40 + [speech_frame(name)] * 27:
        guard.note_frame(frame)
    guard.trigger(keyword_score=0.9)
    for frame in (after + [quiet] * 84)[:84]:
        guard.note_frame(frame)
    return guard.verify()["state"], guard


def test_her_name_and_then_silence_is_judged_on_the_name():
    scorer = Hears()
    state, guard = _called(scorer, 3000, [])
    assert state == "attending" and guard.only_called
    assert scorer.seconds == [0.8]                  # the name, none of the silence


def test_a_stranger_cannot_finish_the_owners_sentence():
    state, _ = _called(Hears(), 3000, [speech_frame(9000)] * 60)
    assert state == "idle"
    state, guard = _called(Hears(), 3000, [speech_frame(3000)] * 60)
    assert state == "attending" and not guard.only_called
    assert _called(Hears(), 9000, [])[0] == "idle"


# The sound plays some sixty times too fast, so the long wait needs room to spare.
@pytest.mark.parametrize("wait_s, calls", [(3.0, 1), (24.0, 2)])
def test_after_her_name_alone_she_waits_for_the_rest(daemon, wait_s, calls):
    tones = []

    async def tone():
        tones.append(1)

    daemon._wake_chime = tone
    _arm(daemon)
    guard = daemon.wake_guard
    settle = guard.verify

    def verify(**kw):
        result = settle(**kw)
        guard.only_called = True
        return result

    guard.verify = verify
    # Her name is only ever heard in speech, not in the quiet between.
    scripted = guard.keyword_model
    hears = scripted.score_window
    scripted.score_window = lambda pcm: hears(pcm) if max(array.array("h", pcm)) > 1000 else 0.0
    room = [speech_frame(20)]
    _run_hotword(daemon, PacedSource(
        _owner_stream(84) + room * int(wait_s / FRAME_S)
        + [speech_frame()] * (60 if calls == 1 else 160) + room * 100))
    # After the long wait she had given up, so the words counted as a new call.
    assert len(tones) == calls and len(daemon.asked) == 1
