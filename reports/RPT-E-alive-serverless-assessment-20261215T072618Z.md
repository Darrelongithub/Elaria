# RPT-E — WhatsApp alive layer: free-serverless deployment assessment

**Agent E · 2026-12-15 · branch `arena/d33fb0d2-elaria`**
**Status: ASSESSMENT ONLY.** No account was created, no platform was provisioned, no credentials were minted, no paid resource was enabled, no live Meta/WhatsApp call was made, no deployment was performed, and no production state changed. `origin/main` was synced before this report; `HEAD` and `origin/main` are both `da63735`, and the worktree was clean at the start of the assessment.

Evidence labels used below:

- `[OBS]` — read in this checkout on 2026-12-15.
- `[DOC]` — primary vendor documentation or rate card fetched on 2026-12-15; URLs are in §11.
- `[UNKNOWN]` — not verified in this sandbox or dependent on the owner's account/region/provisioning-day checks; **must not be treated as a guarantee**.
- `[TESTED]` — not used for live infrastructure; existing pytest suites were not run because `pytest` is not installed in this sandbox. The implementation test plan in §10 is proposed work, not a claim that it has run.

---

## 0. One-paragraph verdict

**Recommend a Python-container, scale-to-zero Google Cloud Run design** with Firestore for transactional state, Cloud Storage for the signed-envelope sync folder, Cloud Tasks for a durable outbox, Cloud Scheduler for the periodic worker, Secret Manager for secrets, and structured Cloud Logging for diagnostics. This keeps native CPython, real HTTPS, scale-to-zero, and a credible free-tier path while replacing—not pretending to preserve—the current SQLite/WAL file, fsync'd local spool, `rclone` subprocess, and process-local journal. Cloudflare Workers/D1 **can run Python and has Python D1 bindings in 2026, but it is not drop-in compatible** with this implementation: the current code assumes a persistent shared filesystem, functional `threading`, `sqlite3` DB-API, WAL, `os.fsync`, and an `rclone` executable. The lowest-rewrite alternative is an Oracle Always Free VM, but that is a VPS, not the owner's preferred free-serverless shape, and Oracle may reclaim idle instances. Any live build remains behind the existing manager/owner gates.

---

## 1. Non-negotiable gates and boundary preserved

This assessment does **not** reopen or relax any binding decision. The deployment must preserve:

1. **WhatsApp Cloud API + S-0 only.** Owner effectively settled WhatsApp Cloud API with S-0. There is no LLM, no S-1 chatty mode, no general-purpose assistant on WhatsApp, no model client in `src/alive`, and no free-form cold send. Outside the 24-hour customer service window, only a pre-approved `UTILITY` template from the registered pack may be attempted; `OutsideServiceWindow` remains a hard transport gate. `[OBS]` `reports/DISPATCH-ALIVE.md`, `src/alive/config.py`, `src/alive/transport.py`, `src/alive/concierge.py`, `src/alive/templates.py`; `[DOC]` Meta service-message and pricing docs [S22][S23].
2. **Stranger free/busy = L1 day-level maximum.** No L2 slots for T2 and no L3/content disclosure. `[OBS]` `reports/DISPATCH-ALIVE.md`, `src/alive/concierge.py`.
3. **Reminder fast-lane OFF and content-free secret reminders OFF.** `AliveConfig.__post_init__` refuses `fast_lane=True` and `s1_chatty_mode=True`; `content_free_secret_reminders` defaults `False`. `[OBS]` `src/alive/config.py`, `src/alive/reminders.py`.
4. **Laptop knock = short “already sent” form.** `[OBS]` `reports/DISPATCH-ALIVE.md`, `src/alive/templates.py`.
5. **Existing approval gates remain intact.** Owner instructions become signed `instruction` envelopes and, on laptop ingest, replay through `cloud_queue.enqueue_external` → `awaiting_approval` → the owner's spoken yes. Stranger turns/proposals have no path to that queue; forged/expired envelopes are quarantined/surfaced, never executed. `[OBS]` `src/assistant/alive_sync.py`, `tests/test_e_alive_sync.py`.
6. **Host has no authority.** It may verify, tier, queue, acknowledge, remind from a signed mirror, count, and heartbeat. It must not act, send as the owner, spend autonomously, change laptop state, interpret owner instructions, bind commitments, disclose owner data, use voice/voiceprint/assistant DB, or pretend to be full Elaria. `[OBS]` `reports/OWNER-RULING-INTERNET-20261125.md`, `reports/RPT-E-alive-layer-20261125T122137Z.md`, `src/alive/README.md`.
7. **No workarounds.** `PLATFORM_BLOCKED`, rate limits, rejected templates, rejected numbers, or account restrictions are terminal, journaled outcomes for the owner—not reasons for proxies, alternate numbers, or bypasses. `[OBS]` `reports/OWNER-RULING-INTERNET-20261125.md`, `src/alive/transport.py`.
8. **Owner-only real-world steps.** Meta app/business portfolio/WABA/SIM registration, template submission, billing setup, secret custody, and first live test remain owner steps. The older runbook explicitly says the owner must not give an agent passwords, codes, app secrets, or tokens. `[OBS]` `reports/RPT-E-whatsapp-runbook-20261126.md`.

The platform recommendation is therefore **enable-ready only**, not authorization to create a billing account, attach a payment method, deploy, or send a paid template.

---

## 2. What the current implementation actually requires

| Current path | Observed behaviour | Consequence for serverless |
|---|---|---|
| `src/alive/serve.py` | WSGI development runner on `127.0.0.1:8787`; accepts `/webhook` and `/`; writes one startup heartbeat only; docstring says production needs a free serverless route plus cron/timer. `[OBS]` | It is not a deployed HTTPS endpoint and has no recurring scheduler. |
| `src/alive/webhook.py` | `handle_request` checks body size, verifies `X-Hub-Signature-256` over **raw bytes**, parses WABA payloads, dedupes by `wamid`, calls `_spool_write` (local `state_dir/spool`, `fsync`, rename, directory `fsync`), records an SQLite inbox row, best-effort `backend.put`, then returns 200; durable-write failure rolls back `seen` and returns 503. `push_backlog` scans local `*.json` spool files and `.pushed` markers on every POST. `[OBS]` | Local spool files and markers are not shared across independent instances and are lost on ephemeral disks. A multi-replica deployment can silently lose the I1 “never ACK what we did not keep” guarantee. |
| `src/alive/store.py` | One `sqlite3` file at `state_dir/alive.sqlite3`, WAL, mode 0600, one process-local `threading.Lock`, one persistent connection; `template_attempts`, `seen`, `fired`, `counters`, `month_counters`, `drafts`, `kv`, `inbox`, `service_windows`, `delivery_statuses`; `reserve_template` uses `BEGIN IMMEDIATE`. `[OBS]` | WAL requires all processes using a DB to be on the same host and not on a network filesystem [S39]. Multiple serverless replicas, resets, or ephemeral `/tmp` break dedup, caps, write-ahead `fired`, service windows, and delivery-status reconciliation. |
| `src/alive/sync.py` | `FixtureSyncBackend` (local directory) and `RcloneSyncBackend` using `subprocess.run` with pinned rclone verbs (`version`, `lsjson`, `lsjson --hash`, `copyto`, `cat`, laptop-only `deletefile`), pinned rclone version `1.75.2`, and a `~/.alive-spool` temp file before `copyto`. Host never deletes from Drive. `[OBS]` | A managed serverless container cannot be assumed to contain the `rclone` binary, its config, or a persistent home directory. Host-side sync must become an SDK/API backend; laptop-side rclone compatibility with a GCS remote is `[UNKNOWN]` until tested. |
| `src/alive/journal.py` | Append-only JSONL at `state_dir/alive-journal.jsonl` guarded by a process-local lock; falls back to stderr on `OSError`. `[OBS]` | Not durable across instances and not queryable as a shared audit log. |
| `src/alive/reminders.py` | `tick` is designed to be called every minute; it reads a verified mirror, stops on `platform_blocked`, `clock_suspect`, unavailable mirror, stale mirror, late grace, daily cap, or content-free suppression; write-ahead `pending` rows become `unknown` after a crash and are never re-sent. `[OBS]` | Needs a scheduled, authenticated, single-logical-writer job plus distributed transactions/leases. A naive cron on each replica could double-send. |
| `src/alive/heartbeat.py` | Writes signed mutable `heartbeat/alive.json` via `backend.put`, with `platform_blocked`, `clock_suspect`, counters, and no content. `[OBS]` | Needs a scheduled 15-minute writer; if it stops, heartbeat age remains the laptop's only liveness truth—no “presumed alive”. |
| `src/alive/transport.py` | Only module allowed to open HTTP; allowlists `graph.facebook.com`, refuses redirects, enforces 24-hour window for free-form replies, owner-only utility templates, registered template specs, and atomic daily template-attempt reservation before HTTP; ambiguous outcomes consume the cap; `PlatformBlocked` is sticky/terminal. `[OBS]` | Keep these invariants; move the underlying store/counter to a transactional shared database. Do not add another egress host or retry through another number. |
| `src/alive/mirror.py` | `load_mirror` calls `backend.list(commitments_prefix)` every tick, sorts hash-named files, reads newest, verifies MAC/name hash/version; forged or unavailable mirror = absent; `busy_days` exposes day counts only. `[OBS]` | Per-minute object listing is a poor fit for the 5,000 Class A operations/month free allowance; `storage.objects.list` is Class A [S9]. Cache the verified mirror pointer/metadata in Firestore. |
| `pyproject.toml` | Hatch wheel packages only `src/assistant`; `src/alive` is not in the wheel. `[OBS]` | The runbook's deployment prerequisite still stands: include `src/alive` in the host deployment. Changing packaging is a Z-owned handoff, not an E edit. |
| Template/runbook drift | `reports/RPT-E-whatsapp-runbook-20261126.md` lists concise names (`reminder_v1`, `meeting_reminder_v1`, `deadline_reminder_v1`, `commitment_due_v1`, `already_sent_knock_v1`, `mirror_stale_v1`) and says code fires `reminder_v1`; `src/alive/templates.py` canonical names are `elaria_meeting_v1`, `elaria_deadline_v1`, `elaria_commitment_due_v1`, `elaria_already_sent_knock_v1`, `mirror_stale_v1`, with concise names mapped by `LEGACY_TEMPLATE_ALIASES`; `config.REMINDER_TEMPLATE = "elaria_commitment_due_v1"`. `[OBS]` | Before Meta submission, reconcile the exact approved template names with code. This assessment does not edit either side. |
| Graph API version drift | Code pins `GRAPH_API_VERSION = "v24.0"`; the 2026-11-26 runbook says to confirm `v24.0` support; Meta's current service-message doc example uses `/v27.0/`. `[OBS]` `[DOC]` [S22] | `v24.0` support on the owner's app/WABA is `[UNKNOWN]`. Verify at provisioning; do not infer support from an example. |
| Cost constants | `EST_TEMPLATE_COST_USD = 0.0040`, `EST_TEMPLATE_COST_KES_CENTS = 52`; `send_service_reply` logs `cost_kes_cents_est = 0`; monthly service-message cap is incremented on stranger turns but not owner acks. `[OBS]` | `$0.0040` is currently correct for Kenya/Rest of Africa utility and service, but service replies are no longer universally free. The code's owner-ack cost and monthly cap need a cost-guard redesign. See §4. |

---

## 3. Recommended platform and verified capabilities / limits

### 3.1 Target architecture

Deploy **two Cloud Run services from one pinned Python container image**:

1. **Public `alive-web`**: unauthenticated at the Cloud Run IAM layer only because Meta cannot present a Google OIDC token; protected at the application layer by raw-body HMAC, `hub.verify_token`, phone-number ID checks, size cap, and WABA object checks. Routes: `GET /webhook` and `POST /webhook` only.
2. **Private `alive-worker`**: `--no-allow-unauthenticated`; accepts only Google-signed OIDC calls from Cloud Scheduler and Cloud Tasks service accounts with `roles/run.invoker` [S19]. Routes: `/tasks/outbox`, `/tasks/tick`, `/tasks/status` (or equivalent). No public inbound path to Firestore/GCS administration.

Shared managed state:

- **Firestore** — authoritative distributed state: `seen`, `outbox`, inbox index, sequence counter, template attempts, `fired`, counters/month counters, never-list hits, concierge drafts, kv, service windows, delivery statuses, scheduler lease, heartbeat metadata. Firestore transactions are serializable and ACID [S8]; free quota is 1 GiB storage, 50,000 document reads/day, 20,000 writes/day, 20,000 deletes/day, 10 GiB/month outbound [S6][S7]. TTL deletes are **not** free [S7]; use a scheduled/manual cleanup or accept that TTL is `[UNKNOWN]` cost-wise.
- **Cloud Storage** — private bucket with the existing immutable envelope prefixes (`inbox/`, `commitments/`, `receipts/`, `reminder_log/`, `heartbeat/`); strong read-after-write/list consistency [S10]; `ifGenerationMatch=0` for immutable object creation and generation checks for mutable heartbeat overwrite [S11]. GCS free tier is 5 GB-months Standard storage, 5,000 Class A operations, 50,000 Class B operations, and 100 GB North-America outbound data transfer per month in `us-west1`, `us-central1`, `us-east1` only [S6][S9].
- **Cloud Tasks** — durable outbox queue for envelope delivery, reminder-log writes, and reconciliation. At-least-once delivery, explicit task-name deduplication, and 2xx acknowledgement semantics [S13]; task-name dedup lasts up to 24 hours after deletion, maximum task retention 31 days, HTTP target default 10-minute/max 30-minute dispatch deadline [S14]. Free tier is 1,000,000 billable operations/month per billing account [S12]. Cloud Tasks dedup is **not** a substitute for the 7-day application-level dedup.
- **Cloud Scheduler** — one 1-minute cron job calling `/tasks/tick`; inside the worker, conditional heartbeat every 15 minutes and outbox reconciliation. Cron supports minute granularity [S16]. Pricing is per job, not per execution; 3 jobs/month free per billing account, and paused jobs still count [S15]. One combined job avoids consuming all three slots and leaves headroom for other projects.
- **Secret Manager** — one bundled JSON secret per service or five discrete secrets, pinned to a version for Cloud Run environment variables. Free tier: 6 active secret versions and 10,000 access operations/month per billing account [S17]; Cloud Run can expose secrets as env vars or mounted files, and env vars resolve at instance startup [S18].
- **Cloud Logging** — structured, redacted diagnostic logs; free allotment 50 GiB/project/month for non-vended logging storage [S20]. Critical audit events (attempts, caps, `platform_blocked`, heartbeat state) belong in Firestore/GCS as data, not only in best-effort logs.
- **Outbound Meta egress** — keep `EGRESS_ALLOWLIST = ("graph.facebook.com",)` and the no-redirect HTTP client. Cloud Run terminates public TLS and proxies HTTP to the container [S2]; the default HTTPS `run.app` endpoint or a custom domain mapping is internet-reachable unless ingress is restricted [S42].

Cloud Run supports source deployments with Python 3.11–3.15 runtimes [S40], but a **container** is preferred here because it makes the Python version, `src/alive` inclusion, GCP client libraries, and absence of `rclone` explicit. Containers must listen on `0.0.0.0:$PORT`; Cloud Run scales to zero by default, supports concurrency 1 for non-thread-safe code, and has a 5-minute default/60-minute maximum request timeout [S2][S3][S4][S5]. Set `concurrency=1`, `min-instances=0`, `max-instances` small, and request timeout ~30–60 s for webhook/tasks; never rely on background threads after a response.

### 3.2 Verified free-tier limits relevant to this workload

| Service | Verified limit / capability `[DOC]` | Design consequence |
|---|---|---|
| Cloud Run request-based billing | 2 million requests/month; 180,000 vCPU-seconds/month; 360,000 GiB-seconds/month; 1 GB North-America outbound data/month in Free Tier. Limits aggregate per billing account and reset monthly [S1][S6]. | A 1-minute tick is ~43,200 requests/month. At an illustrative 0.2 s active CPU and 256 MiB per tick, ~8,640 vCPU-s and ~2,211 GiB-s/month—well under the free tier **if measured**, but cold starts and webhook volume must be measured before enablement. |
| Cloud Run runtime | Python 3.11–3.15 source runtimes; custom containers supported; `0.0.0.0:$PORT`; TLS terminated by Cloud Run; scale-to-zero; concurrency configurable [S2][S3][S5][S40]. | Reuse deterministic Python logic; do not deploy the WSGI dev runner as-is. |
| Firestore | 1 GiB storage; 50,000 reads/day; 20,000 writes/day; 20,000 deletes/day; 10 GiB/month outbound; serializable transactions [S6][S7][S8]. | Use one Firestore transaction for `seen + seq + outbox + counters`; never use a process-local lock. |
| Cloud Storage | 5 GB-months, 5,000 Class A, 50,000 Class B, 100 GB North-America outbound per month; free only in `us-west1`, `us-central1`, `us-east1`; `storage.objects.list` and `insert` are Class A [S6][S9]. | A 15-minute heartbeat alone is ~2,880 object inserts/month. A 1-minute full prefix list would be ~43,200 Class A operations/month—**over the free limit**. Cache the mirror pointer in Firestore and avoid per-minute `list`. |
| Cloud Tasks | 1,000,000 operations/month free; at-least-once; 2xx acknowledgement; 31-day max retention; 10-min default/30-min max HTTP dispatch deadline [S12][S13][S14]. | One outbox task per inbound envelope plus retries stays far below 1M operations at the code's configured caps. |
| Cloud Scheduler | 3 jobs/month free per billing account; billed per job, not execution; paused jobs count; minute-level cron [S15][S16]. | Use one combined 1-minute job. If the billing account already has three jobs, the fourth is not free. |
| Secret Manager | 6 active secret versions; 10,000 access operations/month; management operations free [S17]. | Bundle secrets, disable old versions promptly after rotation, and avoid per-request secret access. |
| Cloud Logging | First 50 GiB/project/month of non-vended logging storage free; 30-day default retention [S20]. | Redact raw bodies, phone numbers, tokens, and topics; do not treat logs as the durable inbox. |
| Meta webhooks | HTTPS endpoint with valid CA cert; GET verification echoes `hub.challenge`; POST `X-Hub-Signature-256` SHA256 over payload; respond 200; failed updates retried immediately then with decreasing frequency over 36 hours; unacknowledged responses dropped after 36 hours; dedup required [S21]. | Dedup must persist at least 36 hours; preserve the existing 7-day `seen` horizon. Return 503 only for retryable durable-write/queue failures. |
| Meta service window | A user message opens/resets a 24-hour customer service window; outside it only pre-approved templates [S22]. | Keep transport's `OutsideServiceWindow` hard gate. The queue/scheduler must never bypass it. |
| Meta pricing | Per **delivered** business message; category + recipient market set rate; first 1,000 delivered service messages/month per business phone number free; free entry-point window remains free; utility templates in an open customer service window became chargeable 2026-10-01; Kenya `+254` is in Rest of Africa; USD rate card effective 2026-10-01 lists Utility/Authentication/Service = `$0.0040` and Marketing = `$0.0225` for Rest of Africa [S23][S24]. | The code's `$0.0040` / 52 KES-cent estimate is currently aligned with the primary USD rate card, but taxes, exchange rate, provider fees, billing currency, volume tiers, and the January 2027 rate card are `[UNKNOWN]`. The 1,000 free allowance applies to service messages only, not utility templates. |

### 3.3 Explicit unknowns and provisioning-day checks

- Whether the owner accepts a Google Cloud **billing account** is an owner decision. Google Cloud Free Tier requires a billing account even for free usage [S6]. No account was created here.
- Cloud Run free tier is based on `us-central1` pricing and is region-dependent; Cloud Storage Always Free applies only to `us-west1`, `us-central1`, `us-east1` [S1][S6][S9]. Nairobi latency, data-residency preference, and egress from a US region to Meta/Kenya are `[UNKNOWN]`. A Johannesburg `africa-south1` deployment is listed for Cloud Run but is **not** covered by the Cloud Storage Always Free region list.
- Artifact Registry / Cloud Build free allowances, custom-domain DNS costs, and any budget-cap behaviour were **not** verified. Use source deployment or verify these before creating resources.
- Firestore TTL deletes have no free usage [S7]; Object Lifecycle Management cost for retention cleanup is `[UNKNOWN]`. Prefer a transactional cleanup in the scheduled worker until verified.
- Meta `v24.0` support, test-number recipient limits, template approval/category, business verification, payment-method requirements, and app-review outcomes are `[UNKNOWN]`; the owner must inspect the current dashboard and docs at provisioning [S22][S23].
- Current KES/USD exchange rate, taxes, bank/card conversion, Meta billing currency, and provider markup are `[UNKNOWN]`. The `$0.0040` rate is USD list rate before taxes/fees [S24].
- Whether the laptop's pinned rclone 1.75.2 can authenticate to the chosen GCS remote with owner-managed credentials is `[UNKNOWN]`; integration-test before changing the laptop half.
- Cloudflare Python Workers' `sqlite3` behaviour, `subprocess` availability, and rclone binary availability were not proven; treat as incompatible until a preview test proves otherwise.

---

## 4. Cost guard: corrections to the existing runbook

The 2026-11-26 runbook correctly says not to trust stale conversation allowances and to verify current Kenya pricing. As of 2026-12-15, the primary Meta page and USD rate card establish:

- Kenya (`+254`) is in **Rest of Africa**; current effective 2026-10-01 USD list rate is `$0.0040` per delivered utility, authentication, or service message; marketing is `$0.0225` [S23][S24].
- The first **1,000 delivered service messages per business phone number per month** are free; the allowance does not roll over; utility templates do **not** share that free allowance; service/utility messages in an open customer-service window became chargeable on 2026-10-01 [S23].
- Messages from users to the business are not charged; only delivered business messages are charged; free-entry-point windows remain free [S23].

Therefore the older `RPT-E-whatsapp-runbook-20261126T083500Z.md` statement “inside 24 hours = FREE (0 KES-cents)” is too broad after 2026-10-01. It is true only while the monthly free service-message tier applies and the status webhook says `billable: false`. The 2026-11-26 primary runbook's caution is the safer posture.

Required cost-guard changes (handoff, not edited here):

1. Keep the **3 attempts/UTC-day** cap and atomic reservation before every template attempt, including stale notices and ambiguous failures. Zero must mean no templates. Do not reinterpret the cap as delivered messages or money.
2. Add a **monthly service-message guard** covering every outbound free-form service reply—owner acks, stranger replies, cap notices, and unsupported-type notices—not only `store.increment_month("service_messages")` in the stranger branch. Default degrade threshold should stay at or below 1,000 delivered messages/month until the owner's billing dashboard confirms a different limit; the existing `stranger_messages_per_month = 800` is a conservative starting point but is not a complete counter.
3. Reconcile Meta status webhooks' `pricing.billable`, `pricing.category`, `pricing.type`, `pricing.subtype`, and `wamid` into durable Firestore delivery-status rows. Accepted message ID is not delivery and not a bill. `_handle_status` already reads `billable` and `category`; extend it carefully.
4. Replace hardcoded `cost_kes_cents_est=0` for service replies with an explicit state: `free_tier`, `billable`, or `unknown`, based on Meta's pricing object. Do not claim zero cost without evidence.
5. Keep estimated KES cents as estimates only; confirm exchange rate, taxes, billing currency, and account charges before enabling paid sends. The runbook's KES 36 / KES 67.50 monthly examples remain hypothetical.
6. Never let the deployment add a payment method, raise a cap, approve a template, or enable a paid resource. Those are owner/manager steps.

---

## 5. Alternatives considered

| Platform | Verified capability / free limit `[DOC]` | Compatibility with current `src/alive` | Verdict |
|---|---|---|---|
| **Google Cloud Run + Firestore + GCS + Tasks + Scheduler** | Native Python/container; public HTTPS; scale-to-zero; serializable Firestore transactions; strongly consistent GCS; at-least-once Tasks; minute cron; secret manager; free limits in §3 [S1–S20]. | Requires rewriting state/sync/journal/entrypoints, but envelope, concierge, mirror verification, transport policy, and S-0 templates remain reusable. | **Recommended.** Best fit for free serverless without pretending local SQLite/FS/rclone works. |
| **Cloudflare Workers + D1 + Queues + R2/KV + Cron** | Python Workers run CPython/Pyodide in V8; full stdlib with exceptions; `threading`/`multiprocessing` importable but nonfunctional; filesystem is ephemeral, in-memory, isolate-local; use KV/R2/Durable Objects for durable storage [S25]. D1 has a Python binding with `prepare/bind/run` and batch transactions, plus an official Python Worker example [S26][S43]. Free: Workers 100,000 requests/day and 10 ms CPU/invocation [S27][S30]; D1 5M rows read/day, 100k rows written/day, 5 GB total, 10 DBs [S28]; Queues 10k operations/day and 24-hour message retention on Free [S29]; 5 cron triggers/account [S30]; Cron Triggers use a `scheduled()` handler [S31]. | **Not drop-in.** `AliveStore` uses `sqlite3` DB-API, WAL, `threading.Lock`, one persistent connection, and `BEGIN IMMEDIATE`; `webhook` uses fsync'd local spool and `.pushed` markers; `sync` uses `subprocess.run` to rclone; `journal` uses a local append-only file. D1 is an async binding, not a persistent local SQLite file. 24-hour Free queue retention is shorter than the 72-hour inbox expiry; 10 ms CPU per invocation is a tight fit for HMAC + JSON + DB + egress. | **Do not deploy current code here.** Possible only as a deliberate rewrite with preview tests; not recommended for this assessment. |
| **AWS Lambda + API Gateway/Function URL + DynamoDB + S3 + SQS + EventBridge** | Python 3.11–3.15 runtimes [S34]; always-free Lambda 1M requests/month and 400,000 GB-s/month, SQS 1M requests/month, DynamoDB 25 GB + 25 WCU/RCU [S32]. New AWS Free plan credits expire after 6 months and the account is suspended if not upgraded to Paid [S33]. | Similar rewrite to GCP. Native Python and durable services are plausible; endpoint/object-storage/secrets/API costs and exact retry semantics were not fully verified. `[UNKNOWN]` | Reasonable second-choice serverless, but free-plan account lifecycle and unverified side-service costs make it less attractive than the GCP stack today. |
| **Azure Functions Flex Consumption + Python** | Python v2 programming model supports HTTP/queue/timer triggers; Linux Consumption retirement noted; Flex Consumption monthly free grant 250,000 executions and 100,000 GB-s on paid consumption subscriptions [S35][S36]. | Similar rewrite. Azure Blob/Queue/Cosmos/Key Vault free allowances, region, and Linux retirement details were not fully verified. `[UNKNOWN]` | Possible, but not enough verified free-tier coverage for a no-surprise recommendation. |
| **Oracle Cloud Always Free VM** | Current Always Free docs: first 1,500 OCPU hours and 9,000 GB hours/month for A1 Flex, equivalent to 2 OCPUs/12 GB on an Always Free tenancy; 200 GB block storage; idle instances may be reclaimed when 7-day 95th-percentile CPU/network/memory are all under 20% [S37]; most signups need phone + credit card but no charge unless upgraded [S38]. | **Lowest rewrite**: CPython, local SQLite/WAL, systemd timers, local spool, and rclone can run as designed. Need TLS reverse proxy/cert, patching, backups, and firewall. | Not serverless and conflicts with the manager's amended “prefer free serverless” basis. A quiet WhatsApp line is exactly the idle-reclamation risk. Keep as a fallback only with an explicit owner/manager decision. |

---

## 6. Changes needed by concern (implementation handoffs)

### 6.1 HTTPS webhook handling

- Keep `verify_hub` and `verify_signature` semantics: GET challenge uses constant-time `verify_token`; POST verifies HMAC over **raw bytes** before parsing; size cap 413; bad signature 403; malformed JSON 400; non-WABA/wrong-phone-number events 200 without state; durable-write failure 503 for Meta retry. `[OBS]` `[DOC]` [S21].
- Bind the public service to `0.0.0.0:$PORT`; use Cloud Run's managed HTTPS URL or a custom domain with a valid CA certificate; self-signed certs are not supported by Meta [S2][S21].
- Do **not** require Google IAM on the public `/webhook` path; Meta cannot supply OIDC. Compensate with HMAC, allowlisted egress, size cap, WABA/phone-number ID checks, and a separate private worker service. Meta's optional mTLS is not assessed here and Cloud Run support for it is `[UNKNOWN]`.
- Remove `push_backlog` from the webhook hot path. The durable outbox worker, not the next inbound POST, is responsible for delivery.
- Keep in-window acks best-effort **after** durable envelope acceptance; an unsent ack is journaled, never upgraded to 5xx, and never retried automatically. This preserves “an unsent ack is better than a double ack”.

### 6.2 Durable deduplication and queueing

Design an idempotent outbox, with Firestore as the source of truth:

1. `POST /webhook`: in one Firestore transaction, create `seen/{hash(wamid)}` with a 7-day expiry, allocate `seq`, write the signed envelope bytes (≤64 KiB body) to `outbox/{object_name}` with state `pending`, and record the inbound/service-window/counter updates. A duplicate `seen` document returns 200 with no new envelope, but if its outbox is still `pending`, reconcile/enqueue the existing task.
2. After the transaction commits, create a named Cloud Task referencing `outbox/{object_name}`. Named-task dedup is helpful but only lasts up to 24 hours after deletion [S14]; the Firestore `seen` ledger is authoritative for the 7-day horizon.
3. Return 200 only after the Firestore transaction and task creation are both known accepted. If task creation fails/times out, return 503; Meta will retry. A retry that finds `seen` must reconcile the orphan outbox rather than silently drop the message. A scheduled orphan sweep covers the “Firestore committed but task create outcome lost” window.
4. Worker `/tasks/outbox`: in a Firestore transaction, claim `pending`; write the exact envelope bytes to `gs://<bucket>/inbox/<name>` with `ifGenerationMatch=0`; then mark outbox `delivered` and update the inbox index. If GCS returns 412 because the object already exists, verify its bytes/hash and mark delivered. If GCS is unavailable, return non-2xx so Cloud Tasks retries with bounded exponential backoff; after max retries, mark `failed`, surface in heartbeat, and never claim success.
5. Cloud Tasks is at-least-once [S13], so every handler must be idempotent. Never use the `X-CloudTasks-*` headers as identity or dedup; Cloud Tasks docs say they are informational [S13].
6. Replace `AliveStore`'s `threading.Lock` and `BEGIN IMMEDIATE` with Firestore transactions. Reserve template attempts in the same transaction as the daily UTC counter and the write-ahead `fired` row. Firestore guarantees serializable transactions [S8].
7. Keep 7-day `seen` retention but implement cleanup manually in the scheduled worker; Firestore TTL deletes are not free [S7]. Keep the laptop's receipt/tombstone semantics.

### 6.3 Sync

- Implement `GcsSyncBackend` exposing the existing `list/get/put` contract and the same prefix discipline. Signed envelope bytes, name hash, MAC, version, `LATEST` pointer, and laptop verification stay unchanged.
- Use GCS preconditions: immutable envelopes use `ifGenerationMatch=0`; mutable `heartbeat/alive.json` uses the current generation or a Firestore lease to prevent stale overwrites [S11].
- Cache the newest verified commitments snapshot pointer/metadata in Firestore when the laptop writes `commitments/LATEST`; `reminders.tick` should read the cached pointer and verify the object rather than listing the whole prefix every minute. This avoids exhausting the 5,000 Class A operations/month free tier [S9].
- Preserve single-writer rules: laptop writes `commitments/` and `receipts/`; host writes `inbox/`, `reminder_log/`, `heartbeat/`; host never deletes from `commitments/`; laptop pruning remains behind receipts. Use separate least-privilege service accounts/roles per side.
- Replace host-side `rclone` subprocesses with the GCS SDK. Laptop-side rclone/GCS remote compatibility, credential type, rotation, and `deletefile` mapping are `[UNKNOWN]` and must be tested before changing `src/assistant/alive_sync.py`.
- Private bucket only; no public objects, no owner Drive credentials, no `assistant.db`, no voiceprint, no model files, no laptop keys.

### 6.4 Scheduled reminders

- One Cloud Scheduler job every minute calls private `/tasks/tick` with OIDC [S15][S16][S19]. A Firestore lease (`lease_until`, `owner_run_id`) ensures one logical tick even if Scheduler double-fires; stale lease takeover after a conservative >2-minute timeout.
- The tick performs, in order: orphan-outbox reconciliation, `reminders.tick`, heartbeat write if due (15-minute cadence), and retention cleanup. All are idempotent.
- Preserve `platform_blocked`, `clock_suspect`, verified mirror, staleness, late grace, content-free suppression, daily cap, `pending → unknown` after crash, no re-send of `unknown`, and terminal `PlatformBlocked`.
- The template reservation, write-ahead `fired` row, and daily counter must be one Firestore transaction across replicas. A crash between reservation and Meta HTTP leaves `unknown`, consumes the cap, and is never retried by guessing.
- `max_templates_per_day = 0` must remain a valid “no paid templates” configuration. No scheduler path may auto-enable sends.

### 6.5 Heartbeat and journal

- Write signed `heartbeat/alive.json` every 15 minutes from the leased tick, with the same no-content fields plus Firestore outbox depth, last scheduler tick, last successful GCS write, and cost-guard state. Laptop continues to verify MAC and use age as the only liveness truth; absence/staleness means “asleep”, never “alive”.
- Replace local JSONL journal with structured, redacted Cloud Logging for diagnostics and Firestore/GCS objects for critical audit events that must survive instance loss. Never log raw bodies, phone numbers, tokens, app secrets, MAC keys, or envelope topics.
- Critical events: `bad_signature`, `durable_write_failed`, `outbox_pending/delivered/failed`, `template_attempt/accepted/unknown`, `template_cap_reached`, `platform_blocked`, `clock_suspect`, `mirror_unavailable`, `mirror_stale`, `reminder_unknown_after_crash`, `heartbeat_written`, `secret_rotation`, and `service_message_billable`.

### 6.6 Secrets and cost guard

- `mac_key`, `from_hash_salt`, `wa_token`, `wa_app_secret`, `verify_token` go in Secret Manager, never Git, Drive, logs, chat, screenshots, or a public env file. Prefer one bundled JSON secret per service to stay within 6 active versions [S17]; pin Cloud Run env-var secrets to a version because env vars resolve at instance startup [S18]. Disable/destroy old versions after a successful rotation.
- Separate service identities: public web service needs HMAC secret + Firestore outbox write + Cloud Tasks enqueue + GCS read of `commitments/` pointer; worker needs task OIDC invoker permission, GCS write to host prefixes, Firestore transactions, and Meta token; Scheduler/Tasks identities get only `roles/run.invoker` on the private service [S19]. No service gets broad bucket admin or owner Drive access.
- Keep `graph.facebook.com` as the only application egress host. Cloud Run's own Google API calls use service identity/ADC and are not a reason to widen `EGRESS_ALLOWLIST`.
- Update cost guard per §4. Track monthly service messages across all recipients and reconcile `pricing.billable` from status webhooks. Do not change caps or billing settings in code without owner approval.

---

## 7. Failure / retry contract

| Failure | Required response | Why |
|---|---|---|
| Invalid/missing signature, bad verify token | 403; no parse/state change; redacted journal | Meta's raw-body HMAC and GET challenge are the trust boundary [S21]. |
| Oversize body | 413 before parse | Current code's I1 posture. |
| Malformed JSON / non-WABA / wrong phone ID | 400 or 200-ignore exactly as today; no durable write | Preserve current deterministic policy. |
| Firestore/Cloud Tasks unavailable or ambiguous | 503, no 200; Meta retries over up to 36 hours [S21] | Never ACK what was not durably kept. |
| Duplicate `wamid` within 7 days | 200, no second envelope/ack; reconcile pending outbox if needed | Meta explicitly requires dedup; current `seen` horizon is 7 days [S21]. |
| Cloud Task delivered twice | Worker checks outbox state; GCS `ifGenerationMatch=0`; 412 treated as already-delivered after hash check | Cloud Tasks is at-least-once; named-task dedup is only 24h [S13][S14]. |
| GCS outage during envelope delivery | Worker returns non-2xx; bounded retry; then `failed` + heartbeat visibility; never 200 to Meta after a 503 path | No silent loss; no unbounded duplicate send. |
| In-window service-reply/ack fails after durable envelope write | Journal only; do not turn 200 into 5xx; do not auto-retry ack | Preserves “unsent ack better than double ack”. |
| Meta template HTTP timeout / missing `wamid` | Mark attempt `unknown`, consume daily cap, never resend; reconcile later status webhook | Honest uncertainty; cap is attempts, not money [OBS]. |
| `OutsideServiceWindow` / `#131047` | No retry as free-form; use approved template path only if all gates pass | Meta window rule [S22] and transport hard gate. |
| `PlatformBlocked` / account restriction / rate limit | Sticky terminal stop; journal; heartbeat; owner action; no proxy/alternate number | Owner ruling + transport policy. |
| Scheduler misses ticks / duplicate ticks | Firestore lease; next tick reconciles; stale heartbeat tells laptop truth | No “presumed alive”; no double reminder. |
| Secret missing/rotated badly | Fail closed at instance start or private worker; no degraded unsigned mode | Secret Manager integration and config's refuse-to-start posture [S18]. |

---

## 8. Ownership and file handoffs

`OWNERS.yaml` is authoritative and is **Z-owned**. E owns `reports/RPT-E-*`, `src/assistant/drafts.py`, `src/assistant/phone_link.py`, `tests/test_drafts.py`, `tests/test_e_*.py`, and `tests/test_phone_link*.py`. `src/alive/**` and `src/assistant/alive_sync.py` are **not listed as E-owned** in the current `OWNERS.yaml`; `pyproject.toml` is Z-owned; `.gitignore` and `config.toml.example` are L-owned; `src/assistant/config.py`, `src/assistant/daemon.py`, and `OWNERS.yaml` are Z-owned. `[OBS]`

This assessment changes **only** this E-owned report. All implementation work below is a handoff, not an edit:

| Path / concern | Owner status | Handoff |
|---|---|---|
| `src/alive/store.py`, `webhook.py`, `sync.py`, `journal.py`, `serve.py`, `heartbeat.py`, `reminders.py`, `config.py`, `transport.py`, `provision.py`, `templates.py`, `README.md`, `alive.toml.example` | Unowned by `OWNERS.yaml` | Manager/Z must assign an implementation cluster before any code change. Work: Firestore store, GCS backend, outbox, Cloud Run entrypoints, scheduler worker, secret injection, cost guard, template-name/API-version reconciliation, doctor updates. |
| `src/assistant/alive_sync.py` | Unowned by `OWNERS.yaml` | Manager/Z must assign. Work: laptop-side GCS remote/SDK compatibility, receipt/prune semantics, credentials, and end-to-end ingest tests. |
| New deployment files (`Dockerfile`, Cloud Run service definitions, IAM/Terraform/gcloud scripts, entrypoint modules) | Unowned until created | Manager/Z assigns ownership before files are added. Do not commit secret values or account identifiers. |
| `pyproject.toml` | Z | Include `src/alive` in host packaging or document that deployment uses a source/container build that copies both `src/assistant` and `src/alive`. |
| `.gitignore` | L | Add deployment secret/state ignore patterns if needed. |
| `config.toml.example`, `src/assistant/config.py`, `src/assistant/daemon.py` | L / Z / Z | Only if a later approved build wires laptop startup ingest; this assessment does not request or make those edits. |
| `OWNERS.yaml` | Z | Do not edit. If the manager wants `src/alive/**` owned, Z must make that change. |
| `tests/test_e_*` | E | E may add adapter/deployment-contract tests in a later, separately gated PR; no test files changed here. |
| `reports/RPT-E-whatsapp-runbook-20261126.md`, `reports/RPT-E-whatsapp-runbook-20261126T083500Z.md` | E | Reconcile stale pricing, Graph API version, and template names in a future E-owned runbook revision only after the manager/owner gate. |

---

## 9. Gate checklist before any implementation PR

- [ ] Manager assigns owners for `src/alive/**`, `src/assistant/alive_sync.py`, and new deployment files.
- [ ] Owner explicitly accepts the platform's third-party custody and Google Cloud billing-account requirement; no agent creates the account.
- [ ] Region chosen with free-tier, latency, and data-residency consequences documented.
- [ ] Artifact Registry/Cloud Build/custom-domain costs verified or avoided.
- [ ] Meta `v24.0` support, current webhook payloads, test-number limits, template names/category/approval, and billing currency verified in the owner's dashboard.
- [ ] `max_templates_per_day = 0` available as a hard no-paid-send mode; owner separately approves any paid enablement.
- [ ] Monthly service-message guard covers all outbound service replies and uses Meta status webhooks for reconciliation.
- [ ] No S-1, fast lane, content-free secret reminders, L2-for-T2, L3, owner impersonation, alternate-number fallback, or proxy path.
- [ ] Private worker service requires OIDC; public webhook service is HMAC-only; secrets are versioned and redacted.
- [ ] Laptop ingest still ends at `awaiting_approval` → spoken yes; stranger proposals never enter the action queue.

---

## 10. Staged implementation and test plan

| Stage | Work (all future, gated) | Tests / exit criteria | Gate |
|---|---|---|---|
| **0. Assessment gate** | This report; sync `origin/main`; no code/infra changes. | Confirm report answers platform, alternatives, capabilities/limits, changes, failure/retry, secrets, staged plan, ownership. | PR review; no account/deployment. |
| **1. Contract baseline** | Assigned implementation cluster defines `AliveStateStore`, `SyncBackend`, `OutboxQueue`, and `ScheduledWorker` interfaces without cloud SDK calls in unit tests. Re-run existing suites: `tests/test_e_alive_layer.py`, `tests/test_e_alive_sync.py`, `tests/test_e_whatsapp_cloud.py`, `tests/test_e_whatsapp_transport.py` once pytest is available in the implementation environment. | Baseline green. Fake transactional store passes current B1/B2/B4/B13/B14/B11/crash/clock/cap tests with no filesystem dependency. Existing suites were **not** run here (`pytest` unavailable); that is an explicit pre-build task. | Manager eye-check. |
| **2. Local adapters, no cloud account** | Implement fake/in-memory Firestore-like transaction semantics, GCS-like object store with generation preconditions, Cloud Tasks-like at-least-once queue, and Secret Manager-like injection. Port `AliveStore` operations to the interface. | Duplicate `wamid` concurrent transaction; 36-hour Meta retry within 7-day `seen`; crash after Firestore commit before task create; crash after GCS write before Firestore `delivered`; 412 duplicate object write; duplicate Cloud Task; task retry after 503; GCS outage; orphan sweep; 7-day cleanup without paid TTL; daily cap under 10 concurrent reminders; write-ahead `pending → unknown` never resends; stale mirror; clock suspect; late grace; platform blocked. | No real credentials, no live Meta calls. |
| **3. Boundary and authority regression** | Port webhook/transport/reminders/heartbeat/concierge to adapters while preserving envelope/MAC/name-hash logic. | Raw-byte HMAC with unicode/whitespace bodies; missing/wrong signature 403; GET challenge; oversize 413; wrong WABA/phone ID; owner instruction → signed envelope → `enqueue_external` → `awaiting_approval` → spoken yes; stranger turn/proposal never queued; forged/expired envelope quarantined/surfaced; never-list/mute; memory probe; L1 day-level for T2; L2 T1 only; no L3; `fast_lane`/`s1_chatty_mode` refused; content-free secret reminders off; short already-sent knock; outside-24h free-form impossible; only registered utility templates to owner; egress allowlist; no redirects; no secrets or raw bodies in logs; no host deletion from `commitments/`; GCS prefix ACL. | Manager gate + `PROCEDURE-NEW-IDEAS.md` steps 1–8 evidence. |
| **4. Cloud integration dry run** | Only after owner provisions an account, use emulators or an isolated non-production project with fake Meta transport and no billing-enabled sends. Build container from source; deploy two services with min=0, concurrency=1, private worker IAM, one Scheduler job, Cloud Tasks queue, Secret Manager, private GCS bucket. | Measure cold start, CPU/vCPU-s/GiB-s, Cloud Run requests, Firestore reads/writes/day, GCS Class A/B ops, Cloud Tasks ops, Secret Manager accesses, log volume. Verify heartbeat MAC/age, scheduler lease, orphan sweep, GCS strong consistency, secret rotation, private endpoint 401/403 without OIDC, public endpoint 403 without HMAC. Compare against §3 free limits; stop if projected to exceed. | Owner accepts measured costs and budget alerts; no paid templates. |
| **5. Meta test-number week** | Owner registers test number/recipient and submits exact approved template names. `max_templates_per_day=0` initially; fake/limited sends only. Verify current Graph API version, template category, and status `pricing` fields. | GET challenge; signed POST; owner instruction queued while laptop off; in-window deterministic ack with `billable`/`free_tier` checked in dashboard; >24h silence blocks free-form; one approved template knock only after explicit owner enablement; attempt/cap/delivery status reconcile; heartbeat honest after scheduler pause. | Owner eye-check from runbook; no production traffic. |
| **6. Production enablement** | Only after all gates and a rollback plan. Owner—not agent—sets billing/caps, enables real number and paid sends, and decides `max_templates_per_day`. | First week monitor actual delivered/billable messages, platform blocks, caps, outbox depth, heartbeat age, free-tier usage, and logs. Rollback = disable Scheduler template path, set template cap to 0, revoke token, keep inbox/heartbeat intact. | Owner approval at every paid change. |

---

## 11. Primary sources checked 2026-12-15 UTC

- **[S1]** Google Cloud, *Cloud Run pricing*: https://cloud.google.com/run/pricing
- **[S2]** Google Cloud, *Container runtime contract*: https://docs.cloud.google.com/run/docs/container-contract
- **[S3]** Google Cloud, *Maximum concurrent requests for services*: https://docs.cloud.google.com/run/docs/about-concurrency
- **[S4]** Google Cloud, *Configure request timeout for services*: https://docs.cloud.google.com/run/docs/configuring/request-timeout
- **[S5]** Google Cloud, *About instance autoscaling in Cloud Run services*: https://docs.cloud.google.com/run/docs/about-instance-autoscaling
- **[S6]** Google Cloud, *Free Cloud features and trial offer*: https://docs.cloud.google.com/free/docs/free-cloud-features
- **[S7]** Firebase, *Firestore usage and limits*: https://firebase.google.com/docs/firestore/quotas
- **[S8]** Google Cloud, *Firestore data contention / serializable transactions*: https://cloud.google.com/firestore/docs/transaction-data-contention
- **[S9]** Google Cloud, *Cloud Storage pricing*: https://cloud.google.com/storage/pricing
- **[S10]** Google Cloud, *Cloud Storage consistency*: https://cloud.google.com/storage/docs/consistency
- **[S11]** Google Cloud, *Request preconditions*: https://docs.cloud.google.com/storage/docs/request-preconditions
- **[S12]** Google Cloud, *Cloud Tasks pricing*: https://cloud.google.com/tasks/pricing
- **[S13]** Google Cloud, *Understand Cloud Tasks*: https://docs.cloud.google.com/tasks/docs/dual-overview
- **[S14]** Google Cloud, *Cloud Tasks quotas and limits*: https://docs.cloud.google.com/tasks/docs/quotas
- **[S15]** Google Cloud, *Cloud Scheduler pricing*: https://cloud.google.com/scheduler/pricing
- **[S16]** Google Cloud, *Cron job format and time zone*: https://cloud.google.com/scheduler/docs/configuring/cron-job-schedules
- **[S17]** Google Cloud, *Secret Manager pricing*: https://cloud.google.com/secret-manager/pricing
- **[S18]** Google Cloud, *Configure secrets for Cloud Run services*: https://cloud.google.com/run/docs/configuring/secrets
- **[S19]** Google Cloud, *Authenticating service-to-service*: https://cloud.google.com/run/docs/authenticating/service-to-service
- **[S20]** Google Cloud, *Cloud Observability pricing*: https://cloud.google.com/stackdriver/pricing
- **[S21]** Meta, *Get started with webhooks*: https://developers.facebook.com/docs/graph-api/webhooks/getting-started/
- **[S22]** Meta, *Service messages / customer service windows*: https://developers.facebook.com/documentation/business-messaging/whatsapp/messages/send-messages
- **[S23]** Meta, *Pricing on the WhatsApp Business Platform*: https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing
- **[S24]** Meta, *USD rates and volume tiers effective 1 Oct 2026* (PDF linked from [S23] §“Rate cards and volume tiers”; Rest of Africa row: Utility/Authentication/Service `$0.0040`, Marketing `$0.0225`).
- **[S25]** Cloudflare, *Standard Library provided to Python Workers*: https://developers.cloudflare.com/workers/languages/python/stdlib/
- **[S26]** Cloudflare, *Query D1 from Python Workers*: https://developers.cloudflare.com/d1/examples/query-d1-from-python-workers/
- **[S27]** Cloudflare, *Workers pricing*: https://developers.cloudflare.com/workers/platform/pricing/
- **[S28]** Cloudflare, *D1 pricing*: https://developers.cloudflare.com/d1/platform/pricing/
- **[S29]** Cloudflare, *Queues pricing*: https://developers.cloudflare.com/queues/platform/pricing/
- **[S30]** Cloudflare, *Workers limits*: https://developers.cloudflare.com/workers/platform/limits/
- **[S31]** Cloudflare, *Cron Triggers*: https://developers.cloudflare.com/workers/configuration/cron-triggers/
- **[S32]** AWS, *Free serverless computing*: https://aws.amazon.com/free/serverless/
- **[S33]** AWS, *Free Tier FAQs*: https://aws.amazon.com/free/free-tier-faqs/
- **[S34]** AWS, *Building Lambda event functions with Python*: https://docs.aws.amazon.com/lambda/latest/dg/lambda-python.html
- **[S35]** Microsoft Azure, *Functions pricing*: https://azure.microsoft.com/en-us/pricing/details/functions/
- **[S36]** Microsoft Learn, *Python developer reference for Azure Functions*: https://learn.microsoft.com/en-us/azure/azure-functions/functions-reference-python
- **[S37]** Oracle, *Always Free Resources*: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- **[S38]** Oracle, *OCI Free Tier overview*: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm
- **[S39]** SQLite, *Write-Ahead Logging*: https://www.sqlite.org/wal.html
- **[S40]** Google Cloud, *Cloud Run functions runtimes*: https://docs.cloud.google.com/run/docs/runtimes/function-runtimes
- **[S41]** Meta, *WhatsApp webhooks overview*: https://developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks/
- **[S42]** Google Cloud, *Restrict network endpoint ingress for Cloud Run*: https://docs.cloud.google.com/run/docs/securing/ingress
- **[S43]** Cloudflare, *D1 Database binding API*: https://developers.cloudflare.com/d1/worker-api/d1-database/

**Bottom line:** a free-serverless deployment is practical, but only as a managed-state redesign. Cloud Run + Firestore + GCS + Cloud Tasks + Scheduler preserves the product boundary with the least platform-specific rewrite; Cloudflare Workers/D1 is a rewrite target, not a compatible host for the current Python/SQLite/filesystem/rclone code. Nothing here authorizes the owner-step account, billing, template, or production changes.
