"""Async D1 state for the Cloudflare deployment of the alive layer.

``alive.store.AliveStore`` is the single-host SQLite store. This module is
its Cloudflare counterpart: the same tables and the same invariants, driven
through D1's ``batch()`` (one SQLite transaction, all-or-nothing) instead of
``BEGIN IMMEDIATE`` on a local file. Workers Python has no persistent
filesystem and no functional threads, so neither the file spool nor the
process lock of ``AliveStore`` can exist there; the *policy* that fills a
plan (``alive.webhook._decide``) is shared verbatim, and this store only
persists the plan atomically.

Acceptance is ONE batch (see ``accept_batch``): attempt-counter increments,
the service-window upsert, concierge draft/never-list ledger rows, the dedup
row, the signed envelope row and the reply outbox row commit together or not
at all. Counters are gated on ``NOT EXISTS seen`` and the envelope/reply on
``NOT EXISTS`` their own rows, so a Meta retry — including one whose first
response was lost after the batch committed — is a no-op rather than a
second spend, envelope or reply. A failed or unconfirmed batch raises
``CFStoreError`` and the webhook answers 503; Meta retries and the replay is
safe (invariant I1: never ACK what was not kept, never keep it twice).

Schema parity: table/column names mirror ``AliveStore`` where the concepts
match. Deliberate differences, each forced by D1 having no interactive
transactions:

* ``seen`` also carries the message ``fingerprint`` (see ``cf_worker``): the
  same wamid arriving with different authenticated content is a conflict,
  surfaced as 503 instead of silently absorbed as a duplicate.
* Concierge drafts are an append-only ledger (``drafts_ledger`` /
  ``draft_resets``, keyed by message id) rather than one JSON blob per
  sender, so concurrent distinct turns cannot clobber each other and a
  replayed append is ignored.
* ``reply_attempts`` / ``template_attempts`` carry a unique ``attempt_key``
  (the outbox message id + claim fence, or the reminder key) so a reserved
  spend is replay-safe; ambiguous Meta outcomes consume the attempt, exactly
  as on the single host.
* ``pending_objects`` is the durable reminder-log outbox (the single host
  uses a ``spool-log`` directory): a row is written *before* the template
  send together with the write-ahead ``fired`` row, and only becomes pushable
  (``ready`` with its final name/bytes) in the same batch that records the
  reminder ``sent``.

No network, no filesystem, no threads here. Every method is async because
every D1 call is.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from .d1_inbox import _changes, _field, _results

SCHEMA_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS seen (
         id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, seen_at TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS inbox_envelopes (
         message_id TEXT PRIMARY KEY, name TEXT NOT NULL, envelope_b64 TEXT NOT NULL,
         kind TEXT NOT NULL, seq INTEGER NOT NULL, accepted_at TEXT NOT NULL,
         pushed_at TEXT, push_error TEXT
       )""",
    """CREATE TABLE IF NOT EXISTS outbox (
         message_id TEXT PRIMARY KEY, recipient TEXT NOT NULL, body TEXT NOT NULL,
         state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
         fence INTEGER NOT NULL DEFAULT 0, lease_until INTEGER NOT NULL DEFAULT 0,
         next_attempt_at TEXT NOT NULL, updated_at TEXT NOT NULL,
         reason TEXT, wamid TEXT
       )""",
    """CREATE TABLE IF NOT EXISTS counters (
         day TEXT NOT NULL, tier TEXT NOT NULL, key TEXT NOT NULL,
         n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, tier, key)
       )""",
    """CREATE TABLE IF NOT EXISTS month_counters (
         month TEXT NOT NULL, key TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
         PRIMARY KEY (month, key)
       )""",
    """CREATE TABLE IF NOT EXISTS service_windows (
         sender_hash TEXT PRIMARY KEY, last_inbound_at TEXT NOT NULL, epoch INTEGER NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS drafts_ledger (
         id INTEGER PRIMARY KEY, sender_hash TEXT NOT NULL,
         message_id TEXT NOT NULL UNIQUE, turn TEXT NOT NULL, created_at TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS draft_resets (
         id INTEGER PRIMARY KEY, sender_hash TEXT NOT NULL,
         message_id TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS never_list_hits (
         id INTEGER PRIMARY KEY, sender_hash TEXT NOT NULL, category TEXT NOT NULL,
         hit_at TEXT NOT NULL, message_id TEXT UNIQUE
       )""",
    """CREATE TABLE IF NOT EXISTS delivery_statuses (
         wamid TEXT NOT NULL, status TEXT NOT NULL, ts TEXT NOT NULL,
         billable INTEGER, category TEXT, error_code INTEGER,
         PRIMARY KEY (wamid, status)
       )""",
    """CREATE TABLE IF NOT EXISTS fired (
         commitment_id INTEGER NOT NULL, remind_at TEXT NOT NULL, status TEXT NOT NULL,
         wamid TEXT, logged_at TEXT NOT NULL,
         PRIMARY KEY (commitment_id, remind_at)
       )""",
    """CREATE TABLE IF NOT EXISTS template_attempts (
         id INTEGER PRIMARY KEY, day TEXT NOT NULL, template TEXT NOT NULL,
         status TEXT NOT NULL, wamid TEXT, attempt_key TEXT UNIQUE
       )""",
    """CREATE TABLE IF NOT EXISTS reply_attempts (
         id INTEGER PRIMARY KEY, day TEXT NOT NULL, attempt_key TEXT UNIQUE
       )""",
    """CREATE TABLE IF NOT EXISTS pending_objects (
         key TEXT PRIMARY KEY, prefix TEXT NOT NULL, name TEXT, data_b64 TEXT,
         state TEXT NOT NULL, meta TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
       )""",
    "CREATE INDEX IF NOT EXISTS cf_outbox_due ON outbox(state, next_attempt_at)",
    "CREATE INDEX IF NOT EXISTS cf_inbox_unpushed ON inbox_envelopes(pushed_at)",
    "CREATE INDEX IF NOT EXISTS cf_seen_at ON seen(seen_at)",
    "CREATE INDEX IF NOT EXISTS cf_drafts_sender ON drafts_ledger(sender_hash, id)",
    "CREATE INDEX IF NOT EXISTS cf_never_sender ON never_list_hits(sender_hash, hit_at)",
    "CREATE INDEX IF NOT EXISTS cf_template_day ON template_attempts(day)",
    "CREATE INDEX IF NOT EXISTS cf_reply_day ON reply_attempts(day)",
    "CREATE INDEX IF NOT EXISTS cf_pending_state ON pending_objects(state, created_at)",
)

#: The migration file under ``cloudflare/migrations/`` must match this text.
SCHEMA_SQL = ";\n".join(s.rstrip(";") for s in SCHEMA_STATEMENTS) + ";\n"


class CFStoreError(RuntimeError):
    """A D1 operation's outcome is unconfirmed or malformed.

    The batch may have committed despite the error (lost response). Callers
    must answer 503 and let the retry decide; never ACK, never invent a
    second logical message."""


def iso_z(dt: datetime) -> str:
    """``store.iso`` equivalent (kept local so Workers never import the
    SQLite-backed ``alive.store`` module)."""
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def day_of(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%d")


def month_of(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m")


@dataclass
class AcceptancePlan:
    """Everything one inbound message's durable acceptance needs, precomputed
    by the shared policy (``webhook._decide`` via the plan-recording shim in
    ``cf_worker``) and committed by one D1 batch."""

    message_id: str
    fingerprint: str
    now_iso: str
    counter_increments: list[tuple[str, str, str, int]] = field(default_factory=list)
    month_increments: list[tuple[str, str, int]] = field(default_factory=list)
    window: tuple[str, str, int] | None = None          # (sender_hash, stamp, epoch)
    kv_writes: list[tuple[str, str]] = field(default_factory=list)
    draft_appends: list[tuple[str, str, str, str]] = field(default_factory=list)
    draft_resets: list[tuple[str, str, str]] = field(default_factory=list)
    never_hits: list[tuple[str, str, str, str]] = field(default_factory=list)
    envelope: tuple[str, str, str, int] | None = None   # (name, b64, kind, seq)
    envelope_gate: tuple[str, tuple] = ("1", ())        # SQL bool expr + params
    reply: tuple[str, str] | None = None                # (recipient, body)
    reply_requires_envelope: bool = False
    reply_fallback: tuple[str, str] | None = None       # capped text if gate closed


@dataclass(frozen=True)
class Acceptance:
    created: bool                 # this batch inserted the seen row
    envelope_created: bool
    reply_created: bool
    fingerprint: str              # stored fingerprint (conflict detection)
    envelope_name: str | None
    envelope_pushed: bool
    outbox_state: str | None


def owner_envelope_gate(day: str, cap: int) -> tuple[str, tuple]:
    return ("COALESCE((SELECT n FROM counters WHERE day=? AND tier='T0' "
            "AND key='envelopes'), 0) <= ?", (day, int(cap)))


def stranger_envelope_gate(day: str, sender_key: str, sender_cap: int,
                           month: str, month_cap: int) -> tuple[str, tuple]:
    return ("COALESCE((SELECT n FROM counters WHERE day=? AND tier='T2' "
            "AND key=?), 0) <= ? AND COALESCE((SELECT n FROM month_counters "
            "WHERE month=? AND key='service_messages'), 0) <= ?",
            (day, sender_key, int(sender_cap), month, int(month_cap)))


class CFStore:
    """D1-backed store. ``binding`` is the Workers D1 binding (or a test
    double with the same ``prepare().bind().run()`` / ``batch()`` surface)."""

    def __init__(self, binding):
        self._db = binding

    # -- low-level helpers -----------------------------------------------------
    def _stmt(self, sql: str, *params):
        return self._db.prepare(sql).bind(*params)

    async def _run(self, sql: str, *params) -> dict:
        try:
            result = await self._stmt(sql, *params).run()
        except CFStoreError:
            raise
        except Exception as exc:
            raise CFStoreError("D1 run unconfirmed") from exc
        _results(result)  # validates success flag shape
        return result

    async def _batch(self, statements: list) -> list:
        try:
            results = await self._db.batch(statements)
        except CFStoreError:
            raise
        except Exception as exc:
            raise CFStoreError("D1 batch unconfirmed") from exc
        if len(results) != len(statements):
            raise CFStoreError("incomplete D1 batch result")
        for result in results:
            if _field(result, "success") is not True:
                raise CFStoreError("D1 batch statement unconfirmed")
        return results

    async def query(self, sql: str, *params) -> list:
        result = await self._run(sql, *params)
        return list(_results(result))

    async def query_one(self, sql: str, *params) -> dict | None:
        rows = await self.query(sql, *params)
        if len(rows) > 1:
            raise CFStoreError("unexpected multiple D1 rows")
        return rows[0] if rows else None

    async def initialize(self) -> None:
        await self._batch([self._stmt(sql) for sql in SCHEMA_STATEMENTS])

    # -- seq -------------------------------------------------------------------
    async def allocate_seq(self) -> int:
        """Atomically allocate the next envelope sequence number.

        Allocated in its own statement before the acceptance batch (the
        envelope bytes — hence its hash name — contain the seq, so it cannot
        be minted inside the same batch). A crash after allocation wastes
        one number: gaps are harmless (the laptop orders by envelope name),
        reuse would not be.
        """
        result = await self._run(
            "INSERT INTO kv(key, value) VALUES('seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(kv.value AS INTEGER)+1 "
            "RETURNING value")
        rows = list(_results(result))
        if len(rows) != 1:
            raise CFStoreError("seq allocation unconfirmed")
        return int(_field(rows[0], "value"))

    # -- snapshots -------------------------------------------------------------
    async def seen_row(self, message_id: str) -> dict | None:
        row = await self.query_one(
            "SELECT fingerprint, seen_at FROM seen WHERE id=?", message_id)
        if row is None:
            return None
        return {"fingerprint": _field(row, "fingerprint"),
                "seen_at": _field(row, "seen_at")}

    async def counters_for_day(self, day: str) -> dict[tuple[str, str], int]:
        rows = await self.query(
            "SELECT tier, key, n FROM counters WHERE day=?", day)
        return {(_field(r, "tier"), _field(r, "key")): int(_field(r, "n")) for r in rows}

    async def month_counters_for(self, month: str) -> dict[str, int]:
        rows = await self.query(
            "SELECT key, n FROM month_counters WHERE month=?", month)
        return {_field(r, "key"): int(_field(r, "n")) for r in rows}

    async def kv_many(self, keys: list[str]) -> dict[str, str]:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        rows = await self.query(
            f"SELECT key, value FROM kv WHERE key IN ({placeholders})", *keys)
        return {_field(r, "key"): _field(r, "value") for r in rows}

    async def draft_turns(self, sender_hash: str) -> list[str]:
        rows = await self.query(
            "SELECT turn FROM drafts_ledger WHERE sender_hash=? AND id > "
            "COALESCE((SELECT MAX(id) FROM draft_resets WHERE sender_hash=?), 0) "
            "ORDER BY id", sender_hash, sender_hash)
        return [str(_field(r, "turn")) for r in rows]

    async def never_hits_since(self, sender_hash: str, cutoff_iso: str) -> int:
        row = await self.query_one(
            "SELECT COUNT(*) AS n FROM never_list_hits "
            "WHERE sender_hash=? AND hit_at >= ?", sender_hash, cutoff_iso)
        return int(_field(row, "n")) if row else 0

    async def window_epoch(self, sender_hash: str) -> int | None:
        row = await self.query_one(
            "SELECT epoch FROM service_windows WHERE sender_hash=?", sender_hash)
        return int(_field(row, "epoch")) if row else None

    async def count_today(self, key: str, *, tier: str = "T0",
                          now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        row = await self.query_one(
            "SELECT n FROM counters WHERE day=? AND tier=? AND key=?",
            day_of(now), tier, key)
        return int(_field(row, "n")) if row else 0

    async def count_month(self, key: str, *, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        row = await self.query_one(
            "SELECT n FROM month_counters WHERE month=? AND key=?",
            month_of(now), key)
        return int(_field(row, "n")) if row else 0

    async def increment_counter(self, key: str, *, tier: str = "T0",
                                now: datetime, amount: int = 1) -> int:
        result = await self._run(
            "INSERT INTO counters(day, tier, key, n) VALUES(?,?,?,?) "
            "ON CONFLICT(day, tier, key) DO UPDATE SET n=n+excluded.n "
            "RETURNING n", day_of(now), tier, key, int(amount))
        rows = list(_results(result))
        if len(rows) != 1:
            raise CFStoreError("counter increment unconfirmed")
        return int(_field(rows[0], "n"))

    # -- kv --------------------------------------------------------------------
    async def kv_get(self, key: str, default=None):
        row = await self.query_one("SELECT value FROM kv WHERE key=?", key)
        return _field(row, "value") if row else default

    async def kv_set(self, key: str, value: str) -> None:
        await self._run(
            "INSERT INTO kv(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))

    async def platform_blocked(self) -> bool:
        return (await self.kv_get("platform_blocked", "0") or "0") == "1"

    async def clock_suspect(self) -> bool:
        return (await self.kv_get("clock_suspect", "0") or "0") == "1"

    async def acquire_cron_lease(self, now: datetime,
                                 ttl_seconds: int = 600) -> int | None:
        """One scheduled pass at a time across isolates (expiry lease).

        Returns the lease expiry epoch when acquired (the release token),
        else None. The expiry bounds a crashed pass; a finished pass
        releases early via ``release_cron_lease`` so the next minute's
        cron is not locked out by this one's TTL."""
        epoch = int(now.timestamp())
        expiry = epoch + int(ttl_seconds)
        result = await self._run(
            "INSERT INTO kv(key, value) VALUES('cron_lease', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value "
            "WHERE CAST(kv.value AS INTEGER) <= ?",
            str(expiry), epoch)
        return expiry if _changes(result) == 1 else None

    async def release_cron_lease(self, expiry: int) -> bool:
        result = await self._run(
            "UPDATE kv SET value='0' WHERE key='cron_lease' "
            "AND CAST(value AS INTEGER)=?", int(expiry))
        return _changes(result) == 1

    # -- acceptance: the one batch --------------------------------------------
    async def accept_batch(self, plan: AcceptancePlan) -> Acceptance:
        mid = plan.message_id
        statements: list = []
        labels: list[str] = []

        def add(label: str, sql: str, *params) -> None:
            labels.append(label)
            statements.append(self._stmt(sql, *params))

        # Every pre-seen statement is gated on the seen row NOT existing yet.
        # The winner's batch inserts seen only at the end of this sequence,
        # so its own statements run ungated; a losing duplicate plan (whose
        # seen row is already durable) applies NO side effects at all — not
        # even via the INSERT path of an upsert, which a bare
        # `ON CONFLICT ... DO UPDATE ... WHERE` guard would let through.
        # INSERT ... SELECT ... WHERE NOT EXISTS seen closes both paths.
        for day, tier, key, amount in plan.counter_increments:
            add("counter",
                "INSERT INTO counters(day, tier, key, n) "
                "SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?) "
                "ON CONFLICT(day, tier, key) DO UPDATE SET n=n+excluded.n",
                day, tier, key, int(amount), mid)
        for month, key, amount in plan.month_increments:
            add("month_counter",
                "INSERT INTO month_counters(month, key, n) "
                "SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?) "
                "ON CONFLICT(month, key) DO UPDATE SET n=n+excluded.n",
                month, key, int(amount), mid)
        if plan.window is not None:
            sender_hash, stamp, epoch = plan.window
            add("window",
                "INSERT INTO service_windows(sender_hash, last_inbound_at, epoch) "
                "SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?) "
                "ON CONFLICT(sender_hash) DO UPDATE SET "
                "last_inbound_at=excluded.last_inbound_at, epoch=excluded.epoch "
                "WHERE excluded.epoch > service_windows.epoch",
                sender_hash, stamp, int(epoch), mid)
        seen_kv: dict[str, str] = {}
        for key, value in plan.kv_writes:
            seen_kv[key] = value  # last write wins, one statement per key
        for key, value in seen_kv.items():
            add("kv",
                "INSERT INTO kv(key, value) "
                "SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                key, value, mid)
        for sender_hash, msg_id, turn, created in plan.draft_appends:
            add("draft_append",
                "INSERT OR IGNORE INTO drafts_ledger(sender_hash, message_id, turn, "
                "created_at) SELECT ?,?,?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?)",
                sender_hash, msg_id, turn, created, mid)
        for sender_hash, msg_id, created in plan.draft_resets:
            add("draft_reset",
                "INSERT OR IGNORE INTO draft_resets(sender_hash, message_id, "
                "created_at) SELECT ?,?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?)",
                sender_hash, msg_id, created, mid)
        for sender_hash, category, hit_at, msg_id in plan.never_hits:
            add("never_hit",
                "INSERT OR IGNORE INTO never_list_hits(sender_hash, category, "
                "hit_at, message_id) SELECT ?,?,?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM seen WHERE id=?)",
                sender_hash, category, hit_at, msg_id, mid)
        add("seen",
            "INSERT INTO seen(id, fingerprint, seen_at) VALUES(?,?,?) "
            "ON CONFLICT(id) DO NOTHING", mid, plan.fingerprint, plan.now_iso)
        if plan.envelope is not None:
            name, encoded, kind, seq = plan.envelope
            gate_sql, gate_params = plan.envelope_gate
            # Post-seen row: guarded on THIS plan having won acceptance —
            # the durable seen fingerprint must be this plan's fingerprint.
            # A conflicting duplicate (different fingerprint) can therefore
            # never write an envelope even if the winner stored none.
            add("envelope",
                "INSERT INTO inbox_envelopes(message_id, name, envelope_b64, kind, "
                "seq, accepted_at) SELECT ?,?,?,?,?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM inbox_envelopes WHERE message_id=?) "
                "AND EXISTS (SELECT 1 FROM seen WHERE id=? AND fingerprint=?) "
                f"AND ({gate_sql})",
                mid, name, encoded, kind, int(seq), plan.now_iso, mid, mid,
                plan.fingerprint, *gate_params)
        if plan.reply is not None:
            recipient, body = plan.reply
            gate = ("EXISTS (SELECT 1 FROM inbox_envelopes WHERE message_id=?)" if plan.reply_requires_envelope
                    else "NOT EXISTS (SELECT 1 FROM inbox_envelopes WHERE message_id=?)")
            add("reply",
                "INSERT INTO outbox(message_id, recipient, body, state, attempts, "
                "fence, lease_until, next_attempt_at, updated_at) "
                f"SELECT ?,?,?,'pending',0,0,0,?,? WHERE {gate} "
                "AND NOT EXISTS (SELECT 1 FROM outbox WHERE message_id=?) "
                "AND EXISTS (SELECT 1 FROM seen WHERE id=? AND fingerprint=?)",
                mid, recipient, body, plan.now_iso, plan.now_iso, mid, mid,
                mid, plan.fingerprint)
        if plan.reply_fallback is not None:
            recipient, body = plan.reply_fallback
            add("reply_fallback",
                "INSERT INTO outbox(message_id, recipient, body, state, attempts, "
                "fence, lease_until, next_attempt_at, updated_at) "
                "SELECT ?,?,?,'pending',0,0,0,?,? "
                "WHERE NOT EXISTS (SELECT 1 FROM inbox_envelopes WHERE message_id=?) "
                "AND NOT EXISTS (SELECT 1 FROM outbox WHERE message_id=?) "
                "AND EXISTS (SELECT 1 FROM seen WHERE id=? AND fingerprint=?)",
                mid, recipient, body, plan.now_iso, plan.now_iso, mid, mid,
                mid, plan.fingerprint)
        add("select",
            "SELECT s.fingerprint AS fingerprint, e.name AS envelope_name, "
            "e.pushed_at AS pushed_at, o.state AS outbox_state FROM seen s "
            "LEFT JOIN inbox_envelopes e ON e.message_id=s.id "
            "LEFT JOIN outbox o ON o.message_id=s.id WHERE s.id=?", mid)

        results = await self._batch(statements)
        by_label: dict[str, int] = {}
        for label, result in zip(labels, results):
            by_label[label] = by_label.get(label, 0) + _changes(result)
        rows = list(_results(results[-1]))
        if len(rows) != 1:
            raise CFStoreError("accepted row missing after batch")
        row = rows[0]
        return Acceptance(
            created=by_label.get("seen", 0) == 1,
            envelope_created=by_label.get("envelope", 0) == 1,
            reply_created=(by_label.get("reply", 0) + by_label.get("reply_fallback", 0)) == 1,
            fingerprint=str(_field(row, "fingerprint")),
            envelope_name=_field(row, "envelope_name"),
            envelope_pushed=_field(row, "pushed_at") is not None,
            outbox_state=_field(row, "outbox_state"),
        )

    # -- inbox envelopes in D1 ---------------------------------------------------
    async def envelope_row(self, message_id: str) -> dict | None:
        row = await self.query_one(
            "SELECT message_id, name, envelope_b64, kind, seq, accepted_at, "
            "pushed_at, push_error FROM inbox_envelopes WHERE message_id=?", message_id)
        if row is None:
            return None
        return {k: _field(row, k) for k in
                ("message_id", "name", "envelope_b64", "kind", "seq",
                 "accepted_at", "pushed_at", "push_error")}

    async def unpushed_envelopes(self, limit: int = 100) -> list[dict]:
        rows = await self.query(
            "SELECT message_id, name, envelope_b64 FROM inbox_envelopes "
            "WHERE pushed_at IS NULL AND push_error IS NULL "
            "ORDER BY seq LIMIT ?", int(limit))
        return [{"message_id": _field(r, "message_id"), "name": _field(r, "name"),
                 "envelope_b64": _field(r, "envelope_b64")} for r in rows]

    async def mark_envelope_pushed(self, message_id: str, name: str,
                                   now: datetime) -> bool:
        result = await self._run(
            "UPDATE inbox_envelopes SET pushed_at=? WHERE message_id=? AND name=? "
            "AND pushed_at IS NULL", iso_z(now), message_id, name)
        return _changes(result) == 1

    async def mark_envelope_conflict(self, message_id: str, error: str) -> bool:
        result = await self._run(
            "UPDATE inbox_envelopes SET push_error=? WHERE message_id=? "
            "AND pushed_at IS NULL", str(error)[:200], message_id)
        return _changes(result) == 1

    # -- reply outbox ------------------------------------------------------------
    async def due_replies(self, now: datetime, limit: int = 50) -> list[str]:
        rows = await self.query(
            "SELECT message_id FROM outbox WHERE state='pending' "
            "AND next_attempt_at<=? ORDER BY next_attempt_at, message_id LIMIT ?",
            iso_z(now), int(limit))
        return [str(_field(r, "message_id")) for r in rows]

    async def claim_reply(self, message_id: str, now: datetime,
                          lease_seconds: int = 120) -> dict | None:
        """pending -> sending under a fresh fence. Only the winner sends."""
        result = await self._run(
            "UPDATE outbox SET state='sending', attempts=attempts+1, "
            "fence=fence+1, lease_until=?, updated_at=? "
            "WHERE message_id=? AND state='pending' AND next_attempt_at<=? "
            "RETURNING message_id, recipient, body, attempts, fence",
            int(now.timestamp()) + int(lease_seconds), iso_z(now),
            message_id, iso_z(now))
        rows = list(_results(result))
        if not rows:
            return None
        row = rows[0]
        return {k: _field(row, k) for k in
                ("message_id", "recipient", "body", "attempts", "fence")}

    async def finish_reply(self, message_id: str, fence: int, state: str,
                           now: datetime, *, reason: str | None = None,
                           retry_at: datetime | None = None,
                           wamid: str | None = None) -> bool:
        """Fenced completion. Terminal states blank recipient/body (privacy);
        ``pending`` keeps them for the scheduled retry."""
        if state == "pending":
            result = await self._run(
                "UPDATE outbox SET state='pending', next_attempt_at=?, updated_at=?, "
                "reason=?, lease_until=0 WHERE message_id=? AND fence=? "
                "AND state='sending'",
                iso_z(retry_at or now), iso_z(now), reason, message_id, int(fence))
        else:
            result = await self._run(
                "UPDATE outbox SET state=?, recipient='', body='', updated_at=?, "
                "reason=?, wamid=?, lease_until=0 WHERE message_id=? AND fence=? "
                "AND state='sending'",
                state, iso_z(now), reason, wamid, message_id, int(fence))
        return _changes(result) == 1

    async def recover_stale_replies(self, now: datetime) -> int:
        """A send interrupted by a crash may or may not have left: never
        resend — it becomes ``unknown``, exactly as on the single host."""
        result = await self._run(
            "UPDATE outbox SET state='unknown', recipient='', body='', "
            "updated_at=?, reason='interrupted' WHERE state='sending' "
            "AND lease_until<=?", iso_z(now), int(now.timestamp()))
        return _changes(result)

    async def reply_row(self, message_id: str) -> dict | None:
        row = await self.query_one("SELECT * FROM outbox WHERE message_id=?", message_id)
        if row is None:
            return None
        return {k: _field(row, k) for k in
                ("message_id", "recipient", "body", "state", "attempts", "fence",
                 "lease_until", "next_attempt_at", "updated_at", "reason", "wamid")}

    async def outbox_counts(self) -> dict[str, int]:
        rows = await self.query("SELECT state, COUNT(*) AS n FROM outbox GROUP BY state")
        return {_field(r, "state"): int(_field(r, "n")) for r in rows}

    # -- spend ledgers -------------------------------------------------------------
    async def reserve_template(self, template: str, day_cap: int, month_cap: int,
                               now: datetime, attempt_key: str) -> int | None:
        """Atomically spend one paid-template attempt. The row is the spend:
        ambiguous Meta outcomes consume it. Returns the attempt id, or None
        when the cap is spent or this attempt_key was already reserved."""
        day = day_of(now)
        result = await self._run(
            "INSERT INTO template_attempts(day, template, status, attempt_key) "
            "SELECT ?,?, 'pending', ? "
            "WHERE (SELECT COUNT(*) FROM template_attempts WHERE day=?) < ? "
            "AND (SELECT COUNT(*) FROM template_attempts WHERE substr(day,1,7)=?) < ? "
            "AND NOT EXISTS (SELECT 1 FROM template_attempts WHERE attempt_key=?) "
            "RETURNING id",
            day, template, attempt_key, day, int(day_cap),
            day[:7], int(month_cap), attempt_key)
        rows = list(_results(result))
        return int(_field(rows[0], "id")) if rows else None

    async def finish_template(self, attempt: int, status: str,
                              wamid: str | None = None) -> None:
        await self._run(
            "UPDATE template_attempts SET status=?, wamid=? WHERE id=?",
            status, wamid, int(attempt))

    async def count_template_attempts(self, now: datetime, *, month: bool = False) -> int:
        if month:
            row = await self.query_one(
                "SELECT COUNT(*) AS n FROM template_attempts WHERE substr(day,1,7)=?",
                month_of(now))
        else:
            row = await self.query_one(
                "SELECT COUNT(*) AS n FROM template_attempts WHERE day=?", day_of(now))
        return int(_field(row, "n")) if row else 0

    async def reserve_service_reply(self, day_cap: int, month_cap: int,
                                    now: datetime, attempt_key: str) -> bool:
        """Atomically spend one free-form reply attempt. Every transport
        attempt spends (a retry after a definite non-send spends again, as
        on the single host); the attempt_key (message id + fence) makes any
        one claim spend at most once."""
        day = day_of(now)
        result = await self._run(
            "INSERT INTO reply_attempts(day, attempt_key) SELECT ?,? "
            "WHERE (SELECT COUNT(*) FROM reply_attempts WHERE day=?) < ? "
            "AND (SELECT COUNT(*) FROM reply_attempts WHERE substr(day,1,7)=?) < ? "
            "AND NOT EXISTS (SELECT 1 FROM reply_attempts WHERE attempt_key=?)",
            day, attempt_key, day, int(day_cap), day[:7], int(month_cap), attempt_key)
        return _changes(result) == 1

    # -- fired reminders ---------------------------------------------------------
    async def fired_row(self, commitment_id: int, remind_at: str) -> dict | None:
        row = await self.query_one(
            "SELECT * FROM fired WHERE commitment_id=? AND remind_at=?",
            int(commitment_id), remind_at)
        if row is None:
            return None
        return {k: _field(row, k) for k in
                ("commitment_id", "remind_at", "status", "wamid", "logged_at")}

    async def record_fired(self, commitment_id: int, remind_at: str, status: str,
                           *, wamid: str | None = None, now: datetime) -> None:
        await self._run(
            "INSERT INTO fired(commitment_id, remind_at, status, wamid, logged_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(commitment_id, remind_at) DO UPDATE SET "
            "status=excluded.status, wamid=COALESCE(excluded.wamid, fired.wamid), "
            "logged_at=excluded.logged_at",
            int(commitment_id), remind_at, status, wamid, iso_z(now))

    async def first_fired_for_commitment(self, commitment_id: int) -> dict | None:
        row = await self.query_one(
            "SELECT * FROM fired WHERE commitment_id=? AND status='sent' "
            "ORDER BY remind_at ASC LIMIT 1", int(commitment_id))
        if row is None:
            return None
        return {k: _field(row, k) for k in
                ("commitment_id", "remind_at", "status", "wamid", "logged_at")}

    # -- delivery statuses ---------------------------------------------------------
    async def record_delivery_status(self, wamid: str, status: str, *, ts: str,
                                     billable: bool | None = None,
                                     category: str | None = None,
                                     error_code: int | None = None) -> None:
        await self._run(
            "INSERT INTO delivery_statuses(wamid, status, ts, billable, category, "
            "error_code) VALUES(?,?,?,?,?,?) ON CONFLICT(wamid, status) DO UPDATE SET "
            "ts=excluded.ts, billable=COALESCE(excluded.billable, delivery_statuses.billable), "
            "category=COALESCE(excluded.category, delivery_statuses.category), "
            "error_code=COALESCE(excluded.error_code, delivery_statuses.error_code)",
            str(wamid), str(status), str(ts),
            None if billable is None else (1 if billable else 0),
            category, error_code)

    # -- pending objects (reminder logs) --------------------------------------------
    async def put_pending_object(self, key: str, *, prefix: str, meta: str,
                                 now: datetime) -> None:
        await self._run(
            "INSERT INTO pending_objects(key, prefix, name, data_b64, state, meta, "
            "created_at, updated_at) VALUES(?,?,NULL,NULL,'pending',?,?,?) "
            "ON CONFLICT(key) DO NOTHING",
            key, prefix, meta, iso_z(now), iso_z(now))

    async def finish_pending_object(self, key: str, name: str, data: bytes,
                                    now: datetime) -> bool:
        result = await self._run(
            "UPDATE pending_objects SET state='ready', name=?, data_b64=?, "
            "updated_at=? WHERE key=? AND state='pending'",
            name, base64.b64encode(data).decode("ascii"), iso_z(now), key)
        return _changes(result) == 1

    async def set_pending_object_state(self, key: str, state: str,
                                       now: datetime) -> bool:
        result = await self._run(
            "UPDATE pending_objects SET state=?, updated_at=? WHERE key=?",
            state, iso_z(now), key)
        return _changes(result) == 1

    async def pending_objects(self, state: str, limit: int = 100) -> list[dict]:
        rows = await self.query(
            "SELECT key, prefix, name, data_b64, meta, created_at FROM "
            "pending_objects WHERE state=? ORDER BY created_at, key LIMIT ?",
            state, int(limit))
        return [{k: _field(r, k) for k in ("key", "prefix", "name", "data_b64", "meta", "created_at")}
                for r in rows]

    async def mark_pending_pushed(self, key: str, now: datetime) -> bool:
        result = await self._run(
            "UPDATE pending_objects SET state='pushed', updated_at=? "
            "WHERE key=? AND state='ready'", iso_z(now), key)
        return _changes(result) == 1

    # -- retention -------------------------------------------------------------------
    async def purge(self, now: datetime, *, content_hours: int,
                    metadata_days: int) -> dict[str, int]:
        """Privacy retention, mirroring ``AliveStore.purge``: bodies/drafts
        blanked or deleted after ``content_hours``; metadata after
        ``metadata_days``; an envelope never pushed to R2 is never purged;
        this month's spend ledgers and the ``fired`` table are kept."""
        content = iso_z(now - timedelta(hours=content_hours))
        meta = iso_z(now - timedelta(days=metadata_days))
        month = month_of(now)
        statements = [
            ("drafts", "DELETE FROM drafts_ledger WHERE created_at < ?", (content,)),
            ("draft_resets", "DELETE FROM draft_resets WHERE created_at < ?", (content,)),
            ("outbox_expire",
             "UPDATE outbox SET state='dead', recipient='', body='', reason='expired' "
             "WHERE state='pending' AND updated_at < ?", (content,)),
            ("outbox_meta",
             "DELETE FROM outbox WHERE state NOT IN ('pending','sending') "
             "AND updated_at < ?", (meta,)),
            ("envelope_blank",
             "UPDATE inbox_envelopes SET envelope_b64='' WHERE pushed_at IS NOT NULL "
             "AND accepted_at < ?", (content,)),
            ("envelope_meta",
             "DELETE FROM inbox_envelopes WHERE pushed_at IS NOT NULL "
             "AND accepted_at < ?", (meta,)),
            ("windows", "DELETE FROM service_windows WHERE last_inbound_at < ?",
             (iso_z(now - timedelta(hours=48)),)),
            ("seen", "DELETE FROM seen WHERE seen_at < ?", (meta,)),
            ("statuses", "DELETE FROM delivery_statuses WHERE ts < ?", (meta,)),
            ("never", "DELETE FROM never_list_hits WHERE hit_at < ?", (meta,)),
            ("counters", "DELETE FROM counters WHERE day < ?", (meta[:10],)),
            ("reply_attempts", "DELETE FROM reply_attempts WHERE substr(day,1,7) < ?", (month,)),
            ("template_attempts",
             "DELETE FROM template_attempts WHERE substr(day,1,7) < ?", (month,)),
            ("pending", "DELETE FROM pending_objects WHERE state IN ('pushed','dead') "
                        "AND updated_at < ?", (meta,)),
        ]
        results = await self._batch(
            [self._stmt(sql, *params) for _, sql, params in statements])
        return {label: _changes(result)
                for (label, _, _), result in zip(statements, results)}
