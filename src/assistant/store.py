"""SQLite store — the ledger comes first (GETTING-STARTED Step 5.2).

Phase 0 creates: `llm_calls` (cost ledger, §3.2 — written on EVERY model
call), `operations` (safety-spine journal, §4.2 — schema now, executor in
Phase 4), `persona_events` (governor decision log, §13.2) and `state`
(small key/value for daemon + relationship state). Later phases add
conversations/documents/etc. (§3.8) without reshaping these.

One file: ~/.local/share/assistant/assistant.db. No network code path
exists in this module — memory is offline by architecture (§16).
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import ClassVar

from .config import ensure_private_dir

# FTS5 treats the operand of `MATCH` as a query *language*, so raw user text
# such as `"`, `NEAR(`, `invoice OR` or `invoice)` is a syntax error and
# `search_documents()` used to raise OperationalError (bugs.md BH-E2).
# Search input is therefore always reduced to literal terms first: this
# tokenizer mirrors FTS5's default `unicode61` (letters/digits are tokens,
# everything else — including `_` — is a separator), and every term is then
# emitted as a quoted string, which is the one FTS5 form that can never be
# re-read as an operator.
_SEARCH_TERM_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _search_terms(text: str) -> list[str]:
    """Literal search terms from arbitrary user text (BH-E2).

    Punctuation, operators and stray quotes are dropped as separators rather
    than passed through as syntax.
    """
    return _SEARCH_TERM_RE.findall(text or "")


def _fts_match_expression(terms: Iterable[str], *, joiner: str = " ") -> str | None:
    """A syntactically safe FTS5 MATCH expression, or None if nothing to find.

    Each term is double-quoted (with any embedded quote doubled, the FTS5
    escape), so the result is always a well-formed query no matter what the
    user typed. `joiner` is `" "` for AND (plain search) or `" OR "` for the
    any-term arm used by `Memory.recall()`.
    """
    quoted = ['"{}"'.format(term.replace('"', '""')) for term in terms if term]
    if not quoted:
        return None
    return joiner.join(quoted)


def _like_patterns(terms: Iterable[str]) -> list[str]:
    """`%term%` LIKE patterns with the wildcards escaped (BH-E1/BH-E2).

    Without the escaping a literal `%` or `_` in user text would become a
    wildcard and silently match the whole corpus.
    """
    patterns = []
    for term in terms:
        escaped = (term.replace("\\", "\\\\").replace("%", "\\%")
                   .replace("_", "\\_").lower())
        patterns.append(f"%{escaped}%")
    return patterns


SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,               -- ISO-8601 UTC
  correlation_id TEXT NOT NULL,   -- groups harness retries/escalations
  role TEXT NOT NULL,             -- chat | organise | cleanup | ...
  model TEXT NOT NULL,
  mode TEXT NOT NULL,             -- live | record | mock
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  tokens_estimated INTEGER NOT NULL DEFAULT 0,  -- 1 when API gave no usage
  audio_seconds REAL NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,   -- shadow cost at paid rates; 0 billed on free tier
  latency_ms REAL NOT NULL DEFAULT 0,
  ok INTEGER NOT NULL DEFAULT 1,
  verified INTEGER,               -- harness verification outcome (§17), NULL if n/a
  attempt INTEGER NOT NULL DEFAULT 1,
  fixture_key TEXT,
  error TEXT,
  purpose TEXT,                   -- attribution: user_turn | housekeeping:ack_warm | housekeeping:catalogue | etc (BUG3)
  is_user_turn INTEGER             -- 1 if this is a user-initiated turn, 0 if housekeeping
);

CREATE TABLE IF NOT EXISTS operations (
  id INTEGER PRIMARY KEY,
  plan_id INTEGER,
  ts TEXT,
  op TEXT,            -- move | rename | copy | mkdir | trash
  src TEXT, dst TEXT,
  sha256_before TEXT, sha256_after TEXT, bytes INTEGER,
  status TEXT,        -- intent | copied | committed | failed | rolled_back
  error TEXT
);

CREATE TABLE IF NOT EXISTS persona_events (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,          -- decision | pushback | ack | tone
  detail TEXT NOT NULL         -- JSON; decisions + reasons, never canned lines
);

CREATE TABLE IF NOT EXISTS transcripts (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  session_id TEXT NOT NULL,
  audio_path TEXT,              -- raw audio is the truth; always kept (§12.5)
  raw_text TEXT NOT NULL,       -- the record
  cleaned_text TEXT,            -- the convenience (NULL if cleanup skipped)
  language TEXT NOT NULL,
  backend TEXT NOT NULL,        -- gemini_live | gemini_batch | local | mock
  model TEXT,
  duration_s REAL NOT NULL DEFAULT 0,
  divergence_pct REAL,          -- cleanup diff-gate measurement (§12.5)
  flagged INTEGER NOT NULL DEFAULT 0,  -- 1 = divergence/language gate tripped
  inbox_path TEXT,
  confidence REAL,              -- ASR confidence when a backend reports one
  cloud_status TEXT NOT NULL DEFAULT 'complete',
  offline_text TEXT             -- preserved placeholder after cloud redo
);

CREATE TABLE IF NOT EXISTS cloud_jobs (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,           -- cloud_transcription | transcript_cleanup |
                                -- plan_tiers | chat | external_action
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  requires_approval INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  result_json TEXT,
  completed_ts TEXT
);

CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY,
  path TEXT UNIQUE NOT NULL,
  root TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime REAL NOT NULL,
  mime TEXT,
  ext TEXT,
  indexed_ts TEXT NOT NULL,
  never_send INTEGER NOT NULL DEFAULT 0,  -- §10.7: content stays off the cloud
  status TEXT NOT NULL DEFAULT 'indexed', -- indexed | changed | missing | error
  -- GAP-3 (I1/I9): what the extractor really produced, and whether the
  -- stored text is the WHOLE file. Before these columns a >200 KB file was
  -- silently cut and still recorded as `indexed`.
  extractor TEXT,
  extracted_chars INTEGER NOT NULL DEFAULT 0,
  truncated INTEGER NOT NULL DEFAULT 0,
  parse_error TEXT
);

CREATE TABLE IF NOT EXISTS doc_chunks (
  id INTEGER PRIMARY KEY,
  doc_id INTEGER NOT NULL REFERENCES documents(id),
  chunk_no INTEGER NOT NULL,
  text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plans (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  root TEXT NOT NULL,
  mode TEXT NOT NULL,              -- shadow (Phase 3) | live (Phase 4)
  status TEXT NOT NULL,            -- building | ready | failed
  total INTEGER NOT NULL DEFAULT 0,
  placed_tier0 INTEGER NOT NULL DEFAULT 0,
  abstained INTEGER NOT NULL DEFAULT 0,
  shadow_log_path TEXT,
  stats_json TEXT,
  error TEXT
);

CREATE TABLE IF NOT EXISTS plan_items (
  id INTEGER PRIMARY KEY,
  plan_id INTEGER NOT NULL REFERENCES plans(id),
  doc_id INTEGER,
  src TEXT NOT NULL,
  dest TEXT,                       -- proposed destination FOLDER (taxonomy)
  new_name TEXT,
  confidence REAL,
  tier INTEGER,                    -- 0 in Phase 3; 1/2 join in Phase 4
  rule TEXT,
  reason TEXT,
  decision TEXT NOT NULL           -- auto | review | unsorted | abstain (§4.4)
);

CREATE TABLE IF NOT EXISTS rejected_fact_hashes (
  fact_hash TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  rejected_ts TEXT NOT NULL,
  evidence TEXT
);

CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,          -- profile | preference | commitment | relationship
  text TEXT NOT NULL,
  source TEXT NOT NULL,        -- stated (fact) | inferred (guess, §16)
  confidence REAL NOT NULL DEFAULT 1.0,
  evidence TEXT,               -- inferred facts must be able to show theirs
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS conversations (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  title TEXT
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id),
  ts TEXT NOT NULL,
  role TEXT NOT NULL,          -- user | assistant
  text TEXT NOT NULL,
  via TEXT,                    -- local-intent | local-memory | gemini (honesty)
  channel TEXT NOT NULL DEFAULT 'voice'   -- voice | console (ONE conversation)
);

-- The holding shelf (§19.1): follow-ups and findings that are hers to keep,
-- never a nag. A holding is what a knock may cite; it is not a knock itself.
CREATE TABLE IF NOT EXISTS holdings (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,          -- follow-up | finding
  title TEXT NOT NULL,
  detail TEXT,
  source TEXT,                 -- user-request | accepted-proposal | her-work
  ref TEXT,                    -- citable: commitment id, job id, path
  status TEXT NOT NULL DEFAULT 'active',  -- active | resolved | retired
  due_ts TEXT,
  updated_ts TEXT
);

-- The knock ledger (§19.2). reason is NOT NULL and non-empty BY SCHEMA: a
-- knock without a citable reason cannot exist, not even as a bug.
CREATE TABLE IF NOT EXISTS knocks (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  topic TEXT NOT NULL,
  reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
  kind TEXT NOT NULL,          -- follow-up | finding | checkin | urgency
  urgency TEXT NOT NULL DEFAULT 'normal',  -- normal | urgent
  referent TEXT,               -- concrete thing the reason points at
  commitment_id INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending|accepted|declined|snoozed|retired
  ignore_count INTEGER NOT NULL DEFAULT 0,
  snooze_until TEXT,
  resolved_ts TEXT
);

-- Show-off sessions (§19.3): summary-level log only. No guest audio, ever.
CREATE TABLE IF NOT EXISTS showoff_sessions (
  id INTEGER PRIMARY KEY,
  started_ts TEXT NOT NULL,
  ended_ts TEXT,
  exit_reason TEXT,
  told_summary TEXT,
  guests_heard INTEGER NOT NULL DEFAULT 0,
  declined_requests INTEGER NOT NULL DEFAULT 0,
  audio_retained INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS reminders (
  id INTEGER PRIMARY KEY,
  due REAL NOT NULL,                       -- unix time
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'waiting',  -- waiting | done | cancelled | failed
  tries INTEGER NOT NULL DEFAULT 0,
  every TEXT,                              -- weekdays as digits (0 Monday) or +seconds
  kind TEXT NOT NULL DEFAULT ''            -- '' a reminder | job | brief
);

-- One row per request: how long it took and what it cost. No text is kept here.
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  message_id INTEGER,
  via TEXT,
  ms REAL NOT NULL,
  model_calls INTEGER NOT NULL DEFAULT 0,
  questions INTEGER NOT NULL DEFAULT 0,
  ok INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Bounded async read-errands (GAP-1) and per-step cost/progress journal.
CREATE TABLE IF NOT EXISTS errands (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL,
  updated_ts TEXT NOT NULL,
  instruction TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',  -- queued|running|paused_for_question|completed|cancelled|budget_exhausted|failed
  root_scope_json TEXT NOT NULL DEFAULT '[]',
  max_steps INTEGER NOT NULL,
  max_seconds REAL NOT NULL,
  max_api_calls INTEGER NOT NULL,
  steps_done INTEGER NOT NULL DEFAULT 0,
  api_calls_used INTEGER NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  shadow_cost_usd REAL NOT NULL DEFAULT 0.0,
  active_elapsed_s REAL NOT NULL DEFAULT 0.0,
  plan_json TEXT NOT NULL DEFAULT '[]',
  report_json TEXT,
  error TEXT,
  cancelled_by TEXT,
  conversation_id INTEGER
);

CREATE TABLE IF NOT EXISTS errand_steps (
  id INTEGER PRIMARY KEY,
  errand_id INTEGER NOT NULL REFERENCES errands(id),
  step_no INTEGER NOT NULL,
  ts TEXT NOT NULL,
  finished_ts TEXT,
  skill TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'running',  -- running|ok|paused|skipped|refused|failed|cancelled
  args_json TEXT NOT NULL DEFAULT '{}',
  result_summary_json TEXT,
  model TEXT,
  api_calls INTEGER NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  shadow_cost_usd REAL NOT NULL DEFAULT 0.0,
  duration_ms REAL NOT NULL DEFAULT 0.0,
  untrusted_bytes INTEGER NOT NULL DEFAULT 0,
  error TEXT
);

-- Clarifying-question / owner-verification state seam (GAP-6 minimum).
CREATE TABLE IF NOT EXISTS pending_questions (
  id INTEGER PRIMARY KEY,
  errand_id INTEGER NOT NULL REFERENCES errands(id),
  ts TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'clarify',    -- scope_choice|verify_inference|conflict|clarify
  question TEXT NOT NULL,
  options_json TEXT NOT NULL DEFAULT '[]',
  candidate_fact_ids_json TEXT NOT NULL DEFAULT '[]',
  evidence_ref TEXT,
  attribute TEXT,                            -- BUG-A1: gap/conflict attribute key, when known
  status TEXT NOT NULL DEFAULT 'pending',  -- pending|confirmed|amended|rejected|answered|cancelled
  answer_text TEXT,
  resolved_ts TEXT,
  resolved_by_uid INTEGER,
  resolved_by_msg_id INTEGER
);
"""


class Store:
    def __init__(self, db_path: Path):
        db_path = Path(db_path)
        ensure_private_dir(db_path.parent)
        try:
            fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            os.chmod(db_path, 0o600)
        else:
            os.close(fd)
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists():
                os.chmod(sidecar, 0o600)
        self.db_path = db_path
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False,
                                     timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            # BH-K22: this DB is opened by the daemon AND short-lived CLI
            # processes (local fallbacks, doctor). WAL lets readers and a
            # writer coexist instead of serialising on the rollback
            # journal; busy_timeout makes brief contention wait rather
            # than fail a user command with "database is locked".
            # (journal_mode returns the mode actually set — on a
            # filesystem that cannot do WAL it quietly stays 'delete'.)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            # Additive migration (Phase 5): chunk embeddings alongside text.
            columns = {r[1] for r in self._conn.execute("PRAGMA table_info(doc_chunks)")}
            if "embedding" not in columns:
                self._conn.execute("ALTER TABLE doc_chunks ADD COLUMN embedding BLOB")
            if "every" not in {r[1] for r in self._conn.execute("PRAGMA table_info(reminders)")}:
                self._conn.execute("ALTER TABLE reminders ADD COLUMN every TEXT")
            if "kind" not in {r[1] for r in self._conn.execute("PRAGMA table_info(reminders)")}:
                self._conn.execute("ALTER TABLE reminders ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
            # GAP-3 migration: extraction provenance so truncation and parse
            # failures are recorded facts instead of silent losses (I1/I9).
            doc_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(documents)")}
            for column, ddl in (
                ("extractor", "ALTER TABLE documents ADD COLUMN extractor TEXT"),
                ("extracted_chars",
                 "ALTER TABLE documents ADD COLUMN extracted_chars INTEGER NOT NULL DEFAULT 0"),
                ("truncated",
                 "ALTER TABLE documents ADD COLUMN truncated INTEGER NOT NULL DEFAULT 0"),
                ("parse_error", "ALTER TABLE documents ADD COLUMN parse_error TEXT"),
            ):
                if column not in doc_cols:
                    self._conn.execute(ddl)
            if "extraction_version" not in doc_cols:
                self._conn.execute("ALTER TABLE documents ADD COLUMN extraction_version INTEGER NOT NULL DEFAULT 0")
            # BUG3 migration: purpose attribution for every live call
            llm_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(llm_calls)")}
            if "purpose" not in llm_cols:
                self._conn.execute("ALTER TABLE llm_calls ADD COLUMN purpose TEXT")
            if "is_user_turn" not in llm_cols:
                self._conn.execute("ALTER TABLE llm_calls ADD COLUMN is_user_turn INTEGER")
            # Additive migration (Phase 8): offline transcript provenance.
            transcript_columns = {
                r[1] for r in self._conn.execute("PRAGMA table_info(transcripts)")
            }
            if "confidence" not in transcript_columns:
                self._conn.execute("ALTER TABLE transcripts ADD COLUMN confidence REAL")
            if "cloud_status" not in transcript_columns:
                self._conn.execute(
                    "ALTER TABLE transcripts ADD COLUMN cloud_status TEXT "
                    "NOT NULL DEFAULT 'complete'")
            if "offline_text" not in transcript_columns:
                self._conn.execute("ALTER TABLE transcripts ADD COLUMN offline_text TEXT")
            # Additive migration (Stage B): one conversation, two channels.
            message_columns = {
                r[1] for r in self._conn.execute("PRAGMA table_info(messages)")
            }
            if "channel" not in message_columns:
                self._conn.execute(
                    "ALTER TABLE messages ADD COLUMN channel TEXT NOT NULL "
                    "DEFAULT 'voice'")
            # BUG-A1 migration: gap/conflict questions remember their attribute
            # key so an owner answer can create a fact for exactly that gap.
            question_columns = {
                r[1] for r in self._conn.execute("PRAGMA table_info(pending_questions)")
            }
            if "attribute" not in question_columns:
                self._conn.execute(
                    "ALTER TABLE pending_questions ADD COLUMN attribute TEXT")
            self.fts5_available = self._init_fts5()
            self._conn.commit()

    def _init_fts5(self) -> bool:
        """FTS5 keyword search over chunks (§3.8 hybrid retrieval starts
        here; vectors join in Phase 5). Guarded: some SQLite builds lack
        FTS5 — search then degrades to LIKE, never to a crash."""
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS doc_chunks_fts "
                "USING fts5(text, content='doc_chunks', content_rowid='id')")
            return True
        except Exception:
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- cost ledger (§3.2: a ledger write on every call) -------------------
    def log_llm_call(self, **fields) -> int:
        # BUG6 cost audit: every row carries a purpose, failures included. A
        # NULL purpose makes "which calls failed?" unanswerable without reading
        # error strings, which is how silent Live failures hide.
        purpose = fields.get("purpose") or fields.get("role") or "unknown"
        fields["purpose"] = purpose
        columns = [
            "ts", "correlation_id", "role", "model", "mode", "tokens_in",
            "tokens_out", "tokens_estimated", "audio_seconds", "cost_usd",
            "latency_ms", "ok", "verified", "attempt", "fixture_key", "error",
            "purpose", "is_user_turn",
        ]
        values = [fields.get(c) for c in columns]
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO llm_calls ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})",
                values,
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def llm_summary(self, since_iso: str | None = None) -> dict:
        where = "WHERE ts >= ?" if since_iso else ""
        params = (since_iso,) if since_iso else ()
        with self._lock:
            row = self._conn.execute(
                f"""SELECT COUNT(*) AS calls,
                           COALESCE(SUM(tokens_in),0) AS tokens_in,
                           COALESCE(SUM(tokens_out),0) AS tokens_out,
                           COALESCE(SUM(audio_seconds),0) AS audio_seconds,
                           COALESCE(SUM(cost_usd),0) AS cost_usd,
                           COALESCE(SUM(ok=0),0) AS failures
                    FROM llm_calls {where}""",
                params,
            ).fetchone()
            by_model = self._conn.execute(
                f"""SELECT model, mode, COUNT(*) AS calls,
                           COALESCE(SUM(tokens_in+tokens_out),0) AS tokens,
                           COALESCE(SUM(cost_usd),0) AS cost_usd
                    FROM llm_calls {where}
                    GROUP BY model, mode ORDER BY calls DESC""",
                params,
            ).fetchall()
            by_purpose = self._conn.execute(
                f"""SELECT COALESCE(purpose, role) AS purpose, COUNT(*) AS calls,
                           COALESCE(SUM(tokens_in+tokens_out),0) AS tokens,
                           COALESCE(SUM(cost_usd),0) AS cost_usd
                    FROM llm_calls {where}
                    GROUP BY COALESCE(purpose, role) ORDER BY calls DESC""",
                params,
            ).fetchall()
        return {
            "calls": row["calls"],
            "tokens_in": row["tokens_in"],
            "tokens_out": row["tokens_out"],
            "audio_seconds": row["audio_seconds"],
            "cost_usd": row["cost_usd"],
            "failures": row["failures"],
            "by_model": [dict(r) for r in by_model],
            "by_purpose": [dict(r) for r in by_purpose],
        }

    def calls_since(self, since_iso: str, model: str | None = None, purpose: str | None = None) -> int:
        query = "SELECT COUNT(*) AS n FROM llm_calls WHERE ts >= ? AND mode != 'mock'"
        params: list = [since_iso]
        if model:
            query += " AND model = ?"
            params.append(model)
        if purpose:
            query += " AND purpose = ?"
            params.append(purpose)
        with self._lock:
            return int(self._conn.execute(query, tuple(params)).fetchone()["n"])

    def grounding_calls_since(self, since_iso: str, *,
                              role: str = "vision_grounding") -> int:
        """Count all diverted vision-grounding calls recorded since `since_iso`.

        Counts every grounding mode (diverted, local, fixture) so the per-day
        cap in `[quota.grounding]` is enforced identically in production and
        sandbox verification, strictly isolated from the personality tier.
        """
        with self._lock:
            return int(self._conn.execute(
                "SELECT COUNT(*) AS n FROM llm_calls WHERE ts >= ? AND role = ?",
                (since_iso, role),
            ).fetchone()["n"])

    def recent_llm_calls(self, limit: int = 5) -> list[dict]:
        """Newest ledger rows first — the §0 spike reads its measured token
        figure from the row its own call wrote (never an estimate guess)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM llm_calls ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [dict(row) for row in rows]

    def failure_summary_since(self, since_iso: str) -> list[dict]:
        """Failed calls, grouped by purpose/model/error — the evidence behind
        `assist cost`'s failure count (BUG6 cost note).

        Grouping by purpose as well as error is deliberate: five failures from
        key/voice housekeeping and five from silent Live transport failures
        look identical in a bare count.
        """
        with self._lock:
            rows = self._conn.execute(
                """SELECT COALESCE(NULLIF(purpose, ''), '(untagged)') AS purpose,
                          role, model, mode,
                          COALESCE(error, '(no error recorded)') AS error,
                          COUNT(*) AS n
                   FROM llm_calls
                   WHERE ts >= ? AND ok = 0
                   GROUP BY purpose, role, model, mode, error
                   ORDER BY n DESC, purpose""",
                (since_iso,),
            ).fetchall()
        return [dict(r) for r in rows]

    def calls_by_purpose_since(self, since_iso: str) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT COALESCE(purpose, role) AS purpose, COUNT(*) AS n FROM llm_calls WHERE ts >= ? AND mode != 'mock' GROUP BY COALESCE(purpose, role)",
                (since_iso,),
            ).fetchall()
        return {r["purpose"]: r["n"] for r in rows}

    def user_turn_calls_since(self, since_iso: str) -> int:
        with self._lock:
            return int(self._conn.execute(
                "SELECT COUNT(*) AS n FROM llm_calls WHERE ts >= ? AND mode != 'mock' AND is_user_turn = 1",
                (since_iso,)).fetchone()["n"])

    def housekeeping_calls_since(self, since_iso: str) -> int:
        with self._lock:
            return int(self._conn.execute(
                "SELECT COUNT(*) AS n FROM llm_calls WHERE ts >= ? AND mode != 'mock' AND (is_user_turn = 0 OR is_user_turn IS NULL) AND purpose != 'user_turn'",
                (since_iso,)).fetchone()["n"])

    # -- transcripts (raw + cleaned side by side, §12.5) ----------------------
    _TRANSCRIPT_COLUMNS: ClassVar[list[str]] = [
        "ts", "session_id", "audio_path", "raw_text", "cleaned_text", "language",
        "backend", "model", "duration_s", "divergence_pct", "flagged", "inbox_path",
        "confidence", "cloud_status", "offline_text",
    ]

    def log_transcript(self, **fields) -> int:
        fields.setdefault("cloud_status", "complete")
        values = [fields.get(c) for c in self._TRANSCRIPT_COLUMNS]
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO transcripts ({', '.join(self._TRANSCRIPT_COLUMNS)}) "
                f"VALUES ({', '.join('?' * len(self._TRANSCRIPT_COLUMNS))})",
                values,
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def recent_transcripts(self, limit: int = 10) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM transcripts ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_transcript(self, transcript_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM transcripts WHERE id = ?", (transcript_id,)
            ).fetchone()
        return dict(row) if row else None

    def update_transcript_cloud(self, transcript_id: int, *, text: str,
                                backend: str, model: str | None,
                                confidence: float | None = None) -> None:
        """Replace an offline placeholder with the cloud pass while keeping
        the placeholder itself in offline_text — provenance is not erased."""
        with self._lock:
            self._conn.execute(
                """UPDATE transcripts
                   SET offline_text = COALESCE(offline_text, raw_text),
                       raw_text = ?, backend = ?, model = ?,
                       confidence = COALESCE(?, confidence),
                       cloud_status = 'cloud_complete'
                   WHERE id = ?""",
                (text, backend, model, confidence, transcript_id))
            self._conn.commit()

    def update_transcript_cleanup(self, transcript_id: int, *, cleaned_text,
                                  divergence_pct, flagged: bool,
                                  model: str | None) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE transcripts
                   SET cleaned_text = ?, divergence_pct = ?, flagged = ?,
                       model = COALESCE(?, model)
                   WHERE id = ?""",
                (cleaned_text, divergence_pct, 1 if flagged else 0,
                 model, transcript_id))
            self._conn.commit()

    def set_transcript_cloud_status(self, transcript_id: int, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE transcripts SET cloud_status = ? WHERE id = ?",
                (status, transcript_id))
            self._conn.commit()

    # -- durable cloud-work queue (Phase 8, §13.9: queue, don't fail) ---------
    def enqueue_cloud_job(self, *, ts: str, kind: str, payload_json: str,
                          requires_approval: bool = False,
                          status: str = "pending") -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO cloud_jobs
                   (ts, kind, payload_json, status, requires_approval)
                   VALUES (?, ?, ?, ?, ?)""",
                (ts, kind, payload_json, status, 1 if requires_approval else 0))
            self._conn.commit()
            return int(cur.lastrowid)

    def list_cloud_jobs(self, status: str | Sequence[str] | None = None,
                        limit: int = 100) -> list[dict]:
        query = "SELECT * FROM cloud_jobs"
        params: list = []
        if isinstance(status, str):
            query += " WHERE status = ?"
            params.append(status)
        elif status:
            placeholders = ", ".join("?" * len(status))
            query += f" WHERE status IN ({placeholders})"
            params.extend(status)
        query += " ORDER BY id LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def get_cloud_job(self, job_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cloud_jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def update_cloud_job(self, job_id: int, *, status: str,
                         result_json: str | None = None,
                         error: str | None = None,
                         completed_ts: str | None = None,
                         increment_attempts: bool = False) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE cloud_jobs
                   SET status = ?, result_json = ?, last_error = ?,
                       completed_ts = ?,
                       attempts = attempts + ?
                   WHERE id = ?""",
                (status, result_json, error, completed_ts,
                 1 if increment_attempts else 0, job_id))
            self._conn.commit()

    def claim_cloud_job(self, job_id: int, *, to_status: str = "running",
                        from_statuses: Sequence[str] = ("pending", "approved"),
                        increment_attempts: bool = True) -> bool:
        """Atomic conditional state claim on one queue job (BH-C3).

        Selecting a job and then updating it to `running` are two separate
        statements, so two concurrent drains could both select the same job
        and both run it — repeating model calls and side effects. This is a
        single conditional UPDATE: SQLite applies it atomically, so at most
        one caller sees `rowcount == 1` and only that caller may handle the
        job (and only it increments `attempts`).
        """
        placeholders = ", ".join("?" * len(from_statuses))
        with self._lock:
            cur = self._conn.execute(
                f"""UPDATE cloud_jobs
                    SET status = ?, attempts = attempts + ?
                    WHERE id = ? AND status IN ({placeholders})""",
                (to_status, 1 if increment_attempts else 0, job_id, *from_statuses))
            self._conn.commit()
            return cur.rowcount == 1

    def cloud_job_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM cloud_jobs GROUP BY status"
            ).fetchall()
        return {str(r["status"]): int(r["n"]) for r in rows}

    # -- documents / chunks (indexer, §3.7-3.8) -------------------------------
    def upsert_document(self, *, path, root, sha256, size, mtime, mime, ext,
                        indexed_ts, never_send, text_chunks: list[str],
                        extractor: str | None = None,
                        extracted_chars: int | None = None,
                        truncated: bool = False,
                        parse_error: str | None = None,
                        status: str | None = None) -> int:
        """Record one indexed document and its extraction provenance (GAP-3).

        `truncated`/`parse_error` are stored, never inferred away: a reader can
        always ask "is this the whole file?" and get an honest answer (I1).
        `status` defaults to `indexed`, or `error` when a parse error is given.
        """
        resolved_chars = (
            int(extracted_chars)
            if extracted_chars is not None
            else 0
        )
        resolved_status = status or ("error" if parse_error else "indexed")
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO documents (path, root, sha256, size, mtime, mime, ext,
                                          indexed_ts, never_send, status, extractor,
                                          extracted_chars, truncated, parse_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(path) DO UPDATE SET root=excluded.root,
                     sha256=excluded.sha256, size=excluded.size, mtime=excluded.mtime,
                     mime=excluded.mime, ext=excluded.ext, indexed_ts=excluded.indexed_ts,
                     never_send=excluded.never_send, status=excluded.status,
                     extractor=excluded.extractor,
                     extracted_chars=excluded.extracted_chars,
                     truncated=excluded.truncated,
                     parse_error=excluded.parse_error
                   RETURNING id""",
                (path, root, sha256, size, mtime, mime, ext, indexed_ts, never_send,
                 resolved_status, extractor, resolved_chars,
                 1 if truncated else 0, parse_error),
            )
            doc_id = int(cur.fetchone()[0])
            self._conn.execute("UPDATE documents SET extraction_version=1 WHERE id=?", (doc_id,))
            self._conn.execute("DELETE FROM doc_chunks WHERE doc_id = ?", (doc_id,))
            counted_chars = 0

            def counted_chunks():
                nonlocal counted_chars
                for i, chunk in enumerate(text_chunks):
                    counted_chars += len(chunk)
                    yield doc_id, i, chunk

            try:
                self._conn.executemany(
                    "INSERT INTO doc_chunks (doc_id, chunk_no, text) VALUES (?, ?, ?)",
                    counted_chunks(),
                )
                if extracted_chars is None:
                    self._conn.execute("UPDATE documents SET extracted_chars=? WHERE id=?",
                                       (counted_chars, doc_id))
            except Exception:
                self._conn.rollback()
                raise
            if self.fts5_available:
                self._conn.execute(
                    "INSERT INTO doc_chunks_fts (doc_chunks_fts) VALUES ('rebuild')")
            self._conn.commit()
            return doc_id

    def document_chunks(self, doc_id: int, *, offset: int = 0,
                        limit: int = 20) -> list[dict]:
        """Ordered chunk page for one document (GAP-3 pagination seam).

        The reader used to expose only the first 600 chars of chunk 0
        (`document_preview`), so prose longer than a preview could not be read
        at all. This is the cursor the readers page.
        """
        offset = max(0, int(offset))
        limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """SELECT chunk_no, text FROM doc_chunks WHERE doc_id = ?
                   ORDER BY chunk_no LIMIT ? OFFSET ?""",
                (int(doc_id), limit, offset)).fetchall()
        return [dict(r) for r in rows]

    def document_chunk_count(self, doc_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM doc_chunks WHERE doc_id = ?",
                (int(doc_id),)).fetchone()
        return int(row["n"]) if row else 0

    def search_document_metadata(
        self,
        *,
        terms: Iterable[str] | None = None,
        exts: Iterable[str] | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
        modified_after: float | None = None,
        modified_before: float | None = None,
        structured_only: bool = False,
        truncated_only: bool = False,
        error_only: bool = False,
        cloud_bound: bool = False,
        limit: int = 50,
    ) -> list[dict]:
        """Path/filename/extension/size/mtime search over `documents` (GAP-2).

        `Store._search` only ever joined `doc_chunks`, so a file whose text was
        never extracted (a `.zip`, a `.sqlite`, a binary) was invisible even
        when its *filename* matched the owner's words. This query never looks
        at chunk text at all, which is what makes it fast and total.

        `cloud_bound=True` excludes `never_send=1` rows in SQL (§10.7), so a
        cloud caller cannot receive a privacy-fenced path by forgetting a
        filter.
        """
        where = ["status != 'missing'"]
        if cloud_bound:
            where.append("never_send = 0")
        params: list = []
        cleaned = _search_terms(" ".join(terms or []))
        if cleaned:
            patterns = _like_patterns(cleaned)
            where.append(
                "(" + " OR ".join(
                    ["LOWER(path) LIKE ? ESCAPE '\\'"] * len(patterns)) + ")"
            )
            params.extend(patterns)
        ext_list = [
            (e if str(e).startswith(".") else f".{e}").lower()
            for e in (exts or []) if str(e).strip()
        ]
        if ext_list:
            where.append("LOWER(ext) IN (" + ", ".join("?" * len(ext_list)) + ")")
            params.extend(ext_list)
        if min_size is not None:
            where.append("size >= ?")
            params.append(int(min_size))
        if max_size is not None:
            where.append("size <= ?")
            params.append(int(max_size))
        if modified_after is not None:
            where.append("mtime >= ?")
            params.append(float(modified_after))
        if modified_before is not None:
            where.append("mtime <= ?")
            params.append(float(modified_before))
        if structured_only:
            structured = (".json", ".jsonl", ".ndjson", ".csv", ".tsv", ".xml",
                          ".sqlite", ".sqlite3", ".db", ".zip", ".tar",
                          ".docx", ".xlsx", ".pptx", ".odt")
            where.append("LOWER(ext) IN (" + ", ".join("?" * len(structured)) + ")")
            params.extend(structured)
        if truncated_only:
            where.append("truncated = 1")
        if error_only:
            where.append("(status = 'error' OR parse_error IS NOT NULL)")
        params.append(max(1, int(limit)))
        sql = (
            "SELECT id, path, root, sha256, size, mtime, mime, ext, never_send, "
            "status, extractor, extracted_chars, truncated, parse_error "
            f"FROM documents WHERE {' AND '.join(where)} "
            "ORDER BY mtime DESC, path LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def extraction_report(self) -> dict:
        """What the index knows, honestly: truncations and parse errors named.

        The GAP-3 defect was not only lost bytes; it was lost *evidence* of the
        loss. This is the surface a `doctor`/`assist` caller prints so a cut
        file can never masquerade as a complete one (I1/I9).
        """
        with self._lock:
            rows = self._conn.execute(
                """SELECT COALESCE(extractor, 'unknown') AS extractor,
                          COUNT(*) AS docs,
                          SUM(CASE WHEN truncated = 1 THEN 1 ELSE 0 END) AS truncated,
                          SUM(CASE WHEN status = 'error' OR parse_error IS NOT NULL THEN 1 ELSE 0 END) AS errors
                   FROM documents WHERE status != 'missing'
                   GROUP BY COALESCE(extractor, 'unknown')
                   ORDER BY docs DESC""").fetchall()
            totals = self._conn.execute(
                """SELECT COUNT(*) AS docs,
                          SUM(CASE WHEN truncated = 1 THEN 1 ELSE 0 END) AS truncated,
                          SUM(CASE WHEN status = 'error' OR parse_error IS NOT NULL THEN 1 ELSE 0 END) AS errors,
                          SUM(extracted_chars) AS chars
                   FROM documents WHERE status != 'missing'""").fetchone()
        return {
            "by_extractor": [dict(r) for r in rows],
            "totals": dict(totals) if totals else {},
        }

    def document_by_path(self, path: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM documents WHERE path = ?", (path,)).fetchone()
        return dict(row) if row else None

    def documents_in_root(self, root: str, *, active_only: bool = True) -> list[dict]:
        query = "SELECT * FROM documents WHERE root = ?"
        if active_only:
            query += " AND status != 'missing'"
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY path", (root,)).fetchall()
        return [dict(r) for r in rows]

    def mark_document_error(self, path: str, error: str, *, root: str, size: int,
                            mtime: float, ext: str, never_send: int) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO documents (path, root, sha256, size, mtime, ext, never_send,
                                          status, parse_error, indexed_ts)
                   VALUES (?, ?, '', ?, ?, ?, ?, 'error', ?, datetime('now'))
                   ON CONFLICT(path) DO UPDATE SET status='error', parse_error=excluded.parse_error,
                     never_send=excluded.never_send""",
                (path, root, size, mtime, ext, never_send, error))
            self._conn.commit()

    def mark_missing(self, paths: list[str]) -> None:
        with self._lock:
            self._conn.executemany(
                "UPDATE documents SET status = 'missing' WHERE path = ?",
                [(p,) for p in paths])
            self._conn.commit()

    def get_document_chunks(self, doc_id: int, *, offset: int = 0, limit: int = 100,
                            cloud_bound: bool = False) -> dict:
        """Page indexed text without treating a preview as a complete document."""
        if offset < 0 or not 1 <= limit <= 1000:
            raise ValueError("invalid chunk cursor or limit")
        with self._lock:
            doc = self._conn.execute("SELECT status, never_send FROM documents WHERE id=?", (doc_id,)).fetchone()
            if doc is None or doc["status"] != "indexed":
                raise ValueError("document missing or not indexed")
            if cloud_bound and doc["never_send"]:
                raise PermissionError("document is never_send_to_cloud")
            rows = self._conn.execute(
                "SELECT chunk_no, text FROM doc_chunks WHERE doc_id=? AND chunk_no>=? ORDER BY chunk_no LIMIT ?",
                (doc_id, offset, limit + 1)).fetchall()
        page = rows[:limit]
        return {"chunks": [dict(r) for r in page], "trusted": False,
                "next_cursor": page[-1]["chunk_no"] + 1 if len(rows) > limit else None,
                "eof": len(rows) <= limit}

    def document_preview(self, doc_id: int, chars: int = 600) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT c.text FROM doc_chunks c JOIN documents d ON d.id=c.doc_id WHERE c.doc_id = ? AND d.status = 'indexed' ORDER BY c.chunk_no LIMIT 1",
                (doc_id,)).fetchone()
        return row["text"][:chars] if row else ""

    def search_documents(self, query: str, limit: int = 10) -> list[dict]:
        """Keyword search over the local index (FTS5, LIKE fallback).

        `query` is *user text*, never FTS5 syntax: quotes, parentheses and
        operators are searched as literal text, and a query made only of
        punctuation safely returns no hits instead of raising (BH-E2).
        Local-only: zero tokens.
        """
        return self._search(_search_terms(query), limit=limit)

    def search_documents_any(self, terms: Iterable[str], limit: int = 10) -> list[dict]:
        """OR-combined keyword search — the FTS arm of `Memory.recall()` (§16).

        Terms are still tokenized and quoted, so this keeps OR *semantics*
        without becoming an injection point for FTS5 operators.
        """
        return self._search(_search_terms(" ".join(terms)), limit=limit, joiner=" OR ")

    def _search(self, terms: list[str], *, limit: int, joiner: str = " ") -> list[dict]:
        if not terms:
            return []          # nothing but punctuation: no hits, no crash
        with self._lock:
            if self.fts5_available:
                try:
                    rows = self._conn.execute(
                        """SELECT d.path,
                                  snippet(doc_chunks_fts, 0, '[', ']', '…', 12) AS snip
                           FROM doc_chunks_fts f JOIN doc_chunks c ON c.id = f.rowid
                           JOIN documents d ON d.id = c.doc_id
                           WHERE doc_chunks_fts MATCH ? AND d.status = 'indexed'
                           ORDER BY rank LIMIT ?""",
                        (_fts_match_expression(terms, joiner=joiner), limit)).fetchall()
                    return [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    pass       # degrade to LIKE, never crash (module contract)
            # LIKE fallback (SQLite builds without FTS5): same literal-term
            # reading, wildcards escaped so punctuation cannot widen a match.
            boolean = "OR" if joiner.strip().upper() == "OR" else "AND"
            clause = f" {boolean} ".join(
                ["LOWER(c.text) LIKE ? ESCAPE '\\'"] * len(terms))
            rows = self._conn.execute(
                f"""SELECT d.path, substr(c.text, 1, 120) AS snip
                    FROM doc_chunks c JOIN documents d ON d.id = c.doc_id
                    WHERE ({clause}) AND d.status = 'indexed' LIMIT ?""",
                (*_like_patterns(terms), limit)).fetchall()
        return [dict(r) for r in rows]

    # -- plans (shadow mode first, §4.3) -------------------------------------
    def create_plan(self, ts: str, root: str, mode: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO plans (ts, root, mode, status) VALUES (?, ?, ?, 'building')",
                (ts, root, mode))
            self._conn.commit()
            return int(cur.lastrowid)

    def finish_plan(self, plan_id: int, *, total: int, placed: int, abstained: int,
                    shadow_log_path: str | None, stats_json: str,
                    error: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE plans SET status = ?, total = ?, placed_tier0 = ?, "
                "abstained = ?, shadow_log_path = ?, stats_json = ?, error = ? "
                "WHERE id = ?",
                ("failed" if error else "ready", total, placed, abstained,
                 shadow_log_path, stats_json, error, plan_id))
            self._conn.commit()

    def add_plan_items(self, plan_id: int, items: list[dict]) -> None:
        columns = ["doc_id", "src", "dest", "new_name", "confidence",
                   "tier", "rule", "reason", "decision"]
        with self._lock:
            self._conn.executemany(
                f"INSERT INTO plan_items (plan_id, {', '.join(columns)}) "
                f"VALUES (?, {', '.join('?' * len(columns))})",
                [(plan_id, *[item.get(c) for c in columns]) for item in items])
            self._conn.commit()

    def get_plan(self, plan_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
        return dict(row) if row else None

    def list_plans(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM plans ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def plan_items(self, plan_id: int, decision: str | None = None) -> list[dict]:
        query = "SELECT * FROM plan_items WHERE plan_id = ?"
        params: tuple = (plan_id,)
        if decision:
            query += " AND decision = ?"
            params = (plan_id, decision)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY src", params).fetchall()
        return [dict(r) for r in rows]

    def set_item_decision(self, item_id: int, decision: str) -> bool:
        """Review queue mutations (§4.4): approve → auto, reject → rejected."""
        with self._lock:
            cur = self._conn.execute("UPDATE plan_items SET decision = ? WHERE id = ?",
                                     (decision, item_id))
            self._conn.commit()
            return cur.rowcount == 1

    def set_plan_status(self, plan_id: int, status: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE plans SET status = ? WHERE id = ?",
                               (status, plan_id))
            self._conn.commit()

    # -- embeddings + hybrid retrieval (Phase 5, §3.8/§16) ----------------------
    def chunks_missing_embeddings(self, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, text FROM doc_chunks WHERE embedding IS NULL LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def set_chunk_embedding(self, chunk_id: int, blob: bytes) -> None:
        with self._lock:
            self._conn.execute("UPDATE doc_chunks SET embedding = ? WHERE id = ?",
                               (blob, chunk_id))
            self._conn.commit()

    def embedded_chunks(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT c.id, c.text, c.embedding, d.path
                   FROM doc_chunks c JOIN documents d ON d.id = c.doc_id
                   WHERE c.embedding IS NOT NULL AND d.status = 'indexed'"""
            ).fetchall()
        return [dict(r) for r in rows]

    # -- memory: facts & conversations (§16) ------------------------------------
    def reject_fact_claim(self, *, fact_hash: str, kind: str, ts: str,
                          evidence: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO rejected_fact_hashes (fact_hash, kind, rejected_ts, evidence) VALUES (?, ?, ?, ?)",
                (fact_hash, kind, ts, evidence))
            self._conn.commit()

    def is_fact_claim_rejected(self, fact_hash: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM rejected_fact_hashes WHERE fact_hash = ?",
                (fact_hash,)).fetchone() is not None

    def add_fact(self, *, ts, kind, text, source="stated", confidence=1.0,
                 evidence=None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO facts (ts, kind, text, source, confidence, evidence) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts, kind, text, source, confidence, evidence))
            self._conn.commit()
            return int(cur.lastrowid)

    def list_facts(self, *, kind: str | None = None, active_only: bool = True) -> list[dict]:
        query = "SELECT * FROM facts WHERE 1=1"
        params: list = []
        if active_only:
            query += " AND active = 1"
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY id", params).fetchall()
        return [dict(r) for r in rows]

    def forget_facts(self, topic: str) -> int:
        """`assist forget <topic>` — deletes, no argument (§16). Matches an
        exact id ('#7' / '7') or a text substring."""
        return self.forget_facts_detailed(topic)[0]

    def forget_facts_detailed(self, topic: str) -> tuple[int, list[int]]:
        """Deactivate matching facts and return `(count, ids)`.

        The ids are read under the SAME lock and predicate as the UPDATE, so
        the receipt names exactly the rows the database deactivated rather
        than what the caller hoped to match. After the call the ids are
        unknowable (the row keeps no record of who deactivated it), which is
        why they are collected here and not reconstructed later.
        """
        with self._lock:
            if topic.lstrip("#").isdigit():
                where, args = "id = ? AND active = 1", (int(topic.lstrip("#")),)
            else:
                # Topic is user text, not a SQL pattern: `%` and `_` must
                # stay literal or `forget %` would deactivate every fact.
                escaped = (topic.replace("\\", "\\\\")
                           .replace("%", "\\%").replace("_", "\\_"))
                where, args = ("active = 1 AND text LIKE ? ESCAPE '\\'",
                               (f"%{escaped}%",))
            ids = [int(r[0]) for r in self._conn.execute(
                f"SELECT id FROM facts WHERE {where}", args).fetchall()]
            cur = self._conn.execute(
                f"UPDATE facts SET active = 0 WHERE {where}", args)
            self._conn.commit()
            # Same lock, same predicate, one transaction: a disagreement here
            # would mean the two statements saw different rows, so report the
            # database's own count and let the caller decide what that means.
            return int(cur.rowcount), ids

    def deactivate_facts(self, fact_ids) -> int:
        """Deactivate a set of facts in one transaction (declined commitments).

        `InitiativeService.decline()` used to reach into `store._lock` and
        `store._conn` directly, so the SQL lived in two modules and a future
        connection change would break only the caller that forgot. The store
        owns its schema; callers own the policy.
        """
        ids = sorted({int(fact_id) for fact_id in fact_ids})
        if not ids:
            return 0
        placeholders = ", ".join("?" * len(ids))
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE facts SET active = 0 WHERE id IN ({placeholders})",
                tuple(ids))
            self._conn.commit()
            return cur.rowcount

    def get_or_create_conversation(self, ts: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM conversations ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                return int(row[0])
            cur = self._conn.execute("INSERT INTO conversations (ts) VALUES (?)", (ts,))
            self._conn.commit()
            return int(cur.lastrowid)

    def add_message(self, conversation_id: int, ts: str, role: str, text: str,
                    via: str | None = None, channel: str = "voice") -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (conversation_id, ts, role, text, via, channel) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, ts, role, text, via, channel))
            self._conn.commit()
            return int(cur.lastrowid)

    def recent_messages(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def conversation_messages(self, conversation_id: int, limit: int = 200) -> list[dict]:
        """Messages for ONE conversation, oldest first (console history)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? "
                "ORDER BY id DESC LIMIT ?", (conversation_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def latest_conversation(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    # -- holding shelf (Stage B, §19.1) --------------------------------------
    def add_holding(self, *, ts: str, kind: str, title: str, detail: str | None = None,
                    source: str | None = None, ref: str | None = None,
                    due_ts: str | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO holdings
                   (ts, kind, title, detail, source, ref, status, due_ts, updated_ts)
                   VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
                (ts, kind, title, detail, source, ref, due_ts, ts))
            self._conn.commit()
            return int(cur.lastrowid)

    def list_holdings(self, status: str | None = "active",
                      limit: int = 50) -> list[dict]:
        query = "SELECT * FROM holdings"
        params: list = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    # -- knocks (Stage C, schema now so B can render the shelf) --------------
    def create_knock(self, *, ts: str, topic: str, reason: str, kind: str,
                     urgency: str = "normal", referent: str | None = None,
                     commitment_id: int | None = None) -> int:
        if not str(reason or "").strip():
            raise ValueError("a knock requires a stored, citable reason")
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO knocks
                   (ts, topic, reason, kind, urgency, referent, commitment_id,
                    status, ignore_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0)""",
                (ts, topic, reason.strip(), kind, urgency, referent,
                 commitment_id))
            self._conn.commit()
            return int(cur.lastrowid)

    def get_knock(self, knock_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM knocks WHERE id = ?", (knock_id,)).fetchone()
        return dict(row) if row else None

    def list_knocks(self, status: str | None = "pending",
                    limit: int = 50) -> list[dict]:
        query = "SELECT * FROM knocks"
        params: list = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def update_knock(self, knock_id: int, **fields) -> bool:
        allowed = {"status", "ignore_count", "snooze_until", "resolved_ts",
                   "commitment_id"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return False
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE knocks SET {assignments} WHERE id = ?",
                (*updates.values(), knock_id))
            self._conn.commit()
            return cur.rowcount == 1

    # -- show-off sessions (Stage D, schema now) ------------------------------
    def start_showoff_session(self, *, ts: str, told_summary: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO showoff_sessions
                   (started_ts, told_summary, audio_retained)
                   VALUES (?, ?, 0)""", (ts, told_summary))
            self._conn.commit()
            return int(cur.lastrowid)

    def end_showoff_session(self, session_id: int, *, ts: str, exit_reason: str,
                            guests_heard: int, declined_requests: int) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE showoff_sessions
                   SET ended_ts = ?, exit_reason = ?, guests_heard = ?,
                       declined_requests = ?, audio_retained = 0
                   WHERE id = ?""",
                (ts, exit_reason, guests_heard, declined_requests, session_id))
            self._conn.commit()

    def update_showoff_counts(self, session_id: int, *, guests_heard: int,
                              declined_requests: int) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE showoff_sessions
                   SET guests_heard = ?, declined_requests = ?, audio_retained = 0
                   WHERE id = ?""",
                (guests_heard, declined_requests, session_id))
            self._conn.commit()

    def list_showoff_sessions(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM showoff_sessions ORDER BY id DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    # -- operations journal queries (executor/undo, §4.2/§4.4) -----------------
    def get_operation(self, op_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM operations WHERE id = ?", (op_id,)).fetchone()
        return dict(row) if row else None

    def committed_operations(self, *, plan_id: int | None = None,
                             since_iso: str | None = None) -> list[dict]:
        query = "SELECT * FROM operations WHERE status = 'committed'"
        params: list = []
        if plan_id is not None:
            query += " AND plan_id = ?"
            params.append(plan_id)
        if since_iso:
            query += " AND ts >= ?"
            params.append(since_iso)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY id", params).fetchall()
        return [dict(r) for r in rows]

    def undoable_operations(self, *, plan_id: int | None = None,
                            since_iso: str | None = None) -> list[dict]:
        query = "SELECT * FROM operations WHERE status IN ('committed', 'copied', 'intent')"
        params: list = []
        if plan_id is not None:
            query += " AND plan_id = ?"
            params.append(plan_id)
        if since_iso:
            query += " AND ts >= ?"
            params.append(since_iso)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY id", params).fetchall()
        return [dict(r) for r in rows]

    def ops_since(self, since_iso: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM operations WHERE ts >= ? "
                "AND status IN ('committed','intent','copied')", (since_iso,)).fetchone()
        return int(row["n"])

    def mark_rolled_back(self, op_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE operations SET status = 'rolled_back' "
                               "WHERE id = ?", (op_id,))
            self._conn.commit()

    # -- safety-spine journal (§4.2) ----------------------------------------
    def outstanding_intents(self) -> list[dict]:
        """Intents with no commit — daemon startup recovery inspects these.
        `copied` is still outstanding: its source unlink may not have run."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM operations "
                "WHERE status IN ('intent', 'copied') ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    # -- persona governor log + tiny state ----------------------------------
    def log_persona_event(self, ts: str, kind: str, detail_json: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO persona_events (ts, kind, detail) VALUES (?, ?, ?)",
                (ts, kind, detail_json),
            )
            self._conn.commit()

    def list_persona_events(self, *, kind: str | None = None,
                            limit: int = 50) -> list[dict]:
        query = "SELECT * FROM persona_events"
        params: list = []
        if kind:
            query += " WHERE kind = ?"
            params.append(kind)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    # -- reminders and the task log -------------------------------------------
    def add_reminder(self, due: float, text: str, every: str | None = None, kind: str = "") -> int:
        with self._lock:
            row = self._conn.execute(
                "INSERT INTO reminders (due, text, every, kind) VALUES (?, ?, ?, ?)",
                (due, text, every, kind))
            self._conn.commit()
        return int(row.lastrowid)

    def reminders(self, *, due_by: float | None = None) -> list[dict]:
        """Waiting reminders, soonest first; only those due by a time if given."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM reminders WHERE status = 'waiting' AND due <= ? ORDER BY due, id",
                (due_by if due_by is not None else 1e18,)).fetchall()
        return [dict(row) for row in rows]

    def past_reminders(self, limit: int = 15) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM reminders WHERE status = 'done' AND kind = '' ORDER BY due DESC LIMIT ?",
                                      (int(limit),)).fetchall()
        return [dict(row) for row in rows]

    def last_reminder(self) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reminders WHERE status = 'done' AND kind = '' ORDER BY due DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def close_reminders(self, ids: list[int], status: str) -> None:
        with self._lock:
            self._conn.executemany(
                "UPDATE reminders SET status = ? WHERE id = ? AND status = 'waiting'",
                [(status, int(i)) for i in ids])
            self._conn.commit()

    def repeat_reminder(self, reminder_id: int, due: float, status: str) -> None:
        """Keep this one as finished and move the series on, in one step."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO reminders (due, text, status, tries, kind) SELECT due, text, ?, tries, kind"
                " FROM reminders WHERE id = ? AND status = 'waiting'", (status, reminder_id))
            self._conn.execute(
                "UPDATE reminders SET due = ?, tries = 0 WHERE id = ? AND status = 'waiting'",
                (due, reminder_id))
            self._conn.commit()

    def retry_reminder(self, reminder_id: int, due: float) -> int:
        with self._lock:
            self._conn.execute(
                "UPDATE reminders SET tries = tries + 1, due = ? WHERE id = ?",
                (due, reminder_id))
            self._conn.commit()
            return int(self._conn.execute(
                "SELECT tries FROM reminders WHERE id = ?", (reminder_id,)).fetchone()[0])

    def last_llm_call_id(self) -> int:
        with self._lock:
            return int(self._conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0])

    def log_task(self, *, ts: str, message_id: int | None, via: str | None, ms: float,
                 after_call: int, questions: int, ok: bool) -> None:
        with self._lock:
            calls = self._conn.execute(
                "SELECT COUNT(*) FROM llm_calls WHERE id > ? AND is_user_turn = 1",
                (after_call,)).fetchone()[0]
            self._conn.execute(
                "INSERT INTO tasks (ts, message_id, via, ms, model_calls, questions, ok) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, message_id, via, ms, calls, questions, int(ok)))
            self._conn.commit()

    def task_log(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.*, m.text AS request FROM tasks t LEFT JOIN messages m "
                "ON m.id = t.message_id ORDER BY t.id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM state WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    # -- GAP-1/GAP-2/GAP-6: errands, per-step cost, pending questions --------
    def llm_usage_for_purpose(self, purpose: str) -> dict:
        """Measured cost/token usage recorded in `llm_calls` for one purpose tag."""
        with self._lock:
            row = self._conn.execute(
                """SELECT COUNT(*) AS calls,
                          COALESCE(SUM(tokens_in), 0) AS tokens_in,
                          COALESCE(SUM(tokens_out), 0) AS tokens_out,
                          COALESCE(SUM(cost_usd), 0.0) AS shadow_cost_usd,
                          MAX(model) AS model
                   FROM llm_calls
                   WHERE purpose = ?""",
                (purpose,),
            ).fetchone()
        return {
            "calls": int(row["calls"]),
            "tokens_in": int(row["tokens_in"]),
            "tokens_out": int(row["tokens_out"]),
            "shadow_cost_usd": float(row["shadow_cost_usd"]),
            "model": row["model"],
        }

    def search_document_paths(self, terms: Iterable[str], *,
                              cloud_bound: bool = False,
                              limit: int = 50) -> list[dict]:
        """Metadata/path search over `documents` (GAP-2/GAP-5 seam).

        When `cloud_bound=True`, rows flagged `never_send=1` are excluded by
        SQL so privacy-fenced files never reach cloud callers (§10.7).
        """
        cleaned = _search_terms(" ".join(terms))
        where_parts = ["status != 'missing'"]
        params: list = []
        if cloud_bound:
            where_parts.append("never_send = 0")
        if cleaned:
            patterns = _like_patterns(cleaned)
            where_parts.append(
                "(" + " OR ".join(["LOWER(path) LIKE ? ESCAPE '\\'"] * len(patterns)) + ")"
            )
            params.extend(patterns)
        params.append(max(1, int(limit)))
        sql = (
            "SELECT id, path, root, sha256, size, mtime, mime, ext, never_send, status "
            f"FROM documents WHERE {' AND '.join(where_parts)} "
            "ORDER BY mtime DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def confirm_fact(self, fact_id: int, *,
                     evidence_note: str | None = None) -> bool:
        """Promote an active `inferred` fact to `source='stated'` (GAP-6 / I5).

        Only authenticated owner confirmation paths may call this. Existing
        provenance `evidence` is preserved and annotated, never erased.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT id, source, evidence, active FROM facts WHERE id = ?",
                (int(fact_id),),
            ).fetchone()
            if row is None or not row["active"]:
                return False
            existing_ev = (row["evidence"] or "").strip()
            if evidence_note:
                merged_ev = (f"{existing_ev} | {evidence_note}"
                             if existing_ev else evidence_note)
            else:
                merged_ev = existing_ev or None
            cur = self._conn.execute(
                "UPDATE facts SET source = 'stated', confidence = 1.0, evidence = ? "
                "WHERE id = ? AND active = 1",
                (merged_ev, int(fact_id)),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def create_errand(self, *, ts: str, instruction: str, root_scope_json: str,
                      max_steps: int, max_seconds: float, max_api_calls: int,
                      plan_json: str = "[]",
                      conversation_id: int | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO errands
                   (ts, updated_ts, instruction, status, root_scope_json,
                    max_steps, max_seconds, max_api_calls, plan_json,
                    conversation_id)
                   VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)""",
                (ts, ts, instruction, root_scope_json, int(max_steps),
                 float(max_seconds), int(max_api_calls), plan_json,
                 conversation_id),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_errand(self, errand_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM errands WHERE id = ?", (int(errand_id),)
            ).fetchone()
        return dict(row) if row else None

    def list_errands(self, status: str | Sequence[str] | None = None,
                     limit: int = 50) -> list[dict]:
        query = "SELECT * FROM errands"
        params: list = []
        if isinstance(status, str):
            query += " WHERE status = ?"
            params.append(status)
        elif status:
            placeholders = ", ".join("?" * len(status))
            query += f" WHERE status IN ({placeholders})"
            params.extend(status)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def update_errand(self, errand_id: int, **fields) -> bool:
        allowed = {
            "updated_ts", "status", "steps_done", "api_calls_used",
            "tokens_in", "tokens_out", "shadow_cost_usd", "active_elapsed_s",
            "plan_json", "report_json", "error", "cancelled_by",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return False
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE errands SET {assignments} WHERE id = ?",
                (*updates.values(), int(errand_id)),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def add_errand_step(self, *, errand_id: int, step_no: int, ts: str,
                        skill: str, args_json: str = "{}",
                        status: str = "running") -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO errand_steps
                   (errand_id, step_no, ts, skill, status, args_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (int(errand_id), int(step_no), ts, skill, status, args_json),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def finish_errand_step(self, step_id: int, *, finished_ts: str,
                           status: str,
                           result_summary_json: str | None = None,
                           model: str | None = None,
                           api_calls: int = 0,
                           tokens_in: int = 0,
                           tokens_out: int = 0,
                           shadow_cost_usd: float = 0.0,
                           duration_ms: float = 0.0,
                           untrusted_bytes: int = 0,
                           error: str | None = None) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """UPDATE errand_steps
                   SET finished_ts = ?, status = ?, result_summary_json = ?,
                       model = ?, api_calls = ?, tokens_in = ?, tokens_out = ?,
                       shadow_cost_usd = ?, duration_ms = ?,
                       untrusted_bytes = ?, error = ?
                   WHERE id = ?""",
                (finished_ts, status, result_summary_json, model,
                 int(api_calls), int(tokens_in), int(tokens_out),
                 float(shadow_cost_usd), float(duration_ms),
                 int(untrusted_bytes), error, int(step_id)),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def list_errand_steps(self, errand_id: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM errand_steps WHERE errand_id = ? ORDER BY step_no, id",
                (int(errand_id),),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_pending_question(self, *, errand_id: int, ts: str,
                                question: str, kind: str = "clarify",
                                options_json: str = "[]",
                                candidate_fact_ids_json: str = "[]",
                                evidence_ref: str | None = None,
                                attribute: str | None = None) -> int:
        if not str(question or "").strip():
            raise ValueError("pending question text must be non-empty")
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO pending_questions
                   (errand_id, ts, kind, question, options_json,
                    candidate_fact_ids_json, evidence_ref, attribute, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
                (int(errand_id), ts, kind, question.strip(), options_json,
                 candidate_fact_ids_json, evidence_ref,
                 (str(attribute).strip() or None) if attribute is not None else None),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_pending_question(self, question_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_questions WHERE id = ?",
                (int(question_id),),
            ).fetchone()
        return dict(row) if row else None

    def list_pending_questions(self, *, errand_id: int | None = None,
                               status: str | None = None,
                               limit: int = 50) -> list[dict]:
        query = "SELECT * FROM pending_questions WHERE 1=1"
        params: list = []
        if errand_id is not None:
            query += " AND errand_id = ?"
            params.append(int(errand_id))
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY id ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def resolve_pending_question(self, question_id: int, *, status: str,
                                 answer_text: str | None,
                                 resolved_ts: str,
                                 resolved_by_uid: int | None = None,
                                 resolved_by_msg_id: int | None = None) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """UPDATE pending_questions
                   SET status = ?, answer_text = ?, resolved_ts = ?,
                       resolved_by_uid = ?, resolved_by_msg_id = ?
                   WHERE id = ? AND status = 'pending'""",
                (status, answer_text, resolved_ts, resolved_by_uid,
                 resolved_by_msg_id, int(question_id)),
            )
            self._conn.commit()
            return cur.rowcount == 1
