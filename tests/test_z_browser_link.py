"""Issue #223 Phase 2 (Z lane) + PR #228 review round: browser-link tests.

Exercises the SHIPPED transport (`assistant.browser_link`) against fake
pages speaking the current adapter wire shapes, the shipped native-host
relay (in-process socketpair units + hardening), a shipped-together
bridge into O's coordinator core (`assistant.hands.core`, read-only
use), and — in the bridge E2E — the real chain:

    coordinator transport -> Unix socket -> native host process
    -> framed stdio -> extension worker (real JS) -> scripting
    injection -> content adapter (real JS) -> fake page (separate VM)

No real browser, Arena page, account, credential, cookie, profile, or
live send is involved. Green here proves prototype logic on fakes —
never real Arena behavior (selectors, markers, DOM identity, completion
semantics, background-tab behavior all remain UNVERIFIED).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from assistant.browser_link import ScopedTabTransport, SendState
from assistant.browser_link.contract import AckLost, HostError
from assistant.browser_link.framing import encode_frame, read_frame, write_frame
from assistant.browser_link.native_host import (
    DaemonChannel,
    NativeHost,
    _peer_uid,
    default_socket_path,
)

REPO = Path(__file__).resolve().parents[1]
EXT = REPO / "browser" / "elaria-arena-link"
ARENA = "https://arena.ai"
NODE = shutil.which("node")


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
    """Fake Arena-like page speaking the CURRENT adapter wire shapes.

    `role` uses the adapter vocabulary ("assistant"/"own"/None);
    `complete_state` mirrors the adapter's completion evidence model:
    "complete" (positive node marker), "streaming" (node marked
    streaming), "unknown" (no marker). A page-level busy marker
    downgrades "complete" nodes to streaming, exactly like the adapter.
    """

    def __init__(self, conversation="conv-main", origin=ARENA):
        self.origin = origin
        self.conversation_key = conversation
        self.page_instance_id = uuid.uuid4().hex
        self.messages: list[dict] = []
        self.page_streaming = False
        self.login_wall = False
        self.composer_present = True
        self.send_present = True
        self.manual_own_sends = 0
        self.sent_attempts: set[str] = set()
        self.click_count = 0
        self.drop_send = False
        self.corrupt_draft = False
        self.reverse_reads = False
        self.composer_value = ""
        self._next = 0

    def seed(
        self,
        role,
        text,
        *,
        message_id="auto",
        complete_state="complete",
        truncated=False,
    ):
        self._next += 1
        mid = f"m-{self._next}" if message_id == "auto" else message_id
        self.messages.append(
            {
                "nodeId": self._next,
                "messageId": mid,
                "role": role,
                "text": text,
                "complete_state": complete_state,
                "truncated": truncated,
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
            "streaming": self.page_streaming,
            "pageStreaming": self.page_streaming,
            "lastNodeId": self._next,
            "manualOwnSends": self.manual_own_sends,
        }

    def read_rows(self, after, limit):
        out = []
        for msg in self.messages:
            if msg["nodeId"] <= after:
                continue
            completion = msg["complete_state"]
            if self.page_streaming and completion == "complete":
                completion = "streaming"
            out.append(
                {
                    "nodeId": msg["nodeId"],
                    "messageId": msg["messageId"],
                    "identityStable": bool(msg["messageId"]),
                    "role": msg["role"],
                    "roleVerified": msg["role"] is not None,
                    "text": msg["text"],
                    "truncated": msg["truncated"],
                    "complete": completion == "complete",
                    "completionState": completion,
                    "pageStreaming": self.page_streaming,
                }
            )
        if self.reverse_reads:
            out.reverse()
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
        if self.page_streaming:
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
                    "role": "own",
                    "text": text,
                    "complete_state": "complete",
                    "truncated": False,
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
        self.drop_ack_once = False
        self.on_compose = None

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
        result = self._page(tab_id).compose(text, attempt_id, identity)
        if self.on_compose is not None:
            self.on_compose()
        if self.drop_ack_once:
            self.drop_ack_once = False
            raise AckLost("ack_lost")
        return result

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


# ------------------------------------------------------------------- framing


def test_framing_roundtrip_and_caps():
    import io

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


# ------------------------------------------------------------------ transport


def test_designate_read_send_roundtrip_o_schema(world):
    _clock, _host, _page, transport = world
    binding = designate(transport)
    out = transport.send(binding, "héllo 🚀\nsecond line", attempt_id="a1")
    assert out.state is SendState.CONFIRMED
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    sent = [m for m in read.messages if m["text"].startswith("héllo")]
    assert sent and sent[0]["relay_echo"] is True
    assert sent[0]["role"] == "own"
    assert sent[0]["role_verified"] is True
    assert sent[0]["identity_stable"] is True
    assert sent[0]["complete"] is True
    assert sent[0]["completion_state"] == "complete"
    assert sent[0]["truncated"] is False


def test_unverified_evidence_stays_unverified(world):
    _clock, _host, page, transport = world
    page.seed("assistant", "no dom id", message_id=None)
    page.seed(None, "no role", message_id="mx")
    page.seed("assistant", "unknown completion", complete_state="unknown")
    page.seed("assistant", "still streaming", complete_state="streaming")
    page.seed("assistant", "clipped", truncated=True)
    binding = designate(transport)
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    by_text = {m["text"]: m for m in read.messages}
    assert by_text["no dom id"]["identity_stable"] is False
    assert by_text["no dom id"]["message_id"] is None
    assert by_text["no role"]["role"] is None
    assert by_text["no role"]["role_verified"] is False
    assert by_text["unknown completion"]["complete"] is False
    assert by_text["unknown completion"]["completion_state"] == "unknown"
    assert by_text["still streaming"]["complete"] is False
    assert by_text["still streaming"]["completion_state"] == "streaming"
    assert by_text["clipped"]["truncated"] is True


def test_busy_page_downgrades_marked_nodes(world):
    _clock, _host, page, transport = world
    page.seed("assistant", "marked complete")
    binding = designate(transport)
    page.page_streaming = True
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    row = read.messages[0]
    assert row["complete"] is False
    assert row["completion_state"] == "streaming"


def test_out_of_order_rows_fail_closed(world):
    _clock, _host, page, transport = world
    page.seed("assistant", "second")
    binding = designate(transport)
    page.reverse_reads = True
    read = transport.read(binding, after_node_id=0)
    assert read.ok is False
    assert read.reason == "read_order_invalid"
    assert transport.status("s1")["state"] == "STOPPED"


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
    page.seed("own", "same X")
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
    out = transport.send(binding, text, attempt_id="w1", portion_consent=True)
    assert out.state is SendState.CONFIRMED
    assert out.parts_total == 3
    own = [m["text"] for m in page.messages if m["role"] == "own"]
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
    assert host.stopped.get("s1") == "owner_stop"
    out = transport.send(binding, "blocked", attempt_id="a1")
    assert out.state is SendState.STOPPED
    assert page.click_count == 0


def test_stop_during_dispatch_is_uncertain_and_never_retried(world):
    _clock, host, page, transport = world
    binding = designate(transport)
    host.on_compose = lambda: transport.stop("s1")
    out = transport.send(binding, "in flight", attempt_id="race-1")
    # The click happened (stop processed after dispatch): the outcome is
    # honestly UNCERTAIN, the session is stopped, and no retry occurs.
    assert out.state is SendState.UNCERTAIN
    assert page.click_count == 1
    assert transport.status("s1")["state"] == "STOPPED"
    again = transport.send(binding, "in flight", attempt_id="race-1")
    assert again.state is not SendState.CONFIRMED
    assert page.click_count == 1
    rec = transport.reconcile(binding, "race-1")
    assert rec.state is not SendState.CONFIRMED
    assert page.click_count == 1


def test_ack_lost_reconciles_by_readback(world):
    _clock, host, page, transport = world
    binding = designate(transport)
    host.drop_ack_once = True
    out = transport.send(binding, "ack lost but landed", attempt_id="a9")
    assert out.state is SendState.CONFIRMED
    assert out.reason == "ack_lost"
    assert page.click_count == 1


def test_no_activation_surface_used(world):
    _clock, host, _page, transport = world
    binding = designate(transport)
    assert transport.send(binding, "quiet", attempt_id="a1").state is (
        SendState.CONFIRMED
    )
    ops = {call[0] for call in host.calls}
    assert ops <= {"probe", "tab_origin", "read", "compose", "register"}


# --------------------------------------------- O coordinator schema + bridge
#
# The predicates below mirror O's OwnerScopedRelay._valid_row (O branch
# #227, reviewed on PR #228) verbatim, and the bridge mirrors its
# poll_once row handling. O's relay orchestration has not merged to main
# yet, so this test drives the SHIPPED main coordinator core
# (assistant.hands.core.Coordinator) with rows produced by the SHIPPED
# Z transport. When #227 merges, OwnerScopedRelay can consume
# ScopedTabTransport directly (it already implements the
# ScopedRelayTransport protocol: designate/read/send/reconcile/
# recover_inflight/stop/status).


def _o_valid_row(row, *, allow_incomplete: bool) -> bool:
    if not isinstance(row, dict):
        return False
    if (
        type(row.get("node_id")) is not int
        or row["node_id"] < 1
        or type(row.get("text")) is not str
        or type(row.get("role")) is not str
        or row["role"] not in {"assistant", "own"}
        or row.get("role_verified") is not True
        or row.get("identity_stable") is not True
        or type(row.get("complete")) is not bool
        or type(row.get("truncated")) is not bool
        or type(row.get("relay_echo")) is not bool
    ):
        return False
    if row["truncated"] or len(row["text"]) > 200_000:
        return False
    return allow_incomplete or row["complete"]


def _two_tab_world():
    clock = FakeClock()
    host = FakeHost()
    page_a = FakePage(conversation="conv-a")
    page_b = FakePage(conversation="conv-b")
    host.pages[101] = page_a
    host.pages[102] = page_b
    transport = ScopedTabTransport(host, clock=clock)
    binding_a = designate(transport, tab_id=101, key="conv-a")
    binding_b = designate(transport, tab_id=102, key="conv-b")
    return clock, host, page_a, page_b, transport, binding_a, binding_b


def test_rows_satisfy_o_contract_only_with_verified_evidence():
    _clock, _host, page_a, _page_b, transport, binding_a, _bb = _two_tab_world()
    page_a.seed("assistant", "verified reply")
    read = transport.read(binding_a, after_node_id=0)
    assert read.ok
    assert all(_o_valid_row(r, allow_incomplete=True) for r in read.messages)
    assert all(_o_valid_row(r, allow_incomplete=False) for r in read.messages)

    _c, _h, page_a2, _pb, transport2, binding_a2, _b2 = _two_tab_world()
    page_a2.seed("assistant", "no stable id", message_id=None)
    read2 = transport2.read(binding_a2, after_node_id=0)
    assert read2.ok
    assert not _o_valid_row(read2.messages[0], allow_incomplete=True)

    _c, _h, page_a3, _pb, transport3, binding_a3, _b3 = _two_tab_world()
    page_a3.seed("assistant", "streaming", complete_state="streaming")
    read3 = transport3.read(binding_a3, after_node_id=0)
    assert read3.ok
    assert _o_valid_row(read3.messages[0], allow_incomplete=True)
    assert not _o_valid_row(read3.messages[0], allow_incomplete=False)


def test_shipped_coordinator_bridge_relays_exactly_once():
    from assistant.hands.core import (
        Coordinator,
        Observation,
        SessionRules,
        TabIdentity,
    )

    clock, _host, page_a, page_b, transport, binding_a, binding_b = _two_tab_world()
    page_a.seed("assistant", "earlier reply from A")
    page_a.seed("assistant", "relay me please 🚀")
    tabs = (
        TabIdentity("101", binding_a.binding_id),
        TabIdentity("102", binding_b.binding_id),
    )
    rules = SessionRules("s1", tabs, 20, 10, clock.now() + 3600)
    coordinator = Coordinator.start(rules, owner_armed=True, now=clock.now())

    read = transport.read(binding_a, after_node_id=0)
    assert read.ok
    relay = None
    for row in read.messages:
        # Mirror O #227 poll_once: invalid -> refuse; incomplete -> wait.
        assert _o_valid_row(row, allow_incomplete=True), row
        if not row["complete"]:
            continue
        observation = Observation(
            tab=tabs[0],
            text=row["text"],
            observed_at=clock.now(),
            message_id=str(row["node_id"]),
            speaker="assistant" if row["role"] == "assistant" else "owner",
            complete=True,
            state="ready",
            relay_echo=row["relay_echo"],
            metadata_verified=True,
            identity_stable=True,
        )
        decision = coordinator.observe(observation, now=clock.now())
        if decision.status == "relay-ready":
            relay = decision.relay
    assert relay is not None and relay.text == "relay me please 🚀"

    assert coordinator.claim_send(relay, now=clock.now(), state="ready")
    outcome = transport.send(
        binding_b, relay.text, attempt_id=relay.proposal_id, deadline_seconds=10.0
    )
    assert outcome.state is SendState.CONFIRMED
    assert outcome.attempt_id == relay.proposal_id
    receipt = coordinator.send_result(relay, confirmed=True, now=clock.now())
    assert receipt.status == "sent"
    assert page_b.click_count == 1
    own_b = [m["text"] for m in page_b.messages if m["role"] == "own"]
    assert own_b == ["relay me please 🚀"]


def test_shipped_coordinator_bridge_refuses_unverified_and_waits_streaming():
    from assistant.hands.core import (
        Coordinator,
        SessionRules,
        TabIdentity,
    )

    clock, _host, page_a, page_b, transport, binding_a, binding_b = _two_tab_world()
    tabs = (
        TabIdentity("101", binding_a.binding_id),
        TabIdentity("102", binding_b.binding_id),
    )
    rules = SessionRules("s1", tabs, 20, 10, clock.now() + 3600)
    coordinator = Coordinator.start(rules, owner_armed=True, now=clock.now())

    page_a.seed("assistant", "unstable identity", message_id=None)
    read = transport.read(binding_a, after_node_id=0)
    assert read.ok
    assert not _o_valid_row(read.messages[0], allow_incomplete=True)
    assert page_b.click_count == 0  # refused before observe/dispatch

    page_a.seed("assistant", "partial…", complete_state="streaming")
    read = transport.read(binding_a, after_node_id=1)
    assert read.ok
    row = read.messages[0]
    assert _o_valid_row(row, allow_incomplete=True)
    assert row["complete"] is False  # O holds cursor: waiting, never dispatched
    assert page_b.click_count == 0
    assert coordinator.proposals == {}


# ------------------------------------------------- native host unit behavior


class _ScriptedExtension:
    """Responder on the extension side of a socketpair (host unit test)."""

    def __init__(self, sock, handler):
        self.sock = sock
        self.stream = sock.makefile("rwb")
        self.handler = handler
        self.received: list[dict] = []

    def run(self):
        while True:
            try:
                msg = read_frame(self.stream)
            except (OSError, ValueError):
                return
            if msg is None:
                return
            self.received.append(msg)
            reply = self.handler(msg)
            if reply == "close":
                # Shut down the RAW socket: closing only the makefile
                # leaves the fd alive while the fixture references it,
                # and the peer would never observe EOF.
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.sock.close()
                return
            if reply is None:
                continue
            reply = dict(reply)
            reply["id"] = msg.get("id")
            try:
                write_frame(self.stream, reply)
            except (OSError, ValueError):
                return


@pytest.fixture
def scripted_host():
    ext_sock, host_sock = socket.socketpair()
    holder: dict = {}

    def start(handler, *, timeout=30.0):
        host = NativeHost(
            host_sock.makefile("rb"),
            host_sock.makefile("wb"),
            request_timeout=timeout,
        )
        host.start()
        ext = _ScriptedExtension(ext_sock, handler)
        holder["ext"] = ext
        holder["thread"] = threading.Thread(target=ext.run, daemon=True)
        holder["thread"].start()
        return host

    yield start
    for s in (ext_sock, host_sock):
        try:
            s.close()
        except OSError:
            pass


def test_native_host_request_routing_and_events(scripted_host):
    def handler(msg):
        if msg.get("op") == "probe":
            return {"ok": True, "result": {"origin": ARENA}}
        return {"ok": False, "error": "unsupported_op"}

    host = scripted_host(handler)
    result = host.port.request({"op": "probe", "tabId": 101})
    assert result == {"origin": ARENA}
    assert host.handle_daemon_message({"id": 9, "op": "nope"})["error"] == "unsupported_op"
    reply = host.handle_daemon_message({"id": 10, "op": "pollEvents"})
    assert reply["ok"] is True and reply["result"]["events"] == []


def test_native_host_timeout_fails_closed(scripted_host):
    host = scripted_host(lambda msg: None, timeout=0.3)
    with pytest.raises(HostError) as caught:
        host.port.request({"op": "probe", "tabId": 101})
    assert caught.value.reason == "host_timeout"


def test_native_host_disconnect_fails_pending_and_signals_close(scripted_host):
    host = scripted_host(lambda msg: "close", timeout=5.0)
    with pytest.raises(HostError) as caught:
        host.port.request({"op": "probe", "tabId": 101})
    assert caught.value.reason == "extension_down"
    host.port.wait_closed()


def test_native_host_ack_lost_mapping(scripted_host):
    host = scripted_host(lambda msg: {"ok": False, "error": "ack_lost", "uncertain": True})
    with pytest.raises(AckLost):
        host.port.request({"op": "send"})


# --------------------------------------------------------- socket hardening


def _make_host_for_socket_tests():
    a, b = socket.socketpair()
    host = NativeHost(a.makefile("rb"), a.makefile("wb"))
    b.close()
    a.close()
    return host


def test_socket_parent_must_be_private(tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    os.chmod(public, 0o755)
    host = _make_host_for_socket_tests()
    with pytest.raises(RuntimeError):
        host.bind_daemon(str(public / "link.sock"))


def test_socket_refuses_regular_file(tmp_path):
    os.chmod(tmp_path, 0o700)
    victim = tmp_path / "link.sock"
    victim.write_text("not a socket", encoding="utf-8")
    host = _make_host_for_socket_tests()
    with pytest.raises(RuntimeError):
        host.bind_daemon(str(victim))
    assert victim.read_text(encoding="utf-8") == "not a socket"  # untouched


def test_socket_refuses_live_socket(tmp_path):
    os.chmod(tmp_path, 0o700)
    path = str(tmp_path / "link.sock")
    live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    live.bind(path)
    live.listen(1)
    try:
        host = _make_host_for_socket_tests()
        with pytest.raises(RuntimeError):
            host.bind_daemon(path)
    finally:
        live.close()


def test_chmod_failure_fails_closed_and_cleans_up(tmp_path, monkeypatch):
    os.chmod(tmp_path, 0o700)
    path = str(tmp_path / "link.sock")

    def boom(*args, **kwargs):
        raise OSError("chmod denied (simulated)")

    monkeypatch.setattr(os, "chmod", boom)
    host = _make_host_for_socket_tests()
    with pytest.raises(OSError):
        host.bind_daemon(path)
    assert not Path(path).exists()


def test_default_socket_path_requires_xdg(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("ELARIA_BROWSER_LINK_SOCK", raising=False)
    with pytest.raises(RuntimeError):
        default_socket_path()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert default_socket_path() == str(tmp_path / "elaria-browser-link.sock")


def test_stale_owned_socket_reclaimed_and_peer_checked(tmp_path):
    os.chmod(tmp_path, 0o700)
    path = str(tmp_path / "link.sock")
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(path)
    stale.close()  # file remains, nobody listening: provably stale + ours
    ext_sock, host_sock = socket.socketpair()
    host = NativeHost(host_sock.makefile("rb"), host_sock.makefile("wb"))
    host.start()

    def handler(msg):
        return {"ok": True, "result": {"origin": ARENA}}

    threading.Thread(
        target=_ScriptedExtension(ext_sock, handler).run, daemon=True
    ).start()
    stop_event = threading.Event()
    server_thread = threading.Thread(
        target=host.serve_daemon, args=(path, stop_event), daemon=True
    )
    server_thread.start()
    channel = DaemonChannel(path, timeout=5.0)
    deadline = time.monotonic() + 5
    last_exc: Exception | None = None
    connected = False
    while time.monotonic() < deadline:
        try:
            channel.connect()
            connected = True
            break
        except OSError as exc:
            last_exc = exc
            time.sleep(0.05)
    assert connected, f"channel never connected: {last_exc}"
    assert channel.probe(101)["origin"] == ARENA
    mode = os.lstat(path).st_mode & 0o777
    assert mode == 0o600
    channel.close()
    stop_event.set()
    server_thread.join(timeout=5)
    assert not server_thread.is_alive()
    assert not Path(path).exists()  # cleaned up only its own socket
    ext_sock.close()
    host_sock.close()


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="SO_PEERCRED unavailable")
def test_peer_uid_matches_euid_on_socketpair():
    a, b = socket.socketpair()
    try:
        assert _peer_uid(a) == os.geteuid()
    finally:
        a.close()
        b.close()


# ------------------------------------------------------------- bridge rig E2E


def _pump(recv, dst_write, on_eof):
    try:
        while True:
            chunk = recv(65536)
            if not chunk:
                break
            dst_write(chunk)
    except (OSError, ValueError):
        pass
    finally:
        on_eof()


class BridgeRig:
    """Real chain: pytest transport -> daemon socket -> native host
    subprocess -> stdio frames -> Node bridge -> real service worker ->
    scripting stub -> real content adapter -> fake page (separate VM).
    """

    def __init__(self, tmp_path: Path):
        self.dir = Path(tmp_path)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.bridge_sock = str(self.dir / "bridge.sock")
        self.ctrl_sock = str(self.dir / "ctrl.sock")
        self.daemon_sock = str(self.dir / "link.sock")
        self.host_procs: list[subprocess.Popen] = []
        self.events: list[str] = []
        self._stop = threading.Event()
        self._ctrl_lock = threading.Lock()
        self._node_log = open(self.dir / "node.log", "wb")  # noqa: SIM115 - rig-lifetime sink
        self._host_log = open(self.dir / "host.log", "wb")  # noqa: SIM115 - rig-lifetime sink
        env = {
            **os.environ,
            "ELARIA_HARNESS_BRIDGE": "1",
            "ELARIA_BRIDGE_SOCK": self.bridge_sock,
            "ELARIA_HARNESS_CONTROL_SOCK": self.ctrl_sock,
        }
        self.node = subprocess.Popen(
            [NODE, str(EXT / "test" / "fake_page_harness.js")],
            cwd=str(REPO),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=self._node_log,
        )
        self._ctrl = self._connect_ctrl()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._listener.bind(self.bridge_sock)
        os.chmod(self.bridge_sock, 0o600)
        self._listener.listen(4)
        self._listener.settimeout(0.25)
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _connect_ctrl(self):
        deadline = time.monotonic() + 15
        last: Exception | None = None
        while time.monotonic() < deadline:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(self.ctrl_sock)
                sock.settimeout(15)
                return sock.makefile("rwb")
            except OSError as exc:
                last = exc
                sock.close()
                time.sleep(0.05)
        raise RuntimeError(f"harness control socket never appeared: {last}")

    def control(self, cmd: dict) -> dict:
        with self._ctrl_lock:
            self._ctrl.write((json.dumps(cmd) + "\n").encode("utf-8"))
            self._ctrl.flush()
            line = self._ctrl.readline()
            if not line:
                raise RuntimeError("harness control stream closed")
            return json.loads(line.decode("utf-8"))

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                # Transient accept errors (e.g. ECONNABORTED from a peer
                # that hung up before accept) must never kill the loop.
                if self._stop.is_set() or self._listener.fileno() < 0:
                    return
                self.events.append(f"accept_error:{exc!r}")
                time.sleep(0.05)
                continue
            self.events.append("accept")
            try:
                self._spawn_host(conn)
            except Exception as exc:  # keep accepting; recorded for diagnosis
                self.events.append(f"spawn_failed:{exc!r}")
                try:
                    conn.close()
                except OSError:
                    pass

    def _spawn_host(self, conn: socket.socket):
        env = {
            **os.environ,
            "PYTHONPATH": str(REPO / "src"),
            "ELARIA_BROWSER_LINK_SOCK": self.daemon_sock,
            "ELARIA_BROWSER_LINK_REQUEST_TIMEOUT": "2",
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "assistant.browser_link.native_host"],
            cwd=str(REPO),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._host_log,
        )
        self.host_procs.append(proc)
        conn.settimeout(None)  # accepted sockets may inherit listener timeout
        proc_out_fd = proc.stdout.fileno()  # type: ignore[union-attr]

        def to_proc(chunk):
            proc.stdin.write(chunk)  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]

        def to_conn(chunk):
            conn.sendall(chunk)

        def conn_eof():
            self.events.append("conn_eof")
            try:
                proc.stdin.close()  # type: ignore[union-attr]
            except Exception as exc:
                self.events.append(f"stdin_close_failed:{exc!r}")

        def proc_eof():
            self.events.append("proc_eof")
            try:
                # shutdown() sends FIN immediately and wakes the thread
                # blocked in recv; plain close() would be deferred while
                # that syscall holds the file description (Linux).
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

        threading.Thread(target=_pump, args=(conn.recv, to_proc, conn_eof), daemon=True).start()
        threading.Thread(
            target=_pump,
            args=(lambda n: os.read(proc_out_fd, n), to_conn, proc_eof),
            daemon=True,
        ).start()

    def kill_hosts(self):
        for proc in self.host_procs:
            if proc.poll() is None:
                proc.kill()

    def connect_channel(self, timeout=10.0) -> DaemonChannel:
        channel = DaemonChannel(self.daemon_sock, timeout=timeout)
        deadline = time.monotonic() + 15
        last: Exception | None = None
        while time.monotonic() < deadline:
            try:
                channel.connect()
                return channel
            except OSError as exc:
                last = exc
                time.sleep(0.05)
        raise RuntimeError(f"daemon channel never connected: {last}")

    def close(self):
        self._stop.set()
        self.kill_hosts()
        try:
            self.control({"cmd": "shutdown"})
        except Exception as exc:
            self.events.append(f"shutdown_failed:{exc!r}")
        try:
            self.node.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.node.kill()
        try:
            self._listener.close()
        except OSError:
            pass
        for fh in (self._node_log, self._host_log):
            try:
                fh.close()
            except Exception as exc:
                self.events.append(f"log_close_failed:{exc!r}")


@pytest.mark.skipif(NODE is None, reason="node unavailable: bridge E2E not run")
def test_bridge_end_to_end_real_chain(tmp_path):
    rig = BridgeRig(tmp_path)
    try:
        seeded = rig.control(
            {
                "cmd": "seed",
                "tabId": 101,
                "messageId": "m1",
                "speaker": "assistant",
                "text": "earlier reply",
                "completeState": "complete",
            }
        )
        assert seeded.get("ok") is True
        channel = rig.connect_channel()
        # Real clock: the JS worker's Date.now() is the other side of the
        # expiry comparison (the fake-clock tests share one clock domain).
        transport = ScopedTabTransport(channel)
        binding = designate(transport, key="fake-conv-1")
        snap = rig.control({"cmd": "snapshot"})
        assert snap["adapterLoaded"]["101"] is True, snap
        assert snap["injections"] >= 1, snap

        read = transport.read(binding, after_node_id=0)
        assert read.ok
        assert _o_valid_row(read.messages[0], allow_incomplete=False)

        out = transport.send(binding, "e2e hello 🚀", attempt_id="e2e-1")
        assert out.state is SendState.CONFIRMED, out
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 1, snap
        read = transport.read(binding, after_node_id=1)
        assert read.ok
        sent = [m for m in read.messages if m["text"].startswith("e2e hello")]
        assert sent and sent[0]["relay_echo"] is True and sent[0]["role"] == "own"
        cursor = read.next_cursor

        # Timeout: hold the page probe; transport must fail closed fast.
        rig.control({"cmd": "holdProbe", "hold": True})
        try:
            started = time.monotonic()
            timed = transport.read(binding, after_node_id=cursor)
            elapsed = time.monotonic() - started
        finally:
            rig.control({"cmd": "holdProbe", "hold": False})
        assert timed.ok is False
        assert elapsed < 8, elapsed

        # Restart: kill native host(s); the worker reconnects to a fresh
        # host; a fresh session then works end to end again.
        rig.kill_hosts()
        channel.close()
        channel2 = rig.connect_channel()
        transport2 = ScopedTabTransport(channel2)
        deadline = time.monotonic() + 25
        binding2 = None
        last_reasons: list[str] = []
        while time.monotonic() < deadline:
            attempt = transport2.designate(
                "s2",
                101,
                expected_origin=ARENA,
                expected_conversation_key="fake-conv-1",
                ttl_seconds=3600,
            )
            if attempt.ok:
                binding2 = attempt.binding
                break
            last_reasons.append(attempt.reason)
            if attempt.reason in ("host_disconnected", "host_timeout"):
                try:
                    channel2.connect()
                except OSError:
                    pass
            time.sleep(0.25)
        assert binding2 is not None, (
            "designate after host restart never succeeded; "
            f"last reasons={last_reasons[-5:]} "
            f"host_procs={[p.poll() for p in rig.host_procs]} rig_events={rig.events}"
        )
        out2 = transport2.send(binding2, "after restart", attempt_id="e2e-2")
        assert out2.state is SendState.CONFIRMED, out2
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 2, snap

        # Popup STOP (worker-side) blocks further sends on that session.
        rig.control({"cmd": "stop", "sessionId": "s2"})
        blocked = transport2.send(binding2, "blocked", attempt_id="e2e-3")
        assert blocked.state is SendState.STOPPED, blocked
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 2, snap
        channel2.close()
    finally:
        rig.close()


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


def test_worker_owns_native_port_and_injects_adapter():
    sw = (EXT / "service_worker.js").read_text(encoding="utf-8")
    popup = (EXT / "popup.js").read_text(encoding="utf-8")
    assert "connectNative" in sw, "worker must own the persistent native port"
    assert "content_adapter.js" in sw, "worker must inject the adapter file"
    assert "onConnect" not in sw, "fabricated onConnect request channel must not exist"
    assert "connectNative" not in popup, "popup must not touch the native port"


def test_js_syntax_and_fake_dom_harness():
    if NODE is None:
        pytest.skip("node unavailable: extension JS not checked")
    for name in ("content_adapter.js", "service_worker.js", "popup.js"):
        proc = subprocess.run(
            [NODE, "--check", str(EXT / name)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"{name}: {proc.stderr}"
    proc = subprocess.run(
        [NODE, str(EXT / "test" / "fake_page_harness.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ALL PASS" in proc.stdout
