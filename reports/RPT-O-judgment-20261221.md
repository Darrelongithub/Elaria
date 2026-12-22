# O lane — owner-controlled judgment path for the Arena coordinator

## Deliverable and ownership

Built on current `main` (`7f3211d`, merge of #228) in O-owned paths only:
`src/assistant/hands/core.py`, `src/assistant/hands/README.md`,
`tests/test_o_judgment.py` (new), and this report. No Z/H/other-lane files,
browser extension, watcher, live browser/account, credentials, live
messages, installation, or deployment were touched. Legacy mode (no
judgment engine) is behaviorally unchanged: exact owner rules, then
`default_action`.

## What the owner now controls

At session setup — and only there — the trusted owner-seat path supplies:

- `OwnerInstructions(instruction_id, text, clauses)` (or the strict
  `OwnerInstructions.from_dict` parser for config data; known keys only,
  bounded sizes, unknown keys/types rejected). Clauses are typed and scoped
  to one designated conversation: `always`, `contains_any` (owner terms),
  `owner_input_required`, `requests_sensitive`, each with
  `relay`/`hold`/`stop`. The bundle's SHA-256 `digest` binds id + text +
  clauses; `status()` exposes only id + digest.
- A `JudgmentEngine.decide(JudgmentContext) -> JudgmentDecision` implemented
  by trusted code. The context carries the bundle, both conversation keys,
  stable message id, text digest, and the text flagged
  `text_is_untrusted_data`. The decision schema has **no destination and no
  rewritten-text field** — by construction a judgment cannot redirect a
  message or edit it.

`RelayPolicy` requires instructions and engine together.
`require_judgment=True` refuses start before any `designate()` call when no
engine is injected; `require_semantic_judgment=True` refuses the same way
(existing message/tests preserved) and, when an engine *is* injected, marks
`semantic_judgment_available` — an assertion by the trusted setup path, not
something the coordinator can verify internally. Clause scopes outside the
two designated conversations are refused before designation.

`BoundedInstructionJudge` is a runnable deterministic reference engine over
the clauses: lexical term matching, most-restrictive action wins
(stop > hold > relay), owner-input clauses force hold, no match is an
ambiguous hold. It is explicitly **not** semantic judgment (see Limitations);
a real model engine is injected through the same protocol by trusted setup
code in production wiring.

## Authority invariants (coordinator-enforced, judge-independent)

Decision precedence in `OwnerScopedRelay.poll_once`, after all existing
row/proposal hard gates (verified complete assistant rows only, echoes and
owner rows never reach judgment, caps, expiry, claim binding):

1. Exact owner `hold`/`stop` rule → hold/stop; judge not consulted.
2. Judgment mode: engine output re-validated (exact `JudgmentDecision`
   type, literal-bool flags, bounded snake_case reason code — subclass and
   `object.__setattr__` forgeries are rejected/ignored). Authorization,
   clock, and transport state are rechecked before and after the call;
   session-clock delta beyond `judgment_timeout_seconds` holds.
   Unavailable/malformed/state-changed → `judgment_unavailable` /
   `judgment_invalid` / `judgment_state_changed` / `judgment_timeout` hold
   (session pauses, nothing sends). `ambiguous` or
   `owner_input_required` → hold. Deny-only lexical backstops (explicit
   owner-decision prompts; credential/payment solicitation) narrow relay
   to hold (`owner_input_required` / `sensitive_request`); they can never
   grant relay. Engine `stop` → session stop.
3. Exact owner `relay` rule → relay (judge not consulted), still narrowed
   by the backstops in judgment mode.
4. Legacy `default_action` when no engine is armed.

Destinations never come from judgment or text: sends go only to the other
immutable designated binding, with the original proposal text, through the
existing claim/receipt path (uncertain sends still stop without retry).
Peer text claiming new owner instructions changes nothing: the bundle is
captured at arming, its identity/digest are asserted unchanged in tests,
and forged instruction text is judged as ordinary data. Automatic relay
after arming needs no per-message approval. `hold` pauses the session
(message intact in its source tab; not replayed by a later session).

## Z coordination

No Z-owned file changes were needed or made. Judgment sits above Z's
transport: it consumes only the canonical validated rows Z already emits,
and every new stop detail (`judgment_*`, `owner_input_required`,
`sensitive_request`) satisfies Z's `check_reason` snake_case bound.
`test_z_transport_judgment_integration` runs the bounded judge over the
actual `ScopedTabTransport` + `FakePage` seam (relay A→B; owner-input hold
with zero clicks). Optional future surfacing in the extension popup should
carry only the content-free status fields (`judgment_mode`,
`owner_instructions_sha256`, …) — proposed, not implemented in Z's lane.

## Tests

`tests/test_o_judgment.py` → **37 passed**, covering: topic relay beyond
exact-text matching; owner-input hold beating a relay term; sensitive stop
clause; no-match/conflict semantics of the bounded judge; external-engine
context binding (digest, both keys, frozen context) and destination/text
forgery resistance; narrowing by flags and both backstops; stop decisions;
raise/None/dict/mutated/subclass decisions failing closed with no retry;
expiry, transport-stop, and timeout during judgment; expired sessions
never consulting the judge; exact-rule precedence both ways; forged peer
instructions (capability and hold cases); streaming/owner rows never
reaching the judge; two-direction multi-turn; content-free status/records;
`from_dict` strictness; digest binding; invalid bundles/decisions;
uncertain-send no-retry under judgment; oversized message-id holding
instead of crashing poll; and the Z transport integration above.

Broader runs: O/hands target set (`test_o_*` + `test_hands_core` +
`test_hands_partial_sink`) → **400 passed**; Z suites
(`test_z_browser_transport.py`, `test_z_browser_link.py`, read-only) →
**101 passed, 1 skipped** (Chrome-presence probe). Ownership guard:
`check --cluster O` against base `7f3211d` → 0 denied. Ruff on touched
files shows only the 4 pre-existing `core.py` findings that also exist on
`main` under this ruff version (I001/F811/UP037); no new findings.

## Limitations and handoff

- **No production semantic engine ships in this lane.** The coordinator
  provides and enforces the path; a genuine model judge must be injected by
  trusted setup code. Coordinator-side evidence cannot prove an engine is
  "semantic" — the status flag records the setup path's assertion only.
- **No authenticated owner-seat setup is implemented.** `owner_armed is
  True` remains a fixture precondition. Handoff (daemon/config lanes,
  Z/L-owned): load the owner's instruction file through
  `OwnerInstructions.from_dict`, inject the engine, arm the session, and
  surface status — engine code and instruction files must come from that
  trusted path, never from tab text or model output.
- The engine is synchronous trusted code: no preemption; timeout is a
  post-return clock-delta check. An engine must not retain/log message
  text beyond its decision; the coordinator cannot enforce that.
- `BoundedInstructionJudge` and the backstops are lexical: paraphrases can
  miss (the engine is the primary defense) and a peer can spoof a relay
  term (bounded by fixed destination + caps). Treat clause-relay as the
  owner accepting that trade-off for the deterministic mode.
- Tests are fake-transport/fake-page only: no claim about real Arena DOM,
  completion/readback, background-tab behavior, laptop pilot, or live
  sends follows from them. No live sends were made; PR is for review, no
  merge requested.

## Review round — PR #229 feedback addressed

Responding to the independent combined review (O `1c88154` + Z `270bae8`,
PR #229 comment 7924022305). All four reproduced cases fixed in-lane:

1. **Paraphrased owner questions relayed by the lexical judge.** The
   reviewer's exact case (`Build update: Can you pick between A and B?`
   relayed under a build relay clause) plus four paraphrase/adversarial
   variants now hold via expanded deny-only backstops
   (`test_bounded_judge_holds_paraphrased_owner_questions`). Lexical
   matching is no longer presented as sufficient autonomous judgment:
   the bounded judge is fixture-only, labeled `fixture-lexical` in
   status, and its docstring/README state it cannot prove owner input
   is unneeded.
2. **Semantic availability inferred from a flag.**
   `require_semantic_judgment=True` now always refuses to arm in this
   build — with the shipped `BoundedInstructionJudge` (bespoke refusal)
   and with any injected engine — because no verified semantic component
   or trusted owner setup is wired here.
   `semantic_judgment_available` is always `False`;
   `semantic_judgment_status` / `judgment_mode`
   (`legacy-deterministic` | `fixture-lexical` |
   `injected-engine-unverified`) expose the honest state. No production
   claim is made without actual wiring.
3. **`from_dict` optional defaults.** Omitted `clauses` and omitted
   clause `terms` now default correctly, and list *or* tuple containers
   are accepted for both (`test_from_dict_optional_clauses_and_terms_defaults`
   covers the reviewer's exact bare dict).
4. **Long messages / continuation evidence.** Explicit shared interface
   documented on `ScopedRelayTransport`: transport-advertised
   `single_draft_max_chars` (default 2000; invalid → no trusted send) and
   `continuation_verified is True`. Over-capacity text now requires
   owner continuation consent + protocol id **and** that evidence flag,
   is never truncated, and pauses `continuation_unverified` otherwise.
   Single-draft receipts must prove `parts_total == 1`
   (`single_draft_evidence_invalid`). The shipped Z transport advertises
   neither flag, so combined tests now assert refusal with zero clicks
   over the actual `ScopedTabTransport`, and portion preservation only
   when the evidence flag is set on the instance. Shared final SHAs for
   this combined run: O `core.py`
   `5ba496311acc4583d6d43200149f3465da2c17c62422e52dd32ad86e6b8fa880`;
   Z `transport.py`
   `2907b7359ab7e66a2233296483a0e4ee692005cce1e8256b535a4e95cd7d764a`;
   Z `contract.py`
   `b3d5bd8845f948338992289f3c6b26d5f399beee9c3bd563536e95b8c5365582`
   (Z files unmodified).

Updated validation: `tests/test_o_judgment.py` → **46 passed**; O/hands
target set → **410 passed**; Z suites (read-only) → **101 passed,
1 skipped**. Ruff on touched files: only pre-existing main findings
(verified identical set on the base versions). No real browser, owner
authentication, or unattended enablement is claimed; fail-closed
behavior on error/expiry/stop is unchanged and covered above.

## Review round 2 — per-binding long-message evidence (Z `aa169b6`)

The combined review at O `32a6740` + Z `aa169b6` showed the round-1
global-attribute evidence was incompatible with Z's final interface:
evidence is registered **per destination binding** via
`register_long_message_evidence()` and enforced inside `send()`. Fixed
on the O side (no test-only boolean anywhere; Z files unmodified):

- Shared interface now documented on `ScopedRelayTransport`:
  register (pilot setup, fingerprint-bound per binding) → coordinator
  query/validate → transport enforcement. The coordinator queries
  `long_message_evidence(binding)` for the exact destination binding
  when the transport exposes it, validating binding identity, session,
  tab, conversation, expiry (== binding expiry, > now), capacity type/
  bounds, and literal-bool continuation. The shipped Z transport
  (`aa169b6`) has registration+enforcement but no query getter, so for
  it the coordinator passes no evidence kwargs, lets `send()` enforce
  the destination registry, and verifies the receipt (confirmed,
  complete parts; `parts_total == 1` for promised single drafts;
  `continuation_unverified` refusals pause with zero clicks).
  Transports with neither registration nor query refuse over-capacity
  pre-send. Evidence on the source/opposite binding authorizes nothing.
- The O-local fake transport now mirrors the same register/query/
  enforce contract per binding (including refusal reasons), replacing
  the previous global-boolean test hack.
- Coverage: capacity one-click exact, verified ordered portions with
  exact long-Unicode reassembly, wrong-binding blocked, stale/tampered
  evidence refused, malformed capacity refused, no-evidence refused —
  over both the fake and the actual Z `ScopedTabTransport`.

Exact-SHA combined validation (O worktree overlaid with Z `aa169b6`
`browser_link` + Z survey/link/transport tests, in a scratch tree):
**547 passed, 1 skipped** (Chrome-presence), including Z's
`test_o_relay_long_message_gates_and_exact_reassembly`,
`test_o_relay_registered_capacity_one_click_and_default_blocked`, and
O's combined long-Unicode/capacity/wrong-binding tests — all green by
name. Final SHAs: O `core.py`
`30259b333e92d7069c8560cb94fa4b26194316063859cf8366d8544dc51d07e3`;
Z `transport.py`
`2bf558770d47ce7ffe4808d635c669f6080a8fee89d613d50408a78d713f8890`;
Z `contract.py`
`aa243b99276b3419e7c6f56c34742215e6237db651e27d1b837ecc9ae8c03a97`.
In-tree (older merged Z) the three registration-dependent combined
tests skip honestly; everything else passes. Remaining handoff: Z
exposing a public `long_message_evidence(binding)` getter would let
the coordinator query-first against the real transport too (currently
enforcement+receipt). No semantic engine/authenticated setup or real
browser is implemented; limitation retained, PR stays open.

## Review round 3 — joint getter shape against Z `e6d35b7`

Z's final transport now exposes `long_message_evidence(binding)`
returning `{binding_id, single_draft_max_chars, continuation_verified,
expires_at, session_stopped}` (fail-closed defaults when absent/stale/
stopped). O's round-2 validation required superset fields and rejected
every call, pausing even short relays. Fixed jointly on the O side:

- Validation now matches the joint shape and checks identity against
  O's trusted stored binding: `binding_id` and `expires_at` must match
  the exact destination binding O obtained from `designate()`, expiry
  must be in the future, `session_stopped` must be a literal `False`,
  capacity (`single_draft_max_chars`, with the legacy alias accepted
  only when consistent) must be `None` or a bounded int, and
  `continuation_verified` a literal bool. Optional
  session/tab/conversation fields are validated when present.
- Short single-portion sends (≤2000 chars) never consult long evidence,
  so evidence-shape problems cannot pause ordinary relays
  (`test_short_relay_unaffected_by_evidence_query_shape`).
- Stopped-evidence and malformed-evidence long sends refuse pre-send
  with zero attempts; wrong-binding/stale cases from round 2 retained.
- The obsolete "getter does not exist" assertion in the combined
  refusal test was removed (manager's remaining failure in their
  diagnostic). The coordinator reads no global transport attributes;
  Z's global override isolation remains Z-side on #230.

Exact-SHA combined validation (O worktree overlaid with Z `e6d35b7`):
**557 passed, 1 skipped** (Chrome-presence), zero failures across
O + hands + Z link/transport/survey suites. Final SHAs: O `core.py`
`1f179c82ca935814e6c2d93b5400c5522b4ed836430f42a0bff03c4461935927`;
Z `transport.py`
`08f3da3ae1d80a511f71fc43070e433d9717c6966928150452c8997660810d85`;
Z `contract.py`
`be8287ec3b1e7f70d6e0817c8b1e5a1d65b435d516a5a75c9dea49ddc9771819`
(Z files unmodified). Semantic engine/authenticated owner setup and
real Arena remain missing; limitation retained, PR stays open.

## Review round 4 — verified capacity enforced below 2000 (joint O/Z)

Manager repro at O `1ba8885` + Z `bb94f9b`: destination registered with
`single_draft_capacity_chars=1000`, a 1500-char reply relayed in one
1500-char click. O fix (this round): `_long_evidence_decision` consults
destination evidence at every size. A known capacity — even below 2000 —
is the effective limit: text within it is one draft; text over it requires
owner continuation consent + verified continuation for that destination
and is sent as ordered portions no larger than
`min(2000, capacity)` (transport-enforced, receipt-verified against the
exact expected part count `ceil(len / min(2000, capacity))`, with no
single-draft exception on the query path). No contrary evidence preserves
the shared 2000 default, so ordinary short relays are unaffected. Never
truncated; no-evidence/no-continuation over-capacity refuses pre-send
with zero attempts.

Coverage: boundary matrix 1000/1001/1500/2000/2001 at capacity 1000,
astral-Unicode exact reassembly at portion sizes [1000, 500], per-
destination isolation (both directions), wrong-binding, Stop before any
click, and uncertain-portion no-retry — on the O fake and over the actual
Z `ScopedTabTransport`. The Z-side split-at-capacity enforcement lives on
#230; combined results at the exact final SHAs are posted on PR #229.

## Review round 5 — deterministic portion plan vs newline-aware split

Z `80bf828` enforces known capacity at every size (split at the verified
capacity), but O's round-4 receipt check used the bare ceiling count
`ceil(len / cap)`. Manager repro: 2000 chars at capacity 1000 with
verified continuation — Z's newline-aware `split_portions` correctly
confirmed 3 pieces `[601, 601, 798]`, after which O paused
`portion_evidence_invalid` despite exact ordered delivery. Fixed by
making the portion plan a single deterministic shared contract: O's
`_portion_plan_count` replicates Z's bounded split exactly (window =
`min(2000, capacity)` code points, cut at the last newline at/after the
midpoint else a full slice), and receipts must match that plan's count
exactly — no ceiling-only shortcut, no weakened per-part proof, and an
interrupted/ambiguous batch still stops without retry. Regression
coverage: the manager's exact multiline case, frequent newlines
(`[999, 999, 402]`), capacity 1, both directions, astral Unicode, and
no-continuation zero clicks — on the O fake and over the actual Z
transport. Note O `85490e8` already queries evidence before any
2000-char short-circuit (per Z's coordination note re O `1ba8885`);
absent evidence keeps the 2000 default.

Exact-SHA combined validation (O worktree overlaid with Z `80bf828`
including `test_z_o_coordinator_capacity.py`): **591 passed,
1 skipped** (Chrome-presence), zero failures across O + hands + Z
suites. Final SHAs: O `core.py`
`78d6d8d9cc4db7b531b24a2d6ea39155abdb65a1de24acffa48470111b8ab2a9`;
Z `transport.py`
`9f71883c23281276befc4410dd7360cdcaf0853f616644616637a1d466259d78`;
Z `contract.py`
`f2165ddfcde493073ae366edd3df65b44d71dfd21492355ed296ef09f7733106`
(Z files unmodified). No merge, no live sends; semantic engine/
authenticated setup and real Arena remain missing.

## Review round 6 — canonical fixed-size portion_plan (both sides converged)

Manager pinned Z head `52e945c` as the canonical final contract after
both lanes changed the split in opposite directions simultaneously
(O round 5 mirrored Z's old newline-aware split in the same round Z
replaced it with fixed-size slices, re-desyncing receipts). O now
aligns to `assistant.browser_link.contract.portion_plan`: where
importable, `_portion_plan_count` derives the expected receipt count
from that very function (same source — cannot diverge); otherwise it
uses the exactly-equivalent fixed-size count
`ceil(len / min(2000, capacity))`. The O fake splitter is fixed-size
again, and expectations are updated ([1000, 1000] for the manager
multiline case, [1000, 1000, 400] for frequent newlines). A new
equivalence test asserts O's count == `len(portion_plan(...))` and
exact reassembly across capacities None/1/1000/2000/8000 incl. astral
text. No-continuation zero-click, wrong-binding, Stop, and
uncertain-stop-without-retry coverage unchanged and green.

Exact-SHA combined validation (O worktree overlaid with Z `52e945c`,
incl. `test_z_o_coordinator_capacity.py`): **598 passed, 1 skipped**
(Chrome-presence), zero failures across O + hands + Z suites. Final
SHAs: O `core.py`
`351683415b394ddac479002e4a821c347a2cf6e18ea635e8b3760a23309093de`; Z `transport.py`
`66d40deb54a0443ea1b1448225cb38e0e60b63bc0dd312f7fd9e41278e681f12`;
Z `contract.py`
`b9fdc5973deb430ccbed0a3a76931b018afdc54ddd6048317cf2fdd2cb78c897`
(Z files unmodified). No merge, no live sends; semantic engine/
authenticated setup and real Arena remain missing.

## Round 7 — generalized multi-conversation explicit routes

Owner direction: no two-tab limit, any accessible/designated browser
window, new tabs on demand, automatic relay after owner arming (no
per-message approval), laptop stays usable (no keyboard/mouse/focus
assumption), positive completion evidence before forwarding, exact
long-content preservation (one draft preferred; portions only under
owner-consented verified continuation), fail-closed stop on ambiguity.

O changes (coordinator only; no Z-owned files touched, no hands/UInput
gates weakened, custom transport remains fallback):
- `SessionRules` now binds 2-16 tabs with explicit owner routes
  `(source_tab, destination_tab)`, at most one outgoing route per
  source; empty routes preserve the legacy two-tab mutual route, and
  >2 conversations without explicit routes refuse to arm. Route-less
  designated sources are observed for loop/duplicate bookkeeping but
  never relayed.
- `OwnerScopedRelay.start(..., routes=(("conv-a","conv-b"), ...))`
  validates routes against designated targets; `add_target` adds an
  owner-explicit participant mid-session (designates, baselines
  history without replay, rebuilds rules, revalidates); `remove_target`
  disengages explicitly only with transport release support;
  `discover_tabs` enumerates content-free descriptors when the
  transport supports it and never designates.
- Durable identity: immutable binding (`binding_id` +
  `page_instance_id`) is the identity; tab_id is a lookup hint.
  `_transport_state_ready` revalidates every dispatch against stored
  bindings (present binding_id/page_instance_id/origin/window_id/
  profile_id status fields must match exactly); optional designated
  `window_id`/`profile_id` targets require exact binding confirmation
  (fail closed when the transport cannot confirm). Tab closure or
  navigation surfaces as mismatch -> pause, never silent re-binding.
- Streaming/completion: a streaming route holds its cursor and waits
  on transport completion evidence without blocking independent
  routes in the same tick; timeouts remain failure bounds only.
- Judgment interface coordinated for C: shape unchanged;
  `other_conversation_key` now denotes the route's designated
  destination for that source; the engine still cannot choose
  destinations, alter text, or extend authority. Per-destination
  long-message evidence, portion plan (`portion_plan` pinned), claims,
  Stop, uncertain-send no-retry, and restart reconciliation are
  preserved per route.

Tests (`tests/test_o_multiroute.py`, 27 cases): 3-conversation cycle,
concurrent routes in one tick, route-less source, route validation,
accessible-but-undesignated tab + discovery + owner add (history
baselined, no replay), route_from addition, destination navigation,
tab closure, window-designated target refusal, streaming isolation,
stop race halting later routes, uncertain send + restart refusal,
loop cap across routes, duplicate suppression, owner-draft
preservation, remove_target, long Unicode reassembly with
per-destination evidence, wrong-destination evidence borrowing,
judgment destination follows route — plus actual-Z combined cases
(3-conversation cycle, mid-session add over real transport,
navigation/uncertain fail-closed).

Exact-SHA combined validation (O worktree overlaid with Z `52e945c`,
incl. `test_z_o_coordinator_capacity.py`): **625 passed, 1 skipped**
(Chrome-presence), zero failures across O + hands + Z suites under
real pytest. In-tree O suites: 173 passed / 9 skipped (Z-dependent
cases skip honestly without the overlay). Final SHAs: O `core.py`
`ba0c73d96549f96c51f9da5ff5163a57c8734f9e46a34f69952e703b9851567a`;
Z `transport.py`
`66d40deb54a0443ea1b1448225cb38e0e60b63bc0dd312f7fd9e41278e681f12`;
Z `contract.py`
`b9fdc5973deb430ccbed0a3a76931b018afdc54ddd6048317cf2fdd2cb78c897`
(Z files unmodified). Coordination requests posted to Z (status-row
durable ids, window/profile surfacing, discovery/release capabilities,
owner-draft preservation in send) — all optional-when-present on the O
side, no Z change required for current combined behavior. No merge,
no live sends, no real browser control activated.

## Round 8 — owner-authorized participation, no fixed tab limit, C route wiring

Manager combined review at O `d613d14` + Z `5b85048` + C `d02630b`
(794 passed): owner clarified any number of accessible tabs/new tabs in
an owner-designated window, no per-tab/per-message approval after arm;
O's hard 16 maximum and per-target designation posture, C's fixed
SessionJudge routes, and C's >4k prompt refusal were flagged.

O changes:
- **No fixed participant limit.** The 16 maximum is gone. Structural
  sanity bound is 4096 in `SessionRules`; `RelayPolicy.max_participants`
  is a configurable transparent cap (default None = unbounded),
  enforced explicitly at start/add and reported in `status()`
  (participants, routes, cap, auto-add flag) — never silent loss.
- **Owner-authorized auto-participation.** Arm-time policy may
  designate `authorized_window_id`/`authorized_profile_id` +
  `auto_add_authorized=True` + a route template
  (`auto_route_to`/`auto_route_from`). `sync_authorized_tabs()` then
  adds discovered tabs the transport *proves* are in the designated
  window/profile with reliable origin/conversation identity and an
  applicable template route — no per-tab approval. Unknown window
  identity, other-window/profile tabs, and identity-incomplete tabs
  are skipped transparently (named reasons in the summary), never
  made participants; reliably identifying source/destination is
  unchanged (designate validates exactly, baseline without replay).
- **Judgment for new tabs without re-arm.** Owner instructions may
  use wildcard source `"*"` (clauses and exact rules; exact-source
  rules take precedence), applying arm-time owner instructions to
  later-authorized tabs. Engines exposing `add_route(src, dst)` are
  notified of each arm-authorized new pair (the coordinated C
  capability); a refusing engine stops the session fail-closed.
  Engines without it (C `SessionJudge` today) hold unlisted pairs —
  proven against the actual C class at `d02630b` in the combined
  tree, including the add_route-wired path processing end-to-end.
- **Long text:** O delivers the full text to the judge intact
  (context bound 200k, proven at 10,006 chars); portions are created
  only after a whole-text decision, never from a truncated prefix.
  C-side in-parts provider processing remains C's coordination item.

Exact-SHA combined validation (O worktree overlaid with Z `5b85048`
incl. MCP suites and C `d02630b` `owner_judge.py`/`provider_router.py`/
`test_c_owner_judge.py`; httpx installed in the scratch venv only):
**all suites green — 758 passed before the interop test was added,
1 env-only failure resolved by adding C's router+httpx (103/103 C
tests pass)**; final combined re-run numbers are posted on PR #229.
O `core.py` sha256
`aec98c47960286c521cf9ef112e4a16c1ca3b099b65f38d656fddcf1c2b9e565`.
Z MCP upstream-output parsing remains Z's flagged blocker (not O
files). No merge, no live sends, PR open.
