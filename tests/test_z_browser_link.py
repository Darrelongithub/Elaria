"""Issue #223 Phase 2 (Z lane): browser-link seam contract tests.

Exercises the SHIPPED transport (`assistant.browser_link`) and the
native-host relay against fake pages only, plus the extension files
under `browser/elaria-arena-link/` via node --check and the Node
fake-DOM harness. No real browser, Arena page, account, credential,
cookie, profile, or live send is involved anywhere. A green run here
proves the prototype's own logic on fakes — never real Arena behavior
(selectors, DOM identity, completion, permissions all UNVERIFIED).
"""

from __future__ import annotations

import io
import json
import shutil
import socket
import subprocess
import threading
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from assistant.browser_link import ScopedTabTransport, SendState
from assistant.browser_link.contract import HostError
from assistant.browser_link.framing import encode_frame, read_frame
from assistant.browser_link.native_host import DaemonChannel, NativeHost

REPO = Path(__file__).resolve().parents[1]
EXT = REPO / "browser" / "elaria-arena-link"
ARENA = "https://arena.ai"


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._now = float(start)
        self._mono = 0.0

    def now(self) -> float:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def sleep(self, seconds: float) -> None:
        self._now += seconds
        self._mono += seconds

    def advance(self, seconds: float) -> None:
        self.sleep(seconds)


class FakePage:
    """Fake Arena-like page speaking the adapter's wire shapes."""

    def __init__(self, conversation="conv-main", origin=ARENA):
        self.origin = origin
        self.conversation_key = conversation
        self.page_instance_id = uuid.uuid4().hex
        self.messages: list[dict] = []
        self.streaming = False
        self.login_wall = False
        self.composer_present = True
        self.send_present = True
        self.manual_own_sends = 0
        self.sent_attempts: set[str] = set()
        self.click_count = 0
        self.drop_send = False
        self.corrupt_draft = False
        self.composer_value = ""
        self._next = 0

    def seed(self, speaker, text, complete=True, message_id="auto"):
        self._next += 1
        mid = f"m-{self._next}" if message_id == "auto" else message_id
        self.messages.append(
            {
                "nodeId": self._next,
                "messageId": mid,
                "speaker": speaker,
                "text": text,
                "complete": complete,
            }
        )
        return self._next

    def probe(self):
        return {
            "origin": self.origin,
            "conversationKey": self.conversation_key,
            "pageInstanceId": self.page_instance_id,
            "loginWall": self.login_wall,
            "composerPresent": self.composer_present and not self.login_wall,
            "sendPresent": self.send_present and not self.login_wall,
            "streaming": self.streaming,
            "lastNodeId": self._next,
            "manualOwnSends": self.manual_own_sends,
        }

    def read_rows(self, after, limit):
        out = []
        for msg in self.messages:
            if msg["nodeId"] <= after:
                continue
            out.append(
                {
                    "nodeId": msg["nodeId"],
                    "messageId": msg["messageId"],
                    "speaker": msg["speaker"],
                    "text": msg["text"],
                    "complete": msg["complete"],
                    "metadataVerified": bool(msg["messageId"] and msg["speaker"]),
                    "truncated": False,
                }
            )
        return out[:limit]

    def compose(self, text, attempt_id, identity):
        if identity["origin"] != self.origin:
            return {"clicked": False, "reason": "identity_changed"}
        if identity["conversationKey"] != self.conversation_key:
            return {"clicked": False, "reason": "identity_changed"}
        if identity["pageInstanceId"] != self.page_instance_id:
            return {"clicked": False, "reason": "identity_changed"}
        if self.login_wall:
            return {"clicked": False, "reason": "login_wall"}
        if not self.composer_present or not self.send_present:
            return {"clicked": False, "reason": "composer_missing"}
        if self.streaming:
            return {"clicked": False, "reason": "streaming"}
        if attempt_id in self.sent_attempts:
            return {"clicked": False, "reason": "duplicate_attempt_in_page"}
        self.composer_value = text[:-1] if self.corrupt_draft else text
        if self.composer_value != text:
            return {"clicked": False, "reason": "draft_mismatch"}
        self.sent_attempts.add(attempt_id)
        self.click_count += 1
        self.composer_value = ""
        if not self.drop_send:
            self._next += 1
            self.messages.append(
                {
                    "nodeId": self._next,
                    "messageId": f"own-{self._next}",
                    "speaker": "owner",
                    "text": text,
                    "complete": True,
                }
            )
        return {"clicked": True, "reason": "ok"}


class FakeHost:
    """Tab-based BrowserHost over FakePages (direct seam for transport)."""

    def __init__(self):
        self.pages: dict[int, FakePage] = {}
        self.granted = {ARENA}
        self.installed = True
        self.bindings: dict[str, dict] = {}
        self.stopped: dict[str, str] = {}
        self.calls: list[tuple] = []

    def _page(self, tab_id):
        if not self.installed:
            raise HostError("extension_unavailable")
        page = self.pages.get(tab_id)
        if page is None:
            raise HostError("tab_gone")
        if page.origin not in self.granted:
            raise HostError("host_permission_missing")
        return page

    def probe(self, tab_id):
        self.calls.append(("probe", tab_id))
        return self._page(tab_id).probe()

    def tab_origin(self, tab_id):
        self.calls.append(("tab_origin", tab_id))
        return self._page(tab_id).origin

    def read_messages(self, tab_id, after_node_id, limit):
        self.calls.append(("read", tab_id))
        return self._page(tab_id).read_rows(after_node_id, limit)

    def compose_and_send(self, tab_id, text, attempt_id, identity):
        self.calls.append(("compose", tab_id))
        return self._page(tab_id).compose(text, attempt_id, identity)

    def register_binding(self, binding):
        self.calls.append(("register", binding["tabId"]))
        probe = self.probe(binding["tabId"])
        if probe["pageInstanceId"] != binding["pageInstanceId"]:
            raise HostError("stale_page")
        self.bindings[binding["bindingId"]] = binding

    def stop_session(self, session_id):
        self.stopped[session_id] = "owner_stop"


@pytest.fixture
def world():
    clock = FakeClock()
    host = FakeHost()
    page = FakePage()
    page.seed("assistant", "earlier reply")
    host.pages[101] = page
    transport = ScopedTabTransport(host, clock=clock)
    return clock, host, page, transport


def designate(transport, tab_id=101, session="s1", key="conv-main", ttl=3600):
    out = transport.designate(
        session,
        tab_id,
        expected_origin=ARENA,
        expected_conversation_key=key,
        ttl_seconds=ttl,
    )
    assert out.ok, out.reason
    return out.binding


# ------------------------------------------------------------------ transport


def test_designate_read_send_roundtrip_with_enriched_metadata(world):
    _clock, _host, _page, transport = world
    binding = designate(transport)
    out = transport.send(binding, "héllo 🚀\nsecond line", attempt_id="a1")
    assert out.state is SendState.CONFIRMED
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    sent = [m for m in read.messages if m["text"].startswith("héllo")]
    assert sent and sent[0]["relay_echo"] is True
    assert sent[0]["speaker"] == "owner"
    assert sent[0]["metadata_verified"] is True
    assert sent[0]["identity_stable"] is True
    assert sent[0]["complete"] is True


def test_unverified_adapter_metadata_fails_closed_fields(world):
    _clock, _host, page, transport = world
    page.seed("assistant", "no dom id", message_id=None)
    page.seed(None, "no speaker", message_id="mx")
    binding = designate(transport)
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    by_text = {m["text"]: m for m in read.messages}
    assert by_text["no dom id"]["metadata_verified"] is False
    assert by_text["no dom id"]["message_id"].startswith("node:")
    assert by_text["no speaker"]["metadata_verified"] is False
    assert by_text["no speaker"]["speaker"] is None


def test_forged_expiry_and_old_identical_reconcile_regressions(world):
    clock, _host, page, transport = world
    binding = designate(transport, ttl=2)
    clock.advance(3)
    forged = replace(binding, expires_at=clock.now() + 100)
    out = transport.send(forged, "must not send", attempt_id="x1")
    assert out.state is SendState.STOPPED and out.reason == "wrong_tab"
    assert page.click_count == 0


def test_old_identical_text_does_not_confirm_dropped_send(world):
    _clock, _host, page, transport = world
    page.seed("owner", "same X")
    page.drop_send = True
    binding = designate(transport)
    out = transport.send(binding, "same X", attempt_id="a1", deadline_seconds=2)
    assert out.state is SendState.UNCERTAIN
    rec = transport.reconcile(binding, "a1")
    assert rec.state is SendState.UNCERTAIN
    assert page.click_count == 1


def test_long_portions_consent_and_whitespace_exact(world):
    _clock, _host, page, transport = world
    binding = designate(transport)
    refused = transport.send(binding, "a" * 2000 + " " * 2000 + "b", attempt_id="w1")
    assert refused.state is SendState.REFUSED
    assert refused.reason == "portion_consent_required"
    text = "a" * 2000 + " " * 2000 + "b"
    out = transport.send(
        binding, text, attempt_id="w1", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED
    assert out.parts_total == 3
    own = [m["text"] for m in page.messages if m["speaker"] == "owner"]
    assert "".join(own) == text


def test_logical_batch_reuse_rejected(world):
    _clock, _host, page, transport = world
    binding = designate(transport)
    msg = "a" * 2001
    assert transport.send(
        binding, msg, attempt_id="batch", portion_consent=True
    ).state is SendState.CONFIRMED
    clicks = page.click_count
    again = transport.send(binding, "hi", attempt_id="batch")
    assert again.state is SendState.REFUSED
    assert again.reason == "duplicate_attempt"
    assert page.click_count == clicks


def test_stop_session_visible_and_blocks(world):
    _clock, host, page, transport = world
    binding = designate(transport)
    transport.stop("s1")
    assert transport.status("s1")["state"] == "STOPPED"
    assert host.stopped.get("s1") == "owner_stop"  # relayed to the host seam
    out = transport.send(binding, "blocked", attempt_id="a1")
    assert out.state is SendState.STOPPED
    assert page.click_count == 0


def test_no_activation_surface_used(world):
    _clock, host, _page, transport = world
    binding = designate(transport)
    assert transport.send(binding, "quiet", attempt_id="a1").state is (
        SendState.CONFIRMED
    )
    ops = {call[0] for call in host.calls}
    assert ops <= {"probe", "tab_origin", "read", "compose", "register"}


# ------------------------------------------------------------------- framing


def test_framing_roundtrip_and_caps():
    stream = io.BytesIO()
    frame = encode_frame({"id": 7, "op": "probe", "tabId": 101, "text": "héllo"})
    stream.write(frame)
    stream.write(encode_frame({"id": 8, "ok": True}))
    stream.seek(0)
    assert read_frame(stream)["tabId"] == 101
    assert read_frame(stream) == {"id": 8, "ok": True}
    assert read_frame(stream) is None
    oversized = io.BytesIO()
    oversized.write((8 * 1024 * 1024 + 1).to_bytes(4, "little"))
    oversized.seek(0)
    with pytest.raises(ValueError):
        read_frame(oversized)


# --------------------------------------------------------- native host relay


class FakeExtension:
    """SW-side port protocol over a FakePage (test double for the worker)."""

    def __init__(self, page: FakePage, stream, *, drop_ack_once=False):
        self.page = page
        self.stream = stream
        self.bindings: dict[str, dict] = {}
        self.stopped: dict[str, str] = {}
        self.drop_ack_once = drop_ack_once

    def run(self):
        while True:
            try:
                msg = read_frame(self.stream)
            except (OSError, ValueError):
                return
            if msg is None:
                return
            reply = self._handle(msg)
            reply["id"] = msg.get("id")
            try:
                from assistant.browser_link.framing import write_frame

                write_frame(self.stream, reply)
            except (OSError, ValueError):
                return
            if msg.get("op") == "register" and reply.get("ok"):
                try:
                    write_frame(
                        self.stream,
                        {"type": "event", "event": "binding_registered"},
                    )
                except (OSError, ValueError):
                    return

    def _binding(self, binding_id):
        binding = self.bindings.get(binding_id)
        if binding is None:
            return None, "binding_unknown"
        if binding["sessionId"] in self.stopped:
            return None, self.stopped[binding["sessionId"]]
        return binding, None

    def _handle(self, msg):
        op = msg.get("op")
        if op == "probe":
            return {"ok": True, "result": self.page.probe()}
        if op == "tabOrigin":
            return {"ok": True, "result": {"origin": self.page.origin}}
        if op == "register":
            binding = msg["binding"]
            probe = self.page.probe()
            if probe["pageInstanceId"] != binding["pageInstanceId"]:
                return {"ok": False, "error": "stale_page"}
            self.bindings[binding["bindingId"]] = binding
            return {"ok": True, "result": {"registered": True}}
        if op == "stop":
            self.stopped[msg["sessionId"]] = msg.get("reason") or "owner_stop"
            return {"ok": True, "result": {"stopped": True}}
        if op == "status":
            state = "STOPPED" if msg["sessionId"] in self.stopped else "ARMED"
            return {"ok": True, "result": {"state": state, "reason": "ok", "bindings": []}}
        if op == "read":
            binding, problem = self._binding(msg["bindingId"])
            if problem:
                return {"ok": False, "error": problem}
            return {
                "ok": True,
                "result": self.page.read_rows(msg.get("afterNodeId", 0), msg.get("limit", 50)),
            }
        if op == "send":
            binding, problem = self._binding(msg["bindingId"])
            if problem:
                return {"ok": False, "error": problem}
            identity = {
                "origin": binding["origin"],
                "conversationKey": binding["conversationKey"],
                "pageInstanceId": binding["pageInstanceId"],
            }
            result = self.page.compose(msg["text"], msg["attemptId"], identity)
            if self.drop_ack_once:
                self.drop_ack_once = False
                return {"ok": False, "error": "ack_lost", "uncertain": True}
            return {"ok": True, "result": result}
        return {"ok": False, "error": "unsupported_op"}


@pytest.fixture
def relay_world(tmp_path):
    clock = FakeClock()
    page = FakePage()
    page.seed("assistant", "earlier reply")
    ext_sock, host_sock = socket.socketpair()
    host = NativeHost(
        host_sock.makefile("rb"), host_sock.makefile("wb")
    )
    host.start()
    sock_path = str(tmp_path / "link.sock")
    thread = threading.Thread(target=host.serve_daemon, args=(sock_path,), daemon=True)
    thread.start()
    ext_stream = ext_sock.makefile("rwb")
    extension = FakeExtension(page, ext_stream)
    threading.Thread(target=extension.run, daemon=True).start()
    # The socket file appears at bind(); listen() follows. Retry connect
    # until the daemon actually accepts (bounded, then the test fails).
    channel = DaemonChannel(sock_path)
    last_error: OSError | None = None
    for _ in range(200):
        try:
            channel.connect()
            last_error = None
            break
        except OSError as exc:
            last_error = exc
            clock.sleep(0.01)
    assert last_error is None, f"daemon socket never accepted: {last_error}"
    transport = ScopedTabTransport(channel, clock=clock)
    yield clock, page, extension, channel, transport
    channel.close()


def test_native_host_relay_end_to_end(relay_world):
    _clock, page, extension, channel, transport = relay_world
    binding = designate(transport)
    assert binding.binding_id in extension.bindings
    out = transport.send(binding, "via relay 🚀", attempt_id="r1")
    assert out.state is SendState.CONFIRMED
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    assert read.messages[0]["text"] == "via relay 🚀"
    assert read.messages[0]["relay_echo"] is True
    events = channel.poll_events()
    assert any(e.get("event") == "binding_registered" for e in events)
    transport.stop("s1")
    assert extension.stopped.get("s1") == "owner_stop"
    blocked = transport.send(binding, "blocked", attempt_id="r2")
    assert blocked.state is SendState.STOPPED
    assert page.click_count == 1


def test_native_host_relay_ack_lost_reconciles_by_readback(relay_world):
    _clock, page, extension, _channel, transport = relay_world
    binding = designate(transport)
    extension.drop_ack_once = True
    out = transport.send(binding, "ack lost but landed", attempt_id="r9")
    assert out.state is SendState.CONFIRMED
    assert out.reason == "ack_lost"
    assert page.click_count == 1


# -------------------------------------------------------------- extension files


def test_manifest_least_privilege():
    manifest = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert set(manifest["permissions"]) == {"scripting", "storage", "nativeMessaging"}
    assert manifest["host_permissions"] == ["https://arena.ai/*"]
    blob = json.dumps(manifest)
    for forbidden in ("<all_urls>", "cookies", '"tabs"', "debugger"):
        assert forbidden not in blob


def test_extension_code_has_no_focus_or_storage_access():
    for name in ("content_adapter.js", "service_worker.js"):
        code = "\n".join(
            line
            for line in (EXT / name).read_text(encoding="utf-8").splitlines()
            if not line.strip().startswith("//")
        )
        for forbidden in (".focus(", "localStorage", "sessionStorage", "document.cookie"):
            assert forbidden not in code, f"{name} contains {forbidden}"


def test_js_syntax_and_fake_dom_harness():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable: extension JS not checked")
    for name in ("content_adapter.js", "service_worker.js", "popup.js"):
        proc = subprocess.run(
            [node, "--check", str(EXT / name)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"{name}: {proc.stderr}"
    proc = subprocess.run(
        [node, str(EXT / "test" / "fake_page_harness.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ALL PASS" in proc.stdout
