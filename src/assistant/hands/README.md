# Hands core — sandbox-only interfaces

[TESTED-ONLY] `SyntheticSpace()` creates a fresh temporary workspace and private
control directory. It cannot be initialized with an owner path. Explicit fixture
seeding/indexing is test setup, not a callable model tool. Close queue handles
before closing the workspace. No service/unit/socket or live transport starts
on import.

[TESTED-ONLY] `Plan` is immutable and strictly parsed. `MockPlanner.advance`
consumes at most one synthetic request reservation and candidate; the caller
must respect a parked result's reason/next eligible time. No sleep/retry loop,
API key, provider SDK, network request or narration call exists.

[TESTED-ONLY] `SandboxCore` accepts only this workspace's `FakeRunner`. Pass
independent synthetic `Expected` re-read oracles for generic exec simulations;
file-operation oracles come from the indexed library state and tool semantics.
No oracle means no execution. `run` posts the privately rendered plan only
after its initial gates; current facts are rechecked at dispatch/resume.

[TESTED-ONLY] A returned `parked` result has a durable `ParkedQueue.pending()`
card. A decision must carry its ask ID and whole-plan digest. Repeated calls
with the same errand ID do not replay finished or uncertain steps; No persists,
stale decisions cannot authorize a revision, and cancellation/mismatch halt
cannot be cleared by changing plan bytes. Re-plan consent cannot execute a task.
Interrupted-to-unknown recovery is an explicit restart operation, not opening
a second connection and deciding another worker must have died.

[TESTED-ONLY] The simulated exec boundary records argv UTF-8 bytes, cwd and a
positively constructed environment; it never calls the OS process launcher.
T1 moves/trash and exact collision repair delegate to the existing
Executor/Store/Journal inside the temporary tree. The synthetic Executor subclass
only disables implicit conflict path rewriting, so approval cannot silently
refer to a different destination after a race. The existing mutation algorithms,
locks, caps, manifests, verification and undo remain in use.

[UNVERIFIED] This is not production confinement or a universal command analyser.
The fixture `SyntheticFacts` carries independent observed effects/dirty roots/
immutables/service choices; real measurement belongs to the ruled broker
integration. Generic task effects are fake. Process-group cleanup is an observed
fake lifecycle, not a demonstrated process-tree kill. No production T0 or T2
execution proof follows from these tests.

[TESTED-ONLY] Data-origin text has no plan-update route. The conservative
injection detector reports the known imperative/structured-plan fixtures; the
structural rule holds even if detection misses another wording. The exact
fixture oracle and immutable subsequent-plan trace are asserted in tests.

[TESTED-ONLY] `Reporter` is a private in-memory console view, not notification or
journal output. The R4 sink accepts only metadata and fixed diagnostics, emits
six/seven fields, and records failures without changing authority. File-operation
write-ahead logging is still the existing safety Journal, not this telemetry.

[TESTED-ONLY] `bridge.BridgeApp` + `BridgeServer` provide the additive standalone
synthetic Unix IPC adapter. They reuse `assistant.ipc.serve`, kernel peer identity
and existing locking. `bridge_state` stores bounded request receipts and small
UI state in the existing synthetic hands.db; it does not replace the ask queue
or operation Journal. Only fixed synthetic fixtures are accepted, not arbitrary
plans, roots or processes. Prepare/disclose and hash-bound Start are distinct.

[TESTED-ONLY] The shipped QML JS controller is tested over a real Unix socket:
typed/button Yes/No, mocked R8, lost replies, fresh snapshots on reconnect,
stale identities, the actual repository file trap and independent tmp rereads.
The CLI mints an ephemeral lab and cleans it on graceful exit. Same-minted-space
reopen is a separate test boundary, not a production restart/recovery claim.
No live model, real task subprocess or desktop notification adapter exists.

[UNVERIFIED] QML loading/rendering/focus, production posture and hardware gate
remain unproven. See `ui/quickshell/hands/README.md`, the bridge report and the
unscheduled scene card. A screenshot is never an approval or execution proof.

## Separate Task I mount

The synthetic core above is not relabelled production. The separately mounted
`headless/` module implements the owner-authorised dedicated-Kitty empty-directory
adapter and exact-argv consent contract. See `docs/hands-headless.md` for its explicit
limits, eight-line daemon call-out, inventory pin, sidebar and hardware-pending gates.
It never attaches adapters to the legacy Kitty mount or the owner's daily terminal.

### Arena coordinator fixture core (issue #219)

`core.py` coordinator section is a deterministic, local fixture-only policy core. It requires `owner_armed is True` for fixture session start and binds
exactly two immutable opaque tab identities to expiring session rules. This
Python boolean is a test precondition, not owner-seat authentication. Incoming
text is untrusted data and cannot mutate policy, select a destination, authorize
costs, or cause unrelated actions. `OwnerScopedRelay.start()` explicitly calls
`designate()` for two targets and establishes bounded read cursors without
replaying history; `poll_once()` relays only complete, verified assistant rows
to the other bound tab. `status()` exposes metadata only and `stop()` is
session-wide. This low-level `Coordinator` is deterministic forwarding only;
the owner-controlled judgment path lives in `OwnerScopedRelay` below and
still needs a trusted injected engine for genuine semantic judgment. The
transport is injected and no production adapter,
CLI, browser, or network integration ships here. Ambiguous identity, incomplete
metadata, stale state, caps, expiry, and uncertain sends fail closed. In-memory
records contain event names and truncated hashes only, not message text.

[TESTED-ONLY] Tests exercise synthetic observations and fake transport. In the
low-level core, message text is never classified to grant or deny authority;
`Please review payload shape.` remains ordinary data there. (In judgment mode
an injected engine does read the text, and deny-only backstops can narrow a
relay to hold; neither can grant new authority.) Routing requires explicitly verified adapter metadata (stable message
identity, ownership/speaker, complete-content status, and echo provenance); its
fields do not default to verified. Missing, unknown, inconsistent, or stale
metadata fails closed. Owner/user messages, streaming content, and relayed
echoes do not re-enter the routing loop; distinct message IDs preserve
identical-content messages, while repeated IDs with conflicting content or
ownership pause. Expiry/clock values and resource limits are type-checked,
finite and bounded; backward clock movement pauses. Claims and each portion
boundary recheck stop, expiry, and ready state. Send results bind to the exact
claimed proposal and are single-use; stale callbacks cannot confirm after stop.
Long Unicode/multiline text is split only at codepoint boundaries into ordered,
identified portions and reassembled losslessly; an uncertain portion halts the
batch and nothing advances or retries. This is not proof of live adapter
metadata integrity, real composer/readback, durable recovery, browser behavior,
laptop controls, or unattended operation. There is no live adapter, cost-bearing
integration, or external action path.

### O-owned end-to-end orchestration contract (#225/#226)

`OwnerScopedRelay` and `ScopedRelayTransport` live in the O-owned `core.py`.
Inject a transport; explicitly arm with literal `owner_armed=True`; designate
exactly two distinct tab/conversation targets; the session baselines existing
history and only processes messages arriving after start. Each read row follows the canonical public schema: stable integer `node_id`,
stable string `message_id`, `speaker` (`assistant`, `owner`, or `user`),
`metadata_verified`, `identity_stable`, `completion_state` (`complete`,
`streaming`, or `unknown`), a consistent boolean `complete`, `state`,
`truncated`, and `relay_echo`. Missing or malformed fields fail closed.
Explicit streaming rows hold their cursor for a later complete read; unknown
completion/identity pauses.
Own messages/echoes advance as data and cannot trigger a loop. Transport status,
binding count and identities are checked before each poll and send; receipt
attempt ID and complete batch confirmation are required. Restart with recovered
in-flight attempts pauses for reconciliation.

`RelayPolicy` supports bounded time, turn/rate/message/page limits and immutable
owner decision rules: `relay`, `hold`, or `stop`, each bound to one designated
source conversation. A SHA-256 digest narrows a rule to an exact message body.
Digest-free `hold`/`stop` rules apply conversation-wide; digest-free `relay` is
ignored to prevent broad forwarding. The message body is opaque data and cannot
alter policy or destination. Default action is `hold`; owner must explicitly opt
into relay. Sends prefer ONE verified draft within the DESTINATION
binding's registered single-draft capacity (shared default 2,000 chars).
Long-message evidence is per-binding, never global: pilot setup registers
it via `register_long_message_evidence(binding, ...)` (Z `aa169b6`), the
coordinator queries/validates it for the exact destination binding when
the transport exposes `long_message_evidence(binding)` and otherwise lets
the transport enforce its own registry inside `send()`, verifying the
receipt either way. Longer content is never truncated and stops by
default; separate portions require all of: explicit
`allow_continuations=True`, a nonempty receiver-protocol ID, and verified
continuation evidence bound to that destination binding — evidence on the
source/opposite binding authorizes nothing. Every ordered portion must
then be confirmed.

The O tests now exercise the actual Z `ScopedTabTransport`/fake-page seam when
`assistant.browser_link` is available, plus the O-local protocol fake. The
combined tests assert that unknown/stale metadata never dispatches. This still
proves fake-only adapter behavior, not actual Arena DOM/owner authentication
or the laptop pilot.

#### Owner-controlled judgment path

Once the owner arms a session (literal `owner_armed=True` remains only a
fixture precondition, not owner-seat authentication; authenticated setup is
future trusted wiring outside this lane), automatic relay needs no
per-message approval. The owner supplies, at setup time only:

- `OwnerInstructions(instruction_id, text, clauses)` — bounded immutable
  guidance: an atom id, free-form text for an injected engine (≤4,000 chars),
  and typed `InstructionClause`s scoped to one designated conversation each
  (`always` / `contains_any` terms / `owner_input_required` /
  `requests_sensitive`, each with a `relay`/`hold`/`stop` action). Its
  SHA-256 `digest` binds id + text + clauses. Trusted setup code can build
  it via the strict `OwnerInstructions.from_dict` parser (known keys only).
  Peer/AI text can never create
  or amend this bundle — a message claiming "new owner instructions" is
  judged as ordinary data under the bundle captured at arming.
- a `JudgmentEngine` (trusted code injected by the setup path) whose
  `decide(JudgmentContext) -> JudgmentDecision` returns only
  `relay`/`hold`/`stop` plus `owner_input_required`/`ambiguous` flags and a
  snake_case reason code. The context carries the instructions, source and
  other designated conversation keys, stable message id, text digest, and
  the text marked `text_is_untrusted_data`. There is no destination or
  rewritten-text field to abuse.

Both must be supplied together in `RelayPolicy` (or neither, for legacy
deterministic mode). `require_judgment=True` refuses session start before
any tab is designated when no engine was injected.
`require_semantic_judgment=True` always refuses in this build — including
with the shipped lexical judge or any injected engine — because no
verified semantic component or trusted owner setup is wired here;
semantic availability is never inferred from a flag or self-description.
Status therefore reports `semantic_judgment_available=False` always, with
`judgment_mode` visibly one of `legacy-deterministic`,
`fixture-lexical` (the shipped `BoundedInstructionJudge`), or
`injected-engine-unverified`. The bounded judge is a deterministic
reference engine over the clauses (lexical substring matching,
most-restrictive action wins, no match = ambiguous hold), explicitly
**not** semantic judgment and not sufficient for autonomous judgment:
paraphrased owner questions can miss the backstops, and a peer can spoof
a relay term — relay still goes only to the other designated tab under
all caps.

Decision precedence in `poll_once` (after all row/proposal hard gates):

1. Exact owner `hold`/`stop` rule → hold/stop, judge not consulted.
2. Judgment mode: engine decision, re-validated (exact type, literal bool
   flags, reason-code shape), with session/transport authorization and the
   session clock rechecked before and after the synchronous call.
   Unavailable, malformed, timed-out (`judgment_timeout_seconds`), or
   state-changed-during-judgment → hold (session pauses). `ambiguous` or
   `owner_input_required` → hold. Deny-only lexical backstops (explicit
   owner-decision prompts; credential/payment solicitation) also narrow a
   relay to hold — they never grant one. Engine `stop` → session stop.
3. Exact owner `relay` rule → relay (judge not consulted), still narrowed
   by the deny-only backstops in judgment mode.
4. Legacy mode: `default_action`, unchanged.

A final `hold` pauses/stops the session (the held message stays intact in
its source tab; a fresh session baselines history and will not replay it).
The sole resumable hold is `judge_deferred` from a judgment engine that
also exposes `deferred_parts(context) -> int`. The coordinator keeps the
cursor before that completed row and re-presents the same immutable source
binding, message ID and exact text on later polls; it does not create a new
proposal or charge another message/turn. The judge owns part progress: a
positive count is required before retry and after every deferral, and a
missing, invalid, zero or regressing count stops rather than restarting
from part one, even when a later read is empty or temporarily streaming.
A subsequent `judge_no_budget` with existing positive
progress is treated as the same bounded deferral; a first/no-progress
budget hold remains final. Other holds (including owner input, ambiguity,
route refusal and a stop decision) are final.

`RelayPolicy.max_deferred_attempts` defaults to 3 (including the first
judgment call, configurable 1–16); `deferred_timeout_seconds` defaults to
300 seconds (configurable `(0, 600)`, shorter than C's 600-second progress
TTL). The elapsed bound includes judgment time and applies even if a read
returns no rows. A terminal deferral keeps the Z-compatible tick detail
`judge_deferred` but stops the coordinator; `status().reason` reports
`deferred_attempts_exhausted`, `deferred_timeout`, `deferred_no_progress`,
`deferred_progress_invalid`, `deferred_progress_regressed`, or a source/
route/clock change. The live status exposes only `deferred_message_count`,
per-source attempt/part counts and timestamps; no message text is exposed.
A changed completed body under the same stable ID fails closed: it never
replaces the observed proposal or starts judgment over. The node ID,
message ID, source binding and route must also match; a changed row ID,
speaker/echo or inconsistent completion state is terminal even when streaming.
The same row may temporarily
stream again, but it must return to the exact original completed body.
Streaming rows never reach judgment. Independent routes continue while one
source is deferred; later rows on that same source wait behind it. Stop,
expiry, transport uncertainty and restart are
never permission to replay a possibly sent message. Deferral state is
in-memory; a fresh session baselines history and does not replay it.

`status()` also adds content-free `judgment_mode` (string above),
`judgment_engine_available`, `semantic_judgment_available` (always false
in this build), `semantic_judgment_status`, and the instruction id/digest
only. Coordinator records hold the judgment reason code (truncated),
never message or instruction text.

**Z coordination:** no Z wire change is needed. Judgment sits above the
transport: it consumes only the canonical validated rows Z already emits,
and `send` is called with the original text and the other designated
binding after a relay decision. A known destination capacity is enforced
at every size — including below 2,000 chars: whole text over the verified
capacity goes only to ordered portions no larger than
`min(2000, capacity)` with owner consent + verified continuation, or
refuses pre-send; receipts must prove the exact expected part count
derived from the canonical Z `contract.portion_plan` (fixed-size
portions; one draft when a known capacity covers the text).
Long-message evidence follows the shared
interface in `ScopedRelayTransport`'s docstring: per-binding registration
(Z `register_long_message_evidence`, fingerprint-bound, dies with
expiry/stop), coordinator query+validation when the transport exposes
`long_message_evidence(binding)`, transport enforcement inside `send()`,
and one-draft `parts_total==1` receipt evidence. Z (`e6d35b7`) now
exposes the query getter (`binding_id`, `single_draft_max_chars`,
`continuation_verified`, `expires_at`, `session_stopped`); the
coordinator validates it against its trusted stored binding and queries
first, with transport enforcement as the backstop. Short single-portion
sends never depend on long-evidence shape. Z's daemon currently surfaces
participant count and tick/sync snapshots, not the O route inventory;
forwarding the content-free route status fields above to the browser/CLI
is a Z-owned display handoff, not a wire change to the transport.

**Multi-conversation routes (generalized):** a session may designate
any number of conversations (structural bound 4096; optional
transparent `RelayPolicy.max_participants`, default unbounded and
reported in status) with explicit owner routes
`(source_conversation_key, destination_conversation_key)` (at most one
outgoing route per source; empty routes keep the legacy two-tab mutual
route, and >2 conversations without explicit routes refuse to arm).
Accessible tabs are never automatic participants: discovery
(`discover_tabs`, content-free) never designates, and a tab joins only
through the owner-explicit `add_target(target, route_to=..., route_from=...)`,
which baselines its history without replay; `remove_target` disengages
explicitly when the transport supports binding release. Durable
identity is the immutable binding (`binding_id` + `page_instance_id`),
never the tab number alone: status rows are revalidated before every
dispatch (present binding/page/origin/window/profile fields must match
the stored binding), optional owner-designated `window_id`/`profile_id`
targets require exact binding confirmation, and tab closure/navigation
fails closed. Completion evidence comes from transport row state (a
streaming route waits without blocking independent routes; timeouts
remain failure bounds only, never proof of completion). The judgment
interface is unchanged in shape: `other_conversation_key` is the
route's designated destination for that source, and the engine still
cannot choose destinations or alter text. Arm-time owner instructions
may use wildcard source `"*"` for later-authorized tabs (exact-source
rules win), and engines exposing `add_route(src, dst)` are notified of
arm-authorized new pairs. The optional `routes()` inventory distinguishes
an already-existing pair from a refused new one when `add_route` returns
`False`: C's current method returns `False` for both. `status().routes`
and `route_count` show effective routes (accepted or legacy-unverified,
never explicitly refused); `designated_routes` preserves the owner
requests, and `judgment_routes`, `refused_judgment_routes`,
`unverified_judgment_routes` and `judgment_route_states` expose the exact
state without text. An explicit refusal cannot be overridden by an exact
owner relay rule. With arm-time `authorized_window_id`/
`profile` + `auto_add_authorized` + a route template,
`sync_authorized_tabs()` admits transport-proven tabs from the
designated window/profile without per-tab approval; unproven or
unrelated tabs are skipped with named reasons, never participants. Its
summary separately reports `judgment_route_states` and
`refused_judgment_routes`, so a participant can be visible without
claiming that its route was accepted by the judge.

**Limitations:** the engine is synchronous trusted code — there is no safe
preemption, only a post-return clock-delta timeout; an injected engine
must not retain/log message text beyond its decision (not enforceable
here); the lexical backstops and bounded judge miss paraphrases the
engine must catch. O ships no production engine, owner-seat authentication,
or persistence: C/Z own those integrations and must verify them separately.
Tests use scripted judges plus the real C `OwnerJudge`/`SessionJudge` and
Z transport with a fake provider/browser, never a live owner session.

### IF-6 observation boundary

Use `load_observation(DataInput(origin, text), record=...)` for inbound or
fetched text. Supply a journal adapter that commits `(origin, sha256, verdict)`
with the source/session context or raises. Hand the returned `DataInput` to
planning as data; never construct an `OwnerIntent` from its text. Detection is
only diagnostic: even an `observed` verdict grants no dispatch authority.
`SandboxCore` records the metadata in its local queue database, not in the
operation/undo ledger. Production journal and daemon wiring belong to D/Z.

## Text injection (O-HANDS, sandbox only)

`TypingRunner` in `runner.py` is the only route for a `type` step. It keeps the
same gate as every other step: owner decision bound to the plan digest, then claim,
then readback verification. Text only: one printable string, at most 200 characters,
no control bytes, no mouse, no chords, no `call PLUGIN ACTION`.

- `SyntheticTypeSink` is the only sink the core can verify and run. It records text in memory.
- `UinputTypeSink` is the real-keyboard seam. It is off unless `typing_enabled(config)`
  reads a literal `True` at `[hands.typing] enabled`. It refuses with
  `evdev-absent` or `uinput-absent` when those are missing. When enabled with both
  preconditions met, it emits evdev `EV_KEY` press/release pairs (one `SYN` after
  each state change) for printable ASCII only on a US-layout key map; shift is
  held only across the upper form of a key, never as a control chord. Non-ASCII
  printable characters are refused rather than guessed. `evdev` is imported lazily and an injectable
  `evdev_factory` (trusted test/hardware hook, never from config, plans or data)
  returns an evdev-like module so tests run with a fake device. No
  `python-evdev` install and no uinput rules ship with this repo.
- The real sink still has **no readback** (`has_readback = False`, `last_typed()`
  is always `None`): a keyboard cannot prove what a focused window received.
  `SandboxCore` therefore refuses the step before calling `type_text` on it; no
  real keystroke is ever marked verified. Emission is reachable only by a
  trusted caller that already holds an open gate (e.g. `TypingRunner.run` in the
  fake-device eye-check). Nothing here has been run on hardware.
- Every refusal is logged: the core emits a `hands.step` row, and the sink logs
  the reason (`disabled-by-config`, `evdev-absent`, `uinput-absent`,
  `invalid-text`, `unsupported-character`, open/write failures) at WARNING.
  Config wiring for `[hands.typing]` is not yet in `config.py` (owned by Z) or
  `config.toml.example` (owned by L).

### BUILD-4: mouse fixture

`run_mouse_fixture` is a click-only tier-3 path. It accepts canonical `Plan`
steps (`click`, tier 3, no env overrides) with argv `(window, role, name,
before_screen_hash, after_screen_hash)`. It uses shared observation grounding
for exact accessible buttons, not OCR or vision guesses. A simulated local
owner prompt receives the exact batch and must echo its digest and fresh nonce.
The synthetic queue burns the batch before dispatch and logs each click before
emission. Exact screen mismatches, repeated target/state pairs, cancellation,
the runtime halt file, and the 90-second execution deadline all stop the batch.
The 12-click reservation is cumulative per errand, including interrupted runs.

No production call site, owner-seat authenticator, compositor adapter, desktop
stop binding, or live input sink ships with this fixture. The safe-surface flag
is independent fixture evidence, not a credential/checkout classifier for real
windows. Drag, scroll, arbitrary coordinates and button holds are unsupported.
Exact screen hashes are deliberate for deterministic fixtures; a live build
needs independently verified effects, trustworthy focus/safety/seat evidence,
and a race-safe input boundary. Do not connect this fixture to real input.
API budget: zero calls. No hardware verification claimed.
