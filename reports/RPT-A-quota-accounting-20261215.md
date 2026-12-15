# RPT-A · Quota accounting enforcement (Prompt A)

**Date:** 2026-12-15 · **Lane:** A · **Branch:** `arena/92377bfa-elaria` (base `501d366`)
**Scope:** `BUG-A3`, `BUG-A4`, `BUG-A8`, `BUG-A12` — uniform, enforceable quota accounting.
**Not** a pricing change: every cap, plan and free-tier marker in config is untouched.

Result: **3825 passed / 32 skipped / 1 deselected / 5 failed** — the same five failures
exist at base `501d366` (proved below), so the suite is at parity with one new gate
(two new test files, 42 tests) and no regressions.

---

## 1. What was verified, not assumed

The prompt listed four suspected gaps. Each was reproduced against `501d366` before
anything was changed. Two needed restating; two more were found while verifying.

| # | Claim as given | Verified? | Evidence at `501d366` |
|---|---|---|---|
| 1 | `gemini_client.generate_audio()` opens a Live session without passing through `_check_quota()` | **Partly.** `GeminiClient.generate_voice()` *did* call `_check_daily_cap` (`gemini_client.py:1023`). The live bypass was real one method further down. | `_sdk_transcribe()` and `transcribe_batch_async()` (live `_SdkTransport` legs) never called `_check_daily_cap`, while the non-SDK leg went through `_call_once` → cap. So mock tests showed a cap that production did not enforce for STT. Neither leg journaled before `files.upload()`, so a SIGKILL mid-upload left the most expensive call invisible (I6). `generate_voice` was capped but had no declared policy row, and `_record_model_verification()` / `runtime_dir()` created `0755`/`0644` paths. |
| 2 | `transcribe_batch()` logs `is_user_turn=0`, purpose `housekeeping:transcribe_batch` | **True, and intended** — the defect was that the *charging* was inconsistent, not the attribution. | The housekeeping class is an attribution fact (it is not the owner conversing), and housekeeping is **not** an exemption: the batch STT rows were charged only on the mock path. |
| 3 | Router reservations/cooldowns are overwritten across `ProviderRouter` instances | **True.** Measured: five organiser reservations collapsed to **1** once the daemon's long-lived pointer router saved its own memory. | `QuotaState` kept a per-instance `_buckets` dict and rewrote the whole file. `used()` and `snapshot()` also answered from that memory. |
| 4 | Non-finite quota values (`inf`/`nan`) grant unlimited capacity | **True** at three layers: `[quota.models.*] rpd` (a plain `> 0` check accepted `inf`), `ProviderModelCap.cap()`, and `QuotaState.reserve()` (`used + cost > cap` is never true against `inf`). | `quota.models.flash.rpd = inf` validated clean and enforced nothing. |

Found while verifying (all fixed):

* **A3** `personality()` never released its reservation when the adapter raised, so one
  network timeout permanently burned a slot of the owner's 20/day escalation budget.
* **A3** `material()` caught its own 429 and released the reservation *without* landing a
  cooldown, so the next call hammered the rate-limited provider again.
* **A3** `assist cost` printed `Degradation ladder: G0 — both pinned Gemini routes available`
  while `GeminiClient._check_daily_cap` was refusing every call (the ladder read only
  `provider-router-state.json`, where Gemini `used` stays `0.0`).
* **A3** the ladder's `G0` branch tested only `flash`: a *flash-lite*-exhausted day still
  rendered "both pinned Gemini routes available".
* **A12** `_dispatch()` hardcoded `is_user_turn=False`, `mode="mock"` and `cost_usd=0.0` on
  every routed row, and `rpm`/`tpm`/`tpd`/`reset_tz` were parsed, validated and never
  enforced.

---

## 2. The proposed policy table

One table, in code (`cost.py`: `_QUOTA_PATH_ROWS` / `QUOTA_PATHS`, `quota_path()`,
`quota_path_for_purpose()`, `classify_purpose()`), reached by every wire path. Two gates:

* **`gemini_daily_cap`** — the owner's Gemini allowance, counted from the `llm_calls`
  ledger (`mode != 'mock'`, `provider in ('gemini','unknown','')`), per-model RPD
  (`min(rpd, rpd_cap)`) plus the global `[quota] daily_call_cap`.
* **`provider_bucket`** — a `[quota.providers.*]` reservation (`QuotaState`): day/RPM/TPM/TPD
  buckets, all-or-nothing, settled with measured tokens. Router-only.

| Path id | Purpose (match) | Class | `is_user_turn` | Gate(s) | Call sites |
|---|---|---|---|---|---|
| `chat_turn` | `user_turn` | user turn | 1 | Gemini daily cap | daemon chat reply (`generate`, `generate_async`, guest fallbacks) |
| `revoice_material` | `revoice:material` | user turn | 1 | Gemini daily cap | router personality re-voice of untrusted material |
| `phone_draft` | `phone.draft` | user turn | 1 | Gemini daily cap | `phone_service._gemini_personality` → `generate(..., is_user_turn=True)` |
| `ack_warm` | `housekeeping:ack_warm` | housekeeping | 0 | Gemini daily cap | ack/cache warming |
| `voice_catalogue` | `housekeeping:voice_catalogue` | housekeeping | 0 | Gemini daily cap | live voice catalogue probe |
| `cleanup` | `housekeeping:cleanup` | housekeeping | 0 | Gemini daily cap | `cleanup.py` |
| `organise` | `housekeeping:organise` *(prefix)* | housekeeping | 0 | Gemini daily cap | material fallback when no diverted provider can serve it |
| `guest_turn` | `housekeeping:guest_turn` | housekeeping | 0 | Gemini daily cap | `daemon.py` guest lane |
| `drain_chat` | `housekeeping:drain_chat` | housekeeping | 0 | Gemini daily cap | `offline_queue.py` |
| `transcribe_live` | `housekeeping:transcribe_live` | housekeeping | 0 | Gemini daily cap | `transcribe.py` live STT |
| `transcribe_batch` | `housekeeping:transcribe_batch` | housekeeping | 0 | Gemini daily cap | `transcribe_batch`, `transcribe_batch_async`, `_sdk_transcribe` |
| `voice_speech` | `housekeeping:voice_speech` | housekeeping | 0 | Gemini daily cap | `generate_voice` (native TTS) |
| `organise_tier` | `housekeeping:organise:tier` *(prefix)* | provider | 0 | Provider bucket | `planner_llm` → `router.material(...)` |
| `reach_summarise` | `reach:summarise` | provider | 0 | Provider bucket | `reach/summarise.py` |
| `pointer_grounding` | `nus_pointer.grounding` | provider | 0 | Provider bucket | `nus_pointer` frame grounding |
| `errand_analyze` | `errand:` *(prefix)* | housekeeping | 0 | either (whichever serves it) | `errand.py` content analysis |

`quota_path_for_purpose("housekeeping:organise:tier1") → organise_tier` (longest match
wins, so the diverted planner row can never be mistaken for the Gemini `organise` fallback).

**Wire map (`gemini_client.WIRE_PATHS`)** — every method that can reach `self._transport`,
with the row it is admitted under:

| Method | Row |
|---|---|
| `generate`, `generate_async` | `chat_turn` (+ ack/cleanup/organise/guest/drain via the call's purpose) |
| `generate_voice` | `voice_speech` |
| `transcribe_batch`, `transcribe_batch_async`, `_sdk_transcribe` | `transcribe_batch` |
| `_call_once`, `_call_once_async` | `None` — the row is resolved from the caller's purpose, never a default |

### Invariants (and where they are enforced)

1. **Housekeeping is never an exemption.** `QuotaClass.HOUSEKEEPING` changes attribution,
   not charging: `transcribe_batch` and `voice_speech` are admitted exactly like chat.
2. **A purpose is served by exactly one gate, never neither.** Unknown path id →
   `QuotaPolicyError`; unknown purpose → a synthetic `unclassified_*` row that is *still*
   gated (housekeeping by default, user turn if the caller says so).
3. **A `provider_bucket` row may not reach `GeminiClient`.** `_admit()` refuses it by name —
   a "material" workload sneaking through the Gemini client is the A8 bypass.
4. **One door.** `_admit()` is the only place that consults `_check_daily_cap`; the AST test
   in §5 fails if a new transport-touching method skips it.

---

## 3. Decisions taken in code — **each one needs owner approval**

These are the choices I could not derive from the repo. Each has a safe default already
implemented; none invents a commercial term.

1. **TTS is counted like chat (no audio allowance).** `voice_speech` is admitted on the same
   Gemini daily cap as `chat_turn`; it is attributed housekeeping so `assist cost` can show
   it separately. I found **no free-tier statement giving native audio its own allowance**,
   so claiming one would be a pricing claim. *Alternative if the owner has evidence of a
   separate audio quota:* add a dedicated counter and cap in `[quota]`, keep this row charged.
2. **Batch transcription stays `is_user_turn=0` but is charged.** Transcription is the
   machine's work, not the owner conversing, and the housekeeping class is used by
   `calls_by_purpose_since` reporting; it is nonetheless charged to the same cap.
   *Alternative:* a separate transcription allowance (see 1).
3. **`phone.draft` is a user turn; `errand:` analysis is housekeeping.** A draft in Elaria's
   own words is owner-facing output; errand analysis is machine summarisation that may be
   served by either gate. *Alternative:* treat errand analysis as a user turn — this would
   change the owner report's user/housekeeping split, no cap value.
4. **Provider day buckets are graded in `reset_tz`** (`[quota.providers.*.models.*]`,
   default UTC; a bad zone is a config error). No shipped config sets it, and the legacy
   UTC key shape is preserved so existing state files load unchanged.
5. **A 429 parks the bucket for `retry_after`** (default 300 s when the provider sends
   nothing usable) and releases the reservation with **zero** spend, on both `material()`
   and `personality()`.
6. **Token windows are admitted on an estimate and settled on the measurement.** `tpm`/`tpd`
   are claimed from `estimate_tokens(contents)` (never 0), then `settle()`d with the actual
   `tokens_in + tokens_out`. A cap can therefore be exceeded by at most the final call's
   tokens, and the next call is refused. Refusing before dispatch instead would require
   knowing the answer length.
7. **The "flash-lite exhausted, flash available" rung is `G1` with its own reason**
   ("replies stay short until the quota window resets"). The vocabulary stays G0–G3.
   *Alternative:* a new rung name (`G1b`) if the owner wants escalation-degraded and
   workhorse-degraded to be distinguishable by letter.
8. **Mock mode spends nothing and is not cap-checked**, and `mode='mock'` rows are excluded
   from every count. This keeps `GEMINI_MODE=mock` usable offline; a mock run cannot lock
   the owner out of real capacity. (Unchanged from base behaviour.)
9. **`ProviderResult.records_own_cost`** (new, default `False`): a delegating adapter — the
   phone lane pins `GeminiClient`, which already writes its own costed row — must not be
   priced a second time. Default preserves today's single costed row.
10. **Contract change: `gemini_calls_since()` fails closed.** A store with neither `_conn`
    nor a callable `calls_since` now raises `QuotaPolicyError` instead of being read as
    "zero calls so far". Test doubles need the seam (`tests/test_response_extraction.py`
    `_FakeStore.calls_since`); an unreadable count must never become unlimited capacity.
11. **`_dispatch()` ledgers the caller's own purpose**, with `is_user_turn` and the class
    taken from the table. Coarsening the purpose to the policy row's purpose broke
    `errand`, which reads `llm_usage_for_purpose(f"errand:{id}:step:{n}:content.analyze")`.
12. **The ladder may not claim availability the enforcer would refuse.** `ladder_state()`
    readiness is `max(state file, gemini_calls_since(day_start_iso))` against the same caps
    `_check_daily_cap` uses.

---

## 4. What changed, file by file (owned files only)

* **`cost.py`** — the policy table + `QuotaClass`/`QuotaPath`/`quota_path`/
  `quota_path_for_purpose`/`classify_purpose`/`QuotaPolicyError`; `gemini_calls_since`
  (ledger grain, fails closed) used by both the client and the ladder; finite-cap guards in
  `ProviderModelCap` and the `[quota.models.*]` parser; `WINDOW_UNITS`/`window()`/`windows()`
  `reset_zone`/`valid_reset_tz`/`window_stamp`; corrected `assist cost` line.
* **`gemini_client.py`** — `WIRE_PATHS`, `_admit`/`_path_for`/`_attribution`, write-ahead
  `_journal_open`/`_journal_close`; admission added to `generate_voice`, `_sdk_transcribe`,
  `transcribe_batch_async` (and the async generate legs); `_check_daily_cap` now counts via
  `gemini_calls_since`; `_write_private_file` + `ensure_private_dir` for the model stamp.
* **`config.py`** — `_number_error` rejects non-finite numbers with a named field, including
  `[quota.models.*]` inf/nan; private `runtime_dir()`/`_private_tmp_runtime_dir()`.
* **`provider_router.py`** — `QuotaState` is a shared resource: `threading.RLock` **plus** an
  advisory `flock` on `<state>.lock`, re-read inside the lock, delta applied to the fresh
  entry, unique temp names (`<name>.<pid>.<tid>.tmp`), so a crashed writer cannot publish
  another's bytes; `reserve_many` (all-or-nothing) / `release_many` / `settle` /
  `window_bucket` / `_prune`; reads (`used`, `snapshot`) re-read the file; `bucket()` honours
  `reset_tz`; non-finite/negative/zero caps refused; `personality()` releases on
  `RateLimited` (+cooldown), on routing/ledger errors and on adapter mismatch; `material()`
  enforces `rpm`/`tpm`/`tpd` atomically with the day budget, settles measured tokens, and
  lands a cooldown on 429; `_dispatch` uses the policy attribution, the configured mode and
  a real shadow cost (once); `ladder_state` agrees with the cap.

Read-only files (`daemon.py`, `tts.py`, `errand.py`, `nus_pointer.py`, model registry) were
**not** touched.

---

## 5. Tests added

`tests/test_a_quota_paths.py` (13) — the anti-bypass shape of A8:

* AST guard: every method that can call `self._transport` is in `WIRE_PATHS`, every listed
  method reaches `_admit()`, no un-registered metadata reader, no un-registered user of the
  transport plumbing. Transport helpers and metadata reads (`models.list`, `voices.list`)
  are explicit, tiny, commented sets.
* Source scan: every `purpose=` literal in the accounting-relevant modules has a policy row.
* Cap refusal per path: batch transcription and TTS refused when the cap is spent; a
  diverted purpose is *not* charged to the Gemini cap; `_admit` refuses a provider-bucket row.
* Attribution and the private model stamp.

`tests/test_i_quota_state_atomicity.py` (29) — A3/A4/A12:

* Two router instances, one state file: the second cannot erase the first's spend (5 + 1 = 6,
  visible from both and after a restart).
* Four instances, 40 interleaved reservations, one 5-unit cap → exactly 5 granted, on-disk
  `used == 5.0`, no lost updates.
* All-or-nothing multi-claim: a call outside its minute window spends nothing.
* 429 → cooldown in the bucket snapshot, zero spend, local refusal while parked, recovery
  after the cooldown with the day budget intact; non-429 failure releases everything;
  `personality()` releases on transport failure and cools down on 429.
* Negative caps: `inf`, `nan`, `-1`, `0`, `None`, `True`, `"10"` as caps; `inf`/`nan`/`-1`/`0`
  as costs; `rpd = inf` at config parse; `[quota.providers.*] reset_tz` must name a real zone.
* `rpm`/`tpm`/`tpd`/`reset_tz` actually gate dispatch; `tpm` settles measured tokens.
* Ladder agrees with `_check_daily_cap`; routed rows carry the right `is_user_turn`, purpose,
  mode and shadow cost; a delegating adapter is not priced twice; provider report reads the
  same ledger; state file, lock file and directory are `0600`/`0700`.

No live provider calls: every adapter is a fixture callback, every clock a lambda, every
transport a sandbox double. No key, endpoint or credential is read.

---

## 6. Suite result and the five reds

```
$ PYTHONPATH=src /tmp/venv/bin/python -m pytest -q
5 failed, 3825 passed, 32 skipped, 1 deselected in 237.43s
```

The five failures are **pre-existing**, proved by running them at the base commit in a
throwaway worktree:

```
$ git worktree add /tmp/baseline 501d366
$ cd /tmp/baseline && PYTHONPATH=/tmp/baseline/src /tmp/venv/bin/python -m pytest -q \
    "tests/test_i_errand_provider_enable.py::test_errand_groq_failure_falls_back_to_journaled_gemini" \
    tests/test_phase8_offline_voice.py
5 failed, 25 passed
```

| Failure | Cause (outside this lane) |
|---|---|
| `test_i_errand_provider_enable.py::…[rate_limited-…]`, `…[disabled-…]` | `errand.py`'s report now carries extra keys (`coverage`, `groups`, `grouping`, `unconfirmed_candidates`); the test pins an exact key set. `errand.py` is read-only for lane A. |
| `test_phase8_offline_voice.py::test_gemini_native_audio_owns_online_speech`, `::test_acks_online_are_flare_and_the_cache_shape_is_unchanged`, `::test_a_cloud_render_is_never_reported_as_local` | phase8 offline-voice lane: `cloud_voice` expectations. |

---

## 7. Open items / follow-ups

* If the owner approves decisions 1–3 differently, only the table rows change — no call site.
* `INVARIANTS.md` (not owned by this lane) could gain: *"Every wire call declares the gate
  that pays for it; housekeeping is an attribution, never an exemption."*
* `transcribe_batch_async` intentionally has **no** write-ahead row: adding one breaks lane C's
  `test_bug_meeting_stop_deadline::test_bug_daemon_aclose_cancels_pending_live_meeting_stop`,
  which expects exactly one `log_llm_call` row carrying `CancelledError`. The synchronous
  `_sdk_transcribe` leg does journal write-ahead. Needs an owner decision on that test before
  the async leg can be hardened.
