# Integration & test report — 2026-12-22

**Author:** integration/test agent (agent 8). Placed under the `reports/RPT-Z-*`
pattern (Z-owned in `OWNERS.yaml`) only so the ownership lint stays clean;
**Z is asked to ratify or move this path** — the author is not Z.
**Branch:** `arena/7916aa04-elaria`, from latest `main` at start
(`e6385ab`, merge of PR #245; verified with `git fetch`, HEAD == `origin/main`).
**Scope honoured:** no file owned by another cluster was edited, no test was
changed to make it pass, no unfinished feature was removed. All restorations
below are **handoffs filed to the named owners** (#248–#251). This work is
sent for combined review via PR; it is **not merged by its author**.

## 1. Test environment (trustworthy, and its limits)

| Fact | Value |
|---|---|
| Interpreter | CPython **3.11.2** (`/usr/bin/python3`) — owner target is Fedora CPython 3.14 (`pyproject.toml`); 3.14 behaviour is **unverified** here |
| Env build | `uv` 0.14.0 installed from PyPI (astral.sh unreachable from this sandbox), then **`uv sync --locked`** → pytest 9.1.1, ruff 0.17.2 exactly per `uv.lock` (52 packages) |
| User | uid 1001 (not root) — chmod-based permission tests are meaningful here, unlike the root sandbox noted in `REPAIR-REPORT-2026-12-22.md` |
| Absent by design | audio devices/PipeWire, Hyprland/Wayland, AT-SPI/GI, `/dev/uinput`, Chrome/Chromium, Wrangler, live API keys, phone/WhatsApp. Outbound net restricted to github/PyPI/npm hosts |
| Bare `pytest` warning | system `pytest`/`python3` has no project deps; all runs below used `uv run pytest` |

## 2. Journal failure — reproduced

**Owner: D** (`src/assistant/safety_journal.py`, `tests/test_journal_log.py`).
Handoff: **#249**. Integration edited neither file.

1. **Suite failure.** `tests/test_journal_log.py::test_clean_journal_verifies_with_numbers`
   fails deterministically (alone and in both full runs):
   `JournalLog.verify()` now returns `duplicate_action_ids: 0`
   (`safety_journal.py:396,433`, added by `cec5beb` for BUG-B11, covered by
   `tests/test_repair_pass_20261222.py:70`), but the exact-dict assertion at
   `test_journal_log.py:228` was not updated.
   `Left contains 1 more item: {'duplicate_action_ids': 0}`.
2. **BUG-B11 dangling-symlink half still open.** `JournalLog._append`
   (`safety_journal.py:188,198`) opens `O_APPEND|O_CREAT|O_WRONLY` with no
   `O_NOFOLLOW`/symlink refusal. Reproduced in a temp dir: a dangling symlink
   at the journal path → `governed()` completes and **creates/writes the
   symlink target**. `REPAIR-REPORT-2026-12-22.md` already flags this half as
   unchanged; it remains D's to fix (fail closed + regression test).
3. **Older reports #73/#74/#75 are fixed in their original form.** The test
   now imports from `assistant.safety_journal`; collection succeeds (the
   failures above are the *new* exact-dict regression, not the old
   `ImportError`). Recommend D/Z close #73/#74/#75 as completed and track the
   residual under #249.

## 3. Lost executable permissions — reproduced, owners identified

Commit `cec5beb` ("Replace project with supplied repaired archive") flipped
**24 files `100755 → 100644` with zero content change**
(`git show cec5beb --summary`: `mode change …` ×24, 0-line diffs).
Current main has **0 executable files** in git. Direct execution fails
(`Permission denied` for `scripts/check_ownership.py`, `console/ci.sh`,
`console/run_bridge.py`); in-suite, `tests/test_event_console_surface.py::
test_fallback_script_enforces_signal_only_notification_and_600s_rate_limit`
fails with `PermissionError [Errno 13]` on `scripts/event-console-fallback.sh`
(**G**). Restoration requested per-owner in **#248** (mode-only, no content
change; integration agent edited none of these paths):

| Owner | Files |
|---|---|
| A | `scripts/record_elaria_samples.py` |
| F | `scripts/capture_source_check.py`, `scripts/daemon_identity.py`, `scripts/file_leg_probe.py`, `scripts/frame_probe.py`, `scripts/limiter_readings.py`, `scripts/live_repro.py`, `scripts/player_probe.py`, `scripts/record_probe_take.py` |
| G | `scripts/event-console-fallback.sh` |
| K | `docs/console-home/render.py` |
| L | `console/build.py`, `console/ci.sh`, `console/run_bridge.py`, `console/serve.py` |
| M | `console/elaria-console-launch.sh`, `console/install_native_launcher.py`, `console/native_launch.py`, `console/native_window.py`, `console/observe_native_bind.py`, `console/verify-native-installer.sh` |
| V | `scripts/storage-census-check.py` (the file in #79) |
| W | `scripts/train_elaria_head.py`; plus `scripts/wake_bench.py` — **pre-existing** non-exec (also non-exec before `cec5beb`); W's decision (chmod +x or drop shebang) |
| Z | `scripts/check_ownership.py` |

Ruff (pinned 0.17.2): current main **106 errors** incl. **21× EXE001**
(20 lost Python files above + `scripts/wake_bench.py`). Parent `cec5beb^`
(checked in a detached worktree): **15 errors, 1× EXE001** (`wake_bench.py`).
So the archive introduced +91 ruff errors: +20 EXE001 (this section) and +71
in the newly-landed files. By owner (current): Z 52, O 19, E 10, F 8, M 4,
L 3, W 3, unowned 2 (`test_repair_pass_20261222.py`), K/A/V/REACH/J 1 each.
Ruff cleanup is **not** applied here — each owner cleans their own files.

## 4. Full-suite results (two identical runs)

`uv run pytest -q` (default addopts `-m "not slow"`), run twice end-to-end:

```
4 failed, 4566 passed, 8 skipped, 1 deselected, 1 xfailed  (255.60s / 253.86s)
4580 collected = 4566 + 4 + 8 + 1 + 1
```

Identical counts in both runs → deterministic baseline, **not** green-but-flaky
and **not** green. The 4 failures (each also reproduced alone):

| # | Test | Cause | Owner(s) |
|---|---|---|---|
| 1 | `test_journal_log.py::test_clean_journal_verifies_with_numbers` | §2.1 exact-dict vs new `duplicate_action_ids` key | D (#249) |
| 2 | `test_event_console_surface.py::test_fallback_script_…` | §3 `PermissionError` on `scripts/event-console-fallback.sh` | G (#248) |
| 3–4 | `test_i_errand_provider_enable.py::test_errand_groq_failure_falls_back_to_journaled_gemini[both params]` | Exact report-key set: actual has extra `groups`, `grouping`, `coverage`, `unconfirmed_candidates` (intentional FIX-HW6 keys, `errand.py:4053-4058`, commit `d5a36cc`) not in I's 16-key expectation (`test_…:175`) | Z producer / I test (#250) |

Note on (3–4): this is **not** the intermittent provider-concurrency failure
mentioned in `REPAIR-REPORT-2026-12-22.md` — it fails identically alone.
That flake claim is **unverified** here and needs its own owner investigation.

**Skipped (8) — every one accounted for:**

| Test(s) | Reason (environment limitation) |
|---|---|
| `test_e_d1_workers_emulator.py:234` (×1) | opt-in; needs `ELARIA_LOCAL_WRANGLER` (Wrangler absent) — this is #217's test, never run here |
| `test_voice_bughunt.py:1767` (×1) | needs live key (VB-13) — never faked in sandbox |
| `test_bughunt_corpora.py:86,106` (×1+×1) | acceptance routed to a dedicated xfail / keep-current-name cases |
| `test_bughunt_corpora.py:232` (×3) | upper-count > word-count parametrized cases skip |
| `test_z_browser_transport.py:2655` (×1) | no Chrome/Chromium on PATH; presence probe only |

**Xfailed (1):** `tests/test_c_owner_judge.py::test_the_coordinator_presents_a_deferred_message_again`
— strict-xfail pinning #242 (O stops the session on any hold; cursor already
advanced). This is a *known, pinned defect*, correctly reported as xfail.

**Deselected (1):** `tests/test_bug6_dictate_capture.py::
test_real_signal_capture_source_produces_a_live_transcript` (`slow` marker;
3:12 / 996 MB live capture per `pyproject.toml`). Not run — needs owner hardware.

**Other checks run:** ownership guard `self-test` 11 OK; `lint` (§5);
`test_repair_pass_20261222.py` + `test_script_help_smoke.py` 8 passed;
browser extension `node --check` ×4 files OK and fake-page harness **26/26 PASS**
(`node v22.22.3`); console `ci.sh` via `bash` + venv python **PASS, exit 0**
(direct `./console/ci.sh` still `Permission denied` — §3) — system python3
fails it earlier on missing `websockets`, an environment artefact, not a defect.

## 5. Ownership lint

`scripts/check_ownership.py lint` → `731 paths; 2 zero-owner; 0 multi-owner`, exit 1.
Unowned: `REPAIR-REPORT-2026-12-22.md`, `tests/test_repair_pass_20261222.py`
(both from `cec5beb`). Filed to Z as **#251**. Every older map-gap path named
in #45/#47/#51/#59/#60/#66/#69/#71 is mapped on current main (verified
path-by-path, §6) — the lint residue is only these two new paths.

## 6. Audit of older open GitHub issues against current main `e6385ab`

54 issues were open at audit start (#29–#244; the 4 new handoffs #248–#251
are excluded). Classes: **FIXED** = acceptance met on main (owner/Z to close),
**PARTIAL** = landed in altered/incomplete form, **REAL** = still unlanded,
**UNVERIFIED** = cannot be proven in this sandbox. Integration closed none.

| # | Verdict | Evidence on current main |
|---|---|---|
| 29 HR-M-1 daemon presence for launcher | REAL (Z) | Launcher still probes the bridge port only (`console/native_launch.py:231-249` HTTP to 127.0.0.1:PORT); no daemon up/presence signal found |
| 33 HR-A-1 SpeechService/AudioGateway wiring | FIXED (close candidate) | `daemon.py:306,314` wires both |
| 34 HR-A-2 capture.stats | PARTIAL (schema superseded) | Landed as `capture.stats` persona-event JSON with the requested fields (`transcribe.py:1285ff`), consumed by `scripts/limiter_readings.py:130` — not a SQL table. Z/S to confirm closure |
| 35 HR-A-3 cli dictate/ptt single impl | FIXED | `cli.py` dictate reuses `ptt.start` (`cli.py:3450`) |
| 38 HR-I-1 exact pins app-wide | PARTIAL/UNVERIFIED | Registry-boundary check exists (`model_registry.py:406`); no app-path wrong/variant/whitespace pin test found. I/Z |
| 39 HR-A-4 guard accepts test_capture_limiter for A | FIXED | Path explicitly A-owned; lint clean for it |
| 40 HR-E-1 drafts table in store.py | PARTIAL (location differs) | Durable drafts table exists in `drafts.py:83` (+`alive/store.py:84`), not Z's `store.py`. Z to confirm IF-1 supersession |
| 41 HR-E-2 caelestia config | FIXED | `config.py:823,1082`, `config.toml.example:592` |
| 42 HR-E-3 draft.approve/reject gate | FIXED (close candidate) | `daemon.py:2305` console gate; `phone_service.py:509ff` safety-journal begin/observe |
| 43 HR-E-4 journal phone pair/send/refusal | PARTIAL | Refusals + `draft.approved` + untrusted inbound journaled (`phone_service.py`); pair/unpair transitions not shown journaled to safety_journal. E/D |
| 44 HR-E-5 phone origin in O detector | PARTIAL | `hands/injection.py:12` ORIGINS includes phone/notification and `phone_service.py:100` calls `hands_suspected`, but the local mirror (`suspected_inbound`) is retained as OR-fallback — acceptance item 2 (remove mirror) unmet |
| 45 HR-E-6 map E tests/reports | FIXED | `tests/test_e_*.py`, `reports/RPT-E-*` owned by E |
| 47 HR-S-3 map storage tests | FIXED (map) | `test_storage_policy.py` → S, `test_wp7_*` → V; residual lint is only §5's 2 paths |
| 49 HR-C-1 canonical kinds/provenance/etc | REAL (Z) | All four sub-items verified unlanded: `MUTATING_INTENTS=("undo",)` (`daemon.py:2163`), `route_intent(text)` no `source=` (`:2183`), `OrganiserService` still without `memory=` (`:326`), `command_min_confidence` still read independently in config/daemon/asr |
| 50 HR-C-2 capabilities/confidence CLI | REAL (Z) | `intents.capability_report()` exists; `cli.py` has no `capabilities`/`confidence` subcommand |
| 51 HR-C-3 map 67 paths + reports | FIXED | Lint: only §5's 2 paths unowned (see #45/#47/#60/#66/#69 rows) |
| 52 HR-S-1 shared capacity/tier persistence | PARTIAL | Tier engine landed (`tiering.py:74-75` 14d/2GB defaults, param'd `classify()`); no config/store capacity+reserve wiring found. Z/S |
| 53 HR-S-2 tier thresholds/reserve config | PARTIAL | Same as #52: engine yes, config keys no |
| 57 conftest teardown flake | FIXED (code) | Guard landed: `getattr(task.get_coro(), "__qualname__", "")` (`tests/conftest.py:114`, L) |
| 58 HR-D-1 journal hooks + empty allowlist | PARTIAL | Daemon `safety_journal` hook landed (`daemon.py:336ff`, passed to Reach/Errand); no standing-allowlist config found. D/Z. (Its owned-tests blocker is fixed: D tests mapped) |
| 59 T benchmark/transition/wiring test | MAP FIXED, FILES MISSING | All three paths mapped to T, but `scripts/storage-benchmark.sh`, `scripts/warm-cold-transition.py`, `tests/test_storage_wiring_t.py` **do not exist on main** — T's work never landed. T/Z |
| 60 test_h_* zero-owner | FIXED | `tests/test_h_*.py` owned by H |
| 64 HR-U-1 storage_purge config + store deletion | PARTIAL/REAL | `preflight.py:326ff` reads `[storage_purge]` with fallback defaults, but no section in DEFAULTS/example and no single-authored `store.py` deletion path found. Z/U |
| 65 README add/add shallow-clone artefact | NOT A DEFECT (close informational) | Verified live: this clone arrived shallow (1 commit, `.git/shallow` present) until `git fetch --unshallow` (→780 commits). Explanation correct; no code action |
| 66 I audit/registry tests denied | FIXED | `test_model_registry.py`/`test_wp0_model_registry.py` → I; `reports/AUDIT-*` → Z |
| 69 draft-review-test.js unowned | FIXED | Mapped to K |
| 71 P branch-only tests structural | FIXED | `tests/test_p_*.py` owned by P |
| 72 census-check owner U vs V | FIXED | Mapped to V on current main |
| 73/74/75 journal collection ImportError | FIXED (original form) | §2.3 — triplicate reports, one root cause; residual failure is #249 |
| 79 ruff EXE001 storage-census-check | REAL, widened | §3: census file is 1 of 21 EXE001 / 24 lost-exec files. Superseded-in-part by #248 (owner now V) |
| 80 hands_core KeyError 'entries' ×6 | FIXED (pending owner confirm) | Oracle test still exists (`test_hands_core.py:358`) but `entries` is gone from it; file **passes in both full runs**. Superseded by the hands/core rewrite |
| 84 OWNERS block-YAML breaks json.loads | FIXED | `OWNERS.yaml` parses as JSON (`json.load` OK; guard self-test 11 OK) |
| 91 real typing path behind gate | IMPLEMENTED, HW UNVERIFIED | `UinputTypeSink` lazy-evdev (`hands/runner.py:140ff`), default-off literal-True gate (`:258`); full suite green for hands. Real `/dev/uinput` on owner laptop unverified |
| 200 HR-V-1 FIX-HW8 clock | FIXED (path differs) | Trusted stamp `persona.py:426ff`, daemon `local-clock` (`daemon.py:5443ff`), regression in `test_z_hw8b_clock.py` (requested L path superseded); passes in full suite |
| 203 HR-V-2 FIX-HW9 gate (voice owner) | FIXED (code; HW unverified) | Fidelity gate in `tts.py:156,1038ff` (`transcription_verdict`, `speech.mismatch`, refuse-before-play/cache); passes in full suite. Live Gemini render unverified here |
| 216 HR-L-1 phase8 FakeVoiceClient | FIXED | Fake now returns `"transcription": text` (`test_phase8_offline_voice.py:628`, L); file passes in full suite |
| 217 D1 emulator duplicate classification | REAL / UNVERIFIED | Test is opt-in and **skipped** here (§4); owner-local HTTP 500 repro not rerun (no Wrangler). E |
| 218 WATCH-BUILD-3 privacy/fail-dark | PARTIAL — code landed, review/HW owed | H report `RPT-H-WATCH-218-20261222.md` + enum-safe roles (`_observation_linux.py:309ff`), incomplete-tree discard; watcher **stays unwired** by design. Distinct from #240 (one-shot path) |
| 220 Z scoped transport mock prototype | FIXED (prototype) | `src/assistant/browser_link/` package + reports landed; live use correctly still gated by #231/#244 |
| 223 Z map + local-only extension | FIXED (map+extension) | `browser/elaria-arena-link/**`, `browser_link/**` → Z; extension + 26/26 fake harness pass here |
| 225 O synthetic end-to-end relay | FIXED (synthetic) | `tests/test_o_coordinator.py` etc. pass in full suite |
| 226 O+Z finish coordinator e2e | PARTIAL/REAL (live) | Synthetic builds landed; real-site/Chrome end-to-end + #244 race + owner-supervised pilot remain. REPAIR-REPORT agrees |
| 231 truncated/incomplete scans falsely confirm | FIXED (code) | `_scan_candidates` fail-closed: truncated own/unknown row → incomplete (`transport.py:1038`), page-cap exhaustion incomplete, pre-dispatch real-readback limits (`:1209ff`); suite passes. Live pilot still gated |
| 235 HR-C-4 map+wire owner judge | FIXED | `owner_judge.py` → C; daemon builds `OwnerJudge(router, JudgeSettings(...judge_section()))` (`daemon.py:1385ff`), `owner_judgment_policy` at arm (`:1454ff`) |
| 236 HR-C-5 document judge/semantic arming | REAL (O) for docs+decision | `hands/README.md:189` still states `require_semantic_judgment=True` always refuses and does not name `OwnerJudge`; hold-ends-session is #242 |
| 237 HR-C-6 commented judge example config | REAL (L) | `config.py:870` `judge_section()` exists, but `config.toml.example` contains **no** judge block (commented or otherwise) |
| 238 HR-C-7 reasoning effort/finish_reason/deadline | REAL (I) | No `reasoning_effort`/`finish_reason` anywhere in `provider_router.py` (grep: no hits) |
| 240 AT-SPI one-shot silently truncates | REAL (H) | Verbatim on main: `atspi()` caps `visited < 1000` (`_observation_linux.py:136`), rows `< 150` (`:172`), children `min(150,…)` (`:181`) with no incomplete/rejection signal. The *watch* walk fail-darks; the one-shot does not |
| 241 HR-C-8 router whitespace + silent 4000 truncation | REAL (I) | `provider_router.py:278` and `:982` still collapse whitespace and `[:MAX_MATERIAL_CHARS]` silently. C's judge fixed-point workaround mitigates the judge path only |
| 242 HR-C-9 present deferred message again | REAL (O) | Verbatim: cursor advanced before verdict (`hands/core.py:2055`), any hold → `self.stop(...)` (`:2065`). Pinned as strict xfail (§4) |
| 243 HR-C-10 allow_multipart through arm path | PARTIAL (Z) | IPC arm param → `owner_judgment_policy` landed + wiring test (`daemon.py:1487-1518`, `test_z_judge_wiring.py:1013`); but no `[judge] allow_multipart` config-file key (`judge_section()` returns only the four JudgeSettings keys) — ties to #237 |
| 244 STOP during final readback = confirmed | REAL (Z), code-inspected | `_poll_readback` pre-checks the latch (`transport.py:1593ff`) but `_evaluate_readback` (`:1073ff`) does not re-check after `host.probe` before `_mark_confirmed` (`:1631ff`, which ignores `state["stopped"]`). Stop landing during the probe still confirms. Existing STOP tests stop during the *scan read*, not the probe. Issue's MCP-fake repro not rerun here — Z to add probe-time regression |

**Duplicate families (do not triple-count):** #73=#74=#75 (one journal
collection defect, fixed); #60/#71/#66/#69/#51/#45/#59/#47 (one map-lint
family, fixed except §5); #203/#216 (one FIX-HW9 gate + its test-fake
follow-up, both fixed); #79 ⊂ #248 (one census file inside the 24-file
exec loss); #235/#237/#243 (one judge-wiring chain: wiring landed, example
config and config-file `allow_multipart` still missing); #218≠#240 (watch
child vs one-shot — related area, different code paths, both tracked);
#220/#223/#225/#226 (coordinator family: prototype/map/synthetic landed,
live finish still real).

## 7. `bugs.md` OPEN rows — cross-check (secondary)

`bugs.md` (L-owned) was not updated by `cec5beb`, so its OPEN table overstates:

- **Verified fixed by tests here, table stale (L to update):** BUG-A4
  (finite-value rejection), BUG-A10 (`nus_pointer.ttl_ms` default), BUG-A11
  (planner trailing-bracket), BUG-C5 (future heartbeat) —
  `tests/test_repair_pass_20261222.py` passes (6 tests incl. these, in the
  targeted run and full suite).
- **BUG-B11:** duplicate-ID half fixed; dangling-symlink half **still open**
  (§2.2); the fix introduced the §2.1 exact-dict failure.
- **BUG-HW9:** fidelity gate implemented in `tts.py` (§6 #203) despite the
  table saying OPEN → FIX-HW9. Live-hardware proof still owed by A/owner.
- **All other OPEN rows** (A3, A5–A9, A12, B5–B10, B12, C2–C4, C6): **not
  audited or closed by this pass** — no evidence here to change their status;
  owners must verify individually. (B5/B6 overlap the #240 AT-SPI area.)

## 8. Exactly what was tested / what remains unverified

**Tested (this env, §1):** full default suite ×2 (4580 tests, §4); the 4
failures alone; journal symlink repro; lost-exec repro (git modes, direct
exec, ruff parent-vs-current); ownership lint + guard self-test; browser
extension node checks + 26-case harness; console ci.sh (via bash+venv);
targeted repair/script-smoke tests (8 passed).

**Remains unverified — do not read this report as covering:**
owner-hardware anything (mic/speaker capture & playback, Hyprland binds,
real AT-SPI trees, `/dev/uinput` typing, phone/SMS/WhatsApp live paths,
real Chrome/Arena site pilot, Wrangler+D1 emulator #217, Gemini Live
render #203); CPython 3.14; the `slow` live-capture test; live-key voice
timing (VB-13); the REPAIR-REPORT provider-concurrency flake (not
reproduced; the errand failure here is a different, deterministic cause);
any ruff *fix* (counts only); #244's MCP-fake repro (code-inspected only).

## 9. Handoffs filed (integration agent did not edit owner files)

| Issue | To | Ask |
|---|---|---|
| #248 | A,F,G,K,L,M,V,W,Z | Restore `100755` on own 24 files, mode-only (§3) |
| #249 | D | Journal exact-dict update + BUG-B11 symlink fail-closed (§2) |
| #250 | Z→I | Confirm 20-key errand report, then I updates exact-set test (§4) |
| #251 | Z | Map the 2 zero-owner repair paths (§5) |

Existing issues needing owner action, per §6: REAL — #29, #38(partial),
#43/#44/#52/#53/#58/#64 (partial), #49, #50, #59(files), #217, #226(live),
#236, #237, #238, #240, #241, #242, #243(config key), #244. Close candidates
for owners/Z (integration recommends, does not close): #33, #35, #39, #41,
#42, #45, #47, #51, #57, #60, #65(informational), #66, #69, #71, #72, #73,
#74, #75, #80, #84, #200, #203(code), #216, #220, #223, #225, #231, #235 —
each subject to the owner re-running its acceptance on current main.

**Combined-review ask:** coordinator merges owner restorations (#248–#251)
together, then re-runs `uv run pytest -q` + `uv run ruff check .` +
`scripts/check_ownership.py lint` on the combined tree. Until then the honest
baseline is: **4566 passed / 4 failed / 8 skipped / 1 xfailed**, ruff 106,
lint 2 zero-owner. The suite is measurably *not* green, and every red item
above is owned, reproduced, and filed — none is papered over.

## 10. Addendum — combined-review comments addressed (2026-12-22, later same day)

PR #252 itself has **no reviews, review threads, or comments** (checked via
REST pull/issue comments + GraphQL `reviewThreads`, all empty; no CI checks
reported). The actionable comments are the coordinator's combined-review
notes on the sibling lane PRs that implement fixes for issues audited above.
Verdicts in §6 are about **main (`e6385ab`)** and stand; this addendum records
what the in-flight PRs/comments change, without crediting unmerged work to main.

- **#249 / journal — D's PR #253 (in flight, not merged).** #253 establishes
  the `verify()` contract (11-key schema incl. `duplicate_action_ids`), fixes
  the exact-dict test, and fixes the `safety.py` dangling-symlink
  *destination* (`check_operation` `exists()`→`exists() or is_symlink()`),
  with policy + end-to-end regressions. Its full-suite line (4,570 passed /
  3 failed) is consistent with §4 minus the journal fix. **Residual not
  covered by #253:** its `safety_journal.py` change is the `verify()`
  docstring only — `JournalLog._append` still opens without
  `O_NOFOLLOW`/symlink refusal (§2.2 repro), a third symlink surface in the
  same BUG-B11 area. Integration has flagged this to D on #253/#249 rather
  than editing D files; D to confirm or fix. #249 stays open until D/Z rule
  on that residual (and HR-D-2/HR-D-3 in #253 cover the `bugs.md` BUG-B11 row
  and the §5 zero-owner paths respectively).
- **#242 / deferred judgment — O's PR #254 + coordinator comments.**
  #254 implements bounded deferred retry in flight (cursor retained,
  `deferred_parts` evidence, 3 attempts / 300 s). Coordinator notes the
  integrated tree overlaps O's `hands/core.py`, and asks for budget-exhausted
  retries (`judge_no_budget` after `judge_deferred`), Stop/expiry during
  backoff, concurrent independent routes, and real `SessionJudge` inventory
  tests — and that C's strict-xfail fixture (one call/day, no refill, normal
  session expiry) **cannot honestly resume**, so the xfail in §4 needs C to
  replenish budget or assert bounded deferral before it can pass. That
  fixture flaw is in addition to, not instead of, the real main defect
  (cursor advances before verdict, any hold stops the session). #242 remains
  REAL on main; resolution belongs to combined review of #254 (+C fixture).
- **#240 / AT-SPI one-shot — H's PR #255 + coordinator comment.** #255 makes
  the one-shot fail closed (cap/NULL/failed-read/escape → explicit
  `incomplete`, pointer/VLM refusal) and finishes #218 watcher review items.
  Coordinator's combined-review note finds a remaining gap in that patch:
  when the focused window cannot be uniquely selected (no/multiple
  candidates) the frame can still look complete and the pixel/VLM path can
  proceed without a sensitive-element map; the integrated tree marks that
  `window-unresolved` and tests pixel refusal. #240 remains REAL on main and
  is **not fully discharged by #255 alone** per that comment. H's reported
  36 full-suite failures were in a bare-venv env missing declared deps and
  reproduce on base there — an environment artefact distinct from §4's
  locked-env baseline (integration did not rerun H's env).
- **#238/#241 + errand #250 — I's PR #262 + coordinator comment.** #262 (in
  flight) implements exact-text-or-`PromptRefused`, one 60 s total deadline,
  honest empty/cut-off replies, and quota-state fixes on the I side of #241.
  It also resolves the §4/§8 "unverified flake" remark: I identified the
  intermittent provider-concurrency fault (a DB check without its lock;
  16/150 failures on main under Python 3.14 → 0/150 with the fix) — a
  *different* test from the deterministic errand exact-key failures, which
  #262 confirms still await Z's answer on #250. Coordinator's combined note
  adds the direct `httpcore` dependency declaration and symlink-safe
  quota-state handling (Z, #261). I's Python 3.14 baseline (main: 4,532
  passed / 38 failed on a machine lacking `_ctypes`; with the fix: same 38)
  is an environment artefact and does not contradict §4's locked
  Python 3.11 numbers; I's reported combined tree (with #246/#247/#252/
  #253/#254/#255 merged in: 4,822 passed / 3 failed on 3.11) is consistent
  with the journal failure being removed by #253-in-combination, leaving
  exec-bit + errand ×2 — integration did not rerun that combined tree.
- **#203 / voice — A's PR #246 + coordinator comment.** Independent review
  there (67 passed on voice/journal-schema suites, silence-detail change
  only, thresholds untouched) is consistent with §6's "#203 FIXED (code)".
  The outstanding ask (focused full-peak vs steady-peak regression) is A's,
  not integration's; no integration action.
- **#217-adjacent / alive Worker — E's PR #247 + coordinator comments.**
  The concurrent-duplicate, R2 `put_once` fallback, and acceptance
  side-effect findings are E's to address (coordinator's follow-up reports
  fixes in the integrated tree, CPython doubles only). §6 #217 (D1 emulator
  unverified here, live Worker unverified) is unchanged; no integration edit.

Net effect on §9: handoffs #248–#251 stand. #249 narrows to the `_append`
residual once #253 lands; #250 still awaits Z; #248/#251 untouched by the
sibling PRs. Coordinator should merge #253/#254/#255/#262 (with the gaps
above) together with the #248 mode restorations, then re-baseline.
