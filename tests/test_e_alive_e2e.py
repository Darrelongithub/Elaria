"""End-to-end and failure-path checks for the Cloud API line. Local only:
loopback HTTP, a directory as the sync folder, no Meta account or network."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from alive import outbox, webhook, worker
from alive.config import AliveConfig, AliveConfigError, load_config
from alive.journal import log_event, read_events
from alive.serve import AliveWSGIApp
from alive.store import AliveStore
from alive.sync import FixtureSyncBackend, RcloneSyncBackend, SyncRemoteUnreachable
from alive.transport import (
    ReplyCapReached,
    RetryableSendError,
    TemplateCapReached,
    TransportError,
    WhatsAppCloudTransport,
)
from assistant import alive_sync
from assistant.offline_queue import CloudQueue
from assistant.store import Store

SRC = Path(__file__).resolve().parents[1] / "src"
NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)
OWNER = "+254711000111"
MAC, SALT, SECRET = "m" * 32, "s" * 16, "app-secret"
PHONE_ID = "123456"


class Graph:
    """Stands in for graph.facebook.com; ``script`` holds the next outcomes."""

    def __init__(self):
        self.calls, self.script = [], []

    def __call__(self, method, url, headers, body):
        self.calls.append(body)
        outcome = self.script.pop(0) if self.script else None
        if isinstance(outcome, Exception):
            raise outcome
        return outcome or (200, {"messages": [{"id": f"wamid.out{len(self.calls)}"}]})


def make(tmp_path, **over):
    base = {"mac_key": MAC, "from_hash_salt": SALT, "owner_e164": OWNER,
            "wa_phone_number_id": PHONE_ID, "wa_token": "t", "wa_app_secret": SECRET,
            "verify_token": "verify", "state_dir": tmp_path / "host"}
    base.update(over)
    config = AliveConfig(**base)
    store = AliveStore(config.state_dir)
    graph = Graph()
    transport = WhatsAppCloudTransport(config, store=store, http_client=graph)
    return config, store, FixtureSyncBackend(tmp_path / "remote"), transport, graph


def signed(message_id="wamid.in1", text="buy milk", at=NOW, sender=OWNER):
    raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"phone_number_id": PHONE_ID},
            "messages": [{"from": sender[1:], "id": message_id, "type": "text",
                          "timestamp": str(int(at.timestamp())),
                          "text": {"body": text}}]}}]}]}).encode()
    digest = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={digest}"}, raw


def post(env, message_id="wamid.in1", text="buy milk", now=NOW):
    config, store, backend, transport, _ = env
    headers, raw = signed(message_id, text, at=now)
    return webhook.handle_request("POST", headers, raw, config=config, store=store,
                                  backend=backend, transport=transport, now=now)[0]


def laptop(tmp_path, remote):
    config = alive_sync.AliveSyncConfig(state_dir=tmp_path / "laptop", mac_key=MAC,
                                        from_hash_salt=SALT, owner_e164=OWNER)
    db = Store(tmp_path / "assistant.db")
    queue = CloudQueue(config=None, store=db, client=None)
    return config, db, queue, alive_sync.AliveSyncState(config.state_dir)


# -- durable inbox, dedup, crash recovery ---------------------------------------

def test_crash_before_commit_is_repaired_by_metas_retry_without_double_queue(
        tmp_path, monkeypatch):
    env = make(tmp_path)
    _, store, backend, _, graph = env

    class Killed(BaseException):
        pass

    def die(*a, **k):
        raise Killed

    monkeypatch.setattr(store, "accept", die)
    with pytest.raises(Killed):
        post(env)
    assert graph.calls == []  # nothing acknowledged before the commit
    monkeypatch.undo()
    assert post(env) == 200
    assert post(env) == 200  # duplicate
    assert len(graph.calls) == 1
    # a second copy under another name (older host) must still queue only once
    lconfig, db, queue, state = laptop(tmp_path, backend)
    [name] = backend.list("inbox")
    backend.put("inbox", name.replace("T090000Z", "T085959Z"), backend.get("inbox", name))
    result = alive_sync.ingest(backend, queue, lconfig, state, now=NOW)
    assert len(result.queued) == 1 and result.skipped_known == 1
    assert len(db.list_cloud_jobs(status="awaiting_approval")) == 1


def test_dedup_and_outbox_survive_restart(tmp_path):
    env = make(tmp_path)
    post(env)
    env[1].close()
    again = make(tmp_path)
    assert post(again) == 200
    assert again[4].calls == []


# -- outbox: retry only what definitely was not sent ----------------------------

def test_rate_limit_is_retried_with_backoff_then_sent_once(tmp_path):
    env = make(tmp_path)
    config, store, _, transport, graph = env
    graph.script = [(429, {"error": {"code": 130429, "message": "slow down"}})]
    assert post(env) == 200
    assert store.reply_row("wamid.in1")["state"] == "pending"
    outbox.flush(config=config, store=store, transport=transport, now=NOW)
    assert len(graph.calls) == 1  # backoff not elapsed
    later = NOW + timedelta(seconds=31)
    outbox.flush(config=config, store=store, transport=transport, now=later)
    outbox.flush(config=config, store=store, transport=transport, now=later)
    row = store.reply_row("wamid.in1")
    assert (row["state"], row["recipient"], row["body"]) == ("sent", "", "")
    assert len(graph.calls) == 2


def test_retries_are_bounded(tmp_path):
    env = make(tmp_path)
    config, store, _, transport, graph = env
    graph.script = [RetryableSendError("refused")] * 20
    post(env)
    for hours in range(1, 12):
        outbox.flush(config=config, store=store, transport=transport,
                     now=NOW + timedelta(hours=hours * 2))
    assert store.reply_row("wamid.in1")["state"] == "dead"
    assert len(graph.calls) == 5


@pytest.mark.parametrize("failure", [
    TransportError("timeout"), (500, {"error": {"message": "server"}}), RuntimeError("boom")])
def test_ambiguous_send_is_never_repeated(tmp_path, failure):
    env = make(tmp_path)
    config, store, _, transport, graph = env
    graph.script = [failure]
    assert post(env) == 200
    outbox.flush(config=config, store=store, transport=transport,
                 now=NOW + timedelta(hours=1))
    assert post(env) == 200
    assert store.reply_row("wamid.in1")["state"] == "unknown"
    assert len(graph.calls) == 1


def test_interrupted_send_becomes_unknown_and_queued_reply_is_recovered(tmp_path):
    config, store, _, transport, graph = make(tmp_path)
    store.record_inbound_window(
        hashlib.sha256(f"{OWNER}{SALT}".encode()).hexdigest(), int(NOW.timestamp()), NOW)
    store.accept("a", now=NOW, reply=(OWNER, "one"))
    store.accept("b", now=NOW, reply=(OWNER, "two"))
    assert store.claim_reply("a", NOW)  # ... and the process dies here
    result = outbox.flush(config=config, store=store, transport=transport,
                          now=NOW + timedelta(minutes=5))
    assert result["recovered_unknown"] == 1 and result["sent"] == 1
    assert [c["text"]["body"] for c in graph.calls] == ["two"]


def test_reply_whose_window_closed_dies_unsent(tmp_path):
    env = make(tmp_path)
    config, store, _, transport, graph = env
    graph.script = [RetryableSendError("refused")]
    post(env)
    outbox.flush(config=config, store=store, transport=transport,
                 now=NOW + timedelta(hours=25))
    assert store.reply_row("wamid.in1")["reason"] == "window_closed"
    assert len(graph.calls) == 1


def test_connection_refused_is_classified_as_not_sent(tmp_path, monkeypatch):
    config, store, *_ = make(tmp_path)

    class Opener:
        def open(self, *a, **k):
            raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: Opener())
    with pytest.raises(RetryableSendError):
        WhatsAppCloudTransport(config, store=store)._default_http(
            "POST", "https://graph.facebook.com/v1/1/messages", {}, {})


# -- spending -------------------------------------------------------------------

def test_reply_budget_stops_before_http_but_still_queues_the_message(tmp_path):
    env = make(tmp_path, max_service_replies_per_day=1)
    _, store, backend, transport, graph = env
    post(env, "w1")
    assert post(env, "w2") == 200
    assert len(graph.calls) == 1 and len(backend.list("inbox")) == 2
    assert store.reply_row("w2")["reason"] == "reply_cap"
    with pytest.raises(ReplyCapReached):
        transport.send_service_reply(OWNER, "x", now=NOW)


def test_monthly_reply_budget_and_free_tier_ceiling(tmp_path):
    store = AliveStore(tmp_path)
    assert store.reserve_service_reply(10, 2, NOW)
    assert store.reserve_service_reply(10, 2, NOW + timedelta(days=1))
    assert not store.reserve_service_reply(10, 2, NOW + timedelta(days=2))
    assert store.reserve_service_reply(10, 2, NOW + timedelta(days=20))  # January
    for bad in ({"max_service_replies_per_month": 1001}, {"max_templates_per_month": 101},
                {"paid_templates_enabled": "false"}, {"content_retention_hours": 0}):
        with pytest.raises(AliveConfigError):
            make(tmp_path / "c", **bad)


def test_paid_templates_are_off_by_default_and_capped_monthly(tmp_path):
    _, _, _, transport, graph = make(tmp_path)
    args = (OWNER, "elaria_meeting_v1", ["sync", "today"])
    with pytest.raises(TemplateCapReached):
        transport.send_utility_template(*args, now=NOW)
    assert graph.calls == []
    _, _, _, transport, graph = make(
        tmp_path / "on", paid_templates_enabled=True, max_templates_per_month=1)
    transport.send_utility_template(*args, now=NOW)
    with pytest.raises(TemplateCapReached):
        transport.send_utility_template(*args, now=NOW + timedelta(days=1))
    assert len(graph.calls) == 1
    example = load_config(SRC / "alive" / "alive.toml.example")
    assert example.paid_templates_enabled is False


# -- privacy --------------------------------------------------------------------

def test_files_are_private_and_journal_redacts_numbers(tmp_path):
    env = make(tmp_path)
    config = env[0]
    post(env)
    log_event(config.state_dir, "x", error=f"Meta rejected {OWNER} and 254722000333")
    assert "254722000333" not in json.dumps(read_events(config.state_dir))
    assert OWNER[1:] not in json.dumps(read_events(config.state_dir))
    for path in Path(config.state_dir).rglob("*"):
        assert path.stat().st_mode & 0o077 == 0, path


def test_retention_purges_content_but_never_unpushed_or_fired(tmp_path):
    env = make(tmp_path)
    config, store, backend, _, _ = env
    post(env, text="secret plan")
    store.record_fired(1, "r", "sent", now=NOW)
    unpushed = Path(config.state_dir) / "spool" / "20260101T000000Z_000099_0123456789abcdef.json"
    unpushed.write_bytes(b"only copy")
    worker.purge(config=config, store=store, now=NOW + timedelta(days=31))
    assert list((Path(config.state_dir) / "spool").iterdir()) == [unpushed]
    assert store.reply_row("wamid.in1") is None
    assert not store.is_seen("wamid.in1")
    assert store.fired_row(1, "r") is not None
    assert len(backend.list("inbox")) == 1  # the host never deletes from the folder


def test_laptop_prunes_only_what_it_ingested_and_keeps_new_snapshots(tmp_path):
    env = make(tmp_path)
    backend = env[2]
    post(env)
    lconfig, db, queue, state = laptop(tmp_path, backend)
    alive_sync.ingest(backend, queue, lconfig, state, now=NOW)
    backend.put("inbox", "20261222T090000Z_000050_0123456789abcdef.json", b"never ingested")
    for day in range(5):
        alive_sync.export_commitments(db, backend, lconfig, state, now=NOW + timedelta(days=day))
    wall = datetime.now(UTC) + timedelta(days=8)
    removed = alive_sync.prune_remote(backend, lconfig, state, now=wall)
    assert removed["inbox"] == 1 and removed["commitments"] == 2
    assert backend.list("inbox") == ["20261222T090000Z_000050_0123456789abcdef.json"]


def test_unreadable_remote_is_deferred_and_expired_items_are_held(tmp_path, monkeypatch):
    env = make(tmp_path)
    backend = env[2]
    post(env)
    lconfig, db, queue, state = laptop(tmp_path, backend)
    monkeypatch.setattr(backend, "get", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    first = alive_sync.ingest(backend, queue, lconfig, state, now=NOW)
    assert len(first.deferred) == 1 and not first.quarantined
    monkeypatch.undo()
    alive_sync.ingest(backend, queue, lconfig, state, now=NOW + timedelta(days=4))
    assert db.list_cloud_jobs() == []
    held = alive_sync.AliveSyncState(lconfig.state_dir).held()  # survives restart
    assert held[0]["body"] == "buy milk"
    assert state.dismiss(held[0]["name"]) and state.held() == []


def test_a_folder_not_yet_created_lists_empty_but_other_failures_raise():
    def rclone(code):
        return RcloneSyncBackend("r", "f", runner=lambda argv, **k: subprocess.CompletedProcess(
            argv, code, stdout=b"", stderr=b""))

    assert rclone(3).list("inbox") == []
    with pytest.raises(SyncRemoteUnreachable):
        rclone(1).list("inbox")


# -- webhook edge ---------------------------------------------------------------

def test_unconfigured_or_non_ascii_verify_token_is_refused(tmp_path):
    for token, offered in (("", "\x00"), ("verify", "véri")):
        config = make(tmp_path, verify_token=token)[0]
        query = {"hub.mode": "subscribe", "hub.verify_token": offered, "hub.challenge": "1"}
        assert webhook.verify_hub(query, config)[0] == 403


def test_unauthenticated_requests_do_no_work_and_huge_bodies_are_not_read(tmp_path):
    config, store, backend, transport, _ = make(tmp_path)
    app = AliveWSGIApp(config, store, backend, transport)

    class Unreadable(io.BytesIO):
        def read(self, *a):
            raise AssertionError("body was read")

    for length, expected in (("999999999", "413"), ("-1", "400"), ("x", "400")):
        seen = []
        app({"REQUEST_METHOD": "POST", "PATH_INFO": "/webhook", "CONTENT_LENGTH": length,
             "wsgi.input": Unreadable()}, lambda status, h, seen=seen: seen.append(status))
        assert seen[0].startswith(expected)
    status, _ = webhook.handle_request(
        "POST", {"X-Hub-Signature-256": "sha256=é"}, b"{}", config=config, store=store,
        backend=backend, transport=transport)
    assert status == 403


def test_host_has_no_acting_surface():
    for path in (SRC / "alive").glob("*.py"):
        text = path.read_text()
        assert "from assistant" not in text and "import assistant" not in text, path
        if path.name != "sync.py":
            assert "subprocess" not in text, path


# -- the whole path, as separate processes over real loopback HTTP --------------

def test_end_to_end_processes(tmp_path):
    remote = tmp_path / "remote"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    host_toml = tmp_path / "alive.toml"
    host_toml.write_text(
        f'[alive]\nmac_key="{MAC}"\nfrom_hash_salt="{SALT}"\nowner_e164="{OWNER}"\n'
        f'wa_phone_number_id="{PHONE_ID}"\nwa_app_secret="{SECRET}"\n'
        f'verify_token="verify"\nstate_dir="{tmp_path / "host"}"\n')
    db = Store(tmp_path / "assistant.db")
    laptop_toml = tmp_path / "laptop.toml"
    laptop_toml.write_text(
        f'[alive_laptop]\nmac_key="{MAC}"\nfrom_hash_salt="{SALT}"\nowner_e164="{OWNER}"\n'
        f'state_dir="{tmp_path / "laptop"}"\nfixture_remote="{remote}"\n'
        f'db_path="{db.db_path}"\n')
    env = {**os.environ, "PYTHONPATH": str(SRC), "XDG_STATE_HOME": str(tmp_path / "xdg"),
           "XDG_DATA_HOME": str(tmp_path / "xdg-data")}
    server = subprocess.Popen(
        [sys.executable, "-m", "alive.serve", str(host_toml), "--port", str(port),
         "--fixture-remote", str(remote), "--fake-transport", "--tick-seconds", "0.2"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    base = f"http://127.0.0.1:{port}/webhook"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for _ in range(100):
            try:
                reply = opener.open(
                    f"{base}?hub.mode=subscribe&hub.verify_token=verify&hub.challenge=42",
                    timeout=2)
                break
            except urllib.error.URLError:
                time.sleep(0.05)
        assert reply.read() == b"42"
        headers, raw = signed(text="call the plumber", at=datetime.now(UTC))
        for _ in range(2):  # Meta redelivery
            assert opener.open(urllib.request.Request(base, raw, headers), timeout=5).status == 200

        command = [sys.executable, "-m", "assistant.alive_sync", "--config", str(laptop_toml)]
        laptop_toml.chmod(0o644)
        refused = subprocess.run([*command, "sync"], check=False, env=env,
                                 capture_output=True, text=True)
        assert refused.returncode == 1 and "chmod 600" in refused.stderr
        laptop_toml.chmod(0o600)
        for expected in ("1 queued for approval", "nothing new"):
            done = subprocess.run([*command, "sync"], check=False, env=env,
                                  capture_output=True, text=True, timeout=30)
            assert done.returncode == 0, done.stderr
            assert expected in done.stdout
        assert "'awake': True" in done.stdout  # the worker wrote a heartbeat
    finally:
        server.terminate()
        output = server.communicate(timeout=10)
    assert b"hub.verify_token" not in output[1]
    jobs = db.list_cloud_jobs()
    assert [j["status"] for j in jobs] == ["awaiting_approval"]
    assert "call the plumber" in jobs[0]["payload_json"]


# -- one message, one transaction (PR #233 review) -------------------------------

class Killed(BaseException):
    """Stands in for the process dying: nothing may catch it."""


def _die_once(monkeypatch, target, name):
    real, fired = getattr(target, name), []

    def once(*a, **k):
        if not fired:
            fired.append(1)
            raise Killed
        return real(*a, **k)

    monkeypatch.setattr(target, name, once)


def _spool(config, pattern="*.json"):
    return sorted((Path(config.state_dir) / "spool").glob(pattern))


@pytest.mark.parametrize("where", ["accept", "commit"])
def test_crash_at_the_cap_boundary_keeps_quota_receipt_and_one_envelope(
        tmp_path, monkeypatch, where):
    env = make(tmp_path, owner_messages_per_day=1)
    config, store, backend, _, graph = env
    _die_once(monkeypatch, store if where == "accept" else store._conn,
              "accept" if where == "accept" else "commit_transaction")
    with pytest.raises(Killed):
        post(env)
    assert store.count_today("envelopes", now=NOW) == 0  # quota not spent
    assert not store.is_seen("wamid.in1") and graph.calls == []
    assert backend.list("inbox") == []
    assert post(env) == 200 and post(env) == 200
    assert [c["text"]["body"][:6] for c in graph.calls] == ["Got it"]
    assert store.count_today("envelopes", now=NOW) == 1
    assert store.count_today("not_stored", now=NOW) == 0
    assert len(backend.list("inbox")) == 1
    assert len(_spool(config)) == 1 and _spool(config, "*.staged") == []


def test_spool_written_but_not_committed_is_discarded_not_pushed(tmp_path, monkeypatch):
    env = make(tmp_path)
    config, store, backend, _, _ = env
    _die_once(monkeypatch, store, "accept")
    with pytest.raises(Killed):
        post(env)
    assert len(_spool(config, "*.staged")) == 1 and _spool(config) == []
    (_spool(config, "*.staged")[0].parent / "x.json.staged.tmp").write_bytes(b"half")
    # the worker runs before Meta retries
    worker.run_once(config=config, store=store, backend=backend, transport=env[3], now=NOW)
    assert backend.list("inbox") == [] and _spool(config, "*") == []


def test_failed_commit_answers_503_and_keeps_nothing(tmp_path, monkeypatch):
    env = make(tmp_path, owner_messages_per_day=1)
    _, store, backend, _, graph = env

    def full():
        raise OSError("disk full")

    monkeypatch.setattr(store._conn, "commit_transaction", full)
    assert post(env) == 503
    assert store.count_today("envelopes", now=NOW) == 0 and not store.is_seen("wamid.in1")
    monkeypatch.undo()
    assert post(env) == 200
    assert len(backend.list("inbox")) == 1 and len(graph.calls) == 1


def test_crash_after_commit_is_published_and_replied_by_the_worker(tmp_path, monkeypatch):
    env = make(tmp_path, owner_messages_per_day=1)
    config, store, backend, transport, graph = env
    _die_once(monkeypatch, webhook, "publish_staged_envelope")
    with pytest.raises(Killed):
        post(env)
    assert backend.list("inbox") == [] and graph.calls == []
    assert post(env) == 200  # Meta's retry: already accepted
    worker.run_once(config=config, store=store, backend=backend, transport=transport, now=NOW)
    assert len(backend.list("inbox")) == 1 and len(graph.calls) == 1


def test_stranger_crash_does_not_advance_draft_or_counters(tmp_path, monkeypatch):
    env = make(tmp_path, stranger_turns_per_day_per_sender=1)
    config, store, backend, transport, graph = env
    headers, raw = signed(sender="+254722000333", text="lunch please")

    def send():
        return webhook.handle_request("POST", headers, raw, config=config, store=store,
                                      backend=backend, transport=transport, now=NOW)[0]

    sender_hash = hashlib.sha256(f"+254722000333{SALT}".encode()).hexdigest()
    _die_once(monkeypatch, store, "accept")
    with pytest.raises(Killed):
        send()
    assert store.draft_turns(sender_hash) == []
    assert store.count_month("service_messages", now=NOW) == 0
    assert send() == 200
    assert store.draft_turns(sender_hash) == ["lunch please"]
    assert store.count_month("service_messages", now=NOW) == 1
    assert len(backend.list("inbox")) == 1 and len(graph.calls) == 1


@pytest.mark.parametrize("separate_connections", [False, True])
def test_concurrent_duplicates_at_the_cap_accept_exactly_once(tmp_path, separate_connections):
    config, store, backend, _, graph = make(tmp_path, owner_messages_per_day=1)
    stores = [AliveStore(config.state_dir) if separate_connections else store
              for _ in range(8)]
    headers, raw = signed()
    barrier, statuses = threading.Barrier(len(stores)), []

    def deliver(own):
        barrier.wait()
        statuses.append(webhook.handle_request(
            "POST", headers, raw, config=config, store=own, backend=backend,
            transport=WhatsAppCloudTransport(config, store=own, http_client=graph),
            now=NOW)[0])

    threads = [threading.Thread(target=deliver, args=(s,)) for s in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert statuses == [200] * 8
    assert store.count_today("envelopes", now=NOW) == 1
    assert store.count_today("not_stored", now=NOW) == 0
    assert len(backend.list("inbox")) == 1 and len(graph.calls) == 1
