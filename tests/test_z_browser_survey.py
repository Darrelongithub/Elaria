"""Pilot read-only survey + long-message strategy tests (Z lane).

Covers the owner-supervised pilot's first step and its gates:

* survey assessment (survey.py): evidence-based candidates only —
  missing/ambiguous evidence never upgrades to verified, owner visual
  confirmation is the only upgrade path, and the send gate never
  opens from a survey alone;
* privacy scrubbing: planted message/draft/key secrets in a hostile
  raw report never survive into assessments or comparisons;
* transport long-message strategy: verified single-draft capacity
  sends the WHOLE text in one draft/one click; otherwise portions
  need consent, and in pilot mode verified continuation semantics;
  uncertainty stops without retry; owner drafts are preserved;
* coordination with O: the shipped OwnerScopedRelay over the shipped
  transport still gates portions on its continuation protocol, and
  the canonical bundle-v1 row schema is unchanged;
* JS construction guards: survey() cannot click/focus/write, the
  survey op is popup-only (absent from the native-port ops), and the
  Node harness survey scenarios pass.

No real browser, Arena page, account, or live send is involved.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from assistant.browser_link import PilotEvidence, ScopedTabTransport, SendState
from assistant.browser_link.contract import HostError
from assistant.browser_link.native_host import DaemonChannel, NativeHost
from assistant.browser_link.pilot import authorize_long_send, next_authorized_step
from assistant.browser_link.survey import (
    SurveyError,
    assess_survey_report,
    compare_survey_reports,
    load_survey_report,
    scrub_survey_report,
)

REPO = Path(__file__).resolve().parents[1]
EXT = REPO / "browser" / "elaria-arena-link"
ARENA = "https://arena.ai"
NODE = shutil.which("node")


# ---------------------------------------------------------------------- fakes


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


class FakePage:
    """Minimal adapter-wire page: probe/read/compose with draft guard."""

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
        self.truncated_echo = False
        self.echo_mode = None
        self.composer_value = ""
        self.composer_kind = "textarea"
        self._next = 0

    def seed(self, speaker, text, *, complete_state="complete", truncated=False, message_id="auto"):
        self._next += 1
        self.messages.append(
            {
                "nodeId": self._next,
                "messageId": f"m-{self._next}" if message_id == "auto" else message_id,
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
            "composerKind": self.composer_kind if self.composer_present else None,
            "composerEmpty": (self.composer_value == "") if self.composer_present else None,
            "composerCount": 1 if self.composer_present else 0,
            "sendCount": 1 if self.send_present else 0,
            "messageNodeCount": len(self.messages),
        }

    def read_rows(self, after, limit):
        out = []
        for msg in self.messages:
            if msg["nodeId"] <= after:
                continue
            completion = msg["complete_state"]
            if self.page_streaming and completion == "complete":
                completion = "streaming"
            speaker = msg["speaker"]
            out.append(
                {
                    "nodeId": msg["nodeId"],
                    "messageId": msg["messageId"],
                    "identityStable": bool(msg["messageId"]),
                    "role": (
                        "assistant"
                        if speaker == "assistant"
                        else ("own" if speaker in ("owner", "user") else None)
                    ),
                    "roleVerified": speaker is not None,
                    "text": msg["text"],
                    "truncated": msg.get("truncated", False),
                    "complete": completion == "complete",
                    "completionState": completion,
                    "pageStreaming": self.page_streaming,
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
        if self.page_streaming:
            return {"clicked": False, "reason": "streaming"}
        if attempt_id in self.sent_attempts:
            return {"clicked": False, "reason": "duplicate_attempt_in_page"}
        if self.composer_value != "":
            return {"clicked": False, "reason": "composer_not_empty"}
        self.sent_attempts.add(attempt_id)
        self.click_count += 1
        if self.drop_send and self.truncated_echo:
            self.seed("owner", text, truncated=True)
        elif self.drop_send and self.echo_mode == "identity_none":
            self.seed("owner", text, message_id=None)
        elif self.drop_send and self.echo_mode == "unknown_completion":
            self.seed("owner", text, complete_state="unknown")
        elif self.drop_send and self.echo_mode == "unknown_speaker":
            self.seed(None, text)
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
    def __init__(self):
        self.pages: dict[int, FakePage] = {}
        self.calls: list[tuple] = []
        self.on_compose = None

    def _page(self, tab_id):
        page = self.pages.get(tab_id)
        if page is None:
            raise HostError("tab_gone")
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
        return result

    def register_binding(self, binding):
        self.calls.append(("register", binding["tabId"]))

    def stop_session(self, session_id):
        self.calls.append(("stop", session_id))


def make_world(conversation="conv-main"):
    clock = FakeClock()
    host = FakeHost()
    page = FakePage(conversation=conversation)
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


# ---------------------------------------------------------------- survey reports


def _node(message_id_fp, speaker_value):
    return {
        "tag": "div",
        "textLength": 42,
        "attrs": [
            {"name": "data-message-id", "length": 8, "fingerprint": message_id_fp},
            {"name": "data-speaker", "enumValue": speaker_value},
            {"name": "data-complete", "enumValue": "true"},
        ],
    }


def make_survey(**overrides):
    report = {
        "surveyVersion": 1,
        "adapterVersion": "3",
        "origin": ARENA,
        "pageInstanceId": "page-test-1",
        "href": {
            "pathTemplate": "/chat/<conversationKey>",
            "searchParamCount": 0,
            "hashPresent": False,
        },
        "conversation": {
            "primaryKeyPresent": True,
            "primaryKeyLength": 9,
            "primaryKeyFingerprint": "abcd1234",
            "sources": [
                {
                    "source": "pathname",
                    "patternMatched": True,
                    "keyLength": 9,
                    "keyFingerprint": "abcd1234",
                }
            ],
        },
        "login": {"passwordInputCount": 0},
        "busy": {"pageStreaming": False, "ariaBusyCount": 0, "streamingSelectorHits": {}},
        "scan": {"elementsScanned": 120, "scanTruncated": False},
        "messages": {
            "nodeCount": 3,
            "nodes": [
                _node("aa000001", "assistant"),
                _node("aa000002", "owner"),
                _node("aa000003", "assistant"),
            ],
        },
        "composers": [
            {
                "tag": "textarea",
                "kind": "textarea",
                "hasValueProperty": True,
                "valueLength": 0,
                "disabled": False,
            }
        ],
        "sendButtons": [
            {
                "tag": "button",
                "typeAttr": "submit",
                "disabled": True,
                "textLength": 4,
                "textFingerprint": "abcd1234",
            }
        ],
    }
    report.update(overrides)
    return report


def test_survey_assessment_candidates_never_verified():
    verdict = assess_survey_report(make_survey())
    assert verdict["conversation_identity"]["status"] == "candidate"
    assert verdict["messages"]["status"] == "candidate"
    assert verdict["composer"]["status"] == "candidate"
    assert verdict["send_button"]["status"] == "candidate"
    assert verdict["composer"]["single_draft_write"] == "untested_readonly"
    # Evidence-based candidate detection found the measured attr names.
    assert verdict["messages"]["stable_id_attr_candidates"] == ["data-message-id"]
    assert verdict["messages"]["role_attr_candidates"][0]["attr"] == "data-speaker"
    assert verdict["messages"]["completion_attr_candidates"][0]["attr"] == "data-complete"
    # A survey alone NEVER opens the send/continuation gates.
    gates = verdict["phase_gates"]
    assert gates["readonly_mapping"] == "blocked"
    assert gates["supervised_send"] == "blocked_pending_supervised_draft_drill"
    assert gates["portions"] == "blocked_pending_continuation_evidence"
    assert verdict["login_wall"]["status"] == "unverified"


def test_survey_owner_confirmation_upgrades_only_confirmed_facts():
    all_facts = {"conversation_identity", "messages", "composer", "send_button", "completion"}
    verdict = assess_survey_report(make_survey(), owner_confirmations=all_facts)
    assert verdict["conversation_identity"]["status"] == "owner_confirmed"
    assert verdict["messages"]["status"] == "owner_confirmed"
    assert verdict["composer"]["status"] == "owner_confirmed"
    assert verdict["phase_gates"]["readonly_mapping"] == "ready"
    # Even fully owner-confirmed mapping does NOT authorize sending.
    assert verdict["phase_gates"]["supervised_send"] == "blocked_pending_supervised_draft_drill"
    assert verdict["phase_gates"]["portions"] == "blocked_pending_continuation_evidence"
    # Partial confirmation leaves the rest at candidate.
    partial = assess_survey_report(make_survey(), owner_confirmations={"composer"})
    assert partial["composer"]["status"] == "owner_confirmed"
    assert partial["messages"]["status"] == "candidate"
    assert partial["phase_gates"]["readonly_mapping"] == "blocked"


def test_survey_ambiguous_and_missing_fail_closed():
    report = make_survey()
    report["conversation"]["sources"].append(
        {"source": "canonical", "patternMatched": True, "keyFingerprint": "ffff0000"}
    )
    verdict = assess_survey_report(report)
    assert verdict["conversation_identity"]["status"] == "ambiguous"
    assert "conversation_sources_disagree" in verdict["warnings"]

    empty = assess_survey_report(
        {
            "surveyVersion": 1,
            "origin": ARENA,
            "messages": {"nodeCount": 0, "nodes": []},
            "composers": [],
            "sendButtons": [],
        }
    )
    assert empty["conversation_identity"]["status"] == "missing"
    assert empty["messages"]["status"] == "missing"
    assert empty["composer"]["status"] == "missing"
    assert empty["completion"]["status"] == "missing"
    assert empty["phase_gates"]["readonly_mapping"] == "blocked"


def test_survey_contenteditable_and_multiple_composers():
    report = make_survey(
        composers=[{"tag": "div", "kind": "contenteditable", "valueLength": None}]
    )
    verdict = assess_survey_report(report)
    assert verdict["composer"]["single_draft_write"] == "unsupported_contenteditable"
    assert "contenteditable_composer_adapter_refuses_until_drill" in verdict["warnings"]

    report = make_survey(
        composers=[
            {"tag": "textarea", "kind": "textarea", "valueLength": 0},
            {"tag": "input", "kind": "input", "valueLength": 3},
        ]
    )
    verdict = assess_survey_report(report)
    assert verdict["composer"]["status"] == "ambiguous"
    assert verdict["composer"]["draft_state"] == "nonempty"  # length only, no content


def test_survey_scrub_removes_planted_secrets():
    report = make_survey()
    report["messages"]["nodes"][0]["text"] = "PLANTED MESSAGE SECRET"
    report["composers"][0]["value"] = "PLANTED DRAFT SECRET"
    report["conversation"]["rawKey"] = "PLANTED CONVERSATION KEY"
    report["extra"] = {"body": "PLANTED BODY SECRET"}
    scrubbed = scrub_survey_report(report)
    blob = json.dumps(scrubbed)
    secrets = (
        "PLANTED MESSAGE",
        "PLANTED DRAFT",
        "PLANTED CONVERSATION",
        "PLANTED BODY",
        "SECRET",
    )
    for secret in secrets:
        assert secret not in blob
    verdict_blob = json.dumps(assess_survey_report(report))
    assert "PLANTED" not in verdict_blob


def test_survey_compare_reload_stability():
    before = make_survey()
    after = make_survey()
    after["pageInstanceId"] = "page-test-2"  # reload: our stamp regenerates
    diff = compare_survey_reports(before, after)
    assert diff["same_origin"] is True
    assert diff["same_conversation_fingerprint"] is True
    assert diff["page_instance_changed"] is True
    assert diff["stable_id_fingerprints_overlap"] == 3
    moved = make_survey()
    moved["conversation"]["primaryKeyFingerprint"] = "ffff0000"
    diff2 = compare_survey_reports(before, moved)
    assert diff2["same_conversation_fingerprint"] is False


def test_survey_load_rejects_oversized_and_bad_json(tmp_path):
    big = tmp_path / "big.json"
    big.write_text('{"surveyVersion": 1, "pad": "' + "x" * 1_000_001 + '"}', encoding="utf-8")
    with pytest.raises(SurveyError):
        load_survey_report(big)
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    with pytest.raises(SurveyError):
        load_survey_report(bad)
    with pytest.raises(SurveyError):
        assess_survey_report({"surveyVersion": 99})


def test_survey_cli_assess_and_compare(tmp_path):
    path = tmp_path / "survey.json"
    path.write_text(json.dumps(make_survey()), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "assistant.browser_link.survey", "assess", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    verdict = json.loads(proc.stdout)
    assert verdict["messages"]["status"] == "candidate"
    proc2 = subprocess.run(
        [sys.executable, "-m", "assistant.browser_link.survey", "compare", str(path), str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert json.loads(proc2.stdout)["same_conversation_fingerprint"] is True


# ------------------------------------------------------------------ pilot gates


def test_pilot_gates_walk_in_order_and_stop_on_uncertainty():
    ev = PilotEvidence()
    assert next_authorized_step(ev)["step"] == "read_only_survey"
    ev = PilotEvidence(mapping_ready=True)
    assert next_authorized_step(ev)["step"] == "background_readonly_checks"
    ev = PilotEvidence(mapping_ready=True, background_readonly_passed=True)
    assert next_authorized_step(ev)["step"] == "draft_preservation_drill"
    ev = PilotEvidence(
        mapping_ready=True,
        background_readonly_passed=True,
        draft_preservation_passed=True,
    )
    step = next_authorized_step(ev)
    assert step["step"] == "supervised_single_send" and step["send_authorized"] is True
    # Uncertainty/stop blocks everything, even a complete evidence pack.
    complete = PilotEvidence(
        mapping_ready=True,
        background_readonly_passed=True,
        draft_preservation_passed=True,
        supervised_send_passed=True,
        stop_drill_passed=True,
        navigation_drill_passed=True,
        uncertain_send_drill_passed=True,
        uncertain_pending=True,
    )
    assert next_authorized_step(complete)["step"] == "stop_and_reconcile_manually"
    assert authorize_long_send(complete, 5000)["authorized"] is False


def test_authorize_long_send_prefers_single_draft_then_verified_portions():
    base = dict(
        mapping_ready=True,
        background_readonly_passed=True,
        draft_preservation_passed=True,
        supervised_send_passed=True,
        stop_drill_passed=True,
        navigation_drill_passed=True,
        uncertain_send_drill_passed=True,
    )
    ev = PilotEvidence(**base, single_draft_capacity_chars=8000, continuation_verified=True)
    decision = authorize_long_send(ev, 5000)
    assert decision["strategy"] == "single_draft"  # preferred when both available
    assert decision["send_kwargs"] == {"single_draft_capacity_chars": 8000}

    ev = PilotEvidence(**base, single_draft_capacity_chars=2000)
    assert authorize_long_send(ev, 5000)["reason"] == "text_exceeds_verified_single_draft_capacity"

    ev = PilotEvidence(**base, continuation_verified=True)
    decision = authorize_long_send(ev, 5000)
    assert decision["strategy"] == "portions_verified_continuation"
    assert decision["send_kwargs"]["require_verified_continuation"] is True

    ev = PilotEvidence(**base)
    assert authorize_long_send(ev, 5000)["reason"] == "single_draft_capacity_unverified"
    # Never truncate: hostile lengths refuse outright.
    assert authorize_long_send(ev, 0)["authorized"] is False
    assert authorize_long_send(ev, True)["authorized"] is False


# ------------------------------------------------------------ transport: single draft


def test_single_draft_long_message_one_click_exact():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    text = "a" * 2000 + "\n" + "b🚀" * 1500 + " tail"  # >2000 chars, astral-safe
    assert len(text) > 2000
    out = transport.send(
        binding, text, attempt_id="long-1", single_draft_capacity_chars=200_000
    )
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 1 and out.parts_confirmed == 1
    assert page.click_count == 1
    own = [m["text"] for m in page.messages if m["speaker"] == "owner"]
    assert own == [text]  # exact, untruncated, ONE message


def test_single_draft_capacity_insufficient_refuses_without_consent():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    out = transport.send(
        binding, "x" * 5000, attempt_id="cap-1", single_draft_capacity_chars=2000
    )
    assert out.state is SendState.REFUSED
    assert out.reason == "portion_consent_required"
    assert page.click_count == 0


def test_single_draft_capacity_invalid_raises():
    _clock, _host, _page, transport = make_world()
    binding = designate(transport)
    for bad in (True, "8000", 0, -5, 200_001, 3.5):
        with pytest.raises((TypeError, ValueError)):
            transport.send(
                binding, "hello", attempt_id="bad-cap", single_draft_capacity_chars=bad
            )


def test_portions_require_verified_continuation_in_pilot_mode():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    text = "p" * 4500
    refused = transport.send(
        binding,
        text,
        attempt_id="portions-1",
        portion_consent=True,
        require_verified_continuation=True,
    )
    assert refused.state is SendState.REFUSED
    assert refused.reason == "continuation_unverified"
    assert page.click_count == 0


def test_portions_verified_continuation_in_order_exact():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    text = "p" * 2000 + "\n" + "q" * 1999 + "🚀" * 100
    out = transport.send(
        binding,
        text,
        attempt_id="portions-2",
        portion_consent=True,
        continuation_verified=True,
        require_verified_continuation=True,
    )
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 3
    own = [m["text"] for m in page.messages if m["speaker"] == "owner"]
    assert "".join(own) == text  # ordered, exact, untruncated


def test_portion_default_fails_closed_without_verified_continuation():
    # Production default: consent alone NEVER dispatches portions.
    # (The explicit require_verified_continuation=False opt-out exists
    # only for fixtures modelling an already-verified receiver.)
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    refused = transport.send(binding, "y" * 3000, attempt_id="legacy-1")
    assert refused.state is SendState.REFUSED
    assert refused.reason == "portion_consent_required"
    blocked = transport.send(binding, "y" * 3000, attempt_id="legacy-1", portion_consent=True)
    assert blocked.state is SendState.REFUSED
    assert blocked.reason == "continuation_unverified"
    assert page.click_count == 0
    out = transport.send(
        binding,
        "y" * 3000,
        attempt_id="legacy-1",
        portion_consent=True,
        require_verified_continuation=False,
    )
    assert out.state is SendState.CONFIRMED
    assert out.parts_total == 2
    assert page.click_count == 2


def test_single_draft_uncertain_never_retried():
    _clock, _host, page, transport = make_world()
    page.drop_send = True  # click lands nowhere; readback finds nothing
    binding = designate(transport)
    out = transport.send(
        binding,
        "z" * 3000,
        attempt_id="unc-1",
        deadline_seconds=1,
        single_draft_capacity_chars=8000,
    )
    assert out.state is SendState.UNCERTAIN, out
    assert page.click_count == 1
    again = transport.send(
        binding,
        "z" * 3000,
        attempt_id="unc-1",
        deadline_seconds=1,
        single_draft_capacity_chars=8000,
    )
    assert again.state is SendState.REFUSED
    assert again.reason == "duplicate_attempt"
    assert page.click_count == 1  # never re-clicked


def test_probe_nonempty_composer_refuses_before_dispatch():
    _clock, host, page, transport = make_world()
    binding = designate(transport)
    page.composer_value = "OWNER TYPING HERE"
    host.calls.clear()
    out = transport.send(
        binding, "w" * 3000, attempt_id="draft-1", single_draft_capacity_chars=8000
    )
    assert out.state is SendState.REFUSED, out
    assert out.reason == "composer_not_empty"
    assert ("compose", 101) not in host.calls  # refused BEFORE any dispatch
    assert page.click_count == 0
    assert page.composer_value == "OWNER TYPING HERE"  # preserved verbatim
    assert "OWNER TYPING" not in repr(out)
    assert transport.status("s1")["state"] == "STOPPED"


def test_single_draft_whitespace_draft_preserved_and_stop_blocks_retry():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    page.composer_value = "  \n\t "
    out = transport.send(
        binding, "v" * 3000, attempt_id="draft-2", single_draft_capacity_chars=8000
    )
    assert out.state is SendState.REFUSED and out.reason == "composer_not_empty"
    assert page.composer_value == "  \n\t "  # whitespace draft preserved
    page.composer_value = ""
    again = transport.send(
        binding, "v" * 3000, attempt_id="draft-3", single_draft_capacity_chars=8000
    )
    assert again.state is SendState.STOPPED  # human re-designation only
    assert page.click_count == 0


def test_stop_and_navigation_block_single_draft():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    transport.stop("s1")
    out = transport.send(
        binding, "u" * 3000, attempt_id="stop-1", single_draft_capacity_chars=8000
    )
    assert out.state is SendState.STOPPED
    assert page.click_count == 0

    _c2, _h2, page2, transport2 = make_world()
    binding2 = designate(transport2, session="s2")
    page2.conversation_key = "somewhere-else"  # owner navigated away
    out2 = transport2.send(
        binding2, "u" * 3000, attempt_id="nav-1", single_draft_capacity_chars=8000
    )
    assert out2.state is SendState.STOPPED, out2
    assert page2.click_count == 0


# ---------------------------------------------- O coordinator coordination (live)


def test_o_relay_long_message_gates_and_exact_reassembly():
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    def run_relay(allow_continuations, protocol_id, session):
        clock, host, _page, transport = make_world(conversation="conv-a")
        page_a = host.pages[101]
        page_b = FakePage(conversation="conv-b")
        host.pages[202] = page_b
        targets = (
            ConversationTarget(101, ARENA, "conv-a"),
            ConversationTarget(202, ARENA, "conv-b"),
        )
        policy = RelayPolicy(
            ttl_seconds=600,
            default_action="relay",
            allow_continuations=allow_continuations,
            continuation_protocol_id=protocol_id,
        )
        relay = OwnerScopedRelay.start(
            transport, session, targets, policy, owner_armed=True, clock=clock.now
        )
        return clock, host, page_a, page_b, transport, relay

    long_text = "relay-me-" * 400  # 3600 chars > 2000 portion size

    # Without continuation authorization O pauses; NOTHING is sent.
    _c, _h, page_a, page_b, _t, relay = run_relay(False, "", "o-long-blocked")
    page_a.seed("assistant", long_text)
    tick = relay.poll_once()
    assert tick.status == "paused" and tick.detail == "continuation_protocol_missing"
    assert page_b.click_count == 0

    # With an explicit continuation protocol PLUS registered verified
    # continuation evidence (the pilot seam O does not pass itself),
    # O relays ordered portions; the shipped transport confirms each,
    # exact reassembly, no truncation.
    _c2, _h2, page_a2, page_b2, _t2, relay2 = run_relay(True, "receiver-v1", "o-long-ok")
    reg = _t2.register_long_message_evidence(
        relay2.bindings[1], continuation_verified=True
    )
    assert reg["ok"] is True, reg
    page_a2.seed("assistant", long_text)
    assert relay2.poll_once().status == "processed"
    own = [m["text"] for m in page_b2.messages if m["speaker"] == "owner"]
    assert "".join(own) == long_text
    assert page_b2.click_count == len(own) >= 2


# ------------------------------------------------------------------ JS guards


def _js_without_comments(name: str) -> str:
    return "\n".join(
        line
        for line in (EXT / name).read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("//")
    )


def test_survey_js_read_only_by_construction():
    adapter = (EXT / "content_adapter.js").read_text(encoding="utf-8")
    start = adapter.index("function survey()")
    end = adapter.index("function probe()", start)
    survey_body = adapter[start:end]
    for forbidden in (".click(", ".focus(", "execCommand", "innerHTML"):
        assert forbidden not in survey_body, f"survey() contains {forbidden}"
    import re

    assert not re.search(r"\.value\s*=(?!=)", survey_body), "survey() assigns a value"
    assert not re.search(r"\.textContent\s*=(?!=)", survey_body), "survey() assigns textContent"
    code = _js_without_comments("content_adapter.js")
    assert code.count(".click(") == 1  # composeAndSend only
    assert ".focus(" not in code


def test_survey_is_popup_only_never_daemon_forwarded():
    worker = (EXT / "service_worker.js").read_text(encoding="utf-8")
    assert 'msg.type === "survey"' in worker
    port_ops = worker[worker.index("const PORT_OPS"):]
    port_ops_block = port_ops[: port_ops.index("};")]
    assert "survey" not in port_ops_block  # daemon cannot trigger surveys
    assert "survey" not in NativeHost.FORWARDED_OPS
    assert not hasattr(DaemonChannel, "survey")
    popup = (EXT / "popup.js").read_text(encoding="utf-8")
    assert "connectNative" not in popup
    assert "Download survey JSON" in (EXT / "popup.html").read_text(encoding="utf-8")


def test_node_harness_survey_scenarios_pass():
    if NODE is None:
        pytest.skip("node unavailable: harness not run")
    proc = subprocess.run(
        [NODE, str(EXT / "test" / "fake_page_harness.js")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ALL PASS" in proc.stdout
    for name in (
        "survey is read-only and content-free",
        "survey reports busy markers",
        "navigation is visible in survey identity",
        "probe reports non-empty composer",
    ):
        assert name in proc.stdout


# ------------------------------------------------- review round: hostile inputs


def test_survey_hostile_canaries_never_survive_scrub():
    report = make_survey()
    report["sendButtons"][0]["textVerbatim"] = "PRIVATE CONVERSATION TITLE"
    report["sendButtons"][0]["text"] = "PRIVATE CONVERSATION TITLE"
    report["href"]["pathTemplate"] = "/PRIVATECONVERSATIONTITLE/chat/<conversationKey>"
    report["href"]["searchParamNames"] = ["privatequeryname"]
    report["messages"]["nodes"][0]["attrs"][1]["enumValue"] = "private-conversation-title"
    report["messages"]["nodes"][0]["attrs"].append(
        {"name": "data-note", "enumValue": "extra-secret-slug", "value": "NESTED SECRET"}
    )
    report["unexpected"] = {"deeply": {"nested": "NESTED SECRET"}}
    report["composers"][0]["value"] = "DRAFT SECRET"
    report["composers"][0]["typeAttr"] = "PRIVATE-TYPE-SECRET"
    report["origin"] = "https://arena.ai"
    for blob in (
        json.dumps(scrub_survey_report(report)),
        json.dumps(assess_survey_report(report)),
        json.dumps(compare_survey_reports(report, report)),
    ):
        for canary in (
            "PRIVATE CONVERSATION TITLE",
            "PRIVATECONVERSATIONTITLE",
            "privatequeryname",
            "private-conversation-title",
            "extra-secret-slug",
            "NESTED SECRET",
            "DRAFT SECRET",
            "PRIVATE-TYPE-SECRET",
            "textVerbatim",
            "searchParamNames",
        ):
            assert canary not in blob
    scrubbed = scrub_survey_report(report)
    assert scrubbed["href"]["pathTemplate"] == "/<segment>/chat/<conversationKey>"
    assert "unexpected" not in scrubbed
    # Malformed shapes fail closed instead of passing through.
    weird = scrub_survey_report(
        {"surveyVersion": 1, "messages": {"nodeCount": "many", "nodes": "nope"},
         "composers": [42, {"kind": ["textarea"]}], "sendButtons": "nope"}
    )
    assert weird["messages"] == {"nodeCount": 0, "nodes": []}
    assert weird["sendButtons"] == []
    assert weird["composers"][0]["kind"] == "other"


def test_pilot_evidence_rejects_string_flags():
    flags = (
        "mapping_ready",
        "background_readonly_passed",
        "draft_preservation_passed",
        "supervised_send_passed",
        "stop_drill_passed",
        "navigation_drill_passed",
        "uncertain_send_drill_passed",
        "continuation_verified",
        "session_stopped",
        "uncertain_pending",
    )
    for flag in flags:
        kwargs = {name: True for name in flags}
        kwargs[flag] = "false"  # truthy string masquerading as evidence
        with pytest.raises(TypeError):
            PilotEvidence(**kwargs)
    # The reviewer's exact repro pack must not construct at all.
    with pytest.raises(TypeError):
        PilotEvidence(
            mapping_ready="false",
            background_readonly_passed="false",
            draft_preservation_passed="false",
            supervised_send_passed="false",
            stop_drill_passed="false",
            navigation_drill_passed="false",
            uncertain_send_drill_passed="false",
            continuation_verified="false",
        )


def test_authorize_long_send_blocked_until_all_phases_complete():
    # Capacity measured but supervised send + drills not yet evidenced:
    # a long send must NOT be authorized at the supervised phase.
    ev = PilotEvidence(
        mapping_ready=True,
        background_readonly_passed=True,
        draft_preservation_passed=True,
        single_draft_capacity_chars=8000,
    )
    decision = authorize_long_send(ev, 5000)
    assert decision["authorized"] is False
    assert decision["step"] == "supervised_single_send"


def test_truncated_readback_row_never_confirms():
    _clock, _host, page, transport = make_world()
    page.drop_send = True
    page.truncated_echo = True  # click lands a TRUNCATED exact-text row
    binding = designate(transport)
    out = transport.send(
        binding, "exact-looking truncated target", attempt_id="trunc-1", deadline_seconds=1
    )
    assert out.state is SendState.UNCERTAIN, out  # never confirmed, never retried
    assert page.click_count == 1
    assert page.messages[-1]["text"] == "exact-looking truncated target"
    assert page.messages[-1]["truncated"] is True


def test_scan_page_cap_exhaustion_is_incomplete_never_confirms():
    _clock, host, page, transport = make_world()
    binding = designate(transport)

    def flood_after_click():
        for _ in range(1100):
            page.seed("assistant", "filler reply")

    host.on_compose = flood_after_click
    out = transport.send(
        binding, "candidate-before-the-flood", attempt_id="scan-1", deadline_seconds=1
    )
    # The candidate is found on page 1, but 20 pages exhaust without
    # reaching the end: later ambiguous duplicates cannot be ruled
    # out, so the scan is incomplete and the attempt is UNCERTAIN.
    assert out.state is SendState.UNCERTAIN, out
    assert page.click_count == 1


def test_utf16_units_helper():
    from assistant.browser_link.contract import utf16_units

    assert utf16_units("") == 0
    assert utf16_units("abc") == 3
    assert utf16_units("🚀") == 2
    assert utf16_units("a🚀b") == 4


def test_register_evidence_rejects_forged_binding():
    from dataclasses import replace

    _clock, _host, _page, transport = make_world()
    binding = designate(transport)
    forged = replace(binding, expires_at=binding.expires_at + 9999)
    reg = transport.register_long_message_evidence(
        forged, single_draft_capacity_chars=8000
    )
    assert reg["ok"] is False
    assert reg["reason"] == "wrong_tab"
    assert transport.status("s1")["state"] == "STOPPED"


def test_o_relay_registered_capacity_one_click_and_default_blocked():
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    def run_relay(session):
        clock, host, _p, transport = make_world(conversation="conv-a")
        page_a = host.pages[101]
        page_b = FakePage(conversation="conv-b")
        host.pages[202] = page_b
        targets = (
            ConversationTarget(101, ARENA, "conv-a"),
            ConversationTarget(202, ARENA, "conv-b"),
        )
        policy = RelayPolicy(
            ttl_seconds=600,
            default_action="relay",
            allow_continuations=True,
            continuation_protocol_id="receiver-v1",
        )
        relay = OwnerScopedRelay.start(
            transport, session, targets, policy, owner_armed=True, clock=clock.now
        )
        return transport, page_a, page_b, relay

    long_text = "capacity-relay-" * 300  # 4500 chars

    # Default (no evidence registered): O attempts, transport refuses
    # continuation_unverified, O pauses. ZERO multi-sends.
    _t, page_a, page_b, relay = run_relay("o-ev-default-blocked")
    page_a.seed("assistant", long_text)
    assert relay.poll_once().status == "paused"
    assert page_b.click_count == 0

    # Evidence registered on the WRONG (source) binding does not apply.
    _t, page_a, page_b, relay = run_relay("o-ev-wrong-binding")
    reg = _t.register_long_message_evidence(
        relay.bindings[0], single_draft_capacity_chars=8000
    )
    assert reg["ok"] is True
    page_a.seed("assistant", long_text)
    assert relay.poll_once().status == "paused"
    assert page_b.click_count == 0

    # Evidence on the DESTINATION binding: O passes no kwargs, the
    # transport consults its registry -> ONE click, ONE exact message.
    _t, page_a, page_b, relay = run_relay("o-ev-capacity")
    reg = _t.register_long_message_evidence(
        relay.bindings[1], single_draft_capacity_chars=8000
    )
    assert reg["ok"] is True
    page_a.seed("assistant", long_text)
    assert relay.poll_once().status == "processed"
    assert page_b.click_count == 1
    own = [m["text"] for m in page_b.messages if m["speaker"] == "owner"]
    assert own == [long_text]


# ---------------------------------------------- review round 2: scan honesty + O evidence


def _send_echo_case(mode):
    _clock, host, page, transport = make_world()
    page.drop_send = True
    page.echo_mode = mode
    binding = designate(transport)
    out = transport.send(
        binding, "uninspectable candidate target", attempt_id=f"echo-{mode}",
        deadline_seconds=1,
    )
    assert out.state is SendState.UNCERTAIN, (mode, out)
    assert page.click_count == 1
    again = transport.send(
        binding, "uninspectable candidate target", attempt_id=f"echo-{mode}",
        deadline_seconds=1,
    )
    assert again.state is SendState.REFUSED  # post-click: never retried
    assert page.click_count == 1


def test_scan_matching_identity_none_never_confirms():
    _send_echo_case("identity_none")


def test_scan_matching_unknown_completion_never_confirms():
    _send_echo_case("unknown_completion")


def test_scan_matching_unknown_speaker_never_confirms():
    _send_echo_case("unknown_speaker")


def test_scan_good_candidate_plus_truncated_duplicate_never_confirms():
    _clock, host, page, transport = make_world()
    binding = designate(transport)
    text = "good plus truncated twin"

    def seed_twin():
        page.seed("owner", text, truncated=True)

    host.on_compose = seed_twin
    out = transport.send(binding, text, attempt_id="twin-1", deadline_seconds=1)
    assert out.state is SendState.UNCERTAIN, out
    assert page.click_count == 1


def test_scan_verified_assistant_duplicate_still_confirms_once():
    _clock, host, page, transport = make_world()
    binding = designate(transport)
    text = "inspectable assistant identical text"

    def seed_assistant_copy():
        page.seed("assistant", text)

    host.on_compose = seed_assistant_copy
    out = transport.send(binding, text, attempt_id="assist-1", deadline_seconds=2)
    assert out.state is SendState.CONFIRMED, out
    assert page.click_count == 1


def test_evidence_query_per_destination_exact_o_shape():
    # Exact O-coordinator contract (f3eaa8f): None when no live
    # evidence; else exactly the identity+evidence dict validated
    # against the trusted stored destination binding.
    import dataclasses

    clock, host, page, transport = make_world()
    page_b = FakePage(conversation="conv-b")
    host.pages[202] = page_b
    bind_a = designate(transport, tab_id=101, session="s1", key="conv-main")
    bind_b = designate(transport, tab_id=202, session="s1", key="conv-b")

    # Fresh transport: absence is None (NOT a defaults dict — O
    # pauses on any malformed dict), aggregates diagnostic-only.
    assert transport.continuation_verified is not True
    assert transport.single_draft_max_chars == 2000
    assert transport.long_message_evidence(bind_b) is None
    assert transport.long_message_evidence(bind_a) is None

    reg = transport.register_long_message_evidence(
        bind_b, single_draft_capacity_chars=8000, continuation_verified=True
    )
    assert reg["ok"] is True
    assert transport.single_draft_max_chars == 8000
    assert transport.continuation_verified is True
    # Per-destination: the source/other binding still has no evidence.
    assert transport.long_message_evidence(bind_a) is None
    qb = transport.long_message_evidence(bind_b)
    assert qb == {
        "binding_id": bind_b.binding_id,
        "session_id": "s1",
        "tab_id": 202,
        "conversation_key": "conv-b",
        "expires_at": bind_b.expires_at,
        "single_draft_capacity_chars": 8000,
        "continuation_verified": True,
    }
    assert type(qb["continuation_verified"]) is bool
    assert type(qb["tab_id"]) is int

    # A forged/extended copy of the presented binding gets nothing:
    # fingerprint must match the registered binding exactly.
    forged = dataclasses.replace(bind_b, tab_id=999)
    assert transport.long_message_evidence(forged) is None
    forged2 = dataclasses.replace(bind_b, expires_at=bind_b.expires_at + 10_000)
    assert transport.long_message_evidence(forged2) is None
    assert transport.long_message_evidence(object()) is None

    # Stop kills evidence everywhere (query None; aggregates reset).
    transport.stop("s1")
    assert transport.continuation_verified is not True
    assert transport.single_draft_max_chars == 2000
    assert transport.long_message_evidence(bind_b) is None


def test_evidence_query_continuation_only_and_capacity_only():
    _clock, _host, _page, transport = make_world()
    binding = designate(transport)
    assert transport.register_long_message_evidence(
        binding, continuation_verified=True
    )["ok"] is True
    q = transport.long_message_evidence(binding)
    assert q["single_draft_capacity_chars"] is None
    assert q["continuation_verified"] is True

    _c2, _h2, _p2, transport2 = make_world()
    binding2 = designate(transport2)
    assert transport2.register_long_message_evidence(
        binding2, single_draft_capacity_chars=8000
    )["ok"] is True
    q2 = transport2.long_message_evidence(binding2)
    assert q2["single_draft_capacity_chars"] == 8000
    assert q2["continuation_verified"] is False
    assert type(q2["continuation_verified"]) is bool


def test_evidence_expires_with_binding():
    clock, _host, _page, transport = make_world()
    binding = designate(transport, ttl=10)
    assert transport.register_long_message_evidence(
        binding, single_draft_capacity_chars=8000, continuation_verified=True
    )["ok"] is True
    assert transport.long_message_evidence(binding) is not None
    assert transport.single_draft_max_chars == 8000
    clock.sleep(11)  # past expiry (FakeClock.now used by transport)
    assert transport.single_draft_max_chars == 2000
    assert transport.continuation_verified is not True
    assert transport.long_message_evidence(binding) is None


def test_global_attribute_cannot_bypass_per_binding_evidence():
    # Review repro: NO registered binding evidence; setting global
    # transport attributes must be impossible, and consent alone
    # must never authorize portions.
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    with pytest.raises(AttributeError):
        transport.continuation_verified = True
    with pytest.raises(AttributeError):
        transport.single_draft_max_chars = 8000
    assert transport.continuation_verified is not True
    assert transport.long_message_evidence(binding) is None
    out = transport.send(
        binding, "y" * 3000, attempt_id="global-bypass", portion_consent=True
    )
    assert out.state is SendState.REFUSED, out
    assert page.click_count == 0

    # Wrong binding: evidence registered for B never authorizes A.
    _c2, host2, page_a2, transport2 = make_world()
    page_b2 = FakePage(conversation="conv-b")
    host2.pages[202] = page_b2
    bind_a = designate(transport2, tab_id=101, session="s1", key="conv-main")
    bind_b = designate(transport2, tab_id=202, session="s1", key="conv-b")
    assert transport2.register_long_message_evidence(
        bind_b, single_draft_capacity_chars=8000, continuation_verified=True
    )["ok"] is True
    out_a = transport2.send(
        bind_a, "w" * 3000, attempt_id="wrong-bind", portion_consent=True
    )
    assert out_a.state is SendState.REFUSED, out_a
    assert page_a2.click_count == 0
    # ...while B itself dispatches on its own evidence (sanity).
    out_b = transport2.send(bind_b, "w" * 3000, attempt_id="right-bind")
    assert out_b.state is SendState.CONFIRMED, out_b
    assert out_b.parts_total == 1
    assert page_b2.click_count == 1

    # Explicitly unverified receiver: registered evidence with
    # continuation_verified=False refuses portions despite consent.
    _c3, _h3, page3, transport3 = make_world()
    binding3 = designate(transport3)
    assert transport3.register_long_message_evidence(
        binding3, single_draft_capacity_chars=2000, continuation_verified=False
    )["ok"] is True
    out3 = transport3.send(
        binding3, "u" * 3000, attempt_id="unverified-receiver", portion_consent=True
    )
    assert out3.state is SendState.REFUSED, out3
    assert page3.click_count == 0


# ---------------- review round 4: known capacity < 2000 enforced at dispatch


def _cap_world(capacity=1000, continuation=False):
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    reg = transport.register_long_message_evidence(
        binding,
        single_draft_capacity_chars=capacity,
        continuation_verified=continuation,
    )
    assert reg["ok"] is True, reg
    return page, transport, binding


def _owner_texts(page):
    return [m["text"] for m in page.messages if m.get("speaker") == "owner"]


def test_known_capacity_1000_fit_boundary_and_over_refusals():
    # Exactly at capacity: one draft, one click, exact text.
    page, transport, binding = _cap_world()
    out = transport.send(binding, "a" * 1000, attempt_id="cap-fit")
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 1
    assert page.click_count == 1
    assert "".join(_owner_texts(page)) == "a" * 1000

    # One over, the reviewer's 1500 repro, and the 2000 boundary:
    # all over the KNOWN capacity -> refuse pre-dispatch, zero
    # clicks, nothing truncated, nothing portioned without consent.
    for n, tag in ((1001, "cap-1001"), (1500, "cap-1500"), (2000, "cap-2000")):
        page, transport, binding = _cap_world()
        out = transport.send(binding, "b" * n, attempt_id=tag)
        assert out.state is SendState.REFUSED, (n, out)
        assert page.click_count == 0
        assert _owner_texts(page) == []


def test_known_capacity_over_with_consent_but_unverified_continuation_refuses():
    # Consent alone is not verified continuation.
    page, transport, binding = _cap_world(continuation=False)
    out = transport.send(
        binding, "c" * 1500, attempt_id="cap-nocont", portion_consent=True
    )
    assert out.state is SendState.REFUSED, out
    assert out.reason == "continuation_unverified"
    assert page.click_count == 0
    assert _owner_texts(page) == []


def test_known_capacity_verified_portions_sized_at_capacity_exact():
    page, transport, binding = _cap_world(continuation=True)
    text = ("word " * 500) + "tail"  # 2504 chars, newline-free
    out = transport.send(
        binding, text, attempt_id="cap-portions", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED, out
    chunks = _owner_texts(page)
    assert out.parts_total == len(chunks) == 3
    assert page.click_count == 3
    assert all(len(c) <= 1000 for c in chunks)  # sized at VERIFIED capacity
    assert "".join(chunks) == text  # exact reassembly, never truncated

    # Exactly 2000 chars at capacity 1000: two 1000-char portions.
    page, transport, binding = _cap_world(continuation=True)
    out = transport.send(
        binding, "d" * 2000, attempt_id="cap-2000p", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED, out
    assert _owner_texts(page) == ["d" * 1000, "d" * 1000]


def test_known_capacity_kwarg_also_enforced_below_2000():
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    out = transport.send(
        binding, "e" * 1500, attempt_id="cap-kwarg",
        single_draft_capacity_chars=1000,
    )
    assert out.state is SendState.REFUSED, out
    assert page.click_count == 0


def test_known_capacity_astral_unicode_boundaries():
    # Capacity counts code points for drafting; astral chars are
    # never halved and never truncated to fit.
    page, transport, binding = _cap_world()
    text = "🚀" * 1000  # 1000 code points, 2000 UTF-16 units
    out = transport.send(binding, text, attempt_id="cap-astral-fit")
    assert out.state is SendState.CONFIRMED, out
    assert _owner_texts(page) == [text]

    page, transport, binding = _cap_world(continuation=True)
    text = "🚀" * 1500
    out = transport.send(
        binding, text, attempt_id="cap-astral-portions", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED, out
    chunks = _owner_texts(page)
    assert all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks) == text

    page, transport, binding = _cap_world()
    out = transport.send(binding, "🚀" * 1001, attempt_id="cap-astral-over")
    assert out.state is SendState.REFUSED, out
    assert page.click_count == 0
    assert _owner_texts(page) == []


def test_known_capacity_is_per_destination_not_borrowed():
    _clock, host, page_a, transport = make_world()
    page_b = FakePage(conversation="conv-b")
    host.pages[202] = page_b
    bind_a = designate(transport, tab_id=101, session="s1", key="conv-main")
    bind_b = designate(transport, tab_id=202, session="s1", key="conv-b")
    assert transport.register_long_message_evidence(
        bind_b, single_draft_capacity_chars=1000, continuation_verified=True
    )["ok"] is True
    # 1500 chars to B (known cap 1000, no consent) refuses...
    out_b = transport.send(bind_b, "f" * 1500, attempt_id="cap-wrong-b")
    assert out_b.state is SendState.REFUSED, out_b
    assert page_b.click_count == 0
    # ...while A (no known capacity) sends the same length as one
    # ordinary <=2000 draft: B's evidence neither blocks nor helps A.
    out_a = transport.send(bind_a, "f" * 1500, attempt_id="cap-wrong-a")
    assert out_a.state is SendState.CONFIRMED, out_a
    assert out_a.parts_total == 1
    assert page_a.click_count == 1


# ---------------- review round 5: single deterministic portion plan


def test_portion_plan_identity_and_counts():
    from assistant.browser_link.contract import portion_plan, portion_size

    texts = [
        "x",
        "a" * 999,
        ("x" * 600 + "\n") * 3 + "y" * 197,  # reviewer exact case, 2000
        "ab\n" * 1000,  # frequent newlines, 3000
        "🚀" * 1500,  # astral, 1500 cp
        "word " * 900,  # 4500
        "\n".join("line%d" % i for i in range(300)),
    ]
    for text in texts:
        for capacity in (None, 1, 7, 1000, 2000, 8000):
            plan = portion_plan(text, capacity)
            assert "".join(plan) == text  # exact, never truncated
            if capacity is not None and len(text) <= capacity:
                assert plan == [text]
            else:
                size = portion_size(capacity)
                assert len(plan) == -(-len(text) // size)
                assert all(len(p) == size for p in plan[:-1])
                assert all(len(p) <= size for p in plan)
    assert portion_size(None) == 2000
    assert portion_size(1000) == 1000
    assert portion_size(8000) == 2000
    with pytest.raises((TypeError, ValueError)):
        portion_plan("abc", "1000")
    with pytest.raises((TypeError, ValueError)):
        portion_plan("abc", 0)


def test_reviewer_multiline_case_two_parts_exact():
    # ("x"*600+"\n")*3 + "y"*197 = 2000 chars at capacity 1000:
    # the deterministic plan is exactly two 1000-char pieces (the
    # old newline-preferring split made 3 and broke receipt counts).
    page, transport, binding = _cap_world(continuation=True)
    text = ("x" * 600 + "\n") * 3 + "y" * 197
    assert len(text) == 2000
    out = transport.send(
        binding, text, attempt_id="plan-reviewer", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 2
    assert page.click_count == 2
    assert _owner_texts(page) == [text[:1000], text[1000:]]


def test_frequent_newlines_and_extreme_capacities():
    page, transport, binding = _cap_world(continuation=True)
    text = "ab\n" * 1000  # 3000 chars, newline every 3 chars
    out = transport.send(
        binding, text, attempt_id="plan-freqnl", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 3
    assert "".join(_owner_texts(page)) == text

    # Capacity 1: every char its own portion; fit is one char.
    _c, _h, page1, transport1 = make_world()
    binding1 = designate(transport1)
    assert transport1.register_long_message_evidence(
        binding1, single_draft_capacity_chars=1, continuation_verified=True
    )["ok"] is True
    out1 = transport1.send(
        binding1, "ab", attempt_id="plan-cap1", portion_consent=True
    )
    assert out1.state is SendState.CONFIRMED, out1
    assert _owner_texts(page1) == ["a", "b"]

    # Capacity 2000: 4000 chars -> exactly two 2000-char portions.
    page, transport, binding = _cap_world(capacity=2000, continuation=True)
    out = transport.send(
        binding, "z" * 4000, attempt_id="plan-cap2000", portion_consent=True
    )
    assert out.state is SendState.CONFIRMED, out
    assert out.parts_total == 2
    assert _owner_texts(page) == ["z" * 2000, "z" * 2000]
