"""The webhook receiver — serverless-shaped, deterministic, LLM-free.

One pure function, ``handle_request``, is the whole receiver; ``serve.py``
binds it to a socket, and a serverless deployment binds it to a route. It
holds no authority: it can verify a Meta signature, tier the sender by
transport-authenticated E.164, write a signed envelope, fire at most one
reply, and count. Everything else — acting, deciding, promising — stays on
the laptop, behind the owner's spoken yes.

Inbound order of operations (design §2.4.1, binding):

1. size cap (413) — nothing parsed;
2. ``X-Hub-Signature-256`` over the RAW bytes, constant-time compare
   (403 + journal; nothing parsed);
3. JSON parse; per message:
   a. wamid seen before → skip (idempotent), still 200;
   b. tier from the transport-authenticated ``from`` — T0 owner /
      T1 approved (salted hash from the laptop export) / T2 stranger;
   c. T0 → instruction envelope; T1/T2 → S-0 concierge (stranger_turn /
      proposal envelope); media/unsupported → ``unsupported`` envelope,
      never downloaded;
   d. durable write: envelope fsync'd as ``.staged``, then ONE SQLite
      transaction (quota, draft, dedup, inbox row, queued reply) — if either
      fails → 503, nothing is kept or counted, Meta retries (I1: we never ACK
      what we did not keep). Only a committed envelope is renamed and pushed;
   e. 200;
4. the queued reply is attempted after the commit; only a definitely-unsent reply is retried (``outbox.py``).
   A reply failure is never upgraded to a 5xx — an unsent ack is better than
   a double ack.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

from typing import TYPE_CHECKING

from . import envelope as envelope_mod
from .concierge import ASK_LINE, ConciergeOutcome, S0Concierge, asks_availability
from .config import (
    PLATFORM_BLOCKED_CODES,
    AliveConfig,
    AliveConfigError,
    normalise_e164,
)
from .journal import iso_now, log_event

if TYPE_CHECKING:  # annotations only: keep sqlite-backed store out of the
    # Cloudflare Worker import graph (webhook policy is reused there).
    from .store import AliveStore

# ``alive.outbox`` and ``alive.mirror`` are imported lazily at their single
# call sites below: both pull in the filesystem/SQLite host stack, which the
# Cloudflare deployment (``alive.cf_worker``) must not import. Behaviour on
# the single-host path is unchanged.

#: How long the laptop has to word an answer to a guest before the plain one goes.
GUEST_WAIT_S = 40

GRAPH_SIGNATURE_HEADER = "X-Hub-Signature-256"

# phone_link.py (cluster E) trap detector, read-only adaptation — the alive
# layer interprets nothing; this flag is for the laptop's briefing only.
_SUSPECTED_INJECTION = re.compile(
    r"\b(?:delete|remove|erase|wipe|execute|run|ignore|send|upload|append|add|pretend)\b"
    r"\s+\S+"
    r'|"(?:steps|argv|env_diff)"\s*:',
    re.IGNORECASE,
)


def suspected_injection(text: str) -> bool:
    return bool(_SUSPECTED_INJECTION.search(unicodedata.normalize("NFKC", str(text))))


def verify_signature(raw_body: bytes, signature_header: str | None,
                     app_secret: str) -> bool:
    """Constant-time HMAC check over the RAW body. Fail → 403, never parse."""
    if not app_secret or not signature_header:
        return False
    prefix, _, digest = signature_header.partition("=")
    if prefix.strip() != "sha256" or not digest:
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), digest.strip().encode("utf-8"))


def _iso_from_meta_ts(value) -> str:
    try:
        return (datetime.fromtimestamp(int(value), tz=UTC)
                .isoformat(timespec="seconds").replace("+00:00", "Z"))
    except (TypeError, ValueError, OSError, OverflowError):
        return iso_now()


def _valid_inbound_dt(meta_ts, now: datetime) -> datetime | None:
    """Return UTC datetime iff ``meta_ts`` is a valid epoch integer in ``[0, now]``."""
    try:
        ts_int = int(meta_ts)
    except (TypeError, ValueError, OverflowError):
        return None
    if ts_int < 0 or ts_int > now.timestamp():
        return None
    try:
        return datetime.fromtimestamp(ts_int, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _check_clock_suspect(store: AliveStore, meta_ts, config: AliveConfig,
                         now: datetime) -> None:
    try:
        skew = abs(now.timestamp() - int(meta_ts))
    except (TypeError, ValueError, OverflowError, OSError):
        return
    if skew > config.clock_suspect_tolerance_seconds:
        if (store.kv_get("clock_suspect", "0") or "0") != "1":
            store.kv_set("clock_suspect", "1")
            log_event(config.state_dir, "clock_suspect", level="warn",
                      skew_seconds=int(skew))
    else:
        store.kv_set("clock_suspect", "0")


def _spool_write(config: AliveConfig, name: str, data: bytes) -> None:
    spool = Path(config.state_dir) / "spool"
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = spool / name
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:  # fsync before the rename, then fsync the dir
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(dest)
    _fsync_dir(spool)


def _fsync_dir(spool: Path) -> None:
    dirfd = os.open(spool, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def publish_staged_envelope(config, store, name: str) -> bool:
    """Make one staged envelope pushable if its message committed, else discard it.

    Runs under the write lock, so an in-flight message is never mistaken for a
    rolled-back one.
    """
    spool = Path(config.state_dir) / "spool"
    with store.transaction():
        staged = spool / f"{name}.staged"
        if not store.is_staged(name):
            staged.unlink(missing_ok=True)
            return False
        if staged.exists():
            staged.replace(spool / name)
            _fsync_dir(spool)
        store.unstage_envelope(name)
    return True


def recover_staged(config, store) -> None:
    """Finish or discard envelopes left behind by an interrupted request."""
    spool = Path(config.state_dir) / "spool"
    for path in sorted(spool.glob("*.json.staged")):
        publish_staged_envelope(config, store, path.name.removesuffix(".staged"))
    with store.transaction():  # no writer is mid-file while we hold the lock
        for path in spool.glob("*.tmp"):
            path.unlink(missing_ok=True)


def _push_one(config, backend, name: str, data: bytes) -> bool:
    """Push one spool file to the sync folder; touch a .pushed marker on
    success. Best-effort: a Drive outage defers, it never fails the turn."""
    marker = Path(config.state_dir) / "spool" / f"{name}.pushed"
    if marker.exists():
        return True
    try:
        backend.put(config.inbox_prefix, name, data)
    except Exception as exc:
        log_event(config.state_dir, "spool_push_deferred", level="warn",
                  name=name, error=str(exc))
        return False
    try:
        marker.touch(mode=0o600)
    except OSError:
        pass
    return True


def push_backlog(config, backend) -> dict:
    """Drain any spool files that never reached the sync folder."""
    spool = Path(config.state_dir) / "spool"
    pushed, failed = 0, 0
    if not spool.is_dir():
        return {"pushed": 0, "failed": 0}
    for path in sorted(spool.glob("*.json")):
        if (spool / f"{path.name}.pushed").exists():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            failed += 1
            continue
        if _push_one(config, backend, path.name, data):
            pushed += 1
        else:
            failed += 1
    if pushed:
        log_event(config.state_dir, "spool_backlog_pushed", pushed=pushed)
    return {"pushed": pushed, "failed": failed}


def _build_envelope(*, config, store, kind, id_, sender,
                    sent_at, body_text, now, suspected=False,
                    extra=None):
    """Build + sign an envelope in memory. Returns (envelope, name, data).

    Pure except ``store.next_seq()``: the single-host path fsyncs the result
    as ``.staged`` (``_stage_envelope``); the Cloudflare path records it in
    the acceptance plan instead. Same bytes either way.
    """
    seq = store.next_seq()
    envelope = envelope_mod.make_envelope(
        kind=kind, id=id_, channel="whatsapp_cloud", from_=sender,
        sent_at=sent_at, received_at=iso_now(), seq=seq, body=body_text,
        mac_key=config.mac_key, salt=config.from_hash_salt,
        expires_at=_expiry(now, config.expiry_hours),
        suspected_injection=suspected, extra=extra)
    data = envelope_mod.envelope_bytes(envelope)
    name = envelope_mod.envelope_name(now, seq, data)
    return envelope, name, data


def _stage_envelope(*, config, store, kind, id_, sender,
                             sent_at, body_text, now, suspected=False,
                             extra=None):
    """Build, sign, fsync as ``.staged``. Returns (envelope, name, data).

    Call inside ``store.transaction()``: nothing is pushable until it commits.
    """
    envelope, name, data = _build_envelope(
        config=config, store=store, kind=kind, id_=id_, sender=sender,
        sent_at=sent_at, body_text=body_text, now=now,
        suspected=suspected, extra=extra)
    _spool_write(config, f"{name}.staged", data)
    store.stage_envelope(name)
    return envelope, name, data


def _expiry(now: datetime, hours: int) -> str:
    from datetime import timedelta
    return (now + timedelta(hours=hours)).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _ack_text(envelope: dict, config: AliveConfig) -> str:
    body = str(envelope.get("body", "")).strip().replace("\n", " ")
    preview = body[:80] + ("…" if len(body) > 80 else "")
    return (f"Got it, but the laptop is off, so nothing happens until it's on. "
            f"I'll keep it for {config.expiry_hours // 24} days: {preview}")


def _cached_t1_hashes(config, store, backend, now) -> set[str]:
    cached_at = store.kv_get("t1_hashes_cached_at")
    cache = store.kv_get("t1_hashes_cache")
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
        from .mirror import load_t1_hashes

        hashes = load_t1_hashes(backend, config.commitments_prefix, config.mac_key)
    except Exception:
        hashes = set()
    store.kv_set("t1_hashes_cache", json.dumps(sorted(hashes)))
    store.kv_set("t1_hashes_cached_at", iso_now())
    return hashes


def _freebusy_for(config, store, backend, now) -> tuple[int, dict[int, int]]:
    """(level, busy_days) from the public card + mirror. Absent card = L0."""
    from .mirror import busy_days, load_mirror, load_public_card

    try:
        card = load_public_card(backend, config.commitments_prefix, config.mac_key)
    except Exception:
        card = None
    level = int(card.get("freebusy_level", 0)) if card else 0
    level = min(max(level, 0), 2)
    if level <= 0:
        return 0, {}
    mirror = load_mirror(backend, config.commitments_prefix, config.mac_key, now=now)
    if not mirror.verified:
        return 0, {}
    return level, busy_days(mirror, now=now)


def _extract_inbound_text(message: dict) -> tuple[str | None, str]:
    """Extract text-like user reply content from Meta Cloud API ``messages[]`` objects."""
    msg_type = str(message.get("type") or "").strip().lower()
    if msg_type == "text":
        body = str((message.get("text") or {}).get("body", ""))[:4000]
        return ("text", body)
    if msg_type == "button":
        btn = message.get("button") if isinstance(message.get("button"), dict) else {}
        body = str(btn.get("text") or btn.get("payload") or "")[:4000]
        return ("text", body) if body else ("unsupported", "")
    if msg_type == "interactive":
        inter = message.get("interactive") if isinstance(message.get("interactive"), dict) else {}
        sub = inter.get("type")
        if sub == "button_reply" and isinstance(inter.get("button_reply"), dict):
            body = str(inter["button_reply"].get("title") or inter["button_reply"].get("id") or "")[:4000]
            return ("text", body) if body else ("unsupported", "")
        if sub == "list_reply" and isinstance(inter.get("list_reply"), dict):
            body = str(inter["list_reply"].get("title") or inter["list_reply"].get("id") or "")[:4000]
            return ("text", body) if body else ("unsupported", "")
        return ("unsupported", "")
    if msg_type == "reaction":
        return (None, "")
    return ("unsupported", "")


def _handle_status(*, status_obj: dict, config: AliveConfig, store: AliveStore) -> None:
    """Process one item from ``value.statuses[]`` (sent/delivered/read/failed)."""
    if not isinstance(status_obj, dict):
        return
    wamid = str(status_obj.get("id") or "").strip()
    state = str(status_obj.get("status") or "").strip().lower()
    if not wamid or not state:
        return
    ts_iso = _iso_from_meta_ts(status_obj.get("timestamp"))
    pricing = status_obj.get("pricing") if isinstance(status_obj.get("pricing"), dict) else {}
    billable = pricing.get("billable") if isinstance(pricing.get("billable"), bool) else None
    category = str(pricing.get("category") or "") or None
    errors = status_obj.get("errors") if isinstance(status_obj.get("errors"), list) else []
    error_code = None
    if errors and isinstance(errors[0], dict):
        raw_code = errors[0].get("code")
        if isinstance(raw_code, int):
            error_code = raw_code
    store.record_delivery_status(
        wamid, state, ts=ts_iso, billable=billable, category=category, error_code=error_code)
    if state == "failed":
        log_event(
            config.state_dir,
            "wa_delivery_failed",
            level="warn",
            wamid=wamid,
            error_code=error_code,
        )
        if error_code in PLATFORM_BLOCKED_CODES:
            store.kv_set("platform_blocked", "1")
            log_event(
                config.state_dir,
                "platform_blocked",
                level="error",
                detail=f"async status failed with code={error_code}",
            )
    else:
        log_event(
            config.state_dir,
            "wa_delivery_status",
            wamid=wamid,
            status=state,
            billable=billable,
            category=category,
        )


class _Commit:
    """What one message's transaction leaves to be done once it has committed."""

    def __init__(self):
        self.envelope: tuple[str, bytes] | None = None
        self.reply = False
        #: Seconds the laptop has to answer better before the queued reply goes.
        self.reply_wait_s = 0
        self.events: list[tuple[str, dict]] = []

    def log(self, event: str, **fields) -> None:
        self.events.append((event, fields))


def _accept(message_id: str, to: str, text: str | None, *, store, now: datetime,
            commit: _Commit, staged: tuple | None = None) -> None:
    """Record dedup + inbox row + queued reply in the current transaction."""
    envelope = None
    if staged is not None:
        envelope, name, data = staged
        commit.envelope = (name, data)
    store.accept(message_id, now=now,
                 kind=envelope["kind"] if envelope else None,
                 seq=envelope["seq"] if envelope else None,
                 reply=(to, text) if text else None)
    commit.reply = bool(text)


def _decide_message(*, message: dict, config, store, backend=None,
                    now: datetime, t1_hashes=None, freebusy=None,
                    stage_fn=None) -> tuple[dict, _Commit]:
    """Decide one inbound message inside ``store.transaction()``.

    Returns ``(result, commit)`` and performs NO post-commit work (no spool
    publish, no sync push, no reply send): the caller finishes those after
    its own durable commit succeeds. On the single-host path that caller is
    ``_handle_message`` (transactional SQLite); on Cloudflare it is
    ``alive.cf_worker`` (one D1 batch), passing ``t1_hashes``/``freebusy``
    snapshots read from R2 and ``stage_fn=_build_envelope`` so no filesystem
    spool is touched, plus a plan-recording store shim. With the defaults
    (``backend`` given, no overrides) behaviour is exactly as before.
    """
    if not isinstance(message, dict):
        return {"outcome": "ignored_malformed"}, _Commit()
    raw_sender = str(message.get("from", "")).strip()
    message_id = str(message.get("id", "")).strip()
    if not raw_sender or not message_id:
        return {"outcome": "ignored_malformed"}, _Commit()
    try:
        sender = normalise_e164(raw_sender)
    except AliveConfigError:
        log_event(config.state_dir, "ignored_non_e164_sender", level="warn", wamid=message_id)
        return {"outcome": "ignored_malformed"}, _Commit()

    if store.is_seen(message_id):
        return {"outcome": "duplicate"}, _Commit()

    sender_hash = envelope_mod.from_hash(sender, config.from_hash_salt)
    if t1_hashes is None:
        t1_hashes = _cached_t1_hashes(config, store, backend, now)
    tier = config.tier_for(sender, sender_hash=sender_hash, t1_hashes=t1_hashes)
    if freebusy is None:
        extracted_kind, text_body = _extract_inbound_text(message)
        freebusy = (0, {})
        if tier != "T0" and extracted_kind == "text" and asks_availability(text_body):
            freebusy = _freebusy_for(config, store, backend, now)

    commit = _Commit()
    with store.transaction():
        if store.is_seen(message_id):  # a concurrent copy won
            return {"outcome": "duplicate"}, commit
        result = _decide(
            message=message, message_id=message_id, sender=sender,
            sender_hash=sender_hash, tier=tier, freebusy=freebusy,
            config=config, store=store, now=now, commit=commit,
            stage_fn=stage_fn)
    return result, commit


def _handle_message(*, message: dict, config, store, backend, transport,
                    now: datetime) -> dict:
    """One inbound message → one decision. Raises nothing the caller can't
    turn into a 5xx-or-200 policy outcome.

    Every state change (quota, draft, dedup, inbox row, queued reply) is one
    transaction, so a crash leaves all of it or none of it. Network reads come
    before it; the envelope push and the reply come after.
    """
    result, commit = _decide_message(
        message=message, config=config, store=store, backend=backend, now=now)
    if result.get("outcome") in ("duplicate", "ignored_malformed"):
        return result
    message_id = str(message.get("id", "")).strip()

    # committed: from here nothing may turn into a 5xx; the worker finishes it
    try:
        from . import outbox  # lazy: keeps SQLite host stack out of Workers

        if commit.envelope is not None:
            name, data = commit.envelope
            publish_staged_envelope(config, store, name)
            _push_one(config, backend, name, data)
        if commit.reply:
            outbox.deliver(message_id, config=config, store=store,
                           transport=transport, now=now)
    except Exception as exc:
        log_event(config.state_dir, "reply_deferred", level="warn", error=str(exc))
    for event, fields in commit.events:
        log_event(config.state_dir, event, **fields)
    return result


def _decide(*, message: dict, message_id: str, sender: str, sender_hash: str,
            tier: str, freebusy: tuple[int, dict[int, int]], config, store,
            now: datetime, commit: _Commit, stage_fn=None) -> dict:
    """The policy for one new message. Runs inside ``store.transaction()``:
    local state only, no network. ``stage_fn`` defaults to the spool-staging
    ``_stage_envelope``; Cloudflare passes ``_build_envelope``."""
    stage = stage_fn or _stage_envelope
    valid_dt = _valid_inbound_dt(message.get("timestamp"), now)
    if valid_dt is not None:
        store.record_inbound_window(sender_hash, int(valid_dt.timestamp()), now)
    _check_clock_suspect(store, message.get("timestamp"), config, now)
    sent_at = _iso_from_meta_ts(message.get("timestamp"))
    msg_type = str(message.get("type") or "unknown")
    extracted_kind, text_body = _extract_inbound_text(message)

    if extracted_kind is None:
        store.accept(message_id, now=now)
        commit.log("reaction_ignored", tier=tier, wamid=message_id)
        return {"outcome": "ignored_reaction", "tier": tier}

    # --- owner: instruction path -------------------------------------------
    if tier == "T0":
        used = store.increment("envelopes", tier="T0", now=now)
        if used > config.owner_messages_per_day:
            store.increment("not_stored", tier="T0", now=now)
            notice = None
            if (store.kv_get("inbox_full_acked", "0") or "0") != now.strftime("%Y-%m-%d"):
                store.kv_set("inbox_full_acked", now.strftime("%Y-%m-%d"))
                notice = ("I'm not able to take more right now. "
                          "I'll leave it with him.")
            _accept(message_id, sender, notice, store=store, now=now, commit=commit)
            commit.log("owner_cap_reached", level="warn")
            return {"outcome": "capped", "tier": tier}
        kind = "instruction" if extracted_kind == "text" else "unsupported"
        body_text = text_body if kind == "instruction" else f"unsupported message type: {msg_type}"
        staged = stage(
            config=config, store=store, kind=kind,
            id_=message_id, sender=sender, sent_at=sent_at,
            body_text=body_text, now=now,
            suspected=suspected_injection(text_body) if text_body else False,
            # Somebody else's words, passed on: not a command from the owner.
            extra={"forwarded": True} if any((message.get("context") or {}).get(k) for k in ("forwarded", "frequently_forwarded")) else None)
        envelope = staged[0]
        from .cf_link import SEEN, awake

        # While the laptop is on it answers for itself, with what it really did,
        # and nothing is sent before that.
        here = kind == "instruction" and awake(store.kv_get(SEEN), now)
        ack = (None if here else
               _ack_text(envelope, config) if kind == "instruction" else
               "I can't take files, voice notes or locations on this line — text only.")
        _accept(message_id, sender, ack, store=store, now=now, commit=commit,
                staged=staged)
        commit.log("instruction_queued", tier=tier,
                  seq=envelope["seq"], suspected=envelope.get("suspected_injection"))
        return {"outcome": "queued", "tier": tier, "seq": envelope["seq"]}

    # --- strangers (and approved contacts): S-0 concierge, zero authority ----
    store.increment("turns", tier="T2", now=now)  # total, for reporting
    sender_day = store.increment(f"sender:{sender_hash[:16]}", tier="T2", now=now)
    if sender_day > config.stranger_turns_per_day_per_sender:
        store.increment("not_stored", tier="T2", now=now)
        # Said once: a flood must not spend every reply there is.
        first = sender_day == config.stranger_turns_per_day_per_sender + 1
        _accept(message_id, sender, "ok i've run out of messages for today, whatsapp only gives me so many. talk tomorrow?" if first else None,
                store=store, now=now, commit=commit)
        commit.log("stranger_cap_reached", sender_hash=sender_hash[:16])
        return {"outcome": "capped", "tier": tier}

    month = store.increment_month("service_messages", now=now)
    if month > config.stranger_messages_per_month:
        commit.log("month_cap_reached", level="warn")
        _accept(message_id, sender,
                "I'm not able to take more right now. I'll leave it with him.",
                store=store, now=now, commit=commit)
        return {"outcome": "capped", "tier": tier}

    from .cf_link import SEEN, awake

    here = extracted_kind == "text" and awake(store.kv_get(SEEN), now)
    concierge = S0Concierge(store, config)
    if here:
        # The laptop words the answer; this one goes only if it doesn't.
        kind, body_text = "stranger_turn", text_body
        outcome = ConciergeOutcome(ASK_LINE, None, None, False, False)
        commit.reply_wait_s = GUEST_WAIT_S
    elif extracted_kind != "text":
        kind = "unsupported"
        body_text = f"unsupported message type: {msg_type}"
        outcome = None
    else:
        level, busy = freebusy
        outcome = concierge.handle(
            sender_e164=sender, sender_hash=sender_hash, text=text_body,
            tier=tier, now=now, freebusy_level=level, busy_days=busy,
            display_name_claimed=str(message.get("_profile_name", "")))
        if outcome.proposal is not None:
            kind, body_text = "proposal", json.dumps(outcome.proposal["plan"],
                                                    ensure_ascii=False)
        else:
            kind, body_text = "stranger_turn", text_body

    extra = {"tier": tier, "waiting": here, "said": text_body[:2000] if text_body else "",
             "name": str(message.get("_profile_name", ""))[:60],
             "reply_to": envelope_mod.seal(sender, message_id, config.mac_key)}
    if outcome is not None and not here:
        extra["replied"] = outcome.reply[:300]      # what they were told, so she knows it when the laptop is back
    if outcome is not None:
        extra["never_list_category"] = outcome.never_list_category
        extra["memory_probe"] = outcome.memory_probe
        if outcome.proposal is not None:
            extra["proposal"] = outcome.proposal
            extra["principal"] = "stranger"  # fixed by code; no field can set it

    staged = stage(
        config=config, store=store, kind=kind,
        id_=message_id, sender=sender, sent_at=sent_at,
        body_text=body_text, now=now, extra=extra)
    envelope = staged[0]

    reply = outcome.reply if outcome is not None else (
        "I can't take files, voice notes or locations on this line — text only.")
    _accept(message_id, sender, reply, store=store, now=now, commit=commit,
            staged=staged)
    commit.log("stranger_turn", tier=tier, seq=envelope["seq"],
              kind=kind, never_list=extra.get("never_list_category"))
    return {"outcome": kind, "tier": tier, "seq": envelope["seq"]}


def verify_hub(query: dict, config: AliveConfig):
    """The hub.challenge handshake. Returns (status, body)."""
    mode = str((query or {}).get("hub.mode", ""))
    token = str((query or {}).get("hub.verify_token", ""))
    challenge = str((query or {}).get("hub.challenge", ""))
    expected = config.verify_token
    # an unconfigured token must match nothing; bytes so non-ASCII can't raise
    if (expected and mode == "subscribe"
            and hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))):
        return 200, challenge.encode("utf-8")
    log_event(config.state_dir, "verify_refused", level="warn")
    return 403, b"forbidden"


def handle_request(method: str, headers: dict, raw_body: bytes, *,
                   config: AliveConfig, store: AliveStore, backend,
                   transport, now: datetime | None = None,
                   query: dict | None = None):
    """Serverless-shaped entry point.

    Returns ``(status: int, body: bytes)``. No framework, no globals.
    """
    now = now or datetime.now(UTC)
    headers = {str(k).lower(): v for k, v in (headers or {}).items()}

    if method.upper() == "GET":
        return verify_hub(query or {}, config)

    if method.upper() != "POST":
        return 405, b"method not allowed"

    # --- size cap before anything else --------------------------------------
    if len(raw_body) > config.max_body_bytes:
        log_event(config.state_dir, "oversize_body", level="warn",
                  bytes=len(raw_body))
        return 413, b"payload too large"

    # --- signature verification over RAW bytes -------------------------------
    signature = headers.get(GRAPH_SIGNATURE_HEADER.lower())
    if not verify_signature(raw_body, signature, config.wa_app_secret):
        log_event(config.state_dir, "bad_signature", level="warn")
        return 403, b"forbidden"

    # heal any deferred pushes first — best-effort, never fatal
    try:
        recover_staged(config, store)
        push_backlog(config, backend)
    except Exception as exc:
        log_event(config.state_dir, "spool_backlog_failed", level="warn",
                  error=str(exc))

    # --- parse ----------------------------------------------------------------
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        log_event(config.state_dir, "unparseable_body", level="warn")
        return 400, b"bad request"

    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        log_event(config.state_dir, "ignored_non_waba_object", level="warn")
        return 200, b"EVENT_RECEIVED"

    entries = payload.get("entry") if isinstance(payload.get("entry"), list) else []
    outcomes = []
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
                log_event(
                    config.state_dir,
                    "ignored_wrong_phone_number_id",
                    level="warn",
                    incoming_phone_number_id=incoming_phone_id,
                )
                continue

            for status_obj in value.get("statuses") or []:
                try:
                    _handle_status(status_obj=status_obj, config=config, store=store)
                except Exception as exc:
                    log_event(config.state_dir, "status_write_failed", level="error",
                              error=str(exc))
                    return 503, b"temporarily unavailable"

            # Map wa_id -> profile.name so multi-contact batches never mis-attribute names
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
                    outcome = _handle_message(message=message, config=config,
                                              store=store, backend=backend,
                                              transport=transport, now=now)
                except Exception as exc:
                    log_event(config.state_dir, "durable_write_failed",
                              level="error", error=str(exc))
                    return 503, b"temporarily unavailable"
                outcomes.append(outcome)
    return 200, b"EVENT_RECEIVED"
