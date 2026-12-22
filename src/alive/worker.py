"""The periodic pass: recovery, retries, sync backlog, reminders, retention.

Everything here is transport-only and S-0. It can re-try work the webhook
already decided on; it decides nothing new and holds no authority.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import envelope as envelope_mod
from . import heartbeat, journal, outbox, reminders
from .journal import log_event
from .webhook import push_backlog, recover_staged

HEARTBEAT_EVERY_SECONDS = 15 * 60


def push_reminder_logs(config, backend) -> int:
    pushed = 0
    pending = Path(config.state_dir) / "spool-log"
    for path in sorted(pending.glob("*.json")):
        try:
            backend.put(config.reminder_log_prefix, path.name, path.read_bytes())
        except Exception as exc:
            log_event(config.state_dir, "reminder_log_push_deferred", level="warn",
                      error=str(exc))
            continue
        path.unlink(missing_ok=True)
        pushed += 1
    return pushed


def prune_spool(config, now: datetime) -> int:
    """Delete local envelope copies that reached the sync folder and aged out.

    An envelope that has NOT been pushed is kept however old it is: it is the
    only copy of something the owner was told is queued.
    """
    spool = Path(config.state_dir) / "spool"
    cutoff = now - timedelta(hours=config.content_retention_hours)
    removed = 0
    for marker in spool.glob("*.json.pushed"):
        name = marker.name.removesuffix(".pushed")
        parsed = envelope_mod.parse_name(name)
        if parsed is None:
            continue
        written = datetime.strptime(parsed["ts"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if written < cutoff:
            (spool / name).unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            removed += 1
    return removed


def purge(*, config, store, now: datetime) -> None:
    store.purge(now, content_hours=config.content_retention_hours,
                metadata_days=config.metadata_retention_days)
    prune_spool(config, now)
    before = now - timedelta(days=config.metadata_retention_days)
    journal.prune(config.state_dir, before=before.strftime("%Y-%m-%dT%H:%M:%SZ"))


def _heartbeat_if_due(*, config, store, backend, now: datetime) -> bool:
    last = store.kv_get("heartbeat_at")
    if last and 0 <= now.timestamp() - float(last) < HEARTBEAT_EVERY_SECONDS:
        return False
    heartbeat.write_heartbeat(backend=backend, config=config, store=store, now=now)
    store.kv_set("heartbeat_at", str(now.timestamp()))
    return True


def run_once(*, config, store, backend, transport, now: datetime | None = None) -> dict:
    """Call about once a minute. Each step is isolated: one failing (a sync
    outage, a bad mirror) never stops the others."""
    now = now or datetime.now(UTC)
    steps = (
        ("staged", lambda: recover_staged(config, store)),
        ("replies", lambda: outbox.flush(config=config, store=store,
                                         transport=transport, now=now)),
        ("inbox_push", lambda: push_backlog(config, backend)),
        ("reminder_logs", lambda: push_reminder_logs(config, backend)),
        ("reminders", lambda: reminders.tick(backend=backend, config=config, store=store,
                                             transport=transport, now=now)),
        ("heartbeat", lambda: _heartbeat_if_due(config=config, store=store,
                                                backend=backend, now=now)),
        ("purge", lambda: purge(config=config, store=store, now=now)),
    )
    result: dict = {}
    for name, step in steps:
        try:
            result[name] = step()
        except Exception as exc:
            result[name] = "error"
            log_event(config.state_dir, "worker_step_failed", level="error",
                      step=name, error=str(exc))
    return result
