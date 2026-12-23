# RPT-E — Cloudflare Worker for the alive layer (built locally, not deployed)

**Status:** complete locally; ready for combined review; **not deployed**
(no account, billing, Meta registration or real message touched).
**Branch:** `arena/627d0510-elaria` (from `main` e6385ab, PR #245).

## What was built

The always-on WhatsApp service as a Cloudflare **Python Worker**, reusing
the shipped single-host policy verbatim. Following
`RPT-E-whatsapp-cloud-durability-20261222.md`, everything that could not
run on Workers (SQLite spool, `threading`, rclone, urllib) got an async
twin; everything that is pure policy did not change.

| File | Role |
|---|---|
| `src/alive/cf_store.py` | Async D1 store. `accept_batch()` commits one inbound message — dedup mark + fingerprint, caps counters, sliding/service windows, draft ledger, never-list hits, envelope row, reply reservation — in **one D1 `batch()`** (one SQLite transaction). Also: fenced outbox claims, spend ledgers, fired log, pending-object log, purge, cron lease. |
| `src/alive/cf_r2.py` | Async R2 backend: put-once envelopes (`inbox/`, `unsupported/`), mutable objects (`commitments/`, `reminder_log/`, `heartbeat/`, `receipts/`) refused for the host, lexicographic listing; plus `InMemoryR2Bucket` test double with failure injection. |
| `src/alive/cf_transport.py` | Async Meta Cloud API transport with error-mapping parity to `transport.py` (shared code constants now live in `config.py`). Spend is executed against D1 **before** any HTTP call, atomically per attempt key — replay-safe. |
| `src/alive/cf_outbox.py` | Fenced reply delivery: claim→send→terminal, backoff 30/120/600/3600, stale claims → `unknown` (never resent), window/cap/blocked → `dead`. |
| `src/alive/cf_reminders.py` | Reminder tick twin: verifies the laptop's signed mirror from R2, write-ahead `fired` + pending log before sending, stuck-mirror one-shot notice, grace → `missed`. |
| `src/alive/cf_worker.py` | Platform-agnostic core: webhook gatekeeping (size→HMAC→heal→parse, same order as host), duplicate replay/fingerprint handling, finish-committed path, scheduled steps (staged pushes → outbox flush → reminders → heartbeat → purge), env config. |
| `src/alive/cloudflare/entry.py` | `workers` SDK adapter (`fetch`/`scheduled` → core), guarded import for CPython tests. |
| `src/alive/cloudflare/wrangler.jsonc` | D1 + R2 bindings, 1-minute cron, non-secret caps, templates OFF. Placeholder `database_id` — owner replaces after `wrangler d1 create`. |
| `src/alive/cloudflare/migrations/0001_alive.sql` | Schema, generated from `cf_store.SCHEMA_SQL` (a test keeps them byte-identical). |
| `src/alive/cloudflare/README.md` | Owner deploy runbook. |

Shared-policy changes were kept backward-compatible and minimal:
`webhook.py` split into `_decide_message()` (transaction only, returns a
structured commit) + `_build_envelope()` (in-memory build/sign) while the
host path keeps its exact behaviour and bytes; Meta error-code constants
moved to `config.py` as the single source; `journal.py` tolerates
non-functional Workers threading; `AliveStore` became a type-checking-only
import in `webhook.py`. **One policy decision, two runtimes** — this is
what guarantees the quiet S-0 behaviour is identical on Cloudflare and
on the laptop host.

Authority rule kept: owner instructions arrive as `awaiting_approval` on
the laptop; stranger proposals stay `held`; the Worker itself has no
acting surface (a test scans the CF sources for any SMS/phone-link send
path — there is none, and the SMS approval flow remains entirely
separate).

## Durability argument (by boundary)

- **Before the batch:** nothing persisted, nothing sent → Meta retries.
- **Batch fails:** full rollback (dedup, counters, envelope, reply) →
  503. Proved by injecting failures at statements 0/2/5.
- **Batch commits, response lost:** Meta retries → fingerprint match →
  replay finishes push+reply exactly once. Proved.
- **Crash after commit, before push/send:** cron sweep finishes from
  D1+R2 alone. Proved with a real subprocess that `os._exit`s between
  commit and push; the parent sweep pushes the envelope and sends the
  reply once.
- **Crash mid-send:** claim lease expiry → the row becomes `unknown`,
  never resent (a request may have left). Proved.
- **Reminder crash mid-send:** write-ahead `fired` stays `pending` →
  next tick `unknown`, never resent. Proved.
- **Duplicates, incl. concurrent:** 8 threads racing the same wamid on a
  shared file DB → one envelope (in R2 *and* D1), one send, one seq.
  Distinct messages get distinct pre-allocated sequences. Proved.
- **Caps:** owner day cap + once-daily notice, sender day cap, service
  reply daily cap → reply `dead` while envelope kept, templates OFF by
  default (3/day, 30/month ceilings; service 100/day, 900/month inside
  the 1,000/month free boundary). Proved.
- **Purge:** pushed bodies blanked after 72 h; an envelope whose R2 put
  keeps failing is **never** blanked (D1 is its only copy). Proved.

## Tests

`tests/test_e_cloudflare_worker.py` — **34 passed**. Runs the real
policy + real modules against binding-shaped SQLite/R2 doubles, covers
Hub verification/signature/size gates, owner end-to-end into the laptop
review flow (`alive_sync.ingest` → `enqueue_external` → awaiting
approval; proposals held; unsupported media never fetched), status
receipts + sticky platform block, reminders (fire/already-sent knock,
daily cap, crash-unknown, stale-mirror notice), heartbeat + cron lease,
config/env refusals, Meta error-mapping parity with the single host,
import-graph hygiene (no `alive.store/transport/outbox/sync/serve`,
no SMS modules), and the migration/schema equality guard.

Combined run (this file + the existing suites: cloud, transport, alive
layer, sync, e2e, D1 inbox, storage contract, emulator, phone-link,
drafts): **372 passed, 1 skipped** (7.1 s). The one skip is the
pre-existing workerd-emulator gate. Nothing was removed and no test was
changed to pass: the two fixes needed during bring-up were a real bug
(cron lease never released between ticks — a later tick was locked out
for the whole TTL; fixed with release-on-finish + expiry as the crash
bound) and a lazy-import word in a docstring that tripped the existing
no-`subprocess` guard (the import graph test proves the guard's intent).

## Not verified (honest list)

- **workerd/Pyodide execution**: the sandbox cannot fetch the Pyodide
  snapshot (`pyodide-capnp-bin.edgeworker.net` TLS failure — see
  `RPT-E-d1-workers-emulator-20261215.md`). CPython-local tests are the
  verification available here; first deploy is the smoke test.
- **Real D1/R2 semantics** under the Workers runtime (batch atomicity is
  documented behaviour; RPC shapes follow the `workers-runtime-sdk`
  1.9.7 `prepare/bind/run/batch` + R2 `head/get/put/list` surface read
  during design).
- **Meta delivery/billing**: error mapping is parity-tested against the
  single host; live behaviour (windows, pricing presentation, webhook
  subscriptions) is owner-gated.
- **Packaging handoff** (below): local-package bundling into the Worker
  cannot complete until Z wires the root project (checked in-sandbox:
  hatchling parent-package tricks fail; see `cloudflare/pyproject.toml`).

## Review follow-up (same day, PR #247)

Independent review reproduced three issues; all fixed locally:

1. **Sequence invariant** (`test_concurrent_duplicates_eight_threads`):
   sequence numbers are pre-allocated per attempt before the acceptance
   batch (envelope bytes contain the seq), so losing duplicates waste
   numbers — gaps legitimate, reuse not. The test now asserts exactly one
   stored envelope whose seq matches the seq in its R2 object name,
   instead of `seq == 1`. All duplicate/no-double-send assertions kept.
2. **R2 put-once race**: `R2SyncBackend.put_once` no longer falls back to an
   unconditional put. It uses the supported atomic conditional create
   `put(key, data, {"onlyIf": {"etagDoesNotMatch": "*"}})` (refused
   precondition resolves null; verified against current R2 docs), and
   fails closed with `R2ConditionalPutUnsupported` if the binding rejects
   the options argument. `InMemoryR2Bucket` now evaluates real `onlyIf`
   preconditions (etagMatches/etagDoesNotMatch/uploadedBefore/
   uploadedAfter, incl. missing-key semantics). New tests: concurrent
   conditional create admits exactly one winner; options-rejecting
   binding writes nothing and never sees an unconditional put.
3. **Losing-plan side effects**: every pre-seen statement in
   `accept_batch` (counters, month counters, service window, kv,
   draft appends/resets, never-list hits) is now gated
   `INSERT ... SELECT ... WHERE NOT EXISTS seen` — closing the upsert
   INSERT path that a `DO UPDATE ... WHERE` guard misses. Envelope and
   reply inserts additionally require the durable seen fingerprint to
   equal the plan's fingerprint, so a conflicting duplicate cannot write
   even when the winner stored neither. New tests execute a winner then
   a hostile conflicting plan (sentinel kv/counters/window/drafts/
   envelope/reply) and an identical-fingerprint replay, asserting zero
   loser side effects and exactly-once application respectively.

Updated counts: Worker suite **38 passed**; combined selected run
**376 passed, 1 skipped**. Still CPython doubles only: workerd/Pyodide
FFI, real R2 conditional-put and D1 batch semantics remain unverified,
and merge/deployment remain on hold per the review.

## Handoffs requested (combined review)

1. **Z — packaging**: root `pyproject.toml` to package `src/alive`, and
   `src/alive/cloudflare/pyproject.toml` to depend on it by path so
   `pywrangler` bundles `alive.*`. Also confirm the Worker pyproject
   shape.
2. **Owner/repo — ownership**: `OWNERS.yaml` has no Cloudflare paths;
   please assign `src/alive/cloudflare/**`, `src/alive/cf_*.py`
   (E proposed), and decide who owns `wrangler.jsonc` changes.
3. **L — `.gitignore`**: add `.wrangler/` for local Wrangler/pywrangler
   state. E has not edited that L-owned file in this patch.
4. **Owner — deploy** (only when wished): the 7 steps in
   `src/alive/cloudflare/README.md`. Templates stay OFF; the first
   message should be an owner test on the Meta test number, run
   alongside the single-host service, not instead of it.
