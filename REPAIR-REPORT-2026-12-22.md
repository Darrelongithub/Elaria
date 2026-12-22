# Elaria repair pass — 2026-12-22

This pass was made against the supplied `Elaria-main (2).zip` checkout and the accompanying issue summary. Existing files and features were preserved; no live browser, phone, cloud, account, or laptop actions were attempted.

## Changes made

1. **Provider quota values reject NaN and infinity (BUG-A4).** Shared numeric config validation now rejects non-finite values. Provider quota parsing also rejects non-finite request/token/neuron caps before they can become runnable or reach integer conversion.
2. **NUS pointer TTL is part of the config schema (BUG-A10).** Added the existing 12,000 ms runtime default to `DEFAULTS` and `config.toml.example`, matching the existing validator and pointer implementation.
3. **Planner JSON extraction handles trailing prose (BUG-A11).** Replaced the greedy bracket regex with JSON decoder parsing from the first array opener. A valid array is no longer swallowed by trailing prose containing `]`; malformed leading array content remains a refusal.
4. **Future-dated signed heartbeat fails closed (BUG-C5).** A heartbeat more than 60 seconds ahead of the local clock is no longer treated as proof that the phone line is awake. Naive timestamps are normalized to UTC before comparison.
5. **Duplicate action IDs are reported by journal verification (partial BUG-B11).** `JournalLog.verify()` now counts duplicate action IDs instead of silently overwriting the first ID in its map. The separate dangling-symlink overwrite concern from BUG-B11 was not changed and remains open.

Added regression tests in `tests/test_repair_pass_20261222.py`.

## Verification

- Repair + planner corpus + alive-sync tests: **760 passed, 5 skipped**.
- Browser extension JavaScript syntax checks: passed.
- Browser fake-page harness: **26/26 passed**.
- Python `compileall` for `src/` and the new repair test: passed.
- A wider selected test run reached **986 passed, 6 skipped**, but the provider concurrency test intermittently failed in the combined run (it passed when run alone and in a separate focused run). This needs a dedicated concurrency investigation; it is not being marked fixed.
- The permission test `test_unreadable_directory_does_not_mark_known_files_missing` was excluded from the final wider run because this sandbox executes as root, so chmod-based unreadability is not faithfully testable here. An earlier run failed that environment-dependent assertion.
- The complete 4,569-test selection did not finish within the available run window; it stalled during a later live/model transport test. The full suite is therefore **not certified green**.
- Ruff was not available in the execution environment, so lint was not run.

## Still unresolved

This is a partial repair, not a claim that the full issue list is closed. In particular, the remaining items from the supplied report still need their own code review, regression tests, or owner-side verification: Arena's real-site/Chrome pilot and coordinator integration; WhatsApp cloud deployment and incoming-message path; real-laptop screen privacy and pointing; microphone/speaker and voice hardware tests; phone/SMS end-to-end lifecycle and approval checks; broader action-origin/permission auditing; storage recovery/deletion integration; and the remaining failing/flaky or environment-dependent tests.

The repository's own `bugs.md` also contains additional open items beyond this pass. No real sending, deployment, unattended automation, watcher activation, or destructive storage operation was performed.
