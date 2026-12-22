# Elaria alive layer on Cloudflare — owner runbook

The always-on WhatsApp service: a Python Worker (`entry.py`) that receives
Meta webhook events, applies the same quiet S-0 rules as the single-host
service, and persists everything in Cloudflare D1 + R2. The laptop stays
the authority — instructions from WhatsApp only ever land in the review
flow (`awaiting_approval`); this Worker can never act on them itself, and
the SMS approval flow is entirely separate (this deployment has no SMS
path at all).

**Status: built and tested locally; not deployed.** Deploying needs the
owner's Cloudflare account, Meta app/WABA, and billing decisions. Nothing
here requires a later code change to go live — but see the two handoffs
below before running `wrangler deploy`.

## Architecture

| Piece | File | Durable home |
|---|---|---|
| Worker entrypoint (`fetch`/`scheduled`) | `entry.py` | — |
| Webhook policy entry (HMAC, dedup, decision) | `../cf_worker.py` | D1 |
| Shared S-0 policy (`_decide` — same code as single host) | `../webhook.py` | — |
| D1 store (one atomic batch per message) | `../cf_store.py` | D1 |
| R2 backend (envelopes, mirror, logs, heartbeat) | `../cf_r2.py` | R2 |
| Meta Cloud API transport (spend-before-send) | `../cf_transport.py` | D1 counters |
| Reply outbox (fenced claims, backoff) | `../cf_outbox.py` | D1 |
| Reminder tick (write-ahead firing log) | `../cf_reminders.py` | D1 + R2 |
| Schema | `migrations/0001_alive.sql` | D1 |

One inbound message = one D1 `batch()` (dedup + caps + draft ledger +
envelope + reply reservation commit or roll back together), then the
reply is sent (fenced outbox), then the envelope is put to R2. A crash at
any point is finished by the next Cron Trigger tick from D1+R2 state
alone: unpushed envelopes are pushed, pending replies are (re)sent under
a fence or marked `unknown` if their send may have happened, and reminder
firings are recorded before they are sent. Duplicates (Meta retries,
at-least-once delivery) replay safely — a replayed envelope is never
re-staged and a reply is never sent twice (see the module docstrings for
the full argument).

Retention: content (envelope bodies, draft ledger) is blanked after 72 h;
metadata for 30 days; unpushed envelopes are never purged (the D1 copy
may be the only copy). The laptop prunes its own side after receipts, as
before.

## Before deploying — two handoffs (not code changes)

1. **Ownership**: `OWNERS.yaml` has no Cloudflare paths. This patch asks
   agent Z (root `pyproject.toml`/packaging) to own the bundle wiring
   below, and the repo owner to add the paths to `OWNERS.yaml`.
2. **Packaging**: `pywrangler` bundles this project's *dependencies*, not
   the local `alive` package. The root project must package `src/alive`
   (hatch wheel `packages` += `src/alive`) and this directory's
   `pyproject.toml` must depend on it by path (commented suggestion in
   that file). Until then, `pywrangler deploy` from here will not bundle
   `alive.*`. Local CPython tests are unaffected.

## Owner deploy steps (when ready)

1. Create the account resources the owner controls:
   `wrangler d1 create elaria-alive` → put the printed `database_id` into
   `wrangler.jsonc` (replacing the placeholder zero id), and
   `wrangler r2 bucket create elaria-alive`.
2. Apply the schema once: `wrangler d1 migrations apply elaria-alive --remote`
   (the Worker also runs `CREATE TABLE IF NOT EXISTS` on cold start, so
   this is belt-and-braces).
3. Set secrets (never committed): `wrangler secret put ALIVE_MAC_KEY`,
   `ALIVE_FROM_HASH_SALT`, `ALIVE_OWNER_E164`, `ALIVE_WA_PHONE_NUMBER_ID`,
   `ALIVE_WA_TOKEN`, `ALIVE_WA_APP_SECRET`, `ALIVE_VERIFY_TOKEN`.
   Optional operations secrets: the `ALIVE_MAX_*`/retention values are
   already in `wrangler.jsonc` `vars`.
4. `pywrangler deploy` (after handoff 2 lands).
5. In the Meta app: subscribe the app to the Worker URL's webhook
   (`/webhook`), set the verify token to `ALIVE_VERIFY_TOKEN`, and point
   the WhatsApp callback at it. Meta requires the callback over HTTPS —
   the Worker's `*.workers.dev`/custom domain URL satisfies this.
6. Laptop side: point the existing rclone remote at the same R2 bucket
   (S3-compatible endpoint + API token). Prefixes and signed-envelope
   formats are unchanged, so `alive_sync` ingests Worker envelopes
   exactly as it ingested host envelopes; the `heartbeat/` object it
   reads for line status is written by the Worker's cron tick.
7. Billing sanity: templates default **OFF** (`ALIVE_PAID_TEMPLATES_ENABLED`
   is not set, so it stays false). Service replies are capped at 100/day
   and 900/month (Meta only charges service messages beyond 1,000/month
   since 2026-10-01), so the worst case stays free-tier. If reminders'
   paid template sends are ever wanted, flip the one var — the daily cap
   (3) and monthly cap (30) still hold.

## What is proven locally vs not

`tests/test_e_cloudflare_worker.py` (34 tests) runs the real policy and
the real D1/R2 modules against binding-shaped doubles: sequential and
concurrent duplicates (8 threads, one send), batch rollback at several
statements, lost commit responses, hard process death between commit and
push (a child process `os._exit`s; the parent recovers from files alone),
ambiguous sends never repeated, backoff, window expiry, caps, purge,
reminder firing/crash/caps, heartbeat/lease, and the laptop review flow
consuming Cloudflare envelopes (`awaiting_approval`, proposals held).

**Not proven:** workerd/Pyodide execution of the bundle (the sandbox
cannot fetch the Pyodide snapshot — see
`reports/RPT-E-d1-workers-emulator-20261215.md`), real D1/R2 behaviour
under the Workers runtime, Meta delivery/billing behaviour, or the
packaging handoff. First deploy should be treated as the smoke test:
one owner test message in, check D1 rows + R2 object + laptop queue,
then enable alongside (not instead of) the single-host service until it
has earned trust.
