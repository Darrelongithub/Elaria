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

## 6. Addendum — review round (PR #230 comment 7924022285)

Manager's independent fake-only review (480 passed combined) found
four defects; all fixed here. This section supersedes §§1–3 where
they differ.

1. **Survey content-freedom hardened (allowlist, both layers).**
   The adapter no longer exports button text verbatim (length +
   fingerprint only — a button can carry a private conversation
   title), exports attribute values verbatim only from a strict
   structural enum allowlist (`true/false/assistant/owner/user/ai/
   human`), collapses non-allowlisted path segments to
   `<segment>`, and reports only the query-parameter *count*.
   `scrub_survey_report` is now a strict schema REBUILD: unknown
   keys dropped at every level, hostile/unhashable/mistyped fields
   neutralised, verbatim strings only as allowlisted vocabulary.
   Hostile canaries (button title, slug-shaped attribute, private
   path segment, query names, nested malformed extras) are tested
   at the JS source (worker+popup payload+audit storage), and in
   Python scrub/assess/compare output — none survive.
2. **PilotEvidence fails closed on type.** All ten flags must be
   literal bools (string `"false"` raises `TypeError` at
   construction). `authorize_long_send` now authorizes ONLY at
   `pilot_complete_for_single_draft` — never at the supervised-send
   phase or earlier.
3. **O interface coordinated exactly.** `require_verified_continuation`
   now defaults **True**: consent alone never multi-sends. Because
   O's `OwnerScopedRelay` passes only `portion_consent`, pilot
   setup registers measured evidence per destination binding via
   the new `register_long_message_evidence(binding, *,
   single_draft_capacity_chars=…, continuation_verified=…)`
   (fingerprint-bound to the immutable binding incl. expiry;
   re-validated on registration; dies with binding/stop). Proven
   with the actual coordinator over the shipped transport: no
   evidence → O pauses, zero sends; evidence on the source binding
   → still zero sends; destination capacity registered → ONE
   click, one exact message; destination continuation registered →
   ordered portions, exact join. **Known intended break:**
   on current main, O's
   `test_combined_z_transport_preserves_long_unicode_with_owner_continuation`
   (consent-only portions) now fails closed — O-side adaptation is
   one registration call in its `z_world` harness after relay
   start (or passing evidence kwargs in a future O revision).
   Everything else in the O suites passes unchanged.
4. **Readback >cap and scan honesty.** Adapter readback no longer
   slices at 20,000 UTF-16 units: full exact text to a
   1,000,000-unit cap, `truncated` beyond it (plus `textLength`).
   `MAX_MESSAGE_CHARS` aligned to 200,000 code points; transport
   marks over-cap rows truncated itself. `_scan_candidates` skips
   truncated rows (never confirmation evidence) and returns
   incomplete on 20-page cap exhaustion (later duplicates cannot
   be ruled out). Sends whose worst-case UTF-16 length exceeds the
   readback cap refuse BEFORE dispatch (`readback_cap_exceeded`;
   unreachable at current caps — defense if they move). An attempt
   that already clicked still lands UNCERTAIN with no retry: a
   20,001-char single draft with capacity 30,000 now CONFIRMS
   through the real worker/adapter bridge (Phase E2E-F) that
   previously timed out, and an 11,000-rocket (22,000-unit) draft
   reads back exact/untruncated in the Node harness.

Verification (this round): Node harness 26/26; Python via the
local shim (no pytest in sandbox): survey 32 passed, link 32
(incl. bridge E2E Phases A–F), transport-mirror 69/1skip,
O coordinator 48, O orchestrator 33/1 — the single failure is the
intended-break O test in item 3 (expected `processed`, now paused
fail-closed with zero sends). Real pytest re-run still requested.

## 7. Addendum — final review round (PR #230, second owner review)

Two blockers addressed; no live survey/sends, extension still not
activated, nothing has run against real Arena/Chrome/an account.

1. **Single explicit O/Z evidence contract.** The transport now
   exposes (a) `long_message_evidence(binding)` — a read-only,
   per-destination query returning that binding's registered
   pilot evidence (capacity / continuation_verified / expiry /
   session_stopped), fail-closed when absent, fingerprint-
   mismatched, expired, or stopped, with the fingerprint checked
   against both the stored and the presented binding; and (b) the
   aggregate attributes O's coordinator reads pre-send —
   `single_draft_max_chars` (unset + no live evidence = 2000,
   matching O's absent-attribute default; set-but-invalid = 0,
   trust nothing; otherwise the minimum live registered capacity)
   and `continuation_verified` (literal `True` only) — both
   derived from the live per-binding registry (expiry- and
   stop-aware) with optional transport-level declarations honored
   at dispatch. Dispatch re-checks evidence for the actual
   destination binding, so the aggregate can never mint evidence
   for the wrong tab; one-draft receipts still require
   `parts_total == 1`. Contract documented in `contract.py`
   (`ScopedTabTransport` docstring) and the extension README.
2. **Readback scan taints instead of skipping.** `_scan_candidates`
   no longer drops truncated rows silently and treats the scan as
   complete. A truncated own-side/unknown-side row taints the scan
   (`scan_truncated_row`); a hash-matching row that is not a fully
   verified own-side candidate (identity-stable, completion
   `complete`, metadata-verified) and not a fully verified
   assistant duplicate taints it too (`scan_unverified_candidate`)
   — covering `messageId=None`, `complete_state="unknown"`,
   streaming, unknown speaker, and unverified metadata. Tainted
   scans poll to the deadline and land UNCERTAIN (never retried
   after the click); page-cap exhaustion was already incomplete.

Verification (local, fakes only): Z suites 40 survey + 32 link +
69 transport passed / 1 skipped; Node harness 26/26. Combined
tree (O branch `origin/arena/22413494-elaria` + this branch's
transport/contract/__init__/pilot/survey/extension overlaid):
O coordinator 48, orchestrator 35, judgment 46, injection/typing/
uinput/mouse green — including the combined long-message tests
that failed in the reviewer's run (`..._registered_capacity...`,
`..._with_owner_continuation`, `..._without_verified_continuation`)
— plus Z suites green (one shim-only log-handler ordering artifact
in a uinput test that passes in isolation; real pytest requested).

## 8. Addendum — third review round (PR #230, Z e6d35b7 + O f3eaa8f)

Reviewer combined run at Z `e6d35b7` + O `f3eaa8f`: 497 passed,
13 failed. Prior false-confirmation repros confirmed fixed
(UNCERTAIN after one click). Two remaining items, both addressed
here; still no live survey/sends, extension not activated.

1. **Evidence return shape aligned to O's exact validation.**
   O's coordinator now queries `long_message_evidence(binding)`
   per destination and validates `binding_id`, `session_id`,
   `tab_id`, `conversation_key`, `expires_at` (finite, unexpired,
   equal to the binding's), `single_draft_capacity_chars`
   (None or int in [1, 200000]), and literal-bool
   `continuation_verified`. My previous dict lacked the identity
   fields → every message paused `long_evidence_unverified`. The
   getter now returns `None` for absent/mismatched/expired/stopped
   evidence (absence = conservative 2000 default, continuation
   unverified — matching O's semantics and expected pause
   details), else exactly the seven-field dict with identity from
   the trusted STORED binding record; the presented binding's
   fingerprint must match the registered one or the answer is
   `None` (forged/extended copies get nothing).
2. **Global override bypass removed.** The transport-level
   `continuation_verified` / `single_draft_max_chars` setters and
   their consultation at dispatch are gone. The aggregate
   properties are now read-only diagnostics derived solely from
   live per-binding registry entries (assignment raises
   AttributeError); `send()` consults only explicit per-call
   kwargs (direct Z callers; O never passes them) and the
   destination binding's own registry entry. Consent alone never
   authorizes portions. Regressions: reviewer's exact repro
   (attempted global set + consent-only 3000-char send) refuses
   pre-dispatch with zero clicks; evidence on the wrong binding
   refuses; registered `continuation_verified=False` (explicitly
   unverified receiver) refuses portions despite consent.

Verification (fakes only): Z suites 41 + 32 + 69 passed / 1
skipped; Node harness 26/26. Combined tree at exact heads (O
`f3eaa8f` + this branch overlaid) under the local runner: O
coordinator+orchestrator 84 passed with the single failure being
O's obsolete `assert not callable(getattr(transport,
"long_message_evidence", None))` in
`test_combined_z_transport_refuses_long_message_without_verified_continuation`
— flagged by the reviewer as needing an O-side update; with only
that line neutralized in a throwaway copy the test passes
(paused `continuation_unverified`, zero clicks). O
judgment/injection/typing/mouse/uinput green (one shim-only
log-handler ordering artifact, passes in isolation); the other
combined long-message tests (owner continuation portions,
registered-capacity one-click, wrong-binding blocked) pass; Z
suites pass in the combined tree (142/1skip). Real pytest re-run
at the exact new heads requested.

## 9. Addendum — fourth review round: known capacity < 2000 enforced (Z 1bf2212 + O 1ba8885)

Reviewer repro at Z `bb94f9b` + O `1ba8885`:
`register_long_message_evidence(binding, single_draft_capacity_chars=1000)`
then `send(binding, "x"*1500)` CONFIRMED with one click — over the
measured capacity. Root cause on the Z side: over-capacity text fell
into `split_portions(text)` at the fixed 2000 size, producing a
single 1500-char "portion", and the consent/continuation gates only
applied when there was more than one portion.

**Z fix (`ScopedTabTransport.send`)**: a known per-destination
capacity (registry or kwarg) is now enforced before EVERY dispatch:
fits → one draft (`parts_total == 1`); over capacity → ordered
portions sized at the VERIFIED capacity (not 2000), only with
explicit portion consent AND verified continuation — otherwise
REFUSED pre-dispatch (`portion_consent_required` /
`continuation_unverified`), zero clicks, never truncated. Unknown
capacity keeps the conservative 2000-portion semantics. The O-side
decision at `1ba8885` still short-circuits `text_len <= 2000` before
querying evidence; Z enforcement fails safe underneath it
(coordinator pauses on the refused receipt, zero clicks) — but for
clean coordinated semantics O should query evidence first when a
getter exists (absence → 2000 default; present capacity → enforce,
including <2000). Precisely specified on PR #229; proven as a
throwaway diagnostic below (NOT committed to either branch).

Tests added: direct-transport boundaries at capacity 1000
(1000 fit / 1001 / 1500 / 2000 refusals with zero clicks; verified
portions sized ≤1000 with exact reassembly incl. exactly-2000 →
2×1000; consent-without-verification refuses; kwarg capacity
enforced; astral 🚀 boundaries never halved/truncated;
per-destination non-borrowing) and a new Z-owned combined file
`tests/test_z_o_coordinator_capacity.py` driving the actual
OwnerScopedRelay over the actual transport (fit one-click,
over-capacity/no-continuation zero clicks, over-capacity/verified
safety invariant, wrong binding, astral, Stop, stale page,
uncertain send exactly one click never retried).

Verification at exact heads (O `1ba8885` + Z `1bf2212`, local
runner, fakes only): O coordinator+orchestrator + Z combined
capacity 93 passed; O judgment/injection/typing/mouse/uinput 111
passed (1 shim-only log-handler ordering artifact, passes in
isolation); Z suites in combined tree 148 passed / 1 skipped;
standalone Z 156 passed / 1 skipped; Node harness 26/26.
Diagnostic (throwaway O copy with only the ≤2000 pre-query
short-circuit removed): Z combined capacity + O orchestrator 45/45
— verified-continuation portions then process end-to-end at
≤1000 chars each through the coordinator decision. Real pytest
re-run at the exact SHAs requested. No merge, no live sends, no
real Arena/Chrome/account contact; extension still not activated.

## 10. Addendum — fifth review round: single deterministic portion plan (Z 86219ed + O 85490e8)

Reviewer repro at O `85490e8` + Z `80bf828`: destination capacity
1000, verified continuation, text `("x"*600+"\n")*3 + "y"*197`
(2000 chars). Z's newline-preferring split CONFIRMED 3 pieces
[601,601,798]; O's receipt expected ceil(2000/1000)=2 and paused
`portion_evidence_invalid` AFTER successful dispatch, stopping
the session. Fix: one deterministic pre-dispatch plan/receipt
contract — no per-side splitter divergence.

**Z change (`contract.py` + `transport.py`, Z-owned only):**
`split_portions` is now fixed-size code-point slices (count ==
ceil(len/cap) exactly; astral-safe; exact join). New exported
`portion_plan(text, capacity)` is THE plan: known capacity
covering the text → `[text]`; else fixed-size pieces at
`portion_size(capacity) = min(capacity, 2000)` (unknown → 2000);
invalid capacity raises. `send()` dispatches exactly
`portion_plan(...)` in all paths (single-fit / known-capacity /
unknown merged onto the plan; gates unchanged: >1 piece needs
consent + verified continuation, refused pre-click otherwise) and
reports `parts_total == len(plan)`. The mirror transport in
`test_z_browser_transport.py` was aligned to the same fixed-size
split. O's committed ceil formula at `85490e8` is now provably
identical to len(plan) (property-tested in-tree over texts ×
capacities incl. frequent newlines and astral), so no O change is
required for agreement; O may equivalently call `portion_plan`
directly (diagnostic below). Per-part proof is not weakened:
receipts still require attempt identity, complete
parts_confirmed == parts_total, exact expected count, and any
uncertain/interrupted send stops without retry — an
already-dispatched send is never inferred not to have occurred
(the receipt pause, if it ever fires, is fail-safe, and with the
shared plan it no longer fires on plan-conformant dispatch).

Regressions: plan identity/count property over 7 texts × 6
capacities (None/1/7/1000/2000/8000); reviewer exact case direct
(2×1000 chunks, 2 clicks, exact) and combined through the actual
coordinator (processed, receipt matches); frequent newlines
direct + combined; extreme capacities 1 (["a","b"]) and 2000
(2×2000) direct; capacity-1 reverse direction combined (B→A);
no-continuation zero-click cases from round 4 unchanged.

Verification at exact heads (O `85490e8` + Z `86219ed`, local
runner, fakes only): O coordinator+orchestrator + Z combined
capacity 100 passed (reviewer case strictly processed through the
actual coordinator); O judgment/injection/typing/mouse/uinput 121
passed (1 shim-only ordering artifact, passes in isolation); Z
suites combined 151 passed / 1 skipped; standalone Z 162 passed /
1 skipped; Node 26/26. Labeled diagnostic (throwaway O copy
deriving expected_parts from the literal shared `portion_plan`
import instead of ceil): combined capacity + orchestrator 52/52.
Real pytest re-run at exact SHAs requested. No merge, no live
sends, no real Arena/Chrome/account contact.

## 11. Addendum — Browser MCP integration behind the transport seam

Direction (owner, superseding two-tab/per-message constraints for
this surface): Elaria may access all existing tabs, open new tabs,
the owner may designate a working window, and the owner explicitly
arms/stops the session. The existing custom extension/native-host
link remains the fallback; nothing here weakens its gates or the
pinned `portion_plan` semantics (§10, Z `52e945c` unchanged).

Candidate pinned for source inspection only: `browsermcp/mcp` at
`5ea4d2234abb824346f465eed713277f75ed6e2a` (`@browsermcp/mcp`
2.5.0, extension-core 2.0.0; Node >=24, pnpm 12.9.1; runtime deps
`@modelcontextprotocol/sdk ^1.32.1`, `commander`, `playwright-core
1.65.0`, `ws`, `zod`). No package was installed, built, or run in
this sandbox; no real extension, Chrome, Arena, or account was
contacted. There was no pre-existing Elaria MCP client, so a
minimal one was added.

What was built (Z-owned, additive):

- `contract.py`: `TabInfo` / `BrowserInfo` (stable
  profile/window/tab identity fields with explicit uncertainty:
  `window_id=None`, `window_known=False`, `url_truncated` at the
  engine's 120-char cap) and the optional `TabManagingHost`
  protocol (`list_tabs`, `list_browsers`, `open_tab`,
  `select_tab`, `designate_window`).
- `mcp_client.py`: minimal synchronous MCP stdio client
  (newline-delimited JSON-RPC, `initialize` with client name
  `elaria` — which pins the daemon-side session/tab group —,
  `tools/list`, `tools/call` for the single `browser` tool).
- `browser_mcp_host.py`: `BrowserMcpHost` implementing
  `BrowserHost` + `TabManagingHost` over a fakeable tool client.
  Reads are exact: per-row code-point slices (B64 transport)
  with per-slice revalidation of total code points, UTF-16
  units, UTF-8 bytes, and an FNV-1a-over-UTF-16 digest, so
  equal-length mutation mid-read fails closed as a truncated
  (scan-tainting) row; output-cap markers and unparseable
  slices likewise. Sends stage into a verified-empty composer
  (synchronous non-empty guard never overwrites an owner
  draft), verify the staged text SHA-256 in-page immediately
  before one click, and map every proven pre-click failure to
  `PreDispatchRefused` (certain not-sent) and every click-stage
  failure to `AckLost` (uncertain, never auto-retried) —
  mirroring the existing transport's outcome mapping.
  A local stop-session latch (populated via
  `register_binding`) gates probe/read/compose; generated JS
  contains no timers or scheduled page work (submit is the
  tool's own click command only). Arena selectors mirror the
  extension `content_adapter.js` CONFIG and remain UNVERIFIED
  placeholders.
- `transport.py`: tab-management passthroughs
  (`list_tabs`, `list_browsers`, `open_tab`, `select_tab`,
  `designate_window`, `designated_window`) failing closed with
  `tab_management_unavailable` on hosts without the capability
  (the extension fallback). No change to
  designate/read/send semantics for either host.

Identity limits found in the candidate (encoded, fail-closed):
public tabIds are daemon-lifetime remapped ids (stable only
while the daemon runs); the tool's `tab list` output carries no
window identity, so owner window designation cannot be enforced
against a tab whose window is unknown —
`window_identity_unavailable` (the parser captures a window id
if a future tool surface prints one). URLs in `tab list` are
truncated at 120 chars (`url_truncated`); exact URLs are read
after select/open. New tabs open only for http(s) URLs.

Browser MCP security assessment (source inspection, pinned
commit): the extension requests `<all_urls>` plus `debugger`,
`scripting`, `storage`, `tabs`, `tabGroups`, `webNavigation`,
`alarms`; a fixed manifest key gives every build (including any
Web Store build) the same extension ID — equivalence between a
store build and this reviewed source is UNVERIFIED and must not
be claimed. The daemon binds `127.0.0.1` (ports 9010–9012) with
an ECDSA P-256 identity and a six-digit pairing code gating
extension↔daemon; however daemon↔client websocket access is
token-only via `~/.browsermcp/daemon.json` (mode `0600`): any
local process able to read that file can drive the browser,
and the daemon can ask a connected client to read local files
for `upload`. That broad local-process access is the principal
residual risk and needs an owner/manager decision before any
install on the owner's laptop. Daemon log is a 1MB rotating
file. The extension also removes other extensions' frames
(including closed shadow roots) when debugger attachment is
refused — password-manager frames (and any security UI living
in an extension frame) can be deleted from pages; assess
impact before use. The single `browser` tool executes a
multiline command DSL including arbitrary in-page JS `eval` on
claimed tabs; the Elaria adapter restricts itself to its own
marker jobs, but the daemon capability is broader. Already-
injected page code can outlive a call and a Stop (manager
demo); the adapter mitigates by generating no asynchronous
page work and gating every step, but third-party page scripts
remain outside Elaria's control.

Regression coverage (`tests/test_z_browser_mcp.py`, 18 tests,
fake MCP server + synthetic pages): MCP handshake/tool-error/
EOF/timeout; tab/browser listing parsing incl. URL truncation
and marks; open-tab http(s)-only + exact URL; probe exposes
composer emptiness only, never draft content; exact astral
sliced reads with metadata; mid-read mutation and output-cap
markers fail closed truncated; window designation fail-closed
on unknown identity; stop latch and extension-pause mapping;
generated JS schedules no page work; transport round-trip over
two tabs (designate/read/send); owner draft never overwritten;
wrong conversation and stale page-instance refused pre-click;
Stop before and during dispatch → zero clicks; ack-lost
delivered reconciles confirmed with one click, ack-lost
undelivered → UNCERTAIN with exactly one click and no retry;
reviewer 2000-char case portions [1000,1000] with verified
continuation and refuses pre-click without it; new-tab flow;
legacy-host capability gate fails closed; compose pre-click
failures are `PreDispatchRefused`, click-stage ambiguity is
`AckLost`.

Verification (local shim runner, fakes only; real pytest
re-run at exact SHAs requested): standalone Z suites 180
passed / 0 failed / 1 skipped (162 prior + 18 new). Combined
isolated tree (O `49415fc` archive + this Z overlay):
O coordinator/orchestrator/judgment/injection/typing + Z
combined-capacity/survey/link/transport/mcp = 375 passed /
0 failed / 1 skipped; Node fake-page harness ALL PASS (26
checks). Still UNVERIFIED: real Browser MCP extension/daemon
behavior, Web Store/source equivalence, real Arena selectors,
completion/composer/continuation semantics, reconnect behavior
through this host, and window-identity derivation. No install
on the owner's laptop, no live sends, no merge.

## 12. Addendum — upstream engine framing + O interface (manager review round)

Manager combined review at O `d613d14` + Z `5b85048` + C
`d02630b` (real pytest 794 passed / 1 skip) found the Browser MCP
adapter NOT interoperable with the pinned upstream engine: real
output frames every call as `✓ <echo>[ — <notes>]`, printed
lines, optional `Page: <url> — "<title>"` trailer (only on
failure or tab/url/title change), optional `⏸` paused-debugger
notice; failures arrive as tool-error text `✗ step N: <echo> —
<message>` + `Step(s) X–Y not run`. `_eval` previously fed the
whole text to `json.loads` (the unit fake returned bare JSON,
masking this); `tab new` additionally prints nothing — the new
tab id rides in the ✓ line's first note (`— tab 123[ in
Label]`). Fixed structurally, no fixed-character stripping and
no error masking:

- `BrowserMcpHost._step_lines` splits one engine response into
  (echo line, printed lines): pops trailing `⏸ `/`Page: `
  trailers, requires exactly one leading `✓ ` line (a leading
  `✗` maps through the existing reason mapper; any other shape,
  or a stray second status line, is `mcp_eval_unparseable`).
  `_eval` JSON-parses only the printed payload (single-line
  compact JSON from the engine, so page text can never forge
  framing — JSON string escaping keeps embedded newlines inert;
  tested hostile). Cap markers (both `output.ts` `cap()` and the
  engine response-cap forms share `… cut at N of M characters`)
  still fail closed as `mcp_output_truncated` before parsing.
  `list_tabs`/`list_browsers` consume printed lines only.
  `open_tab` parses the tab id solely from the ✓ note slot
  (`— tab <id>[ in <label>]`), never from the echoed command
  URL, then reads the exact URL via framed `eval`.
- The test fake now emits engine-shaped framing byte-for-byte
  after `engine.ts` (echo truncated at 300 chars, notes on the
  ✓ line, trailer iff failed/changed, `✗ step N` + not-run
  lines inside tool-error text, eval cap hint `return less`),
  and canned byte-exact fixtures cover the manager's reproduced
  bytes verbatim.

O interface expectations (O `d613d14` code inspected read-only;
all additive, Z-owned paths only):

- `transport.list_tabs(session_id)` / `discover_tabs(session_id)`:
  content-free enumeration (TabInfo objects; O reads
  tab_id/origin/conversation_key when present). Stopped sessions
  refuse `session_stopped`. Discovery never designates.
- `transport.release_binding(binding)`: drops exactly that
  binding from transport state after exact trusted-binding
  match (unknown id → `binding_unknown`, mismatch →
  `binding_mismatch`, state untouched); tab stays open.
  `transport.close_tab(binding)`: host capability first
  (Browser MCP engine closes only session-opened tabs; refusal
  leaves state untouched), then releases the binding.
  Legacy hosts fail closed `tab_management_unavailable`.
- `status()` binding rows now carry `binding_id` and
  `page_instance_id` (durable identity; O revalidates when
  present) plus `window_id`/`profile_id` keys. Window/profile
  values remain `None`: Browser MCP tab descriptors expose no
  window identity and no per-tab profile — surfaced honestly
  as unknown, never invented; owner-designated-window targets
  therefore still fail closed on this host. (Profile of a new
  tab is known at open time via `open_tab(browser=)` /
  `list_browsers` for future wiring.)
- Tab counts: no cap exists on the Z side (host, transport, or
  contract; regression lists 40 tabs). The 2–16 limits the
  manager flagged live in O-owned `src/assistant/hands/core.py`
  (`SessionRules` tabs, target count) — Z cannot edit those;
  coordination note posted on PR #229. Explicit per-target
  designation remains the Z binding safety model (identity is
  proven per binding at designate time); discovery/opening is
  unrestricted, designation is the owner's explicit act.
- C judge wiring (HR-C-4): Z surfaces the data the route set
  must be derived from — `transport.designated_window` plus
  `list_tabs(session_id)` `TabInfo`s (`window_known`, `yours`
  marks coordinator-opened tabs) — and changes nothing in C/O
  wiring. Portions remain splits of the full judge-seen text
  only (`portion_plan`); a partial receipt is never a completed
  send (existing receipt gates unchanged).

New regressions (13): manager byte-exact eval frame (with and
without trailer/notes/⏸ notice); error-frame reason mapping
(paused/tab-closed) incl. defensive ✗-as-text; missing status
line / bare JSON / garbage payload fail closed; hostile payload
with forged framing lines parses intact; cap-marker frame →
truncated; open-tab note parsing vs hostile echoed URL; fake
emits upstream frames (no trailer when unchanged, trailer +
note on tab new); status-row durable identity; session-scoped
discovery + stop gate; release_binding exact-match semantics;
close_tab opened-only + state consistency; no Z tab-count cap.

Verification: standalone Z suites 193 passed / 0 failed /
1 skipped. Combined isolated tree (O `d613d14` archive + C
`d02630b` judge sources + this Z overlay): O
coordinator/orchestrator/judgment/injection/typing + Z
combined-capacity/survey/link/transport/mcp = 388 passed /
0 failed / 1 skipped; Node harness ALL PASS (26 checks). C's
judge suite is shim-incompatible locally (88 shim-only
failures; manager real-pytest at these heads already passed
794/1). Real-pytest re-run at O `d613d14` + C `d02630b` + this
Z head requested. Uncertain-send, Stop, and draft gates
unchanged; still no live sends, installs, or real-site contact;
selectors/completion remain UNVERIFIED.

## 13. Addendum — discovery descriptors + HR-C-4 judge wiring (manager final-check round)

Manager final combined check (O `cfc923b` + Z `372e5ae` + C
`43504f9`: 828 passed / 1 skipped, upstream-frame repro parses)
asked Z to prioritize HR-C-4/#235 daemon+config arming wiring and
the Browser MCP designated-window/new-tab discovery gap together,
without inventing window/profile identity.

Discovery descriptors (enables O `sync_authorized_tabs`):
`TabInfo` gains `origin`, `conversation_key`, `profile_id`
(defaults None). The MCP host derives origin/conversation key
only where the reported URL proves them: origin from a complete
scheme://authority prefix (when the listing truncated the URL,
only if a path delimiter survived after the authority —
otherwise the cut may have landed inside it); conversation key
only from untruncated URLs (a truncated path could halve a key;
half keys never sync). Opened tabs use the exact eval-read URL,
so both fields derive there. `profile_id` stays None — no
pinned-engine surface reports a per-tab profile. Window
identity likewise has no verified source: the pinned engine's
command outputs never print `windowId` (protocol carries it;
`tab list` drops it), so descriptors keep `window_id=None`,
`window_known=False`. Explicit safe fallback, preserved:
O sync skips unknown-window tabs transparently
(`window_identity_unavailable`), window-scoped arming refuses,
and Z-side `designate_window` still fails closed — unknown is
surfaced, never fabricated. Transport discovery is now
session-scoped with a REQUIRED `session_id` (O's arity probe
passes it, so the stopped-session gate actually engages).

HR-C-4 wiring (Z-owned `OWNERS.yaml`, `config.py`, `daemon.py`):
1. Ownership map: `src/assistant/owner_judge.py` added to
   cluster C (one line; guard regression test asserts the map).
2. Config: `Config.judge_section()` returns exactly the four
   `JudgeSettings` keys, raw, None when unnamed — no defaults
   invented. `validate_config` knows `[judge]` (table check +
   unknown-key warnings; value validation stays in
   `JudgeSettings`, the single source of truth).
3. Daemon: `_build_owner_judge()` constructs `OwnerJudge` from
   the daemon's own `provider_router` (quota counted once) +
   `JudgeSettings(**config.judge_section())`; missing router /
   unavailable judge module / invalid settings refuse with
   coded `PermissionError` text. `_arm_judged_relay_policy`
   takes instruction text/clauses from the owner-only request,
   principal ONLY from `_require_ipc_owner()` (SO_PEERCRED
   ContextVar), routes from the request — and, when a
   `window_id` is designated, requires transport discovery to
   prove BOTH endpoints inside that window (unknown never
   joins, unprovable routes refuse rather than silently drop).
   Arms via `owner_judgment_policy` → `OwnerScopedRelay.start(
   ..., owner_armed=True, routes=...)`; handlers `relay.arm` /
   `relay.stop` return refusal text as `{ok: False, error}` —
   judgment never falls back to unjudged relay. The transport
   is an injected daemon attribute (`relay_transport`, default
   None → arming refuses), so no browser objects are
   constructed implicitly by the daemon. Limits pass through a
   whitelist (`ttl_seconds`, `max_messages`, `max_per_minute`,
   `authorized_window_id`, `authorized_profile_id`,
   `auto_add_authorized`); unknown limit keys are not forwarded.

Tests: descriptor derivation (proven/truncated/half-key cases,
opened-tab exactness, O-arity signature) and 14 wiring tests
with stubbed judge/coordinator modules — happy arm (daemon
router identity, principal passthrough, routes into both policy
and start), non-owner refusal, missing/invalid settings,
missing router, unavailable module, verbatim policy-refusal
propagation with no start, window-proven vs window-unknown
routes, transport-less refusal, clean `{}` error dict,
duplicate-arm + stop lifecycle, config section/doctor behavior,
ownership map. Daemon/config/ipc suites that need a live
daemon fixture fail identically under the local shim with and
without this change (verified by stash A/B); manager real-pytest
covers them.

Verification: standalone Z suites 210 passed / 0 failed /
1 skipped. Combined isolated tree (O `cfc923b` archive + C
`43504f9` judge + this Z overlay incl. daemon/config/OWNERS):
O coordinator/orchestrator/judgment/injection/typing + Z
capacity/survey/link/transport/mcp/judge-wiring = 405 passed /
0 failed / 1 skipped; Node harness ALL PASS (26 checks); real
`owner_judge`/`hands.core` signature smoke in the combined tree
passes (wiring calls match). Real-pytest re-run at O `cfc923b` +
C `43504f9` + this Z head requested. Gates unchanged; no live
sends, installs, or real-site contact.

## 14. Addendum — production transport construction + relay lifecycle (manager round)

Manager real-pytest at O `cfc923b` + Z `297d4a6` + C `43504f9`
passed (831/1) and flagged: `relay_transport` had no construction
path, nothing called `poll_once()`/`sync_authorized_tabs()`
("armed" ≠ running), and the arming whitelist omitted O's
`auto_route_to`/`auto_route_from`. Fixed in Z-owned
`config.py`/`daemon.py`:

- **Construction path.** `[relay]` config section
  (`transport`, `browser_mcp_server`, `extension_socket`,
  `poll_interval_seconds`; doctor-recognized, no defaults).
  `Daemon._get_relay_transport()` builds once and caches:
  `browser_mcp` → `ScopedTabTransport(BrowserMcpHost(McpClient(
  SubprocessLineTransport(shlex.split(server)))))`;
  `extension` → `ScopedTabTransport(DaemonChannel(socket))` with
  `connect()`. An injected `relay_transport` always wins.
  Missing/invalid config or construction failure refuses arming
  with coded text (exception type only — command lines and
  secrets are never echoed). Transport state is in-memory
  (`DictStorage`): bindings do not survive a daemon restart,
  same caveat class as before.
- **Lifecycle.** `relay.arm` now runs the (blocking) arm in a
  worker thread (`asyncio.to_thread`), starts the real
  coordinator there too, then spawns `_relay_loop`: each
  iteration runs `poll_once()` off-loop, records the tick,
  ends on any terminal status (paused/stopped/expired —
  uncertain sends land in paused, never retried), and calls
  `sync_authorized_tabs()` off-loop only when the arm-time
  policy set `auto_add_authorized` (sync failures are recorded
  in status; a coordinator that stopped itself ends the loop).
  Sleep is interruptible via a per-session stop event.
  `relay.stop` sets the event, cancels and awaits the loop,
  stops coordinator + transport latch. `relay.status` returns
  per-session state/last tick/last sync/errors (no content).
  `aclose()` shuts relay loops down (tasks also registered in
  `_background_tasks`, gathered by existing shutdown).
  All handlers remain owner-only via `_require_ipc_owner()`.
- **Whitelist** gains `auto_route_to`/`auto_route_from` so the
  designated-window/profile auto-add path is armable. Window
  identity stays honestly unknown on Browser MCP (sync skips
  transparently, fail-closed preserved).

Tests: construction (both kinds, caching, injected-wins,
refusals incl. no-secret-echo), whitelist forwarding, interval
refusal, loop lifecycle with a fake relay (polls/status/stop,
paused-terminal without retry, poll-exception recorded,
sync gating + error recording), and a **real integration test**:
real `OwnerScopedRelay` (combined tree) + real
`ScopedTabTransport`/`BrowserMcpHost` over the fake MCP server,
armed through the daemon handler (only the judge-policy factory
stubbed, returning a real `RelayPolicy`) — exact relayed text
arrives with one click and no echo bounce, ack-lost →
paused with exactly one click. The integration test skips
cleanly on trees without the real coordinator API. (Two test
bugs were caught and fixed en route: double `ttl_seconds`, and
pre-designated tabs — real `start()` requires UNBOUND and
designates itself.)

Verification: standalone Z 220 passed / 0 failed / 2 skipped.
Combined isolated tree (O `cfc923b` + C `43504f9` + this Z):
416 passed / 0 failed / 1 skipped; Node ALL PASS (26); pair-run
order independence verified (wiring↔orchestrator both orders).
Real-pytest re-run at O `cfc923b` + C `43504f9` + this Z head
requested. No live sites/sends; nothing activated or deployed.

## 15. Addendum — lifecycle blockers fixed (streaming waiting, latch-first shutdown)

Synced merged main first (`7f3211d` → `c3813e0`, O lane #229;
clean merge, no conflicts in Z paths). Manager review of
`d1cffd7` (856 passed real-pytest) reproduced two lifecycle
blockers against the real loop; both fixed in `daemon.py`
(+ `BrowserMcpHost.close`):

1. **Streaming `waiting` is nonterminal.** The loop continued
   only on `idle`/`processed`, so O's
   `RelayTick("waiting", ..., "source_streaming")` killed it and
   the completed message never relayed. `waiting` now continues
   (the coordinator dispatches nothing on such ticks; unknown
   statuses still fail safe as paused/terminal). Real-coordinator
   regression: A streaming + B complete → B→A relays while A is
   incomplete, ticks record `waiting`, A completes → exactly one
   send of the exact text.
2. **Latch-first stop/shutdown.** `_stop_relay_entry` now:
   (1) latches coordinator (`relay.stop`) and transport
   (`transport.stop(session_id)`) FIRST — thread workers cannot
   be cancelled, so the latches are what fail a still-running
   poll closed (no new dispatch, host stop-latch engaged);
   (2) sets the stop event, cancels the loop task, drains with a
   bounded `wait_for` (a latched worker may outlive the bound);
   (3) records `stopped`. Ticks arriving after the latch are
   discarded by the loop — an in-flight click is never recorded
   as a successful delivery. `_relay_stop` uses the helper;
   `aclose` awaits `_shutdown_relay_sessions()` (latch all +
   bounded close of transport host resources via
   `BrowserMcpHost.close` → MCP client close, or channel close).
   Regression tests: stop during a blocked poll (latches assert
   before release; in-flight tick discarded; no further polls),
   shutdown latch + transport close, and real-coordinator stop
   during a gated in-flight click (status STOPPED while blocked;
   after release exactly one click landed, state `stopped`, no
   processed success recorded, no retry).

Window scope remains unavailable on the Browser MCP path
(honestly unknown; sync skips transparently) — not claimed as
completed integration.

Verification: standalone Z 226 passed / 0 failed / 1 skipped
(real-coordinator integration now runs in-tree post-merge).
Combined isolated tree (merged-main O + C `43504f9` judge + this
Z): 462 passed / 0 failed / 1 skipped incl. new
`test_o_multiroute`; Node ALL PASS (26); wiring↔orchestrator
pair order-clean. Real-pytest re-run at merged main + this head
requested. No live sends; nothing activated/deployed.

## 16. Addendum — atomic stop latch, nonblocking stop, multipart arm pass-through

Manager reviews of `69405bc` (real-pytest 856–880 passed) found:
(1) `ScopedTabTransport._save` read/merge/write was not atomic —
a worker paused inside `_save` after reading its snapshot let a
concurrent `stop()` land, then overwrote it back to ARMED;
(2) daemon `_stop_relay_entry` called coordinator/transport stop
synchronously on the event loop (fallback `DaemonChannel` stop
waits on the in-flight request's lock); (3) C's owner-arm
`allow_multipart` was never passed by the daemon, and O stops +
advances the cursor on `judge_deferred`, so deferred/resume was
unreachable end-to-end. Fixes (Z paths only):

- **Serialized diff-merge save.** `_save` now runs the whole
  read/merge/write under an `RLock` and applies only the
  candidate's diff against its load-time base snapshot onto the
  current stored state: stops are monotonic across current +
  candidate-added + locally-latched; bindings/batches/ledger/
  long-evidence merge per key (deletions only against untouched
  base values); ledger/batch conflicts resolve by durable
  evidence rank (confirmed/uncertain receipts are never
  downgraded by stale dispatched/active snapshots); audit rows
  appended on a snapshot append to the current audit. The local
  latch is re-checked after the write, still under the lock, so
  a stop landing while storage is paused mid-write is persisted
  before any later save can win.
- **Immediate local latch.** `ScopedTabTransport.latch_stop()`
  engages an in-memory, lock-guarded stop set in O(1); `_load`
  unions it into every snapshot and `stop()`/`_stop_locked`/
  host-event adoption latch it before any durable write or host
  notification. Status shows STOPPED at once even while the
  durable write/host sync is still blocked.
- **Daemon stop is latch-first, notify off-loop.** `_stop_relay_
  entry` now: sets entry state/stop event and calls transport
  `latch_stop` inline (nonblocking); runs coordinator stop +
  durable transport stop in `asyncio.to_thread` awaited with a
  bounded wait (`latch_error` recorded on timeout; the thread
  finishes against engaged latches); then cancels/drains the
  loop as before. Event loop never blocks on a channel lock.
- **`allow_multipart` arm pass-through.** `_arm_judged_relay_
  policy` validates the literal bool and forwards it to
  `owner_judgment_policy` when the judge build supports it
  (signature-checked; an owner multipart request against an
  older judge refuses honestly instead of leaking the kwarg
  into `RelayPolicy`). Status exposes `allow_multipart`.
- **Deferred-aware loop.** A `judge_deferred` tick is
  nonterminal only while the coordinator reports itself still
  active (same message re-presented later; judge resumes its
  remembered parts) — recorded as `last_deferred`. If the
  coordinator already stopped/advanced past the message, the
  loop fails closed as paused and never re-polls blindly.

**Still required from O/C (not Z-owned, not claimed here):**
O's coordinator must preserve the `judge_deferred` reason,
not advance the source cursor for that row, and not stop the
session, returning a nonterminal tick — only then does the
daemon loop's resumable path engage with the real coordinator.
C's part-progress cache should bind the owner-instruction
digest (its key today is session/text/source/destination), so
no verdict can be reused under changed instructions. Window
identity remains unavailable on Browser MCP (honest unknown).

Regressions: blocked-`_save` stop race and concurrent
ledger/batch merges with durable-receipt protection on BOTH
hosts (fallback + Browser MCP actual transport); stop during
dispatch remains covered (fallback uncertain + real gated
click); daemon stop under a blocking coordinator stop asserts
immediate latch + off-loop completion; allow_multipart
forwarding/validation/legacy refusal; deferred resumable vs
fail-closed loop behavior.

Verification: standalone Z 235 passed / 0 failed / 1 skipped.
Combined isolated tree (merged main O + C `45dee9d` + this Z):
471 passed / 0 failed / 1 skipped across O coordinator/
orchestrator/judgment/multiroute/injection/typing + Z suites;
Node ALL PASS (26). C's own suite under the local shim: 133
passed; its 18 provider-boundary tests need a real `httpx`
(absent in this sandbox) — environment limitation, unchanged
by this diff. Real-pytest re-run at merged main + C `45dee9d`
+ this head requested. No live sends; nothing activated.
