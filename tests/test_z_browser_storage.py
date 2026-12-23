"""Durable browser-relay metadata and restart tests; no real browser."""
import os
import threading

import pytest
from test_z_browser_mcp import FakeBrowserMcpServer, FakeClock, FakeMcpPage, designate

from assistant.browser_link import BrowserMcpHost, HostError, ScopedTabTransport, SendState
from assistant.browser_link.storage import DispatchGuardBusy, SQLiteSessionStorage


def test_sqlite_storage_is_private_atomic_and_persistent(tmp_path):
    path = tmp_path / "state.sqlite"
    storage = SQLiteSessionStorage(path)
    assert os.stat(path).st_mode & 0o777 == 0o600
    storage.set("state", {"count": 1})
    with pytest.raises(RuntimeError), storage.transaction():
        storage.set("state", {"count": 2})
        raise RuntimeError("rollback")
    assert SQLiteSessionStorage(path).get("state") == {"count": 1}


def test_sqlite_refuses_symlink_and_public_file(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("leave alone")
    link = tmp_path / "link"
    link.symlink_to(outside)
    with pytest.raises(OSError):
        SQLiteSessionStorage(link)
    assert outside.read_text() == "leave alone"
    outside.chmod(0o644)
    with pytest.raises(PermissionError):
        SQLiteSessionStorage(outside)


def test_durable_receipt_and_provisional_recovery(tmp_path):
    path = tmp_path / "state.sqlite"
    server = FakeBrowserMcpServer()
    page = FakeMcpPage()
    storage = SQLiteSessionStorage(path)
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    binding = designate(transport, server.add_tab(page))
    secret_text = "unique text not in relay storage"
    out = transport.send(binding, secret_text, attempt_id="durable")
    assert out.state is SendState.CONFIRMED
    assert secret_text not in str(storage.get("state"))
    fresh = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    assert fresh.batch_status("durable")["complete"]
    state = storage.get("state")
    # Simulate death after the provisional receipt write, before final commit.
    entry = state["ledger"]["durable"]
    entry["receipt_pending"] = True
    state["batches"]["durable"]["state"] = "active"
    storage.set("state", state)
    restarted = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                                   storage=SQLiteSessionStorage(path))
    assert restarted._load()["ledger"]["durable"]["state"] == "uncertain"
    assert restarted.recover_inflight("s1") == ["durable"]
    recovered = restarted._load()
    assert recovered["ledger"]["durable"]["state"] == "uncertain"
    assert recovered["batches"]["durable"]["state"] == "uncertain"
    assert not restarted.batch_status("durable")["complete"]
    assert page.clicks == 1


def test_two_storage_instances_merge_concurrent_snapshots_without_loss(tmp_path):
    path = tmp_path / "state.sqlite"
    host = BrowserMcpHost(FakeBrowserMcpServer())
    a = ScopedTabTransport(host, clock=FakeClock(), storage=SQLiteSessionStorage(path))
    b = ScopedTabTransport(host, clock=FakeClock(), storage=SQLiteSessionStorage(path))
    snap_a, snap_b = a._load(), b._load()
    snap_a["stopped"]["a"] = "owner_stop"
    snap_b["stopped"]["b"] = "owner_stop"
    barrier = threading.Barrier(2)
    errors = []

    def save(transport, snap):
        try:
            barrier.wait(timeout=5)
            transport._save(snap)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=save, args=(a, snap_a)),
               threading.Thread(target=save, args=(b, snap_b))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert not errors and not any(thread.is_alive() for thread in threads)
    assert a._load()["stopped"] == {"a": "owner_stop", "b": "owner_stop"}


def test_coordinator_judgment_mcp_and_durable_portions_work_together(tmp_path):
    from assistant.hands.core import (
        ConversationTarget,
        JudgmentDecision,
        OwnerInstructions,
        OwnerScopedRelay,
        RelayPolicy,
    )

    class DeferredOnce:
        def __init__(self):
            self.calls = 0

        def decide(self, context):
            self.calls += 1
            return (JudgmentDecision("hold", reason_code="judge_deferred") if self.calls == 1
                    else JudgmentDecision("relay", reason_code="judge_relay"))

        def deferred_parts(self, context):
            return 1

    server = FakeBrowserMcpServer()
    a = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a")
    b = FakeMcpPage(path="/chat/conv-b", conversation_key="conv-b")
    aid, bid = server.add_tab(a), server.add_tab(b)
    clock = FakeClock()
    storage = SQLiteSessionStorage(tmp_path / "combined.sqlite")
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=clock, storage=storage)
    engine = DeferredOnce()
    policy = RelayPolicy(ttl_seconds=600, owner_instructions=OwnerInstructions("test", "relay progress", ()),
                         judgment_engine=engine, allow_continuations=True,
                         continuation_protocol_id="fixture-continuation")
    app = OwnerScopedRelay.start(
        transport, "combined", (ConversationTarget(aid, a.origin, "conv-a"),
                                ConversationTarget(bid, b.origin, "conv-b")),
        policy, owner_armed=True, clock=clock.now)
    assert transport.register_long_message_evidence(
        app.bindings[1], single_draft_capacity_chars=1000, continuation_verified=True)["ok"]
    text = "Progress line. " * 170
    a.seed("assistant", text)
    assert app.poll_once().detail == "judge_deferred"
    assert not b.rows and app.core.count == 1
    assert app.poll_once().status == "processed"
    assert "".join(row["text"] for row in b.rows) == text
    assert b.clicks == 3 and app.core.count == 1 and engine.calls == 2
    [batch] = list(storage.get("state")["batches"].values())
    assert batch["state"] == "confirmed" and batch["parts_confirmed"] == 3
    assert text not in str(storage.get("state"))


def test_batch_cannot_confirm_when_its_receipt_is_provisional(tmp_path):
    path = tmp_path / "state.sqlite"
    server = FakeBrowserMcpServer()
    page = FakeMcpPage()
    storage = SQLiteSessionStorage(path)
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    binding = designate(transport, server.add_tab(page))
    assert transport.send(binding, "hello", attempt_id="contradictory").state is SendState.CONFIRMED
    raw = storage.get("state")
    raw["ledger"]["contradictory"]["receipt_pending"] = True
    storage.set("state", raw)
    restarted = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                                   storage=SQLiteSessionStorage(path))
    assert restarted.batch_status("contradictory")["complete"] is False
    assert restarted.reconcile(binding, "contradictory").state is SendState.UNCERTAIN
    assert page.clicks == 1


def test_abrupt_process_exit_preserves_provisional_uncertainty(tmp_path):
    import json
    import subprocess
    import sys

    from test_z_browser_mcp import _race_batch, _race_ledger

    path = tmp_path / "abrupt.sqlite"
    ledger = _race_ledger("abrupt", "confirmed")
    ledger["receipt_pending"] = True
    batch = _race_batch("abrupt", "active")
    raw = {"ledger": {"abrupt": ledger}, "batches": {"abrupt": batch}}
    code = (
        "import json, os, sys; from assistant.browser_link.storage import SQLiteSessionStorage; "
        "s=SQLiteSessionStorage(sys.argv[1]); s.set('state', json.loads(sys.argv[2])); os._exit(73)"
    )
    result = subprocess.run([sys.executable, "-c", code, str(path), json.dumps(raw)],
                            check=False, timeout=10)
    assert result.returncode == 73
    reopened = SQLiteSessionStorage(path)
    assert reopened.get("state")["ledger"]["abrupt"]["receipt_pending"] is True
    transport = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()),
                                   clock=FakeClock(), storage=reopened)
    assert transport._load()["ledger"]["abrupt"]["state"] == "uncertain"
    assert transport.recover_inflight("s1") == ["abrupt"]
    assert transport.batch_status("abrupt")["state"] == "uncertain"


def test_durable_guard_prevents_two_transports_sending_or_recovering_concurrently(tmp_path):
    from assistant.browser_link import HostError

    path = tmp_path / 'shared.sqlite'
    server = FakeBrowserMcpServer()
    page = FakeMcpPage()
    first = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    binding = designate(first, server.add_tab(page))
    second = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                                storage=SQLiteSessionStorage(path))
    staged, resume = threading.Event(), threading.Event()
    result, errors = [], []

    def on_stage():
        staged.set()
        assert resume.wait(5)

    page.on_stage = on_stage

    def send():
        try:
            result.append(first.send(binding, 'first text', attempt_id='first'))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    assert staged.wait(5)
    try:
        rival = second.send(binding, 'different text', attempt_id='second')
        assert (rival.state, rival.reason) == (SendState.REFUSED, 'send_in_progress')
        with pytest.raises(HostError, match='send_in_progress'):
            second.recover_inflight(binding.session_id)
        assert second.reconcile(binding, 'first').reason == 'send_in_progress'
        assert page.clicks == 0
    finally:
        resume.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert result[0].state is SendState.CONFIRMED and page.clicks == 1
    assert second.send(binding, 'first text', attempt_id='first').reason == 'duplicate_attempt'
    assert page.clicks == 1


def test_durable_guard_is_exclusive_across_processes_and_released_after_death(tmp_path):
    import subprocess
    import sys

    from assistant.browser_link.storage import DispatchGuardBusy

    path = tmp_path / 'shared.sqlite'
    storage = SQLiteSessionStorage(path)
    program = (
        'import sys; from assistant.browser_link.storage import SQLiteSessionStorage; '
        's=SQLiteSessionStorage(sys.argv[1]); '
        'g=s.dispatch_guard(); g.__enter__(); print("locked",flush=True); '
        'sys.stdin.readline()'
    )
    child = subprocess.Popen([sys.executable, '-c', program, str(path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'locked'
        with pytest.raises(DispatchGuardBusy):
            with storage.dispatch_guard():
                pass
        child.kill()
        child.wait(timeout=5)
        with storage.dispatch_guard():
            pass
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.stdin.close()
        child.stdout.close()


def test_durable_guard_rejects_symlink_without_touching_target(tmp_path):
    path = tmp_path / 'shared.sqlite'
    storage = SQLiteSessionStorage(path)
    victim = tmp_path / 'victim'
    victim.write_text('unchanged')
    lock = path.with_name(path.name + '.dispatch.lock')
    lock.symlink_to(victim)
    with pytest.raises(OSError):
        with storage.dispatch_guard():
            pass
    assert victim.read_text() == 'unchanged'


def test_durable_storage_refuses_nonprivate_directory(tmp_path):
    directory = tmp_path / 'public'
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    with pytest.raises(PermissionError, match='directory'):
        SQLiteSessionStorage(directory / 'state.sqlite')


def test_restart_between_parts_requires_reconciliation_and_never_sends_again(tmp_path):
    path = tmp_path / "parts.sqlite"
    server, page = FakeBrowserMcpServer(), FakeMcpPage()
    storage = SQLiteSessionStorage(path)
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    binding = designate(transport, server.add_tab(page))
    original = transport._send_one

    def crash_after_first(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result.state is SendState.CONFIRMED
        raise RuntimeError("simulated crash between parts")

    transport._send_one = crash_after_first
    text = "a" * 2500
    with pytest.raises(RuntimeError, match="between parts"):
        transport.send(binding, text, attempt_id="multipart", portion_consent=True,
                       require_verified_continuation=False)
    assert page.clicks == 1
    fresh = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    assert fresh.send(binding, "other", attempt_id="unrelated").reason == "send_in_progress"
    assert fresh.send(binding, text, attempt_id="multipart", portion_consent=True,
                      require_verified_continuation=False).reason == "batch_recovery_required"
    assert page.clicks == 1
    assert fresh.recover_inflight(binding.session_id) == ["multipart"]
    assert fresh.batch_status("multipart")["state"] == "uncertain"
    assert fresh.send(binding, text, attempt_id="multipart", portion_consent=True,
                      require_verified_continuation=False).reason == "duplicate_attempt"
    assert fresh.send(binding, "other", attempt_id="unrelated").reason == "uncertain_pending"
    assert page.clicks == 1


def test_restart_after_batch_reservation_before_click_requires_review(tmp_path):
    path = tmp_path / "reserved.sqlite"
    server, page = FakeBrowserMcpServer(), FakeMcpPage()
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                                   storage=SQLiteSessionStorage(path))
    binding = designate(transport, server.add_tab(page))

    def crash_before_part(*args, **kwargs):
        raise RuntimeError("crash before part")

    transport._send_one = crash_before_part
    with pytest.raises(RuntimeError, match="crash before part"):
        transport.send(binding, "hello", attempt_id="reserved")
    fresh = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    assert fresh.recover_inflight(binding.session_id) == ["reserved"]
    assert fresh.batch_status("reserved")["state"] == "uncertain"
    assert fresh.send(binding, "hello", attempt_id="reserved").reason == "duplicate_attempt"
    assert page.clicks == 0


def test_storage_rejects_hard_link_alias(tmp_path):
    path = tmp_path / "one.sqlite"
    SQLiteSessionStorage(path)
    alias = tmp_path / "two.sqlite"
    os.link(path, alias)
    with pytest.raises(PermissionError, match="owner-only regular file"):
        SQLiteSessionStorage(alias)


def test_stop_remains_responsive_while_other_transport_holds_durable_guard(tmp_path):
    path = tmp_path / "stop.sqlite"
    server, page = FakeBrowserMcpServer(), FakeMcpPage()
    first = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    binding = designate(first, server.add_tab(page))
    other = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    entered, resume = threading.Event(), threading.Event()
    results, errors = [], []

    def stage():
        entered.set()
        assert resume.wait(5)

    def run_send():
        try:
            results.append(first.send(binding, "hello", attempt_id="stopped"))
        except Exception as exc:
            errors.append(exc)

    page.on_stage = stage
    sender = threading.Thread(target=run_send, daemon=True)
    sender.start()
    assert entered.wait(5)
    try:
        # Stop does not need the delivery guard and its durable latch is
        # visible to another transport before the blocked send resumes.
        other.stop(binding.session_id, "owner_stop")
        assert other.status(binding.session_id)["state"] == "STOPPED"
    finally:
        resume.set()
        sender.join(5)
    assert not sender.is_alive() and not errors
    assert results[0].state in (SendState.STOPPED, SendState.UNCERTAIN)
    assert first.status(binding.session_id)["state"] == "STOPPED"
    assert page.clicks <= 1
    assert first.send(binding, "hello", attempt_id="second").state is SendState.STOPPED


def test_unusable_guard_fails_closed_before_send(tmp_path):
    path = tmp_path / "failed-lock.sqlite"
    server, page = FakeBrowserMcpServer(), FakeMcpPage()
    storage = SQLiteSessionStorage(path)
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    binding = designate(transport, server.add_tab(page))
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched")
    path.with_name(path.name + ".dispatch.lock").symlink_to(victim)
    result = transport.send(binding, "hello", attempt_id="fail-lock")
    assert (result.state, result.reason) == (SendState.STOPPED, "dispatch_guard_unavailable")
    assert transport.status(binding.session_id)["state"] == "STOPPED"
    reopened = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                                   storage=SQLiteSessionStorage(path))
    assert reopened.status(binding.session_id)["state"] == "STOPPED"
    assert page.clicks == 0 and victim.read_text() == "untouched"


def test_process_death_during_dispatch_is_recovered_without_another_click(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from assistant.browser_link import TabBinding

    path = tmp_path / "process.sqlite"
    code = '''
import sys
from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
from assistant.browser_link.storage import SQLiteSessionStorage
from test_z_browser_mcp import FakeBrowserMcpServer, FakeMcpPage, FakeClock, designate
server, page = FakeBrowserMcpServer(), FakeMcpPage()
t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=SQLiteSessionStorage(sys.argv[1]))
binding = designate(t, server.add_tab(page))
def stage():
    print("staged", flush=True)
    sys.stdin.readline()
page.on_stage = stage
t.send(binding, "one message", attempt_id="child-send")
'''
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "src"),
         env.get("PYTHONPATH", "")))
    child = subprocess.Popen([sys.executable, "-u", "-c", code, str(path)], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "staged"
        storage = SQLiteSessionStorage(path)
        [binding_dict] = storage.get("state")["bindings"].values()
        binding = TabBinding(**binding_dict)
        fresh = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()),
                                   clock=FakeClock(), storage=storage)
        assert fresh.send(binding, "other", attempt_id="rival").reason == "send_in_progress"
        child.kill()
        child.wait(timeout=5)
        assert fresh.recover_inflight(binding.session_id) == ["child-send"]
        assert fresh.batch_status("child-send")["state"] == "uncertain"
        assert fresh.send(binding, "one message", attempt_id="child-send").reason == "duplicate_attempt"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.stdin.close()
        child.stdout.close()


def test_fanout_checkpoint_survives_crash_between_destinations(tmp_path):
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    server = FakeBrowserMcpServer()
    pages = [FakeMcpPage(path=f"/chat/conv-{key}", conversation_key=f"conv-{key}")
             for key in ("a", "b", "c")]
    tabs = [server.add_tab(page) for page in pages]
    clock = FakeClock()
    path = tmp_path / "fanout.sqlite"
    storage = SQLiteSessionStorage(path)
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=clock, storage=storage)
    targets = tuple(ConversationTarget(tab, page.origin, page.conversation_key)
                    for tab, page in zip(tabs, pages))
    app = OwnerScopedRelay.start(
        transport, "fanout", targets, RelayPolicy(ttl_seconds=600, default_action="relay"),
        owner_armed=True, clock=clock.now, routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")))
    original_send = transport.send
    calls = []

    def die_before_second(*args, **kwargs):
        calls.append(kwargs["attempt_id"])
        if len(calls) == 2:
            raise SystemExit("simulated process death")
        return original_send(*args, **kwargs)

    transport.send = die_before_second
    secret = "private source text for crash review"
    pages[0].seed("assistant", secret)
    with pytest.raises(SystemExit, match="simulated process death"):
        app.poll_once()
    assert pages[1].clicks == 1 and pages[2].clicks == 0
    # This in-process SystemExit stands in for process death; the OS would
    # release its coordinator lock. Abrupt subprocess death is tested too.
    transport.release_coordinator_lease("fanout")
    fresh = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                               storage=SQLiteSessionStorage(path))
    inventory = fresh.recovery_inventory("fanout")
    [record] = inventory["fanouts"]
    assert [d["conversation_key"] for d in record["destinations"]] == ["conv-b", "conv-c"]
    assert [d["state"] for d in record["destinations"]] == ["confirmed", "not_recorded"]
    assert [d["attempt_id"] for d in record["destinations"]] == calls
    assert secret not in str(inventory) and secret not in str(storage.get("state"))
    assert inventory["automatic_retry_safe"] is False
    assert pages[1].clicks == 1 and pages[2].clicks == 0
    policy = RelayPolicy(ttl_seconds=600, default_action="relay")
    with pytest.raises(PermissionError, match="fan-outs require owner review"):
        OwnerScopedRelay.start(fresh, "new-session", targets, policy, owner_armed=True,
                               clock=clock.now, routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")))
    with pytest.raises(Exception, match="session_not_frozen"):
        fresh.review_fanout("fanout", record["fanout_id"])
    fresh.stop("fanout", "owner_recovery")
    fresh.recover_inflight("fanout")
    fresh.review_fanout("fanout", record["fanout_id"])
    assert fresh.recovery_inventory("fanout")["fanouts"][0]["owner_reviewed"] is True
    assert fresh.unreviewed_fanouts() == []
    restarted = OwnerScopedRelay.start(
        fresh, "new-session", targets, policy, owner_armed=True, clock=clock.now,
        routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")))
    assert restarted.poll_once().status == "idle"
    assert pages[1].clicks == 1 and pages[2].clicks == 0


def test_failed_fanout_checkpoint_stops_before_any_send(tmp_path):
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    server, a, b = FakeBrowserMcpServer(), FakeMcpPage(), FakeMcpPage(
        path="/chat/conv-b", conversation_key="conv-b")
    aid, bid = server.add_tab(a), server.add_tab(b)
    clock = FakeClock()
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                                   storage=SQLiteSessionStorage(tmp_path / "failed.sqlite"))
    app = OwnerScopedRelay.start(
        transport, "s1", (ConversationTarget(aid, a.origin, a.conversation_key),
                           ConversationTarget(bid, b.origin, b.conversation_key)),
        RelayPolicy(ttl_seconds=600, default_action="relay"), owner_armed=True, clock=clock.now)

    def fail(*args, **kwargs):
        raise OSError("storage unavailable")

    transport.reserve_fanout = fail
    a.seed("assistant", "must not send")
    result = app.poll_once()
    assert result.detail == "fanout_reservation_failed"
    assert transport.status("s1")["state"] == "STOPPED"
    assert b.clicks == 0


def test_inventory_never_promotes_uncertain_batch_to_confirmed(tmp_path):
    server, page = FakeBrowserMcpServer(), FakeMcpPage()
    storage = SQLiteSessionStorage(tmp_path / "uncertain.sqlite")
    transport = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    binding = designate(transport, server.add_tab(page))
    assert transport.send(binding, "hello", attempt_id="one").state is SendState.CONFIRMED
    state = storage.get("state")
    state["batches"]["one"]["state"] = "uncertain"
    storage.set("state", state)
    [batch] = transport.recovery_inventory("s1")["batches"]
    assert batch["state"] == "uncertain"


def test_fanout_checkpoint_keeps_destination_identity_after_binding_release(tmp_path):
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    server = FakeBrowserMcpServer()
    a = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a")
    b = FakeMcpPage(path="/chat/conv-b", conversation_key="conv-b")
    aid, bid = server.add_tab(a), server.add_tab(b)
    clock = FakeClock()
    t = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                           storage=SQLiteSessionStorage(tmp_path / "released.sqlite"))
    app = OwnerScopedRelay.start(
        t, "released", (ConversationTarget(aid, a.origin, "conv-a"),
                         ConversationTarget(bid, b.origin, "conv-b")),
        RelayPolicy(ttl_seconds=600, default_action="relay"),
        owner_armed=True, clock=clock.now)
    a.seed("assistant", "hello")
    assert app.poll_once().status == "processed"
    t.release_binding(app.bindings[0])
    t.release_binding(app.bindings[1])
    [record] = t.recovery_inventory("released")["fanouts"]
    assert record["source_conversation_key"] == "conv-a" and record["source_origin"] == a.origin
    assert record["destinations"][0]["conversation_key"] == "conv-b"
    assert record["destinations"][0]["origin"] == b.origin
    assert record["destinations"][0]["state"] == "confirmed"


def test_fanout_checkpoint_survives_abrupt_process_exit(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    path = tmp_path / "fanout-process.sqlite"
    code = '''
import os, sys
from assistant.browser_link import BrowserMcpHost, ScopedTabTransport
from assistant.browser_link.storage import SQLiteSessionStorage
from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy
from test_z_browser_mcp import FakeBrowserMcpServer, FakeMcpPage, FakeClock
server, clock = FakeBrowserMcpServer(), FakeClock()
pages = [FakeMcpPage(path="/chat/conv-" + x, conversation_key="conv-" + x) for x in "abc"]
tabs = [server.add_tab(page) for page in pages]
t = ScopedTabTransport(BrowserMcpHost(server), clock=clock, storage=SQLiteSessionStorage(sys.argv[1]))
targets = tuple(ConversationTarget(tab, page.origin, page.conversation_key) for tab, page in zip(tabs, pages))
app = OwnerScopedRelay.start(t, "abrupt-fanout", targets, RelayPolicy(ttl_seconds=600, default_action="relay"), owner_armed=True, clock=clock.now, routes=(("conv-a", "conv-b"), ("conv-a", "conv-c")))
original = t.send
calls = [0]
def send(*args, **kwargs):
    calls[0] += 1
    if calls[0] == 2:
        os._exit(73)
    return original(*args, **kwargs)
t.send = send
pages[0].seed("assistant", "subprocess-private-message")
app.poll_once()
'''
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "src"),
         env.get("PYTHONPATH", "")))
    child = subprocess.run([sys.executable, "-c", code, str(path)], env=env,
                           check=False, timeout=15)
    assert child.returncode == 73
    storage = SQLiteSessionStorage(path)
    fresh = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()),
                               clock=FakeClock(), storage=storage)
    [record] = fresh.recovery_inventory("abrupt-fanout")["fanouts"]
    assert [d["state"] for d in record["destinations"]] == ["confirmed", "not_recorded"]
    assert fresh.unreviewed_fanouts() == [record["fanout_id"]]
    assert "subprocess-private-message" not in str(storage.get("state"))


def test_review_cannot_skip_interrupted_provisional_receipt(tmp_path):
    import hashlib

    from assistant.browser_link import HostError

    server = FakeBrowserMcpServer()
    a = FakeMcpPage()
    b = FakeMcpPage(path="/chat/conv-2", conversation_key="conv-2")
    storage = SQLiteSessionStorage(tmp_path / "pending.sqlite")
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    source = designate(t, server.add_tab(a))
    target = designate(t, server.add_tab(b), key="conv-2")
    t.reserve_fanout("s1", source.binding_id, 1, "a" * 64,
                     hashlib.sha256(b"hello").hexdigest(),
                     ((target.binding_id, "attempt-1"),))
    assert t.send(target, "hello", attempt_id="attempt-1").state is SendState.CONFIRMED
    state = storage.get("state")
    state["ledger"]["attempt-1"]["receipt_pending"] = True
    storage.set("state", state)
    t.stop("s1", "owner_stop")
    with pytest.raises(HostError, match="recovery_required"):
        t.review_fanout("s1", "attempt-1")
    assert t.recover_inflight("s1") == ["attempt-1"]
    t.review_fanout("s1", "attempt-1")
    [record] = t.recovery_inventory("s1")["fanouts"]
    assert record["owner_reviewed"] is True
    assert record["all_confirmed"] is False
    assert record["destinations"][0]["state"] == "uncertain"


def test_fanout_inventory_refuses_receipt_with_mismatched_text_identity(tmp_path):
    server = FakeBrowserMcpServer()
    a = FakeMcpPage()
    b = FakeMcpPage(path="/chat/conv-2", conversation_key="conv-2")
    storage = SQLiteSessionStorage(tmp_path / "mismatch.sqlite")
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    source = designate(t, server.add_tab(a))
    target = designate(t, server.add_tab(b), key="conv-2")
    t.reserve_fanout("s1", source.binding_id, 1, "a" * 64, "b" * 64,
                     ((target.binding_id, "attempt-1"),))
    assert t.send(target, "different message", attempt_id="attempt-1").state is SendState.CONFIRMED
    [record] = t.recovery_inventory("s1")["fanouts"]
    assert record["all_confirmed"] is False
    assert record["destinations"][0]["state"] == "identity_mismatch"
    assert t.unreviewed_fanouts() == ["attempt-1"]


def test_recovery_inventory_paginates_fanouts_batches_and_destinations(tmp_path):
    storage = SQLiteSessionStorage(tmp_path / "pages.sqlite")
    transport = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()),
                                   clock=FakeClock(), storage=storage)
    state = transport._load()
    for index in range(45):
        fid = f"fanout-{index:02}"
        destinations = [{"binding_id": f"dest-{part}", "attempt_id": f"{fid}-p{part}",
                         "origin": "https://arena.example", "conversation_key": f"c{part}"}
                        for part in range(45 if index == 0 else 1)]
        state["fanouts"][fid] = {"session_id": "pages", "source_binding_id": "source",
                                  "source_node_id": index + 1, "message_id_sha256": "a" * 64,
                                  "text_sha256": "b" * 64, "destinations": destinations}
        state["batches"][fid] = {"attempt_id": fid, "session_id": "pages",
                                 "binding_id": "dest-0", "state": "uncertain",
                                 "parts_confirmed": 0, "parts_total": 1,
                                 "part_attempt_ids": [fid]}
    transport._save(state)
    first = transport.recovery_inventory("pages")
    assert len(first["fanouts"]) == len(first["batches"]) == 20
    assert first["fanouts_total"] == first["batches_total"] == 45
    assert first["fanouts_next_offset"] == first["batches_next_offset"] == 20
    assert first["fanouts"][0]["destinations_total"] == 45
    assert first["fanouts"][0]["destinations_next_offset"] == 20
    second = transport.recovery_inventory("pages", fanout_offset=20, batch_offset=20)
    assert len(second["fanouts"]) == len(second["batches"]) == 20
    last = transport.recovery_inventory("pages", fanout_offset=40, batch_offset=40)
    assert len(last["fanouts"]) == len(last["batches"]) == 5
    assert last["fanouts_next_offset"] is last["batches_next_offset"] is None
    detail = transport.recovery_inventory("pages", fanout_id="fanout-00", destination_offset=40)
    assert len(detail["fanouts"]) == 1
    assert [row["attempt_id"] for row in detail["fanouts"][0]["destinations"]] == [
        f"fanout-00-p{part}" for part in range(40, 45)]
    assert detail["fanouts"][0]["destinations_next_offset"] is None
    for kwargs in ({"limit": 21}, {"limit": True}, {"fanout_offset": -1},
                   {"destination_offset": 1}, {"fanout_id": "invalid id"}):
        with pytest.raises((TypeError, ValueError)):
            transport.recovery_inventory("pages", **kwargs)


def test_reviewed_fanout_archives_durably_and_stale_saves_cannot_resurrect(tmp_path):
    from assistant.browser_link import HostError

    path = tmp_path / "archive.sqlite"
    storage = SQLiteSessionStorage(path)
    server = FakeBrowserMcpServer()
    a = FakeMcpPage()
    b = FakeMcpPage(path="/chat/conv-2", conversation_key="conv-2")
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    source = designate(t, server.add_tab(a))
    target = designate(t, server.add_tab(b), key="conv-2")
    args = ("s1", source.binding_id, 1, "a" * 64, "b" * 64,
            ((target.binding_id, "archive-1"),))
    t.reserve_fanout(*args)
    with pytest.raises(HostError, match="session_not_frozen"):
        t.archive_fanout("s1", "archive-1")
    t.stop("s1", "owner_stop")
    with pytest.raises(HostError, match="owner_review_required"):
        t.archive_fanout("s1", "archive-1")
    t.review_fanout("s1", "archive-1")
    stale = t._load()
    t.archive_fanout("s1", "archive-1")
    assert t.recovery_inventory("s1")["fanouts"] == []
    fresh = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    [archived] = fresh.recovery_inventory("s1", archived=True)["fanouts"]
    assert archived["fanout_id"] == "archive-1" and archived["archived"] is True
    assert archived["owner_reviewed"] is True and archived["all_confirmed"] is False
    assert archived["destinations"][0]["state"] == "not_recorded"
    assert fresh.unreviewed_fanouts() == []
    stale["fanouts"]["archive-1"]["source_node_id"] = 99
    t._save(stale)
    assert "archive-1" not in t._load()["fanouts"]
    assert t.recovery_inventory("s1", archived=True)["fanouts"][0]["source_node_id"] == 1
    with pytest.raises((ValueError, HostError)):
        fresh.reserve_fanout(*args)
    assert a.clicks == b.clicks == 0


def test_archive_is_atomic_if_storage_fails_after_archive_insert(tmp_path, monkeypatch):
    storage = SQLiteSessionStorage(tmp_path / "rollback.sqlite")
    server = FakeBrowserMcpServer()
    a = FakeMcpPage()
    b = FakeMcpPage(path="/chat/conv-2", conversation_key="conv-2")
    t = ScopedTabTransport(BrowserMcpHost(server), clock=FakeClock(), storage=storage)
    source = designate(t, server.add_tab(a))
    target = designate(t, server.add_tab(b), key="conv-2")
    t.reserve_fanout("s1", source.binding_id, 1, "a" * 64, "b" * 64,
                     ((target.binding_id, "rollback-1"),))
    t.stop("s1", "owner_stop")
    t.review_fanout("s1", "rollback-1")
    original = storage.archive_fanout

    def write_then_fail(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("simulated archive failure")

    monkeypatch.setattr(storage, "archive_fanout", write_then_fail)
    with pytest.raises(OSError, match="simulated archive failure"):
        t.archive_fanout("s1", "rollback-1")
    assert t.recovery_inventory("s1")["fanouts"][0]["fanout_id"] == "rollback-1"
    assert t.recovery_inventory("s1", archived=True)["fanouts"] == []
    assert "rollback-1" not in t._load()["archived_fanouts"]


def test_fully_confirmed_fanout_can_be_archived_after_stop(tmp_path):
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    server = FakeBrowserMcpServer()
    a = FakeMcpPage(path="/chat/conv-a", conversation_key="conv-a")
    b = FakeMcpPage(path="/chat/conv-b", conversation_key="conv-b")
    aid, bid = server.add_tab(a), server.add_tab(b)
    clock = FakeClock()
    t = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                           storage=SQLiteSessionStorage(tmp_path / "complete.sqlite"))
    app = OwnerScopedRelay.start(
        t, "done", (ConversationTarget(aid, a.origin, "conv-a"),
                     ConversationTarget(bid, b.origin, "conv-b")),
        RelayPolicy(ttl_seconds=600, default_action="relay"), owner_armed=True, clock=clock.now)
    a.seed("assistant", "complete and archived")
    assert app.poll_once().status == "processed"
    [record] = t.recovery_inventory("done")["fanouts"]
    assert record["all_confirmed"] is True and record["owner_reviewed"] is False
    app.stop("owner_stop")
    from assistant.browser_link import HostError
    with pytest.raises(HostError, match="owner_review_required"):
        t.archive_fanout("done", record["fanout_id"])
    t.review_fanout("done", record["fanout_id"])
    t.archive_fanout("done", record["fanout_id"])
    [archived] = t.recovery_inventory("done", archived=True)["fanouts"]
    assert archived["all_confirmed"] is True and archived["owner_reviewed"] is True
    assert archived["destinations"][0]["state"] == "confirmed" and b.clicks == 1


def test_archived_fanout_inventory_is_bounded_and_paginated(tmp_path):
    storage = SQLiteSessionStorage(tmp_path / "archive-pages.sqlite")
    with storage.transaction():
        for index in range(25):
            fid = f"arch-{index:02}"
            record = {"session_id": "archived", "source_binding_id": "source",
                      "source_node_id": index + 1, "message_id_sha256": "a" * 64,
                      "text_sha256": "b" * 64,
                      "destinations": [{"binding_id": "b", "attempt_id": fid}]}
            storage.archive_fanout(fid, "archived", {"record": record,
                                                       "review": {"owner_reviewed": True}})
    t = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()), clock=FakeClock(), storage=storage)
    first = t.recovery_inventory("archived", archived=True)
    assert first["fanouts_total"] == 25 and len(first["fanouts"]) == 20
    assert first["fanouts_next_offset"] == 20
    second = t.recovery_inventory("archived", archived=True, fanout_offset=20)
    assert len(second["fanouts"]) == 5 and second["fanouts_next_offset"] is None
    assert all(row["archived"] and row["owner_reviewed"] for row in second["fanouts"])
    selected = t.recovery_inventory("archived", archived=True, fanout_id="arch-24")
    assert selected["fanouts_total"] == 1 and selected["fanouts"][0]["fanout_id"] == "arch-24"


def test_coordinator_lease_blocks_second_start_and_releases_after_stop(tmp_path):
    from assistant.hands.core import ConversationTarget, OwnerScopedRelay, RelayPolicy

    server, clock = FakeBrowserMcpServer(), FakeClock()
    pages = [FakeMcpPage(path=f"/chat/conv-{x}", conversation_key=f"conv-{x}")
             for x in ("a", "b")]
    targets = tuple(ConversationTarget(server.add_tab(p), p.origin, p.conversation_key)
                    for p in pages)
    path = tmp_path / "coordinator.sqlite"
    first = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                               storage=SQLiteSessionStorage(path))
    second = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                                storage=SQLiteSessionStorage(path))
    policy = RelayPolicy(ttl_seconds=600, default_action="relay")
    args = dict(owner_armed=True, clock=clock.now, routes=(("conv-a", "conv-b"),))
    app = OwnerScopedRelay.start(first, "first", targets, policy, **args)
    with pytest.raises(PermissionError, match="another coordinator"):
        OwnerScopedRelay.start(second, "second", targets, policy, **args)
    assert second.status("second")["state"] == "UNBOUND"
    app.stop("owner_stop")
    again = OwnerScopedRelay.start(second, "second", targets, policy, **args)
    again.stop("owner_stop")
    assert all(p.clicks == 0 for p in pages)


def test_coordinator_lease_stays_held_until_inflight_send_returns(tmp_path):
    path = tmp_path / "lease-inflight.sqlite"
    server, page, clock = FakeBrowserMcpServer(), FakeMcpPage(), FakeClock()
    first = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                               storage=SQLiteSessionStorage(path))
    other = ScopedTabTransport(BrowserMcpHost(server), clock=clock,
                               storage=SQLiteSessionStorage(path))
    first.acquire_coordinator_lease("s1")
    binding = designate(first, server.add_tab(page))
    entered, resume = threading.Event(), threading.Event()
    def stage():
        entered.set()
        assert resume.wait(5)
    page.on_stage = stage
    results = []
    sender = threading.Thread(target=lambda: results.append(
        first.send(binding, "example", attempt_id="lease-attempt")), daemon=True)
    sender.start()
    assert entered.wait(5)
    try:
        first.stop("s1")
        first.release_coordinator_lease("s1")
        with pytest.raises(HostError, match="coordinator_in_progress"):
            other.acquire_coordinator_lease("s2")
    finally:
        resume.set()
        sender.join(5)
    assert not sender.is_alive() and results[0].state in (SendState.STOPPED, SendState.UNCERTAIN)
    other.acquire_coordinator_lease("s2")
    other.release_coordinator_lease("s2")
    assert page.clicks <= 1


def test_coordinator_guard_resolves_directory_alias_and_recovers_after_process_death(tmp_path):
    import subprocess
    import sys

    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(private, target_is_directory=True)
    path = private / "lease.sqlite"
    other_path = alias / "lease.sqlite"
    storage = SQLiteSessionStorage(path)
    aliased = SQLiteSessionStorage(other_path)
    with storage.coordinator_guard():
        with pytest.raises(DispatchGuardBusy):
            with aliased.coordinator_guard():
                pass
    code = '''\nimport os, sys\nfrom pathlib import Path\nfrom assistant.browser_link.storage import SQLiteSessionStorage\ns = SQLiteSessionStorage(Path(sys.argv[1]))\nwith s.coordinator_guard():\n print("locked", flush=True)\n sys.stdin.read(1)\n os._exit(0)\n'''
    env = dict(os.environ, PYTHONPATH="src")
    child = subprocess.Popen([sys.executable, "-u", "-c", code, str(path)], env=env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(DispatchGuardBusy):
            with aliased.coordinator_guard():
                pass
        child.stdin.write("x")
        child.stdin.flush()
        assert child.wait(timeout=5) == 0
        with aliased.coordinator_guard():
            pass
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.stdin.close()
        child.stdout.close()


def test_coordinator_lease_waits_for_non_send_activity_after_stop(tmp_path):
    path = tmp_path / "activity.sqlite"
    first = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    other = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    first.acquire_coordinator_lease("s1")
    first.begin_coordinator_activity("s1")
    first.stop("s1")
    first.release_coordinator_lease("s1")
    with pytest.raises(HostError, match="coordinator_in_progress"):
        other.acquire_coordinator_lease("s2")
    with pytest.raises(HostError, match="coordinator_stopped"):
        first.begin_coordinator_activity("s1")
    first.end_coordinator_activity("s1")
    other.acquire_coordinator_lease("s2")
    other.release_coordinator_lease("s2")


def test_review_and_archive_refuse_while_another_coordinator_is_alive(tmp_path):
    path = tmp_path / "admin-guard.sqlite"
    first = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    admin = ScopedTabTransport(BrowserMcpHost(FakeBrowserMcpServer()), clock=FakeClock(),
                               storage=SQLiteSessionStorage(path))
    first.acquire_coordinator_lease("live")
    try:
        for method in (admin.review_fanout, admin.archive_fanout):
            with pytest.raises(HostError, match="coordinator_in_progress"):
                method("old", "fanout-1")
    finally:
        first.release_coordinator_lease("live")
