"""Durable reply outbox delivery for Cloudflare — the async twin of
``alive.outbox`` with identical decisions:

* a reply row was written to D1 in the same batch that accepted the inbound
  message; delivery claims it under a lease + fence (``cf_store``);
* retried ONLY when Meta definitely did not accept it (rate limit, no
  connection) — bounded, with the same backoff;
* anything ambiguous (timeout, 5xx, crash mid-send, expired lease) becomes
  ``unknown`` and is never sent again;
* window closed / budget spent / account blocked become ``dead``.

"An unsent ack is better than a double ack" — and a double-spent reply
budget is worse than either, which is why the attempt_key is the claim
fence: one claim can spend at most once, and a stale claim's completion is
fenced out.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .cf_store import CFStore, iso_z
from .cf_transport import (
    CFWhatsAppTransport,
    OutsideServiceWindow,
    PlatformBlocked,
    ReplyCapReached,
    RetryableSendError,
)

#: seconds to wait after attempt 1, 2, 3, 4; the 5th failure is final.
#: Parity with alive.outbox.BACKOFF_SECONDS.
BACKOFF_SECONDS = (30, 120, 600, 3600)


async def deliver(message_id: str, *, config, store: CFStore,
                  transport: CFWhatsAppTransport, logger,
                  now: datetime | None = None,
                  lease_seconds: int = 120) -> str | None:
    """Try one queued reply. Returns its new state, or None if not claimable
    (already handled, not yet due, or a live claim owns it). Never raises
    for a send failure."""
    now = now or datetime.now(UTC)
    row = await store.claim_reply(message_id, now, lease_seconds=lease_seconds)
    if row is None:
        return None
    fence = int(row["fence"])

    async def done(state: str, reason: str | None = None,
                   retry_at: datetime | None = None, wamid: str | None = None) -> str:
        finished = await store.finish_reply(
            message_id, fence, state, now, reason=reason,
            retry_at=retry_at, wamid=wamid)
        if not finished:
            logger("reply_finish_stale", level="warn", wamid=message_id,
                   fence=fence, at=iso_z(now))
            return "stale"
        return state

    if await store.platform_blocked():
        return await done("dead", "platform_blocked")
    try:
        response = await transport.send_service_reply(
            row["recipient"], row["body"], now=now,
            attempt_key=f"reply:{message_id}:{fence}")
    except OutsideServiceWindow:
        logger("reply_window_expired", level="warn", wamid=message_id, at=iso_z(now))
        return await done("dead", "window_closed")
    except ReplyCapReached:
        logger("reply_cap_reached", level="warn", wamid=message_id, at=iso_z(now))
        return await done("dead", "reply_cap")
    except PlatformBlocked as exc:
        await store.kv_set("platform_blocked", "1")
        logger("platform_blocked", level="error", detail=str(exc), at=iso_z(now))
        return await done("dead", "platform_blocked")
    except RetryableSendError as exc:
        attempts = int(row["attempts"])
        logger("reply_not_sent", level="warn", wamid=message_id,
               attempts=attempts, error=str(exc), at=iso_z(now))
        if attempts > len(BACKOFF_SECONDS):
            return await done("dead", "retries_exhausted")
        return await done("pending", "retry",
                          now + timedelta(seconds=BACKOFF_SECONDS[attempts - 1]))
    except Exception as exc:
        logger("reply_failed", level="warn", wamid=message_id,
               error=str(exc), at=iso_z(now))
        return await done("unknown", "ambiguous")
    wamid = None
    try:
        wamid = str(response["messages"][0]["id"])
    except (KeyError, IndexError, TypeError):
        wamid = None
    return await done("sent", wamid=wamid)


async def flush(*, config, store: CFStore, transport: CFWhatsAppTransport,
                logger, now: datetime | None = None) -> dict[str, int]:
    """Recover interrupted sends (to ``unknown``, never resend), then
    deliver everything due."""
    now = now or datetime.now(UTC)
    result = {"recovered_unknown": await store.recover_stale_replies(now)}
    for message_id in await store.due_replies(now):
        state = await deliver(message_id, config=config, store=store,
                              transport=transport, logger=logger, now=now)
        if state:
            result[state] = result.get(state, 0) + 1
    return result
