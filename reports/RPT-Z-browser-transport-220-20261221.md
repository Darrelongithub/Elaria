# #220 — [Z] Scoped Chrome-tab transport: feasibility investigation and mock prototype

> Mock-only lane. **No real Arena integration is claimed or implied.**
> No Chrome was available in this sandbox, no Arena page was opened, no
> account, credential, cookie, token, browser profile, remote-debugging
> port, live message, or real keyboard input was used anywhere in this
> lane. Everything verified here ran against fake pages in memory.

| | |
|---|---|
| Issue | #220 `[Z] Arena coordinator: scoped browser transport feasibility and mock prototype` |
| Siblings | #219 `[O]` coordinator design/prototype (interface consumer); #218 `[H]` privacy repair (unsafe watcher stays unwired — untouched here) |
| Branch | `arena/76a0c0bb-elaria` |
| Base | `a6c2ca45118d595d10623ff69212825e5db890d1` (`origin/main`, PR #214 merge) |
| Sync evidence | `git fetch origin` then `git rev-list --left-right --count HEAD...origin/main` → `0 0`. Branch was already even with `origin/main`; no merge/rebase needed. |
| Disposition | Investigation + interface proposal + mock-only prototype, submitted for review. **Do not merge as a working browser integration; there is none.** Production extension files are deliberately deferred (see §6). |

## 1. Question and answer in one paragraph

Can Elaria coordinate explicitly owner-designated Arena tabs in the
owner's existing Chrome session, in the background, without stealing
keyboard/focus, without global keystrokes, and without any credential
or profile access? **Feasible in principle via a least-privilege MV3
browser extension** that (a) is granted host permission for exactly the
designated origin, (b) validates tab identity before every operation,
and (c) reads/sends through DOM operations injected into that one tab
(`chrome.scripting`), which do not activate or focus the tab. Every
Arena-specific fact (origin pattern, conversation URL shape, composer
element, send button, message nodes, streaming/login markers, shadow
DOM) is **UNVERIFIED** — no browser or Arena page exists in this
sandbox — and must be established in the owner-supervised laptop pilot
in §8 before anything unattended is considered. CDP/Playwright profile
attachment and OS-level keyboard injection are rejected (§2).

## 2. Options investigated

| Option | Background read/send | Focus/keyboard | Privilege | Verdict |
|---|---|---|---|---|
| **MV3 extension + `chrome.scripting` into designated tab** | DOM read; native-setter value + `input` event + send-button click in isolated world | No tab activation, no window focus, no OS keystrokes (by construction; mock test proves the invariant against the fake host) | `scripting` + `storage` + single-origin `host_permissions`; no `tabs`, no `cookies`, no `<all_urls>` in skeleton | **Recommended**, pilot-gated |
| CDP via `--remote-debugging-port` on owner's Chrome | Full browser control | Input domains risk focus effects; profile must be relaunched with the flag | Any local process can drive the whole browser as the owner; issue explicitly forbids remote-debugging exposure | **Rejected** |
| Playwright/Selenium attach (CDP) or copied profile | Same as CDP | Same | Profile copies / credential adjacency; issue forbids | **Rejected** |
| OS-global keyboard (`hands` uinput sink) | Blind typing | Monopolizes the owner's keyboard/focus — the exact harm #220 forbids; existing sink has `has_readback = False` and `SandboxCore` refuses it | Wrong-window risk while owner is away | **Rejected** (and not wired; core gate untouched) |
| AT-SPI observation (H watcher, #218) | Read-only observation at best | N/A | #218 shows privacy/fail-dark defects; merged child is reviewed-unsafe and must not be activated | **Rejected for send**; not touched by this lane |
| Dedicated automated profile/account | Scriptable headless | Background | Does not use owner's existing session; would duplicate credentials | **Deferred/out of scope** for #220 |

Notes on the recommended option's moving parts (documented Chrome
platform behavior relied on, **none of it verified in this sandbox** —
there is no Chrome here; see §7):

- `chrome.scripting.executeScript({target:{tabId}})` injects into the
  target tab without making it active and without focusing its window.
  The transport surface therefore contains no activate/focus operation
  at all — the mock host keeps an owner-only `activate_tab` solely so
  tests can prove it is never called.
- `activeTab` alone is **not** sufficient: it is granted per user
  gesture and does not give durable background access to a designated
  tab. The pilot needs an explicit single-origin `host_permissions`
  grant for the designated origin (owner-approved at install/designate
  time), and nothing broader.
- MV3 service workers are ephemeral (idle termination; woken by
  events). Durable session state must live in `chrome.storage.session`
  (survives SW restarts within one browser run; cleared at browser
  restart — which correctly invalidates bindings) and be re-read and
  re-validated on every operation. The mock models exactly this.
- A discarded (frozen) tab must be a stop condition, never silently
  woken/loaded by injection. Closed/replaced tabs and SPA navigations
  are detected by re-validating `(tabId, origin, conversationKey,
  pageInstanceId)` before every operation; any mismatch stops the
  session fail-dark. Page-instance identity is a per-document id the
  content adapter stamps on injection; reload/replacement changes it,
  SPA conversation switches change the conversation key.
- Without the broad `tabs` permission, `tab.url` visibility for
  non-matching tabs may be empty in real Chrome. The design therefore
  treats an unverifiable/empty URL exactly like a mismatch (stop), and
  the pilot (§8) must pin down what remains visible. Least privilege
  says: do not request `tabs` to work around this without owner review.
- Content scripts run in an isolated world (separate JS globals, shared
  DOM). The adapter contract forbids reading cookies, `localStorage`,
  `sessionStorage`, or page tokens — it may touch only the designated
  conversation's composer/send/message DOM. (Storage caveat: isolated
  worlds still share origin storage in Chrome, so this is a code-rule
  enforced by review + the skeleton guard test, not a platform
  guarantee. The mock adapter simply has no such operation.)
- Elaria-side channel: **native messaging preferred** (Chrome launches
  a local host process; no listening port; length-prefixed JSON).
  Fallback if native-host registration proves impractical on the
  owner's Fedora/Chrome: loopback HTTP/WebSocket with a per-session
  secret, `Origin` checks, and exact-origin extension fetches — more
  surface, needs its own review. The #219 interface (§5) hides this
  choice from the coordinator. Decision deferred to the pilot.

## 3. Send confirmation, duplicates, and uncertainty (the hard part)

This is where naive DOM automation silently double-sends. The mock
prototype implements the discipline proposed for production:

1. **Write-ahead intent.** Before any click, the transport persists
   `DISPATCHED(attempt_id, sha256(text), binding_id)` in session
   storage, and the in-page adapter records the attempt marker before
   clicking. A crash anywhere after that line yields UNCERTAIN, never
   a blind retry. (Crash *before* the click but after the ledger write
   also yields UNCERTAIN — the safe direction.)
2. **Readback confirms — from the dispatch cursor only.** The attempt
   ledger persists, at write-ahead time, the pre-dispatch cursor (last
   node id), page-instance id, binding id, and a concurrent-manual-send
   counter. Confirmation searches **strictly after that cursor**: an
   older own-message with identical text can never confirm a newer send
   (the manager's #222 repro: old own "X" + silently dropped new "X"
   previously false-confirmed via cursor-0 reconcile; now UNCERTAIN).
   Confirmation also requires attribution to be unambiguous — exactly
   one post-cursor candidate and no manual own-send during the window.
   Multiple candidates, or a candidate after a manual same-window send,
   is `ambiguous_readback`: DOM cannot attribute the node, so the
   attempt stays UNCERTAIN **and the session stops**
   (`ambiguous_identity`) for owner resolution. "Button clicked" is
   never confirmation. **Scan precedence:** confirmation requires a
   *complete* scan (paged to exhaustion, every read validated). Any
   page failure — stop, identity, lifecycle — makes the scan
   incomplete, and incomplete beats candidate evidence already
   collected: no confirmation is ever claimed from a partial scan
   (round-2 repro: stop landing inside the first readback read after
   the click now yields UNCERTAIN + STOPPED, never CONFIRMED).
2a. **Identity is checked against trusted storage, around dispatch.**
   Validation compares *every* presented binding field — including
   `expires_at` — against the stored binding and enforces the stored
   expiry, so a forged extended expiry fails as `wrong_tab` (second
   #222 repro). The stop latch is re-checked last in validation (a stop
   landing during the probe still blocks), binding identity/stop are
   re-validated immediately before dispatch (failure there is still
   proven pre-click → REFUSED + session STOPPED), and the in-page
   adapter re-checks origin/conversation/page-instance inside the same
   injected unit before clicking. One send may be in flight per
   session; a concurrent/reentrant send is REFUSED `send_in_progress`
   before any ledger write or click. The stop latch is also monotonic
   across saves: a state snapshot taken before a stop landed can never
   clobber the latch when later persisted (regression found via the
   stop-around-dispatch test).
3. **REFUSED vs UNCERTAIN.** Pre-dispatch refusals (streaming in
   progress, composer missing, login wall before click, invalid text)
   are REFUSED and may be retried with the same attempt id. Anything
   post-dispatch without readback evidence is UNCERTAIN: the same
   attempt can never click again, and *no* new send is accepted for
   that session until the uncertain attempt is reconciled — the only
   exits are a read-only reconcile that finds the message hash
   (CONFIRMED) or owner STOP/escalation (stays UNCERTAIN forever).
4. **Lost ack ≠ lost send.** If the injection result is lost after the
   click, readback search decides: found → CONFIRMED (reconciled);
   not found → UNCERTAIN. Tests cover both.
5. **Stop during readback** never upgrades to CONFIRMED without
   evidence already observed; it lands as UNCERTAIN + STOPPED.

## 4. Privacy rules baked into the interface

- Message text exists only in memory between transport and coordinator.
  Audit/status records carry event atoms, reason atoms, node ids,
  counts, cursors, text lengths, and a truncated sha256 prefix — the
  same metadata-only discipline as the hands `ThinSink`. A canary test
  asserts secret text never appears in audit/status output.
- No collection outside designated tabs: injection targets exactly one
  validated `tabId`; the SW-side skeleton validates `sender.tab.id`
  against the binding on every message.
- No credentials, cookies, tokens, or profile data at any point.
- Stop on: login wall, permission prompts, wrong tab, origin or
  conversation change, stale/replaced/discarded tab, extension
  disabled/uninstalled, host permission revoked, composer disappearance
  mid-session is REFUSED (pre-dispatch) but repeated selector loss
  should be treated by the coordinator as escalation-worthy. Browser
  restart invalidates all bindings (session storage cleared; tab ids
  belong to the old browser run) — re-designation requires the owner.

## 5. Interface proposal for O (#219)

The coordinator consumes this protocol only; it never sees tabs,
selectors, or Chrome APIs. Names/shapes below are exactly what the mock
implements in `tests/test_z_browser_transport.py`
(`ScopedTabTransport`, `TabBinding`, `BindOutcome`, `ReadOutcome`,
`SendOutcome`), so O can stub against executable behavior today.

```python
class SendState(Enum):
    CONFIRMED = "confirmed"    # readback evidence observed in the tab
    REFUSED   = "refused"      # proven pre-dispatch; safe retry/new intent
    UNCERTAIN = "uncertain"    # possibly sent; NEVER auto-retry (see §3)
    STOPPED   = "stopped"      # session stopped/expired/invalid; fail-dark

@dataclass(frozen=True)
class TabBinding:  # immutable, session-scoped, owner-designated
    binding_id: str; session_id: str; tab_id: int
    origin: str; conversation_key: str; page_instance_id: str
    expires_at: float

class ArenaTabTransport(Protocol):
    def designate(self, session_id, tab_id, *, expected_origin,
                  expected_conversation_key, ttl_seconds) -> BindOutcome: ...
    def read(self, binding, after_node_id=0) -> ReadOutcome: ...
    def send(self, binding, text, *, attempt_id,
             deadline_seconds=10.0, portion_consent=False) -> SendOutcome: ...
    def batch_status(self, attempt_id) -> dict: ...  # completion, NO content
    def reconcile(self, binding, attempt_id) -> SendOutcome: ...  # read-only
    def recover_inflight(self, session_id) -> list[str]: ...  # SW-restart hook
    def stop(self, session_id, reason="owner_stop") -> None: ...
    def status(self, session_id) -> dict: ...  # visible state, NO content
```

Session shape (per manager review): one coordinator session may hold
**multiple immutable tab bindings** (O's case: exactly two tabs) —
`designate()` refuses only re-designating the same conversation while
active. Stop, expiry-latch visibility, in-flight exclusion, and
UNCERTAIN blocking are **session-wide**: an uncertain attempt in tab A
blocks sends to tab B (`uncertain_pending`) until reconciled/stopped.

Contract points O must honor (all enforced/surfaced by the mock):

- `attempt_id` is minted by the coordinator as a **logical batch id**:
  before any part dispatches, the transport reserves it bound to
  `(session, binding, sha256(full text), parts_total)` — per-part ids
  alone are not the intent record (round-2 repro: a 2001-char message
  under id `batch`, then a different short message under `batch`,
  previously both confirmed; now changed-content, replayed-confirmed,
  and uncertain reuse are all REFUSED `duplicate_attempt` before any
  click). The reservation survives service-worker death: `active`
  batches resume from the confirmed prefix (with self-heal if the
  crash landed between a part's ledger confirmation and the batch
  counter update — a confirmed part is never re-clicked), `uncertain`
  batches resolve only via read-only `reconcile()` of the pending
  part, and `recover_inflight()` marks a crashed in-flight part and
  its batch UNCERTAIN together. UNCERTAIN (part or batch) blocks new
  sends session-wide (`uncertain_pending`) until reconciled or the
  owner stops the session.
- **Completion semantics:** `batch_status(attempt_id)` reports
  `{state, complete, parts_confirmed, parts_total}` with no content.
  A batch is complete only when `confirmed`. Real-chat hazard: the
  receiving AI may reply after portion 1 and act on an incomplete
  request — the coordinator must treat every non-complete batch as
  *not yet a complete request* (wait, or escalate on
  uncertain/stopped), never as finished. The transport adds no
  framing bytes to message content (exact fidelity); any END/continue
  framing *inside* the text is the coordinator's own content decision,
  validated with the receiving AI at pilot time — the mock models the
  hazard (premature reply interleaved mid-batch, completion false
  until the end) without claiming real-site behavior.
- Integrity failures (wrong tab, origin/conversation mismatch, stale
  page, tab gone/discarded, extension unavailable, host permission
  missing, login wall, expired, stopped) return STOPPED, latch the
  session stopped, and are visible via `status()`. They are never
  silently re-bound; re-designation needs a fresh owner act after stop.
- Time values are hostile-checked (NaN/inf/≤0/over-cap rejected);
  deadlines are total across the whole send, not per poll (I3).
- Caps and long messages: **prefer one composed, exact-verified draft
  and a single send** whenever the text fits one portion (and, in the
  real pilot, whenever the site draft verifiably accepts it). Only
  where a single draft genuinely cannot carry the text may the caller
  opt into ordered portions with `portion_consent=True` (owner/session
  consent to visible continuation; otherwise REFUSED
  `portion_consent_required` before any click). Portion size ≤ 2000
  chars; `SendOutcome.part_index/parts_total/parts_confirmed` make the
  continuation visible. Whole-message **and every portion are
  preflight-validated before the first dispatch** — a whitespace-only
  internal portion is exact content, never a mid-batch refusal
  (round-2 repro fixed); a bad control byte in portion 3 refuses
  before portion 1 is clicked. Each portion is draft-verified exactly
  (composer value must equal the portion before the single click;
  `draft_mismatch` is a pre-click REFUSED), dispatched once, and
  readback-confirmed before the next portion is attempted — portions
  are never pipelined. Concatenated confirmed portions reassemble to
  the exact original (multiline and Unicode/astral fidelity tested;
  splitting prefers newline boundaries and never halves a code point;
  no silent truncation anywhere — inbound over-long messages are
  flagged `truncated` on read). An UNCERTAIN or STOPPED portion halts
  the logical message: later portions are not sent and the uncertain
  portion is never retried. The only hard refusal is an explicit
  resource bound (whole logical message > 200 000 chars →
  `text_too_long`, pre-dispatch). Control bytes are rejected; read
  batch ≤ 50 pages.
- Visible state (`ARMED/STOPPED/EXPIRED/UNBOUND` + reason + attempt
  counts) is always available without content; production must surface
  it (extension popup + coordinator status), with a stop control that
  works even if the coordinator is wedged — in the skeleton, the
  extension popup/action stop path writes the same storage latch.
- Replies from tabs are data for the coordinator's IF-6 handling; the
  transport grants them no authority and performs no routing decisions.
  Routing/judgment rules, loop caps, and escalation remain O's #219
  design; nothing here assumes them.

## 6. Ownership map and handoff (new extension paths)

Per README Wave-1 rules, a new path uncovered by the current map needs
a **reviewed map-only change by Z before the feature edit can pass the
trusted guard** (the guard authorizes against the *base* map; a
candidate cannot reassign its own new paths). This PR therefore
contains **no new product paths and no OWNERS.yaml change**: the mock
prototype lives entirely inside Z-owned `tests/test_z_browser_transport.py`,
and the JS extension skeleton lives there as string constants
(syntax-checked with `node --check` only). That keeps this PR's guard
result clean and unambiguous (§7).

Proposed paste-ready map-only patch for the follow-up (owner/Z applies
as its own reviewed commit; add to the existing `"Z"` list):

```json
"browser/elaria-arena-link/**",
"src/assistant/browser_link/**"
```

(`tests/test_z_browser_*.py` needs no entry: Z already owns
`tests/test_z_*.py`.)

Rationale: the extension + host-side transport client are transport
machinery, not coordinator judgment — Z owns them; O's #219 coordinator
depends only on the §5 protocol. If O prefers the Python client inside
`src/assistant/hands/` (O-owned), the alternative is to move the second
line under `"O"` instead — flagging that choice here so it is decided
in review, not by fait accompli in a feature PR. Sequencing:

1. This PR (report + mock test) merges or is rejected on its merits.
2. Map-only commit (above) reviewed + merged on its own.
3. Follow-up PR materializes `browser/elaria-arena-link/`
   (manifest/service worker/content adapter/popup from the skeleton,
   hardened) and, if approved, `src/assistant/browser_link/` client;
   guard then passes against the new base. Native-host process, if
   chosen, needs its own path decision at that time (propose inside
   `browser/elaria-arena-link/` as a separate reviewed addition).

No O-owned or H-owned file is edited by this lane; the existing hands
gate, the uinput sink, and the #218 watcher are all untouched.

## 7. What was run, and what is NOT verified

Verified in this sandbox (no Chrome, no network to Arena, no profiles):

- `tests/test_z_browser_transport.py`: **69 passed, 1 skipped**.
  The skip is a browser *presence* probe only
  (`test_real_chrome_pilot_probe`): it reports no Chrome/Chromium on
  PATH here, and — stated plainly — **it never executes a pilot under
  any circumstances**, including with Chrome present and owner opt-in
  set; no pilot harness exists in this lane and the opt-in variable is
  deliberately ignored. Coverage maps to #220 acceptance plus the
  manager's #222 review regressions: correct routing of two tabs in
  ONE shared coordinator session with no cross-leak, session-wide
  stop/uncertainty across both tabs; owner focus unchanged and zero
  activate calls; wrong-tab (forged binding), origin mismatch,
  conversation mismatch, stale page (reload and replaced document),
  closed tab, discarded tab; designate refusals (wrong
  origin/conversation, second designate, extension absent, login wall,
  composer missing); owner stop (including stop surviving an SW kill,
  stop during readback, and stop landing during pre-dispatch
  revalidation); expiry enforced from the *stored* binding with forged
  extended expiry rejected as `wrong_tab`, plus hostile TTL/deadline
  rejection; duplicate attempts (post-confirm and different-text),
  lost-ack reconciliation, silent send failure → UNCERTAIN with
  retries blocked, delayed readback → UNCERTAIN → reconcile CONFIRMED;
  **pre-cursor readback identity** (older identical own-message cannot
  confirm a dropped send), **ambiguous identity → UNCERTAIN + session
  STOP** for concurrent manual same-text sends (manual-only and
  manual-plus-delayed variants), lost-ack-with-dropped-send staying
  UNCERTAIN, reentrant concurrent send REFUSED `send_in_progress`;
  REFUSED-while-streaming safe retry; extension uninstall /
  host-permission revoke mid-session; SW-kill in-flight recovery to
  UNCERTAIN; browser-restart invalidation; read cursor paging, batch
  cap, truncation flag; ordered portions for long multiline/Unicode
  text (exact reassembly, astral-safe splitting, draft-mismatch
  pre-click refusal with safe retry, uncertain/stopped portion halts
  the logical message with no retry, explicit `text_too_long` bound);
  **round-2 regressions** — whitespace-only portion preserved exactly
  with later-portion control bytes preflighted before any click,
  `portion_consent_required` refusal, logical-batch changed-content/
  replay rejection, stop during the first readback scan never
  confirming (incomplete-scan precedence) and halting a multi-portion
  batch mid-way, monotonic stop latch across stale saves, crash
  between portions resuming without re-clicking the confirmed part,
  crash during a portion recovering via `recover_inflight` + batch
  `reconcile` + resume, premature mid-batch AI reply leaving
  `batch_status.complete` false until the final portion;
  canary privacy of audit/status; manifest least-privilege assertions;
  `node --check` on both JS skeletons (including draft verification);
  static guard that skeleton code never calls `focus()` or touches
  storage/cookies.
- Ruff clean on the new test file; ownership guard results in §9 of
  the PR description (this report; commands below).
- Not run: the full repository suite (sandbox lacks the project's
  runtime dependencies, e.g. `google-genai`); this PR adds no `src/`
  changes, so the new file plus guard are the relevant evidence.
  Reviewer should re-run the lane test on the owner environment.

Explicitly **UNVERIFIED** (must not be read as established):

- Real Arena origin, URL/conversation-id scheme, and whether
  `https://arena.ai/*` is even the right host pattern. The skeleton
  and fake pages use `/chat/<key>` purely as a fixture shape.
- Composer element type (textarea vs contenteditable vs framework
  component), native-setter + `input`-event acceptance, send-button
  selector/enablement rules, message node structure/ids, streaming
  and login-wall markers, shadow DOM, virtualized message lists.
- Real Chrome behaviors cited in §2 (scripting into background and
  discarded tabs, URL visibility without `tabs`, `storage.session`
  lifetime, SW wake sources/alarm granularity, isolated-world storage
  sharing). These are documented-platform expectations to re-verify
  in the pilot, not observations from this lane.
- Native-messaging host registration/launch on the owner's Fedora
  Chrome; loopback fallback security review.
- Arena's terms/platform stance on extension-driven interaction with
  the owner's own session. No bypass of any platform control is
  designed here (no CAPTCHA/login automation; login wall = stop), but
  permissibility is the owner's call.
- Any interaction with O's #219 coordinator, session rules, or the
  hands gate in a live daemon. The mock is standalone by design.

## 8. Path to an owner-authorized laptop pilot (separate, supervised)

1. Owner confirms, visually in their own Chrome, the Arena origin and
   conversation URL shape for a throwaway designated conversation.
   No credentials are ever shared with an agent.
2. Map-only OWNERS change (§6) reviewed and merged; follow-up PR adds
   the real extension files + client behind the §5 protocol, guard
   green against the new base.
3. Owner loads the unpacked extension (`chrome://extensions`,
   developer mode), grants host permission for **only** that origin,
   and designates exactly one test tab.
4. Read-only drill: probe + snapshot must match what the owner sees;
   focus must stay on the owner's other tab; wrong-tab, navigate-away,
   reload, and popup-stop drills must each stop the session visibly.
5. Single supervised send of owner-approved text; readback must
   confirm exactly once; duplicate-attempt and stop-mid-send drills.
6. Only after 4–5 pass: consider a short unattended session with
   explicit expiry, visible popup state, and O-coordinator rules from
   #219. Rollback at any point: press extension STOP, disable/remove
   the extension, stop the Elaria session.

## 9. Recommendation

Approve the §5 interface contract and §6 ownership sequencing; merge
this mock lane as evidence of contract behavior only. Treat any real
Arena selector/host-permission claim as unverified until §8 steps 3–5
produce owner-witnessed results. Keep the H watcher (#218) and the
refused live keyboard sink out of this design entirely.
