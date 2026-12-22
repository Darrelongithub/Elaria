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
from assistant.browser_link.contract import AckLost, DictStorage, HostError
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

    Fixture API is the shared O/Z contract (O's combined orchestrator
    tests import this class and drive it through the shipped relay):
    `seed(speaker, text, *, message_id=..., complete_state=...)` with
    complete_state in {"complete", "streaming", "unknown"} (the
    legacy `complete=True|False|None` kwarg is accepted as an alias).
    Speaker uses bundle-v1 values ("assistant"/"owner"/"user"/None;
    "own" accepted as an alias for "owner"). Stored message dicts keep
    live `speaker`/`complete_state` keys (O's tests flip
    `messages[-1]["complete_state"]` to simulate stream completion).
    read_rows() derives the adapter wire shapes from the stored dicts,
    with the same page-busy downgrade as the real adapter.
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

    _complete_unset = object()

    def seed(
        self,
        speaker,
        text,
        *,
        message_id="auto",
        complete_state="complete",
        complete=_complete_unset,
        truncated=False,
    ):
        if speaker == "own":
            speaker = "owner"
        # Legacy alias: an explicitly passed complete=True/False/None
        # maps onto the complete_state vocabulary and wins.
        if complete is not self._complete_unset:
            if complete is True:
                complete_state = "complete"
            elif complete is False:
                complete_state = "streaming"
            elif complete is None:
                complete_state = "unknown"
            else:
                raise ValueError("complete must be True, False or None")
        if complete_state not in ("complete", "streaming", "unknown"):
            raise ValueError(
                "complete_state must be 'complete', 'streaming' or 'unknown'"
            )
        self._next += 1
        mid = f"m-{self._next}" if message_id == "auto" else message_id
        self.messages.append(
            {
                "nodeId": self._next,
                "messageId": mid,
                "speaker": speaker,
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
            # Live complete_state is the contract key; fall back to a
            # legacy live "complete" mutation if a caller still flips it.
            if "complete_state" in msg:
                stored = msg["complete_state"]
                completion = (
                    stored
                    if stored in ("complete", "streaming", "unknown")
                    else "unknown"
                )
            else:
                raw_complete = msg.get("complete")
                completion = (
                    "complete"
                    if raw_complete is True
                    else ("streaming" if raw_complete is False else "unknown")
                )
            if self.page_streaming and completion == "complete":
                completion = "streaming"
            speaker = msg["speaker"]
            wire_role = (
                "assistant"
                if speaker == "assistant"
                else ("own" if speaker in ("owner", "user") else None)
            )
            out.append(
                {
                    "nodeId": msg["nodeId"],
                    "messageId": msg["messageId"],
                    "identityStable": bool(msg["messageId"]),
                    "role": wire_role,
                    "roleVerified": speaker is not None,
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
        if self.composer_value != "":
            # Mirrors the adapter's owner-draft guard: any existing
            # composer content (whitespace included) refuses without
            # touching the draft.
            return {"clicked": False, "reason": "composer_not_empty"}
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
    assert sent[0]["speaker"] == "owner"
    assert sent[0]["metadata_verified"] is True
    assert sent[0]["identity_stable"] is True
    assert sent[0]["complete"] is True
    assert sent[0]["completion_state"] == "complete"
    assert sent[0]["state"] == "ready"
    assert sent[0]["truncated"] is False
    # Canonical bundle-v1 public row shape (exact key set, no drift).
    assert set(sent[0]) == {
        "node_id",
        "message_id",
        "text",
        "speaker",
        "metadata_verified",
        "identity_stable",
        "completion_state",
        "complete",
        "state",
        "truncated",
        "relay_echo",
    }


def test_unverified_evidence_stays_unverified(world):
    _clock, _host, page, transport = world
    page.seed("assistant", "no dom id", message_id=None)
    page.seed(None, "no speaker", message_id="mx")
    page.seed("assistant", "unknown completion", complete_state="unknown")
    page.seed("assistant", "still streaming", complete_state="streaming")
    page.seed("assistant", "clipped", truncated=True)
    binding = designate(transport)
    read = transport.read(binding, after_node_id=1)
    assert read.ok
    by_text = {m["text"]: m for m in read.messages}
    assert by_text["no dom id"]["identity_stable"] is False
    assert by_text["no dom id"]["message_id"] is None
    assert by_text["no dom id"]["metadata_verified"] is False
    assert by_text["no speaker"]["speaker"] is None
    assert by_text["no speaker"]["metadata_verified"] is False
    # Unknown completion: metadata unverified -> coordinator pauses.
    assert by_text["unknown completion"]["complete"] is False
    assert by_text["unknown completion"]["completion_state"] == "unknown"
    assert by_text["unknown completion"]["metadata_verified"] is False
    assert by_text["unknown completion"]["state"] == "streaming"
    # Known streaming: metadata verified, coordinator waits (no relay).
    assert by_text["still streaming"]["complete"] is False
    assert by_text["still streaming"]["completion_state"] == "streaming"
    assert by_text["still streaming"]["metadata_verified"] is True
    assert by_text["still streaming"]["state"] == "streaming"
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
    assert row["state"] == "streaming"
    assert row["metadata_verified"] is True  # determinate: relay waits, never sends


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
    # Portions also need verified continuation evidence (fail-closed
    # default); consent alone no longer dispatches multi-message sends.
    blocked = transport.send(binding, text, attempt_id="w1", portion_consent=True)
    assert blocked.state is SendState.REFUSED
    assert blocked.reason == "continuation_unverified"
    assert page.click_count == 0
    out = transport.send(
        binding, text, attempt_id="w1", portion_consent=True, continuation_verified=True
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
        binding, msg, attempt_id="batch", portion_consent=True, continuation_verified=True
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


def test_owner_draft_never_overwritten_and_session_stops(world):
    # Concurrent-owner safety (review 7922650053): an unsent owner
    # draft in the designated tab must never be overwritten or
    # submitted; the attempt refuses, the session stops, and no
    # retry follows even after the draft is cleared. Draft content
    # must not appear in outcomes, reasons, or stored audit state.
    _clock, _host, page, transport = world
    binding = designate(transport)
    page.composer_value = "UNSENT OWNER DRAFT"
    out = transport.send(binding, "AUTOMATED RELAY", attempt_id="d1")
    assert out.state is SendState.REFUSED, out
    assert out.reason == "composer_not_empty", out
    assert page.click_count == 0
    assert page.composer_value == "UNSENT OWNER DRAFT"  # untouched
    assert "UNSENT" not in repr(out)
    assert "UNSENT" not in repr(transport._load())  # content-free reporting
    assert "UNSENT" not in repr(transport.status("s1"))

    # Whitespace-only also counts as an existing draft.
    page.composer_value = "  \n "
    out2 = transport.send(binding, "AUTOMATED RELAY", attempt_id="d2")
    assert out2.state is SendState.STOPPED, out2  # session already stopped
    assert page.click_count == 0
    assert page.composer_value == "  \n "

    # Even after the owner clears the draft, the stopped session
    # refuses — re-designation is a human decision, never auto-retry.
    page.composer_value = ""
    out3 = transport.send(binding, "AUTOMATED RELAY", attempt_id="d3")
    assert out3.state is SendState.STOPPED, out3
    assert page.click_count == 0


def test_draft_mismatch_refuses_click_and_stops_session(world):
    _clock, _host, page, transport = world
    binding = designate(transport)
    page.corrupt_draft = True  # written draft does not verify exactly
    out = transport.send(binding, "AUTOMATED RELAY", attempt_id="dm1")
    assert out.state is SendState.REFUSED, out
    assert out.reason == "draft_mismatch", out
    assert page.click_count == 0
    again = transport.send(binding, "AUTOMATED RELAY", attempt_id="dm2")
    assert again.state is SendState.STOPPED, again
    assert page.click_count == 0


# --------------------------------------- actual O coordinator over Z transport
#
# The public row schema is the canonical bundle v1 both agents agreed on
# (PR #228 review): node_id (cursor only), message_id (stable), speaker,
# metadata_verified, identity_stable, completion_state, complete, state,
# truncated, relay_echo. O's OwnerScopedRelay lands with O's #227; when
# that code is present (combined tree) this test runs the ACTUAL relay
# over the shipped transport - no mirrored predicates. When absent (Z-only
# tree pre-#227-merge) it skips with an explicit reason; the combined
# overlay run at both final SHAs is reported on PR #228.


def _relay_classes():
    import assistant.hands.core as hands

    relay_cls = getattr(hands, "OwnerScopedRelay", None)
    if relay_cls is None:
        pytest.skip(
            "OwnerScopedRelay lands with O #227; combined overlay run "
            "at both final SHAs is reported on PR #228"
        )
    return relay_cls, hands.ConversationTarget, hands.RelayPolicy


def test_real_owner_scoped_relay_over_shipped_transport():
    relay_cls, ConversationTarget, RelayPolicy = _relay_classes()
    clock = FakeClock()
    host = FakeHost()
    page_a = FakePage(conversation="conv-a")
    page_b = FakePage(conversation="conv-b")
    host.pages[101] = page_a
    host.pages[202] = page_b
    transport = ScopedTabTransport(host, clock=clock)
    targets = (
        ConversationTarget(101, ARENA, "conv-a"),
        ConversationTarget(202, ARENA, "conv-b"),
    )
    app = relay_cls.start(
        transport,
        "z-real-relay",
        targets,
        RelayPolicy(ttl_seconds=600, default_action="relay"),
        owner_armed=True,
        clock=clock.now,
    )
    assert transport.status("z-real-relay")["state"] == "ARMED"

    page_a.seed("assistant", "first reply 🚀")
    assert app.poll_once().status == "processed"
    assert [m["text"] for m in page_b.messages if m["speaker"] == "owner"] == [
        "first reply 🚀"
    ]
    assert page_b.click_count == 1
    # Own echo is attributed by the Z ledger: no bounce-back.
    assert app.poll_once().status == "idle"
    assert page_b.click_count == 1

    # Known-streaming waits; flipping the live complete_state relays once.
    page_a.seed("assistant", "partial token stream", complete_state="streaming")
    assert app.poll_once().status == "waiting"
    assert page_b.click_count == 1
    page_a.messages[-1]["complete_state"] = "complete"
    assert app.poll_once().status == "processed"
    assert page_b.click_count == 2

    # Unknown completion evidence pauses fail-closed (no dispatch).
    page_a.seed("assistant", "unknown completion", complete_state="unknown")
    assert app.poll_once().status == "paused"
    assert page_b.click_count == 2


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
        # Bundle-v1 row quality gates (same checks O applies in
        # _valid_row, applied here to the shipped row shape).
        row0 = read.messages[0]
        assert row0["message_id"] == "m1" and row0["speaker"] == "assistant"
        assert row0["metadata_verified"] is True and row0["identity_stable"] is True
        assert row0["complete"] is True and row0["completion_state"] == "complete"
        assert row0["state"] == "ready" and row0["truncated"] is False
        assert row0["relay_echo"] is False

        out = transport.send(binding, "e2e hello 🚀", attempt_id="e2e-1")
        assert out.state is SendState.CONFIRMED, out
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 1, snap
        read = transport.read(binding, after_node_id=1)
        assert read.ok
        sent = [m for m in read.messages if m["text"].startswith("e2e hello")]
        assert sent and sent[0]["relay_echo"] is True
        assert sent[0]["speaker"] == "owner" and sent[0]["metadata_verified"] is True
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

        # Phase E2E-A: worker-side STOP BEFORE any send dispatch on the
        # session -> the worker refuses pre-dispatch (zero page effect);
        # the transport classifies a clean STOPPED (never UNCERTAIN) and
        # clicks never move. Synchronized: STOP is processed to
        # completion before the send is even attempted.
        rig.control({"cmd": "stop", "sessionId": "s2"})
        blocked = transport2.send(binding2, "blocked pre-dispatch", attempt_id="e2e-3")
        assert blocked.state is SendState.STOPPED, blocked
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 2, snap

        # Phase E2E-B1: STOP lands while the compose is HELD in the
        # page queue (dispatched to the page, not yet executed).
        # Synchronized via the harness composeEntered signal - no
        # timing race. The adapter's in-page generation guard must
        # refuse BEFORE the click: REFUSED, zero additional clicks,
        # and a later send attempt refuses cleanly (no retry).
        # Fresh live session (s2 is already stopped by Phase E2E-A).
        attempt_held = transport2.designate(
            "s-held",
            101,
            expected_origin=ARENA,
            expected_conversation_key="fake-conv-1",
            ttl_seconds=3600,
        )
        assert attempt_held.ok, attempt_held
        binding_held = attempt_held.binding
        comps = rig.control({"cmd": "holdCompose", "hold": True, "tabId": 101})
        assert comps.get("ok") is True, comps
        holder: dict = {}

        def _do_send():
            try:
                holder["outcome"] = transport2.send(
                    binding_held,
                    "held compose stop target",
                    attempt_id="e2e-4",
                    deadline_seconds=20.0,
                )
            except BaseException as exc:
                holder["error"] = exc

        sender = threading.Thread(target=_do_send, daemon=True)
        sender.start()
        click_deadline = time.monotonic() + 30
        dispatched = False
        while time.monotonic() < click_deadline:
            snap = rig.control({"cmd": "snapshot"})
            if snap.get("composeEntered", 0) >= 1:
                dispatched = True
                break
            time.sleep(0.05)
        assert dispatched, "held compose was never entered by the worker"
        rig.control({"cmd": "stop", "sessionId": "s-held"})
        rig.control({"cmd": "holdCompose", "hold": False, "tabId": 101})
        sender.join(timeout=30)
        assert not sender.is_alive(), "held-compose send thread never finished"
        assert "error" not in holder, holder.get("error")
        outcome_b1 = holder["outcome"]
        assert outcome_b1.state is SendState.REFUSED, outcome_b1
        assert outcome_b1.reason == "session_stopped_in_page", outcome_b1
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 2, snap  # adapter refused pre-click
        reattempt = transport2.send(binding_held, "reattempt after refusal", attempt_id="e2e-5")
        assert reattempt.state is SendState.STOPPED, reattempt
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 2, snap  # no retry, ever

        # Phase E2E-B2: STOP lands AFTER the click executed but BEFORE
        # the worker evaluates the outcome (already-in-flight send).
        # The worker reports stoppedDuringFlight; the transport must
        # classify UNCERTAIN (delivery may have happened - never
        # confirm after an owner stop), with exactly ONE click for the
        # attempt and no retry. Fresh session s3 on the same tab.
        attempt3 = transport2.designate(
            "s3",
            101,
            expected_origin=ARENA,
            expected_conversation_key="fake-conv-1",
            ttl_seconds=3600,
        )
        assert attempt3.ok, attempt3
        binding3 = attempt3.binding
        armed = rig.control({"cmd": "armStopAfterCompose", "sessionId": "s3"})
        assert armed.get("ok") is True, armed
        outcome_b2 = transport2.send(
            binding3, "in-flight stop target", attempt_id="e2e-6", deadline_seconds=20.0
        )
        assert outcome_b2.state is SendState.UNCERTAIN, outcome_b2
        assert outcome_b2.reason == "stopped_during_flight", outcome_b2
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 3, snap  # exactly one dispatch
        after_b2 = transport2.send(binding3, "after in-flight stop", attempt_id="e2e-7")
        assert after_b2.state is SendState.STOPPED, after_b2
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 3, snap  # UNCERTAIN never re-clicks

        # Phase E2E-C: concurrent owner draft in the designated tab.
        # The adapter must refuse WITHOUT overwriting or submitting
        # the owner's draft; the transport stops the session (no
        # automatic retry); draft content never enters outcomes or
        # stored audit state (content-free reporting).
        attempt4 = transport2.designate(
            "s4",
            101,
            expected_origin=ARENA,
            expected_conversation_key="fake-conv-1",
            ttl_seconds=3600,
        )
        assert attempt4.ok, attempt4
        binding4 = attempt4.binding
        rig.control({"cmd": "setDraft", "tabId": 101, "text": "UNSENT OWNER DRAFT"})
        outcome_c = transport2.send(binding4, "AUTOMATED RELAY", attempt_id="e2e-8")
        assert outcome_c.state is SendState.REFUSED, outcome_c
        assert outcome_c.reason == "composer_not_empty", outcome_c
        assert "UNSENT" not in repr(outcome_c)
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 3, snap  # draft never submitted
        assert snap["composerValue"]["101"] == "UNSENT OWNER DRAFT", snap  # preserved
        assert "UNSENT" not in repr(transport2._load())
        # Even after the owner clears the draft, the stopped session
        # refuses: re-designation is a human decision, never a retry.
        rig.control({"cmd": "setDraft", "tabId": 101, "text": ""})
        after_c = transport2.send(binding4, "AUTOMATED RELAY", attempt_id="e2e-9")
        assert after_c.state is SendState.STOPPED, after_c
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 3, snap

        # Phase E2E-F: >20000-unit verified single draft over the REAL
        # worker+adapter chain. The adapter must return full exact
        # readback (no 20000-unit slice), so one click CONFIRMS with
        # parts_total==1 — never UNCERTAIN/readback_timeout, never
        # multi-send.
        attempt5 = transport2.designate(
            "s5",
            101,
            expected_origin=ARENA,
            expected_conversation_key="fake-conv-1",
            ttl_seconds=3600,
        )
        assert attempt5.ok, attempt5
        binding5 = attempt5.binding
        long_text = "L" * 20001 + "🚀" * 10
        outcome_f = transport2.send(
            binding5,
            long_text,
            attempt_id="e2e-long-1",
            deadline_seconds=20.0,
            single_draft_capacity_chars=30000,
        )
        assert outcome_f.state is SendState.CONFIRMED, outcome_f
        assert outcome_f.parts_total == 1 and outcome_f.parts_confirmed == 1
        snap = rig.control({"cmd": "snapshot"})
        assert snap["clicks"]["101"] == 4, snap  # exactly one more click
        read_f = transport2.read(binding5, after_node_id=0)
        assert read_f.ok
        own_rows = [
            m for m in read_f.messages
            if m["text"].startswith("LLLL") and m["relay_echo"] is True
        ]
        assert own_rows and own_rows[0]["text"] == long_text, (
            "exact full readback required"
        )
        assert own_rows[0]["truncated"] is False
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


# ------------------------------------------- stop-latch race regressions (manager round)


class _PausingStorage(DictStorage):
    """Pauses the first armed get('state') until released: simulates
    a worker held inside `_save` after reading its snapshot."""

    def __init__(self):
        super().__init__()
        self.pause_armed = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def get(self, key):
        value = super().get(key)
        if self.pause_armed and key == "state":
            self.pause_armed = False
            self.entered.set()
            self.release.wait(10)
        return value


def _race_ledger(attempt_id, state):
    return {
        "attempt_id": attempt_id,
        "session_id": "s1",
        "binding_id": "bind-1",
        "text_hash": "0" * 64,
        "state": state,
        "reason": "test",
        "node_id": None,
        "pre_cursor": 0,
        "page_instance_id": "page-1",
        "external_own_at_dispatch": 0,
        "dispatch_evidence": "dispatching",
    }


def _race_batch(attempt_id, state, parts_confirmed=0):
    return {
        "attempt_id": attempt_id,
        "session_id": "s1",
        "binding_id": "bind-1",
        "text_hash": "0" * 64,
        "state": state,
        "parts_total": 1,
        "parts_confirmed": parts_confirmed,
        "part_attempt_ids": [attempt_id],
    }


def _assert_concurrent_merges(transport):
    snap_a = transport._load()
    snap_b = transport._load()
    snap_a["ledger"]["a1"] = _race_ledger("a1", "dispatched")
    snap_a["batches"]["b1"] = _race_batch("b1", "active")
    transport._audit(snap_a, "evt_a", session_id="s1")
    snap_b["ledger"]["a2"] = _race_ledger("a2", "uncertain")
    snap_b["batches"]["b2"] = _race_batch("b2", "uncertain")
    transport._audit(snap_b, "evt_b", session_id="s1")
    transport._save(snap_b)
    transport._save(snap_a)  # stale snapshot: must not lose B's rows
    state = transport._load()
    assert state["ledger"]["a1"]["state"] == "dispatched"
    assert state["ledger"]["a2"]["state"] == "uncertain"
    assert state["batches"]["b1"]["state"] == "active"
    assert state["batches"]["b2"]["state"] == "uncertain"
    events = [row["event"] for row in state["audit"]]
    assert "evt_a" in events and "evt_b" in events
    # A stale dispatched/active snapshot must not downgrade a
    # durable uncertain receipt written after it loaded.
    stale = transport._load()
    durable = transport._load()
    durable["ledger"]["a1"] = _race_ledger("a1", "uncertain")
    durable["ledger"]["a1"]["reason"] = "readback_timeout"
    durable["batches"]["b1"] = _race_batch("b1", "uncertain")
    transport._save(durable)
    stale["ledger"]["a1"] = _race_ledger("a1", "dispatched")
    stale["batches"]["b1"] = _race_batch("b1", "active")
    transport._save(stale)
    state = transport._load()
    assert state["ledger"]["a1"]["state"] == "uncertain"
    assert state["ledger"]["a1"]["reason"] == "readback_timeout"
    assert state["batches"]["b1"]["state"] == "uncertain"


def test_fallback_stop_latch_survives_blocked_stale_save():
    clock = FakeClock()
    host = FakeHost()
    host.pages[101] = FakePage()
    storage = _PausingStorage()
    transport = ScopedTabTransport(host, clock=clock, storage=storage)
    designate(transport)
    assert transport.status("s1")["state"] == "ARMED"
    stale = transport._load()
    transport._audit(stale, "worker", session_id="s1")
    storage.pause_armed = True
    worker = threading.Thread(
        target=transport._save, args=(stale,), daemon=True)
    worker.start()
    assert storage.entered.wait(5)  # worker held inside _save's read
    stopper = threading.Thread(target=transport.stop, args=("s1",), daemon=True)
    stopper.start()
    time.sleep(0.1)
    # Local latch is visible immediately, before the durable write:
    assert transport.status("s1")["state"] == "STOPPED"
    storage.release.set()
    worker.join(5)
    stopper.join(5)
    assert not worker.is_alive() and not stopper.is_alive()
    state = transport._load()
    assert state["stopped"]["s1"] == "owner_stop"
    assert transport.status("s1")["state"] == "STOPPED"  # never ARMED again
    events = [row["event"] for row in state["audit"]]
    assert "worker" in events and "stop" in events
    assert host.stopped["s1"] == "owner_stop"


def test_fallback_concurrent_ledger_batch_merges_preserve_durable():
    transport = ScopedTabTransport(
        FakeHost(), clock=FakeClock(), storage=DictStorage())
    _assert_concurrent_merges(transport)
