"""Combined O-coordinator + Z-transport capacity enforcement (Z-owned).

Drives the ACTUAL OwnerScopedRelay (O) over the ACTUAL
ScopedTabTransport (Z) with the shared fake pages, at the exact
coordinated evidence contract. Skips cleanly in trees without the
O coordinator (standalone Z branch); runs for real in the combined
tree at both PR heads.

Invariant under test (both O decision behaviors): a destination's
verified draft capacity is enforced before every dispatch — even
below 2000 chars. Over-capacity text is never dispatched over the
limit and never truncated: it either pauses with zero clicks, or
(arriving at verified continuation + owner consent) lands as
ordered portions each within capacity whose concatenation is the
exact original text.
"""

import pytest

try:
    from assistant.browser_link import ScopedTabTransport
    from assistant.hands.core import (
        ConversationTarget,
        OwnerScopedRelay,
        RelayPolicy,
    )
    from test_z_browser_link import ARENA, FakeClock, FakeHost, FakePage

    _HAVE_INTERFACE = callable(
        getattr(ScopedTabTransport, "long_message_evidence", None)
    ) and callable(getattr(ScopedTabTransport, "register_long_message_evidence", None))
except Exception:  # noqa: BLE001 - presence probe for standalone trees
    _HAVE_INTERFACE = False


def _long_policy():
    return RelayPolicy(
        ttl_seconds=600,
        max_message_chars=10_000,
        default_action="relay",
        allow_continuations=True,
        continuation_protocol_id="receiver-ordered-parts-v1",
    )


def _world(policy=None):
    if not _HAVE_INTERFACE:
        pytest.skip("O coordinator / Z evidence interface not in this tree")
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
    app = OwnerScopedRelay.start(
        transport,
        "o-z-capacity",
        targets,
        policy or _long_policy(),
        owner_armed=True,
        clock=clock.now,
    )
    return clock, host, page_a, page_b, transport, app


def _owner_texts(page):
    return [m["text"] for m in page.messages if m.get("speaker") == "owner"]


def _decision_queries_evidence(app):
    # Capability probe: O >= 85490e8 decides from validated evidence
    # at every size (4-tuple decision); older coordinators return a
    # 2-tuple and short-circuit <=2000 (transport enforcement then
    # pauses fail-safe instead of portioning). Strict processed
    # assertions below require the querying decision.
    try:
        return len(app._long_evidence_decision(1, 1500)) == 4
    except Exception:  # noqa: BLE001 - probe only
        return False


def _register(transport, binding, **kw):
    reg = transport.register_long_message_evidence(binding, **kw)
    assert reg["ok"] is True, reg


def test_combined_capacity_fit_one_click_exact():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(transport, app.bindings[1], single_draft_capacity_chars=1000)
    text = "a" * 1000
    page_a.seed("assistant", text)
    tick = app.poll_once()
    assert tick.status == "processed", tick
    assert page_b.click_count == 1
    assert _owner_texts(page_b) == [text]


def test_combined_over_known_capacity_no_continuation_zero_clicks():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(transport, app.bindings[1], single_draft_capacity_chars=1000)
    page_a.seed("assistant", "b" * 1500)
    tick = app.poll_once()
    assert tick.status == "paused", tick
    assert page_b.click_count == 0
    assert _owner_texts(page_b) == []  # never truncated, never partial


def test_combined_over_known_capacity_verified_never_exceeds_limit():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(
        transport,
        app.bindings[1],
        single_draft_capacity_chars=1000,
        continuation_verified=True,
    )
    text = "c" * 1500
    page_a.seed("assistant", text)
    tick = app.poll_once()
    chunks = _owner_texts(page_b)
    # Safety invariant at every coordinated head: no dispatch ever
    # exceeds the verified 1000-char draft capacity, and anything
    # dispatched reassembles EXACTLY. (Whether the coordinator
    # portions or pauses depends on its <=2000 decision path; the
    # transport enforcement makes both safe.)
    assert all(len(c) <= 1000 for c in chunks)
    if tick.status == "processed":
        assert "".join(chunks) == text
        assert page_b.click_count == len(chunks) >= 2
    else:
        assert tick.status == "paused"
        assert page_b.click_count == 0
        assert chunks == []


def test_combined_evidence_on_wrong_binding_blocked():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(
        transport,
        app.bindings[0],  # source binding — must not authorize destination
        single_draft_capacity_chars=1000,
        continuation_verified=True,
    )
    # >2000 chars: destination has NO evidence (default 2000 cap,
    # continuation unverified) — source-side evidence must not help.
    page_a.seed("assistant", "d" * 3000)
    tick = app.poll_once()
    assert tick.status == "paused", tick
    assert page_b.click_count == 0
    assert _owner_texts(page_b) == []


def test_combined_astral_unicode_capacity_boundaries():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(transport, app.bindings[1], single_draft_capacity_chars=1000)
    text = "🚀" * 1000
    page_a.seed("assistant", text)
    tick = app.poll_once()
    assert tick.status == "processed", tick
    assert _owner_texts(page_b) == [text]

    _c2, _h2, page_a2, page_b2, transport2, app2 = _world()
    _register(transport2, app2.bindings[1], single_draft_capacity_chars=1000)
    page_a2.seed("assistant", "🚀" * 1500)
    tick2 = app2.poll_once()
    assert tick2.status == "paused", tick2
    assert page_b2.click_count == 0
    assert _owner_texts(page_b2) == []


def test_combined_stop_before_send_zero_clicks():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(
        transport,
        app.bindings[1],
        single_draft_capacity_chars=1000,
        continuation_verified=True,
    )
    page_a.seed("assistant", "e" * 900)
    transport.stop("o-z-capacity", "owner_stop")
    tick = app.poll_once()
    assert tick.status != "processed", tick
    assert page_b.click_count == 0
    assert _owner_texts(page_b) == []


def test_combined_stale_destination_page_zero_clicks():
    _c, _h, page_a, page_b, transport, app = _world()
    page_a.seed("assistant", "f" * 300)
    page_b.page_instance_id = "navigated-away"
    tick = app.poll_once()
    assert tick.status != "processed", tick
    assert page_b.click_count == 0


def test_combined_uncertain_send_one_click_never_retried():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(transport, app.bindings[1], single_draft_capacity_chars=1000)
    page_a.seed("assistant", "g" * 1000)
    page_b.drop_send = True  # click lands, readback never shows it
    tick = app.poll_once()
    assert tick.status == "paused", tick
    assert page_b.click_count == 1  # exactly one dispatch attempt
    app.poll_once()
    assert page_b.click_count == 1  # uncertain sends are never retried


def test_combined_reviewer_multiline_case_receipt_matches_plan():
    # Exact reviewer case: capacity 1000, verified continuation,
    # 2000-char multiline text. Coordinator receipt expects
    # ceil(2000/1000)==2; the shared deterministic plan is 2 pieces.
    _c, _h, page_a, page_b, transport, app = _world()
    _register(
        transport,
        app.bindings[1],
        single_draft_capacity_chars=1000,
        continuation_verified=True,
    )
    text = ("x" * 600 + "\n") * 3 + "y" * 197
    assert len(text) == 2000
    page_a.seed("assistant", text)
    tick = app.poll_once()
    if _decision_queries_evidence(app):
        assert tick.status == "processed", tick
        assert _owner_texts(page_b) == [text[:1000], text[1000:]]
        assert page_b.click_count == 2
    else:
        # Older coordinator: fail-safe pause, nothing dispatched.
        assert tick.status == "paused", tick
        assert page_b.click_count == 0
        assert _owner_texts(page_b) == []


def test_combined_frequent_newlines_many_parts_exact():
    _c, _h, page_a, page_b, transport, app = _world()
    _register(
        transport,
        app.bindings[1],
        single_draft_capacity_chars=1000,
        continuation_verified=True,
    )
    text = "ab\n" * 1000  # >2000: processed via query path (new
    # coordinators) or enforcement path (older) — either way the
    # deterministic plan receipt must match exactly.
    page_a.seed("assistant", text)
    tick = app.poll_once()
    assert tick.status == "processed", tick
    chunks = _owner_texts(page_b)
    assert len(chunks) == 3
    assert all(len(c) == 1000 for c in chunks)
    assert "".join(chunks) == text


def test_combined_capacity_one_and_reverse_direction():
    _c, _h, page_a, page_b, transport, app = _world()
    # Destination A (bindings[0]) capacity 1, verified; relay B->A.
    _register(
        transport,
        app.bindings[0],
        single_draft_capacity_chars=1,
        continuation_verified=True,
    )
    page_b.seed("assistant", "ab")
    tick = app.poll_once()
    if _decision_queries_evidence(app):
        assert tick.status == "processed", tick
        assert _owner_texts(page_a) == ["a", "b"]
        assert page_a.click_count == 2
    else:
        assert tick.status == "paused", tick
        assert page_a.click_count == 0
        assert _owner_texts(page_a) == []
