ELARIA-REPORT | C=D | R=SAFETY | BR=arena/d3a411e7-elaria | BASE=e6385ab | HEAD=437e9db (+ this report commit) | ROUND=3 | STATUS=GREEN-D

Mandate this round: investigate the failing journal test and the
duplicate-action change; establish the correct journal contract (fix
implementation or test deliberately — not to make it green); review
action-origin and permission handling in D-owned files; hand off any
cross-owner change.

## A. ACCEPTANCE LEDGER

- [PASS] **The failing test is resolved as a deliberate contract, not a
  green-wash.** `tests/test_journal_log.py::test_clean_journal_verifies_with_numbers`
  failed because the 2026-12-22 repair pass (item 5, partial BUG-B11)
  added `duplicate_action_ids` to `JournalLog.verify()`'s output while
  the clean-journal exact-dict pin predated it. Contract established and
  written into `verify()`'s docstring (it was stale — it listed four
  violation classes and omitted the fifth):
  1. **Duplicate action IDs are violations.** An append-only journal of
     uuid4 IDs cannot legitimately hold the same ID twice — a repeat is
     corruption or tampering, counted in `duplicate_action_ids` and
     failed closed (`ok=False`), never a silent overwrite of the first
     record's counts.
  2. **Counting is identity-based.** `actions` counts distinct IDs;
     `duplicate_action_ids` counts every record whose ID was already seen
     (actions + duplicate_action_ids = total action records, so no
     record is hidden); an observation pairs with its ID however many
     times it appears — matching `observe()`/`outstanding()`/`pairs()`,
     which all resolve by ID (record-based counting in `verify()` alone
     would contradict the rest of the module; `observe()` cannot
     distinguish two records sharing an ID).
  3. **A clean journal reports every counter as 0**, including
     `duplicate_action_ids` — the exact-dict test now pins the full
     11-key output schema.
- [PASS] **The BUG-B11 masking repro is now pinned.** The repair pass's
  regression test writes `[action, action]` (no observation) — a shape
  that already verified `ok=False` via `unpaired_actions` on the OLD
  code; its only new signal was the key's existence. The actual masking
  repro from `reports/BUGHUNT-B-20261126.md` —
  `[action(aid), action(aid), observation(aid)]`, which returned
  `ok=True, unpaired_actions=0` — was pinned NOWHERE. NEW
  `test_duplicate_action_ids_fail_verification_bug_b11` asserts both
  shapes: `ok=False`, `duplicate_action_ids==1`, identity numbers
  (`actions==1, pairs==1, unpaired_actions==0`), verdict independent of
  the observation being present. Contract tests: `tests/test_journal_log.py`
  + `tests/test_repair_pass_20261222.py` both green together.
- [PASS] **BUG-B11 part 2 FIXED (permission review finding, D-owned
  file).** `check_operation()` used `dest.exists()`, which FOLLOWS
  symlinks — a dangling link at the destination reported "nothing here"
  and policy answered `within policy`, so a move would clobber the
  directory entry (§4.1 never-overwrite). Now any existing entry (file,
  directory, or link, broken or not) is an existing destination →
  `conflict` (both to `_Conflicts/`, never overwrite) with an honest
  reason for unreadable content. Two regression tests: policy-level
  (`test_dangling_symlink_destination_is_conflict_not_free_space`) and
  end-to-end (`test_bug_b11_dangling_symlink_destination_never_overwritten`:
  dangling victim survives, source lands in `_Conflicts`, undo restores
  `tree_state` byte-identical). The executor's own `os.path.lexists`
  TOCTOU guard (BH-A1) already blocked the syscall — the defect was the
  policy layer's verdict, which other callers trust directly.
- [PASS] suite: **4570 passed, 3 failed, 8 skipped, 1 deselected, 1
  xfailed in 268.60s** (full `tests/`). The 3 failures
  (`test_event_console_surface` exec-bit `PermissionError` on
  `scripts/event-console-fallback.sh`; 2× `test_i_errand_provider_enable`
  report-shape assertion) are **pre-existing**: verified by stashing this
  round's diff and re-running — identical 3 fail on base `e6385ab`.
  Neither touches D files; cause not diagnosed this round (owed: G/I
  owners or the repair pass).
- [PASS] D-owned set: **181 passed** (journal_log, bughunt_safety,
  cleanup_hygiene, disclosure, disclosure_spec, fixtures_and_harness,
  persona_safety_latency, wp0_journal_schema, repair_pass). Directly
  edited suites: **96 passed**. Cross-owner slices pulled by the
  `check_operation` change: executor **25 passed** (phase4,
  bughunt_k_executor, bughunt_k_symlink_hash), reach **45 passed**
  (journal-first wire), hands **275 passed** (core, partial_sink,
  bug_b1_gate).
- [PASS] env triage (NOT code): the bare sandbox venv lacked declared
  deps — `httpx` (5 wp0-schema failures), `google-genai`/`av`/
  `faster-whisper` (30 stream/live `LiveUnavailable` failures). Installed
  declared deps; all 35 → green without code changes. `uv.lock`/pyproject
  untouched.
- [PASS] `ruff check` on all 5 touched files: clean.
- [PASS] ownership guard (real): `check_ownership.py check --cluster D
  --base e6385ab --staged` → **0 denied for D** (5 changed paths, all
  in D globs). Repo-wide exit 1 is carried by 2 zero-owner paths that
  predate this branch (see E, owed to Z).

## B. ACTION-ORIGIN + PERMISSION REVIEW (D-owned files)

- **Attribution holds at the seam.** `begin()` rejects empty/oversized
  actors; every production call site hardcodes its actor (`"phone"`,
  `"reach"`, `"nus_pointer"`, `"errand"`, `"discovery"`) — no
  IPC-caller-supplied string reaches the journal (I5 at this seam).
  `observe()` inherits `actor` and `correlation_id` from the action
  record, so origin cannot be forked on the observation side; callers
  only supply outcome/detail.
- **Deny-beats-consent**: enforced in `governed()` (policy evaluated
  before consent; refusal journaled as a complete pair with
  `consent_present` recorded and `denied: True`; `Denied` carries the
  action_id). Reach writes write-ahead then records DENIED/ROBOTS/
  RATE_LIMITED as `refused` pairs; phone derives `refused` from event
  names. NOTE: `governed()` still has **no production callers** — the
  reference implementation is test-pinned only; production seams
  hand-roll `begin`/`observe`. That is HR-D-1 (daemon hook-points),
  still pending with Z — unchanged this round.
- **Untrusted input (IF-6)**: `note_untrusted_input` persists provenance
  and length only, `disposition=seen_never_used`; callers pass digests,
  never bytes (daemon `file.inspect`/`file.read`, errand, phone inbound,
  reach). Caller failure policy differs (daemon propagates = fail-closed;
  phone `_audit` logs and continues = post-hoc audit only) — recorded
  here as a difference, not a defect: neither path is write-ahead.
- **Permissions**: journal file 0600 / dir 0700 with loose-preexisting
  tightening (tested); halt flag 0600; `open_directory_nofollow` /
  `open_readonly_nofollow` fail closed without `O_NOFOLLOW`; demo-sandbox
  choke point refuses symlinked roots/traversal; disclosure guest audits
  keep category+chars, never the words; `journal_log.py` (WP0 schema
  lines) never raises into a caller. One defect found and fixed: BUG-B11
  part 2 (above).

## C. COMMITS

- `437e9db` [D] SAFETY: establish journal verify contract (BUG-B11) + fix dangling-symlink destination policy
- (this report lands as the next [D] commit on the same branch)

## D. FILES TOUCHED

- `src/assistant/safety_journal.py` D-owned ✓ — verify() docstring = the contract.
- `src/assistant/safety.py` D-owned ✓ — check_operation destination check.
- `tests/test_journal_log.py` D-owned ✓ — schema pin + BUG-B11 repro pin.
- `tests/test_persona_safety_latency.py` D-owned ✓ — policy-level regression.
- `tests/test_bughunt_safety.py` D-owned ✓ — end-to-end regression.
- `reports/RPT-D-journal-contract-20261222.md` D-owned ✓ (`reports/RPT-D-*`).
- Zero out-of-ownership paths. OWNERS.yaml, bugs.md not edited (not mine).

## E. HANDOFFS FILED THIS ROUND

- **HR-D-2 → L (`bugs.md`)**: BUG-B11 status → FIXED, both halves.
  Evidence: `tests/test_journal_log.py::test_duplicate_action_ids_fail_verification_bug_b11`,
  `tests/test_repair_pass_20261222.py::test_journal_verify_reports_duplicate_action_ids`,
  `tests/test_persona_safety_latency.py::test_dangling_symlink_destination_is_conflict_not_free_space`,
  `tests/test_bughunt_safety.py::test_bug_b11_dangling_symlink_destination_never_overwritten`;
  commit `437e9db`; `verify()` docstring documents the contract. The
  dangling-symlink half was explicitly left open by
  `REPAIR-REPORT-2026-12-22.md` and is now closed. Requesting the status
  row update only — bugs.md is L-owned; I did not edit it.
  Observation for L (not asserted by me): rows BUG-A10/A11/C5 also read
  OPEN while the repair report claims fixes — statuses may be stale;
  L/repair-pass to reconcile.
- **HR-D-3 → Z (`OWNERS.yaml`)**: 2 zero-owner paths block
  `check_ownership.py check` at exit 1 repo-wide —
  `REPAIR-REPORT-2026-12-22.md` and `tests/test_repair_pass_20261222.py`
  (both landed with base `e6385ab`, matched by no cluster glob). D's own
  paths are clean (0 denied). Z to assign both to a cluster; the repair
  test spans A/C/D/E content, so Z's call, not mine.
- **HR-D-1 (round 1, Z, `daemon.py`/`config.py`) — still pending**,
  unchanged: hook-points so every governed action produces an action+
  observation pair (the `governed()` rail has no production callers yet).

## F. ASSUMPTIONS

- Base `e6385ab` = latest main as supplied to this branch; repair pass
  (`REPAIR-REPORT-2026-12-22.md`) is on main and its item-5 change is the
  "duplicate-action change" under investigation.
- The identity-vs-record semantics choice (§A.1–2) is a deliberate ruling
  by D as the file owner, documented in-code and pinned by tests; a
  different ruling (record-based counts) would also fail-closed on
  `ok` but would contradict `observe()`/`outstanding()`/`pairs()` and is
  recorded as rejected for that reason, not for convenience.
- Sandbox runs as root; chmod-based unreadability tests (noted by the
  repair pass) are environment-bound here.

## G. NEGATIVES & WHAT REMAINS UNVERIFIED

- 3 pre-existing failures remain (§A) — NOT diagnosed, NOT mine; the
  stash-run proves they predate this branch.
- Hardware/laptop behaviour (real mic, real journalctl lines, undo on the
  owner's tree) unverified — sandbox only.
- `verify()`'s empty-journal `ok=True` still discriminates nothing
  (standing note from rounds 1–2; readers must pair it with `pairs==0`).
- The full suite ran green modulo the 3 above, but this was ONE run in
  one sandbox; the repair pass's intermittent provider-concurrency
  flake did not reappear and was not hunted.
- HR-D-2/HR-D-3 are requests, not completed handoffs — their owners must
  land the OWNERS.yaml/bugs.md edits.

## H. PR #253 REVIEW RESPONSE (integration comment, 2026-12-23T18:03:21Z)

Comment (integration agent, from #252 §2.2 / #249): `JournalLog._append`
opens `O_APPEND|O_CREAT|O_WRONLY` with no `O_NOFOLLOW`/symlink refusal,
so a dangling symlink at the journal path is followed — `governed()`
creates/writes the symlink target (reproduced). Question: in scope for
BUG-B11's second half as D defines it, or a separate D issue?

**D's ruling:** the ORIGINAL BUG-B11(2) text
(`reports/BUGHUNT-B-20261126.md`) names `check_operation()` — that
surface is fixed in `437e9db`. The journal-path write is a **distinct
surface of the same dangling-symlink-overwrite class**, tracked by
#249 §2 — same owner, same file, same fail-closed doctrine. D takes it
in scope of this PR rather than a separate issue; it is NOT conflated
with the check_operation half (the bug row may read "both halves +
journal-path surface" once verified).

**Fixed this round (`safety_journal.py`):**
- New named error `JournalPathRefused` (fail closed, as #249 requested).
- `_append`: `_refuse_symlink()` pre-check runs BEFORE the chmod-tighten
  step and the open (all three follow links — chmod would tighten the
  TARGET, open(O_CREAT) would create/append through it); the open now
  carries `O_NOFOLLOW` so a link planted between check and open still
  fails at syscall time (BH-A1: enforcement at the syscall, not at check
  time); `ELOOP` translates to `JournalPathRefused`.
- `records()`: refuses a symlinked path before the `exists()` short
  circuit — a planted dangling link must read as REFUSED, never as an
  "empty (clean)" journal; a live link must not feed chosen bytes in as
  records. Refusal wins over well-formed content (pinned by test).

**Regression tests (D-owned, `tests/test_journal_log.py`, §3b):**
- `test_dangling_symlink_journal_path_fails_closed` — governed() raises,
  target NEVER created, symlink intact, verify() refuses (not "empty ok").
- `test_live_symlink_journal_path_refused_target_untouched` — target
  bytes unchanged AND mode stays 0644 (proves chmod never followed).
- `test_records_refuse_a_well_formed_journal_behind_a_symlink` — a
  parseable clean journal behind the link is still refused.

**Before/after evidence (same temp-dir repro as #249):**
- base `e6385ab`: `begin()` SUCCEEDED — symlink target created and a
  full action record written into it (verbatim repro of the report).
- fixed: `JournalPathRefused: journal path ... is a symlink — refusing
  to use it (fail closed)`; `target exists: False`, symlink intact.

**Also noted:** #249 §1 asked for exact-match strength preserved —
done (the dict pin is still `==`, gained the one key, not weakened to
subset matching).

Test evidence after this round: journal_log 24/24 (3 new); D-set 184;
JournalLog consumers (reach/nus/phone/bug_a1/bug_a2) 99; full suite
**4573 passed, 3 failed (same pre-existing 3), 8 skipped**; ruff clean
on touched files. Read-side `records()` refusal is pre-check only (no
`O_NOFOLLOW` on the read open) — deliberate: reads cause no write harm,
and the named refusal is the contract; write side carries both.
