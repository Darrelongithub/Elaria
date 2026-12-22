# RPT-Z — Arena browser link, Phase 2 (issue #223; lane #226)

**Date:** 2026-12-21 · **Lane:** Z · **Base:** `origin/main@530618b`
(O's coordinator core #219 merged via #221) · **Predecessor:**
`reports/RPT-Z-browser-transport-220-20261221.md` (merged via #222)

## 1. What was built

A runnable local Chrome-extension + native-host transport seam in the
two Z-owned paths mapped by PR #224 — not a report/mock:

- `browser/elaria-arena-link/` — MV3 extension: `manifest.json`
  (least-privilege: `scripting`, `storage`, `nativeMessaging`;
  single-origin host permission), `content_adapter.js` (probe /
  cursor read / draft-verified single-click send; no focus, no keys,
  no contenteditable), `service_worker.js` (binding registry,
  monotonic stop latch, attempt ledger, metadata-only audit ring,
  binding-scoped port ops, ack-loss → UNCERTAIN), `popup.html/js`
  (designate current tab / STOP / status, no message content),
  `test/fake_page_harness.js` (fake-DOM + `chrome.*` stub harness),
  `README.md` (layout, session lifecycle, pilot design).
- `src/assistant/browser_link/` — Python seam: `contract.py`
  (caps, text/portion rules, lossless code-point-safe splitter,
  host-error taxonomy, `BrowserHost` Protocol),
  `transport.py` (the #222 policy: trusted-storage identity
  validation, write-ahead attempt/batch ledgers, complete-scan
  readback, ambiguity → UNCERTAIN + stop, ordered portions with
  logical-batch reservation, `batch_status()`, restart recovery,
  hash-only audit), `framing.py` (8 MiB-capped length-prefixed JSON),
  `native_host.py` (Chrome-launched relay `com.elaria.arena_link`
  plus 0600 Unix-socket daemon channel), `__init__.py`.
- `tests/test_z_browser_link.py` (14 tests) — transport behavior
  against fake pages, framing caps, a full native-host relay
  round-trip over a real socketpair + Unix socket (including
  ack-loss reconciliation and popup-style stop latch), manifest
  least-privilege, no-focus/no-web-storage static guards,
  `node --check` + harness execution.

## 2. Evidence tiers (honest limits)

- **Proven here (fake only):** all extension/transport logic,
  relay framing/routing, stop/expiry/stale/identity paths, portional
  and batch semantics, ack-loss recovery, metadata fail-closed
  fields. `node test/fake_page_harness.js` → 12/12 PASS.
  `pytest tests/test_z_browser_link.py tests/test_z_browser_transport.py`
  → 83 passed, 1 skipped (presence-only probe; no Chrome in sandbox).
- **Not proven anywhere:** anything about the real Arena site or real
  Chrome. The sandbox has no browser; no real page, account, profile,
  or live send was touched.
- **UNVERIFIED placeholders (fail closed):** manifest host pattern
  `https://arena.ai/*`; every selector/mark in `CONFIG`; message
  node identity and stability; streaming/login markers; framework
  input behavior; background/discarded-tab scripting; SW wake
  semantics; `storage.session` availability; native-host registration
  on the owner's Fedora Chrome; platform terms for automation.

## 3. Contract alignment with O's coordinator (#219)

Read `src/assistant/hands/core.py` before writing the seam. The
transport's reads now emit exactly the fields O's `observe()` requires
and never defaults them: `metadata_verified`/`identity_stable` are
computed from adapter evidence (stable DOM id + known speaker +
typed completion), `speaker` stays `None` when unknown, echo
attribution comes from confirmed ledger nodes. `TabBinding` carries
the page-instance identity the coordinator's restart/stale rules
need. Anything beyond that (policy, claims, relay proposals) stays
O's surface — this lane implements against the shared protocol only.

## 4. Safety invariants carried over from #220 reviews

Post-cursor-only readback with complete-scan precedence; older or
identical pre-existing messages never confirm; ambiguous identity
(≥2 candidates or concurrent manual own-send) → UNCERTAIN + session
stop; forged/extended expiry rejected against the trusted stored
binding; logical batch reserved before part 1 so changed-content
reuse is refused; incomplete batch ≠ complete request
(`batch_status().complete` only on full confirmation); lost ack →
read-only reconciliation, never a second click; stop latch monotonic
across concurrent snapshots; expiry enforced from the stored value;
ambiguous identity stops rather than retries. No message content in
logs/telemetry at any layer (sha256 prefixes, lengths, counts).

## 5. Pilot

`browser/elaria-arena-link/README.md` contains the explicit
owner-supervised laptop pilot (test profile → read-only site mapping
→ background-tab check → single supervised send → failure drills →
content grep). It is **designed, not executed**, per #226: the owner
runs it on their laptop with the real site; sandbox evidence cannot
substitute.

## 6. Verification commands

```bash
node --check browser/elaria-arena-link/*.js
node browser/elaria-arena-link/test/fake_page_harness.js      # 12/12
PYTHONPATH=src pytest tests/test_z_browser_link.py tests/test_z_browser_transport.py -q
ruff check src/assistant/browser_link tests/test_z_browser_link.py
```

## 7. Open items for review

1. Host pattern + selectors stay placeholders until the pilot;
   manager may wish to narrow the pilot's first step (read-only
   mapping) into its own checkpoint before any send is attempted.
2. Native messaging needs an owner-side host registration step
   (documented in the README); if the manager prefers, a loopback
   variant could be added behind the same `BrowserHost` seam — not
   built here to keep the remote-debugging surface at zero.
3. Integration with O's coordinator runtime is still fixture-side on
   both lanes; wiring `ScopedTabTransport` reads into
   `Coordinator.observe()` is a joint follow-up once the pilot
   supplies real metadata semantics.

## 8. Review round — PR #228 comment 7920029488 (manager repros)

The manager reproduced six cross-layer/runtime gaps against `bb68be8`
(kept open; no install, no live sends). All six are fixed in this
lane; item 7 (long-message/pilot discipline) is stated explicitly
below. Where this section differs from §§1–7 above, this section
supersedes it.

1. **Schema aligned with O (single vocabulary).** `transport.read()`
   now emits exactly the row contract O's coordinator requires
   (`_valid_row` in O's #227 branch): `node_id`, `text`, `role`
   (`assistant`/`own`/`None`), `role_verified`, `identity_stable`,
   `complete`, `completion_state`, `truncated`, `relay_echo`.
   `speaker`/`metadata_verified` are gone. Missing evidence → `None`/
   `False`, never verified. Proven together: `tests/test_z_browser_link.py`
   mirrors O's `_valid_row` predicates field-by-field and bridges
   shipped transport rows into the shipped `Coordinator.observe()` →
   single-use `claim_send` → shipped `transport.send` → `send_result`
   (`test_shipped_coordinator_bridge_relays_exactly_once`, plus refusal
   and streaming-wait cases). `OwnerScopedRelay` itself lands with
   O's #227 (not yet on `main`); `ScopedTabTransport` already
   implements its `ScopedRelayTransport` protocol methods, so that
   merge needs no Z-side change.
2. **Adapter loading implemented.** The worker ping-verifies
   (`VERSION`) or injects `content_adapter.js` via
   `chrome.scripting` files injection before every page interaction —
   never preloaded by any harness. The rewritten Node harness runs
   worker and page in SEPARATE vm contexts and proves: on-demand load,
   injection-denied → typed `adapter_unavailable`, navigation/replaced
   page → `stale_page`/identity refusal with zero clicks, worker
   restart with surviving storage. The adapter stays out of the
   manifest as a static content script by design (no code in
   non-designated tabs); files injection into designated tabs only is
   the loading mechanism — flagged here for manager confirmation.
3. **Native messaging connected end to end.** The worker owns ONE
   persistent `connectNative` port (host requests arrive on its
   `onMessage`; the fabricated `runtime.onConnect` channel is deleted;
   the popup never touches the port). Disconnect → bounded-backoff
   reconnect. The pytest bridge E2E drives the REAL chain
   (transport → Unix socket → native-host subprocess → framed stdio →
   real `service_worker.js` → real injection → real adapter → fake
   page in a separate VM), including a held-probe timeout (host
   request timeout → fail-closed read) and a **host kill/restart**
   substep after which a fresh session designates, sends, and STOPs
   cleanly. No debugger, credentials, cookies, or profile access
   anywhere.
4. **Stop/Send race fixed + regression.** Stop latches synchronously
   (memory + generation) on entry, sets a page-side generation flag,
   and persists monotonically WITHOUT queueing behind an in-flight
   send (the queue-behind-send wait was itself part of the bug).
   Sends re-check latch+generation immediately before dispatch, and
   the injected compose call re-checks the page flag synchronously
   before clicking. Harness regression (manager's arrangement: popup
   STOP processed while compose dispatch is held) → **0 clicks**;
   the after-click variant surfaces `stoppedDuringFlight` and the
   transport lands UNCERTAIN, never retried
   (`test_stop_during_dispatch_is_uncertain_and_never_retried`).
5. **Completion/identity evidence hardened.** `complete=true` now
   requires the positive node marker (`data-complete="true"`) AND no
   page-level busy marker; the manager's exact repro (global
   `aria-busy`, unmarked node) yields `complete=false`,
   `completion_state="unknown"`. Cursor `node_id`s are
   WeakMap-assigned per DOM node and used for pagination ONLY;
   `identity_stable` requires a DOM attribute id (`data-message-id`).
   Index-based identity is gone. Covered by harness checks 3–5.
6. **Local socket hardened.** No unconditional unlink: binding refuses
   non-socket paths, other users' files, and live sockets, and only
   ever removes its own stale socket (inode-checked). No `/tmp`
   fallback: `XDG_RUNTIME_DIR` required (exit 2 otherwise; env
   override must still pass parent checks). Parent dir must be
   euid-owned mode 0700; socket created under umask 077; chmod 0600
   verified (failure → fatal + cleanup); peers verified via
   SO_PEERCRED. Tests use private tmp dirs and cover each refusal.
7. **Long messages / pilot discipline (unchanged posture, now
   explicit).** One exact-verified draft + one send is the only
   default; portions require explicit consent (coordinator
   continuation protocol — O gates this in its policy) and never
   assume the receiving AI waits. Real Arena selectors, completion
   signals, background-tab behavior, and send confirmation remain
   UNVERIFIED; the README pilot is concise, supervised, test-account
   first, and was not executed.

**Verification (this round):** Node harness 16/16 PASS (separate
worker/page worlds, real injection, race + completion repros);
`pytest tests/test_z_browser_link.py tests/test_z_browser_transport.py`
→ 101 passed / 1 presence-only skip; O suite
`tests/test_o_coordinator.py` → 48 passed (untouched, read-only run);
ruff clean. Bridge E2E passed 3 consecutive runs (~3.3 s each).

## 9. Addendum — round 2 (PR #228 review 7922191550)

The manager's combined run (O `c5ec6c9` + Z `5598591`) failed 6 tests
on schema direction and 1 intermittently on Stop classification. O
then advanced to `126840a`, which further tightens `_valid_row`
(`completion_state` consistency, explicit unknown handling). Round 2
aligns to the canonical bundle-v1 public schema as confirmed against
O's actual final code — the actual coordinator was run over the
shipped transport, not mirrored predicates.

1. **Public rows normalized to bundle v1 at the transport boundary.**
   `ScopedTabTransport.read()` now emits exactly:
   `node_id` (cursor only), `message_id` (stable or None), `text`,
   `speaker` (`assistant`/`owner`/`user`/None), `metadata_verified`,
   `identity_stable`, `completion_state`
   (`complete`/`streaming`/`unknown`), consistent `complete` bool
   (`complete == (completion_state == "complete")`), `state`
   (`ready`/`streaming`), `truncated`, `relay_echo`. The page adapter
   keeps internal role vocabulary (`role`/`roleVerified`); the
   transport maps `assistant`→`assistant`, `own`→`owner`, relay-echo
   own-ness from the ledger (unless the page positively attributes
   the node to the assistant → unverified).
   `metadata_verified` bundles speaker verification, stable identity,
   AND determinate completion evidence: unknown completion fails
   closed (unverified → coordinator pauses), known-streaming waits.
   Positive completion evidence and stable identity are never
   weakened. An exact-key-set assertion guards against drift.
2. **Pre-dispatch refusals are provably distinct from UNCERTAIN.**
   The worker flags refusals decided before any injection
   (`preDispatch: true` on binding/latch refusals); the native host
   maps this to a new `PreDispatchRefused` (contract.py, exported);
   the transport classifies it clean STOPPED with zero clicks —
   never UNCERTAIN. This removes the manager-observed
   `host_error:owner_stop` → UNCERTAIN misclassification when STOP
   lands after the transport's local event drain but before dispatch.
3. **`stoppedDuringFlight` is now consumed by the transport.**
   Previously a click that raced STOP could be readback-CONFIRMED.
   Now: clicked + stoppedDuringFlight → ledger UNCERTAIN
   (`stopped_during_flight`), stop mirrored locally, never confirmed,
   never retried. Readback polling also drains host stop events each
   iteration so a mid-readback STOP flips UNCERTAIN, never CONFIRMED.
4. **Per-session page stop generations (bug found by the new test).**
   The page-side stop flag was a single global while worker
   generations are per-session: after stopping session A (gen 1) on a
   tab, fresh session B (gen 0) could never dispatch to that tab.
   The flag is now a sessionId→generation map
   (`__elariaStopGenerations`); the adapter checks its own session's
   entry. Stopping A no longer blocks B; B's in-flight compose still
   refuses pre-click if B itself stops.
5. **Shared fixture API restored/updated.** `FakePage.seed(speaker,
   text, *, message_id=..., complete_state="complete"|"streaming"|
   "unknown")` with live-mutable stored `speaker`/`complete_state`
   dicts (legacy `complete=` kwarg kept as a sentinel-guarded alias);
   `click_count`/`drop_send` unchanged. This is the API O's combined
   tests import and drive.
6. **Intermittent Stop test de-raced by construction.** The bridge
   E2E now has three synchronized phases, each proven by click count
   and no-retry:
   - **A** STOP fully processed before dispatch → clean STOPPED
     (pre-dispatch proof), clicks unchanged.
   - **B1** STOP while the compose is held in the page queue
     (harness `composeEntered` signal, not timing) → adapter
     generation guard refuses pre-click → REFUSED
     (`session_stopped_in_page`), clicks unchanged; reattempt STOPPED.
   - **B2** STOP after the click executed but before the worker
     evaluates the outcome (`armStopAfterCompose` one-shot hook,
     mirroring the Node scenario) → exactly one click, UNCERTAIN
     (`stopped_during_flight`); subsequent send STOPPED, clicks frozen.
   Bridge E2E passed 6/6 isolated runs plus suite runs.

**Verification (this round):** Node harness 16/16 PASS;
`pytest tests/test_z_browser_link.py tests/test_z_browser_transport.py`
→ 98 passed / 2 skipped (real-relay guard + Chrome-presence probe);
main-tree `tests/test_o_coordinator.py` → 48 passed; **overlay run
with the ACTUAL O coordinator (PR #227 head `126840a`) over the
shipped Z transport** (O's `core.py` + `test_o_orchestrator.py` in a
temp tree, Z files unmodified): **133 passed / 1 skipped** — the
previously-skipped guarded test `test_real_owner_scoped_relay_
over_shipped_transport` now runs the real `OwnerScopedRelay` for
real. Ruff clean. Real Arena selectors/completion/background-tab
behavior/send confirmation remain UNVERIFIED (no browser in this
environment; owner-supervised pilot still required, still not
executed). PR #228 stays open; no merge, no live sends.

## 10. Addendum — round 3 (PR #228 review 7922650053)

Manager's independent final check (O `126840a` + Z `dfd71d4`: 417
passed / 1 skip; Node 16/16; bridge 8/8 repeats) reproduced a
concurrent-owner safety failure in the shipped worker+adapter: with
`UNSENT OWNER DRAFT` in the designated tab's textarea, a relay send
returned `clicked:true`, submitted the automated text, and destroyed
the owner draft. `composeAndSend` overwrote the composer without
requiring it to be empty. O #227 has since merged to main
(`564aaa9`); this branch merged `origin/main` first (clean, disjoint
paths), so the combined tree is now in-repo.

**Fix (in-lane, adapter + transport):**

1. **Owner-draft guard in `composeAndSend`.** Immediately before the
   write, the adapter requires the composer value to be exactly
   `""`. ANY existing content — owner draft, whitespace-only, or
   text identical to ours (e.g. leftover from a crashed attempt) —
   refuses with `composer_not_empty` without touching the composer:
   never overwritten, never submitted. The post-write exact verify
   (`draft_mismatch`) already refused clicks when a written draft
   did not stick; it is unchanged.
2. **Defined atomicity boundary.** Empty-check → write → verify →
   click all run synchronously inside one page task, so no owner
   input task can interleave between them. Edits made during
   earlier async stages (queue/probe/injection) are caught by the
   in-page check at the last possible moment. Framework handlers
   fired synchronously by our own `input` event are covered by the
   post-write exact-content verify. IME composition state and
   framework async rewrites after the verify remain real-site
   unknowns (pilot items, below).
3. **Transport stop/pause semantics.** On `composer_not_empty` or
   `draft_mismatch` the attempt is REFUSED (no click) and the
   transport stops the session: no automatic retry into a draft the
   owner is writing, even after the draft is cleared — resuming is
   a human re-designation decision.
4. **Content-free reporting (proven).** Refusals carry reason codes
   only. Tests assert the draft string appears in neither the
   adapter reply, the transport outcome, `status()`, nor stored
   ledger/audit state.

**Coverage (real worker + injected adapter over fake DOM):**

- Node harness (now 20 scenarios): pre-existing draft preserved +
  never submitted + content-free reply + fresh-attempt success
  after owner clears; whitespace-only draft blocks and is preserved
  verbatim; owner edit during held compose dispatch caught in-page;
  corrupt-draft mismatch refuses the click.
- Python transport-level: refusal preserves draft, stops session,
  no retry after clear; whitespace variant; mismatch variant stops.
- Bridge E2E Phase C over the full real chain (socket → native host
  → worker → injected adapter → fake page): REFUSED
  `composer_not_empty`, clicks frozen, draft preserved verbatim in
  snapshot, content-free storage asserted, cleared-draft send still
  STOPPED.

**Verification (this round):** Node harness **20/20 PASS**; merged
tree suites `test_z_browser_link.py` + `test_z_browser_transport.py`
+ `test_o_orchestrator.py` (now on main) + `test_o_coordinator.py` →
**183 passed / 1 skipped** (Chrome-presence probe only; the
real-relay test now runs unguarded against main's `OwnerScopedRelay`
— skip count dropped accordingly); bridge E2E 3/3 isolated repeats;
ruff clean.

**Still UNVERIFIED (owner-supervised pilot, not executed):** whether
real Arena ever leaves whitespace/fixtures in the composer (a
whitespace fixture would make the guard refuse every send — safe but
availability-blocking; pilot step 5 now includes the draft-guard
check); IME composition behavior; framework async draft rewrites;
background-tab usability while the owner keeps typing in the
designated conversation — the guard makes concurrent use safe
(refuse + stop), not seamless. PR #228 stays open; no merge, no
activation, no real sends.
