"""Durable session metadata for the browser relay (no message bodies)."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Unix advisory locking is required for durable sends.
    fcntl = None


class DispatchGuardBusy(RuntimeError):
    """Another process owns the durable transport's send/recovery guard."""


class SQLiteSessionStorage:
    """SQLite-backed get/set with atomic read/merge/write transactions.

    Connections are per operation/thread, allowing status reads while a
    different thread is in a write transaction. The containing directory
    must be private to the owner. No page text is stored by the transport.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        # Different spellings (notably symlinked parent directories) must not
        # produce independent guard namespaces for the same SQLite inode.
        # Resolve the directory, never the final database component.
        self.path = self.path.parent.resolve() / self.path.name
        self._thread = threading.local()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = os.lstat(self.path.parent)
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or parent.st_mode & 0o077):
            raise PermissionError("relay storage directory must be private and owner-only")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_nlink != 1):
                raise PermissionError("relay storage must be an owner-only regular file")
        finally:
            os.close(fd)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS relay_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS relay_fanout_archive "
                       "(fanout_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, payload TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS relay_fanout_archive_session "
                       "ON relay_fanout_archive(session_id, fanout_id)")

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def _advisory_guard(self, suffix: str):
        if fcntl is None or not hasattr(os, "O_NOFOLLOW"):
            raise OSError("safe cross-process locking unavailable")
        lock_path = self.path.with_name(self.path.name + suffix)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                     | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise PermissionError("relay guard must be an owner-only regular file")
            entry = os.lstat(lock_path)
            if (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino):
                raise PermissionError("relay guard identity changed")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DispatchGuardBusy("relay guard already held") from exc
            entry = os.lstat(lock_path)
            if (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino):
                raise PermissionError("relay guard identity changed")
            yield
        finally:
            os.close(fd)

    def dispatch_guard(self):
        """Exclusive send/reconciliation guard across cooperating processes.

        Persistent guard files must not be removed while any process may
        hold them. The containing directory must stay owner-private.
        """
        return self._advisory_guard(".dispatch.lock")

    def coordinator_guard(self):
        """One live coordinator per durable store, including startup checks."""
        return self._advisory_guard(".coordinator.lock")

    @contextmanager
    def transaction(self):
        if getattr(self._thread, "db", None) is not None:
            raise RuntimeError("nested relay storage transaction")
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            self._thread.db = db
            yield
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            self._thread.db = None
            db.close()

    def get(self, key: str):
        db = getattr(self._thread, "db", None)
        own = db is None
        if own:
            db = self._connect()
        try:
            row = db.execute("SELECT value FROM relay_state WHERE key = ?", (key,)).fetchone()
            return None if row is None else json.loads(row[0])
        finally:
            if own:
                db.close()

    def set(self, key: str, value) -> None:
        db = getattr(self._thread, "db", None)
        if db is None:
            with self.transaction():
                self.set(key, value)
            return
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        db.execute("INSERT INTO relay_state(key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, payload))

    def archive_fanout(self, fanout_id: str, session_id: str, payload: dict) -> None:
        """Insert immutable history in the caller's state transaction."""
        db = getattr(self._thread, "db", None)
        if db is None:
            raise RuntimeError("relay archive requires an active transaction")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        old = db.execute("SELECT session_id, payload FROM relay_fanout_archive WHERE fanout_id = ?",
                         (fanout_id,)).fetchone()
        if old is not None:
            if old != (session_id, encoded):
                raise ValueError("archive identity collision")
            return
        db.execute("INSERT INTO relay_fanout_archive(fanout_id, session_id, payload) VALUES (?, ?, ?)",
                   (fanout_id, session_id, encoded))

    def archived_fanouts(self, session_id: str | None, fanout_id: str | None,
                         offset: int, limit: int) -> tuple[list[tuple[str, dict]], int]:
        """Read a bounded archive page. SQL parameters are never interpolated."""
        db = getattr(self._thread, "db", None)
        own = db is None
        if own:
            db = self._connect()
        try:
            conditions, args = [], []
            if session_id is not None:
                conditions.append("session_id = ?")
                args.append(session_id)
            if fanout_id is not None:
                conditions.append("fanout_id = ?")
                args.append(fanout_id)
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            count = db.execute("SELECT COUNT(*) FROM relay_fanout_archive" + where, args).fetchone()[0]
            rows = db.execute("SELECT fanout_id, payload FROM relay_fanout_archive" + where +
                              " ORDER BY rowid LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
            return [(key, json.loads(payload)) for key, payload in rows], count
        finally:
            if own:
                db.close()

    def clear(self) -> None:
        with self.transaction():
            self._thread.db.execute("DELETE FROM relay_state")
            self._thread.db.execute("DELETE FROM relay_fanout_archive")
