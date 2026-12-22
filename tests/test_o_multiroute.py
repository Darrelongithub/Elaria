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
    (("conv-a", "conv-b"), ("conv-a", "conv-c")),           # duplicate source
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
