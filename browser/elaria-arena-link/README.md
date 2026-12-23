# Elaria Arena Link — Chrome extension (issue #223 Phase 2, Z lane)

Local-only Chrome (MV3) extension + native-messaging host relay that
lets Elaria exchange **completed** messages with owner-designated
Arena tabs while the owner is away from the laptop, without focusing
tabs or sending global keyboard input.

**Status: prototype verified against fake pages only.** Nothing in
this directory has run against the real Arena site, a real Chrome
profile, or the owner's account. Every site-specific fact (host
pattern, selectors, DOM identity/completion semantics, framework
input behavior) is marked `UNVERIFIED` in code and fails closed until
the owner-supervised pilot below replaces the placeholders with
measured values. Do not load this into a daily-driver profile before
the pilot.

## Layout

| File | Role |
|---|---|
| `manifest.json` | MV3 manifest. Permissions: `scripting`, `storage`, `nativeMessaging`; host permission `https://arena.ai/*` (UNVERIFIED pattern). No cookies/tabs/debugger permissions, no `<all_urls>`. The adapter is deliberately NOT a manifest content script: it is injected on demand into designated tabs only (no code runs in non-designated tabs). |
| `content_adapter.js` | Isolated-world adapter. The worker ping-verifies or injects it via `chrome.scripting` files injection before every page interaction. Probe (identity/login/composer shape + emptiness/page-streaming, manual-own counter), cursor-bounded read with positive-evidence completion/role/identity reporting, draft-verified single-click send with an in-page stop-generation guard, and the **read-only `survey()`** census (candidate shapes only — no text, no composer value, no raw keys/ids leave the page). Sets values via native setter + `input` events; clicks the send button; **never focuses, never synthesizes keys, never uses contenteditable composers**. |
| `service_worker.js` | Binding registry, synchronous in-memory stop latch + generation counter and monotonic storage latch in `chrome.storage.session`, attempt ledger, metadata-only audit ring; validates every op against the stored binding and current page instance (navigation/replacement → `stale_page`); owns ONE persistent `connectNative` port to the host relay with disconnect/reconnect backoff. The popup never touches the native port. The popup-only `survey` message runs the read-only census on the active tab; it is deliberately **not** a native-port op, so the daemon can never trigger a survey. |
| `popup.html` / `popup.js` | Visible control surface: survey this tab (read-only, with JSON download), designate current tab, STOP session, refresh status (runtime messages to the worker only). Shows no message content. |
| `test/fake_page_harness.js` | Local-only Node harness: real worker and adapter in SEPARATE vm contexts, real files-injection, real native-port listener. 26 scenario checks (`node test/fake_page_harness.js`); bridge mode drives the full chain with the Python native host for the pytest E2E. |
| `../../src/assistant/browser_link/` | Python coordinator seam: contract/caps, framed transport (daemon side), native-host relay (`com.elaria.arena_link`), offline survey assessment (`survey.py`), pilot phase gates (`pilot.py`). |

## How a session works

1. Owner opens an Arena tab, clicks the extension popup, **Designate
   current tab** (binding TTL defaults to 30 min; daemon caps at 8 h).
2. The daemon (`ScopedTabTransport.designate`) probes the tab, matches
   origin + conversation key, and registers the binding with both the
   worker and the transport's storage. Each operation re-validates
   identity, conversation, page instance, expiry, and stop latch
   against the trusted stored binding before touching the page.
3. Reads return cursor-bounded rows in the canonical bundle-v1
   vocabulary (`node_id` cursor-only, stable `message_id`, `text`,
   `speaker`, `metadata_verified`, `identity_stable`,
   `completion_state`, consistent `complete` bool, `state`,
   `truncated`, `relay_echo`). The page adapter keeps internal role
   vocabulary; the transport normalizes at its boundary.
   Completion is `True` only with POSITIVE node-level evidence and no
   page-level busy marker; missing/ambiguous evidence is
   `complete=false` with `completion_state` `"streaming"` (known,
   coordinator waits) or `"unknown"` (metadata unverified,
   coordinator pauses fail-closed).
   Stable identity requires a DOM attribute id — cursor `node_id`s are
   pagination evidence only and never prove identity. Missing facts
   surface as `False`/`None`, never defaults; unverified rows make the
   coordinator refuse, not guess.
4. Sends assemble and verify ONE exact draft, then click once.
   Long messages prefer that same single draft whenever pilot-
   measured capacity evidence covers the whole text
   (`single_draft_capacity_chars`, passed directly or registered
   per-binding via `register_long_message_evidence` — the seam O's
   coordinator uses, since it passes no kwargs); splitting into
   portions happens only with explicit portion consent AND verified
   continuation evidence (the default fails closed); the receiving
   AI is NOT assumed to wait
   for later portions — that semantics is unverified until the
   pilot, and any uncertainty stops the batch. Nothing truncates. A lost ack,
   ambiguous readback (owner typed the same text, or multiple
   candidates), identity change, login wall, streaming state, or
   expiry stops the session and the attempt is UNCERTAIN — never
   blindly retried. **Owner-draft guard:** the designated tab is
   shared with the owner. The adapter refuses (`composer_not_empty`)
   without touching the composer whenever it already holds ANY text
   — an unsent owner draft, whitespace included — and refuses
   (`draft_mismatch`) if a written draft does not verify exactly
   before the click. The check/write/verify/click sequence is
   synchronous within one page task (the atomicity boundary; edits
   during earlier async stages are caught at this last moment), the
   transport then stops the session (REFUSED attempt, no automatic
   retry), and draft content never appears in reasons or audit
   (content-free reporting). Whether Arena ever populates the
   composer with whitespace fixtures of its own is UNVERIFIED and is
   a pilot check item.
5. **STOP** (popup or daemon) latches synchronously in the worker —
   generation bumped and page-side flag set before any dispatch can
   proceed — and durably in both stores; subsequent reads/sends
   refuse before any page effect. A click already in flight when STOP
   lands is reported honestly (`stoppedDuringFlight` → transport
   UNCERTAIN), never hidden and never retried.

The daemon connects to the native host over a 0600 Unix socket in a
private (0700, euid-owned) directory under `$XDG_RUNTIME_DIR`
(override: `ELARIA_BROWSER_LINK_SOCK` to a private dir; there is no
`/tmp` fallback — the host refuses to start otherwise). Binding
refuses non-socket paths, live sockets, and group/world-accessible
parents; peer uids are verified (SO_PEERCRED). Stdout of the host
process is protocol-only; diagnostics go to stderr; no message
content is logged anywhere (audit rows carry sha256 prefixes,
lengths, counts, node ids only).

## Read-only survey (pilot step 0 — start here)

Before any designation, send, or selector claim, establish what the
real site actually presents. In the test profile, open the throwaway
Arena conversation and click **Survey this tab (read-only)** in the
popup, then **Download survey JSON**. The survey is owner-clicked on
the active tab, needs no binding, and cannot be triggered remotely.
It never clicks, focuses, types, navigates, or writes page content
(the only DOM mutation is the adapter's own page-instance stamp —
the same stamp `probe()` already makes). It reports candidate
*shapes* only: origin, path template (`<conversationKey>` redacted),
conversation-key sources with lengths/fingerprints, busy/login
marker counts, message-node attribute shapes (only allowlisted
structural enum values verbatim — assistant/owner/true/false and
similar; everything else, including button labels, path segments,
and query names, is length+fingerprint or collapsed), composer
candidates (tag/kind, value *length* only), and send-button
candidates (length+fingerprint, never label text).

Assess it offline (content-free verdict):

```bash
PYTHONPATH=src python -m assistant.browser_link.survey assess survey.json
# after visually confirming the survey matches the page:
PYTHONPATH=src python -m assistant.browser_link.survey assess survey.json \
  --confirm conversation_identity,messages,composer,send_button,completion
# after reloading the same conversation:
PYTHONPATH=src python -m assistant.browser_link.survey compare before.json after-reload.json
```

The assessor never upgrades a fact past `candidate` on its own —
only your visual confirmation (`--confirm`) can, and even then the
send/portion gates stay blocked until the supervised drills below
pass (`assistant.browser_link.pilot` encodes the gate order).
Absent/ambiguous evidence stays `missing`/`ambiguous` and the
existing read path keeps failing closed (`completion_state:
"unknown"`, `metadata_verified: false`) — by design, until the pilot
records measured marks into `CONFIG`.

## Long messages: one draft first, portions last resort

The transport prefers assembling the WHOLE logical message into one
exact-verified draft and submitting once. That path needs
pilot-measured evidence: after the draft drill (Phase 3 below)
passes at a given size, register it per binding with
`ScopedTabTransport.register_long_message_evidence(binding,
single_draft_capacity_chars=<measured>)` (or pass
`single_draft_capacity_chars=<measured>` to `send()` directly) —
if it covers the text, the send is one
draft/one click with `parts_total == 1` and **no** portion consent
and **no** assumption that the receiver waits. Nothing is ever
truncated to the capacity; an over-capacity text refuses rather
than clips. Readback is exact at any sendable size: the adapter
returns full text up to a 1,000,000 UTF-16-unit cap (a send whose
worst-case UTF-16 length exceeds it refuses BEFORE dispatch), and
truncated rows / incomplete scans (page-cap exhaustion) can never
confirm. Portions (multiple messages, in order, never merged or
reordered) remain available only with explicit consent AND
verified continuation evidence — `require_verified_continuation`
defaults to True, evidence via kwarg or the per-binding registry —
set it ONLY after observing the receiving AI actually wait for
later portions. O's coordinator passes no kwargs, so pilot setup
registers evidence per destination binding; without it, O's
long-message relays pause with zero sends.

Evidence contract with O's coordinator (exact, coordinated at O
`f3eaa8f`): the transport exposes `long_message_evidence(binding)`
— a read-only per-destination query returning `None` when no live
registered evidence exists for that binding (absent,
fingerprint-mismatched, expired, or session-stopped), else a dict
with exactly `binding_id`, `session_id`, `tab_id`,
`conversation_key`, `expires_at` (identity from the trusted stored
binding record), `single_draft_capacity_chars` (int or `None`),
and `continuation_verified` (literal bool). The coordinator
validates identity/expiry against the destination binding; absence
means the conservative 2000-char default with continuation
unverified. There is no transport-global evidence input: the
aggregate `single_draft_max_chars` / `continuation_verified`
properties are read-only diagnostics derived from the live
registry (no setters; assignment raises), are never trusted by
the coordinator, and are never consulted by `send()` — so another
destination's evidence can never mint a send here, and consent
alone never authorizes portions. A known capacity is enforced
before EVERY dispatch, even below 2000 chars (e.g. a 1500-char
text to a capacity-1000 binding refuses pre-click, or portions at
≤1000 chars with consent + verified continuation) — never
truncated, never dispatched over the measured limit. Portions
follow ONE deterministic plan, `portion_plan(text, capacity)` in
`contract.py`: fixed-size ordered pieces at
`min(capacity, 2000)` (or 2000 when capacity is unknown), count
exactly `ceil(len/size)`; dispatch sends exactly that plan and
reports `parts_total == len(plan)`, the same count the
coordinator derives from the same function — frequent-newline
texts can no longer desync plan and receipt.

Scan honesty: a post-send readback scan is tainted
(incomplete ⇒ UNCERTAIN, never CONFIRMED) by ANY uninspectable
relevant row — a truncated own-side/unknown-side row, or a
hash-matching row with unknown speaker, unstable identity
(e.g. `messageId=None`), unknown/streaming completion, or
unverified metadata. Only a fully verified own-side row
(identity-stable, complete, metadata-verified) counts as the
candidate; a verified assistant row with identical text is the
only dismissable duplicate. Any uncertainty
mid-batch (lost ack, ambiguous readback, STOP, navigation) lands
the attempt UNCERTAIN, stops the session, and is never retried;
reconciliation is read-only.

## Local-only verification (no real browser needed)

```bash
node --check browser/elaria-arena-link/content_adapter.js
node browser/elaria-arena-link/test/fake_page_harness.js   # 26 checks, ALL PASS
PYTHONPATH=src pytest tests/test_z_browser_link.py tests/test_z_browser_transport.py tests/test_z_browser_survey.py
```

These prove the prototype's own logic on fakes. They establish
**nothing** about the real Arena site.

## Owner-supervised laptop pilot (DESIGNED — NOT EXECUTED)

Run only on the owner's laptop, hand on keyboard, test profile and
throwaway conversation first. Do not run against a daily-driver
profile or an account you cannot afford to have automated. Phases
are strictly ordered: do not attempt a later phase until the
earlier exit criteria are observed (`assistant.browser_link.pilot`
returns the single authorized next step for a given evidence pack;
any `session_stopped`/`uncertain_pending` blocks everything until
you reconcile by reading the page).

**Phase 0 — Environment + READ-ONLY survey (no sends, no binding).**

1. Fetch this branch; create a fresh Chrome profile for the pilot.
   Load the extension unpacked (`chrome://extensions` → Developer
   mode → Load unpacked → this directory). If the real Arena origin
   differs from the manifest's UNVERIFIED `https://arena.ai/*`
   host pattern, the survey will fail with `adapter_unavailable` —
   that is the first measured fact: narrow the host pattern to the
   real origin only, reload, and retry. Never widen to `<all_urls>`.
2. Open the throwaway conversation. Click **Survey this tab
   (read-only)**, then **Download survey JSON**. Visually compare:
   message count, composer position/kind, send button, busy
   spinner. Type a draft by hand (do NOT send): survey again —
   `valueLength` grows, the draft text itself never appears, and
   your draft is untouched. Clear the draft by hand.
3. Assess + confirm offline (commands in the survey section above).
   Reload the same conversation, survey again, and `compare`:
   same conversation fingerprint, new page-instance stamp,
   overlapping stable-id fingerprints. Then record the MEASURED
   values into `content_adapter.js` `CONFIG` + manifest host
   pattern (real origin/URL shape, conversation-key source,
   composer + send identity, stable-id/role/completion marks,
   busy/login markers). Anything unmeasurable stays UNVERIFIED and
   fails closed. Exit: assessor reports `readonly_mapping: ready`
   with your confirmations, and compare shows identity stability.

**Phase 1 — Background + concurrent-laptop READ-ONLY checks.**
Register the native host `com.elaria.arena_link` (`python -m
assistant.browser_link.native_host`) for the test profile only.
Designate the Arena tab, switch to another tab/window, and keep
typing there throughout: `probe`/`read` on the background tab must
work with NO focus change and NO keyboard theft (scripting into a
background/discarded tab is UNVERIFIED until observed here). While
the test AI streams a reply, every read row must report
`complete: false`; a node with no completion marker must report
`completion_state: "unknown"` + `metadata_verified: false`.
Also navigate the designated tab to a different conversation:
reads/sends must refuse (`conversation_mismatch`/`stale_page`).
Exit: background read proven; concurrent typing unharmed; stale
paths observed.

**Phase 2 — Draft-preservation drill (supervised, must REFUSE).**
With Phase 1 green, type (don't send) a draft in the designated
tab and trigger one relay send through the seam. Required
outcome: REFUSED `composer_not_empty`, zero clicks, draft preserved
verbatim, session STOPPED, no retry after you clear the draft
(re-designation is your decision). Repeat with a whitespace-only
draft. Exit: both drills observed; content-free refusal verified
(no draft text in outcome/audit/logs).

**Phase 3 — Single supervised send + draft-capacity drill.**
Clear the composer by hand, re-designate, and send ONE short
owner-approved test message: exactly one fill, one click, readback
exactly once, no residue. Then measure single-draft capacity:
send owner-approved texts of increasing size (e.g. 2,000 → 20,000
chars) via `single_draft_capacity_chars=<size>`; the largest size
that verifies exactly becomes your capacity evidence. If the
composer is contenteditable, the adapter refuses today — record
that as a blocker, do not improvise a write path. Exit: send
confirmed once; capacity number recorded (or portions decision
deferred to Phase 5).

**Phase 4 — Failure drills.** (a) Popup STOP mid-session → latch
blocks further sends, status STOPPED. (b) Restart Chrome → binding
dies stale, never resurrects. (c) Let the binding expire → all ops
refuse. (d) Kill the native host mid-send → attempt UNCERTAIN,
session stopped, zero re-clicks; reconcile read-only. Exit: every
drill observed working.

**Phase 5 — Long-message decision.** Prefer the Phase 3 capacity:
any text within it goes as ONE draft (`parts_total == 1`). Only if
the receiver is OBSERVED waiting for continuation portions may
`continuation_verified=True` be set; otherwise over-capacity texts
refuse (`continuation_unverified`) — never truncate, never assume.
Test one over-capacity message in whichever mode you authorize and
verify exact in-order reassembly. Exit: mode chosen on evidence.

**Phase 6 — Content check.** Grep extension storage, host stderr,
and daemon logs for a planted unique string sent in Phase 3: it
must appear nowhere (hashes/lengths/counts only). Rollback at any
point: popup STOP → disable/remove the extension → stop the native
host/session.

Exit criteria for the whole pilot: measured selectors/identity/
completion recorded with evidence; background + concurrent use
confirmed without focus/keyboard theft; draft guard, STOP,
navigation, expiry, and uncertain-send paths all observed. Anything
not observed stays `UNVERIFIED` and fails closed.

## Owner controls and pilot gate

Configure the daemon's private `config.toml` with `[relay] transport` set to
`"browser_mcp"` and an explicit `browser_mcp_server` command, or to
`"extension"` with an `extension_socket` path. `[judge]` requires an exact
`provider`, `model`, `max_calls_per_day`, and `timeout_seconds`; the named
provider/model must also have an enabled and verified quota row and the
provider's credential configured through its normal private credential path.
No relay or judge is enabled by default. Restart the daemon after changing
configuration; do not put credentials in the setup JSON, repository, or chat.
The selected judge provider receives the owner's instruction text and each
message it judges; verify that provider's data-use policy first. A local fake
provider test is not evidence of real model quality.

With `[relay]` and `[judge]` configured, an authenticated local owner can
list **candidates** without designating them or sending a message:

```sh
assist relay discover --session-id fresh-session
```

Discovery may be stale and does not prove the tab, window, profile, or site
selectors. Confirm each destination visibly. The extension fallback does not
currently implement tab discovery; use its visible controls. Window-scoped
automatic participation remains unavailable when the host cannot prove it.

Autonomous arming through the daemon requires a new owner attestation for the
exact backend and target tab IDs, origins, and conversation keys. This is the
owner's statement that the supervised pilot below was completed; it is **not**
independent verification, and it must not be claimed before the drills are
actually performed. Automatic addition of untested tabs is refused. Create a
private JSON file with the following shape (all values here are examples; the
false flags deliberately prevent arming):

```json
{
  "session_id": "fresh-session",
  "ttl_seconds": 600,
  "targets": [
    {"tab_id": 101, "origin": "https://arena.ai", "conversation_key": "example-a"},
    {"tab_id": 202, "origin": "https://arena.ai", "conversation_key": "example-b"}
  ],
  "routes": [["example-a", "example-b"]],
  "instructions": {"instruction_id": "owner-plan", "text": "Owner's routing instructions", "clauses": []},
  "pilot_evidence": {
    "owner_attested": false,
    "backend": "browser_mcp",
    "targets": [
      {"tab_id": 101, "origin": "https://arena.ai", "conversation_key": "example-a"},
      {"tab_id": 202, "origin": "https://arena.ai", "conversation_key": "example-b"}
    ],
    "mapping_ready": false,
    "background_readonly_passed": false,
    "draft_preservation_passed": false,
    "supervised_send_passed": false,
    "stop_drill_passed": false,
    "navigation_drill_passed": false,
    "uncertain_send_drill_passed": false,
    "session_stopped": false,
    "uncertain_pending": false
  }
}
```

The pilot target list must exactly match the designated targets, including any
window/profile fields. Set positive flags only after observing each drill on
the selected backend and tabs. The daemon also checks routes, judgment
configuration, bindings, and outstanding recovery state; an attestation does
not override any of those checks. Once the owner has deliberately completed
those checks and approves autonomous forwarding, the commands are:

```sh
chmod 600 /path/to/relay.json
assist relay arm --file /path/to/relay.json --confirm
assist relay status --session-id fresh-session
assist relay stop fresh-session
```

Arming can cause messages to be forwarded automatically. If its response is
lost or times out, **do not retry blindly**: check status and recovery first.
The JSON file must be an owner-private regular file, not a symlink or hard link.

## Owner recovery after interruption

The local owner can inspect persisted relay metadata without connecting a
browser or sending anything:

```sh
assist relay recovery
assist relay recovery --session-id SESSION
```

After stopping any relay still running in this daemon, the owner may freeze a
previous session and classify interrupted attempts:

```sh
assist relay freeze SESSION --confirm
```

Inspect each destination independently. For an incomplete fan-out, the
owner may then acknowledge manual review using the `fanout_id` returned by
recovery:

```sh
assist relay review SESSION FANOUT_ID --confirm
```

This acknowledgement is **not proof of delivery**, does not clear uncertain
receipts, and does not send or resume any part. A fresh relay refuses to arm
while a recorded incomplete fan-out remains unreviewed. `not_recorded` means
only that this store has no batch record; it does not prove a message was not
sent elsewhere. A metadata-only freeze cannot guarantee an immediate Stop in
a separate browser worker, and a busy dispatch guard makes freeze incomplete.
Do not retry an uncertain send blindly. Records created before fan-out
checkpointing have less information. The private metadata includes conversation
identifiers and unsalted hashes, so protect it as sensitive data.

Recovery returns at most 20 fan-outs, batches, and destinations per page.
Follow the `fanouts_next_offset`, `batches_next_offset`, and per-fanout
`destinations_next_offset` values with `--fanout-offset`, `--batch-offset`,
and `--fanout-id FANOUT_ID --destination-offset`, respectively. Offsets are
snapshot hints and can change as data changes. Once a stopped fan-out is
explicitly reviewed, the owner can move it into durable archive and inspect it:

```sh
assist relay archive SESSION FANOUT_ID --confirm
assist relay recovery --session-id SESSION --archived
```

Archiving preserves the record and delivery ledger in the private SQLite
database; it is not a deletion, proof of delivery, or permission to retry.
Archived records no longer count toward the 10,000 active-fan-out cap. The
database can still grow, and no automatic deletion is performed. If a page is
too large, reduce `--limit` and select an individual fan-out. Freeze, review,
and archive can refuse while a coordinator still holds the store lease; wait
for it to drain and retry the owner action, not the message delivery.

A separate whole-coordinator lease prevents cooperating processes using the
same SQLite path from arming simultaneously; it is retained while polling or
a delivery is still in flight. This does not coordinate a different database,
an external browser tool, an uncooperative client, or browser work delayed
outside the process. The database and persistent `.coordinator.lock` and
`.dispatch.lock` files must remain in the same owner-private directory; never
delete or replace them while a process might be using them.

## Not in scope here

No credentials/cookies/profile copies, no remote-debugging exposure,
no real-account sends from any sandbox, no installation or deployment
automation, no watcher (#218) wiring, no coordinator policy (that is
O's `src/assistant/hands/` surface; this seam supplies the
Observation-shaped metadata it requires).
