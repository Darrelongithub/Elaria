# Elaria alive layer on Cloudflare — owner runbook

The always-on WhatsApp service: a Python Worker (`entry.py`) that receives
Meta webhook events, applies the same quiet S-0 rules as the single-host
service, and persists everything in Cloudflare D1 + R2. The laptop stays
the authority — instructions from WhatsApp only ever land in the review
flow (`awaiting_approval`); this Worker can never act on them itself, and
the SMS approval flow is entirely separate (this deployment has no SMS
path at all).

**Status: runs in Cloudflare's local runtime; never deployed.** On 2026-12-24 the
bundle ran under `pywrangler dev` (workerd, local D1 and R2, made-up
credentials): the verify handshake, refusal of unsigned posts, an owner and a
stranger message, a repeated message, envelopes reaching R2, and the scheduled
tick with its heartbeat. Real D1/R2, real Meta delivery and concurrency on
Cloudflare are still unproven, and it has had no independent security review.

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
reply is sent (fenced outbox), then the envelope is put to R2. The local tests exercise recovery of unpushed envelopes, pending replies,
and reminder logs. They do not establish exactly-once delivery, complete
crash recovery, or safe production concurrency on Cloudflare.

Retention: content (envelope bodies, draft ledger) is blanked after 72 h;
metadata for 30 days; unpushed envelopes are never purged (the D1 copy
may be the only copy). The laptop prunes its own side after receipts, as
before.

## Packaging

`pywrangler` packs only what sits beside the entry file, so build a folder first:

    python3 src/alive/cloudflare/bundle.py ~/.cache/elaria-cf/build --d1 <database id>

Run `uv sync`, then `pywrangler dev` or `pywrangler deploy`, inside that folder.
The first run needs Cloudflare's Python build: set
`UV_PYTHON_DOWNLOADS=automatic` once.

## Owner deploy steps (when ready)

1. Create the account resources the owner controls:
   `wrangler d1 create elaria-alive` → give the printed `database_id` to
   `bundle.py --d1`, and
   `wrangler r2 bucket create elaria-alive`.
2. Apply the schema once: `wrangler d1 migrations apply elaria-alive --remote`
   (the Worker also runs `CREATE TABLE IF NOT EXISTS` on cold start, so
   this is belt-and-braces).
3. Set secrets (never committed): `wrangler secret put ALIVE_MAC_KEY`,
   `ALIVE_FROM_HASH_SALT`, `ALIVE_OWNER_E164`, `ALIVE_WA_PHONE_NUMBER_ID`,
   `ALIVE_WA_TOKEN`, `ALIVE_WA_APP_SECRET`, `ALIVE_VERIFY_TOKEN`.
   Optional operations secrets: the `ALIVE_MAX_*`/retention values are
   already in `wrangler.jsonc` `vars`.
4. `pywrangler deploy` in the build folder.
5. In the Meta app: subscribe the app to the Worker URL's webhook
   (`/webhook`), set the verify token to `ALIVE_VERIFY_TOKEN`, and point
   the WhatsApp callback at it. Meta requires the callback over HTTPS —
   the Worker's `*.workers.dev`/custom domain URL satisfies this.
6. Laptop side: in `~/.config/assistant/config.toml` set `[whatsapp_line]`
   `enabled = true` and `url` to the Worker's address, then restart `assistd`.
   It collects messages through a signed request (`cf_link.py`), so no R2 key
   or rclone is needed. From WhatsApp only reminders are done straight away;
   everything else waits for a yes at the laptop.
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

**Not proven:** real D1/R2 behaviour under load and Meta delivery/billing. First
deploy should be treated as the smoke test:
one owner test message in, check D1 rows + R2 object + laptop queue,
then enable alongside (not instead of) the single-host service until it
has earned trust.
