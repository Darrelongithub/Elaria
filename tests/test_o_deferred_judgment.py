"""Deferred judgment and route-status contracts over O's coordinator and real C/Z seams."""

import hashlib
import json
import os
import re

import pytest
from test_o_orchestrator import Clock, FakeScopedTransport, z_world

from assistant.hands.core import (
    ConversationTarget,
    JudgmentContext,
    JudgmentDecision,
    OwnerDecisionRule,
    OwnerInstructions,
    OwnerScopedRelay,
    RelayPolicy,
)

ORIGIN = "https://arena.ai"
A = ConversationTarget(11, ORIGIN, "conv-a")
B = ConversationTarget(22, ORIGIN, "conv-b")
C = ConversationTarget(33, ORIGIN, "conv-c")
D = ConversationTarget(44, ORIGIN, "conv-d")
TEXT = ("Māua 🚀\nline  one\t\n" * 230) + "終わり\n"


class DeferredJudge:
    """Progress is bound to the exact context, just as C's is."""

    def __init__(self, deferrals=1, *, progress=None, routes=None, defer_sources=None):
        self.deferrals = deferrals
        self.progress = {} if progress is None else progress
        self.contexts = []
        self.queries = []
        self.calls = {}
        self.route_set = set(routes or ())
        self.defer_sources = set(defer_sources) if defer_sources is not None else None

    @staticmethod
    def key(context):
        return (context.session_id, context.source_conversation_key,
                context.other_conversation_key, context.text_sha256)

    def decide(self, context):
        self.contexts.append(context)
        key = self.key(context)
        self.calls[key] = self.calls.get(key, 0) + 1
        if (self.defer_sources is None or context.source_conversation_key in self.defer_sources) \
                and self.calls[key] <= self.deferrals:
            self.progress[key] = self.progress.get(key, 0) + 1
            return JudgmentDecision("hold", reason_code="judge_deferred")
        self.progress.pop(key, None)
        return JudgmentDecision("relay", reason_code="judge_relay")

    def deferred_parts(self, context):
        self.queries.append(context)
        value = self.progress.get(self.key(context), 0)
        if isinstance(value, Exception):
            raise value
        return value

    def routes(self):
        return tuple(sorted(self.route_set))

    def add_route(self, source, destination):
        if (source, destination) in self.route_set:
            return False
        self.route_set.add((source, destination))
        return True


def world(engine, *, targets=(A, B), routes=None, extra=(), ttl_seconds=600, **limits):
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for target in targets + extra:
        transport.add_page(target.tab_id, target.conversation_key)
    policy = RelayPolicy(ttl_seconds=ttl_seconds, default_action="hold", max_messages=500,
                         max_per_minute=120, owner_instructions=OwnerInstructions("deferred", "relay"),
                         judgment_engine=engine, allow_continuations=True,
                         continuation_protocol_id="receiver-v1", **limits)
    app = OwnerScopedRelay.start(transport, "deferred-session", targets, policy,
                                 owner_armed=True, clock=clock, routes=routes or ())
    return clock, transport, app


def register(transport, app, index=1, capacity=1000):
    assert transport.register_long_message_evidence(
        app.bindings[index], single_draft_capacity_chars=capacity,
        continuation_verified=True)["ok"] is True


def test_deferred_keeps_cursor_context_exact_text_and_sends_once():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport, app = world(judge)
    register(transport, app)
    row = transport.append(11, role="assistant", text=TEXT)
    first = app.poll_once()
    assert (first.status, first.detail, first.processed) == ("paused", "judge_deferred", 1)
    assert app.active and app.cursors[0] == 0
    assert app.core.count == 1 and app.status()["pending_proposals"] == 1
    assert app.status()["deferred_message_count"] == 1
    assert app.status()["deferred_judgments"][0]["parts_judged"] == 1
    assert transport.sent_portions == []
    proposal = next(iter(app.core.proposals.values()))

    second = app.poll_once()
    assert second.status == "processed" and second.processed >= 1
    assert app.core.count == 1  # retry and destination echoes are not new assistant turns
    assert sum(record["event"] == "observed" for record in app.core.records) == 1
    assert app.cursors[0] == row["node_id"]
    assert len(judge.contexts) == 2 and judge.contexts[0] is judge.contexts[1]
    assert judge.contexts[0].text == TEXT
    assert judge.contexts[0].text_sha256 == hashlib.sha256(TEXT.encode()).hexdigest()
    assert judge.queries[0] is judge.contexts[0] and judge.queries[-1] is judge.contexts[0]
    assert len(app.core.proposals) == 1 and proposal.proposal_id in app.core.sent
    assert "".join(item[3] for item in transport.sent_portions) == TEXT
    assert len({item[0] for item in transport.sent_portions}) == 1
    assert [item[1] for item in transport.sent_portions] == list(range(1, len(transport.sent_portions) + 1))
    assert all(len(item[3]) <= 1000 for item in transport.sent_portions)
    assert app.status()["deferred_message_count"] == 0
    assert app.poll_once().status == "idle"  # echoes were consumed in the same poll
    assert len(judge.contexts) == 2
    assert "".join(item[3] for item in transport.sent_portions) == TEXT


def test_attempt_bound_is_inclusive_and_never_sends():
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge, max_deferred_attempts=2)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_attempts_exhausted"
    assert app.status()["deferred_reason"] == "deferred_attempts_exhausted"
    assert len(judge.contexts) == 2 and transport.sent_portions == []
    assert app.poll_once().status == "stopped"
    assert len(judge.contexts) == 2


def test_elapsed_bound_includes_judgment_time_and_survives_empty_reads():
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"),))
    clock, transport, app = world(judge, deferred_timeout_seconds=10)
    row = transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    transport.pages[11]["messages"].remove(row)
    clock.advance(9)
    assert app.poll_once().detail == "judge_deferred" and app.active
    clock.advance(1)
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_timeout"
    assert len(judge.contexts) == 1 and transport.sent_portions == []


@pytest.mark.parametrize("value", [0, None, True, -1, "1", RuntimeError("progress unavailable")])
def test_zero_or_invalid_progress_is_terminal_without_retry(value):
    judge = DeferredJudge(routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge)
    def progress(context):
        judge.queries.append(context)
        if isinstance(value, Exception):
            raise value
        return value

    judge.deferred_parts = progress
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == ("deferred_no_progress" if value == 0 and type(value) is int
                                       else "deferred_progress_invalid")
    assert len(judge.contexts) == 1 and transport.sent_portions == []


def test_missing_progress_capability_fails_closed():
    class Legacy:
        def decide(self, context):
            return JudgmentDecision("hold", reason_code="judge_deferred")

    _, transport, app = world(Legacy())
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_progress_invalid"
    assert transport.sent_portions == []


def test_progress_disappearing_before_retry_never_restarts_judgment():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    judge.progress.clear()
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_no_progress"
    assert len(judge.contexts) == 1 and transport.sent_portions == []


@pytest.mark.parametrize("row_state", ["empty", "streaming"])
def test_vanished_progress_fails_closed_even_when_source_has_no_completed_row(row_state):
    judge = DeferredJudge(deferrals=10, routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge)
    row = transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    if row_state == "empty":
        transport.pages[11]["messages"].remove(row)
    else:
        row.update(text="editing", complete=False, completion_state="streaming", state="streaming")
    judge.progress.clear()
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_no_progress"
    assert len(judge.contexts) == 1 and transport.sent_portions == []


def test_progress_regression_is_terminal_before_rejudging():
    judge2 = DeferredJudge(deferrals=10, routes=(("conv-a", "conv-b"),))
    _, transport2, app2 = world(judge2)
    transport2.append(11, role="assistant", text=TEXT)
    assert app2.poll_once().status == "paused"
    key = next(iter(judge2.progress))
    judge2.progress[key] = 3
    assert app2.poll_once().status == "paused" and app2.active
    judge2.progress[key] = 1
    assert app2.poll_once().detail == "judge_deferred" and not app2.active
    assert app2.status()["reason"] == "deferred_progress_regressed"
    assert len(judge2.contexts) == 2 and transport2.sent_portions == []


def test_streaming_never_reaches_judge_and_resumes_only_completed_exact_row():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport, app = world(judge)
    register(transport, app)
    row = transport.append(11, role="assistant", text="partial", complete=False)
    assert app.poll_once().status == "waiting" and judge.contexts == []
    row.update(text=TEXT, complete=True, completion_state="complete", state="ready")
    assert app.poll_once().status == "paused" and app.active
    row.update(text="partial again", complete=False, completion_state="streaming", state="streaming")
    assert app.poll_once().status == "waiting" and len(judge.contexts) == 1
    row.update(text=TEXT, complete=True, completion_state="complete", state="ready")
    assert app.poll_once().status == "processed"
    assert "".join(item[3] for item in transport.sent_portions) == TEXT
    assert len(judge.contexts) == 2


@pytest.mark.parametrize("change,expected", [
    ({"text": TEXT + "edited"}, "deferred_source_changed"),
    ({"text": ""}, "deferred_source_changed"),
    ({"message_id": "replacement-message"}, "deferred_source_changed"),
    ({"node_id": 99}, "deferred_source_changed"),
    ({"speaker": "owner"}, "deferred_identity_changed"),
    ({"relay_echo": True}, "deferred_identity_changed"),
    ({"state": "unknown"}, "deferred_identity_changed"),
    ({"state": "streaming"}, "deferred_identity_changed"),
    ({"message_id": "replacement-message", "text": "streaming replacement",
      "complete": False, "completion_state": "streaming", "state": "streaming"},
     "deferred_source_changed"),
])
def test_changed_deferred_source_row_fails_closed_without_reobserving(change, expected):
    judge = DeferredJudge(deferrals=10, routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport, app = world(judge)
    register(transport, app)
    row = transport.append(11, role="assistant", text=TEXT)
    original_id = row["message_id"]
    assert app.poll_once().status == "paused" and app.active
    proposal = next(iter(app.core.proposals.values()))
    row.update(change)
    tick = app.poll_once()
    assert (tick.status, tick.detail) == ("paused", "judge_deferred") and not app.active
    assert app.status()["reason"] == expected
    assert app.cursors[0] == 0 and app.core.count == 1
    assert len(judge.contexts) == 1 and not transport.sent_portions
    assert app.core.proposals == {proposal.proposal_id: proposal}
    assert app.core.seen_messages[(proposal.source.session_nonce, original_id)] == (
        hashlib.sha256(TEXT.encode()).hexdigest(), "assistant", False)
    assert app.poll_once().status == "stopped" and len(judge.contexts) == 1


def test_completed_edit_after_temporary_streaming_is_terminal():
    judge = DeferredJudge(deferrals=10, routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge)
    row = transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    row.update(text="temporary render", complete=False, completion_state="streaming", state="streaming")
    assert app.poll_once().status == "waiting" and app.active
    row.update(text=TEXT + "edited", complete=True, completion_state="complete", state="ready")
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_source_changed"
    assert app.core.count == 1 and len(judge.contexts) == 1 and not transport.sent_portions


def test_distinct_message_ids_with_identical_text_are_not_deduplicated():
    judge = DeferredJudge(deferrals=0, routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport, app = world(judge)
    transport.append(11, role="assistant", text="same exact body")
    transport.append(11, role="assistant", text="same exact body")
    assert app.poll_once().status == "processed"
    assert [item[3] for item in transport.sent_portions] == ["same exact body", "same exact body"]
    assert len({item[0] for item in transport.sent_portions}) == 2


def test_independent_conversations_and_new_tab_continue_while_one_is_deferred():
    routes = (("conv-a", "conv-b"), ("conv-b", "conv-c"), ("conv-c", "conv-a"))
    judge = DeferredJudge(deferrals=2, routes=routes, defer_sources={"conv-a"})
    _, transport, app = world(judge, targets=(A, B, C), routes=routes, extra=(D,))
    register(transport, app, index=1)
    transport.append(11, role="assistant", text=TEXT)
    transport.append(22, role="assistant", text="B to C")
    assert app.poll_once().status == "paused" and app.active
    assert [item[3] for item in transport.sent_portions] == ["B to C"]
    assert app.add_target(D, route_to="conv-a") == 3
    transport.append(44, role="assistant", text="D to A")
    assert app.poll_once().status == "paused" and app.active
    assert [item[3] for item in transport.sent_portions] == ["B to C", "D to A"]
    assert app.status()["deferred_message_count"] == 1
    assert app.poll_once().status == "processed"
    assert "".join(item[3] for item in transport.sent_portions[2:]) == TEXT


def test_two_deferred_sources_do_not_block_a_concurrent_independent_route():
    routes = (("conv-a", "conv-b"), ("conv-b", "conv-c"), ("conv-c", "conv-a"))
    judge = DeferredJudge(deferrals=2, routes=routes, defer_sources={"conv-a", "conv-b"})
    _, transport, app = world(judge, targets=(A, B, C), routes=routes)
    transport.append(11, role="assistant", text="A waits")
    transport.append(22, role="assistant", text="B waits")
    transport.append(33, role="assistant", text="C sends independently")
    assert app.poll_once().status == "paused" and app.active
    assert app.status()["deferred_message_count"] == 2
    assert [item[3] for item in transport.sent_portions] == ["C sends independently"]
    assert app.poll_once().status == "paused" and app.active
    assert app.status()["deferred_message_count"] == 2
    assert app.poll_once().status == "processed"
    assert app.status()["deferred_message_count"] == 0
    assert [item[3] for item in transport.sent_portions] == [
        "C sends independently", "A waits", "B waits"]
    assert app.core.count == 3
    assert [context.source_conversation_key for context in judge.contexts].count("conv-a") == 3
    assert [context.source_conversation_key for context in judge.contexts].count("conv-b") == 3
    assert [context.source_conversation_key for context in judge.contexts].count("conv-c") == 1


def test_stop_while_deferred_is_permanent_and_never_sends():
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    app.stop("owner_stop")
    assert app.poll_once().status == "stopped"
    assert app.status()["deferred_message_count"] == 0
    assert len(judge.contexts) == 1 and transport.sent_portions == []


@pytest.mark.parametrize("stop_kind,expected", [
    ("owner", "owner_stop"), ("transport", "transport_not_armed"),
])
def test_stop_during_deferred_backoff_never_rejudges_or_sends(stop_kind, expected):
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"),))
    clock, transport, app = world(judge)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    clock.advance(5)
    if stop_kind == "owner":
        app.stop("owner_stop")
    else:
        transport.stop(app.session_id, "owner_stop")
    tick = app.poll_once()
    assert tick.status == ("stopped" if stop_kind == "owner" else "paused")
    assert not app.active and app.status()["reason"] == expected
    assert app.status()["deferred_message_count"] == 0
    assert len(judge.contexts) == 1 and not transport.sent_portions


def test_session_expiry_during_deferred_backoff_never_rejudges_or_sends():
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"),))
    clock, transport, app = world(judge, ttl_seconds=20, deferred_timeout_seconds=100)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    clock.advance(19)
    assert app.active and len(judge.contexts) == 1
    clock.advance(1)
    assert app.poll_once().status == "expired" and not app.active
    assert app.status()["state"] == "EXPIRED" and app.status()["reason"] == "session_expired"
    assert app.status()["deferred_message_count"] == 0
    assert len(judge.contexts) == 1 and not transport.sent_portions


def test_uncertain_send_after_deferral_is_not_retried():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport, app = world(judge)
    register(transport, app)
    transport.fail_send = 2
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    assert app.poll_once().status == "paused" and not app.active
    assert [item[1] for item in transport.sent_portions] == [1, 2]
    assert len(transport.attempts) == 1 and app.core.uncertain
    assert app.poll_once().status == "stopped"
    assert len(transport.attempts) == 1 and len(transport.sent_portions) == 2


def test_fresh_session_after_restart_baselines_history_without_replay():
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    clock, transport, app = world(judge)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    app.stop("owner_stop")
    fresh = OwnerScopedRelay.start(transport, "fresh-session", (A, B), app.policy,
                                   owner_armed=True, clock=clock)
    assert fresh.poll_once().status == "idle"
    assert len(judge.contexts) == 1 and transport.sent_portions == []


def test_repeated_no_budget_after_deferred_keeps_progress_and_honors_attempt_cap():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"),))

    def decide(context):
        judge.contexts.append(context)
        key = judge.key(context)
        judge.calls[key] = judge.calls.get(key, 0) + 1
        if judge.calls[key] == 1:
            judge.progress[key] = 1
            return JudgmentDecision("hold", reason_code="judge_deferred")
        return JudgmentDecision("hold", reason_code="judge_no_budget")

    judge.decide = decide
    _, transport, app = world(judge, max_deferred_attempts=3)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    assert app.poll_once().status == "paused" and app.active
    assert app.status()["deferred_judgments"][0]["parts_judged"] == 1
    assert app.poll_once().detail == "judge_deferred" and not app.active
    assert app.status()["reason"] == "deferred_attempts_exhausted"
    assert len(judge.contexts) == 3 and all(context is judge.contexts[0] for context in judge.contexts)
    assert app.core.count == 1 and not transport.sent_portions


def test_initial_no_budget_without_saved_progress_is_final():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"),))

    def decide(context):
        judge.contexts.append(context)
        return JudgmentDecision("hold", reason_code="judge_no_budget")

    judge.decide = decide
    _, transport, app = world(judge)
    transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().detail == "judgment_hold" and not app.active
    assert app.status()["reason"] == "judgment_hold"
    assert len(judge.contexts) == 1 and not transport.sent_portions


@pytest.mark.parametrize("empty", [False, True])
def test_route_refused_after_deferral_is_terminal_without_rejudging(empty):
    judge = DeferredJudge(deferrals=20, routes=(("conv-a", "conv-b"),))
    _, transport, app = world(judge)
    row = transport.append(11, role="assistant", text=TEXT)
    assert app.poll_once().status == "paused" and app.active
    if empty:
        transport.pages[11]["messages"].remove(row)
    judge.route_set.remove(("conv-a", "conv-b"))
    assert app.poll_once().detail == "judge_route" and not app.active
    assert app.status()["reason"] == "judge_route"
    assert ["conv-a", "conv-b"] in app.status()["refused_judgment_routes"]
    assert len(judge.contexts) == 1 and not transport.sent_portions


def test_actual_z_transport_keeps_deferred_exact_and_sends_once():
    judge = DeferredJudge(routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")))
    policy = RelayPolicy(ttl_seconds=600, default_action="hold", max_messages=500,
                         max_per_minute=120, owner_instructions=OwnerInstructions("z-deferred", "relay"),
                         judgment_engine=judge, allow_continuations=True,
                         continuation_protocol_id="receiver-v1")
    _, _, page_a, page_b, transport, app = z_world(policy)
    assert transport.register_long_message_evidence(
        app.bindings[1], single_draft_capacity_chars=1000, continuation_verified=True)["ok"]
    page_a.seed("assistant", TEXT)
    assert app.poll_once().status == "paused" and app.active
    assert page_b.click_count == 0
    assert app.poll_once().status == "processed"
    attempt_id = next(iter(app.core.sent))
    receipt = transport.batch_status(attempt_id)
    assert receipt["known"] and receipt["complete"] and receipt["state"] == "confirmed"
    assert receipt["parts_confirmed"] == receipt["parts_total"] == page_b.click_count
    assert transport.recover_inflight(app.session_id) == []
    assert "".join(m["text"] for m in page_b.messages if m["speaker"] == "owner") == TEXT
    assert app.poll_once().status == "idle"  # Z filters its own echoes from the read seam
    duplicate = transport.send(app.bindings[1], TEXT, attempt_id=attempt_id, portion_consent=True)
    assert duplicate.state.value == "refused" and duplicate.reason == "duplicate_attempt"
    assert page_b.click_count == receipt["parts_total"] and len(judge.contexts) == 2


def test_real_c_judge_resumes_at_next_part_then_z_sends_exact_once(config, tmp_path):
    from assistant.ipc import IpcPrincipal
    from assistant.owner_judge import JudgeSettings, OwnerJudge, owner_judgment_policy
    from assistant.provider_router import CallbackAdapter, ProviderResult, ProviderRouter
    from assistant.store import Store

    row = {"enabled": True, "verified": True, "verified_at": "2026-12-22",
           "verified_source": "fixture", "plan": "free", "no_card_required": True,
           "terms_reviewed_at": "2026-12-22", "data_use_policy": "fixture policy",
           "models": {"judge-model": {"rpd": 100, "billing_unit": "requests_tokens"}}}
    config.raw["quota"]["providers"] = {"groq": row}
    prompts = []

    def generate(request):
        prompts.append(request.contents)
        nonce = re.search(r"for id ([0-9a-f]{16})\.$", request.contents).group(1)
        return ProviderResult(text=json.dumps({"id": nonce, "action": "relay",
                                               "owner_input_required": False, "ambiguous": False}),
                              model=request.model, provider=request.provider)

    store = Store(tmp_path / "judge-ledger.db")
    router = ProviderRouter(config, store, state_path=tmp_path / "quota.json",
                            adapters=[CallbackAdapter("groq", generate)])
    judge = OwnerJudge(router, JudgeSettings("groq", "judge-model", 2, 5.0))
    instructions = OwnerInstructions("c-z-deferred", "Relay routine project progress.")
    principal = IpcPrincipal(pid=1, uid=os.getuid(), gid=os.getgid())
    routes = (("conv-a", "conv-b"), ("conv-b", "conv-a"))
    policy = owner_judgment_policy(judge, instructions, principal, routes,
                                   allow_multipart=True, ttl_seconds=600,
                                   max_message_chars=10_000, allow_continuations=True,
                                   continuation_protocol_id="receiver-v1")
    _, _, page_a, page_b, transport, app = z_world(policy)
    assert transport.register_long_message_evidence(
        app.bindings[1], single_draft_capacity_chars=8000, continuation_verified=True)["ok"]
    text = "".join(f"line {index:03d}: the cart totals are checked.\n" for index in range(140))
    page_a.seed("assistant", text)
    assert app.poll_once().status == "paused" and app.active
    assert judge.last_reason == "judge_deferred" and len(prompts) == 2
    assert page_b.click_count == 0
    context = app._deferred[app.bindings[0].binding_id].context
    assert policy.judgment_engine.deferred_parts(context) == 2
    assert app.poll_once().status == "paused" and app.active
    assert judge.last_reason == "judge_no_budget" and len(prompts) == 2
    assert page_b.click_count == 0
    # Simulate the next budget window without changing the judge/provider/model
    # identity; C's saved progress must still belong to this exact message.
    judge.calls_today = lambda: 0
    assert app.poll_once().status == "processed"
    assert len(prompts) == 3 and "this is part 3" in prompts[-1]
    assert all("this is part 1" not in prompt for prompt in prompts[2:])
    assert page_b.click_count == 1
    assert [m["text"] for m in page_b.messages if m["speaker"] == "owner"] == [text]
    assert app.poll_once().status == "idle" and page_b.click_count == 1


def _c_engine(routes, *, allow_new=False):
    from assistant.owner_judge import SessionJudge

    class Inner:
        last_reason = ""

        def decide(self, context):
            return JudgmentDecision("relay")

    return SessionJudge(Inner(), routes, allow_new_routes=allow_new)


def _c_world(engine):
    return world(engine, extra=(D,))


@pytest.mark.parametrize("allow_new", [False, True])
def test_c_existing_route_is_not_mistaken_for_a_refused_new_route(allow_new):
    routes = (("conv-a", "conv-b"), ("conv-b", "conv-a"), ("conv-d", "conv-a"))
    engine = _c_engine(routes, allow_new=allow_new)
    _, transport, app = _c_world(engine)
    assert app.add_target(D, route_to="conv-a") == 2
    # C currently returns False for an already-existing route; its inventory
    # is authoritative and distinguishes that from a refused new pair.
    assert engine.add_route("conv-d", "conv-a") is False
    status = app.status()
    assert ["conv-d", "conv-a"] in status["routes"]
    assert ["conv-d", "conv-a"] in status["judgment_routes"]
    assert ["conv-d", "conv-a"] not in status["refused_judgment_routes"]
    transport.append(44, role="assistant", text="already accepted")
    assert app.poll_once().status == "processed"
    assert [item[3] for item in transport.sent_portions] == ["already accepted"]


def test_c_refused_new_route_is_visible_and_cannot_be_overridden_by_exact_rule():
    engine = _c_engine((("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport, app = _c_world(engine)
    assert app.add_target(D, route_to="conv-a") == 2
    status = app.status()
    assert ["conv-d", "conv-a"] in status["designated_routes"]
    assert ["conv-d", "conv-a"] not in status["routes"]
    assert ["conv-d", "conv-a"] in status["refused_judgment_routes"]
    assert status["route_count"] == 2 and status["designated_route_count"] == 3
    transport.append(44, role="assistant", text="refused new route")
    tick = app.poll_once()
    assert (tick.status, tick.detail) == ("paused", "judge_route")
    assert transport.sent_portions == []

    rule = OwnerDecisionRule("*", "relay", hashlib.sha256(b"refused new route").hexdigest())
    engine2 = _c_engine((("conv-a", "conv-b"), ("conv-b", "conv-a")))
    _, transport2, app2 = world(engine2, extra=(D,), owner_rules=(rule,))
    app2.add_target(D, route_to="conv-a")
    transport2.append(44, role="assistant", text="refused new route")
    assert app2.poll_once().detail == "judge_route"
    assert transport2.sent_portions == []


def test_real_c_route_inventory_matches_decision_for_existing_and_refused_pairs():
    engine = _c_engine((("conv-a", "conv-b"), ("conv-d", "conv-a")), allow_new=False)
    instructions = OwnerInstructions("c-route", "relay")
    text = "route inventory"
    context = JudgmentContext("c-route-session", "conv-d", "conv-a", "route-message",
                              hashlib.sha256(text.encode()).hexdigest(), text, instructions)
    assert engine.add_route("conv-d", "conv-a") is False
    assert ("conv-d", "conv-a") in engine.routes()
    assert engine.decide(context).action == "relay"
    _, _, app = _c_world(engine)
    app.add_target(D, route_to="conv-a")
    assert ["conv-d", "conv-a"] in app.status()["judgment_routes"]
    assert engine.add_route("conv-b", "conv-d") is False
    assert ("conv-b", "conv-d") not in engine.routes()
    refused = JudgmentContext("c-route-session", "conv-b", "conv-d", "route-message",
                              hashlib.sha256(text.encode()).hexdigest(), text, instructions)
    assert engine.decide(refused).reason_code == "judge_route"


def test_c_new_route_accepted_under_arm_time_authorization_is_displayed():
    engine = _c_engine((("conv-a", "conv-b"), ("conv-b", "conv-a")), allow_new=True)
    _, transport, app = _c_world(engine)
    assert app.add_target(D, route_to="conv-a") == 2
    assert ["conv-d", "conv-a"] in app.status()["routes"]
    assert ["conv-d", "conv-a"] in app.status()["judgment_routes"]
    transport.append(44, role="assistant", text="accepted new route")
    assert app.poll_once().status == "processed"
    assert [item[3] for item in transport.sent_portions] == ["accepted new route"]


@pytest.mark.parametrize("allow_new,expected", [(False, "refused"), (True, "accepted")])
def test_auto_added_tab_summary_agrees_with_judge_route_acceptance(allow_new, expected):
    engine = _c_engine((("conv-a", "conv-b"),), allow_new=allow_new)
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for target in (A, B, D):
        transport.add_page(target.tab_id, target.conversation_key, window_id="win")
    policy = RelayPolicy(ttl_seconds=600, default_action="hold",
                         owner_instructions=OwnerInstructions("auto-route", "relay"),
                         judgment_engine=engine, authorized_window_id="win",
                         auto_add_authorized=True, auto_route_to="conv-a")
    app = OwnerScopedRelay.start(transport, "auto-deferred", (A, B), policy,
                                 owner_armed=True, clock=clock, routes=(("conv-a", "conv-b"),))
    summary = app.sync_authorized_tabs()
    assert summary["added"] == [{"tab_id": 44, "conversation_key": "conv-d"}]
    assert {"source": "conv-d", "destination": "conv-a", "state": expected} \
        in summary["judgment_route_states"]
    assert (["conv-d", "conv-a"] in summary["refused_judgment_routes"]) is (expected == "refused")
    assert (["conv-d", "conv-a"] in app.status()["routes"]) is (expected == "accepted")


@pytest.mark.parametrize("bad", [True, 0, -1, 17, "3", 1.5])
def test_deferred_attempt_policy_rejects_hostile_bounds(bad):
    with pytest.raises(ValueError):
        RelayPolicy(60, max_deferred_attempts=bad)


@pytest.mark.parametrize("bad", [True, 0, -1, 600, 601, float("nan"), float("inf"), "10"])
def test_deferred_time_policy_rejects_hostile_bounds(bad):
    with pytest.raises(ValueError):
        RelayPolicy(60, deferred_timeout_seconds=bad)
