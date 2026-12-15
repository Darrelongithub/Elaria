# Agent H — WATCH-BUILD-3: the watcher child

## Scope and sync

Read `reports/DISPATCH-WATCH-BUILD.md`, `reports/DISPATCH-WATCH.md`, and
`reports/RPT-H-watch-design-20261127T092452Z.md`. `git fetch origin`:
`origin/main` is at `d2e8728975ecf3c0a5e25366cf218fa138439ac2`, and this
branch (`arena/a991643b-elaria`) is 0 ahead / 0 behind it — nothing to merge.

**WATCH-BUILD-3 only.** No supervisor, no state machine, no overlay
indicator, no `assist watch` CLI, no grounding rewire, no config key, no
daemon spawn, no provider call, and no `OWNERS.yaml` change. Continuous
watching is **not enabled** by this lane; the child is inert until BUILD-4
spawns it.

## What was built

`src/assistant/_observation_linux.py` gains a `watch` mode: a long-running
system-python GI child that walks AT-SPI windows and streams NDJSON deltas on
stdout. The module stays importable without `gi` (every GI touch is inside a
function), so the one-shot `atspi`/`portal` modes and the HW2 suites are
untouched.

**Delta protocol** (one JSON object per stdout line, ASCII, key-sorted):

| Type | Fields | Meaning |
|---|---|---|
| `window` | `key, seq, pid, app, title, rect, output, workspace, visible, focus_rank` | window identity / geometry (Hyprland) |
| `nodes` | `key, seq, state, nodes[], truncated?` | one window's full node set; `parent` is the row index |
| `close` | `key, seq` | window gone; drop its subtree |
| `stale` | `key, seq, reason` | `flood` \| `tree-escape` \| `walk-error`; never draw from it |

`seq` is per window and monotonic. A dropped delta burns a seq, so the
daemon's existing seq-gap → stale rule (BUILD-2) fires exactly as designed.

**Sizes and sources**

- Each line is capped at **64 KiB**. A `nodes` delta that would exceed it is
  truncated (binary search for the largest fitting prefix) and carries
  `truncated:true, state:"stale"` — a partial tree must never become a
  partial target map (same rule as the one-shot helper's `escaped` path).
- **AT-SPI structural events only**: `window:create/destroy/activate`,
  `object:children-changed:add/remove`, `object:state-changed:showing`,
  `object:property-change:accessible-name`, `object:bounds-changed`.
  `WATCH_ATSPI_NEVER` names the two text families
  (`object:text-changed:*`, `object:text-selection-changed`) that are never
  subscribed, because their payload can carry inserted text.
- **Hyprland socket2** lifecycle: `openwindow`, `closewindow`,
  `movewindowv2`, `windowtitle`, `workspace`, `monitoradded`,
  `monitorremoved`. The reader blocks on the socket in a thread (event-driven,
  not polling) and is drained by the tick.
- Window records come from `hyprctl clients -j` (the existing helper's
  pattern), injectable as `snapshot`.

**Flood controls (§8.4)** — `FloodGate`, pure and clock-injectable:

- Per-window token bucket **50 events/s**, global **300 events/s**. A denied
  event is counted (`dropped`) and never spun on.
- **200 ms coalescing** per window: node events mark the window dirty; the
  tick performs at most one re-walk per window per debounce.
- **Sustained flood → frozen**: a sliding 5 s arrival window whose rate
  exceeds the per-window bucket freezes that window (`stale` delta, reason
  `flood`). A short burst the bucket absorbs is not a flood.

**Hardening and failure behaviour**

- `RLIMIT_CORE=0` and `prctl(PR_SET_DUMPABLE, 0)` in the child before any
  source starts, so a core dump cannot write node names to disk (§8.7).
  Refusal is non-fatal (D3): BUILD-4 journals it.
- **Broken stdout pipe → clean exit 0.** `WatchClosed` unwinds the loop and
  stdout is pointed at devnull so interpreter shutdown cannot print a second
  traceback (§8.8). RAM dies with the process.
- **stderr is metadata only.** The top-level handler emits
  `watch.child error=<ExceptionClassName>` — never a message, never a node
  `repr`, never a traceback. All child diagnostics are `watch.child …` lines.
- A walk exception drops that window's subtree whole (`stale /
  walk-error`), never a partial tree (§8.2).

**Testability.** `WatchSession` is pure policy: callers feed it
`on_window_event` / `on_hypr_event` / `on_node_event` and call `tick()`.
`AtspiSource`, `HyprlandSource`, the snapshot and the clock are all injected.
`tests/test_h_watch_build3.py` drives everything with fake event sources and
a fake clock — **no real bus, no compositor, no socket** in CI.

## Privacy rails (what this lane preserves)

- **Rail 1.** The walk reads the role before any property. A `PASSWORD_TEXT`
  node becomes a tombstone row (`sensitive:true`, no `name` key at all) and
  `get_name`/`get_description`/`get_text`/`get_value` are never called; the
  subtree is not descended. D1 geometry-only roles (`label`, `static`,
  `paragraph`, `terminal`, `document`) get a row with no `name` key, so their
  text is never read either. Names are capped at 64 chars.
- The **SECRET name screen stays daemon-side** (`watch_ingest`, BUILD-2).
  The child is system python and cannot import the package; the design's own
  split is "the child walks, the ingest module decides what enters RAM"
  (§4.1, §6). A SECRET name therefore transits the local pipe and is dropped
  before it enters the RAM store.
- **Rail 4.** The child imports no `assistant.*` module and no provider /
  HTTP / TCP client. Its only socket is `AF_UNIX` (Hyprland socket2). An AST
  test asserts this, and a second test asserts the daemon still has no
  `WatchSupervisor` / `watch.state` / `watch_ingest` / `watch_store`
  reference — i.e. this lane did not wire it in.
- Nothing is persisted: no file write, no pickle, no JSON-to-disk. The store
  (BUILD-2) remains the only place a record can live, and it is RAM-only.

## Evidence

`tests/test_h_watch_build3.py` — **27 passed** (sandbox fixtures only):

- Subscription contract: the registered set equals `WATCH_ATSPI_EVENTS`
  exactly; no event type contains `text`; the never-list is the text family.
- NDJSON: compact, ASCII, key-sorted, ≤64 KiB; an oversized `nodes` delta is
  truncated, marked `stale`, and still under the cap.
- Flood: per-window 50/s bucket with refill; global 300/s bucket; 25 events
  inside 125 ms produce **zero** re-walks and exactly **one** after the
  debounce; 200 events/s for 6 s freezes the window with exactly one `stale`
  delta and no further output.
- Lifecycle: `window`/`close` deltas, per-window seq, seq gap left by a
  flood-dropped identity delta; `sync()` emits identity for every window and
  marks all dirty; `openwindow` (with and without a snapshot),
  `windowtitle`, `closewindow`, and unknown events map correctly.
- **Rail-1 canary**: a password node whose name/description/text/value and
  interface getters record-and-raise is walked with **zero** forbidden
  accesses; the canary is absent from the rows and from the journal; the
  tombstone has no `name` key. Escaped descendants produce `stale`, never a
  partial node map.
- Broken pipe returns 0 with no traceback on stderr; a loop error returns 1
  with `watch.child error=RuntimeError` and the canary message absent.
- `_harden()` leaves `RLIMIT_CORE` at `(0, 0)`.
- End-to-end with fake sources: gap-free seq `[1, 2, 3]`, canary absent from
  every line, every line valid NDJSON under the cap.
- `AtspiSource.resolve` maps an event source to a tracked window by the app
  pid (never by reading the source's content).

Regression: `tests/test_h_watch_build3.py tests/test_h_watch_build2.py
tests/test_bug_hw2_atspi.py` — **87 passed**. `ruff check` on both touched
files — clean. `git diff --check` — clean.

Full suite: **3761 passed, 32 skipped, 34 failed**. All 34 failures are
pre-existing on the base commit — verified by stashing this lane and running
the same six files (34 failed, 17 passed). They are
`test_stream_g7.py`, `test_stream_g_primary.py`, `test_stream_h_sensors.py`,
`test_stream_f_wire.py`, `test_live_repro_arm_b.py`,
`test_i_errand_provider_enable.py`, and are caused by the missing
`google-genai` SDK / live-stream extras in this sandbox, not by this change.

## Handoffs — outside-owned paths (BUILD-4 and after)

This lane touched only H-owned paths (`src/assistant/_observation_linux.py`,
`tests/test_h_watch_build3.py`, this report). The next lane needs:

| Path | Owner | What BUILD-4 needs from it |
|---|---|---|
| `src/assistant/daemon.py` | **Z** | `WatchSupervisor`: spawn `/usr/bin/python3 _observation_linux.py watch`, read the NDJSON pipe into `WatchStore`, `stop(reason)` (halt flag, SIGTERM→200 ms→SIGKILL, store clear ≤500 ms), `watch.state` broadcast, `_halt()` hook |
| `src/assistant/cli.py` | **Z** | `assist watch status` / explicit resume arm; the flag-file-only halt path must also stop the watcher |
| `src/assistant/config.py`, `config.toml.example` | **Z / L** | the explicit owner enable + resume config key (watching is OFF by default) |
| `src/assistant/nus_surface.py` | **W** | the `watching` indicator state, shown only while `watch.state=watching` (rail 2) |
| `src/assistant/safety.py` | **D** | halt-flag monitor / shared stop hook (the child itself has no stop authority) |
| `src/assistant/showoff.py`, `src/assistant/modes.py` | **C** | showoff entry and privacy postures call `stop(reason)` |
| `src/assistant/overlay.py`, `src/assistant/presence.py`, `systemd/elaria-*.service`, `ui/**` | H | overlay ack before arming; overlay EOF → `paused/overlay-gone` |

Protocol notes for BUILD-4: consume `window` → `WatchStore.upsert_window`,
`nodes` → `apply_nodes(key, seq, rows)` (rows are re-screened by
`watch_ingest.ingest_delta`), `close` → `remove_window`, `stale` →
`mark_stale`. `nodes.state == "stale"` and `truncated` both mean "do not
draw". A gap in `seq` is already handled by the store.

## Not done, and known gaps

- **No logind listener.** §4.2 lists it as a child source, but the dispatch
  assigns lock/sleep stop triggers to BUILD-4's supervisor. The child's
  `attach(listener)` seam accepts one; nothing subscribes today.
- **AT-SPI registration binding** (`Atspi.Registry` / `EventListener.new`) is
  `[DOC]`-shaped and hedged at runtime; it cannot be executed in this
  sandbox (no bus). Failure fails dark: no listener, no deltas, no
  indicator. BUILD-6's owner run is the first real execution.
- **Hyprland 0.57 socket2 event names** are `[DOC]`; parsing is defensive
  (`split(",", 5)`, numeric fields guarded).
- **AT-SPI-event → window resolution** walks to the app ancestor and matches
  by pid (ties broken by `focus_rank`). It never reads the event source's
  content. Multi-window same-pid apps are the weak case; BUILD-5's
  window-scoped grounding is where it matters.
- **No resource numbers.** S1–S6 are the owner's measurements (§10); the
  sandbox has no compositor, bus, or hardware. Budgets are declared, not
  measured, here.
