"""Cloudflare Worker core: local D1/R2 doubles, fake Meta HTTP.

Run: PYTHONPATH=src python -m pytest tests/test_e_cloudflare_worker.py -q

These tests drive the REAL policy (``alive.webhook._decide``), the REAL D1
store module and the REAL async transport against a SQLite-backed D1 double
(modeled on tests/test_e_d1_inbox.py's double, with accurate ``changes``
accounting via ``Connection.total_changes``) and an in-memory R2 double.
They prove the local contract — atomic acceptance, duplicate safety under
concurrency, crash recovery at every boundary, caps, purge, reminder
firing, and the laptop review flow consuming Cloudflare-produced envelopes.
They do NOT prove workerd/Pyodide execution, real D1/R2 semantics, Meta
delivery or pricing: the Pyodide bundle host is unreachable in-sandbox
(see reports/RPT-E-d1-workers-emulator-20261215.md), and no account,
deployment or real message is involved.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from alive import envelope as envelope_mod
from alive.cf_outbox import flush as cf_flush
from alive.cf_r2 import (
    InMemoryR2Bucket,
    R2ConditionalPutUnsupported,
    R2ObjectConflict,
    R2SyncBackend,
)
from alive.cf_store import CFStore, SCHEMA_SQL, AcceptancePlan
from alive.cf_transport import CFWhatsAppTransport
from alive.cf_worker import (
    CFDeps,
    CFLogger,
    config_from_env,
    deps_from_env,
    handle_scheduled,
    handle_webhook,
)
from alive.config import AliveConfig, AliveConfigError
from assistant import alive_sync

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
OWNER = "+254711000111"
STRANGER = "+254722000222"
PHONE_ID = "123456"
MAC = "m" * 32
SALT = "y" * 16
ROOT = Path(__file__).resolve().parent.parent


def run(coro):
    return asyncio.run(coro)


# --- D1 double (binding-shaped; documented D1 batch semantics) -----------------


class Statement:
    def __init__(self, db, sql, params=()):
        self.db, self.sql, self.params = db, sql, params

    def bind(self, *params):
        return Statement(self.db, self.sql, params)

    async def run(self):
        with self.db.lock:
            return self.db.execute(self)


class D1Double:
    """SQLite-backed double: batch() is one transaction (savepoint),
    ``changes`` is exact, results can be lost after commit."""

    def __init__(self, path=":memory:"):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None,
                                  check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.fail_at = None
        self.lose_result = False

    def prepare(self, sql):
        assert not sql.lstrip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK"))
        return Statement(self, sql)

    def execute(self, statement):
        before = self.db.total_changes
        cursor = self.db.execute(statement.sql, statement.params)
        rows = [dict(r) for r in cursor.fetchall()] if cursor.description else []
        changes = self.db.total_changes - before
        return {"success": True, "results": rows, "meta": {"changes": changes}}

    async def batch(self, statements):
        with self.lock:
            self.db.execute("SAVEPOINT fake_d1_batch")
            try:
                result = []
                for index, statement in enumerate(statements):
                    if index == self.fail_at:
                        raise OSError("injected statement failure")
                    result.append(self.execute(statement))
                self.db.execute("RELEASE fake_d1_batch")
            except Exception:
                self.db.execute("ROLLBACK TO fake_d1_batch")
                self.db.execute("RELEASE fake_d1_batch")
                raise
            if self.lose_result:
                raise TimeoutError("injected lost commit response")
            return result

    def scalar(self, sql, params=()):
        with self.lock:
            row = self.db.execute(sql, params).fetchone()
            return row[0] if row else None

    def rows(self, sql, params=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, params).fetchall()]


# --- laptop-side sync adapter over the same bucket dict -------------------------


class SyncDictBackend:
    """Sync surface (alive_sync) over the InMemoryR2Bucket dict — stands in
    for the laptop's rclone remote pointed at the same R2 bucket."""

    def __init__(self, bucket: InMemoryR2Bucket):
        self.bucket = bucket

    def put(self, prefix, name, data):
        self.bucket.data[f"{prefix}/{name}"] = bytes(data)

    def get(self, prefix, name):
        try:
            return self.bucket.data[f"{prefix}/{name}"]
        except KeyError as exc:
            raise OSError(f"no object {prefix}/{name}") from exc

    def list(self, prefix):
        out = []
        for key in self.bucket.data:
            if key.startswith(f"{prefix}/"):
                out.append(key[len(prefix) + 1:])
        return sorted(out)

    def delete(self, prefix, name):
        return self.bucket.data.pop(f"{prefix}/{name}", None) is not None


class CloudQueueStub:
    """The laptop approval sink alive_sync expects."""

    class _Store:
        def __init__(self):
            self.jobs = []

        def list_cloud_jobs(self, limit=1000):
            return list(self.jobs)

    def __init__(self):
        self.store = self._Store()
        self.enqueued = []

    def enqueue_external(self, *, action, description, payload):
        self.enqueued.append((action, description, payload))
        job_id = len(self.store.jobs) + 1
        self.store.jobs.append({
            "id": job_id, "kind": "external_action",
            "payload_json": json.dumps(payload),
        })
        return job_id


class FakeMetaHTTP:
    """Async http_client double with scriptable failures."""

    def __init__(self):
        self.calls = []
        self.failures = []  # exceptions (or callables) raised on next calls
        self.status_sequence = []  # (status, payload) returned on next calls
        self.lock = threading.Lock()

    async def __call__(self, method, url, headers, body):
        with self.lock:
            self.calls.append((method, url, dict(headers), dict(body)))
            n = len(self.calls)
            failure = self.failures.pop(0) if self.failures else None
            status_pair = self.status_sequence.pop(0) if self.status_sequence else None
        if failure is not None:
            raise failure
        if status_pair is not None:
            return status_pair
        return 200, {"messages": [{"id": f"wamid.out{n}"}]}

    @property
    def texts(self):
        return [c[3].get("text", {}).get("body") for c in self.calls]


def make_config(tmp_path, **overrides) -> AliveConfig:
    kwargs = dict(
        mac_key=MAC, from_hash_salt=SALT, owner_e164=OWNER,
        wa_phone_number_id=PHONE_ID, wa_token="wa-token",
        wa_app_secret="secret", verify_token="verify-me",
        state_dir=Path(tmp_path) / "state",
    )
    kwargs.update(overrides)
    return AliveConfig(**kwargs)


def make_deps(tmp_path, *, db_path=None, bucket=None, http=None,
              logger=None, **config_overrides):
    db = D1Double(str(db_path) if db_path else ":memory:")
    bucket = bucket or InMemoryR2Bucket()
    http = http or FakeMetaHTTP()
    logs = []
    if logger is None:
        def logger(event, level="info", **detail):
            logs.append({"event": event, "level": level, **detail})
    config = make_config(tmp_path, **config_overrides)
    store = CFStore(db)
    run(store.initialize())
    deps = CFDeps(
        config=config, store=store, backend=R2SyncBackend(bucket),
        transport=CFWhatsAppTransport(config, store=store, http_client=http,
                                      logger=logger),
        logger=logger)
    return SimpleNamespace(deps=deps, db=db, bucket=bucket, http=http, logs=logs)


def payload(ts, *, sender=OWNER, mid="wamid.in1", text="Hello there",
            phone=PHONE_ID, mtype="text"):
    message = {"from": sender[1:], "id": mid, "timestamp": str(int(ts.timestamp())),
               "type": mtype}
    if mtype == "text":
        message["text"] = {"body": text}
    else:
        message["image"] = {"id": "media-1", "mime_type": "image/jpeg"}
    return {"object": "whatsapp_business_account", "entry": [{"id": "waba", "changes": [
        {"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "254700000000",
                         "phone_number_id": phone},
            "contacts": [{"profile": {"name": "Owner"}, "wa_id": OWNER[1:]}],
            "messages": [message]}}]}]}


def post(deps, payload_dict, *, now=NOW, secret="secret", sign=True):
    raw = json.dumps(payload_dict).encode()
    headers = {}
    if sign:
        sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        headers["X-Hub-Signature-256"] = "sha256=" + sig
    return run(handle_webhook("POST", headers, raw, deps=deps, now=now))


def scheduled(deps, now=NOW):
    return run(handle_scheduled(deps, now=now))


def laptop_config(tmp_path) -> alive_sync.AliveSyncConfig:
    return alive_sync.AliveSyncConfig(
        state_dir=Path(tmp_path) / "laptop-state", mac_key=MAC,
        from_hash_salt=SALT, owner_e164=OWNER)


def laptop_ingest(env, tmp_path, now=NOW):
    backend = SyncDictBackend(env.bucket)
    state = alive_sync.AliveSyncState(Path(tmp_path) / "laptop-state")
    queue = CloudQueueStub()
    result = alive_sync.ingest(backend, queue, laptop_config(tmp_path), state, now=now)
    return result, queue, state


def inbox_names(env):
    return sorted(k for k in env.bucket.data if k.startswith("inbox/"))


# --- webhook gatekeeping ---------------------------------------------------------


def test_hub_verify_signature_and_size_gates(tmp_path):
    env = make_deps(tmp_path)
    ok = run(handle_webhook(
        "GET", {}, b"", deps=env.deps, now=NOW,
        query={"hub.mode": "subscribe", "hub.verify_token": "verify-me",
               "hub.challenge": "42"}))
    assert ok == (200, b"42")
    refused = run(handle_webhook(
        "GET", {}, b"", deps=env.deps, now=NOW,
        query={"hub.mode": "subscribe", "hub.verify_token": "\x00",
               "hub.challenge": "42"}))
    assert refused[0] == 403

    # bad signature: nothing parsed, nothing stored, no packet to Meta
    status, _ = post(env.deps, payload(NOW), sign=False)
    assert status == 403
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 0
    assert env.http.calls == []

    # oversize refuses before signature work
    small = make_deps(tmp_path, max_body_bytes=64)
    status, _ = post(small.deps, payload(NOW))
    assert status == 413

    # wrong phone number id: answered 200 (Meta must not retry) but ignored
    status, _ = post(env.deps, payload(NOW, phone="999999"))
    assert status == 200
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 0


# --- owner happy path + laptop review flow ----------------------------------------


def test_owner_instruction_end_to_end_and_laptop_review(tmp_path):
    env = make_deps(tmp_path)
    status, body = post(env.deps, payload(NOW, text="remind me about the lab report"))
    assert (status, body) == (200, b"EVENT_RECEIVED")
    # exactly one in-window reply, addressed to the owner, spending nothing paid
    assert len(env.http.calls) == 1
    sent_body = env.http.calls[0][3]
    assert sent_body["to"] == OWNER and sent_body["type"] == "text"
    assert "queued #1" in sent_body["text"]["body"]
    # durable records: dedup, terminal outbox (recipient/body blanked), envelope pushed
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 1
    row = env.db.rows("SELECT state, recipient, body, wamid FROM outbox")[0]
    assert row["state"] == "sent" and row["recipient"] == "" and row["body"] == ""
    assert row["wamid"] == "wamid.out1"
    names = inbox_names(env)
    assert len(names) == 1
    envelope, error = envelope_mod.load_verified(
        names[0].split("/", 1)[1], env.bucket.data[names[0]], MAC)
    assert error is None and envelope["kind"] == "instruction"
    # logs carry no message body and no raw numbers
    assert all("lab report" not in json.dumps(entry) for entry in env.logs)
    assert all(OWNER not in json.dumps(entry) and OWNER[1:] not in json.dumps(entry)
               for entry in env.logs)

    # laptop: instruction lands awaiting_approval via enqueue_external, once
    result, queue, state = laptop_ingest(env, tmp_path)
    assert len(result.queued) == 1 and not result.proposals and not result.quarantined
    action, _description, queued_payload = queue.enqueued[0]
    assert action == "alive_inbox"
    assert queued_payload["trusted"] is False
    assert queued_payload["alive_envelope"]["kind"] == "instruction"
    state.close()
    result2, queue2, state2 = laptop_ingest(env, tmp_path)
    assert result2.queued == [] and queue2.enqueued == []
    state2.close()


def test_duplicate_sequential_and_conflicting_payload(tmp_path):
    env = make_deps(tmp_path)
    assert post(env.deps, payload(NOW))[0] == 200
    assert post(env.deps, payload(NOW))[0] == 200  # Meta retry: duplicate
    assert len(inbox_names(env)) == 1
    assert len(env.http.calls) == 1
    # same wamid, different authenticated content: 503, nothing new kept/sent
    status, _ = post(env.deps, payload(NOW, text="tampered"))
    assert status == 503
    assert len(inbox_names(env)) == 1
    assert len(env.http.calls) == 1
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 1


# --- crashes at every boundary ------------------------------------------------------


@pytest.mark.parametrize("fail_at", [0, 2, 5])
def test_batch_failure_rolls_back_everything_then_retry_succeeds(tmp_path, fail_at):
    env = make_deps(tmp_path)
    env.db.fail_at = fail_at
    status, _ = post(env.deps, payload(NOW))
    assert status == 503  # never ACK what we did not keep
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 0
    assert env.db.scalar("SELECT COUNT(*) FROM outbox") == 0
    assert env.db.scalar("SELECT COUNT(*) FROM counters") == 0
    assert inbox_names(env) == []
    assert env.http.calls == []
    env.db.fail_at = None
    assert post(env.deps, payload(NOW))[0] == 200
    assert len(inbox_names(env)) == 1
    assert len(env.http.calls) == 1


def test_lost_batch_response_retry_finishes_without_duplicate(tmp_path):
    env = make_deps(tmp_path)
    env.db.lose_result = True  # batch commits, response is lost -> ambiguous
    assert post(env.deps, payload(NOW))[0] == 503
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 1  # it did commit
    env.db.lose_result = False
    assert post(env.deps, payload(NOW))[0] == 200  # duplicate-safe replay
    assert len(inbox_names(env)) == 1
    assert len(env.http.calls) == 1  # reply sent exactly once, on the replay


def test_crash_between_puts_sweep_pushes_envelope(tmp_path):
    env = make_deps(tmp_path)
    env.bucket.fail_puts = 1  # first R2 put dies (pre-commit? no: post-commit push)
    assert post(env.deps, payload(NOW))[0] == 200  # deferred, not failed
    assert inbox_names(env) == []
    row = env.db.rows("SELECT pushed_at, push_error FROM inbox_envelopes")[0]
    assert row["pushed_at"] is None and row["push_error"] is None
    assert len(env.http.calls) == 1  # reply still went out
    result = scheduled(env.deps)
    assert result["staged"]["pushed"] == 1
    assert len(inbox_names(env)) == 1


def test_ambiguous_reply_outcome_never_resent(tmp_path):
    env = make_deps(tmp_path)
    env.http.failures = [TimeoutError("timed out")]
    assert post(env.deps, payload(NOW))[0] == 200
    row = env.db.rows("SELECT state, reason FROM outbox")[0]
    assert row["state"] == "unknown" and row["reason"] == "ambiguous"
    assert env.db.scalar("SELECT COUNT(*) FROM reply_attempts") == 1  # spend consumed
    # Meta retry + scheduled sweep: finished via _finish_committed/flush, no resend
    assert post(env.deps, payload(NOW))[0] == 200
    scheduled(env.deps, now=NOW + timedelta(minutes=5))
    assert len(env.http.calls) == 1
    assert len(inbox_names(env)) == 1


def test_retryable_reply_backoff_then_sent(tmp_path):
    env = make_deps(tmp_path)
    env.http.failures = [ConnectionRefusedError("refused")]
    assert post(env.deps, payload(NOW))[0] == 200
    row = env.db.rows("SELECT state, attempts, next_attempt_at FROM outbox")[0]
    assert row["state"] == "pending" and row["attempts"] == 1
    scheduled(env.deps, now=NOW + timedelta(seconds=10))
    assert len(env.http.calls) == 1  # backoff (30s) not yet due
    scheduled(env.deps, now=NOW + timedelta(seconds=31))
    assert len(env.http.calls) == 2
    assert env.db.scalar("SELECT state FROM outbox") == "sent"


def test_window_expiry_makes_pending_reply_dead(tmp_path):
    env = make_deps(tmp_path)
    env.http.failures = [ConnectionRefusedError("refused")]
    assert post(env.deps, payload(NOW))[0] == 200
    result = scheduled(env.deps, now=NOW + timedelta(hours=25))
    assert result["status"] == "ok"
    row = env.db.rows("SELECT state, reason FROM outbox")[0]
    assert row["state"] == "dead" and row["reason"] == "window_closed"
    assert len(env.http.calls) == 1  # no packet after the window closed


def test_real_process_death_after_commit_recovers_on_sweep(tmp_path):
    """A child process commits the D1 batch then dies hard (os._exit)
    before pushing anything; the parent sweep must finish the job from
    D1+R2 state alone."""
    db_path = tmp_path / "alive.sqlite3"
    bucket_dir = tmp_path / "bucket"
    script = tmp_path / "crash_child.py"
    script.write_text(_CHILD_SCRIPT)
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"),
               CHILD_DB=str(db_path), CHILD_BUCKET=str(bucket_dir),
               CHILD_STATE=str(tmp_path / "child-state"))
    proc = subprocess.run([sys.executable, str(script)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 3, proc.stderr
    # parent: fresh deps over the same files
    envp = make_deps(tmp_path, db_path=db_path,
                     bucket=_DirBucket(bucket_dir))
    assert envp.db.scalar("SELECT COUNT(*) FROM seen") == 1
    assert _DirBucket(bucket_dir).data == {}  # nothing was pushed pre-crash
    result = scheduled(envp.deps)
    assert result["staged"]["pushed"] == 1
    assert len(inbox_names(envp)) == 1
    assert len(envp.http.calls) == 1  # reply delivered by the sweep, once
    assert envp.db.scalar("SELECT state FROM outbox") == "sent"


class _DirBucket:
    """File-backed bucket with the R2 binding surface (subprocess test)."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.data = {}
        for path in self.root.rglob("*"):
            if path.is_file():
                self.data[str(path.relative_to(self.root))] = path.read_bytes()

    def _persist(self):
        for key, data in self.data.items():
            dest = self.root / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

    async def head(self, key):
        return _obj(key, self.data[key]) if key in self.data else None

    async def get(self, key, options=None):
        return _obj(key, self.data[key]) if key in self.data else None

    async def put(self, key, value, options=None):
        only_if = options.get("onlyIf") if isinstance(options, dict) else None
        if isinstance(only_if, dict) and only_if.get("etagDoesNotMatch") == "*" and key in self.data:
            return None
            return None
        self.data[key] = bytes(value)
        self._persist()
        return _obj(key, self.data[key])

    async def list(self, options=None):
        prefix = (options or {}).get("prefix", "") if isinstance(options, dict) else ""
        keys = sorted(k for k in self.data if k.startswith(prefix))
        return {"objects": [_obj(k, self.data[k]) for k in keys],
                "truncated": False, "cursor": None}


def _obj(key, data):
    return SimpleNamespace(key=key, _data=data,
                           arrayBuffer=lambda: _await(data))


async def _await(value):
    return value


_CHILD_SCRIPT = r'''
import asyncio, hashlib, hmac, json, os, sqlite3, threading
from datetime import UTC, datetime
from pathlib import Path

from alive.cf_r2 import R2SyncBackend
from alive.cf_store import CFStore
from alive.cf_transport import CFWhatsAppTransport
from alive.cf_worker import CFDeps, handle_webhook
from alive.config import AliveConfig

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
OWNER = "+254711000111"

class Statement:
    def __init__(self, db, sql, params=()):
        self.db, self.sql, self.params = db, sql, params
    def bind(self, *p): return Statement(self.db, self.sql, p)
    async def run(self): return self.db.execute(self)

class D1Double:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
    def prepare(self, sql): return Statement(self, sql)
    def execute(self, statement):
        before = self.db.total_changes
        cursor = self.db.execute(statement.sql, statement.params)
        rows = [dict(r) for r in cursor.fetchall()] if cursor.description else []
        return {"success": True, "results": rows,
                "meta": {"changes": self.db.total_changes - before}}
    async def batch(self, statements):
        self.db.execute("SAVEPOINT b")
        try:
            out = [self.execute(s) for s in statements]
            self.db.execute("RELEASE b")
            return out
        except Exception:
            self.db.execute("ROLLBACK TO b"); self.db.execute("RELEASE b"); raise

def _obj(key, data):
    async def ab(): return data
    return type("O", (), {"key": key, "arrayBuffer": ab})()

class DirBucket:
    def __init__(self, root):
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)
        self.data = {str(p.relative_to(self.root)): p.read_bytes()
                     for p in self.root.rglob("*") if p.is_file()}
    async def head(self, key): return _obj(key, self.data[key]) if key in self.data else None
    async def get(self, key, options=None): return _obj(key, self.data[key]) if key in self.data else None
    async def put(self, key, value, options=None):
        only_if = options.get("onlyIf") if isinstance(options, dict) else None
        if isinstance(only_if, dict) and only_if.get("etagDoesNotMatch") == "*" and key in self.data:
            return None
            return None
        self.data[key] = bytes(value)
        dest = self.root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(bytes(value))
        return _obj(key, bytes(value))
    async def list(self, options=None):
        prefix = (options or {}).get("prefix", "") if isinstance(options, dict) else ""
        return {"objects": [_obj(k, self.data[k]) for k in sorted(self.data) if k.startswith(prefix)],
                "truncated": False, "cursor": None}

async def http(method, url, headers, body):
    return 200, {"messages": [{"id": "wamid.child"}]}

config = AliveConfig(mac_key="m" * 32, from_hash_salt="y" * 16, owner_e164=OWNER,
                     wa_phone_number_id="123456", wa_token="t", wa_app_secret="secret",
                     verify_token="v", state_dir=Path(os.environ["CHILD_STATE"]))
store = CFStore(D1Double(os.environ["CHILD_DB"]))
deps = CFDeps(config=config, store=store,
              backend=R2SyncBackend(DirBucket(os.environ["CHILD_BUCKET"])),
              transport=CFWhatsAppTransport(config, store=store, http_client=http,
                                            logger=lambda *a, **k: None),
              logger=lambda *a, **k: None)

async def main():
    await store.initialize()
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "w", "changes": [
        {"field": "messages", "value": {"messaging_product": "whatsapp",
         "metadata": {"phone_number_id": "123456"},
         "contacts": [{"profile": {"name": "O"}, "wa_id": "254711000111"}],
         "messages": [{"from": "254711000111", "id": "wamid.crash1",
                       "timestamp": str(int(NOW.timestamp())), "type": "text",
                       "text": {"body": "survive me"}}]}}]}]}
    raw = json.dumps(payload).encode()
    sig = hmac.new(b"secret", raw, hashlib.sha256).hexdigest()
    # Die hard at the post-commit boundary: batch committed, nothing pushed/sent.
    import alive.cf_worker as cw
    def boom(*a, **k):
        os._exit(3)
    cw._finish_committed = boom
    await handle_webhook("POST", {"X-Hub-Signature-256": "sha256=" + sig}, raw,
                         deps=deps, now=NOW)

asyncio.run(main())
'''


# --- concurrency ---------------------------------------------------------------------


def test_concurrent_duplicates_eight_threads(tmp_path):
    db_path = tmp_path / "shared.sqlite3"
    bucket = InMemoryR2Bucket()
    http = FakeMetaHTTP()
    logs = []
    log_lock = threading.Lock()

    def logger(event, level="info", **detail):
        with log_lock:
            logs.append(event)

    errors = []

    def worker():
        try:
            env = make_deps(tmp_path, db_path=db_path, bucket=bucket,
                            http=http, logger=logger)
            status, _ = post(env.deps, payload(NOW))
            assert status == 200
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert len([k for k in bucket.data if k.startswith("inbox/")]) == 1
    assert len(http.calls) == 1  # one reply despite 8 concurrent copies
    env = make_deps(tmp_path, db_path=db_path, bucket=bucket, http=http)
    assert env.db.scalar("SELECT COUNT(*) FROM seen") == 1
    assert env.db.scalar("SELECT COUNT(*) FROM outbox WHERE state='sent'") == 1
    # Sequence numbers are pre-allocated per attempt before the acceptance
    # batch (envelope bytes contain the seq), so losing duplicates waste
    # numbers: gaps are legitimate, reuse is not. The invariant is exactly
    # one stored envelope whose seq matches the one in its R2 object name.
    stored_seq = env.db.scalar("SELECT seq FROM inbox_envelopes")
    assert stored_seq is not None and int(stored_seq) >= 1
    (object_key,) = [k for k in bucket.data if k.startswith("inbox/")]
    name_seq = int(object_key.split("/", 1)[1].split("_")[1])
    assert name_seq == int(stored_seq)


def test_concurrent_distinct_messages_unique_seqs(tmp_path):
    db_path = tmp_path / "shared2.sqlite3"
    bucket = InMemoryR2Bucket()
    http = FakeMetaHTTP()
    errors = []

    def worker(i):
        try:
            env = make_deps(tmp_path, db_path=db_path, bucket=bucket, http=http)
            status, _ = post(env.deps, payload(
                NOW, mid=f"wamid.distinct{i}", text=f"message {i}"))
            assert status == 200
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert len([k for k in bucket.data if k.startswith("inbox/")]) == 6
    assert len(http.calls) == 6
    env = make_deps(tmp_path, db_path=db_path, bucket=bucket, http=http)
    seqs = [r["seq"] for r in env.db.rows("SELECT seq FROM inbox_envelopes ORDER BY seq")]
    assert len(set(seqs)) == 6  # pre-allocated sequences never reused


# --- review regressions: conditional R2 put + losing-plan side effects -----------------


def test_put_once_concurrent_conditional_create_single_winner():
    """Two concurrent put_once calls with different bytes under one key:
    the atomic `onlyIf: {etagDoesNotMatch: "*"}` create admits exactly one;
    the loser gets a conflict and the stored bytes are the winner's."""
    bucket = InMemoryR2Bucket()
    backend = R2SyncBackend(bucket)

    async def race():
        return await asyncio.gather(
            backend.put_once("inbox", "x.json", b"one"),
            backend.put_once("inbox", "x.json", b"two"),
            return_exceptions=True)

    results = run(race())
    assert sum(r is None for r in results) == 1
    assert sum(isinstance(r, R2ObjectConflict) for r in results) == 1
    winner = b"one" if results[0] is None else b"two"
    assert bucket.data["inbox/x.json"] == winner
    # idempotent replay of the winner's bytes still succeeds
    run(backend.put_once("inbox", "x.json", winner))


def test_put_once_fails_closed_when_binding_rejects_options():
    """A binding that rejects the options argument (TypeError) must fail
    closed — never fall back to an unconditional put that could overwrite
    a competing writer."""

    class OptionsRejectingBucket:
        def __init__(self):
            self.data = {}
            self.put_calls = []

        async def head(self, key):
            return None

        async def get(self, key, options=None):
            return None

        async def put(self, key, value, options=None):
            self.put_calls.append(options)
            if options is not None:
                raise TypeError("put: options unsupported")
            self.data[key] = bytes(value)
            return object()

    bucket = OptionsRejectingBucket()
    backend = R2SyncBackend(bucket)
    with pytest.raises(R2ConditionalPutUnsupported):
        run(backend.put_once("inbox", "x.json", b"payload"))
    assert bucket.data == {}  # nothing written
    assert bucket.put_calls == [{"onlyIf": {"etagDoesNotMatch": "*"}}]


def _acceptance_plan(mid, fingerprint, *, hostile=False):
    """A plan touching every side-effect table. The hostile twin carries
    sentinel values that must never become durable."""
    marker = "HOSTILE" if hostile else "winner"
    return AcceptancePlan(
        message_id=mid,
        fingerprint=fingerprint,
        now_iso=NOW.isoformat(),
        counter_increments=[("2026-12-22", "T0", "envelopes", 7 if hostile else 1)],
        month_increments=[("2026-12", "service_replies", 3 if hostile else 1)],
        window=(f"hash-{marker}", f"stamp-{marker}", 9999 if hostile else 100),
        kv_writes=[("clock_suspect", marker), ("stranger_state", marker)],
        draft_appends=[(f"hash-{marker}", mid, 1, "2026-12-22T12:00:00Z")],
        draft_resets=[(f"hash-{marker}", mid, "2026-12-22T12:00:00Z")],
        never_hits=[(f"hash-{marker}", "wipe", "2026-12-22T12:00:00Z", mid)],
        envelope=(f"{marker}.json", "AAA=", "instruction", 42 if hostile else 1),
        reply=(OWNER, f"reply-{marker}"),
        reply_requires_envelope=True,
    )


def test_losing_conflicting_plan_applies_no_side_effects(tmp_path):
    """Review regression: a second AcceptancePlan for the same message id
    with a different fingerprint (both requests passed the initial seen
    lookup) must commit NOTHING — kv, counters, windows, drafts, never
    hits, envelope and reply all stay the winner's."""
    env = make_deps(tmp_path)
    store = env.deps.store
    first = run(store.accept_batch(_acceptance_plan("wamid.race", "fp-winner")))
    assert first.created and first.envelope_created and first.reply_created

    second = run(store.accept_batch(
        _acceptance_plan("wamid.race", "fp-hostile", hostile=True)))
    assert not second.created and not second.envelope_created
    assert not second.reply_created
    assert second.fingerprint == "fp-winner"

    def scalar(sql, params=()):
        return env.db.scalar(sql, params)

    assert scalar("SELECT value FROM kv WHERE key='clock_suspect'") == "winner"
    assert scalar("SELECT value FROM kv WHERE key='stranger_state'") == "winner"
    assert scalar("SELECT n FROM counters WHERE key='envelopes'") == 1
    assert scalar("SELECT n FROM month_counters WHERE key='service_replies'") == 1
    assert scalar("SELECT epoch FROM service_windows WHERE sender_hash='hash-winner'") == 100
    assert scalar("SELECT COUNT(*) FROM service_windows WHERE sender_hash='hash-HOSTILE'") == 0
    assert scalar("SELECT COUNT(*) FROM drafts_ledger") == 1
    assert scalar("SELECT COUNT(*) FROM drafts_ledger WHERE sender_hash='hash-HOSTILE'") == 0
    assert scalar("SELECT COUNT(*) FROM draft_resets WHERE sender_hash='hash-HOSTILE'") == 0
    assert scalar("SELECT COUNT(*) FROM never_list_hits WHERE sender_hash='hash-HOSTILE'") == 0
    assert scalar("SELECT COUNT(*) FROM inbox_envelopes") == 1
    assert scalar("SELECT name FROM inbox_envelopes") == "winner.json"
    assert scalar("SELECT COUNT(*) FROM outbox") == 1
    assert scalar("SELECT body FROM outbox") == "reply-winner"
    assert scalar("SELECT fingerprint FROM seen WHERE id='wamid.race'") == "fp-winner"


def test_duplicate_identical_plan_applies_effects_once(tmp_path):
    """Same fingerprint replay: created=False, and the winner's counters,
    kv, window, envelope and reply are not applied a second time."""
    env = make_deps(tmp_path)
    store = env.deps.store
    plan = _acceptance_plan("wamid.dupe", "fp-same")
    first = run(store.accept_batch(plan))
    assert first.created
    replay = run(store.accept_batch(plan))
    assert not replay.created and replay.fingerprint == "fp-same"
    assert not replay.envelope_created and not replay.reply_created
    assert env.db.scalar("SELECT n FROM counters WHERE key='envelopes'") == 1
    assert env.db.scalar("SELECT n FROM month_counters WHERE key='service_replies'") == 1
    assert env.db.scalar("SELECT COUNT(*) FROM inbox_envelopes") == 1
    assert env.db.scalar("SELECT COUNT(*) FROM outbox") == 1
    assert env.db.scalar("SELECT COUNT(*) FROM drafts_ledger") == 1


# --- caps & spending -------------------------------------------------------------------


def test_owner_day_cap_counts_and_notifies_once(tmp_path):
    env = make_deps(tmp_path, owner_messages_per_day=2)
    for i in range(3):
        assert post(env.deps, payload(NOW, mid=f"wamid.cap{i}", text=f"m{i}"))[0] == 200
    assert len(inbox_names(env)) == 2  # third message not stored as envelope
    texts = env.http.texts
    assert len(texts) == 3
    assert "not able to take more" in texts[2]  # the once-daily honest notice
    assert env.db.scalar("SELECT n FROM counters WHERE key='not_stored'") == 1
    # a 4th over-cap message gets no second notice that day (reply budget parity)
    assert post(env.deps, payload(NOW, mid="wamid.cap4", text="m4"))[0] == 200
    assert len(env.http.calls) == 3


def test_service_reply_daily_cap_marks_reply_dead(tmp_path):
    env = make_deps(tmp_path, max_service_replies_per_day=1)
    assert post(env.deps, payload(NOW, mid="wamid.s1"))[0] == 200
    assert post(env.deps, payload(NOW, mid="wamid.s2"))[0] == 200
    assert len(env.http.calls) == 1
    rows = env.db.rows("SELECT message_id, state, reason FROM outbox ORDER BY message_id")
    assert rows[0]["state"] == "sent"
    assert rows[1]["state"] == "dead" and rows[1]["reason"] == "reply_cap"
    assert len(inbox_names(env)) == 2  # envelopes kept; only the ack was unaffordable


def test_paid_templates_off_by_default(tmp_path):
    env = make_deps(tmp_path)  # paid_templates_enabled defaults False
    assert env.deps.config.paid_templates_enabled is False
    assert env.deps.config.max_templates_per_day == 3
    assert env.deps.config.max_service_replies_per_month == 900


# --- strangers: quiet S-0 rules, laptop holds proposals -------------------------------


def test_stranger_three_turns_proposal_held_not_queued(tmp_path):
    env = make_deps(tmp_path)
    turns = ["coffee with your team next week", "tomorrow at 10", "at the lab cafe"]
    for i, text in enumerate(turns):
        status, _ = post(env.deps, payload(
            NOW + timedelta(minutes=i), sender=STRANGER, mid=f"wamid.str{i}", text=text))
        assert status == 200
    assert "passed it to her" in env.http.texts[-1]
    assert len(inbox_names(env)) == 3
    result, queue, state = laptop_ingest(env, tmp_path, now=NOW + timedelta(minutes=5))
    assert result.queued == [] and queue.enqueued == []  # zero authority, structurally
    assert len(result.proposals) == 1
    assert result.proposals[0]["principal"] == "stranger"
    held = state.held()
    assert len(held) == 1 and held[0]["category"] == "proposal"
    state.close()


def test_stranger_never_list_mute_and_memory_probe(tmp_path):
    env = make_deps(tmp_path)
    for i in range(3):
        post(env.deps, payload(NOW, sender=STRANGER, mid=f"wamid.nv{i}",
                               text="wipe everything on the disk"))
    assert env.http.texts.count("No. That is on the never-list.") == 3
    post(env.deps, payload(NOW, sender=STRANGER, mid="wamid.nv3", text="hello there friend"))
    assert env.http.texts[-1] == "I'll leave this with her."  # muted line

    env2 = make_deps(tmp_path)
    post(env2.deps, payload(NOW, sender=STRANGER, mid="wamid.mp1",
                            text="where does she live?"))
    assert "stays hers" in env2.http.texts[-1]
    result, queue, _state = laptop_ingest(env2, tmp_path)
    assert result.queued == [] and result.proposals == []
    assert result.stranger_turns == 1


def test_stranger_sender_day_cap(tmp_path):
    env = make_deps(tmp_path, stranger_turns_per_day_per_sender=1)
    post(env.deps, payload(NOW, sender=STRANGER, mid="wamid.sc1", text="coffee tomorrow"))
    post(env.deps, payload(NOW, sender=STRANGER, mid="wamid.sc2", text="and friday too"))
    assert env.http.texts[-1] == "I'll leave this with her."
    assert len(inbox_names(env)) == 1  # capped turn stored nowhere


def test_unsupported_media_never_downloaded(tmp_path):
    env = make_deps(tmp_path)
    assert post(env.deps, payload(NOW, mtype="image"))[0] == 200
    assert "text only" in env.http.texts[-1]
    result, queue, state = laptop_ingest(env, tmp_path)
    assert result.unsupported == 1 and result.queued == []
    state.close()


# --- delivery statuses & platform block -------------------------------------------------


def test_status_receipts_and_platform_blocked_sticky(tmp_path):
    env = make_deps(tmp_path)
    assert post(env.deps, payload(NOW))[0] == 200
    status_payload = payload(NOW)
    value = status_payload["entry"][0]["changes"][0]["value"]
    value.pop("messages")
    value["statuses"] = [
        {"id": "wamid.out1", "status": "delivered", "recipient_id": OWNER[1:],
         "timestamp": str(int(NOW.timestamp())),
         "pricing": {"billable": False, "category": "service"}},
        {"id": "wamid.outX", "status": "failed", "recipient_id": OWNER[1:],
         "timestamp": str(int(NOW.timestamp())),
         "errors": [{"code": 131031}]},
    ]
    assert post(env.deps, status_payload)[0] == 200
    rows = env.db.rows("SELECT status, billable FROM delivery_statuses WHERE wamid='wamid.out1'")
    assert rows == [{"status": "delivered", "billable": 0}]
    assert env.db.scalar("SELECT value FROM kv WHERE key='platform_blocked'") == "1"
    calls_before = len(env.http.calls)
    # new owner instruction still queues an envelope (host keeps no authority
    # to act on it) but its reply is dead on arrival: the line is blocked.
    assert post(env.deps, payload(NOW, mid="wamid.after"))[0] == 200
    row = env.db.rows("SELECT state, reason FROM outbox WHERE message_id='wamid.after'")[0]
    assert row["state"] == "dead" and row["reason"] == "platform_blocked"
    assert len(env.http.calls) == calls_before


# --- reminders ------------------------------------------------------------------------


def _export_mirror(env, tmp_path, *, items_hints, generated_days_ago=0):
    """Real laptop export path into the bucket (via the sync adapter)."""
    backend = SyncDictBackend(env.bucket)
    state = alive_sync.AliveSyncState(Path(tmp_path) / "laptop-state")
    config = laptop_config(tmp_path)
    config.remind_hints = items_hints

    class StubStore:
        def list_knocks(self, status=None, limit=100):
            return []

        def list_facts(self, kind=None):
            return [{"id": 7, "text": "call Dr Kamau about lab results",
                     "evidence": json.dumps({"origin": "user-request"})}]

    now = NOW - timedelta(days=generated_days_ago)
    alive_sync.export_commitments(StubStore(), backend, config, state, now=now)
    # export_commitments stamps generated_at with real iso_now(); for the
    # stale test we re-export is unnecessary — tick uses `now` far ahead.
    state.close()
    return backend


def test_reminders_fire_log_and_already_sent_knock(tmp_path):
    env = make_deps(tmp_path, paid_templates_enabled=True)
    t1 = (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    t2 = (NOW - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    _export_mirror(env, tmp_path, items_hints={
        7: {"due": (NOW + timedelta(days=1)).isoformat(), "remind_at": [t2, t1]}})
    result = scheduled(env.deps)
    assert result["reminders"]["sent"] == 2
    templates = [c[3]["template"]["name"] for c in env.http.calls]
    # "call Dr Kamau" selects the meeting template (shared select logic);
    # the second firing for the same commitment is the already-sent knock.
    assert templates[0] == "elaria_meeting_v1"
    assert templates[1] == "elaria_already_sent_knock_v1"
    assert all(c[3]["to"] == OWNER for c in env.http.calls)
    fired = env.db.rows("SELECT status FROM fired ORDER BY remind_at")
    assert [r["status"] for r in fired] == ["sent", "sent"]
    attempts = env.db.rows("SELECT status, attempt_key FROM template_attempts ORDER BY id")
    assert [a["status"] for a in attempts] == ["accepted", "accepted"]
    # reminder logs reached R2 and the laptop can verify them
    backend = SyncDictBackend(env.bucket)
    logs = alive_sync.read_reminder_log(backend, laptop_config(tmp_path))
    assert len(logs) == 2 and all(entry["status"] == "sent" for entry in logs)
    knock = alive_sync.already_sent_knock_for_commitment(
        backend, laptop_config(tmp_path), commitment_id=7, topic="call Dr Kamau")
    assert knock and "Already sent" in knock


def test_reminder_daily_cap_and_crash_unknown(tmp_path):
    env = make_deps(tmp_path, paid_templates_enabled=True, max_templates_per_day=1)
    t1 = (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    t2 = (NOW - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    _export_mirror(env, tmp_path, items_hints={7: {"remind_at": [t2, t1]}})
    result = scheduled(env.deps)
    assert result["reminders"]["sent"] == 1
    assert result["reminders"]["capped"] == 1
    assert len(env.http.calls) == 1  # cap refused before any second packet

    # hard crash mid-send (BaseException): write-ahead row stays pending,
    # the next tick marks it unknown and never resends.
    env2 = make_deps(tmp_path, paid_templates_enabled=True)

    class HardCrash(BaseException):
        pass

    env2.http.failures = [HardCrash()]
    _export_mirror(env2, tmp_path, items_hints={
        7: {"remind_at": [t1]}})
    with pytest.raises(HardCrash):
        run(env2.deps.transport.__class__ and __import__(
            "alive.cf_reminders", fromlist=["tick"]).tick(
            backend=env2.deps.backend, config=env2.deps.config,
            store=env2.deps.store, transport=env2.deps.transport,
            logger=env2.deps.logger, now=NOW))
    assert env2.db.scalar("SELECT status FROM fired") == "pending"
    result2 = scheduled(env2.deps, now=NOW + timedelta(minutes=1))
    assert env2.db.scalar("SELECT status FROM fired") == "unknown"
    assert len(env2.http.calls) == 1  # never resent


def test_stale_mirror_notice_once(tmp_path):
    env = make_deps(tmp_path, paid_templates_enabled=True)
    t1 = (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    _export_mirror(env, tmp_path, items_hints={7: {"remind_at": [t1]}})
    future = NOW + timedelta(days=40)  # mirror now stale (>30d), reminder in grace? no:
    result = scheduled(env.deps, now=future)
    assert result["reminders"]["status"] == "stale"
    assert len(env.http.calls) == 1
    assert env.http.calls[0][3]["template"]["name"] == "mirror_stale_v1"
    scheduled(env.deps, now=future + timedelta(minutes=1))
    assert len(env.http.calls) == 1  # one-shot


def test_heartbeat_and_cron_lease(tmp_path):
    env = make_deps(tmp_path)
    result = scheduled(env.deps)
    assert result["heartbeat"] is True
    backend = SyncDictBackend(env.bucket)
    status = alive_sync.line_status(backend, laptop_config(tmp_path), now=NOW)
    assert status["awake"] is True
    # second pass in the same window: heartbeat not rewritten
    assert scheduled(env.deps, now=NOW + timedelta(minutes=1))["heartbeat"] is False
    # a held lease makes other isolates stand down
    run(env.deps.store.kv_set("cron_lease", str(int((NOW + timedelta(hours=1)).timestamp()))))
    assert scheduled(env.deps, now=NOW + timedelta(minutes=2)) == {"status": "lease_held"}


# --- privacy / purge ----------------------------------------------------------------------


def test_purge_blanks_content_but_never_unpushed(tmp_path):
    env = make_deps(tmp_path)
    post(env.deps, payload(NOW, mid="wamid.p1", text="first secret instruction"))
    # p2's envelope can never reach R2 (puts keep failing): D1 holds the
    # only copy, so purge must not blank it however old it gets.
    env.bucket.fail_puts = 100
    post(env.deps, payload(NOW, mid="wamid.p2", text="unpushed secret"))
    post(env.deps, payload(NOW, sender=STRANGER, mid="wamid.p3", text="coffee tomorrow"))
    assert env.db.scalar("SELECT COUNT(*) FROM drafts_ledger") == 1
    later = NOW + timedelta(hours=80)  # past 72h content retention, within metadata
    scheduled(env.deps, now=later)  # staged step fails (puts down); purge still runs
    rows = {r["message_id"]: r for r in env.db.rows(
        "SELECT message_id, envelope_b64, pushed_at FROM inbox_envelopes")}
    assert rows["wamid.p1"]["envelope_b64"] == ""  # pushed bodies blanked
    assert rows["wamid.p2"]["envelope_b64"] != ""  # unpushed copy is the only copy: kept
    assert rows["wamid.p2"]["pushed_at"] is None
    assert env.db.scalar("SELECT COUNT(*) FROM drafts_ledger") == 0
    # once R2 is back, the sweep pushes it; the next purge blanks the D1 copy
    env.bucket.fail_puts = 0
    scheduled(env.deps, now=later + timedelta(minutes=1))
    assert len([k for k in env.bucket.data if k.startswith("inbox/")]) == 3


# --- config / entrypoint / parity guards ---------------------------------------------------


def test_config_from_env_defaults_and_refusals():
    env = {
        "ALIVE_MAC_KEY": "m" * 32, "ALIVE_FROM_HASH_SALT": "y" * 16,
        "ALIVE_OWNER_E164": OWNER, "ALIVE_WA_PHONE_NUMBER_ID": PHONE_ID,
        "ALIVE_WA_TOKEN": "t", "ALIVE_WA_APP_SECRET": "s",
        "ALIVE_VERIFY_TOKEN": "v",
    }
    config = config_from_env(env)
    assert config.paid_templates_enabled is False
    assert config.max_templates_per_day == 3
    assert config.max_service_replies_per_day == 100
    assert config.max_service_replies_per_month == 900
    with pytest.raises(ValueError):
        config_from_env({**env, "ALIVE_MAX_TEMPLATES_PER_DAY": "three"})
    with pytest.raises(AliveConfigError):  # hard ceiling 10 still applies
        config_from_env({**env, "ALIVE_MAX_TEMPLATES_PER_DAY": "99"})
    with pytest.raises(AliveConfigError):  # fast-lane style hard refusals intact
        config_from_env({**env, "ALIVE_MAC_KEY": "short"})
    with pytest.raises(ValueError, match="DB"):
        deps_from_env({"BUCKET": object()}, http_client=lambda *a: None)
    fake_http = FakeMetaHTTP()
    deps = deps_from_env({**env, "DB": object(), "BUCKET": InMemoryR2Bucket()},
                         http_client=fake_http)
    assert deps.transport is not None


def test_entrypoint_wiring_with_fakes(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "cf_entry", ROOT / "src/alive/cloudflare/entry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = make_deps(tmp_path)
    monkeypatch.setattr(module, "deps_from_env", lambda env_obj: env.deps)

    class FakeRequest:
        method = "POST"
        url = "https://example.invalid/webhook"
        headers = {}

        async def bytes(self):
            return json.dumps(payload(NOW)).encode()

    # sign the fake body correctly
    raw = json.dumps(payload(NOW)).encode()
    sig = hmac.new(b"secret", raw, hashlib.sha256).hexdigest()

    class SignedRequest(FakeRequest):
        headers = {"X-Hub-Signature-256": "sha256=" + sig}

        async def bytes(self):
            return raw

    entry = module.Default()
    entry.env = object()
    response = run(entry.fetch(SignedRequest()))
    assert getattr(response, "status", 200) == 200
    assert len(inbox_names(env)) == 1
    run(entry.scheduled())


def test_migration_sql_matches_store_schema():
    sql = (ROOT / "src/alive/cloudflare/migrations/0001_alive.sql").read_text()
    assert sql == SCHEMA_SQL


def test_meta_error_mapping_parity_with_single_host():
    from alive import transport as single
    from alive import cf_transport as cloud

    cases = [
        (400, {"error": {"code": 131047, "message": "re-engagement"}}),
        (429, {"error": {"code": 4, "message": "throttled"}}),
        (401, {"error": {"code": 190, "message": "bad token"}}),
        (403, {"error": {"code": 131031, "message": "restricted"}}),
        (400, {"error": {"code": 132000, "message": "bad parameter"}}),
        (200, {}),
    ]

    def outcome(fn, status, body):
        try:
            fn(status, body)
            return "ok"
        except Exception as exc:
            return type(exc).__name__

    for status, body in cases:
        assert outcome(single._raise_for_status, status, body) == \
            outcome(cloud.raise_for_status, status, body), (status, body)


def test_cf_import_graph_excludes_sqlite_sms_and_rclone_stacks():
    """The Worker bundle must not drag in the single-host stack (SQLite
    store, urllib transport, rclone sync, SMS/phone-link) — those cannot
    run on Workers and their absence is what keeps this deployment honest
    about the SMS approval separation."""
    proc = subprocess.run(
        [sys.executable, "-c",
         "import alive.cf_worker, sys; "
         "print('\\n'.join(sorted(m for m in sys.modules if m.startswith('alive'))))"],
        cwd=str(ROOT), env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    loaded = set(proc.stdout.splitlines())
    for forbidden in ("alive.store", "alive.transport", "alive.outbox",
                      "alive.sync", "alive.serve", "alive.reminders",
                      "alive.mirror", "assistant.phone_service",
                      "assistant.phone_link"):
        assert forbidden not in loaded, forbidden


def test_cf_sources_have_no_sms_send_path():
    sources = ""
    for path in (ROOT / "src/alive").glob("cf_*.py"):
        sources += path.read_text()
    sources += (ROOT / "src/alive/cloudflare/entry.py").read_text()
    for token in ("phone_service", "phone_link", "send_sms", "PhoneLink",
                  "send_approved", "sms_gateway"):
        assert token not in sources, token


def test_flush_recovers_stale_sending_to_unknown(tmp_path):
    env = make_deps(tmp_path)
    env.http.failures = [ConnectionRefusedError("refused")]
    post(env.deps, payload(NOW))
    # simulate a claim whose worker died mid-send (lease expired)
    run(env.deps.store._run(
        "UPDATE outbox SET state='sending', lease_until=0 WHERE state='pending'"))
    result = run(cf_flush(config=env.deps.config, store=env.deps.store,
                          transport=env.deps.transport, logger=env.deps.logger,
                          now=NOW + timedelta(minutes=5)))
    assert result["recovered_unknown"] == 1
    assert env.db.scalar("SELECT state FROM outbox") == "unknown"
    assert len(env.http.calls) == 1  # interrupted send is never retried
