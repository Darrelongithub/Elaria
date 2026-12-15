"""Isolated D1 inbox/outbox acceptance adapter; not wired to the webhook.

D1's Worker binding exposes ``prepare(...).bind(...)`` and async ``batch``.
The caller must provide an authenticated message ID, a stable fingerprint of
its canonical inbound content, and already-signed envelope bytes. No local
SQLite, queue, HTTP, platform credentials, or background work is used here.
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass


class D1StorageError(RuntimeError):
    """The result is not confirmed; caller must not acknowledge acceptance.

    The batch may have committed despite an exception/timeout. Retry the same
    ID and fingerprint; do not blindly create a second logical message.
    """


class MessageConflict(ValueError):
    """A message ID was previously accepted with a different fingerprint."""


@dataclass(frozen=True)
class Acceptance:
    message_id: str
    created: bool
    outbox_state: str


@dataclass(frozen=True)
class PendingEnvelope:
    message_id: str
    envelope: bytes


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS alive_d1_inbox (
        message_id TEXT PRIMARY KEY NOT NULL,
        fingerprint TEXT NOT NULL,
        envelope_b64 TEXT NOT NULL,
        accepted_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS alive_d1_outbox (
        message_id TEXT PRIMARY KEY NOT NULL,
        envelope_b64 TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','delivered')),
        FOREIGN KEY(message_id) REFERENCES alive_d1_inbox(message_id)
    )""",
    "CREATE INDEX IF NOT EXISTS alive_d1_outbox_state ON alive_d1_outbox(state, message_id)",
)
_INSERT_INBOX = """INSERT INTO alive_d1_inbox (message_id, fingerprint, envelope_b64, accepted_at)
    VALUES (?, ?, ?, ?) ON CONFLICT(message_id) DO NOTHING"""
_INSERT_OUTBOX = """INSERT INTO alive_d1_outbox (message_id, envelope_b64, state)
    SELECT ?, ?, 'pending' WHERE NOT EXISTS
        (SELECT 1 FROM alive_d1_inbox WHERE message_id = ?)
    ON CONFLICT(message_id) DO NOTHING"""
_SELECT_ACCEPTANCE = """SELECT i.fingerprint, i.envelope_b64 AS inbox_envelope,
    o.envelope_b64 AS outbox_envelope, o.state AS outbox_state
    FROM alive_d1_inbox i LEFT JOIN alive_d1_outbox o ON i.message_id = o.message_id
    WHERE i.message_id = ?"""
_SELECT_PENDING = """SELECT message_id, envelope_b64 FROM alive_d1_outbox
    WHERE state = 'pending' ORDER BY message_id LIMIT ?"""
_DELIVERED = """UPDATE alive_d1_outbox SET state = 'delivered'
    WHERE message_id = ? AND state = 'pending'"""
_HEX = re.compile(r"[0-9a-f]{64}\Z")


def _field(value, name):
    """Read fields from Python test mappings or JavaScript D1 result proxies."""
    try:
        return value[name] if isinstance(value, dict) else getattr(value, name)
    except (KeyError, AttributeError, TypeError) as exc:
        raise D1StorageError('malformed D1 result') from exc


def _results(result):
    if _field(result, 'success') is not True:
        raise D1StorageError('D1 did not confirm success')
    return _field(result, 'results')


def _changes(result):
    if _field(result, 'success') is not True:
        raise D1StorageError('D1 did not confirm success')
    changes = _field(_field(result, 'meta'), 'changes')
    if isinstance(changes, bool) or not isinstance(changes, int) or changes not in (0, 1):
        raise D1StorageError('malformed D1 change count')
    return changes


class D1InboxOutbox:
    """D1 binding adapter. Initialize schema separately before serving traffic.

    ``initialize`` and acceptance use D1's documented transactional batch API,
    not explicit SQL BEGIN/COMMIT. The caller must use a primary-consistent D1
    binding/session and must never log message IDs, fingerprints or payloads.
    """

    def __init__(self, binding):
        self._db = binding

    async def initialize(self):
        try:
            results = await self._db.batch([self._db.prepare(sql) for sql in SCHEMA])
            if len(results) != len(SCHEMA):
                raise D1StorageError('incomplete D1 schema result')
            for result in results:
                _results(result)
        except D1StorageError:
            raise
        except Exception as exc:
            raise D1StorageError('D1 schema initialization unconfirmed') from exc

    async def accept(self, message_id: str, fingerprint: str, envelope: bytes,
                     accepted_at: str) -> Acceptance:
        """Durably accept a message exactly once *in the D1 ledger*, not delivery.

        Fingerprint must be a stable lowercase SHA-256 hex digest of the
        canonical authenticated inbound message, not a newly generated envelope.
        On replay, stored envelope/time win; the caller must not re-send an ack.
        D1 errors and malformed/ambiguous results raise D1StorageError.
        """
        if not isinstance(message_id, str) or not message_id or len(message_id) > 512:
            raise ValueError('invalid message id')
        if not isinstance(fingerprint, str) or not _HEX.fullmatch(fingerprint):
            raise ValueError('fingerprint must be lowercase SHA-256 hex')
        if not isinstance(envelope, bytes) or not envelope or len(envelope) > 65536:
            raise ValueError('invalid envelope bytes')
        if not isinstance(accepted_at, str) or not accepted_at or len(accepted_at) > 64:
            raise ValueError('invalid accepted time')
        encoded = base64.b64encode(envelope).decode('ascii')
        try:
            # Defer the outbox foreign key to transaction commit: creating the
            # outbox first lets its NOT EXISTS check distinguish a new message
            # from *any* replay, even when the old outbox has gone missing.
            statements = [
                self._db.prepare('PRAGMA defer_foreign_keys = ON'),
                self._db.prepare(_INSERT_OUTBOX).bind(message_id, encoded, message_id),
                self._db.prepare(_INSERT_INBOX).bind(message_id, fingerprint, encoded, accepted_at),
                self._db.prepare(_SELECT_ACCEPTANCE).bind(message_id),
            ]
            results = await self._db.batch(statements)
            if len(results) != 4:
                raise D1StorageError('incomplete D1 acceptance result')
            if _field(results[0], 'success') is not True:
                raise D1StorageError('D1 foreign-key deferral unconfirmed')
            outbox_created = _changes(results[1])
            created = _changes(results[2])
            rows = _results(results[3])
            if len(rows) != 1:
                raise D1StorageError('accepted inbox row missing')
            row = rows[0]
            if _field(row, 'fingerprint') != fingerprint:
                raise MessageConflict('message ID fingerprint conflict')
            state = _field(row, 'outbox_state')
            if created != outbox_created:
                raise D1StorageError('inbox/outbox insertion inconsistent')
            if state not in ('pending', 'delivered') or _field(row, 'inbox_envelope') != _field(row, 'outbox_envelope'):
                raise D1StorageError('inbox/outbox consistency unconfirmed')
            return Acceptance(message_id=message_id, created=bool(created), outbox_state=state)
        except (MessageConflict, D1StorageError):
            raise
        except Exception as exc:
            raise D1StorageError('D1 acceptance outcome unconfirmed') from exc

    async def pending(self, limit: int = 100) -> list[PendingEnvelope]:
        """List candidates, not an exclusive claim; queue/fencing is future work."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError('limit must be between 1 and 100')
        try:
            result = await self._db.prepare(_SELECT_PENDING).bind(limit).run()
            rows = _results(result)
            entries = []
            for row in rows:
                mid, encoded = _field(row, 'message_id'), _field(row, 'envelope_b64')
                if not isinstance(mid, str) or not isinstance(encoded, str):
                    raise D1StorageError('malformed outbox row')
                entries.append(PendingEnvelope(mid, base64.b64decode(encoded, validate=True)))
            return entries
        except D1StorageError:
            raise
        except Exception as exc:
            raise D1StorageError('D1 outbox read unconfirmed') from exc

    async def mark_delivered(self, message_id: str) -> bool:
        """Record a confirmed delivery; not a worker claim or delivery guarantee.

        Call only after independently verifying the immutable object. Concurrent
        workers still need a fenced lease; this method alone is not fencing.
        """
        if not isinstance(message_id, str) or not message_id or len(message_id) > 512:
            raise ValueError('invalid message id')
        try:
            return bool(_changes(await self._db.prepare(_DELIVERED).bind(message_id).run()))
        except D1StorageError:
            raise
        except Exception as exc:
            raise D1StorageError('D1 delivery update unconfirmed') from exc
