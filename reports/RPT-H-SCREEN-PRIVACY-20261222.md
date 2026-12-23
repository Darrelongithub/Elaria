# Agent H — screen privacy: pointing fail-closed (#240) + watcher review finish (#218)

Branch `arena/65c0a1aa-elaria` from `main` @ `e6385ab`. Lane H paths only;
ownership guard, cluster H: **0 denied paths**.

**The watcher stays off and unwired.** No supervisor, daemon spawn, CLI, config
key, provider call or `OWNERS.yaml` change. Ingestion remains local and
RAM-only with zero acting authority. **Nothing here ran against real AT-SPI,
Hyprland or hardware**; every test drives doubles shaped like the real binding
(`IntEnum` roles/states, `Atspi.EventListener`, AF_UNIX sockets).

## Part 1 — pointing refuses an incomplete accessibility tree (issue #240)

### What was broken

The one-shot `atspi()` helper silently truncated at three caps (150 rows,
150 children per list, 1000 visits), skipped NULL children, and let read
errors escape as tracebacks. `observation._elements()` treated whatever came
back as complete. The issue's fake — an active frame with 150 buttons followed
by an overlapping password field — returned 150 rows, **zero sensitive
tombstones and empty rejections**, so a downstream vision/bbox target could
pass the sensitive-overlap check straight through the missing password.

### The fix

| Layer | Change |
|---|---|
| `_observation_linux.atspi()` | Every cap (`node-cap`, `child-cap`, `visit-cap`), a NULL child, a failed read (`-1` count, any exception) and a descendant escape now fail the **whole** read closed: rows discarded, an explicit `"incomplete": "<reason>"` key rides the JSON, exit stays 0 so the reason reaches the caller. The walk no longer exits silently with a non-empty stack. |
| `observation._elements()` | Raises the new `IncompleteTree(reason)` instead of returning partial rows; rejection counts are still journalled first (metadata only). |
| `observation.capture()` | Catches `IncompleteTree` (journaled `verdict=incomplete <reason>`) and helper crashes (journaled `verdict=unavailable <type>` as before) and marks `Frame.incomplete` — a failed helper read is a failed read, not an empty-but-complete frame. |
| `Frame` | New `incomplete: str = ""` field (fixed reason codes, never content). |
| `observation.ground()` / `semantic_target()` | Refuse **every** target on an incomplete frame — element and pixel alike. |
| `nus_pointer.point_instruction()` | Refuses right after capture, before any AT-SPI or VLM grounding: `refusal="incomplete_tree"`, reply `INCOMPLETE_REFUSAL`, pixels dropped, journal pair `refused` with `reason=incomplete_tree, incomplete=<code>`. |
| `nus_pointer._validate_vlm_output()` | Defence in depth: returns `"incomplete"` so no VLM pixel can be validated against an untrustworthy element list. |

Window-selection rejections (no matching active window, size/origin mismatch,
ambiguous) are covered by the combined-review follow-up below: with no walk
there is no element map at all, so those frames are now `window-unresolved`
rather than apparently complete.

### Tests (new/extended, `tests/test_bug_hw2_atspi.py`, `tests/test_h_screen_privacy.py`)

- Row cap: 149 buttons + password (150 children) → `node-cap`, elements
  empty, element/pixel/semantic targets all refuse, canary never journalled.
- Child cap (the issue's 151-child fixture): `child-cap`, refuses.
- Visit cap via 8×140 hidden rows: `visit-cap`, refuses.
- NULL child → `read-error`; `get_name()` raising → `read-error` (no
  traceback, no private detail in the journal).
- Descendant escape → `tree-escape`, refuses.
- Helper crash (OSError / CalledProcessError / TimeoutExpired) → frame
  `incomplete="read-error"`, refuses; journal keeps the exception type only.
- Control at exactly 150 rows: frame complete, password tombstone present,
  button target still resolves, pixel target over the password rect still
  refused by sensitive overlap.
- Pointer-level: incomplete frame → refusal, no `pointAt`, VLM grounder never
  invoked, journal pair refused with the fixed reason; complete frame still
  points (control); pre-capture sensitive-query refusal unchanged.

## Part 2 — continuous watcher review finish (issue #218)

Reviewed areas: filtering, incomplete-tree handling, disconnects, stop/lock
controls, bounded buffering. Findings and actions:

| Area | Verdict | Action |
|---|---|---|
| **Filtering** (`watch_ingest`, child D1/role logic) | Sound: role-before-property, enum comparison, tombstones for sensitive/unidentified rows, SECRET re-screen and 64-char cap daemon-side, geometry-only roles never named. | No defect. Added a realistic end-to-end test (GTK-shaped login dialog: child walk → wire → `ingest_delta` → `WatchStore`) and a `value_nick`-style `"password-text"` classification test. |
| **Incomplete-tree handling** (child + store) | Sound: every cap/null/failed read/unplaced-node → `IncompleteTree` → window `stale`, never a partial live tree; store seq-gap/over-cap → stale, identity never revives. | No defect in the watch path. The **one-shot** path had exactly this gap — fixed in Part 1. Added a realistic oversized-list test (hundreds of visible rows → `node-cap` → stale, canary absent). |
| **Disconnects** | Socket EOF/error/overflow/bad-event and startup failures already went dark. **Gap: a bus that dies silently raises nothing** — the last walked tree would stay `live` forever (the report's own open item). | Fixed: `AtspiSource.drain()` now probes the desktop every `ATSPI_PROBE_S = 2.0` s; an unreadable desktop loses the source (`atspi-error` → all windows stale → child exits 1). Test: silent death between events goes dark and stays dark. A `None` desktop (not yet up) still means "unresolved", not dead — matching the existing startup contract. |
| **Bounded buffering** | **Gap found:** the queue was bounded at 1024 events, but each `workspace`/`monitor*` event amplified into a full sync inside one drain — measured **131,072 lines / ~21 MB in a single tick** from a full queue of workspace events. | Fixed: `HyprlandSource.drain()` coalesces workspace/monitor events to **one** resync per drain (128 window deltas, seq+1). Test pins one pass per tick and an empty queue. |
| **Stop/lock controls** | Child side verified: source-only (no acting surface), broken pipe → exit 0 without traceback, sanitised stderr, store `clear()` empties RAM in one call, `test_child_is_not_wired_into_the_daemon_yet` still green, child imports no package/provider. | No change needed. The real stop/lock/showoff rails are BUILD-4 and remain cross-owner: supervisor `stop(reason)` + halt flag + lock triggers (**Z**, `daemon.py`/`cli.py`), shared stop hook (**D**, `safety.py`), showoff/privacy postures (**C**). None exist yet; nothing to wire today. |
| **Hyprland socket2 silent hang** | Accepted as designed: EOF/error is the disconnect signal; there is no heartbeat in the design and compositor death ends the session. | Documented only. |

**Privacy invariants re-checked:** text events never subscribed; password and
unidentifiable nodes never read on any path (child, one-shot, daemon filter);
no name/traceback reaches stdout, stderr or the journal; no provider import in
the child; no data leaves the process in any test.

## Evidence

- New/extended tests: 19 (7 one-shot fail-closed + 6 pointer refusal +
  6 watcher review). H suites after the change: **198 passed**
  (`test_bug_hw2_atspi`, `test_h_watch_*`, `test_h_screen_privacy`).
- Directly affected consumers (nus, mouse, surfaces, hands, routing,
  coordinator, stage, journal): **320 passed**, then a broader sweep of
  448 more — green.
- Full suite (`-m "not slow"`): **4524 passed, 36 failed, 34 skipped,
  1 xfailed**. All 36 failures reproduce on the clean base `e6385ab` in this
  environment (voice/stream lanes, `test_i_errand_provider_enable`,
  `test_event_console_surface`, and D's `test_journal_log` repair red) —
  pre-existing, none in an H path, none caused by this change.
- `ruff check` on all six changed files: clean. `compileall src/`: clean.
  `git diff --check`: clean. Ownership guard, cluster H: **0 denied**.
- Watcher off/unwired: no file outside H's lane was touched; the unwired
  guard test passes.

## Combined review follow-up (PR #255 comment, 2026-12-22)

The combined review found one more hole: when the focused AT-SPI window
cannot be uniquely selected (no candidate or multiple candidates) the walk
never runs, the frame shipped with `elements == ()` and `incomplete == ""`,
and the pixel/VLM lane could still ground with a vacuous overlap check.

- `_elements()` now raises `IncompleteTree('window-unresolved')` whenever the
  read produced no rows at all; `capture()` marks the frame accordingly and
  journals `observation.atspi.snapshot … incomplete window-unresolved`.
- The existing incomplete path refuses it end to end (`point_instruction`,
  `ground`, `semantic_target`, `_validate_vlm_output`); the journal detail
  carries `incomplete=window-unresolved`.
- Tests: pixel refusal parametrized over no-window / size-mismatch /
  ambiguous captures in `test_bug_hw2_atspi.py`, plus a pointer-level test
  asserting no `pointAt`, no VLM call and the journal reason.
- A previously live AT-SPI desktop disappearing is covered by
  `test_silent_bus_death_goes_dark_between_events` (live tree first, then
  the probe loses the source and every window stales).

## Not verified / open

- **Real hardware**: how often real applications exceed the one-shot caps
  (large browsers/long lists now refuse rather than truncate — that is the
  requested contract), and real bus-death probe behaviour. No real AT-SPI,
  compositor or laptop was involved.
- BUILD-4/5 consumer rails (supervisor stop/lock, `filter_title`/`filter_app`
  on window deltas, draw-time age check) belong to Z/C/D and are unchanged
  handoffs.
- Pre-existing main reds above remain open in their owners' lanes.

Independent review requested; no merge from this lane.
