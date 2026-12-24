"""FIX-HW9 (BUG-HW9) — her spoken words must be her written words.

Owner proof (`bugs.md` BUG-HW9): the stored reply was
"Darrel. Unless you changed it in the last five minutes." and the played +
cached audio said "I definitely haven't changed it, Darrel. Good to know — how
are you doing today?". A Gemini Live session ANSWERS a conversational user
turn; it does not read it aloud. The transport already requested
`output_audio_transcription` but nothing compared it with the source text.

The invariant pinned here: **audio that reaches the speaker is verifiably the
stored reply text, or it is not played.**

* the Live transport captures `server_content.output_transcription.text`
  fragments in arrival order with the PCM and returns them as
  `transcription` (never gated on `finished`, which the Gemini API does not
  send);
* the Live session gets a read-verbatim system instruction (defence in depth
  only — the gate below is the proof);
* the speech service compares the render's transcription with the source as
  an EXACT normalised word sequence (case-folded, punctuation-stripped) BEFORE
  anything is played, written to the cache, or handed to a playback sink;
* a missing, empty, partial, interrupted or divergent transcription journals
  `speech.mismatch` (source + heard text) and degrades to the F33 labelled
  text outcome: nothing played, nothing cached, no second cloud voice;
* the cloud cache identity is versioned so every pre-fix render — warmed acks
  included — is unreachable; only verified renders enter the cache;
* streaming cannot bypass the gate: the transport never receives a playback
  sink, and only verified PCM is sliced to the player afterwards.

[TESTED-ONLY]: fakes for the SDK session, transport and player. The owner's
hardware retest ("what is my name?" / the fox sentence by voice) is the ear
proof; a mismatch refused to labelled text is the fix working.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from assistant import gemini_client as gc
from assistant.tts import (
    SLICE_SECONDS,
    SPEECH_FIDELITY_VERSION,
    SpeechService,
    speech_words,
    transcription_verdict,
)

RATE = 24000
SLICE = int(RATE * SLICE_SECONDS) * 2

# The owner's two sentences from bugs.md BUG-HW9.
DARREL_SOURCE = "Darrel. Unless you changed it in the last five minutes."
DARREL_IMPROVISED = ("I definitely haven't changed it, Darrel. "
                     "Good to know — how are you doing today?")


def _pcm(samples: int = 1200) -> bytes:
    return struct.pack(f"<{samples}h", *[1200 if i % 2 else -1200 for i in range(samples)])


class _VoiceClient:
    """Fake cloud client shaped like GeminiClient.generate_voice's result.

    `transcription` is what the render's output transcription claimed; a
    mismatch or None models the HW9 improvisation / missing transcription.
    The real `GeminiClient.generate_voice` accepts `on_chunk`; the speech
    service must never pass it while the fidelity gate is pending.
    """

    def __init__(self, *, transcription="echo", pcm=None, interrupted=False,
                 omit_transcription=False, chunks=3, strict=False):
        self.transcription = transcription
        self.pcm = pcm if pcm is not None else _pcm(SLICE // 2 * chunks // 2 or 1200)
        self.interrupted = interrupted
        self.omit_transcription = omit_transcription
        self.calls: list[dict] = []
        self.chunks = chunks
        self.strict = strict

    def can_speak(self):
        return True

    def voice_request(self, text, *, voice=None):
        return {"voice_allowed": True, "voice_name": "Flare",
                "voice_requested": "Flare", "canonical_voices": ["Flare"],
                "model": "gemini-3.8-live"}

    def generate_voice(self, text, *, correlation_id="-", on_chunk=None):
        if self.strict and on_chunk is not None:
            raise TypeError("generate_voice() got an unexpected keyword argument 'on_chunk'")
        self.calls.append({"text": text, "on_chunk": on_chunk})
        if on_chunk is not None:
            for start in range(0, len(self.pcm), SLICE):
                on_chunk(self.pcm[start:start + SLICE])
        result = {"pcm": self.pcm, "sample_rate": RATE, "voice_name": "Flare",
                  "usage": {}, "interrupted": self.interrupted}
        if not self.omit_transcription:
            heard = text if self.transcription == "echo" else self.transcription
            result["transcription"] = heard
        return result


def _gemini_config(config, tmp_path, *, player="pw-play"):
    config.raw.setdefault("tts", {})["online_voice"] = "gemini"
    config.raw["tts"]["cache_dir"] = str(tmp_path / "cache")
    config.raw["tts"]["backend"] = "mock"
    config.raw["tts"]["voice_id"] = "elaria-test"
    config.raw["tts"]["player"] = player
    config.raw.setdefault("gemini", {})["voice"] = "Flare"
    config.raw["gemini"]["allowed_voices"] = ["Flare"]
    config.raw["gemini"]["gemini_voice_model"] = "gemini-3.8-live"
    return config


def _service(config, client, *, popen=None, player_runner=None):
    return SpeechService(config, client=client, is_online=lambda: True,
                         popen_factory=popen or _FakeProc,
                         player_runner=player_runner)


class _FakeStdin:
    def __init__(self):
        self.written = bytearray()
        self.closed = False

    def write(self, data):
        if self.closed:
            raise ValueError("write to closed pipe")
        self.written.extend(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, argv, **kwargs):
        self.argv = argv
        self.stdin = _FakeStdin()
        self.returncode = 0
        self.terminated = False
        self.killed = False

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.stdin.close()

    def kill(self):
        self.killed = True


class _OkPlayback:
    def __init__(self, calls):
        self.calls = calls

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")


# ---------------------------------------------------------------------------
# 1. The normaliser and the verdict
# ---------------------------------------------------------------------------

def test_speech_words_folds_case_and_strips_punctuation_only():
    assert speech_words("On it.") == ["on", "it"]
    assert speech_words("  ON   it!! ") == ["on", "it"]
    assert speech_words("Darrel. Unless you changed it in the last five minutes.") == [
        "darrel", "unless", "you", "changed", "it", "in", "the", "last",
        "five", "minutes"]
    # Em dashes, quotes and apostrophes are punctuation, not words.
    assert speech_words("Good to know — how are you doing today?") == [
        "good", "to", "know", "how", "are", "you", "doing", "today"]
    assert speech_words("Don't stop!") == ["don", "t", "stop"]
    assert speech_words("...") == []
    assert speech_words("") == []


def test_transcription_verdict_requires_exact_words_and_fails_closed():
    ok, why = transcription_verdict(
        DARREL_SOURCE,
        {"pcm": _pcm(), "transcription": DARREL_SOURCE,
         "transcription_finished": False, "interrupted": False})
    assert ok is True and "verbatim" in why

    # Punctuation/case-only differences pass (the stated bar).
    ok, _ = transcription_verdict(
        "On it.", {"pcm": _pcm(), "transcription": "on it"})
    assert ok is True
    ok, _ = transcription_verdict(
        "That is done.", {"pcm": _pcm(), "transcription": "That is done!"})
    assert ok is True

    # A divergent render is refused, never a similarity pass.
    ok, why = transcription_verdict(
        DARREL_SOURCE, {"pcm": _pcm(), "transcription": DARREL_IMPROVISED})
    assert ok is False and "differs" in why

    # Extra or missing words are a mismatch, even one word.
    ok, _ = transcription_verdict("On it.", {"pcm": _pcm(), "transcription": "On it now."})
    assert ok is False
    ok, _ = transcription_verdict(
        "On it.", {"pcm": _pcm(), "transcription": "On"})
    assert ok is False

    # Missing / empty / non-string transcription is a refusal (fail closed).
    ok, why = transcription_verdict("On it.", {"pcm": _pcm()})
    assert ok is False and "no output transcription" in why
    assert transcription_verdict("On it.", {"pcm": _pcm(), "transcription": None})[0] is False
    assert transcription_verdict("On it.", {"pcm": _pcm(), "transcription": ""})[0] is False
    assert transcription_verdict("On it.", {"pcm": _pcm(), "transcription": " ... "})[0] is False

    # Empty PCM, empty source, interrupted turn and non-dict results refuse.
    assert transcription_verdict("On it.", {"pcm": b"", "transcription": "On it."})[0] is False
    assert transcription_verdict("...", {"pcm": _pcm(), "transcription": "..."})[0] is False
    assert transcription_verdict(
        "On it.", {"pcm": _pcm(), "transcription": "On it.", "interrupted": True})[0] is False
    assert transcription_verdict("On it.", None)[0] is False


# ---------------------------------------------------------------------------
# 2. The Live transport captures the render's own output transcription
# ---------------------------------------------------------------------------

def _stub_genai(monkeypatch, session):
    """Install a minimal `google.genai.types` double and a fake live connect."""

    class Context:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            return None

    def connect(**kwargs):
        session.connect_kwargs = kwargs
        return Context()

    client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=connect)))
    fake_types = SimpleNamespace(
        LiveConnectConfig=lambda **kw: kw,
        SpeechConfig=lambda **kw: kw,
        VoiceConfig=lambda **kw: kw,
        PrebuiltVoiceConfig=lambda **kw: kw,
        AudioTranscriptionConfig=lambda **kw: kw,
    )
    genai = SimpleNamespace(types=fake_types)
    monkeypatch.setitem(__import__("sys").modules, "google", SimpleNamespace(genai=genai))
    monkeypatch.setitem(__import__("sys").modules, "google.genai", genai)
    transport = gc._SdkTransport.__new__(gc._SdkTransport)
    transport._client = client
    return transport


class _Session:
    """SDK-shaped session: yields server_content messages in order."""

    def __init__(self, messages):
        self.messages = messages
        self.connect_kwargs = None
        self.sent = []

    async def send_client_content(self, **kwargs):
        self.sent.append(kwargs)

    async def receive(self):
        for message in self.messages:
            yield message


def _content(*, parts=None, output_text=None, turn_complete=False,
             interrupted=False, finished=None):
    output = None
    if output_text is not None:
        output = SimpleNamespace(text=output_text)
        if finished is not None:
            output.finished = finished
    server = SimpleNamespace(
        model_turn=SimpleNamespace(parts=[
            SimpleNamespace(inline_data=SimpleNamespace(
                data=data, mime_type="audio/pcm;rate=24000"))
            for data in (parts or [])]),
        output_transcription=output,
        interrupted=interrupted,
        turn_complete=turn_complete,
    )
    return SimpleNamespace(usage_metadata=None, server_content=server)


def test_transport_accumulates_output_transcription_fragments_in_order(monkeypatch):
    session = _Session([
        _content(parts=[_pcm(600)], output_text="Darrel. Unless "),
        _content(parts=[_pcm(600)], output_text="you changed it in "),
        _content(parts=[_pcm(600)], output_text="the last five minutes.",
                 turn_complete=True, finished=True),
    ])
    transport = _stub_genai(monkeypatch, session)
    result = transport.generate_audio("gemini-3.8-live", DARREL_SOURCE, "Flare")
    assert result["transcription"] == DARREL_SOURCE
    assert result["transcription_finished"] is True
    assert result["interrupted"] is False
    assert result["completed"] is True
    assert len(result["pcm"]) == 3 * 1200


def test_transport_does_not_require_the_optional_finished_flag(monkeypatch):
    """The Gemini API never sends `finished` (Vertex only): no gating on it."""
    session = _Session([
        _content(parts=[_pcm(600)], output_text="On it."),
        _content(turn_complete=True),
    ])
    transport = _stub_genai(monkeypatch, session)
    result = transport.generate_audio("gemini-3.8-live", "On it.", "Flare")
    assert result["transcription"] == "On it."
    assert result["transcription_finished"] is False
    assert result["completed"] is True


def test_transport_reports_interrupted_turns_and_empty_transcription(monkeypatch):
    session = _Session([
        _content(parts=[_pcm(600)], output_text=""),
        _content(interrupted=True),
        _content(turn_complete=True),
    ])
    transport = _stub_genai(monkeypatch, session)
    result = transport.generate_audio("gemini-3.8-live", "On it.", "Flare")
    assert result["interrupted"] is True
    assert result["transcription"] == ""


def test_transport_sends_a_read_verbatim_system_instruction(monkeypatch):
    """Defence in depth: the Live session is told to read, not to answer."""
    session = _Session([
        _content(parts=[_pcm(600)], output_text="On it.", turn_complete=True),
    ])
    transport = _stub_genai(monkeypatch, session)
    transport.generate_audio("gemini-3.8-live", "On it.", "Flare")
    config = session.connect_kwargs["config"]
    instruction = config["system_instruction"]["parts"][0]["text"].lower()
    assert "word for word" in instruction
    assert "read" in instruction and "do not answer" in instruction
    assert config["response_modalities"] == ["AUDIO"]
    assert "output_audio_transcription" in config
    assert session.sent and session.sent[0]["turn_complete"] is True


# ---------------------------------------------------------------------------
# 3. The speech service gate: nothing played, nothing cached on a mismatch
# ---------------------------------------------------------------------------

def test_divergent_transcription_is_refused_refuses_journaled_and_labelled(
        config, tmp_path, journal_stream, monkeypatch):
    _gemini_config(config, tmp_path)
    client = _VoiceClient(transcription=DARREL_IMPROVISED)
    playback: list = []
    service = _service(config, client, player_runner=_OkPlayback(playback))
    listened = service.speak(DARREL_SOURCE, play=True, session_id="hw9-bad")

    assert listened.played is False and listened.muted is True
    assert listened.backend == "none" and listened.voice_id == "none"
    assert listened.audio_path is None
    assert "fidelity gate" in (listened.error or "")
    assert playback == [], "the improvised audio reached a player"
    cache = tmp_path / "cache"
    assert not (cache.exists() and list(cache.glob("speech-*.wav"))), \
        "a refused render was cached"
    assert not service._route_cache_path(DARREL_SOURCE).exists()

    lines = [line for line in journal_stream.getvalue().splitlines()
             if " speech.mismatch " in line]
    assert lines, journal_stream.getvalue()
    assert "source=" + repr(DARREL_SOURCE) in lines[0]
    assert "heard=" + repr(DARREL_IMPROVISED) in lines[0]
    assert " refused " in lines[0]
    # The refusal names the reason in status as well — reported silence.
    assert "fidelity gate" in (service.last_voice_error or "")

    # The F33 labelled-text outcome at the daemon boundary.
    from assistant.daemon import Daemon

    daemon = Daemon(config)
    try:
        daemon.speech = SpeechService(config, daemon.store, client=client,
                                      is_online=lambda: True)
        payload = asyncio.run(daemon._maybe_speak_reply(
            DARREL_SOURCE, {"speak": True, "session_id": "hw9-bad"}))
        assert payload["speech_status"] == "text-only"
        assert payload["played"] is False and payload["muted"] is True
        assert "as text" in payload["speech_reason"]
        assert "fidelity gate" in payload["error"]
    finally:
        daemon.store.close()


def test_faithful_transcription_is_played_and_cached(config, tmp_path,
                                                     journal_stream, monkeypatch):
    _gemini_config(config, tmp_path)
    monkeypatch.setattr("assistant.tts.shutil.which",
                        lambda name: f"/usr/bin/{name}")
    client = _VoiceClient()
    playback: list = []
    service = _service(config, client, player_runner=_OkPlayback(playback))
    text = "On it. Sorting 148 files into Finance."
    result = service.speak(text, play=True, session_id="hw9-good")
    assert result.played is True and result.muted is False
    assert result.backend == "gemini-native-audio" and result.voice_id == "Flare"
    assert result.audio_path and result.cached is False
    assert playback, "the verified render never reached the player"
    assert any("tts.synthesised" in line and "verified" in line
               for line in journal_stream.getvalue().splitlines())
    assert "speech.mismatch" not in journal_stream.getvalue()

    # Second utterance: verified cache hit, fast path, zero new cloud calls.
    again = service.speak(text, play=True)
    assert again.cached is True and again.played is True
    assert len(client.calls) == 1


def test_punctuation_and_case_differences_pass_the_gate(config, tmp_path):
    _gemini_config(config, tmp_path)
    # The render's transcription differs only in punctuation and case.
    client = _VoiceClient(transcription="on it")
    service = _service(config, client)
    result = service.speak("On it.", play=False)
    assert result.error is None and result.muted is False
    assert result.audio_path and result.backend == "gemini-native-audio"
    assert result.audio_path.endswith(".wav")


@pytest.mark.parametrize("case", ["missing", "empty", "partial", "interrupted"])
def test_missing_partial_or_interrupted_transcription_is_refused(
        config, tmp_path, journal_stream, case):
    _gemini_config(config, tmp_path)
    if case == "missing":
        client = _VoiceClient(omit_transcription=True)
    elif case == "empty":
        client = _VoiceClient(transcription="")
    elif case == "partial":
        client = _VoiceClient(transcription="Darrel. Unless you")
    else:
        client = _VoiceClient(transcription=DARREL_SOURCE, interrupted=True)
    playback: list = []
    service = _service(config, client, player_runner=_OkPlayback(playback))
    result = service.speak(DARREL_SOURCE, play=True)
    assert result.muted is True and result.played is False
    assert result.audio_path is None
    assert "fidelity gate" in (result.error or "")
    assert playback == []
    cache = tmp_path / "cache"
    assert not (cache.exists() and list(cache.glob("speech-*.wav")))
    assert "speech.mismatch" in journal_stream.getvalue()


def test_refused_render_is_not_persisted_even_as_a_plain_wav_file(config, tmp_path):
    """No write at all: the refused render must not exist as `text`'s audio."""
    _gemini_config(config, tmp_path)
    client = _VoiceClient(transcription=DARREL_IMPROVISED)
    service = _service(config, client)
    dest = tmp_path / "explicit.wav"
    with pytest.raises(Exception, match="fidelity gate"):
        service.synthesize(DARREL_SOURCE, dest=dest)
    assert not dest.exists()
    assert not service._route_cache_path(DARREL_SOURCE).exists()
    assert list((tmp_path / "cache").glob("*.wav")) == [] \
        if (tmp_path / "cache").exists() else True


# ---------------------------------------------------------------------------
# 4. Cache honesty: pre-fix entries are unreachable; version is in the key
# ---------------------------------------------------------------------------

def test_cloud_cache_identity_is_versioned_and_pre_fix_renders_are_unreachable(
        config, tmp_path):
    _gemini_config(config, tmp_path)
    client = _VoiceClient()
    service = _service(config, client)
    identity = service.cloud_cache_identity()
    assert identity["fidelity"] == SPEECH_FIDELITY_VERSION
    assert service.status()["cache_identity"]["fidelity"] == SPEECH_FIDELITY_VERSION

    # Reproduce the PRE-FIX key (no `fidelity` field) and leave a file there,
    # as the owner's machine has from before the fix.
    pre_fix_identity = {k: v for k, v in identity.items() if k != "fidelity"}
    pre_fix_key = json.dumps(
        {"text": DARREL_SOURCE, "backend": "gemini-native-audio",
         "settings": service.settings_hash("gemini"), **pre_fix_identity},
        sort_keys=True)
    cache = tmp_path / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    old_file = cache / f"speech-{hashlib.sha256(pre_fix_key.encode()).hexdigest()[:20]}.wav"
    old_file.write_bytes(b"RIFF-pre-fix-improvisation")
    assert old_file.exists()

    # The pre-fix file is never served as this text's verified audio: the
    # render is refused (nothing verified), and the old bytes are untouched.
    client2 = _VoiceClient(transcription=DARREL_IMPROVISED)
    service._client = client2
    result = service.speak(DARREL_SOURCE, play=False)
    assert result.cached is False
    assert result.audio_path is None
    assert old_file.read_bytes() == b"RIFF-pre-fix-improvisation"

    # With a faithful render, the new key is a NEW file — the old one stays
    # unreachable.
    service._client = _VoiceClient()
    good = service.speak(DARREL_SOURCE, play=False)
    assert good.audio_path and good.cached is False
    assert good.audio_path != str(old_file)
    assert service.speak(DARREL_SOURCE, play=False).cached is True
    assert service.speak(DARREL_SOURCE, play=False).audio_path == good.audio_path


def test_warmed_acks_go_through_the_same_fidelity_gate(config, tmp_path):
    _gemini_config(config, tmp_path)
    from assistant.tts import STANDARD_ACKS

    divergent = _VoiceClient(transcription=DARREL_IMPROVISED)
    service = _service(config, divergent)
    from assistant.tts import TtsUnavailable

    with pytest.raises(TtsUnavailable, match="fidelity gate"):
        service.warm_ack_cache()
    assert not list((tmp_path / "cache").glob("speech-*.wav"))
    assert service.cached_ack("on_it") is None

    faithful = _VoiceClient()
    service._client = faithful
    warmed = service.warm_ack_cache()
    assert set(warmed) == set(STANDARD_ACKS)
    assert service.ack_cache_state()["complete"] is True
    assert len(faithful.calls) == len(STANDARD_ACKS)


# ---------------------------------------------------------------------------
# 5. Streaming cannot bypass the gate
# ---------------------------------------------------------------------------

def test_streaming_never_emits_audio_before_the_gate(config, tmp_path, monkeypatch):
    """A divergent render with streaming enabled: no player spawned, no slice
    fed, and the transport never received a playback sink."""
    _gemini_config(config, tmp_path, player="auto")
    monkeypatch.setattr("assistant.tts.shutil.which",
                        lambda name: f"/usr/bin/{name}")
    procs: list = []

    def popen(argv, **kwargs):
        proc = _FakeProc(argv, **kwargs)
        procs.append(proc)
        return proc

    client = _VoiceClient(transcription=DARREL_IMPROVISED)
    service = _service(config, client, popen=popen)
    result = service.speak(DARREL_SOURCE, play=True, session_id="hw9-stream-bad")
    assert result.played is False and result.muted is True
    assert result.streamed is False
    assert result.first_slice_mark is None
    assert procs == [], "the raw player was spawned for an unverified render"
    assert client.calls and client.calls[0]["on_chunk"] is None, \
        "the transport must not hold the playback sink during verification"


def test_streaming_feeds_only_verified_pcm_after_the_gate(config, tmp_path,
                                                          monkeypatch):
    _gemini_config(config, tmp_path, player="auto")
    monkeypatch.setattr("assistant.tts.shutil.which",
                        lambda name: f"/usr/bin/{name}")
    procs: list = []

    def popen(argv, **kwargs):
        proc = _FakeProc(argv, **kwargs)
        procs.append(proc)
        return proc

    pcm = _pcm(3 * SLICE // 4 + 100)          # 3 slices + a tail
    client = _VoiceClient(pcm=pcm)
    service = _service(config, client, popen=popen)
    result = service.speak("The streamed verified reply.", play=True,
                           session_id="hw9-stream-good")
    assert client.calls[0]["on_chunk"] is None
    assert result.streamed is True and result.played is True
    assert result.synth_mark <= result.first_slice_mark
    assert procs and bytes(procs[0].stdin.written) == pcm, \
        "every slice on the wire is the verified render, in order"


def test_speech_service_never_passes_on_chunk_to_the_transport(config, tmp_path,
                                                              monkeypatch):
    """FIX-HW9: even with streaming enabled, the transport sees NO sink.

    A strict fake whose generate_voice has no `on_chunk` parameter at all is
    valid on the reply path now, because the speech service buffers, verifies,
    then slices the verified PCM itself.
    """
    _gemini_config(config, tmp_path, player="auto")
    monkeypatch.setattr("assistant.tts.shutil.which",
                        lambda name: f"/usr/bin/{name}")
    client = _VoiceClient(strict=True)
    service = _service(config, client)
    result = service.speak("Strict fake words.", play=True, session_id="hw9-strict")
    assert result.error is None and result.played is True
    assert result.streamed is True
    assert client.calls and client.calls[0]["on_chunk"] is None


def test_midstream_player_failure_still_delivers_the_verified_wav(config, tmp_path,
                                                                  monkeypatch):
    """The wav is verified and written BEFORE streaming, so a player that dies
    mid-stream falls back to whole-wav playback of verified audio only."""
    _gemini_config(config, tmp_path, player="auto")
    monkeypatch.setattr("assistant.tts.shutil.which",
                        lambda name: f"/usr/bin/{name}")

    class _DyingStdin(_FakeStdin):
        def __init__(self):
            super().__init__()
            self.writes = 0

        def write(self, data):
            self.writes += 1
            if self.writes > 1:
                raise BrokenPipeError("player died mid-stream")
            super().write(data)

    class _DyingProc(_FakeProc):
        def __init__(self, argv, **kwargs):
            super().__init__(argv, **kwargs)
            self.stdin = _DyingStdin()
            self.returncode = 1

    client = _VoiceClient()
    service = _service(config, client, popen=lambda argv, **k: _DyingProc(argv, **k))
    playback: list = []
    service._player_runner = _OkPlayback(playback)
    result = service.speak("Still must be heard.", play=True)
    assert result.streamed is True, "the first verified slice WAS streamed"
    assert result.first_slice_mark is not None
    assert result.played is True and playback, \
        "audio is never lost: the verified wav reaches the ear on stream failure"
    # What fallback playback receives is the verified render, not the stream tail.
    assert result.audio_path and Path(result.audio_path).read_bytes()[44:] == client.pcm


def _parts(config, monkeypatch, heard, spoken=None):
    """Judge three renders that came back without a transcript."""
    texts = ["Send it to Sam now.", "Do not send it to Mum.", "Then call the bank."]
    takes = [{"pcm": _pcm(), "sample_rate": 24000, "transcription": t} for t in
             (spoken or ["", "", ""])]
    service = _service(config, _VoiceClient(transcription=""))
    listens: list = []

    def hear(pcm, rate, trim=False):
        listens.append(len(pcm))
        return heard if len(listens) == 1 else ""

    monkeypatch.setattr(service.listener, "hear", hear)
    monkeypatch.setattr(service, "_can_retry_render", lambda audio: False)
    return service._judge_parts(None, texts, takes), listens


def test_untranscribed_parts_are_listened_to_once_together(config, monkeypatch):
    done, listens = _parts(config, monkeypatch,
                           "Send it to Sam now. Do not send it to Mum. Then call the bank.")
    assert [ok for _take, ok, _why in done] == [True] * 3 and len(listens) == 1


def test_a_lost_not_in_one_part_is_never_passed(config, monkeypatch):
    done, _ = _parts(config, monkeypatch,
                     "Send it to Sam now. Do send it to Mum. Then call the bank.")
    assert not any(ok for _take, ok, _why in done)


def test_a_part_with_wrong_words_is_not_saved_by_its_neighbours(config, monkeypatch):
    done, _ = _parts(config, monkeypatch, "Send it to Sam now. Then call the bank.",
                     ["", "Do send it to Mum.", ""])
    assert [ok for _take, ok, _why in done] == [True, False, True]


def test_a_long_reply_is_cut_into_a_few_parts_that_keep_every_word():
    from assistant.tts import split_speech

    text = " ".join(f"This is sentence number {n}, and it goes on a bit." for n in range(9))
    assert " ".join(split_speech(text)) == text and 2 <= len(split_speech(text)) <= 4
    assert split_speech("Done. It's open.") == ["Done. It's open."]


def test_a_stalled_part_is_asked_for_again_and_order_is_kept(config):
    import threading

    release, asked = threading.Event(), []

    class Client:
        def generate_voice(self, part, correlation_id):
            asked.append(part)
            if part == "two" and asked.count("two") == 1:
                release.wait(10)
            return {"said": part}

    service = _service(config, _VoiceClient(transcription=""))
    service.LAGGARD_S = 0.05
    try:
        takes = service._take_parts(Client(), ["one", "two", "three"])
        assert not release.is_set()
        assert [t["said"] for t in takes] == ["one", "two", "three"]
        assert asked.count("two") == 2 and asked.count("one") == 1
    finally:
        release.set()


def test_a_part_that_cannot_be_rendered_still_raises(config):
    class Client:
        def generate_voice(self, part, correlation_id):
            raise RuntimeError("no voice")

    with pytest.raises(RuntimeError, match="no voice"):
        _service(config, _VoiceClient(transcription=""))._take_parts(Client(), ["one", "two"])


def test_a_quick_listen_can_only_say_yes():
    from assistant.listener import listen_for

    class Ears:
        def __init__(self, quick, full):
            self.said, self.full = quick, full
            self.asked = 0

        def quick(self, pcm, rate):
            return self.said

        def hear(self, pcm, rate):
            self.asked += 1
            return self.full

    def good(said):
        return said == "It's open."

    sure = Ears("It's open.", "never needed")
    assert listen_for(sure, b"", 24000, good) == "It's open." and sure.asked == 0
    unsure = Ears("It's open. It's open.", "It's not open.")
    assert listen_for(unsure, b"", 24000, good) == "It's not open." and unsure.asked == 1
