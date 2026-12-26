"""The console's tabs: what leaves the daemon, what the buttons do, and her voice as he set it."""
from __future__ import annotations

import importlib.util
import json
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from assistant import board, persona
from assistant.reception import Reception
from assistant.voice_shade import Shade, shaded, tidy

ROOT = Path(__file__).parents[1]


def _desk(tmp_path):
    desk = Reception(tmp_path / "guests.json", "Sam", lambda p: json.dumps({"reply": "I'll ask Sam.", "ask": "Free Saturday?"}))
    desk.hear("254700000001", ["can we meet saturday"], "Amy")
    return desk


def _build(desk, **more):
    return board.build(**{"owner": "Sam", "company": False, "now": {}, "focus": None, "reception": desk, "facts": lambda: [], **more})


def test_a_person_is_shown_without_their_number(tmp_path):
    desk = _desk(tmp_path)
    who = board.tag("254700000001")
    made = _build(desk, view="messages", person=who)
    assert "254700000001" not in json.dumps(made)
    assert made["counts"]["asks"] == 1 and made["people"][0]["asks"][0]["text"]
    assert [t["who"] for t in made["people"][0]["turns"]] == ["them", "her"]
    assert "turns" not in _build(desk, view="chat")["people"][0]


def test_with_company_only_counts_leave(tmp_path):
    made = _build(_desk(tmp_path), company=True, view="activity", lists={"shopping": ["milk"]},
                  reminders=[{"id": 1, "due": 5.0, "text": "call the bank"}], chat=lambda n: [])
    assert not any(word in json.dumps(made) for word in ("Amy", "saturday", "milk", "bank"))
    assert made["counts"] == {"asks": 1, "reminders": 1, "jobs": 0}


def test_a_full_board_fits_on_one_line(tmp_path):
    desk = _desk(tmp_path)
    person = desk.people["254700000001"]
    person["turns"] = [{"who": "Them", "text": "\U0001f600 " * 400, "at": time.time()}] * 40
    facts = [{"id": i, "kind": "profile", "text": "x" * 220} for i in range(400)]
    for view in board.VIEWS:
        made = _build(desk, view=view, person=board.tag("254700000001"), facts=lambda: facts,
                      chat=lambda n: [{"id": 1, "role": "user", "text": "\u00e9" * 1200, "ts": "2026-12-26T10:00:00+00:00"}] * n)
        assert len(json.dumps(made)) < 60_000, view


def test_activity_is_in_order_whichever_way_it_came(tmp_path):
    desk = _desk(tmp_path)
    rows = _build(desk, view="activity", chat=lambda n: [{"id": 1, "role": "user", "text": "open maps", "ts": "2020-01-01T10:00:00+00:00", "channel": "voice"}],
                  reminded=lambda: [{"due": 5.0, "text": "drink water"}])["happened"]
    assert [r["text"] for r in rows[:2]] == ["drink water", "open maps"]
    assert rows[-1]["who"] == "tiema to Amy" and rows[-2]["who"] == "Amy"


def _call(loop_daemon, method, **params):
    from assistant.ipc import call

    return call(loop_daemon.config.socket_path, method, params)


def test_buttons_and_settings_on_a_real_daemon(running_daemon):
    daemon, _server = running_daemon
    made = _call(daemon, "console.board", view="settings", person="")
    assert made["settings"]["voice_pitch"] == 0
    assert _call(daemon, "console.act", do="set", id="voice_pitch", text="-2")["done"]
    assert _call(daemon, "console.act", do="set", id="voice_pace", text="0.1")["done"]
    assert daemon.speech.shade == (-2.0, 0.7)                  # held inside what still sounds like her
    _call(daemon, "console.act", do="set", id="verbosity", text="chatty")
    daemon.speech.shade, daemon.governor.verbosity = (0.0, 1.0), "normal"
    daemon._restore_settings()
    assert daemon.speech.shade == (-2.0, 0.7) and daemon.governor.verbosity == "chatty"
    for key, value in (("voice_lock", "off"), ("lock", "off"), ("verbosity", "rude"), ("voice_pitch", "nan"), ("gemini", "x")):
        with pytest.raises(Exception):  # noqa: B017 - any refusal will do; the state below is the check
            _call(daemon, "console.act", do="set", id=key, text=value)
    assert daemon._lock_on and daemon.speech.shade == (-2.0, 0.7)
    assert _call(daemon, "console.act", do="set", id="wake", text="off")["done"]
    daemon._hotword_wanted = True                              # what a restart reads from the config
    daemon._restore_settings()
    assert not daemon._hotword_wanted and _call(daemon, "console.board", view="settings", person="")["settings"]["wake"] == "off"
    _call(daemon, "console.act", do="add", id="shopping", text="milk")
    assert _call(daemon, "console.board", view="plans", person="")["lists"] == {"shopping": ["milk"]}
    _call(daemon, "console.act", do="set", id="company", text="on")
    assert "lists" not in _call(daemon, "console.board", view="plans", person="")
    assert not _call(daemon, "console.act", do="tick", id="shopping", text="milk")["done"]


def test_an_answer_that_did_not_go_is_not_called_sent(running_daemon, tmp_path):
    daemon, _server = running_daemon
    desk = daemon._front_desk = _desk(tmp_path)
    daemon._phone = SimpleNamespace(tell=lambda who, words: "That didn't reach Amy.", reception=desk)
    who = board.tag("254700000001")
    got = _call(daemon, "console.act", do="tell", id=who, text="yes")
    assert not got["done"] and desk.waiting()
    daemon._phone.tell = lambda w, words: desk.told(w, words) or "Told Amy."
    assert _call(daemon, "console.act", do="tell", id=who, text="yes")["done"] and not desk.waiting()


def test_her_voice_is_lower_and_slower_by_as_much_as_asked():
    rate = 24000
    tone = (8000 * np.sin(2 * np.pi * 220 * np.arange(rate * 2) / rate)).astype("<i2").tobytes()
    for pitch, pace in ((-1.5, 0.92), (-4, 1.0), (0, 0.8), (2, 1.2)):
        made = np.frombuffer(shaded(tone, rate, pitch, pace), "<i2").astype(float)
        heard = np.argmax(np.abs(np.fft.rfft(made * np.hanning(len(made))))) * rate / len(made)
        assert heard == pytest.approx(220 * 2 ** (pitch / 12), abs=1.5)
        assert len(made) / rate == pytest.approx(2 / pace, abs=0.12)
        assert np.abs(np.diff(made[2400:-4800])).max() < 800        # no clicks where the slices meet
    assert shaded(tone, rate, 0, 1) == tone
    parts = Shade(-1.5, 0.92, rate)
    assert len(b"".join(parts.feed(tone[i:i + 977]) for i in range(0, len(tone), 977))) > len(tone)
    assert tidy(-99, 9) == (-6.0, 1.3)


def test_what_is_kept_on_disk_stays_as_it_was_made(running_daemon, tmp_path, monkeypatch):
    speech = running_daemon[0].speech
    path, played = tmp_path / "a.wav", []
    speech.write_wav(path, b"\x10\x00" * 24000, 24000)
    before = path.read_bytes()

    def play(made, **about):
        with wave.open(str(made)) as wav:
            played.append(wav.getnframes())
        return {"played": True}
    monkeypatch.setattr(speech, "_play_one", play)
    speech.shade = (0.0, 0.8)
    assert speech.play_audio(path) and played[0] > 28000 and path.read_bytes() == before


def test_the_sliders_reach_her_instructions():
    assert persona.manner(0.7, "normal") == ""
    assert "blunt" in persona.manner(1.0, "normal") and "short" in persona.manner(0.7, "quiet")


def test_the_bridge_takes_only_known_screens_and_buttons():
    spec = importlib.util.spec_from_file_location("console_bridge_board", ROOT / "console" / "bridge.py")
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    assert set(bridge.VIEWS) == set(board.VIEWS)
    good = {"t": "act", "id": 1, "do": "set", "on": "voice_pitch", "text": "-1"}
    assert bridge.valid_act(good) and bridge.valid_look({"t": "look", "view": "plans", "person": ""})
    assert not bridge.valid_act({**good, "do": "undo"}) and not bridge.valid_act({**good, "extra": 1})
    assert not bridge.valid_look({"t": "look", "view": "plans", "person": "../x"})


def test_the_owners_own_two_threads():
    import threading
    from types import SimpleNamespace

    from assistant import board
    desk = SimpleNamespace(_lock=threading.Lock(), waiting=lambda: [], people={"ig:amy": {"name": "Amy", "place": "Instagram", "at": 5, "asks": [], "turns": [
        {"who": "Them", "text": "saturday?", "at": 1}, {"who": "Tiema", "text": "lemme ask", "at": 2}, {"who": "Sam", "text": "yes, 3pm", "at": 3}]}})
    chat = lambda n: [{"id": 1, "role": "user", "text": "hey", "ts": "2026-12-26T10:00:00+00:00", "channel": "voice"},  # noqa: E731
                      {"id": 2, "role": "assistant", "text": "what", "ts": "2026-12-26T10:00:02+00:00", "channel": "voice"}]
    made = lambda person, company=False: board.build(owner="Sam", company=company, now={}, focus=None, reception=desk, chat=chat, view="messages", person=person)  # noqa: E731
    assert [t["text"] for t in made(board.MINE)["own"]["mine"]] == ["hey", "what"]
    said = made(board.SAYS)["own"]["says"]
    assert [(t["name"], t["text"]) for t in said] == [("Amy", "yes, 3pm")] and "ig:" not in str(said)
    assert len(made("")["own"]["mine"]) == 1                    # only the last line, for the list
    assert "own" not in made(board.MINE, company=True)
