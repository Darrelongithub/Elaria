"""Reminder firing for Cloudflare — the async twin of ``alive.reminders``.

Same binding rules, same write-ahead honesty:

* per ``(commitment_id, remind_at)`` a ``fired`` row exists before any send,
  and the reminder-log envelope gets its durable ``pending_objects`` row in
  the same breath; a crash between write-ahead and send leaves the row
  ``pending``, which the next tick moves to ``unknown`` — NEVER re-sent
  (the pending log row is then marked ``dead``: no log is fabricated for a
  send whose outcome is unknown);
* outside the 24h window only an approved S-0 utility template may fire,
  only to the owner, reserved in D1 before HTTP (daily cap default 3,
  hard ceiling 10 in config; monthly cap default 30, ceiling 100);
* grace window, content-free suppression, stale-mirror one-shot notice,
  already-sent knock selection and ``PLATFORM_BLOCKED`` terminality mirror
  ``reminders.tick`` step for step.

The mirror is read from R2 (the bucket the laptop exports commitments to)
and verified exactly as ``alive.mirror.load_mirror`` verifies it: name hash,
MAC, envelope version; anything unverifiable is treated as absent.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import envelope as envelope_mod
from .cf_r2 import R2ObjectConflict, R2SyncBackend, R2SyncError
from .cf_store import CFStore, iso_z
from .cf_transport import (
    CFWhatsAppTransport,
    PlatformBlocked,
    TemplateCapReached,
    TransportError,
)
from .config import (
    EST_TEMPLATE_COST_KES_CENTS,
    EST_TEMPLATE_COST_USD,
    AliveConfig,
)
from .templates import TEMPLATE_MIRROR_STALE, select_template_for_item


@dataclass
class MirrorItem:
    id: int
    topic: str
    due: str | None
    remind_at: list[str]
    origin: str
    knock_id: int | None
    content_free: bool
    template_kind: str | None = None


@dataclass
class Mirror:
    generated_at: datetime | None
    laptop_seq: int | None
    items: list[MirrorItem]
    source_file: str | None
    verified: bool
    error: str | None
    age_days: float | None


def _parse_ts(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


async def load_mirror_async(backend: R2SyncBackend, commitments_prefix: str,
                            mac_key: str, *, now: datetime | None = None) -> Mirror:
    """Async twin of ``alive.mirror.load_mirror`` (same verification, same
    newest-snapshot choice, same malformed-item skipping)."""
    now = now or datetime.now(UTC)
    try:
        names = await backend.list(commitments_prefix)
    except Exception as exc:
        return Mirror(None, None, [], None, False, f"remote unreachable: {exc}", None)

    candidates = []
    for name in names:
        if name == "LATEST":
            continue
        parsed = envelope_mod.parse_name(name)
        if parsed:
            candidates.append((parsed["ts"], name))
    if not candidates:
        return Mirror(None, None, [], None, False, "no snapshot in commitments/", None)
    candidates.sort()
    _, newest = candidates[-1]

    try:
        data = await backend.get(commitments_prefix, newest)
    except Exception as exc:
        return Mirror(None, None, [], newest, False, f"remote unreachable: {exc}", None)

    envelope, error = envelope_mod.load_verified(newest, data, mac_key)
    if envelope is None:
        return Mirror(None, None, [], newest, False, error, None)

    generated = _parse_ts(envelope.get("generated_at"))
    age_days = ((now - generated).total_seconds() / 86400) if generated else None
    items: list[MirrorItem] = []
    for raw in envelope.get("items", []):
        try:
            items.append(MirrorItem(
                id=int(raw["id"]),
                topic=str(raw.get("topic", ""))[:300],
                due=raw.get("due"),
                remind_at=[str(x) for x in raw.get("remind_at", [])][:10],
                origin=str(raw.get("origin", "")),
                knock_id=int(raw["knock_id"]) if raw.get("knock_id") is not None else None,
                content_free=bool(raw.get("content_free", False)),
                template_kind=(str(raw["template_kind"])
                               if raw.get("template_kind") else None),
            ))
        except (KeyError, TypeError, ValueError):
            continue
    return Mirror(generated, envelope.get("laptop_seq"), items, newest, True, None, age_days)


def _is_stale(mirror: Mirror, stale_days: int) -> bool:
    return mirror.age_days is not None and mirror.age_days > stale_days


async def _load_kind_async(backend: R2SyncBackend, prefix: str, mac_key: str,
                           kind: str) -> dict | None:
    """Newest verified envelope of a kind in a laptop prefix (twin of
    ``alive.mirror._load_kind``)."""
    try:
        names = await backend.list(prefix)
    except Exception:
        return None
    best: dict | None = None
    best_name = ""
    for name in names:
        parsed = envelope_mod.parse_name(name)
        if not parsed:
            continue
        try:
            data = await backend.get(prefix, name)
        except Exception:
            continue
        envelope, _error = envelope_mod.load_verified(name, data, mac_key)
        if envelope is None or envelope.get("kind") != kind:
            continue
        if name > best_name:
            best, best_name = envelope, name
    return best


async def load_t1_hashes_async(backend, commitments_prefix: str,
                               mac_key: str) -> set[str]:
    envelope = await _load_kind_async(backend, commitments_prefix, mac_key, "t1_allowlist")
    if not envelope:
        return set()
    hashes = envelope.get("hashes")
    if not isinstance(hashes, list):
        return set()
    return {str(x) for x in hashes[:50]}


async def load_public_card_async(backend, commitments_prefix: str,
                                 mac_key: str) -> dict | None:
    return await _load_kind_async(backend, commitments_prefix, mac_key, "public_card")


def busy_days(mirror: Mirror, *, now: datetime, weeks_ahead: int = 2) -> dict[int, int]:
    """Weekday -> count of mirrored commitments due in the horizon.
    Parity with ``alive.mirror.busy_days``: intervals only, never topics."""
    horizon = now + timedelta(days=7 * weeks_ahead)
    counts: dict[int, int] = {}
    for item in mirror.items:
        due = _parse_ts(item.due)
        if due is None or due > horizon:
            continue
        counts[due.weekday()] = counts.get(due.weekday(), 0) + 1
    return counts


async def push_ready_logs(*, config: AliveConfig, store: CFStore,
                          backend: R2SyncBackend, logger, now: datetime,
                          limit: int = 100) -> dict:
    """Push finished reminder-log envelopes to R2 (put-once). A conflict or
    outage leaves the row ``ready`` for the next pass — never overwritten."""
    pushed = failed = 0
    for row in await store.pending_objects("ready", limit=limit):
        data = base64.b64decode(row["data_b64"])
        try:
            await backend.put_once(row["prefix"], row["name"], data)
        except R2ObjectConflict:
            logger("reminder_log_conflict", level="error", key=row["key"],
                   at=iso_z(now))
            await store.set_pending_object_state(row["key"], "dead", now)
            failed += 1
            continue
        except Exception as exc:
            logger("reminder_log_push_deferred", level="warn", key=row["key"],
                   error=str(exc), at=iso_z(now))
            failed += 1
            continue
        await store.mark_pending_pushed(row["key"], now)
        pushed += 1
    return {"pushed": pushed, "failed": failed}


async def _reconcile_pending_logs(*, store: CFStore, logger, now: datetime) -> int:
    """Pending log rows whose fired row is terminally not-sent are dead:
    their send outcome is unknown/failed, so no 'sent' log is fabricated."""
    dead = 0
    for row in await store.pending_objects("pending", limit=100):
        try:
            meta = json.loads(row["meta"] or "{}")
            fired = await store.fired_row(int(meta["commitment_id"]), str(meta["remind_at"]))
        except (ValueError, KeyError, TypeError):
            continue
        if fired and fired["status"] in ("unknown", "failed", "missed", "capped"):
            await store.set_pending_object_state(row["key"], "dead", now)
            logger("reminder_log_dead", level="warn", key=row["key"],
                   fired_status=fired["status"], at=iso_z(now))
            dead += 1
    return dead


async def send_reminder(*, backend: R2SyncBackend, config: AliveConfig,
                        store: CFStore, transport: CFWhatsAppTransport,
                        logger, item: MirrorItem, remind_at: str,
                        now: datetime) -> str:
    """Fire one S-0 utility-template reminder. Journals before and after."""
    commitment_id = int(item.id)

    sent_today = max(
        await store.count_today("templates", tier="T0", now=now),
        await store.count_template_attempts(now),
    )
    if sent_today >= config.max_templates_per_day:
        await store.record_fired(commitment_id, remind_at, "capped", now=now)
        logger("template_cap_reached", level="warn", commitment_id=commitment_id,
               cap=config.max_templates_per_day, sent_today=sent_today, at=iso_z(now))
        return "capped"

    if item.content_free and not config.content_free_secret_reminders:
        logger("content_free_suppressed", commitment_id=commitment_id, at=iso_z(now))
        await store.record_fired(commitment_id, remind_at, "missed", now=now)
        return "missed"

    prior_sent = await store.first_fired_for_commitment(commitment_id)
    already_sent_at = prior_sent["remind_at"] if prior_sent else None

    topic = item.topic if not item.content_free else f"(private item #{commitment_id})"
    spec = select_template_for_item(
        topic=topic,
        due=getattr(item, "due", None),
        template_kind=getattr(item, "template_kind", None),
        already_sent_at=already_sent_at,
    )
    second_param = already_sent_at if already_sent_at else (
        item.due if spec.kind == "deadline" and getattr(item, "due", None) else remind_at
    )

    # Write-ahead: fired row + durable log row BEFORE any spend or packet.
    log_key = f"reminder:{commitment_id}:{remind_at}"
    await store.record_fired(commitment_id, remind_at, "pending", now=now)
    await store.put_pending_object(
        log_key, prefix=config.reminder_log_prefix,
        meta=json.dumps({"commitment_id": commitment_id, "remind_at": remind_at,
                         "template": spec.name, "template_kind": spec.kind}),
        now=now)
    log_seq = await store.allocate_seq()
    logger("reminder_sending", commitment_id=commitment_id, remind_at=remind_at,
           template=spec.name, template_kind=spec.kind,
           cost_usd_est=EST_TEMPLATE_COST_USD,
           cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS, at=iso_z(now))
    try:
        response = await transport.send_utility_template(
            config.owner_e164, spec.name, [topic, second_param], now=now,
            attempt_key=log_key)
    except TemplateCapReached:
        await store.record_fired(commitment_id, remind_at, "capped", now=now)
        await store.set_pending_object_state(log_key, "dead", now)
        logger("template_cap_reached", level="warn", commitment_id=commitment_id,
               cap=config.max_templates_per_day, at=iso_z(now))
        return "capped"
    except PlatformBlocked as exc:
        await store.record_fired(commitment_id, remind_at, "unknown", now=now)
        await store.set_pending_object_state(log_key, "dead", now)
        await store.kv_set("platform_blocked", "1")
        logger("platform_blocked", level="error", detail=str(exc), at=iso_z(now))
        return "platform_blocked"
    except TransportError as exc:
        await store.record_fired(commitment_id, remind_at, "failed", now=now)
        await store.set_pending_object_state(log_key, "dead", now)
        logger("reminder_failed", level="error", commitment_id=commitment_id,
               error=str(exc), at=iso_z(now))
        return "failed"

    wamid = None
    try:
        wamid = response["messages"][0]["id"]
    except (KeyError, IndexError, TypeError):
        wamid = None

    body = {
        "v": 1,
        "kind": "reminder_log",
        "commitment_id": commitment_id,
        "template": spec.name,
        "template_kind": spec.kind,
        "wamid": wamid,
        "status": "sent",
        "cost_usd_est": EST_TEMPLATE_COST_USD,
        "cost_kes_cents_est": EST_TEMPLATE_COST_KES_CENTS,
        "sent_at": iso_z(now),
        "remind_at": remind_at,
    }
    signed = envelope_mod.sign(body, config.mac_key)
    data = envelope_mod.envelope_bytes(signed)
    name = envelope_mod.envelope_name(now, log_seq, data)
    # Fired-sent and the pushable log commit together.
    await store.record_fired(commitment_id, remind_at, "sent", wamid=wamid, now=now)
    await store.finish_pending_object(log_key, name, data, now)
    paid_count = await store.increment_counter("templates", tier="T0", now=now)
    kes_cents_today = await store.increment_counter(
        "paid_template_kes_cents", tier="T0", now=now,
        amount=EST_TEMPLATE_COST_KES_CENTS)
    logger("paid_template_journaled", commitment_id=commitment_id,
           template=spec.name, template_kind=spec.kind, wamid=wamid,
           templates_sent_today=paid_count, cap_per_day=config.max_templates_per_day,
           cost_usd_est=EST_TEMPLATE_COST_USD,
           cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS,
           spent_kes_cents_today_est=kes_cents_today, at=iso_z(now))
    return "sent"


async def tick(*, backend: R2SyncBackend, config: AliveConfig, store: CFStore,
               transport: CFWhatsAppTransport, logger,
               now: datetime | None = None) -> dict:
    """One firing pass. Idempotent; safe to call every minute (cron lease
    in the caller serialises passes across isolates)."""
    now = now or datetime.now(UTC)
    result = {"status": "ok", "sent": 0, "missed": 0, "capped": 0,
              "skipped": 0, "stale": False}

    if await store.platform_blocked():
        result["status"] = "platform_blocked"
        return result
    if await store.clock_suspect():
        result["status"] = "clock_suspect"
        logger("firing_paused_clock_suspect", level="warn", at=iso_z(now))
        return result

    await _reconcile_pending_logs(store=store, logger=logger, now=now)

    mirror = await load_mirror_async(
        backend, config.commitments_prefix, config.mac_key, now=now)
    if not mirror.verified:
        result["status"] = "mirror_unavailable"
        result["error"] = mirror.error
        return result

    if _is_stale(mirror, config.stale_mirror_days):
        result["stale"] = True
        if (await store.kv_get("stale_notified", "0") or "0") != "1":
            used = max(
                await store.count_today("templates", tier="T0", now=now),
                await store.count_template_attempts(now),
            )
            if used >= config.max_templates_per_day:
                logger("stale_notice_capped", level="warn",
                       cap=config.max_templates_per_day, at=iso_z(now))
            else:
                await store.kv_set("stale_notified", "1")
                try:
                    stale_params = [f"{mirror.generated_at:%Y-%m-%d}"]
                    resp = await transport.send_utility_template(
                        config.owner_e164, TEMPLATE_MIRROR_STALE, stale_params,
                        now=now,
                        attempt_key=f"mirror_stale:{mirror.generated_at:%Y-%m-%d}")
                    paid_count = await store.increment_counter(
                        "templates", tier="T0", now=now)
                    kes_cents = await store.increment_counter(
                        "paid_template_kes_cents", tier="T0", now=now,
                        amount=EST_TEMPLATE_COST_KES_CENTS)
                    wamid = None
                    try:
                        wamid = resp["messages"][0]["id"]
                    except (KeyError, IndexError, TypeError):
                        wamid = None
                    logger("paid_template_journaled", commitment_id=None,
                           template=TEMPLATE_MIRROR_STALE,
                           template_kind="mirror_stale", wamid=wamid,
                           templates_sent_today=paid_count,
                           cap_per_day=config.max_templates_per_day,
                           cost_usd_est=EST_TEMPLATE_COST_USD,
                           cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS,
                           spent_kes_cents_today_est=kes_cents, at=iso_z(now))
                except (PlatformBlocked, TransportError) as exc:
                    if isinstance(exc, PlatformBlocked):
                        await store.kv_set("platform_blocked", "1")
                    logger("stale_notice_failed", level="error",
                           error=str(exc), at=iso_z(now))
                logger("mirror_stale_notices_owner",
                       generated_at=str(mirror.generated_at), at=iso_z(now))
        result["status"] = "stale"
        return result

    if (await store.kv_get("stale_notified", "0") or "0") == "1":
        await store.kv_set("stale_notified", "0")  # fresh again: reset one-shot

    grace = timedelta(seconds=config.late_grace_seconds)
    for item in mirror.items:
        for remind_at in item.remind_at:
            fire_at = _parse_ts(remind_at)
            if fire_at is None:
                continue
            row = await store.fired_row(item.id, remind_at)
            if row is not None:
                if row["status"] == "pending":
                    await store.record_fired(item.id, remind_at, "unknown", now=now)
                    logger("reminder_unknown_after_crash", level="warn",
                           commitment_id=item.id, remind_at=remind_at, at=iso_z(now))
                continue
            if now > fire_at + grace:
                await store.record_fired(item.id, remind_at, "missed", now=now)
                logger("reminder_missed", commitment_id=item.id,
                       remind_at=remind_at, at=iso_z(now))
                result["missed"] += 1
                continue
            if now >= fire_at:
                outcome = await send_reminder(
                    backend=backend, config=config, store=store,
                    transport=transport, logger=logger, item=item,
                    remind_at=remind_at, now=now)
                if outcome == "sent":
                    result["sent"] += 1
                elif outcome == "capped":
                    result["capped"] += 1
                elif outcome == "platform_blocked":
                    result["status"] = "platform_blocked"
                    return result
                else:
                    result["skipped"] += 1
    # Logs finished this pass go out now (the single host puts directly);
    # older ready rows are pushed by the scheduled reminder_logs step too.
    await push_ready_logs(config=config, store=store, backend=backend,
                          logger=logger, now=now)
    return result
