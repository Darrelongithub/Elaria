"""Durable reply outbox: at-most-once delivery with safe retries.

A reply is written to SQLite in the same transaction that accepts the inbound
message (``AliveStore.accept``). Delivery then follows one rule, the design's
"an unsent ack is better than a double ack":

* retried ONLY when Meta definitely did not accept the message (rate limit,
  connection refused, DNS failure) — bounded, with backoff;
* anything ambiguous (timeout, 5xx, crash mid-send) becomes ``unknown`` and is
  never sent again;
* window closed, budget spent or account blocked become ``dead``.

The recipient number and text are blanked as soon as a row is terminal.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .journal import log_event
from .transport import (
    OutsideServiceWindow,
    PlatformBlocked,
    ReplyCapReached,
    RetryableSendError,
)

#: seconds to wait after attempt 1, 2, 3, 4; the 5th failure is final.
BACKOFF_SECONDS = (30, 120, 600, 3600)


def deliver(message_id: str, *, config, store, transport, now: datetime | None = None) -> str | None:
    """Try one queued reply. Returns its new state, or None if not claimable.

    Never raises for a send failure.
    """
    now = now or datetime.now(UTC)
    row = store.claim_reply(message_id, now)
    if row is None:
        return None

    def done(state: str, reason: str | None = None, retry_at: datetime | None = None) -> str:
        store.finish_reply(message_id, state, now, reason=reason, retry_at=retry_at)
        return state

    if store.platform_blocked():
        return done("dead", "platform_blocked")
    try:
        transport.send_service_reply(row["recipient"], row["body"], now=now)
    except OutsideServiceWindow:
        log_event(config.state_dir, "reply_window_expired", level="warn", wamid=message_id)
        return done("dead", "window_closed")
    except ReplyCapReached:
        log_event(config.state_dir, "reply_cap_reached", level="warn", wamid=message_id)
        return done("dead", "reply_cap")
    except PlatformBlocked as exc:
        store.kv_set("platform_blocked", "1")
        log_event(config.state_dir, "platform_blocked", level="error", detail=str(exc))
        return done("dead", "platform_blocked")
    except RetryableSendError as exc:
        attempts = int(row["attempts"])
        log_event(config.state_dir, "reply_not_sent", level="warn", wamid=message_id,
                  attempts=attempts, error=str(exc))
        if attempts > len(BACKOFF_SECONDS):
            return done("dead", "retries_exhausted")
        return done("pending", "retry",
                    now + timedelta(seconds=BACKOFF_SECONDS[attempts - 1]))
    except Exception as exc:
        log_event(config.state_dir, "reply_failed", level="warn", wamid=message_id,
                  error=str(exc))
        return done("unknown", "ambiguous")
    return done("sent")


def flush(*, config, store, transport, now: datetime | None = None) -> dict[str, int]:
    """Recover interrupted sends, then deliver everything that is due."""
    now = now or datetime.now(UTC)
    result = {"recovered_unknown": store.recover_stale_replies(now)}
    for message_id in store.due_replies(now):
        state = deliver(message_id, config=config, store=store, transport=transport, now=now)
        if state:
            result[state] = result.get(state, 0) + 1
    return result
