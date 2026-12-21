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
        self.composer_value = ""
        self.composer_kind = "textarea"
        self._next = 0

    def seed(self, speaker, text, *, complete_state="complete"):
        self._next += 1
        self.messages.append(
            {
                "nodeId": self._next,
                "messageId": f"m-{self._next}",
                "speaker": speaker,
                "text": text,
                "complete_state": complete_state,
                "truncated": False,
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
                    "truncated": msg["truncated"],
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
        return self._page(tab_id).compose(text, attempt_id, identity)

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
            "searchParamNames": [],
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
        "sendButtons": [{"tag": "button", "typeAttr": "submit", "disabled": True}],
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
        {"source": "canonical", "patternMatched": True, "keyFingerprint": "zzzz9999"}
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


def test_legacy_portion_consent_behavior_unchanged():
    # O-coordinator compatibility: no new kwargs -> portion_consent governs.
    _clock, _host, page, transport = make_world()
    binding = designate(transport)
    refused = transport.send(binding, "y" * 3000, attempt_id="legacy-1")
    assert refused.state is SendState.REFUSED
    assert refused.reason == "portion_consent_required"
    out = transport.send(binding, "y" * 3000, attempt_id="legacy-1", portion_consent=True)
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

    # With an explicit continuation protocol O relays ordered portions;
    # the shipped transport confirms each, exact reassembly, no truncation.
    _c2, _h2, page_a2, page_b2, _t2, relay2 = run_relay(True, "receiver-v1", "o-long-ok")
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
