"""Her phone line and her voice: no time lost to dialling, a dead line or a stalled render."""
import http.client
import http.server
import json
import threading
import time
import urllib.error

import pytest

from alive import link
from alive.sync import SyncError, SyncRemoteUnreachable
from assistant.tts import SpeechService


@pytest.fixture
def service():
    seen = {"dials": 0, "asked": [], "status": 200, "hang_up": False}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            seen["dials"] += 1
            super().setup()

        def do_POST(self):
            seen["asked"].append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["do"])
            body = b'{"mark": "7", "names": []}'
            self.send_response(seen["status"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = seen["hang_up"]

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    back = link.LinkBackend("https://line.example", "k" * 32)
    back._kept = link._KeptOpen(lambda host: http.client.HTTPConnection("127.0.0.1", server.server_port))
    yield back, seen
    server.shutdown()
    server.server_close()


def test_one_connection_serves_every_question(service):
    back, seen = service
    assert back.wait("") == "7" and back.list("inbox") == [] and back.wait("7") == "7"
    assert seen["dials"] == 1 and seen["asked"] == ["wait", "list", "wait"]


def test_a_connection_that_died_idle_is_dialled_again_unnoticed(service):
    back, seen = service
    seen["hang_up"] = True              # closes without saying so
    assert back.wait("") == "7"
    time.sleep(0.05)
    assert back.wait("") == "7" and seen["dials"] == 2 and len(seen["asked"]) == 2


def test_a_refusal_is_a_refusal_and_no_line_is_unreachable(service):
    back, seen = service
    seen["status"] = 400
    assert back.wait("") is None
    seen["status"] = 409
    with pytest.raises(SyncError, match="409"):
        back.list("inbox")
    back._kept = link._KeptOpen(lambda host: http.client.HTTPConnection("127.0.0.1", 1))
    with pytest.raises(SyncRemoteUnreachable):
        back.say("hi", "k")


def test_a_held_question_gives_up_long_before_the_others():
    asked = {}
    back = link.LinkBackend("https://line.example", "k" * 32)
    back._kept = lambda url, body, headers, timeout: asked.update({json.loads(body)["do"]: timeout}) or b'{"mark": "1", "names": []}'
    back.wait("")
    back.list("inbox")
    assert asked["wait"] < 12 < asked["list"]


def test_a_stalled_voice_is_overtaken_by_a_second_try(monkeypatch):
    monkeypatch.setattr(SpeechService, "STALLED_S", 0.05)
    monkeypatch.setattr(SpeechService, "LAGGARD_S", 0.05)
    calls, over = [], threading.Event()

    class Voice:
        def generate_voice(self, text, **k):
            calls.append(text)
            if len(calls) == 1:
                over.wait(5)
            return {"pcm": b"\1\0" * 50, "sample_rate": 24000, "transcription": text}

    began = time.monotonic()
    audio, ok, _why = SpeechService.__new__(SpeechService)._render_one(Voice(), "All done.")
    over.set()
    assert ok and audio["pcm"] and len(calls) == 2 and time.monotonic() - began < 2
