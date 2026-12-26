"""Always-on Cloudflare core for the alive layer (platform-agnostic).

This is the code the Worker entrypoint (``cloudflare/entry.py``) runs:
the same deterministic S-0 policy as the single-host deployment
(``alive.webhook._decide`` — shared, not reimplemented), persisted through
D1 (``cf_store``) with envelopes delivered to R2 (``cf_r2``) and replies /
templates sent through the official WhatsApp Cloud API over an injected
async HTTP client (``cf_transport``).

Request order mirrors ``webhook.handle_request`` exactly: size cap (413) →
raw-byte signature (403, nothing parsed) → JSON parse → per message:
snapshot reads (D1 counters/kv/drafts, R2 allowlist/free-busy) → policy
decide against a plan-recording shim store → ONE D1 acceptance batch →
R2 put-once of the *stored* envelope bytes → reply delivery attempt.
A durable-write failure is 503 (Meta retries; the replay is a no-op or
finishes the deferred push/reply). A post-commit push/reply failure is
deferred to the scheduled sweep, never a 5xx — an unsent ack is better
than a double ack, and the sweep is the recovery path.

SMS is a different channel with a different rule and is untouched here:
WhatsApp replies on this line are the agreed quiet S-0 deterministic texts
(owner instructions are queued for spoken approval on the laptop;
strangers get proposals, never commands). SMS drafts still require the
owner's per-message approval on the laptop
(``reports/OWNER-RULING-SMS-REPLIES-20261126.md``). Nothing in this module
imports the phone-link/SMS stack or can send an SMS.

Privacy: bodies live in D1/R2 only until the retention purge blanks them
(``cf_store.purge``); terminal outbox rows blank recipient+body; logs carry
ids/hashes and redacted free text, never bodies or raw numbers (the logger
applies the same phone-number redaction as ``alive.journal``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import envelope as envelope_mod
from . import webhook
from .cf_outbox import flush as outbox_flush
from .cf_outbox import deliver as outbox_deliver
from .cf_r2 import R2ObjectConflict, R2SyncBackend
from .cf_reminders import (
    busy_days,
    load_mirror_async,
    load_public_card_async,
    load_t1_hashes_async,
    push_ready_logs,
    tick as reminders_tick,
)
from .cf_store import (
    AcceptancePlan,
    CFStore,
    CFStoreError,
    day_of,
    iso_z,
    month_of,
    owner_envelope_gate,
    stranger_envelope_gate,
)
from .cf_transport import CFWhatsAppTransport
from .concierge import INBOX_FULL_LINE, asks_availability
from .config import AliveConfig, AliveConfigError, normalise_e164

# Parity with alive.journal._PHONE / _FREE_TEXT.
_PHONE = re.compile(r"(?<![\w.])\+?\d{9,15}(?![\w.])")
_FREE_TEXT = ("error", "detail", "reason")
_KV_SNAPSHOT_KEYS = (
    "clock_suspect", "platform_blocked", "inbox_full_acked",
    "t1_hashes_cache", "t1_hashes_cached_at", "stale_notified", "heartbeat_at",
    "laptop_seen",
)


class _DurableFailure(RuntimeError):
    """Turn into a retryable 503 for this webhook delivery."""


class CFLogger:
    """Structured stdout logger (Workers Logs). Never raises."""

    def __call__(self, event: str, *, level: str = "info", **detail) -> None:
        for key in _FREE_TEXT:
            if isinstance(detail.get(key), str):
                detail[key] = _PHONE.sub("[number]", detail[key])[:500]
        record = {"event": event, "level": level, **detail}
        try:
            print(json.dumps(record, sort_keys=True, ensure_ascii=False), flush=True)
        except Exception:  # last-resort visibility, never crash the turn
            print(f"alive-cf: LOG FAILED: {event}", file=sys.stderr, flush=True)


@dataclass
class CFDeps:
    config: AliveConfig
    store: CFStore
    backend: R2SyncBackend
    transport: CFWhatsAppTransport
    logger: object  # callable(event, *, level="info", **detail)


def _log(deps: CFDeps, event: str, *, level: str = "info", at=None, **detail) -> None:
    try:
        deps.logger(event, level=level, at=at, **detail)
    except Exception:
        pass  # a dead logger must not turn a committed message into a 503


# -- configuration from Worker env ----------------------------------------------


def _env_get(env, name: str, default=""):
    if env is None:
        return default
    if isinstance(env, dict):
        return env.get(name, default)
    return getattr(env, name, default)


def _env_int(env, name: str, default: int) -> int:
    raw = _env_get(env, name, "")
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None


def _env_bool(env, name: str, default: bool = False) -> bool:
    raw = _env_get(env, name, "")
    if raw in (None, ""):
        return default
    if isinstance(raw, bool):
        return raw
    lowered = str(raw).strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{name} must be a boolean (true/false)")


def config_from_env(env) -> AliveConfig:
    """Build the single-recipient config from Worker vars/secrets.

    Secrets (``ALIVE_WA_TOKEN``, ``ALIVE_WA_APP_SECRET``, ``ALIVE_MAC_KEY``,
    ``ALIVE_VERIFY_TOKEN``, ``ALIVE_FROM_HASH_SALT``) belong in Worker
    secrets, never in wrangler vars or git. All caps keep the single-host
    ceilings (``AliveConfig`` validation refuses out-of-range values).
    """
    return AliveConfig(
        mac_key=str(_env_get(env, "ALIVE_MAC_KEY", "")),
        from_hash_salt=str(_env_get(env, "ALIVE_FROM_HASH_SALT", "")),
        owner_e164=str(_env_get(env, "ALIVE_OWNER_E164", "")),
        wa_phone_number_id=str(_env_get(env, "ALIVE_WA_PHONE_NUMBER_ID", "")),
        wa_token=str(_env_get(env, "ALIVE_WA_TOKEN", "")),
        wa_app_secret=str(_env_get(env, "ALIVE_WA_APP_SECRET", "")),
        verify_token=str(_env_get(env, "ALIVE_VERIFY_TOKEN", "")),
        owner_texts=_env_bool(env, "ALIVE_OWNER_TEXTS", True),
        paid_templates_enabled=_env_bool(env, "ALIVE_PAID_TEMPLATES_ENABLED", False),
        max_templates_per_day=_env_int(env, "ALIVE_MAX_TEMPLATES_PER_DAY", 3),
        max_templates_per_month=_env_int(env, "ALIVE_MAX_TEMPLATES_PER_MONTH", 30),
        max_service_replies_per_day=_env_int(
            env, "ALIVE_MAX_SERVICE_REPLIES_PER_DAY", 150),
        max_service_replies_per_month=_env_int(
            env, "ALIVE_MAX_SERVICE_REPLIES_PER_MONTH", 900),
        content_retention_hours=_env_int(env, "ALIVE_CONTENT_RETENTION_HOURS", 72),
        metadata_retention_days=_env_int(env, "ALIVE_METADATA_RETENTION_DAYS", 30),
        owner_messages_per_day=_env_int(env, "ALIVE_OWNER_MESSAGES_PER_DAY", 200),
        stranger_turns_per_day_per_sender=_env_int(
            env, "ALIVE_STRANGER_TURNS_PER_DAY_PER_SENDER", 100),
        stranger_messages_per_month=_env_int(
            env, "ALIVE_STRANGER_MESSAGES_PER_MONTH", 800),
        late_grace_seconds=_env_int(env, "ALIVE_LATE_GRACE_SECONDS", 30 * 60),
        stale_mirror_days=_env_int(env, "ALIVE_STALE_MIRROR_DAYS", 30),
        expiry_hours=_env_int(env, "ALIVE_EXPIRY_HOURS", 72),
        max_body_bytes=_env_int(env, "ALIVE_MAX_BODY_BYTES", 64 * 1024),
        mute_after_never_list_hits=_env_int(
            env, "ALIVE_MUTE_AFTER_NEVER_LIST_HITS", 3),
        mute_window_hours=_env_int(env, "ALIVE_MUTE_WINDOW_HOURS", 24),
        clock_suspect_tolerance_seconds=_env_int(
            env, "ALIVE_CLOCK_SUSPECT_TOLERANCE_SECONDS", 60),
        freebusy_level=_env_int(env, "ALIVE_FREEBUSY_LEVEL", 0),
        content_free_secret_reminders=_env_bool(
            env, "ALIVE_CONTENT_FREE_SECRET_REMINDERS", False),
        state_dir=Path("/tmp/elaria-alive"),  # inert: CF paths never touch disk
    )


def _workers_http_client():
    """HTTP client backed by the Workers ``fetch`` (lazy import so CPython
    tests can inject a fake). ``redirect="error"`` keeps the no-redirect
    rule: a redirecting peer fails the send instead of being followed."""
    from workers import fetch as workers_fetch

    async def client(method: str, url: str, headers: dict, json_body: dict):
        response = await workers_fetch(
            url, method=method, headers=headers,
            body=json.dumps(json_body, ensure_ascii=False), redirect="error")
        try:
            payload = response.json()
            if hasattr(payload, "__await__"):
                payload = await payload
        except Exception:
            payload = {}
        return int(response.status), payload if isinstance(payload, dict) else {}

    return client


def deps_from_env(env, *, http_client=None, logger=None) -> CFDeps:
    db = _env_get(env, "DB", None)
    bucket = _env_get(env, "BUCKET", None)
    if db is None:
        raise ValueError("D1 binding DB is not configured (env.DB)")
    if bucket is None:
        raise ValueError("R2 binding BUCKET is not configured (env.BUCKET)")
    config = config_from_env(env)
    store = CFStore(db)
    backend = R2SyncBackend(bucket)
    log = logger or CFLogger()
    transport = CFWhatsAppTransport(
        config, store=store,
        http_client=http_client or _workers_http_client(), logger=log)
    return CFDeps(config=config, store=store, backend=backend,
                  transport=transport, logger=log)


_INITIALIZED: set[int] = set()


async def ensure_initialized(deps: CFDeps) -> None:
    key = id(deps.store._db)
    if key not in _INITIALIZED:
        await deps.store.initialize()
        _INITIALIZED.add(key)


# -- plan-recording shim store ----------------------------------------------------
#
# webhook._decide (and the concierge it drives) speak the AliveStore dialect.
# The shim answers reads from the D1 snapshot taken before the decision and
# records every intended write as an AcceptancePlan; cf_store commits the
# whole plan in one batch. Read-your-writes inside the decision is handled
# by the pending overlays below (counter increments, kv writes, draft turns,
# never-list hits), mirroring AliveStore semantics inside its transaction.


class _PlanStore:
    def __init__(self, *, message_id: str, now: datetime, kv: dict,
                 counters: dict, month_counters: dict, draft_turns: dict,
                 never_counts: dict, seq_value: int):
        self._message_id = message_id
        self._seq_value = seq_value
        self._seq_used = False
        self._kv_snapshot = dict(kv)
        self._counters_snapshot = dict(counters)
        self._month_snapshot = dict(month_counters)
        self._drafts = {k: list(v) for k, v in draft_turns.items()}
        self._never_snapshot = dict(never_counts)
        # recorded plan
        self.counter_increments: list[tuple[str, str, str, int]] = []
        self.month_increments: list[tuple[str, str, int]] = []
        self.kv_writes: list[tuple[str, str]] = []
        self.window: tuple[str, str, int] | None = None
        self.accepted: tuple | None = None  # (kind, seq, reply)
        self.draft_appends: list[tuple[str, str, str, str]] = []
        self.draft_resets: list[tuple[str, str, str]] = []
        self.never_hits: list[tuple[str, str, str, str]] = []
        self.statuses: list[dict] = []
        self._pending_counters: dict[tuple[str, str, str], int] = {}
        self._pending_month: dict[tuple[str, str], int] = {}
        self._kv_pending: dict[str, str] = {}
        self._never_pending: dict[str, int] = {}

    @contextlib.contextmanager
    def transaction(self):
        yield

    def is_seen(self, message_id: str) -> bool:
        return False  # snapshot-checked by the caller before deciding

    def next_seq(self) -> int:
        if self._seq_used:
            raise RuntimeError("one envelope per message in the CF path")
        self._seq_used = True
        return self._seq_value

    def stage_envelope(self, name: str) -> None:
        pass  # CF never stages files; _build_envelope is used instead

    def increment(self, key: str, *, tier: str = "T0", now: datetime | None = None,
                  amount: int = 1) -> int:
        now = now or datetime.now(UTC)
        day = day_of(now)
        current = (self._counters_snapshot.get((tier, key), 0)
                   + self._pending_counters.get((day, tier, key), 0))
        self._pending_counters[(day, tier, key)] = (
            self._pending_counters.get((day, tier, key), 0) + int(amount))
        self.counter_increments.append((day, tier, key, int(amount)))
        return current + int(amount)

    def increment_month(self, key: str, *, now: datetime | None = None,
                        amount: int = 1) -> int:
        now = now or datetime.now(UTC)
        month = month_of(now)
        current = (self._month_snapshot.get(key, 0)
                   + self._pending_month.get((month, key), 0))
        self._pending_month[(month, key)] = (
            self._pending_month.get((month, key), 0) + int(amount))
        self.month_increments.append((month, key, int(amount)))
        return current + int(amount)

    def count_today(self, key: str, *, tier: str = "T0",
                    now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        return (self._counters_snapshot.get((tier, key), 0)
                + self._pending_counters.get((day_of(now), tier, key), 0))

    def count_month(self, key: str, *, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        return (self._month_snapshot.get(key, 0)
                + self._pending_month.get((month_of(now), key), 0))

    def kv_get(self, key: str, default=None):
        if key in self._kv_pending:
            return self._kv_pending[key]
        return self._kv_snapshot.get(key, default)

    def kv_set(self, key: str, value: str) -> None:
        self._kv_pending[key] = str(value)
        self.kv_writes.append((key, str(value)))

    def platform_blocked(self) -> bool:
        return (self.kv_get("platform_blocked", "0") or "0") == "1"

    def clock_suspect(self) -> bool:
        return (self.kv_get("clock_suspect", "0") or "0") == "1"

    def record_inbound_window(self, sender_hash: str, inbound_at,
                              now: datetime | None = None) -> None:
        # _decide already validated the timestamp (_valid_inbound_dt); keep
        # the monotonic, never-future rule at the SQL layer as well.
        epoch = int(inbound_at.timestamp()) if isinstance(inbound_at, datetime) else int(inbound_at)
        if now is not None and epoch > int(now.timestamp()):
            return
        stamp = iso_z(datetime.fromtimestamp(epoch, tz=UTC))
        if self.window is None or epoch > self.window[2]:
            self.window = (sender_hash, stamp, epoch)

    def accept(self, message_id: str, *, now: datetime, kind: str | None = None,
               seq: int | None = None, reply: tuple[str, str] | None = None) -> None:
        self.accepted = (kind, seq, reply)

    # concierge surface
    def draft_turns(self, sender_hash: str) -> list[str]:
        return list(self._drafts.get(sender_hash, []))

    def append_draft_turn(self, sender_hash: str, turn: str,
                          *, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(UTC)
        turns = self._drafts.get(sender_hash, []) + [turn]
        self._drafts[sender_hash] = turns
        self.draft_appends.append((sender_hash, self._message_id, turn, iso_z(now)))
        return list(turns)

    def clear_draft(self, sender_hash: str) -> None:
        self._drafts[sender_hash] = []
        self.draft_resets.append((sender_hash, self._message_id,
                                  iso_z(datetime.now(UTC))))

    def add_never_list_hit(self, sender_hash: str, category: str,
                           *, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        self._never_pending[sender_hash] = self._never_pending.get(sender_hash, 0) + 1
        self.never_hits.append((sender_hash, category, iso_z(now), self._message_id))
        return self._never_snapshot.get(sender_hash, 0) + self._never_pending[sender_hash]

    def muted(self, sender_hash: str, *, window_hours: int = 24, threshold: int = 3,
              now: datetime | None = None) -> bool:
        return (self._never_snapshot.get(sender_hash, 0)
                + self._never_pending.get(sender_hash, 0)) >= threshold

    # delivery-status surface (webhook._handle_status)
    def record_delivery_status(self, wamid: str, status: str, *, ts: str,
                               billable: bool | None = None,
                               category: str | None = None,
                               error_code: int | None = None) -> None:
        self.statuses.append({"wamid": wamid, "status": status, "ts": ts,
                              "billable": billable, "category": category,
                              "error_code": error_code})


def _fingerprint(message: dict, sender: str, extracted_kind, text_body: str) -> str:
    canonical = {
        "id": str(message.get("id", "")),
        "from": sender,
        "timestamp": str(message.get("timestamp", "")),
        "type": str(message.get("type", "")),
        "extracted_kind": extracted_kind,
        "text": text_body,
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


async def _load_t1(deps: CFDeps, now: datetime) -> set[str]:
    store = deps.store
    cached_at = await store.kv_get("t1_hashes_cached_at")
    cache = await store.kv_get("t1_hashes_cache")
    if cached_at and cache:
        try:
            age = (now - datetime.fromisoformat(cached_at)).total_seconds()
        except ValueError:
            age = 9999
        if age < 600:
            try:
                return set(json.loads(cache))
            except ValueError:
                pass
    try:
        hashes = await load_t1_hashes_async(
            deps.backend, deps.config.commitments_prefix, deps.config.mac_key)
    except Exception:
        hashes = set()
    try:
        await store.kv_set("t1_hashes_cache", json.dumps(sorted(hashes)))
        await store.kv_set("t1_hashes_cached_at", iso_z(now))
    except Exception:
        pass  # cache is an optimisation; the R2 read already succeeded
    return hashes


async def _freebusy_snapshot(deps: CFDeps, now: datetime) -> tuple[int, dict[int, int]]:
    """L0/L1/L2 with the same rules as webhook._freebusy_for."""
    try:
        card = await load_public_card_async(
            deps.backend, deps.config.commitments_prefix, deps.config.mac_key)
    except Exception:
        card = None
    level = int(card.get("freebusy_level", 0)) if card else 0
    level = min(max(level, 0), 2)
    if level <= 0:
        return 0, {}
    mirror = await load_mirror_async(
        deps.backend, deps.config.commitments_prefix, deps.config.mac_key, now=now)
    if not mirror.verified:
        return 0, {}
    return level, busy_days(mirror, now=now)


async def _push_envelope_row(row: dict, deps: CFDeps, now: datetime) -> bool:
    data = base64.b64decode(row["envelope_b64"])
    try:
        await deps.backend.put_once(deps.config.inbox_prefix, row["name"], data)
    except R2ObjectConflict:
        _log(deps, "envelope_object_conflict", level="error",
             wamid=row["message_id"], at=iso_z(now))
        try:
            await deps.store.mark_envelope_conflict(row["message_id"], "object_conflict")
        except Exception:
            pass
        return False
    except Exception as exc:
        _log(deps, "spool_push_deferred", level="warn", wamid=row["message_id"],
             error=str(exc), at=iso_z(now))
        return False
    try:
        await deps.store.mark_envelope_pushed(row["message_id"], row["name"], now)
    except Exception as exc:
        _log(deps, "envelope_mark_pushed_failed", level="warn",
             wamid=row["message_id"], error=str(exc), at=iso_z(now))
    return True


async def _finish_committed(message_id: str, deps: CFDeps, now: datetime) -> None:
    """Post-commit finishing shared by the fresh and duplicate paths:
    push the stored envelope if needed, deliver the queued reply if due.
    Failures are deferred (logged), never raised into a 5xx."""
    try:
        row = await deps.store.envelope_row(message_id)
        if row is not None and row["pushed_at"] is None and row["push_error"] is None:
            await _push_envelope_row(row, deps, now)
    except Exception as exc:
        _log(deps, "envelope_push_failed", level="warn", wamid=message_id,
             error=str(exc), at=iso_z(now))
    try:
        reply = await deps.store.reply_row(message_id)
        if reply is not None and reply["state"] == "pending":
            await outbox_deliver(message_id, config=deps.config, store=deps.store,
                                 transport=deps.transport, logger=deps.logger,
                                 now=now)
    except Exception as exc:
        _log(deps, "reply_deferred", level="warn", wamid=message_id,
             error=str(exc), at=iso_z(now))


async def _show_typing(message_id: str, deps: CFDeps, now: datetime) -> None:
    try:
        await asyncio.wait_for(deps.transport.show_typing(message_id), 4)
    except Exception as exc:
        _log(deps, "typing_not_shown", level="warn", error=type(exc).__name__, at=iso_z(now))


async def push_unpushed(deps: CFDeps, now: datetime, limit: int = 100) -> dict:
    pushed = failed = 0
    for row in await deps.store.unpushed_envelopes(limit=limit):
        if await _push_envelope_row(row, deps, now):
            pushed += 1
        else:
            failed += 1
    if pushed:
        _log(deps, "spool_backlog_pushed", pushed=pushed, at=iso_z(now))
    return {"pushed": pushed, "failed": failed}


async def _handle_cf_message(message: dict, deps: CFDeps, now: datetime) -> dict:
    config = deps.config
    if not isinstance(message, dict):
        return {"outcome": "ignored_malformed"}
    raw_sender = str(message.get("from", "")).strip()
    message_id = str(message.get("id", "")).strip()
    if not raw_sender or not message_id:
        return {"outcome": "ignored_malformed"}
    try:
        sender = normalise_e164(raw_sender)
    except AliveConfigError:
        _log(deps, "ignored_non_e164_sender", level="warn", wamid=message_id,
             at=iso_z(now))
        return {"outcome": "ignored_malformed"}

    sender_hash = envelope_mod.from_hash(sender, config.from_hash_salt)
    extracted_kind, text_body = webhook._extract_inbound_text(message)
    fingerprint = _fingerprint(message, sender, extracted_kind, text_body)

    seen = await deps.store.seen_row(message_id)
    if seen is not None:
        if seen["fingerprint"] != fingerprint:
            _log(deps, "fingerprint_conflict", level="error", wamid=message_id,
                 at=iso_z(now))
            raise _DurableFailure("message id fingerprint conflict")
        await _finish_committed(message_id, deps, now)
        return {"outcome": "duplicate"}

    t1_hashes = await _load_t1(deps, now)
    tier = config.tier_for(sender, sender_hash=sender_hash, t1_hashes=t1_hashes)
    freebusy = (0, {})
    if tier != "T0" and extracted_kind == "text" and asks_availability(text_body):
        freebusy = await _freebusy_snapshot(deps, now)

    seq_value = await deps.store.allocate_seq()
    kv = await deps.store.kv_many(list(_KV_SNAPSHOT_KEYS))
    counters = await deps.store.counters_for_day(day_of(now))
    month_counters = await deps.store.month_counters_for(month_of(now))
    turns = await deps.store.draft_turns(sender_hash)
    never_cutoff = iso_z(now - timedelta(hours=config.mute_window_hours))
    never_count = await deps.store.never_hits_since(sender_hash, never_cutoff)

    shim = _PlanStore(
        message_id=message_id, now=now, kv=kv, counters=counters,
        month_counters=month_counters, draft_turns={sender_hash: turns},
        never_counts={sender_hash: never_count}, seq_value=seq_value)

    result, commit = webhook._decide_message(
        message=message, config=config, store=shim, backend=None, now=now,
        t1_hashes=t1_hashes, freebusy=freebusy,
        stage_fn=webhook._build_envelope)
    if result.get("outcome") in ("duplicate", "ignored_malformed"):
        return result

    accepted_kind, accepted_seq, accepted_reply = shim.accepted or (None, None, None)
    envelope_field = None
    if commit.envelope is not None:
        name, data = commit.envelope
        parsed = json.loads(data.decode("utf-8"))
        envelope_field = (name, base64.b64encode(data).decode("ascii"),
                          str(parsed.get("kind") or accepted_kind or ""),
                          int(parsed.get("seq") or accepted_seq or seq_value))
    if commit.envelope is not None:
        if tier == "T0":
            gate = owner_envelope_gate(day_of(now), config.owner_messages_per_day)
        else:
            gate = stranger_envelope_gate(
                day_of(now), f"sender:{sender_hash[:16]}",
                config.stranger_turns_per_day_per_sender,
                month_of(now), config.stranger_messages_per_month)
    else:
        gate = ("1", ())

    reply_field = tuple(accepted_reply) if accepted_reply else None
    fallback_field = None
    if commit.envelope is not None and reply_field is not None:
        # Only reachable if the envelope gate closed at SQL time (a race the
        # snapshot could not see): the honest capped notice, counted by the
        # attempt counters in this same batch.
        fallback_field = (reply_field[0], INBOX_FULL_LINE)

    plan = AcceptancePlan(
        message_id=message_id, fingerprint=fingerprint, now_iso=iso_z(now),
        counter_increments=list(shim.counter_increments),
        month_increments=list(shim.month_increments),
        window=shim.window, kv_writes=list(shim.kv_writes),
        draft_appends=list(shim.draft_appends),
        draft_resets=list(shim.draft_resets),
        never_hits=list(shim.never_hits),
        envelope=envelope_field, envelope_gate=gate,
        reply=reply_field,
        reply_requires_envelope=commit.envelope is not None,
        reply_fallback=fallback_field,
        reply_due_iso=iso_z(now + timedelta(seconds=commit.reply_wait_s)) if commit.reply_wait_s else "")

    acceptance = await deps.store.accept_batch(plan)
    if acceptance.fingerprint != fingerprint:
        _log(deps, "fingerprint_conflict", level="error", wamid=message_id,
             at=iso_z(now))
        raise _DurableFailure("message id fingerprint conflict")

    # Committed. From here nothing turns into a 5xx; the sweep finishes
    # anything deferred.
    # The laptop is awake and will word the answer: show that at once, alongside.
    waiting = acceptance.created and commit.envelope is not None and (bool(commit.reply_wait_s) or accepted_reply is None)
    await asyncio.gather(_finish_committed(message_id, deps, now), *([_show_typing(message_id, deps, now)] if waiting else []))
    if not acceptance.created:
        return {"outcome": "duplicate"}
    if (acceptance.created and commit.envelope is not None
            and not acceptance.envelope_created):
        _log(deps, "envelope_suppressed_by_cap", level="warn", wamid=message_id,
             tier=tier, at=iso_z(now))
    for event, fields in commit.events:
        _log(deps, event, at=iso_z(now), **fields)
    return result


async def _apply_status(status_obj: dict, deps: CFDeps, now: datetime) -> None:
    """webhook._handle_status against a recording shim, then one D1 write
    per recorded effect. Raises on storage failure (caller answers 503)."""
    shim = _PlanStore(message_id="", now=now, kv={}, counters={},
                      month_counters={}, draft_turns={}, never_counts={},
                      seq_value=0)
    webhook._handle_status(status_obj=status_obj, config=deps.config, store=shim)
    for item in shim.statuses:
        await deps.store.record_delivery_status(
            item["wamid"], item["status"], ts=item["ts"],
            billable=item["billable"], category=item["category"],
            error_code=item["error_code"])
    for key, value in shim.kv_writes:
        await deps.store.kv_set(key, value)


async def handle_webhook(method: str, headers: dict, raw_body: bytes, *,
                         deps: CFDeps, now: datetime | None = None,
                         query: dict | None = None) -> tuple[int, bytes]:
    """Serverless-shaped entry point. Returns ``(status, body)``.

    Mirrors ``webhook.handle_request`` outcome-for-outcome; the differences
    are mechanical (async D1/R2/HTTP, stdout logger) plus the pre-parse
    heal draining D1-backed unpushed envelopes instead of a file spool.
    """
    now = now or datetime.now(UTC)
    config = deps.config
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}

    if str(method).upper() == "GET":
        return webhook.verify_hub(query or {}, config)
    if str(method).upper() != "POST":
        return 405, b"method not allowed"

    if len(raw_body) > config.max_body_bytes:
        _log(deps, "oversize_body", level="warn", bytes=len(raw_body), at=iso_z(now))
        return 413, b"payload too large"

    signature = headers.get(webhook.GRAPH_SIGNATURE_HEADER.lower())
    if not webhook.verify_signature(raw_body, signature, config.wa_app_secret):
        _log(deps, "bad_signature", level="warn", at=iso_z(now))
        return 403, b"forbidden"

    # Heal deferred envelope pushes first — best-effort, never fatal.
    try:
        await push_unpushed(deps, now, limit=20)
    except Exception as exc:
        _log(deps, "spool_backlog_failed", level="warn", error=str(exc), at=iso_z(now))

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _log(deps, "unparseable_body", level="warn", at=iso_z(now))
        return 400, b"bad request"

    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        _log(deps, "ignored_non_waba_object", level="warn", at=iso_z(now))
        return 200, b"EVENT_RECEIVED"

    entries = payload.get("entry") if isinstance(payload.get("entry"), list) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes") if isinstance(entry.get("changes"), list) else []
        for change in changes:
            if not isinstance(change, dict) or change.get("field") != "messages":
                continue
            value = change.get("value", {}) if isinstance(change.get("value"), dict) else {}
            if value.get("messaging_product") != "whatsapp":
                continue
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            incoming_phone_id = str(metadata.get("phone_number_id") or "")
            if incoming_phone_id != config.wa_phone_number_id:
                _log(deps, "ignored_wrong_phone_number_id", level="warn",
                     incoming_phone_number_id=incoming_phone_id, at=iso_z(now))
                continue

            for status_obj in value.get("statuses") or []:
                try:
                    await _apply_status(status_obj, deps, now)
                except Exception as exc:
                    _log(deps, "status_write_failed", level="error",
                         error=str(exc), at=iso_z(now))
                    return 503, b"temporarily unavailable"

            profile_by_waid: dict[str, str] = {}
            fallback_profile = ""
            for contact in value.get("contacts") or []:
                if isinstance(contact, dict):
                    pname = str((contact.get("profile") or {}).get("name", ""))
                    c_waid = str(contact.get("wa_id") or "").strip().lstrip("+")
                    if c_waid and pname:
                        profile_by_waid[c_waid] = pname
                    if pname and not fallback_profile:
                        fallback_profile = pname

            for message in value.get("messages") or []:
                if not isinstance(message, dict):
                    continue
                sender_digits = str(message.get("from") or "").strip().lstrip("+")
                pname = profile_by_waid.get(sender_digits, fallback_profile)
                if pname:
                    message = {**message, "_profile_name": pname}
                try:
                    await _handle_cf_message(message, deps, now)
                except (_DurableFailure, CFStoreError) as exc:
                    _log(deps, "durable_write_failed", level="error",
                         error=str(exc), at=iso_z(now))
                    return 503, b"temporarily unavailable"
                except Exception as exc:
                    _log(deps, "durable_write_failed", level="error",
                         error=str(exc), at=iso_z(now))
                    return 503, b"temporarily unavailable"
    return 200, b"EVENT_RECEIVED"


async def _write_heartbeat(deps: CFDeps, now: datetime) -> dict:
    store = deps.store
    config = deps.config
    body = {
        "v": 1,
        "kind": "heartbeat",
        "ts": iso_z(now),
        "version": "0.1.0",
        "platform_blocked": await store.platform_blocked(),
        "clock_suspect": await store.clock_suspect(),
        "templates_today": await store.count_today("templates", tier="T0", now=now),
        "paid_template_kes_cents_today": await store.count_today(
            "paid_template_kes_cents", tier="T0", now=now),
        "service_messages_month": await store.count_month("service_messages", now=now),
        "not_stored": (await store.count_today("not_stored", tier="T0", now=now)
                       + await store.count_today("not_stored", tier="T2", now=now)),
    }
    signed = envelope_mod.sign(body, config.mac_key)
    data = envelope_mod.envelope_bytes(signed)
    await deps.backend.put_mutable(config.heartbeat_prefix, "alive.json", data)
    _log(deps, "heartbeat_written", at=iso_z(now))
    return signed


async def _heartbeat_if_due(deps: CFDeps, now: datetime) -> bool:
    last = await deps.store.kv_get("heartbeat_at")
    if last and 0 <= now.timestamp() - float(last) < 15 * 60:
        return False
    await _write_heartbeat(deps, now)
    await deps.store.kv_set("heartbeat_at", str(now.timestamp()))
    return True


async def handle_scheduled(deps: CFDeps, now: datetime | None = None) -> dict:
    """One periodic pass (Cron Trigger): recovery, replies, reminder logs,
    reminders, heartbeat, retention. Each step isolated; one fenced lease
    across isolates. Mirrors ``worker.run_once`` step-for-step."""
    now = now or datetime.now(UTC)
    try:
        lease_expiry = await deps.store.acquire_cron_lease(now)
    except Exception as exc:
        _log(deps, "cron_lease_failed", level="error", error=str(exc), at=iso_z(now))
        return {"status": "error"}
    if lease_expiry is None:
        return {"status": "lease_held"}
    config = deps.config
    steps = (
        ("staged", lambda: push_unpushed(deps, now, limit=100)),
        ("replies", lambda: outbox_flush(config=config, store=deps.store,
                                         transport=deps.transport,
                                         logger=deps.logger, now=now)),
        ("reminder_logs", lambda: push_ready_logs(
            config=config, store=deps.store, backend=deps.backend,
            logger=deps.logger, now=now)),
        # With no owner on the line, nothing of the owner's goes to that number.
        *([("reminders", lambda: reminders_tick(
            backend=deps.backend, config=config, store=deps.store,
            transport=deps.transport, logger=deps.logger, now=now))] if config.owner_texts else []),
        ("heartbeat", lambda: _heartbeat_if_due(deps, now)),
        ("purge", lambda: deps.store.purge(
            now, content_hours=config.content_retention_hours,
            metadata_days=config.metadata_retention_days)),
    )
    result: dict = {"status": "ok"}
    try:
        for name, step in steps:
            try:
                result[name] = await step()
            except Exception as exc:
                result[name] = "error"
                _log(deps, "worker_step_failed", level="error", step=name,
                     error=str(exc), at=iso_z(now))
    finally:
        try:
            await deps.store.release_cron_lease(lease_expiry)
        except Exception:
            pass  # expiry still bounds the lease if release itself fails
    return result
