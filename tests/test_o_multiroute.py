"""Generalized multi-conversation coordinator routes (O lane).

Proves explicit owner routes across >=3 conversations, dynamic
owner-added participants, durable-identity revalidation, concurrent
routes in one tick, and fail-closed stop behavior — over the O fake
transport and, where the shipped Z transport is present, over the
actual ScopedTabTransport in a combined tree. Fixture-only: no real
browser control, no live sends, no owner authentication.
"""
import pytest
from test_o_orchestrator import Clock, FakeScopedTransport

from assistant.hands.core import (
    BoundedInstructionJudge,
    ConversationTarget,
    InstructionClause,
    OwnerInstructions,
    OwnerScopedRelay,
    RelayPolicy,
)

ORIGIN = "https://arena.ai"
TA = ConversationTarget(11, ORIGIN, "conv-a")
TB = ConversationTarget(22, ORIGIN, "conv-b")
TC = ConversationTarget(33, ORIGIN, "conv-c")
TD = ConversationTarget(44, ORIGIN, "conv-d")
CYCLE = (("conv-a", "conv-b"), ("conv-b", "conv-c"), ("conv-c", "conv-a"))


def world3(*, routes=CYCLE, policy=None, extra_pages=()):
    clock = Clock()
    transport = FakeScopedTransport(clock)
    transport.add_page(11, "conv-a")
    transport.add_page(22, "conv-b")
    transport.add_page(33, "conv-c")
    for tab_id, key in extra_pages:
        transport.add_page(tab_id, key)
    policy = policy or RelayPolicy(ttl_seconds=600, default_action="relay",
                                   max_messages=500, max_per_minute=120)
    app = OwnerScopedRelay.start(transport, "multi-session", (TA, TB, TC),
                                 policy, owner_armed=True, clock=clock,
                                 routes=routes)
    return clock, transport, app


def delivered(transport, tab_id):
    return [m["text"] for m in transport.pages[tab_id]["messages"]
            if m["speaker"] == "owner"]


def test_three_conversation_cycle_routes_only_along_owner_routes():
    _, transport, app = world3()
    transport.append(11, role="assistant", text="a-to-b only")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["a-to-b only"]
    assert delivered(transport, 33) == [] and delivered(transport, 11) == []

    transport.append(22, role="assistant", text="b-to-c only")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 33) == ["b-to-c only"]
    assert delivered(transport, 11) == []

    transport.append(33, role="assistant", text="c-to-a only")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == ["c-to-a only"]


def test_concurrent_routes_process_in_one_tick():
    _, transport, app = world3()
    transport.append(11, role="assistant", text="from a")
    transport.append(33, role="assistant", text="from c")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["from a"]
    assert delivered(transport, 11) == ["from c"]


def test_route_less_source_is_observed_never_relayed():
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-b", "conv-c")))
    transport.append(33, role="assistant", text="c has no outgoing route")
    tick = app.poll_once()
    assert tick.status == "processed"
    assert delivered(transport, 11) == [] and delivered(transport, 22) == []
    assert any(r["event"] == "no-route" for r in app.core.records)


def test_more_than_two_conversations_require_explicit_routes():
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (33, "conv-c")):
        transport.add_page(tab_id, key)
    policy = RelayPolicy(ttl_seconds=600, default_action="relay")
    with pytest.raises(ValueError, match="explicit routes are required"):
        OwnerScopedRelay.start(transport, "s-noroute", (TA, TB, TC), policy,
                               owner_armed=True, clock=clock)


@pytest.mark.parametrize("routes", [
    (("conv-a", "conv-z"),),                                # undesignated dest
    (("conv-z", "conv-a"),),                                # undesignated source
    (("conv-a", "conv-a"),),                                # self route
    (("conv-a", "conv-b"), ("conv-a", "conv-b")),           # duplicate pair
])
def test_invalid_routes_refused(routes):
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (33, "conv-c")):
        transport.add_page(tab_id, key)
    policy = RelayPolicy(ttl_seconds=600, default_action="relay")
    with pytest.raises(ValueError):
        OwnerScopedRelay.start(transport, "s-badroute", (TA, TB, TC), policy,
                               owner_armed=True, clock=clock, routes=routes)


def test_accessible_tab_is_not_participant_until_owner_adds_it():
    _, transport, app = world3(extra_pages=((44, "conv-d"),))
    transport.append(44, role="assistant", text="undesignated history")
    assert app.poll_once().status == "idle"
    assert len(app.bindings) == 3

    discovered = app.discover_tabs()
    assert {row["tab_id"] for row in discovered} == {11, 22, 33, 44}
    assert len(app.bindings) == 3  # discovery never designates

    index = app.add_target(TD, route_to="conv-a")
    assert index == 3 and len(app.bindings) == 4
    # History baselined, never replayed.
    assert app.poll_once().status == "idle"
    assert delivered(transport, 11) == []

    transport.append(44, role="assistant", text="d-to-a after add")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == ["d-to-a after add"]


def test_add_target_route_from_existing_source():
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-b", "conv-c")),
                               extra_pages=((44, "conv-d"),))
    app.add_target(TD, route_from="conv-c")
    transport.append(33, role="assistant", text="c now routes to d")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 44) == ["c now routes to d"]


def test_navigation_of_destination_fails_closed_zero_sends():
    _, transport, app = world3()
    transport.append(11, role="assistant", text="must not dispatch")
    transport.navigate(22)
    tick = app.poll_once()
    assert tick.status == "paused"
    assert transport.sent_portions == []
    assert delivered(transport, 22) == []


def test_tab_closure_fails_closed():
    _, transport, app = world3()
    transport.append(11, role="assistant", text="before closure check")
    transport.drop_binding(33)
    assert app.poll_once().status == "paused"
    assert app.status()["reason"] == "transport_not_armed"
    assert transport.sent_portions == []


def test_window_designated_target_requires_binding_confirmation():
    clock = Clock()
    transport = FakeScopedTransport(clock)
    transport.add_page(11, "conv-a")
    transport.add_page(22, "conv-b")
    target = ConversationTarget(11, ORIGIN, "conv-a", window_id="win-9")
    with pytest.raises(PermissionError, match="exact scoped binding"):
        OwnerScopedRelay.start(
            transport, "s-window",
            (target, TB), RelayPolicy(ttl_seconds=600, default_action="relay"),
            owner_armed=True, clock=clock)


def test_streaming_route_does_not_block_other_routes():
    _, transport, app = world3()
    transport.append(11, role="assistant", text="partial", complete=False)
    transport.append(22, role="assistant", text="b reply ready")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 33) == ["b reply ready"]
    assert delivered(transport, 22) == []

    row = transport.pages[11]["messages"][-1]
    row["complete"] = True
    row["completion_state"] = "complete"
    row["state"] = "ready"
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["partial"]


def test_stop_race_on_first_route_halts_remaining_routes():
    _, transport, app = world3()
    transport.stop_after_send = True
    transport.append(11, role="assistant", text="racy a")
    transport.append(33, role="assistant", text="c must not send")
    assert app.poll_once().status == "paused"
    assert delivered(transport, 11) == []
    assert app.core.uncertain


def test_uncertain_send_on_one_route_stops_all_without_retry():
    _, transport, app = world3()
    transport.fail_send = 1
    transport.append(22, role="assistant", text="uncertain b-to-c")
    assert app.poll_once().status == "paused"
    attempts_after = len(transport.attempts)
    assert attempts_after == 1
    assert app.poll_once().status == "stopped"
    assert len(transport.attempts) == 1


def test_restart_with_uncertain_inflight_refused():
    clock, transport, app = world3()
    transport.fail_send = 1
    transport.append(11, role="assistant", text="will be uncertain")
    assert app.poll_once().status == "paused"
    with pytest.raises(PermissionError, match="read-only reconciliation"):
        OwnerScopedRelay.start(transport, "multi-session", (TA, TB, TC),
                               RelayPolicy(ttl_seconds=600, default_action="relay"),
                               owner_armed=True, clock=clock, routes=CYCLE)


def test_loop_cap_across_routes_fails_closed():
    policy = RelayPolicy(ttl_seconds=600, default_action="relay",
                         max_messages=4, max_per_minute=120)
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-b", "conv-a")),
                               policy=policy)
    for tab_id in (11, 22, 11, 22, 11, 22):
        transport.append(tab_id, role="assistant", text=f"loop {tab_id}")
    tick = app.poll_once()
    assert tick.status == "paused"
    assert tick.detail == "loop-limit"


def test_duplicate_observation_never_resends():
    _, transport, app = world3()
    transport.append(11, role="assistant", text="exactly once")
    assert app.poll_once().status == "processed"
    app.cursors[0] = 0
    assert app.poll_once().status in {"processed", "idle"}
    assert delivered(transport, 22) == ["exactly once"]


def test_owner_draft_in_destination_is_preserved():
    _, transport, app = world3()
    transport.owner_drafts[22] = "owner is typing a private draft"
    transport.append(11, role="assistant", text="must not clobber draft")
    assert app.poll_once().status == "paused"
    assert transport.owner_drafts[22] == "owner is typing a private draft"
    assert delivered(transport, 22) == []
    assert transport.sent_portions == []


def test_remove_target_drops_routes_and_participant():
    _, transport, app = world3()
    app.remove_target("conv-c")
    assert len(app.bindings) == 2 and len(app.routes) == 1
    transport.append(22, role="assistant", text="b route dropped with c")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == []
    transport.append(11, role="assistant", text="a still routes to b")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["a still routes to b"]


def _continuation_policy():
    return RelayPolicy(ttl_seconds=600, default_action="relay",
                       max_messages=500, max_per_minute=120,
                       allow_continuations=True,
                       continuation_protocol_id="receiver-v1")


def test_long_unicode_reassembly_and_per_destination_evidence():
    _, transport, app = world3(policy=_continuation_policy())
    reg = transport.register_long_message_evidence(
        app.bindings[2], single_draft_capacity_chars=1000,
        continuation_verified=True)
    assert reg["ok"] is True
    text = "\U0001F680" * 1000 + "x" * 1500
    transport.append(22, role="assistant", text=text)
    assert app.poll_once().status == "processed"
    chunks = [item[3] for item in transport.sent_portions]
    assert [len(chunk) for chunk in chunks] == [1000, 1000, 500]
    assert "".join(chunks) == text


def test_over_capacity_without_continuation_zero_clicks_multi_route():
    _, transport, app = world3(policy=_continuation_policy())
    reg = transport.register_long_message_evidence(
        app.bindings[2], single_draft_capacity_chars=1000,
        continuation_verified=False)
    assert reg["ok"] is True
    # Evidence registered on conv-a (wrong destination) authorizes nothing.
    reg_a = transport.register_long_message_evidence(
        app.bindings[0], single_draft_capacity_chars=1000,
        continuation_verified=True)
    assert reg_a["ok"] is True
    transport.append(22, role="assistant", text="x" * 1500)
    tick = app.poll_once()
    assert (tick.status, tick.detail) == ("paused", "continuation_unverified")
    assert transport.sent_portions == [] and len(transport.attempts) == 0


def test_judgment_context_destination_follows_route():
    clauses = tuple(
        InstructionClause(key, "always", "relay")
        for key in ("conv-a", "conv-b", "conv-c"))
    ins = OwnerInstructions("multi-judge", "relay designated routes", clauses)
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (33, "conv-c")):
        transport.add_page(tab_id, key)
    policy = RelayPolicy(ttl_seconds=600, default_action="hold",
                         owner_instructions=ins,
                         judgment_engine=BoundedInstructionJudge(),
                         max_messages=500, max_per_minute=120)
    app = OwnerScopedRelay.start(transport, "judge-multi", (TA, TB, TC), policy,
                                 owner_armed=True, clock=clock, routes=CYCLE)
    transport.append(11, role="assistant", text="judge me a")
    transport.append(22, role="assistant", text="judge me b")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["judge me a"]
    assert delivered(transport, 33) == ["judge me b"]


# --- Actual Z transport combined cases (skip honestly without Z tree) ---

def _z_world3():
    try:
        from test_z_browser_link import ARENA, FakeClock, FakeHost, FakePage

        from assistant.browser_link import ScopedTabTransport
    except ModuleNotFoundError as exc:
        pytest.skip(f"Z transport not present in this checkout: {exc}")
    clock = FakeClock()
    host = FakeHost()
    pages = {}
    for tab_id, key in ((101, "conv-a"), (202, "conv-b"), (303, "conv-c")):
        pages[key] = FakePage(conversation=key)
        host.pages[tab_id] = pages[key]
    transport = ScopedTabTransport(host, clock=clock)
    targets = (ConversationTarget(101, ARENA, "conv-a"),
               ConversationTarget(202, ARENA, "conv-b"),
               ConversationTarget(303, ARENA, "conv-c"))
    policy = RelayPolicy(ttl_seconds=600, default_action="relay",
                         max_messages=500, max_per_minute=120)
    app = OwnerScopedRelay.start(transport, "o-z-multi", targets, policy,
                                 owner_armed=True, clock=clock.now, routes=CYCLE)
    return clock, host, pages, transport, app


def _z_delivered(page):
    return [m["text"] for m in page.messages if m["speaker"] == "owner"]


def test_combined_z_three_conversations_cycle_routes():
    _, _, pages, _, app = _z_world3()
    pages["conv-a"].seed("assistant", "z a-to-b")
    assert app.poll_once().status == "processed"
    assert _z_delivered(pages["conv-b"]) == ["z a-to-b"]
    pages["conv-b"].seed("assistant", "z b-to-c")
    assert app.poll_once().status == "processed"
    assert _z_delivered(pages["conv-c"]) == ["z b-to-c"]
    pages["conv-c"].seed("assistant", "z c-to-a")
    assert app.poll_once().status == "processed"
    assert _z_delivered(pages["conv-a"]) == ["z c-to-a"]


def test_combined_z_add_new_tab_mid_session():
    try:
        from test_z_browser_link import ARENA, FakePage

        from assistant.browser_link import ScopedTabTransport  # noqa: F401
    except ModuleNotFoundError as exc:
        pytest.skip(f"Z transport not present in this checkout: {exc}")
    _, host, pages, _, app = _z_world3()
    page_d = FakePage(conversation="conv-d")
    page_d.seed("assistant", "d history never replayed")
    host.pages[404] = page_d
    app.add_target(ConversationTarget(404, ARENA, "conv-d"), route_to="conv-a")
    assert app.poll_once().status == "idle"
    assert _z_delivered(pages["conv-a"]) == []
    page_d.seed("assistant", "z d-to-a")
    assert app.poll_once().status == "processed"
    assert _z_delivered(pages["conv-a"]) == ["z d-to-a"]


def test_combined_z_navigation_and_uncertain_fail_closed():
    _, _, pages, _, app = _z_world3()
    pages["conv-b"].page_instance_id = "navigated-elsewhere"
    pages["conv-a"].seed("assistant", "must not dispatch after navigation")
    assert app.poll_once().status == "paused"
    assert pages["conv-b"].click_count == 0

    _, _, pages, _, app = _z_world3()
    pages["conv-b"].drop_send = True
    pages["conv-a"].seed("assistant", "uncertain z send")
    assert app.poll_once().status == "paused"
    assert pages["conv-b"].click_count == 1
    assert app.poll_once().status == "stopped"
    assert pages["conv-b"].click_count == 1


# --- Round 8: configurable caps, owner-authorized participation, C coordination ---

def test_participant_cap_is_configurable_and_transparent():
    policy = RelayPolicy(ttl_seconds=600, default_action="relay",
                         max_messages=500, max_per_minute=120, max_participants=3)
    _, transport, app = world3(policy=policy, extra_pages=((44, "conv-d"),))
    assert app.status()["max_participants"] == 3
    with pytest.raises(ValueError, match="participant cap"):
        app.add_target(TD, route_to="conv-a")
    assert app.active  # transparent refusal, session untouched
    transport.append(11, role="assistant", text="still works")
    assert app.poll_once().status == "processed"


def test_no_fixed_participant_limit_by_default():
    clock = Clock()
    transport = FakeScopedTransport(clock)
    targets = []
    for i in range(20):
        transport.add_page(100 + i, f"conv-{i}")
        targets.append(ConversationTarget(100 + i, ORIGIN, f"conv-{i}"))
    policy = RelayPolicy(ttl_seconds=600, default_action="relay")
    app = OwnerScopedRelay.start(transport, "many", tuple(targets), policy,
                                 owner_armed=True, clock=clock,
                                 routes=(("conv-0", "conv-1"),))
    assert len(app.bindings) == 20
    assert app.status()["max_participants"] is None


def test_auto_add_policy_requires_scope_and_template():
    with pytest.raises(ValueError, match="designated window"):
        RelayPolicy(ttl_seconds=600, auto_add_authorized=True, auto_route_to="conv-a")
    with pytest.raises(ValueError, match="auto_add_authorized"):
        RelayPolicy(ttl_seconds=600, auto_route_to="conv-a")


def test_wildcard_clause_judges_added_tab():
    clauses = (InstructionClause("*", "always", "relay"),)
    ins = OwnerInstructions("wild", "relay all authorized sources", clauses)
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (33, "conv-c")):
        transport.add_page(tab_id, key)
    policy = RelayPolicy(ttl_seconds=600, default_action="hold",
                         owner_instructions=ins,
                         judgment_engine=BoundedInstructionJudge(),
                         max_messages=500, max_per_minute=120)
    app = OwnerScopedRelay.start(transport, "wild-session", (TA, TB), policy,
                                 owner_armed=True, clock=clock)
    app.add_target(TC, route_to="conv-a")
    transport.append(33, role="assistant", text="new tab judged by wildcard")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == ["new tab judged by wildcard"]


def test_wildcard_exact_hold_and_exact_precedence():
    import hashlib

    from assistant.hands.core import OwnerDecisionRule
    text = "specific text"
    digest = hashlib.sha256(text.encode()).hexdigest()
    rules = (OwnerDecisionRule("*", "hold"),
             OwnerDecisionRule("conv-c", "relay", digest))
    policy = RelayPolicy(ttl_seconds=600, default_action="relay", owner_rules=rules,
                         max_messages=500, max_per_minute=120)
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-b", "conv-c"),
                                       ("conv-c", "conv-a")), policy=policy)
    transport.append(33, role="assistant", text="other text")
    tick = app.poll_once()
    assert (tick.status, tick.detail) == ("paused", "owner_rule_hold")

    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-b", "conv-c"),
                                       ("conv-c", "conv-a")), policy=policy)
    transport.append(33, role="assistant", text=text)
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == [text]


class _RouteRecordingJudge:
    def __init__(self, *, fail_routes=False):
        self.routes_seen = []
        self.contexts = []
        self.fail_routes = fail_routes

    def add_route(self, source_key, destination_key):
        if self.fail_routes:
            raise RuntimeError("nope")
        self.routes_seen.append((source_key, destination_key))

    def decide(self, context):
        from assistant.hands.core import JudgmentDecision
        self.contexts.append(context)
        return JudgmentDecision("relay")


def _judge_world(engine):
    clauses = (InstructionClause("conv-a", "always", "relay"),
               InstructionClause("conv-b", "always", "relay"),
               InstructionClause("conv-c", "always", "relay"))
    ins = OwnerInstructions("route-notify", "relay designated", clauses)
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (33, "conv-c"), (44, "conv-d")):
        transport.add_page(tab_id, key)
    policy = RelayPolicy(ttl_seconds=600, default_action="hold",
                         owner_instructions=ins, judgment_engine=engine,
                         max_messages=500, max_per_minute=120,
                         allow_continuations=True,
                         continuation_protocol_id="receiver-v1")
    app = OwnerScopedRelay.start(transport, "notify-session", (TA, TB, TC), policy,
                                 owner_armed=True, clock=clock, routes=CYCLE)
    return transport, app


def test_engine_add_route_notified_for_authorized_new_tab():
    engine = _RouteRecordingJudge()
    transport, app = _judge_world(engine)
    app.add_target(TD, route_to="conv-a")
    assert engine.routes_seen == [("conv-d", "conv-a")]
    transport.append(44, role="assistant", text="judged after wiring")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == ["judged after wiring"]


def test_engine_route_refusal_stops_fail_closed():
    engine = _RouteRecordingJudge(fail_routes=True)
    _, app = _judge_world(engine)
    with pytest.raises(PermissionError, match="refused an authorized route"):
        app.add_target(TD, route_to="conv-a")
    assert app.poll_once().status == "stopped"


class _FixedRouteJudge:
    """Mimics C SessionJudge fixed route set (no add_route capability)."""
    def __init__(self, routes):
        self.routes = set(routes)

    def decide(self, context):
        from assistant.hands.core import JudgmentDecision
        if (context.source_conversation_key,
                context.other_conversation_key) not in self.routes:
            return JudgmentDecision("hold", reason_code="judge_route")
        return JudgmentDecision("relay")


def test_fixed_route_engine_holds_new_pair_until_coordinated():
    clauses = (InstructionClause("*", "always", "relay"),)
    ins = OwnerInstructions("fixed-route", "relay", clauses)
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (44, "conv-d")):
        transport.add_page(tab_id, key)
    engine = _FixedRouteJudge({("conv-a", "conv-b"), ("conv-b", "conv-a")})
    policy = RelayPolicy(ttl_seconds=600, default_action="hold",
                         owner_instructions=ins, judgment_engine=engine,
                         max_messages=500, max_per_minute=120)
    app = OwnerScopedRelay.start(transport, "fixed-session", (TA, TB), policy,
                                 owner_armed=True, clock=clock)
    app.add_target(TD, route_to="conv-a")
    transport.append(44, role="assistant", text="unlisted pair holds")
    tick = app.poll_once()
    assert tick.status == "paused"
    assert delivered(transport, 11) == []


def test_sync_authorized_tabs_only_designated_window():
    clock = Clock()
    transport = FakeScopedTransport(clock)
    transport.add_page(11, "conv-a", window_id="win-1")
    transport.add_page(22, "conv-b", window_id="win-1")
    transport.add_page(33, "conv-c", window_id="win-1")
    transport.add_page(44, "conv-d", window_id="win-2")
    transport.add_page(55, "conv-e")  # window unknown
    transport.append(33, role="assistant", text="c history not replayed")
    policy = RelayPolicy(ttl_seconds=600, default_action="relay",
                         max_messages=500, max_per_minute=120,
                         authorized_window_id="win-1", auto_add_authorized=True,
                         auto_route_to="conv-a", auto_route_from="conv-b")
    app = OwnerScopedRelay.start(transport, "sync-session", (TA, TB), policy,
                                 owner_armed=True, clock=clock,
                                 routes=(("conv-a", "conv-b"),))
    summary = app.sync_authorized_tabs()
    assert summary["added"] == [{"tab_id": 33, "conversation_key": "conv-c"}]
    reasons = {row["tab_id"]: row["reason"] for row in summary["skipped"]}
    assert reasons[44] == "outside_designated_window"
    assert reasons[55] == "window_identity_unavailable"
    assert {b.conversation_key for b in app.bindings} == {"conv-a", "conv-b", "conv-c"}
    assert app.routes == {0: 1, 1: 2, 2: 0}

    assert app.poll_once().status == "idle"  # c history baselined, not replayed
    transport.append(33, role="assistant", text="c joined without per-tab approval")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == ["c joined without per-tab approval"]
    transport.append(44, role="assistant", text="unrelated window tab")
    app.poll_once()
    assert delivered(transport, 11) == ["c joined without per-tab approval"]


def test_sync_without_arm_authorization_refused():
    _, _, app = world3()
    with pytest.raises(PermissionError, match="auto-add authorization"):
        app.sync_authorized_tabs()


def test_long_text_reaches_judge_intact_never_truncated():
    engine = _RouteRecordingJudge()
    transport, app = _judge_world(engine)
    text = "build " + "x" * 10000
    reg = transport.register_long_message_evidence(
        app.bindings[1], continuation_verified=True)
    assert reg["ok"] is True
    transport.append(11, role="assistant", text=text)
    assert app.poll_once().status == "processed"
    assert engine.contexts[-1].text == text
    assert "".join(delivered(transport, 22)) == text  # exact portion reassembly


def test_status_reports_participants_routes_and_cap():
    _, _, app = world3()
    status = app.status()
    assert status["participants"] == ["conv-a", "conv-b", "conv-c"]
    assert status["routes"] == [["conv-a", "conv-b"], ["conv-b", "conv-c"],
                                ["conv-c", "conv-a"]]
    assert status["binding_count"] == 3 and status["route_count"] == 3


def test_combined_z_discovery_unavailable_over_fallback_host():
    _, _, _, _, app = _z_world3()
    with pytest.raises(PermissionError):
        app.discover_tabs()


def test_combined_c_sessionjudge_interop_and_route_wiring():
    """Actual C SessionJudge (PR #239 head) as the O judgment engine.

    Without an add_route capability the fixed route set holds new
    pairs fail-closed; once the engine accepts authorized routes via
    add_route (the coordinated C capability), O's notification wires
    new tabs without any re-arm or per-tab approval.
    """
    try:
        from assistant.owner_judge import SessionJudge
    except Exception:
        pytest.skip("C owner_judge not present in this tree")

    from assistant.hands.core import JudgmentDecision

    class _Inner:
        last_reason = ""
        def decide(self, context):
            return JudgmentDecision("relay")

    clauses = (InstructionClause("*", "always", "relay"),)
    ins = OwnerInstructions("c-interop", "relay", clauses)
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (44, "conv-d")):
        transport.add_page(tab_id, key)
    engine = SessionJudge(_Inner(), (("conv-a", "conv-b"), ("conv-b", "conv-a")))
    policy = RelayPolicy(ttl_seconds=600, default_action="hold",
                         owner_instructions=ins, judgment_engine=engine,
                         max_messages=500, max_per_minute=120)
    app = OwnerScopedRelay.start(transport, "c-interop-session", (TA, TB), policy,
                                 owner_armed=True, clock=clock)
    with pytest.raises(PermissionError, match="refused"):
        app.add_target(TD, route_to="conv-a")
    transport.append(44, role="assistant", text="held by fixed C routes")
    assert app.poll_once().status == "stopped"
    assert app.status()["judgment_routes"][-1]["state"] == "refused"
    assert delivered(transport, 11) == []

    # Coordinated capability: engine accepts arm-authorized routes.
    def _add_route(source_key, destination_key):
        engine._routes = engine._routes + ((source_key, destination_key),)
    engine.add_route = _add_route

    clock2 = Clock()
    transport2 = FakeScopedTransport(clock2)
    for tab_id, key in ((11, "conv-a"), (22, "conv-b"), (44, "conv-d")):
        transport2.add_page(tab_id, key)
    engine2 = SessionJudge(_Inner(), (("conv-a", "conv-b"), ("conv-b", "conv-a")))
    engine2.add_route = lambda s, d: setattr(
        engine2, "_routes", engine2._routes + ((s, d),))
    policy2 = RelayPolicy(ttl_seconds=600, default_action="hold",
                          owner_instructions=ins, judgment_engine=engine2,
                          max_messages=500, max_per_minute=120)
    app2 = OwnerScopedRelay.start(transport2, "c-interop-2", (TA, TB), policy2,
                                  owner_armed=True, clock=clock2)
    app2.add_target(TD, route_to="conv-a")
    transport2.append(44, role="assistant", text="wired through add_route")
    assert app2.poll_once().status == "processed"
    assert delivered(transport2, 11) == ["wired through add_route"]


def test_false_route_result_is_accepted_only_if_inventory_proves_existing():
    class ExistingRouteJudge(_RouteRecordingJudge):
        def routes(self):
            return (("conv-d", "conv-a"),)

        def add_route(self, source_key, destination_key):
            return False  # already there, not a refusal

    transport, app = _judge_world(ExistingRouteJudge())
    app.add_target(TD, route_to="conv-a")
    route = next(r for r in app.status()["judgment_routes"] if r["source"] == "conv-d")
    assert route["state"] == "accepted"
    transport.append(44, text="new tab reports progress")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == ["new tab reports progress"]


def test_false_route_result_without_inventory_stops_instead_of_claiming_success():
    class RefusingJudge(_RouteRecordingJudge):
        def add_route(self, source_key, destination_key):
            return False

    transport, app = _judge_world(RefusingJudge())
    with pytest.raises(PermissionError, match="refused"):
        app.add_target(TD, route_to="conv-a")
    assert app.status()["state"] == "STOPPED"
    route = next(r for r in app.status()["judgment_routes"] if r["source"] == "conv-d")
    assert route["state"] == "unverified"
    assert delivered(transport, 11) == []


def test_explicit_fanout_routes_deliver_once_to_each_designated_destination():
    routes = (("conv-a", "conv-b"), ("conv-a", "conv-c"))
    _, transport, app = world3(routes=routes)
    transport.append(11, text="Build update for both")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["Build update for both"]
    assert delivered(transport, 33) == ["Build update for both"]
    assert app.core.count == 1 and len(app.core.sent) == 2
    assert app.status()["route_count"] == 2
    app.poll_once()
    assert delivered(transport, 22) == ["Build update for both"]
    assert delivered(transport, 33) == ["Build update for both"]


def test_fanout_deferred_second_route_resumes_without_resending_first():
    from assistant.hands.core import JudgmentDecision

    class Judge:
        def __init__(self):
            self.contexts = []
            self.deferred = False

        def decide(self, context):
            self.contexts.append(context)
            if context.other_conversation_key == "conv-c" and not self.deferred:
                self.deferred = True
                return JudgmentDecision("hold", reason_code="judge_deferred")
            return JudgmentDecision("relay")

        def deferred_parts(self, context):
            return 1

    engine = Judge()
    instructions = OwnerInstructions("fanout", "relay progress", ())
    policy = RelayPolicy(ttl_seconds=600, owner_instructions=instructions, judgment_engine=engine)
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")),
                               policy=policy)
    transport.append(11, text="Build update")
    assert app.poll_once().detail == "judge_deferred"
    assert delivered(transport, 22) == ["Build update"]
    assert delivered(transport, 33) == []
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["Build update"]
    assert delivered(transport, 33) == ["Build update"]
    assert [ctx.other_conversation_key for ctx in engine.contexts] == ["conv-b", "conv-c", "conv-c"]
    assert app.core.count == 1 and len(app.core.sent) == 2


def test_fanout_source_edit_after_first_send_stops_remaining_destinations():
    routes = (("conv-a", "conv-b"), ("conv-a", "conv-c"))
    _, transport, app = world3(routes=routes)
    row = transport.append(11, text="Original build update")
    send = transport.send

    def mutate_after_send(*args, **kwargs):
        result = send(*args, **kwargs)
        row["text"] = "Changed after first delivery"
        return result

    transport.send = mutate_after_send
    tick = app.poll_once()
    assert (tick.status, tick.detail) == ("paused", "fanout_message_changed")
    assert delivered(transport, 22) == ["Original build update"]
    assert delivered(transport, 33) == []
    assert not app.active


def test_added_target_may_receive_from_a_source_with_an_existing_route():
    _, transport, app = world3(extra_pages=((44, "conv-d"),))
    app.add_target(TD, route_from="conv-a")
    transport.append(11, text="Build update to b and d")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["Build update to b and d"]
    assert delivered(transport, 44) == ["Build update to b and d"]


def test_auto_join_adds_a_route_from_an_already_routed_source():
    clock = Clock()
    transport = FakeScopedTransport(clock)
    for tab, key in ((11, "conv-a"), (22, "conv-b"), (33, "conv-c")):
        transport.add_page(tab, key, window_id="win-1")
    policy = RelayPolicy(ttl_seconds=600, default_action="relay",
                         authorized_window_id="win-1", auto_add_authorized=True,
                         auto_route_to="conv-a", auto_route_from="conv-a")
    app = OwnerScopedRelay.start(transport, "auto-fanout", (TA, TB), policy,
                                 owner_armed=True, clock=clock)
    assert app.sync_authorized_tabs()["added"] == [{"tab_id": 33, "conversation_key": "conv-c"}]
    transport.append(11, text="shared progress")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 22) == ["shared progress"]
    assert delivered(transport, 33) == ["shared progress"]


def test_deferred_fanout_route_change_stops_without_late_delivery():
    from assistant.hands.core import JudgmentDecision

    class Judge:
        def decide(self, context):
            if context.other_conversation_key == "conv-c":
                return JudgmentDecision("hold", reason_code="judge_deferred")
            return JudgmentDecision("relay")

        def deferred_parts(self, context):
            return 1

    policy = RelayPolicy(ttl_seconds=600, owner_instructions=OwnerInstructions("job", "relay", ()),
                         judgment_engine=Judge())
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")),
                               policy=policy, extra_pages=((44, "conv-d"),))
    transport.append(11, text="progress")
    assert app.poll_once().detail == "judge_deferred"
    assert app.cursors[0] == 0
    with pytest.raises(PermissionError, match="deferred"):
        app.add_target(TD, route_from="conv-a")
    assert not app.active
    assert delivered(transport, 22) == ["progress"]
    assert delivered(transport, 33) == delivered(transport, 44) == []


def test_fanout_uncertain_second_send_never_retries_or_advances_source():
    _, transport, app = world3(routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")))
    send = transport.send

    def send_with_lost_ack(binding, *args, **kwargs):
        transport.fail_send = 1 if binding.tab_id == 33 else None
        return send(binding, *args, **kwargs)

    transport.send = send_with_lost_ack
    transport.append(11, text="progress")
    tick = app.poll_once()
    assert (tick.status, tick.detail) == ("paused", "send_not_confirmed")
    assert app.cursors[0] == 0 and not app.active
    assert delivered(transport, 22) == ["progress"]
    assert delivered(transport, 33) == ["progress"]  # click happened, ACK was lost
    app.poll_once()
    assert delivered(transport, 22) == ["progress"]
    assert delivered(transport, 33) == ["progress"]


def test_removing_only_routed_target_never_invents_two_tab_mutual_routes():
    _, transport, app = world3(routes=(("conv-a", "conv-c"),))
    app.remove_target("conv-c")
    assert app.status()["route_count"] == 0
    transport.append(11, text="must not reach b")
    transport.append(22, text="must not reach a")
    assert app.poll_once().status == "processed"
    assert delivered(transport, 11) == delivered(transport, 22) == []
