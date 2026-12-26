"""The laptop's private door into the Worker.

The laptop collects the owner's messages, tidies up after itself and answers.
Every request is signed with a key only the two of them hold, is good for two
minutes, and can do seven things. It can message the owner, and people who wrote to
the number themselves in the last 24 hours; nobody else.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
from datetime import UTC, datetime

from .envelope import unseal

PATH = "/laptop"
HEADER = "x-elaria-signature"
FRESH_S = 120
#: How recently the laptop must have called for the line to say it is on.
AWAKE_S = 60
SEEN = "laptop_seen"
#: How long to hold the laptop's question open for a message, and between looks.
HOLD_S, LOOK_S = 6.0, 0.3
#: "vault" holds the locked backup: written and read, never deleted from here.
_READS = frozenset({"inbox", "reminder_log", "heartbeat", "receipts", "commitments", "vault"})
_WRITES = frozenset({"receipts", "commitments", "vault"})
_DROPS = frozenset({"inbox", "reminder_log", "receipts", "commitments"})


def signature(body: bytes, mac_key: str) -> str:
    """Signed with a key derived for this door, so an envelope's mac can't open it."""
    key = hmac.new(mac_key.encode(), b"elaria laptop link v1", hashlib.sha256).digest()
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def awake(seen, now: datetime) -> bool:
    try:
        # The laptop calls all the time, so it is often seen a moment after `now` was read.
        return abs(now.timestamp() - float(seen)) < AWAKE_S
    except (TypeError, ValueError):
        return False


async def handle(method: str, headers: dict, body: bytes, *, deps, now: datetime | None = None) -> tuple[int, bytes]:
    now = now or datetime.now(UTC)
    given = {str(k).lower(): str(v) for k, v in (headers or {}).items()}.get(HEADER, "")
    if str(method).upper() != "POST" or len(body) > 200_000 or not hmac.compare_digest(
            given.encode(), signature(body, deps.config.mac_key).encode()):
        return 403, b"forbidden"
    try:
        ask = json.loads(body)
        do, prefix, name = str(ask["do"]), str(ask.get("prefix") or ""), str(ask.get("name") or "")
        fresh = abs(now.timestamp() - float(ask["at"])) <= FRESH_S
    except (ValueError, KeyError, TypeError):
        return 400, b"bad request"
    if not fresh:
        return 403, b"too old"
    try:
        if do == "list" and prefix in _READS:
            await deps.store.kv_set(SEEN, str(now.timestamp()))
            made = {"names": await deps.backend.list(prefix)}
        elif do == "wait":
            await deps.store.kv_set(SEEN, str(now.timestamp()))
            mark, looks = await deps.store.inbox_mark(), int(HOLD_S / LOOK_S)
            while mark == str(ask.get("mark") or "") and looks > 0:
                await asyncio.sleep(LOOK_S)
                mark, looks = await deps.store.inbox_mark(), looks - 1
            made = {"mark": mark}
        elif do == "get" and prefix in _READS:
            made = {"data": base64.b64encode(await deps.backend.get(prefix, name)).decode()}
        elif do == "put" and prefix in _WRITES:
            data = base64.b64decode(str(ask.get("data") or ""), validate=True)
            await (deps.backend.put_mutable if name == "LATEST" or prefix == "vault" else deps.backend.put)(prefix, name, data)
            made = {}
        elif do == "delete" and prefix in _DROPS:
            made = {"deleted": bool(await deps.backend.delete(prefix, name))}
        elif do == "say":
            # To the owner only; the 24-hour window and the daily cap still hold.
            text, key = str(ask.get("text") or "").strip()[:4000], str(ask.get("key") or "")
            if not text or not key or not deps.config.owner_texts:
                return 400, b"bad request"
            await deps.transport.send_service_reply(
                deps.config.owner_e164, text, now=now, attempt_key=f"laptop:{key[:100]}")
            made = {}
        elif do == "answer":
            # A guest: only the number sealed when they wrote. The line queued for
            # them is dropped first, so they never get both.
            text, key = str(ask.get("text") or "").strip()[:1500], str(ask.get("key") or "")
            ids = [str(i)[:200] for i in (ask.get("ids") or [])][:20]
            number = unseal(str(ask.get("to") or ""), str(ask.get("id") or ""), deps.config.mac_key)
            if not text or not key or not number:
                return 400, b"bad request"
            left = [i for i in ids if not await deps.store.drop_waiting_reply(i, now)]
            if ids and len(left) == len(ids):       # the plain line beat her to it
                made = {"sent": False}
            else:
                await deps.transport.send_service_reply(number, text, now=now, attempt_key=f"guest:{key[:100]}")
                made = {"sent": True}
        else:
            return 400, b"bad request"
    except (binascii.Error, UnicodeError):
        return 400, b"bad request"
    except Exception as exc:        # the kind of failure, never what was in it
        return 409, json.dumps({"error": type(exc).__name__}).encode()
    return 200, json.dumps(made).encode()
