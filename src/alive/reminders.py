"""Reminder firing — write-ahead, capped, honest, S-0 template-packed.

Rules (design §2.4.4 + BUILD-10, binding):

* the alive layer is the ONLY sender on the messaging channel;
* outside the 24-hour customer service window, ONLY an approved S-0 utility
  template from ``alive.templates.S0_TEMPLATE_PACK`` may be sent — free-form
  cold sends are impossible in the transport;
* per ``(commitment_id, remind_at)`` a write-ahead row exists before the
  send. A crash between the row and the send leaves ``status='pending'``,
  which on restart is moved to ``unknown`` — NEVER re-sent;
* nothing fires more than ``late_grace_seconds`` after ``remind_at``;
  a late one is logged ``missed``;
* the paid utility-template cap (``config.max_templates_per_day``) is
  enforced HERE in code and atomically in ``transport.py``, and journaled per
  send with KES-cents arithmetic (52 KES-cents ≈ KES 0.52 / $0.0040 per
  delivered utility template in Kenya);
* if a second reminder time fires for a commitment that already had an earlier
  ``sent`` reminder, ``elaria_already_sent_knock_v1`` is chosen automatically;
* a snapshot older than ``stale_mirror_days`` stops firing (B11), and the
  owner is told once via ``mirror_stale_v1`` (subject to the daily cap);
* ``PLATFORM_BLOCKED`` is terminal: stop sending, journal, wait for the
  owner. No other path, no other number, no retry.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import envelope as envelope_mod
from .config import (
    EST_TEMPLATE_COST_KES_CENTS,
    EST_TEMPLATE_COST_USD,
    AliveConfig,
)
from .journal import iso_now, log_event
from .mirror import is_stale, load_mirror
from .store import AliveStore
from .templates import TEMPLATE_MIRROR_STALE, select_template_for_item
from .transport import PlatformBlocked, TemplateCapReached, TransportError


def _parse_ts(value):
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def send_reminder(*, backend, config: AliveConfig, store: AliveStore,
                  transport, item, remind_at: str, now: datetime) -> str:
    """Fire one S-0 utility-template reminder. Journals before and after send."""
    commitment_id = int(item.id)

    # paid-template cap — enforced in code, every call, no exceptions
    sent_today = max(
        store.count_today("templates", tier="T0", now=now),
        store.count_template_attempts_today(now=now),
    )
    if sent_today >= config.max_templates_per_day:
        store.record_fired(commitment_id, remind_at, "capped", now=now)
        log_event(config.state_dir, "template_cap_reached", level="warn",
                  commitment_id=commitment_id, cap=config.max_templates_per_day,
                  sent_today=sent_today)
        return "capped"

    if item.content_free and not config.content_free_secret_reminders:
        log_event(config.state_dir, "content_free_suppressed",
                  commitment_id=commitment_id)
        store.record_fired(commitment_id, remind_at, "missed", now=now)
        return "missed"

    prior_sent = store.first_fired_for_commitment(commitment_id)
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

    store.record_fired(commitment_id, remind_at, "pending", now=now)  # write-ahead
    log_event(
        config.state_dir,
        "reminder_sending",
        commitment_id=commitment_id,
        remind_at=remind_at,
        template=spec.name,
        template_kind=spec.kind,
        cost_usd_est=EST_TEMPLATE_COST_USD,
        cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS,
    )
    try:
        try:
            response = transport.send_utility_template(
                config.owner_e164, spec.name, [topic, second_param], now=now)
        except TypeError:
            response = transport.send_utility_template(
                config.owner_e164, spec.name, [topic, second_param])
    except TemplateCapReached:
        store.record_fired(commitment_id, remind_at, "capped", now=now)
        log_event(config.state_dir, "template_cap_reached", level="warn",
                  commitment_id=commitment_id, cap=config.max_templates_per_day)
        return "capped"
    except PlatformBlocked as exc:
        store.record_fired(commitment_id, remind_at, "unknown", now=now)
        store.kv_set("platform_blocked", "1")
        log_event(config.state_dir, "platform_blocked", level="error",
                  detail=str(exc))
        return "platform_blocked"
    except TransportError as exc:
        store.record_fired(commitment_id, remind_at, "failed", now=now)
        log_event(config.state_dir, "reminder_failed", level="error",
                  commitment_id=commitment_id, error=str(exc))
        return "failed"

    wamid = None
    try:
        wamid = response["messages"][0]["id"]
    except (KeyError, IndexError, TypeError):
        wamid = None
    store.record_fired(commitment_id, remind_at, "sent", wamid=wamid, now=now)
    paid_count = store.increment("templates", tier="T0", now=now)
    kes_cents_today = store.increment(
        "paid_template_kes_cents", tier="T0", now=now, amount=EST_TEMPLATE_COST_KES_CENTS)

    log_event(
        config.state_dir,
        "paid_template_journaled",
        commitment_id=commitment_id,
        template=spec.name,
        template_kind=spec.kind,
        wamid=wamid,
        templates_sent_today=paid_count,
        cap_per_day=config.max_templates_per_day,
        cost_usd_est=EST_TEMPLATE_COST_USD,
        cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS,
        spent_kes_cents_today_est=kes_cents_today,
    )

    # reminder_log envelope — the only record the laptop will see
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
        "sent_at": iso_now(),
        "remind_at": remind_at,
    }
    seq = store.next_seq()
    signed = envelope_mod.sign(body, config.mac_key)
    data = envelope_mod.envelope_bytes(signed)
    name = envelope_mod.envelope_name(now, seq, data)
    try:
        backend.put(config.reminder_log_prefix, name, data)
    except Exception as exc:
        defer_reminder_log(config, name, data)
        log_event(config.state_dir, "reminder_log_write_failed", level="error",
                  commitment_id=commitment_id, error=str(exc))
    return "sent"


def defer_reminder_log(config, name: str, data: bytes) -> None:
    """Keep an unpushed reminder_log so the worker can push it later."""
    pending = Path(config.state_dir) / "spool-log"
    try:
        pending.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = pending / f"{name}.tmp"
        tmp.touch(mode=0o600)
        tmp.write_bytes(data)
        tmp.replace(pending / name)
    except OSError as exc:
        log_event(config.state_dir, "reminder_log_spool_failed", level="error",
                  error=str(exc))


def tick(*, backend, config: AliveConfig, store: AliveStore,
         transport, now: datetime | None = None) -> dict:
    """One firing pass. Idempotent; safe to call every minute."""
    now = now or datetime.now(UTC)
    result = {"status": "ok", "sent": 0, "missed": 0, "capped": 0,
              "skipped": 0, "stale": False}

    if store.platform_blocked():
        result["status"] = "platform_blocked"
        return result
    if store.clock_suspect():
        result["status"] = "clock_suspect"
        log_event(config.state_dir, "firing_paused_clock_suspect", level="warn")
        return result

    mirror = load_mirror(backend, config.commitments_prefix, config.mac_key, now=now)
    if not mirror.verified:
        result["status"] = "mirror_unavailable"
        result["error"] = mirror.error
        return result

    if is_stale(mirror, config.stale_mirror_days, now=now):
        result["stale"] = True
        if (store.kv_get("stale_notified", "0") or "0") != "1":
            used = max(
                store.count_today("templates", tier="T0", now=now),
                store.count_template_attempts_today(now=now),
            )
            if used >= config.max_templates_per_day:
                log_event(config.state_dir, "stale_notice_capped", level="warn",
                          cap=config.max_templates_per_day)
            else:
                store.kv_set("stale_notified", "1")
                try:
                    stale_params = [f"{mirror.generated_at:%Y-%m-%d}"]
                    try:
                        resp = transport.send_utility_template(
                            config.owner_e164, TEMPLATE_MIRROR_STALE, stale_params, now=now)
                    except TypeError:
                        resp = transport.send_utility_template(
                            config.owner_e164, TEMPLATE_MIRROR_STALE, stale_params)
                    paid_count = store.increment("templates", tier="T0", now=now)
                    kes_cents = store.increment(
                        "paid_template_kes_cents", tier="T0", now=now,
                        amount=EST_TEMPLATE_COST_KES_CENTS)
                    wamid = None
                    try:
                        wamid = resp["messages"][0]["id"]
                    except (KeyError, IndexError, TypeError):
                        wamid = None
                    log_event(
                        config.state_dir,
                        "paid_template_journaled",
                        commitment_id=None,
                        template=TEMPLATE_MIRROR_STALE,
                        template_kind="mirror_stale",
                        wamid=wamid,
                        templates_sent_today=paid_count,
                        cap_per_day=config.max_templates_per_day,
                        cost_usd_est=EST_TEMPLATE_COST_USD,
                        cost_kes_cents_est=EST_TEMPLATE_COST_KES_CENTS,
                        spent_kes_cents_today_est=kes_cents,
                    )
                except (PlatformBlocked, TransportError) as exc:
                    if isinstance(exc, PlatformBlocked):
                        store.kv_set("platform_blocked", "1")
                    log_event(config.state_dir, "stale_notice_failed", level="error",
                              error=str(exc))
                log_event(config.state_dir, "mirror_stale_notices_owner",
                          generated_at=str(mirror.generated_at))
        result["status"] = "stale"
        return result

    if (store.kv_get("stale_notified", "0") or "0") == "1":
        store.kv_set("stale_notified", "0")  # fresh again: reset the one-shot

    grace = timedelta(seconds=config.late_grace_seconds)
    for item in mirror.items:
        for remind_at in item.remind_at:
            fire_at = _parse_ts(remind_at)
            if fire_at is None:
                continue
            row = store.fired_row(item.id, remind_at)
            if row is not None:
                if row["status"] == "pending":
                    store.record_fired(item.id, remind_at, "unknown", now=now)
                    log_event(config.state_dir, "reminder_unknown_after_crash",
                              level="warn", commitment_id=item.id,
                              remind_at=remind_at)
                continue
            if now > fire_at + grace:
                store.record_fired(item.id, remind_at, "missed", now=now)
                log_event(config.state_dir, "reminder_missed", commitment_id=item.id,
                          remind_at=remind_at)
                result["missed"] += 1
                continue
            if now >= fire_at:
                outcome = send_reminder(backend=backend, config=config, store=store,
                                        transport=transport, item=item,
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
    return result
