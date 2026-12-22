# RPT-E — WhatsApp Cloud API: durability, privacy, spending (2026-12-22)

**Local build and tests only.** No account, credential, billing setting,
deployment or live Meta/Drive call. The host stays S-0 with no acting authority.

## Fixed
- A process death after the dedup mark but before the write made Meta's retry
  look like a duplicate: the message was lost. Now one commit, after the write.
- Replies had no durable queue. Now an outbox (`outbox.py`, `worker.py`).
- The laptop de-duplicated by file name only, so one message could queue twice.
  Now by signed message id, including a crash between queue and ledger.
- Unread expired items and proposals vanished after one drain. Now held.
- Unconfigured `verify_token` matched a NUL byte; non-ASCII token/signature
  raised; request body was read before any size limit.
- Unauthenticated POSTs triggered sync-folder pushes.
- Nothing was purged; spool files and journal were not created owner-only.

## Review correction (PR #233, after `b19ccd7`)
Quota, sequence, draft and never-list writes committed before acceptance, so a
crash spent them; at the owner cap the retry was refused and the receipt lost.
Concurrent copies of one message could each spend quota.
- Each message is now one SQLite write transaction. Network reads happen before
  it; envelope push and reply after it.
- The envelope is fsync'd as `.staged`, renamed only once committed; the next
  request or worker tick publishes or deletes leftovers. A failed commit is 503.
- Tests: crash at the cap boundary (before acceptance and before commit), crash
  after spool write, crash after commit, stranger path, failed commit, eight
  concurrent copies (shared and separate connections). Process death is
  simulated in-process; no power-loss test.

## Cloudflare: not delivered
This PR does **not** provide the selected always-on Cloudflare/serverless
deployment. `alive.serve` needs a persistent disk and `rclone`; D1 is unwired.
Proposed path, untested and awaiting agreement:
1. A Durable Object holds the state: its transactional single-writer SQLite maps
   onto `AliveStore.transaction()`. D1 has batches but no interactive
   transaction, so it would need the quota rules rewritten as conditional SQL.
2. A Python Worker entry point for `/webhook`; a DO alarm or Cron Trigger for
   `worker.run_once`. Python support for both must be verified first.
3. Replace the file spool with a table, and `rclone` with an authenticated pull
   by the laptop or a Drive API client (needs an owner decision and credential).
The 2026-12-15 serverless assessment favoured Cloud Run + Firestore instead.
No account, deployment or spending without the owner.

## Behaviour changes
- Paid templates default **off** (`paid_templates_enabled`).
- Free-form replies capped 100/day, 900/month. Over cap: the message is still
  queued, no reply is sent.

## Superseded
`RPT-E-whatsapp-runbook-*` says in-window replies cost nothing. Meta's pricing
page (read 2026-12-22, page dated 2026-12-15) says service messages are charged
beyond 1,000 delivered per number per month since 2026-10-01:
https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing/
The template estimate in code (52 KES-cents) was **not** re-verified.

## Owner still to configure
1. Meta business portfolio, app, WABA, dedicated number; webhook on `messages`.
2. Values in the host `alive.toml` (0600): `owner_e164`, `wa_phone_number_id`,
   `wa_token`, `wa_app_secret`, `verify_token`, `mac_key`, `from_hash_salt`.
3. Hosting: agree the Cloudflare path above. Only for a fallback, a
   persistent-disk HTTPS host running `alive.serve` with auto-restart.
4. A sync folder and `rclone` remotes on host and laptop. The host entry point
   hard-codes remote `elaria-sync`, folder `elaria-sync`.
5. Laptop `~/.config/elaria/alive-laptop.toml` (0600) and a way to run `sync`.
6. Billing: only if wanted. Paid templates need a payment method, template
   approval (Utility), the current Kenya rate checked, then the switch.
7. Privacy policy URL and app Live mode in Meta.

## Not done / not verified
- Reminders will not fire from the CLI: the assistant stores no structured
  reminder times (`remind_hints` is empty).
- Daemon startup wiring and spoken review of held proposals (cluster U).
- Approving an `alive_inbox` job (`assist queue approve`) records approval only;
  the existing queue does not execute it.
- Serverless/D1: not wired. Issue #217 is resolved in substance but still shows
  open: the cause was overlapping retried fixture requests, and the owner
  reported 8 passed at `28e7a5a` (PR #213, 2026-12-15). The emulator could not
  be re-run here (Pyodide download blocked). D1 still lacks a fenced worker
  lease and is no substitute for the SQLite host.
- `RcloneSyncBackend` delete/list against a real remote is untested.
- Replies and templates are not reconciled against delivery receipts: an
  `unknown` reply stays unknown. A reminder that fails is not retried.
- Public card and T1 allowlist export have no CLI command.
