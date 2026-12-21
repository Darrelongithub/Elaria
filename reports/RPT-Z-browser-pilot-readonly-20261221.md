# RPT-Z — Browser-link pilot readiness: read-only survey + long-message strategy

**Date:** 2026-12-21 · **Lane:** Z · **Base:** `main@7f3211d`
(Phase 2 transport/extension merged via #228) · **Predecessors:**
`reports/RPT-Z-browser-transport-220-20261221.md`,
`reports/RPT-Z-browser-link-223-phase2-20261221.md`

## 1. What this change adds (remaining work for the pilot's first step)

The Phase-2 seam could only be exercised once its guessed selectors
happened to match the real site. This change builds the missing
read-only first step that *measures* the real site before any
binding, draft write, or selector claim:

- **`content_adapter.js` `survey()` (adapter v3)** — owner-clicked,
  popup-only census of candidate shapes: origin, redacted path
  template, conversation-key sources (lengths/fingerprints only),
  busy/login marker counts, message-node attribute shapes (enum
  vocabulary verbatim; stable ids fingerprinted), composer candidates
  (kind + value *length* only), send-button candidates. No message
  text, composer value, raw conversation key, or raw stable id ever
  leaves the page. The only DOM mutation is the pre-existing
  page-instance stamp. No clicks, focus, keys, or writes — enforced
  by construction and by static tests.
- **`service_worker.js` popup `survey` handler** — active-tab only,
  metadata-only audit row. Deliberately **absent from `PORT_OPS`**:
  the daemon/native host cannot trigger a survey of an unattended
  tab, and no binding is required or created (on the real site a
  binding cannot exist until the survey replaces the guessed
  selectors).
- **`popup.html/js`** — Survey button + JSON download; renders
  counts/shapes only, never content.
- **`probe()` extensions** — `composerKind`, `composerEmpty`
  (bool/None, never content), `composerCount`, `sendCount`,
  `messageNodeCount`. The transport uses an explicit
  `composerEmpty is False` snapshot to refuse *before* dispatch;
  the adapter's synchronous in-page guard remains the atomic
  authority for later edits.
- **`survey.py`** — offline assessor (`python -m
  assistant.browser_link.survey assess|compare`): whitelist scrub
  (deny-listed content fields and raw-key fields become
  length+hash shapes), evidence-based candidate detection over
  sampled nodes, and per-fact statuses. A survey alone can only
  reach `candidate`; `owner_confirmed` requires the owner's visual
  confirmation (`--confirm`), and the send/portion gates stay
  blocked regardless. `compare` proves identity stability across
  reloads (same conversation fingerprint, new page instance,
  stable-id overlap) without sharing keys or text.
- **`pilot.py`** — pure phase gates: survey → background read-only →
  draft preservation → supervised single send → failure drills →
  long-message decision. Stopped/uncertain blocks everything.
  `authorize_long_send` maps evidence to transport kwargs.
- **Long-message strategy in `transport.py`** — prefer ONE draft:
  with pilot-measured `single_draft_capacity_chars` evidence
  covering the whole text, the full text is one exact-verified
  draft, one click (`parts_total == 1`), no portion consent and no
  receiver-waiting assumption. Over-capacity text refuses — never
  truncates. The portion fallback keeps the existing consent rule,
  and pilot/real mode (`require_verified_continuation=True`) adds
  the verified-continuation requirement (`continuation_unverified`
  refusal). Defaults preserve fixture/O behavior exactly.

## 2. Coordination with O (interface unchanged)

- Canonical bundle-v1 read rows are untouched; no O-owned file was
  modified (`OwnerScopedRelay`, its `ScopedRelayTransport` protocol,
  and `RelayPolicy` are used read-only).
- `ScopedTabTransport.send()` only gains optional kwargs
  (`single_draft_capacity_chars`, `continuation_verified`,
  `require_verified_continuation`); O's calls are unaffected and
  legacy semantics are regression-tested.
- Proven live: `tests/test_z_browser_survey.py::
  test_o_relay_long_message_gates_and_exact_reassembly` runs the
  actual `OwnerScopedRelay` over the shipped transport — without
  O's continuation authorization a >2000-char relay pauses with
  zero sends; with an explicit protocol it relays ordered portions
  with exact reassembly.
- Coordination point for O after the pilot: measured single-draft
  capacity could later be threaded through `RelayPolicy` so O
  prefers one-draft sends and only falls back to verified
  continuations. Not done here (O-owned surface); the kwargs above
  are the seam it would call.

## 3. Evidence tiers (honest limits)

- **Proven here (fakes only):** survey read-only/content-free
  behavior in real worker+adapter over a fake DOM (24 harness
  scenarios); survey assessment/privacy/gates in Python;
  single-draft one-click exact delivery, capacity refusal,
  continuation verification gate, uncertain-never-retried, draft
  preservation (probe pre-check + adapter guard + stop semantics),
  STOP/navigation blocking; O relay coordination above.
- **Sandbox limitation:** this environment has no `pytest` and the
  task forbids installs, so suites were executed with a minimal
  local harness in `/tmp` (fixture/`tmp_path`/`monkeypatch`/
  parametrize emulation) — reviewer should re-run under real pytest
  on the owner environment:
  `PYTHONPATH=src pytest tests/test_z_browser_link.py
  tests/test_z_browser_transport.py tests/test_z_browser_survey.py
  tests/test_o_orchestrator.py tests/test_o_coordinator.py`.
  Counts via the shim: link 32 passed, transport 69 passed/1 skip,
  survey 24 passed, O orchestrator+coordinator 82 passed; Node
  harness 24/24 ALL PASS.
- **Still UNVERIFIED (owner pilot, not executed):** real Arena
  origin/host pattern and every selector/mark in `CONFIG`; whether
  the real composer is textarea/input/contenteditable (the adapter
  refuses contenteditable writes — a survey finding of
  contenteditable is a recorded blocker, not something to guess
  around); framework acceptance of programmatic values; stable-id/
  role/completion semantics on real nodes; scripting into
  background/discarded tabs; IME/async framework draft rewrites;
  receiver continuation behavior; native-host registration on the
  owner's Chrome; platform terms for automation of the owner's own
  session. No real browser, account, profile, installation, or live
  message was touched by this change.

## 4. Actionable pilot procedure

`browser/elaria-arena-link/README.md` now carries the phased
procedure (Phase 0 read-only survey with exact offline commands →
Phase 1 background/concurrent read-only → Phase 2 draft
preservation → Phase 3 supervised send + capacity measurement →
Phase 4 STOP/navigation/expiry/host-kill drills → Phase 5
long-message decision → Phase 6 content grep), each with exit
criteria. Rollback at any point: popup STOP, disable/remove the
extension, stop the native host/session.

## 5. Ownership

Touched paths are all Z-owned: `browser/elaria-arena-link/**`,
`src/assistant/browser_link/**`, `tests/test_z_browser_survey.py`,
this report. No O/K/H/E-owned files, no installs, no live sends.
