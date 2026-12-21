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
