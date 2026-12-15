"""Local *fake* contract model for a future Cloudflare adaptation.

Run: python -m unittest discover -s tests -p 'test_e_cloudflare_storage_contract.py' -v
No D1, Cloudflare queue, R2, Meta, or production adapter is exercised here.
The SQLite file models atomic transactions; it is NOT a D1 emulator.
"""
import hashlib
import hmac
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path


class FakeD1:
    """SQLite-backed, process-local test double; not Cloudflare D1 semantics."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.lock = threading.RLock()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS outbox (
              id TEXT PRIMARY KEY, payload BLOB NOT NULL, state TEXT NOT NULL,
              lease_until INTEGER NOT NULL DEFAULT 0, fence INTEGER NOT NULL DEFAULT 0,
              attempts INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS templates (day TEXT NOT NULL, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS services (month TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY(month,id));
        """)

    def accept(self, message_id, payload, fail_before_commit=False):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self.db.execute('INSERT OR IGNORE INTO outbox(id,payload,state) VALUES(?,?,?)',
                                (message_id, payload, 'pending'))
                row = self.db.execute('SELECT payload FROM outbox WHERE id=?', (message_id,)).fetchone()
                if row[0] != payload:
                    raise ValueError('conflicting id')
                if fail_before_commit:
                    raise OSError('simulated D1 failure')
                self.db.execute('COMMIT')
            except Exception:
                self.db.execute('ROLLBACK')
                raise

    def row(self, mid):
        return self.db.execute('SELECT payload,state,lease_until,fence,attempts,generation '
                               'FROM outbox WHERE id=?', (mid,)).fetchone()

    def claim(self, mid, now, lease=10):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                row = self.row(mid)
                if row is None or row[1] in ('delivered', 'failed') or (row[1] == 'claimed' and row[2] > now):
                    self.db.execute('COMMIT')
                    return None
                fence = row[3] + 1
                self.db.execute("UPDATE outbox SET state='claimed', lease_until=?, fence=?, attempts=attempts+1 WHERE id=?", (now + lease, fence, mid))
                self.db.execute('COMMIT')
                return fence
            except Exception:
                self.db.execute('ROLLBACK')
                raise

    def finish(self, mid, fence, now):
        with self.lock:
            cur = self.db.execute("UPDATE outbox SET state='delivered' WHERE id=? AND state='claimed' AND fence=? AND lease_until>?", (mid, fence, now))
            return cur.rowcount == 1

    def retry_or_fail(self, mid, fence, now, limit):
        with self.lock:
            row = self.row(mid)
            if not row or row[1] != 'claimed' or row[3] != fence or row[2] <= now:
                return False
            state = 'failed' if row[4] >= limit else 'pending'
            self.db.execute('UPDATE outbox SET state=? WHERE id=? AND fence=?', (state, mid, fence))
            return True

    def sweep(self, queue, now, limit):
        # Local model: a scheduled independent sweep notices abandoned work.
        with self.lock:
            rows = self.db.execute("SELECT id,state,lease_until,attempts FROM outbox WHERE state IN ('pending','claimed')").fetchall()
            for mid, state, until, attempts in rows:
                if state == 'claimed' and until > now:
                    continue
                if attempts >= limit:
                    self.db.execute("UPDATE outbox SET state='failed' WHERE id=?", (mid,))
                    continue
                self.db.execute("UPDATE outbox SET state='pending', generation=generation+1 WHERE id=?", (mid,))
                queue.send(mid)

    def reserve(self, day, cap):
        if cap < 0:
            raise ValueError('negative cap')
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                count = self.db.execute('SELECT COUNT(*) FROM templates WHERE day=?', (day,)).fetchone()[0]
                if count >= cap:
                    self.db.execute('ROLLBACK')
                    return False
                self.db.execute("INSERT INTO templates VALUES (?, 'pending')", (day,))
                self.db.execute('COMMIT')
                return True
            except Exception:
                self.db.execute('ROLLBACK')
                raise

    def reserve_service(self, month, message_id, kind, cap):
        # Conservative attempt budget, not a bill or a real Meta free-tier counter.
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                existing = self.db.execute('SELECT 1 FROM services WHERE month=? AND id=?', (month, message_id)).fetchone()
                count = self.db.execute('SELECT COUNT(*) FROM services WHERE month=?', (month,)).fetchone()[0]
                if existing or count >= cap:
                    self.db.execute('ROLLBACK')
                    return False
                self.db.execute('INSERT INTO services VALUES (?,?,?)', (month, message_id, kind))
                self.db.execute('COMMIT')
                return True
            except Exception:
                self.db.execute('ROLLBACK')
                raise

    def close(self):
        self.db.close()


class FakeQueue:
    """Not a Cloudflare Queue: models duplicates, lost enqueue and retry only."""
    def __init__(self):
        self.items = []
        self.fail = False

    def send(self, mid):
        if self.fail:
            raise OSError('simulated queue outage')
        self.items.append(mid)


class FakeObjects:
    """Test double for immutable conditional creation, not a claim about R2 API."""
    def __init__(self):
        self.data = {}
        self.fail = False

    def put_once(self, key, payload):
        if self.fail:
            raise OSError('simulated object outage')
        old = self.data.setdefault(key, payload)
        if old != payload:
            raise ValueError('integrity mismatch')


def fake_webhook(db, queue, secret, body, signature, messages, fail_id=None):
    """Signed raw bytes and parsed messages are separate fixtures, NOT a parser."""
    expected = 'sha256=' + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return 403
    try:
        for mid, payload in messages:
            db.accept(mid, payload, fail_before_commit=(mid == fail_id))
            if db.row(mid)[1] not in ('delivered', 'failed'):
                queue.send(mid)
    except (OSError, ValueError):
        return 503
    return 200


def fake_worker(db, objects, mid, now, crash=None, limit=3):
    fence = db.claim(mid, now)
    if fence is None:
        return 'no-claim'
    if crash == 'before-write':
        return 'crash'
    try:
        objects.put_once(mid, db.row(mid)[0])
    except OSError:
        db.retry_or_fail(mid, fence, now, limit)
        return 'retry'
    except ValueError:
        # Integrity mismatch is quarantined, not retried as a successful duplicate.
        db.retry_or_fail(mid, fence, now, 1)
        return 'integrity-failed'
    if crash == 'after-write':
        return 'crash'
    return 'delivered' if db.finish(mid, fence, now) else 'stale'


class CloudflareContractFakes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'fake.sqlite'
        self.db = FakeD1(self.path)
        self.addCleanup(self.db.close)
        self.queue, self.objects = FakeQueue(), FakeObjects()
        self.body, self.secret = b'{"fake":"body"}', b'fixture-secret'
        self.sig = 'sha256=' + hmac.new(self.secret, self.body, hashlib.sha256).hexdigest()

    def post(self, messages, **kwargs):
        return fake_webhook(self.db, self.queue, self.secret, self.body, self.sig, messages, **kwargs)

    def test_raw_signature_and_durable_before_acceptance(self):
        self.assertEqual(fake_webhook(self.db, self.queue, self.secret, self.body + b' ', self.sig, [('a', b'1')]), 403)
        self.assertIsNone(self.db.row('a'))
        self.assertEqual(self.post([('a', b'1')], fail_id='a'), 503)
        self.assertIsNone(self.db.row('a'))
        self.assertEqual(self.post([('a', b'1')]), 200)
        # A new process/connection observes the committed acceptance.
        reopened = FakeD1(self.path)
        try:
            self.assertEqual(reopened.row('a')[0:2], (b'1', 'pending'))
        finally:
            reopened.close()

    def test_duplicate_webhook_and_duplicate_queue_delivery(self):
        self.assertEqual(self.post([('a', b'1')]), 200)
        self.assertEqual(self.post([('a', b'1')]), 200)
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 1)
        self.assertEqual(fake_worker(self.db, self.objects, 'a', 0), 'delivered')
        self.assertEqual(fake_worker(self.db, self.objects, 'a', 1), 'no-claim')
        self.assertEqual(self.objects.data, {'a': b'1'})
        self.assertEqual(self.post([('a', b'different')]), 503)

    def test_partial_batch_and_queue_outage_recover_without_losing_commits(self):
        self.assertEqual(self.post([('a', b'1'), ('b', b'2')], fail_id='b'), 503)
        self.assertIsNotNone(self.db.row('a'))
        self.assertIsNone(self.db.row('b'))
        self.queue.fail = True
        self.assertEqual(self.post([('a', b'1'), ('b', b'2')]), 503)
        self.queue.fail = False
        self.assertEqual(self.post([('a', b'1'), ('b', b'2')]), 200)
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 2)

    def test_crash_before_and_after_object_write_and_fencing(self):
        for mid, phase in [('a', 'before-write'), ('b', 'after-write')]:
            self.db.accept(mid, mid.encode())
            self.assertEqual(fake_worker(self.db, self.objects, mid, 0, crash=phase), 'crash')
            old_fence = self.db.row(mid)[3]
            self.assertEqual(fake_worker(self.db, self.objects, mid, 5), 'no-claim')
            new_fence = self.db.claim(mid, 11)
            self.assertFalse(self.db.finish(mid, old_fence, 11))
            self.objects.put_once(mid, mid.encode())
            self.assertTrue(self.db.finish(mid, new_fence, 11))
            self.assertEqual(self.db.row(mid)[1], 'delivered')

    def test_sweep_recovers_lost_enqueue_and_exhausted_crashes(self):
        # Commit survives a crash before queue.send, independently of another POST.
        self.db.accept('orphan', b'durable')
        self.db.sweep(self.queue, now=0, limit=2)
        self.assertIn('orphan', self.queue.items)
        self.assertEqual(self.db.row('orphan')[5], 1)
        self.assertEqual(fake_worker(self.db, self.objects, 'orphan', 1), 'delivered')
        self.db.accept('crashes', b'data')
        self.assertEqual(fake_worker(self.db, self.objects, 'crashes', 0, crash='before-write'), 'crash')
        self.db.sweep(self.queue, now=11, limit=2)
        self.assertEqual(fake_worker(self.db, self.objects, 'crashes', 11, crash='before-write'), 'crash')
        self.db.sweep(self.queue, now=22, limit=2)
        self.assertEqual(self.db.row('crashes')[1], 'failed')
        self.assertEqual(fake_worker(self.db, self.objects, 'crashes', 23), 'no-claim')

    def test_retries_exhaust_and_conflicting_object_is_failed(self):
        self.db.accept('a', b'1')
        self.objects.fail = True
        for t in range(3):
            self.assertEqual(fake_worker(self.db, self.objects, 'a', t), 'retry')
        self.assertEqual(self.db.row('a')[1], 'failed')
        self.assertEqual(fake_worker(self.db, self.objects, 'a', 4), 'no-claim')
        self.db.accept('b', b'correct')
        self.objects.fail = False
        self.objects.data['b'] = b'wrong'
        self.assertEqual(fake_worker(self.db, self.objects, 'b', 0), 'integrity-failed')
        self.assertEqual(self.db.row('b')[1], 'failed')

    def test_template_attempt_cap_is_atomic_and_unknown_consumes_it(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.db.reserve('2026-12-15', 3))) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 3)
        # Pending/ambiguous attempts remain reserved, not refunded or resent.
        self.assertFalse(self.db.reserve('2026-12-15', 3))
        self.assertFalse(self.db.reserve('2026-12-16', 0))
        self.assertTrue(self.db.reserve('2026-12-16', 3))
        with self.assertRaises(ValueError):
            self.db.reserve('2026-12-16', -1)

    def test_monthly_service_attempt_guard_covers_reply_categories(self):
        for n, kind in enumerate(('owner_ack', 'stranger_reply', 'cap_notice', 'unsupported_notice')):
            self.assertTrue(self.db.reserve_service('2026-12', str(n), kind, 4))
        # An unknown outcome is not refunded; a repeated operation cannot send again.
        self.assertFalse(self.db.reserve_service('2026-12', '0', 'owner_ack', 4))
        self.assertFalse(self.db.reserve_service('2026-12', '5', 'stranger_reply', 4))
        self.assertTrue(self.db.reserve_service('2027-01', '5', 'stranger_reply', 4))
        self.assertFalse(self.db.reserve_service('2027-01', '6', 'owner_ack', 0))


if __name__ == '__main__':
    unittest.main()
