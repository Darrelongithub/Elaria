CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS seen (
         id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, seen_at TEXT NOT NULL
       );
CREATE TABLE IF NOT EXISTS inbox_envelopes (
         message_id TEXT PRIMARY KEY, name TEXT NOT NULL, envelope_b64 TEXT NOT NULL,
         kind TEXT NOT NULL, seq INTEGER NOT NULL, accepted_at TEXT NOT NULL,
         pushed_at TEXT, push_error TEXT
       );
CREATE TABLE IF NOT EXISTS outbox (
         message_id TEXT PRIMARY KEY, recipient TEXT NOT NULL, body TEXT NOT NULL,
         state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
         fence INTEGER NOT NULL DEFAULT 0, lease_until INTEGER NOT NULL DEFAULT 0,
         next_attempt_at TEXT NOT NULL, updated_at TEXT NOT NULL,
         reason TEXT, wamid TEXT
       );
CREATE TABLE IF NOT EXISTS counters (
         day TEXT NOT NULL, tier TEXT NOT NULL, key TEXT NOT NULL,
         n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, tier, key)
       );
CREATE TABLE IF NOT EXISTS month_counters (
         month TEXT NOT NULL, key TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
         PRIMARY KEY (month, key)
       );
CREATE TABLE IF NOT EXISTS service_windows (
         sender_hash TEXT PRIMARY KEY, last_inbound_at TEXT NOT NULL, epoch INTEGER NOT NULL
       );
CREATE TABLE IF NOT EXISTS drafts_ledger (
         id INTEGER PRIMARY KEY, sender_hash TEXT NOT NULL,
         message_id TEXT NOT NULL UNIQUE, turn TEXT NOT NULL, created_at TEXT NOT NULL
       );
CREATE TABLE IF NOT EXISTS draft_resets (
         id INTEGER PRIMARY KEY, sender_hash TEXT NOT NULL,
         message_id TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
       );
CREATE TABLE IF NOT EXISTS never_list_hits (
         id INTEGER PRIMARY KEY, sender_hash TEXT NOT NULL, category TEXT NOT NULL,
         hit_at TEXT NOT NULL, message_id TEXT UNIQUE
       );
CREATE TABLE IF NOT EXISTS delivery_statuses (
         wamid TEXT NOT NULL, status TEXT NOT NULL, ts TEXT NOT NULL,
         billable INTEGER, category TEXT, error_code INTEGER,
         PRIMARY KEY (wamid, status)
       );
CREATE TABLE IF NOT EXISTS fired (
         commitment_id INTEGER NOT NULL, remind_at TEXT NOT NULL, status TEXT NOT NULL,
         wamid TEXT, logged_at TEXT NOT NULL,
         PRIMARY KEY (commitment_id, remind_at)
       );
CREATE TABLE IF NOT EXISTS template_attempts (
         id INTEGER PRIMARY KEY, day TEXT NOT NULL, template TEXT NOT NULL,
         status TEXT NOT NULL, wamid TEXT, attempt_key TEXT UNIQUE
       );
CREATE TABLE IF NOT EXISTS reply_attempts (
         id INTEGER PRIMARY KEY, day TEXT NOT NULL, attempt_key TEXT UNIQUE
       );
CREATE TABLE IF NOT EXISTS pending_objects (
         key TEXT PRIMARY KEY, prefix TEXT NOT NULL, name TEXT, data_b64 TEXT,
         state TEXT NOT NULL, meta TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
       );
CREATE INDEX IF NOT EXISTS cf_outbox_due ON outbox(state, next_attempt_at);
CREATE INDEX IF NOT EXISTS cf_inbox_unpushed ON inbox_envelopes(pushed_at);
CREATE INDEX IF NOT EXISTS cf_seen_at ON seen(seen_at);
CREATE INDEX IF NOT EXISTS cf_drafts_sender ON drafts_ledger(sender_hash, id);
CREATE INDEX IF NOT EXISTS cf_never_sender ON never_list_hits(sender_hash, hit_at);
CREATE INDEX IF NOT EXISTS cf_template_day ON template_attempts(day);
CREATE INDEX IF NOT EXISTS cf_reply_day ON reply_attempts(day);
CREATE INDEX IF NOT EXISTS cf_pending_state ON pending_objects(state, created_at);
