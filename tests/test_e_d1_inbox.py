"""Actual adapter tests against a D1-shaped SQLite double, not real D1."""
import asyncio
import hashlib
import sqlite3
from types import SimpleNamespace

import pytest

from alive.d1_inbox import D1InboxOutbox, D1StorageError, MessageConflict


class Statement:
    def __init__(self, db, sql, params=()):
        self.db, self.sql, self.params = db, sql, params

    def bind(self, *params):
        return Statement(self.db, self.sql, params)

    async def run(self):
        return self.db.execute(self)


class D1Double:
    """Simulates documented D1 batch commit/rollback; not a D1 emulator."""
    def __init__(self, path=':memory:', *, proxy=False):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.fail_at = None
        self.lose_result = False
        self.proxy = proxy
        self.malformed = False
        self.fail_status = False
        self.sql_seen = []

    def prepare(self, sql):
        self.sql_seen.append(sql)
        assert not sql.lstrip().upper().startswith(('BEGIN', 'COMMIT', 'ROLLBACK'))
        return Statement(self, sql)

    def execute(self, statement):
        cursor = self.db.execute(statement.sql, statement.params)
        rows = [dict(row) for row in cursor.fetchall()] if cursor.description else []
        changes = max(cursor.rowcount, 0)
        if self.proxy:
            return SimpleNamespace(success=True, results=[SimpleNamespace(**x) for x in rows],
                                   meta=SimpleNamespace(changes=changes))
        return {'success': True, 'results': rows, 'meta': {'changes': changes}}

    async def batch(self, statements):
        self.db.execute('SAVEPOINT fake_d1_batch')
        try:
            result = []
            for index, statement in enumerate(statements):
                if index == self.fail_at:
                    raise OSError('injected statement failure')
                result.append(self.execute(statement))
            self.db.execute('RELEASE fake_d1_batch')
        except Exception:
            self.db.execute('ROLLBACK TO fake_d1_batch')
            self.db.execute('RELEASE fake_d1_batch')
            raise
        if self.lose_result:
            raise TimeoutError('injected lost commit response')
        if self.malformed:
            return result[:-1]
        if self.fail_status:
            if self.proxy:
                result[0].success = False
            else:
                result[0]['success'] = False
        return result


DIGEST = hashlib.sha256(b'canonical authenticated message').hexdigest()
OTHER = hashlib.sha256(b'other message').hexdigest()
TIME = '2026-12-15T00:00:00Z'


@pytest.fixture(params=[False, True], ids=['mapping-result', 'proxy-result'])
def d1(request, tmp_path):
    db = D1Double(str(tmp_path / 'fake-d1.sqlite'), proxy=request.param)
    yield db
    db.db.close()


def run(coro):
    return asyncio.run(coro)


def test_atomic_acceptance_duplicate_and_pending(d1):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    first = run(adapter.accept('wamid-1', DIGEST, b'\x00signed\xff', TIME))
    assert first.created and first.outbox_state == 'pending'
    # A regenerated envelope must not overwrite the initially accepted bytes.
    second = run(adapter.accept('wamid-1', DIGEST, b'new-envelope', 'later'))
    assert not second.created
    assert [(x.message_id, x.envelope) for x in run(adapter.pending())] == [('wamid-1', b'\x00signed\xff')]
    assert run(adapter.mark_delivered('wamid-1'))
    assert not run(adapter.mark_delivered('wamid-1'))
    assert run(adapter.pending()) == []
    assert run(adapter.accept('wamid-1', DIGEST, b'new-envelope', TIME)).outbox_state == 'delivered'


def test_duplicate_conflict_never_overwrites_accepted_message(d1):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    run(adapter.accept('id', DIGEST, b'original', TIME))
    with pytest.raises(MessageConflict):
        run(adapter.accept('id', OTHER, b'attacker', TIME))
    assert run(adapter.pending())[0].envelope == b'original'


@pytest.mark.parametrize('failure_index', [0, 1, 2, 3])
def test_batch_statement_failure_rolls_back_both_tables(d1, failure_index):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    d1.fail_at = failure_index
    with pytest.raises(D1StorageError):
        run(adapter.accept('partial', DIGEST, b'envelope', TIME))
    assert d1.db.execute('SELECT COUNT(*) FROM alive_d1_inbox').fetchone()[0] == 0
    assert d1.db.execute('SELECT COUNT(*) FROM alive_d1_outbox').fetchone()[0] == 0
    d1.fail_at = None
    assert run(adapter.accept('partial', DIGEST, b'envelope', TIME)).created


def test_lost_or_malformed_response_is_not_acknowledged_and_retry_is_safe(d1):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    d1.lose_result = True
    with pytest.raises(D1StorageError):
        run(adapter.accept('lost', DIGEST, b'original', TIME))
    d1.lose_result = False
    assert not run(adapter.accept('lost', DIGEST, b'different', TIME)).created
    d1.malformed = True
    with pytest.raises(D1StorageError):
        run(adapter.accept('malformed', DIGEST, b'kept', TIME))
    d1.malformed = False
    assert not run(adapter.accept('malformed', DIGEST, b'other', TIME)).created
    assert {x.message_id: x.envelope for x in run(adapter.pending())} == {'lost': b'original', 'malformed': b'kept'}


def test_reopen_and_concurrent_replays_preserve_one_row(tmp_path):
    path = str(tmp_path / 'shared.sqlite')
    db = D1Double(path)
    adapter = D1InboxOutbox(db)
    run(adapter.initialize())

    async def concurrent():
        return await asyncio.gather(*(adapter.accept('same', DIGEST, b'kept', TIME) for _ in range(12)))

    assert sum(x.created for x in run(concurrent())) == 1
    db.db.close()
    reopened = D1Double(path)
    try:
        assert run(D1InboxOutbox(reopened).pending())[0].envelope == b'kept'
        assert reopened.db.execute('SELECT COUNT(*) FROM alive_d1_outbox').fetchone()[0] == 1
    finally:
        reopened.db.close()


def test_inconsistent_or_invalid_stored_row_fails_closed(d1):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    run(adapter.accept('id', DIGEST, b'original', TIME))
    d1.db.execute("UPDATE alive_d1_outbox SET envelope_b64='not-base64!' WHERE message_id='id'")
    with pytest.raises(D1StorageError):
        run(adapter.accept('id', DIGEST, b'original', TIME))
    with pytest.raises(D1StorageError):
        run(adapter.pending())


def test_invalid_inputs_fail_before_db_calls(d1):
    adapter = D1InboxOutbox(d1)
    for mid, fp, payload, timestamp in [('', DIGEST, b'x', TIME), ('x', 'bad', b'x', TIME), ('x', DIGEST, b'', TIME), ('x', DIGEST, b'x' * 65537, TIME), ('x', DIGEST, b'x', '')]:
        with pytest.raises(ValueError):
            run(adapter.accept(mid, fp, payload, timestamp))
    assert not d1.sql_seen
    with pytest.raises(ValueError):
        run(adapter.pending(True))


def test_failed_status_after_commit_is_unconfirmed_and_retry_safe(d1):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    d1.fail_status = True
    with pytest.raises(D1StorageError):
        run(adapter.accept('status', DIGEST, b'first', TIME))
    d1.fail_status = False
    assert not run(adapter.accept('status', DIGEST, b'other', TIME)).created
    assert run(adapter.pending())[0].envelope == b'first'


def test_schema_failure_rolls_back_and_is_retryable(d1):
    adapter = D1InboxOutbox(d1)
    d1.fail_at = 1
    with pytest.raises(D1StorageError):
        run(adapter.initialize())
    assert d1.db.execute("SELECT name FROM sqlite_master WHERE name='alive_d1_inbox'").fetchone() is None
    d1.fail_at = None
    run(adapter.initialize())
    assert run(adapter.accept('id', DIGEST, b'value', TIME)).created


@pytest.mark.parametrize('delivered', [False, True], ids=['pending', 'delivered'])
def test_missing_outbox_replay_fails_closed_and_never_recreates(d1, delivered):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    assert run(adapter.accept('id', DIGEST, b'original', TIME)).created
    if delivered:
        assert run(adapter.mark_delivered('id'))
    d1.db.execute("DELETE FROM alive_d1_outbox WHERE message_id='id'")
    for _ in range(2):
        with pytest.raises(D1StorageError):
            run(adapter.accept('id', DIGEST, b'regenerated', TIME))
        assert run(adapter.pending()) == []
        assert d1.db.execute('SELECT COUNT(*) FROM alive_d1_outbox').fetchone()[0] == 0
        assert d1.db.execute('SELECT COUNT(*) FROM alive_d1_inbox').fetchone()[0] == 1


def test_missing_outbox_after_ambiguous_commit_and_parallel_replays(d1):
    adapter = D1InboxOutbox(d1)
    run(adapter.initialize())
    d1.lose_result = True
    with pytest.raises(D1StorageError):
        run(adapter.accept('id', DIGEST, b'original', TIME))
    d1.lose_result = False
    d1.db.execute("DELETE FROM alive_d1_outbox WHERE message_id='id'")

    async def replays():
        return await asyncio.gather(
            *(adapter.accept('id', DIGEST, b'new', TIME) for _ in range(12)),
            return_exceptions=True,
        )

    results = run(replays())
    assert all(isinstance(result, D1StorageError) for result in results)
    assert run(adapter.pending()) == []
    assert d1.db.execute('SELECT COUNT(*) FROM alive_d1_outbox').fetchone()[0] == 0


@pytest.mark.parametrize('delivered', [False, True], ids=['pending', 'delivered'])
def test_missing_outbox_replays_across_connections_fail_closed(tmp_path, delivered):
    # Local SQLite connections/threads model competing callers, not real D1 isolates.
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = str(tmp_path / 'shared.sqlite')
    db = D1Double(path)
    adapter = D1InboxOutbox(db)
    run(adapter.initialize())
    run(adapter.accept('id', DIGEST, b'original', TIME))
    if delivered:
        run(adapter.mark_delivered('id'))
    db.db.execute("DELETE FROM alive_d1_outbox WHERE message_id='id'")
    db.db.close()
    barrier = Barrier(6)

    def replay(_):
        db = D1Double(path)
        try:
            barrier.wait(timeout=10)
            try:
                return run(D1InboxOutbox(db).accept('id', DIGEST, b'new', TIME))
            except D1StorageError as exc:
                return exc
        finally:
            db.db.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(replay, range(6)))
    assert all(isinstance(result, D1StorageError) for result in results)
    check = D1Double(path)
    try:
        assert run(D1InboxOutbox(check).pending()) == []
        assert check.db.execute('SELECT COUNT(*) FROM alive_d1_outbox').fetchone()[0] == 0
    finally:
        check.db.close()
