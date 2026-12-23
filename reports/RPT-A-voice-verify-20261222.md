# RPT-A — Voice verify + real-laptop test packet (2026-12-22)

Agent 9 (voice, Owner A per `OWNERS.yaml`) · branch `arena/7c02fdf1-elaria` ·
base `e6385ab` (main, PR #245 merge) · **for combined review — not merged by
this agent.** Sandbox only: `GEMINI_MODE=mock`, no API key, no microphone, no
speakers. **No hardware test is claimed.** Everything hardware-shaped below is
a prepared test for when the owner is at the laptop.

## 1. Scope and ownership respected

Verified (Owner A): `capture.py`, `transcribe.py`, `tts.py`, `asr.py`,
`voicetest.py`, `voiceprint.py` behaviour (read + synthetic probes + existing
suites), plus A-owned tests.

Read-only checks (other owners — **no edits**, handoffs in §5):
`intents.py` + `persona.py` (C), `daemon.py` local-clock dispatch + `config.py`
defaults (Z), `cost.py` `iso_now` (I), `wake_guard.py`/`hotword.py` (J),
`scripts/frame_probe.py` + `limiter_readings.py` (F).

## 2. Protected values — verified unchanged (not touched by this change)

| Value | Shipped | Where |
|---|---|---|
| `START_POP_MS` | 100 | `capture.py:260`; `[capture] start_pop_ms=100` (`config.py`, `config.toml.example:311`) |
| `[voice] silence_floor` | 0.05 | `config.py` DEFAULTS + `config.toml.example:287`; read in `transcribe.py:348`, `daemon.py:395` |
| Limiter knee / ceiling | 0.60 / 0.89 | `capture.SoftLimiter.KNEE/CEILING` (`capture.py:544ff`), static, no lookahead |
| VAD RMS gate | 0.01 | `[transcribe] vad_rms_threshold`, `[hotword] speech_rms` |
| Speaker threshold | 0.75 | `[voice_test] speaker_threshold`; ECAPA high/uncertain 0.75/0.5 (`[hotword]`) |
| Keyword threshold | 0.5 | `[voice_test]`/`[hotword] keyword_threshold` |
| Command floor / offline-low | 0.85 / 0.65 | `[transcribe] command_min_confidence`, `[asr] offline_low_confidence_threshold` |

`git diff` for this change touches only the one `silence.verdict` detail string
in `transcribe.py`, its regression test in `tests/test_silence_hotfix.py`, and
this report (§4). No threshold, floor, limiter curve, or `START_POP_MS`
value was changed.

## 3. Speech-matching verification (sandbox, synthetic probes)

### 3.1 Capture gates — is this speech? (`capture.py`, `transcribe.py`)

- `FrameGate(0.01)`: digital silence → reject; 0.005 → reject; 0.10/0.5 → pass.
- Start pop: one full-scale sample in a silent 50 ms frame ⇒ `peak_full 1.0`,
  `peak_steady 0.0`, `rms 0.0354` (above the RMS gate — the pop *would* open
  `FrameGate`, which is why `StartTransientGate` exists). Transient classified
  in-holdoff; speech-level frame in-holdoff kept; speech at 150 ms unaffected.
  In `transcribe.py` the steady peak excludes transients only, the first-speech
  marker requires non-transient + raw peak ≥ floor, a transient frame is
  recorded but never uploaded. ✔
- `SoftLimiter`: full-scale → out peak 0.8554 (≤ ceiling 0.89), raw+processed
  both kept; 0.3 (below knee) byte-identical. ✔
- `strip_silence`: trims head/tail, keeps interior + hangover; all-silence ⇒
  empty with `empty=True`. ✔
- `SilenceLadder`: needs ≥0.4 s sustained above-floor speech before any
  check-in; counted in audio-seconds (frame durations), so wall-clock jumps
  cannot fire/close it — verified by feeding synthetic frames. ✔
- Silence verdict: `no_speech = bytes==0 or peak_rms<0.003 or
  peak_steady<floor`. Garbage transcript below floor is discarded (§8). ✔
  (One wording defect fixed, §4.)

### 3.2 Speaker matching — is this the owner? (`voicetest.py`, harness only)

- `cosine`: identical 1.0, orthogonal 0.0, zero-vector 0.0 (never NaN).
  Constructed 0.75-boundary vector scores exactly 0.75. `centroid` is unit;
  self-consistency of identical vectors 1.0.
- `Runner` boundaries (forced scores): kw 0.49 → dropped unlogged; kw 0.50 →
  considered; spk 0.75 → accepted; spk 0.7499 → `rejected-speaker`; spk 0.10 →
  rejected. ✔
- **Caution for the laptop session:** `spk=None` (no voiceprint/embedding
  configured) is *accepted on keyword alone* in this harness, and
  `EnergyScorer` is labelled PLUMBING ONLY. Neither is speaker verification.
  Accuracy claims need the real ONNX keyword model + ECAPA embeddings
  (`--extra voice`) — that run is in the packet (§6 P4), not done here.
  The daemon wake path (`wake_guard.py`, Owner J) was read only; its
  window/threshold evidence stands as documented there.

### 3.3 Speech fidelity — do spoken words match written words? (HW9, `tts.py`)

`transcription_verdict`: exact normalised word-sequence match (NFKC +
casefold, maximal alnum runs), non-empty source/PCM/transcription, not
interrupted — else named refusal (`speech.mismatch`, nothing played/cached).
Gate applies to the Gemini route only; cloud cache identity is versioned
(`hw9-verbatim-v1`), so pre-fix renders are unreachable.

Probe results: exact/case/punctuation variants PASS; HW9 owner sentences
correctly PASS/FAIL; missing/empty/interrupted all FAIL-closed. ✔

**Time/date interaction (hypothesis for the laptop, §5 T3):** the verdict is
word-exact, so `"It's 8:48 PM."` passes only if the render transcription
echoes digits. If it verbalises (`"eight forty-eight"`, `"p.m."` → `[p,m]` ≠
`[pm]`, `"twelve oh five"`), the gate refuses and the reply degrades to
labelled text. Which behaviour Live exhibits is empirical — the packet
captures `speech.mismatch source=/heard=` lines as evidence. **The gate must
not be loosened without an owner ruling** (HW9 invariant); options are listed
in §5 for Z/owner to decide after evidence exists.

### 3.4 Suites run (exact; sandbox Python 3.11, pytest 9.2)

Installed into the sandbox first (`pip install --break-system-packages
pytest httpx google-genai ruff`): without `httpx`/`google-genai` 21 tests
error/failed on imports — environment, not code. With them:

| Suite set | Result |
|---|---|
| `test_stage_a_voice`, `test_capture_limiter(+_path)`, `test_silence_hotfix` | 37 passed |
| `test_voice_bughunt`, `test_voicetest`, `test_task_j_ears`, `test_voice_chain_resilience` | 109 passed, 2 skipped (needs-live placeholders, by design) |
| `test_bug_hw1_capture_*`, `test_bug6_dictate_capture`, `test_phase8_offline_voice`, `test_voice_models_verification`, `test_local_asr_degraded`, `test_transcription_stump` | 83 passed, 1 deselected (slow marker) |
| `test_ack_playback`, `test_bug6_live_*`, `test_bug6*_ptt/dictate_*`, `test_bug_i4_*`, `test_stream_tts` | 81 passed |
| `test_c_hw8a_clock`, `test_z_hw8b_clock`, `test_phase7_kiswahili` | 57 passed |
| `test_a_hw9_speech_fidelity` (+ `test_a_*`) | 20 passed |
| Stream/wire/gateway/mouth batch (`test_stream_f/g7/g_primary/h_*`, `test_task_k/l`, voiceprint/samples/extraction/redo/smoke/counters) | 33 + 118 passed |
| `test_silence_hotfix` + `test_wp0_journal_schema` (after §4 fix) | 28 passed |
| `ruff check` on all A-owned source files above | clean |

Not installed / not run: `faster-whisper`, `av`, `piper-tts`, `onnxruntime`
heavy legs — local-ASR/Piper/wake-model behaviour on hardware remains
unverified here (mock/fake legs above cover the logic around them).

## 4. Code change in this packet (one line, Owner A)

`transcribe.py` `silence.verdict` detail previously printed the *full* peak
as the verdict peak: a pop-only silent take read `peak 1.0000 under floor
0.05` although the verdict used `peak_steady`. Detail now prints
`peak_full … peak_steady … (floor …)`; the `peak=` schema field is unchanged.
Z-owned `test_wp0_journal_schema` still passes (28 passed with silence
suite). No feature removed. Verdict behaviour and thresholds unchanged.

*Review follow-up (2026-12-23, PR #246 comment): added the focused
regression `test_silence_verdict_detail_reports_full_and_steady_peaks_separately`
in `tests/test_silence_hotfix.py` (A-owned). It drives a full-scale start
transient followed by silence (`peak_full 1.0`, `peak_steady 0.0`, floor
0.05) and asserts the recorded `silence.verdict` line reports both values,
keeps the silence verdict, and never says the full peak was under/below the
floor. Proved to bite: against the pre-fix `transcribe.py` it fails on
`peak 1.0 under floor 0.05`; with the fix it passes. Re-run after adding it:
silence + journal-schema + HW9 fidelity + stage-A + capture-limiter suites
= **70 passed**; `ruff check` clean on both touched files.*

Pre-existing (not mine, for Z): `scripts/check_ownership.py lint` reports 2
zero-owner paths from the PR #245 repair pass (`REPAIR-REPORT-2026-12-22.md`,
`tests/test_repair_pass_20261222.py`).

## 5. Time/date behaviour — checked with owners (read-only; handoffs)

How a spoken clock question flows: ASR text → `daemon._ask` → `intents.route`
(C) → kinds `time`/`date` answered locally from the OS clock
`via=local-clock` (Z, `daemon.py:5439ff`), zero ledger spend; the clock
command floor (`asr.voice_command_allowed`, A) gates *mutating* intents only,
so time/date are never confidence-blocked. Journal timestamps are UTC
(`cost.iso_now`, I); spoken answers and WAV filenames are system-local
(`datetime.now().astimezone()`); durations/ladder are monotonic/audio-seconds.
Verified under `TZ=Africa/Nairobi|UTC|America/New_York|Pacific/Kiritimati`:
stamp, reply and date roll over correctly (Kiritimati next-day); midnight
`12:05 AM` / noon `12:05 PM` / `1:05 PM` / `+05:45` offset all format
correctly; naive stamps interpret as system-local (documented seam).
Untrusted sources route to non-dispatchable `observation` (IF-6). ✔

Handoffs requested (no A edits to C/Z/I files):

- **T1 → C (`intents.py`):** apostrophe-dropped ASR forms miss the local
  fast path: `whats the time`, `whats the date` → `None`; and
  `what date is it today` → `None` (pattern allows `it` *or* `today`, not
  `it today`). All fall through to the model (still answered via the trusted
  `daemon_now_stamp`, but with spend/latency and no `local-clock` guarantee).
  Suggest C rule on narrow additions (`what'?s …`, `… is it today`).
  Pinned by `test_c_hw8a_clock` for owners to extend.
- **T2 → C/Z (by design, confirm):** filler forms (`… please`, leading
  `hey`) → `None`. Narrow-by-design is defensible; the laptop packet (§6 P3)
  speaks canonical forms and records variants as evidence, not failures.
  Note: in command mode an unparsed transcript becomes a generated
  clarification (`unparsed_command`), so T1/T2 misses are *more* visible by
  voice than by typing — worth C/Z confirming the intended UX.
- **T3 → Z + owner (evidence first):** digit-formatted replies
  (`It's 8:48 PM.`, `December 22, 2026`) vs the HW9 verbatim gate (§3.3).
  If Live verbalises digits, spoken clock answers degrade to labelled text.
  Packet P3 captures the `speech.mismatch` evidence; only then choose:
  (a) Z spells numbers in reply text, (b) gate normalises number words
  (owner ruling needed — weakens exactness), or (c) accept text degrade.
  A takes no action until evidence + ruling exist.
- **Confirmed OK, no action:** UTC journal vs local speech split (I/Z),
  monotonic endpointing immunity (A, §3.1), IF-6 observation handling (C).

## 6. Real-laptop test packet (run when the owner is available)

Prereqs: Fedora laptop, named mic (`[capture] mic_target` set — F17 refuses
unnamed nodes), daemon installed/started, real key only for P2/P3-live steps.
**Do not change** `silence_floor`, `START_POP_MS`, limiter, or thresholds
during this packet; gain changes follow
`docs/packets/2026-11-15-capture-gain-reduction.md` gates only. Record
`git rev-parse HEAD`, `timedatectl` (expect `Africa/Nairobi`), and WirePlumber
gain at start *and* end (Gate 5).

- **P0 Preflight (2 min).** `sha256sum -c scripts/capture_source_check.py.sha256
  scripts/frame_probe.py.sha256 scripts/limiter_readings.py.sha256`;
  `python3 scripts/capture_source_check.py` (expect `node_is_mic1 1`);
  `assist doctor` (capture node + voice lines green; note `capture levels`).
  Read back `silence_floor`/`start_pop_ms` from live config — expect
  0.05 / 100. *Fail = stop, wrong node/config; do not tune thresholds.*
- **P1 Capture gates (ears + numbers).** (a) Silent 15 s take: expect
  “she heard nothing”, no voice reply, `silence.verdict` with
  `peak_full`/`peak_steady` (pop-only take: steady < 0.05). (b) Normal
  sentence: `python3 scripts/frame_probe.py <wav> --gain-check` —
  `recommended_start_pop_ms` should stay 100; `peak_steady` ≪ 1.0 at current
  gain. (c) Loud sentence: `python3 scripts/limiter_readings.py` —
  `limiter_effective 1` with `processed < raw`; `-1` means counters missing,
  not “limiter idle”. Bring back all three outputs.
- **P2 Speech fidelity ear proof (HW9 §7).** Ask by voice “what is my name?”
  and the fox sentence. Pass = spoken words exactly the stored reply.
  Journal per ask: `tts.synthesised … transcription verified (hw9-verbatim-v1)`
  (pass) vs `speech.mismatch … source=…; heard=…` + labelled text, nothing
  played (gate working — bring the line back; it is evidence, not a failure
  to hide). Also press hotkey cold after restart: first ack audible or
  `ack_cache` re-warm reported (VOICE-BUGTEST VB-13 needs-live).
- **P3 Time/date by voice.** Speak canonical forms, EN + SW:
  “what time is it?”, “what's the date?”, `saa ngapi`, `leo ni siku gani?`.
  Pass per ask: reply matches `date`+local time, journal/`via` =
  `local-clock`, no new ledger row. Then speak T1/T2 variants
  (“whats the time”, “what date is it today”, “… please”) and record
  via/reply — known-gap evidence for C, expected `None`→model today.
  Watch specifically: any `speech.mismatch` whose `heard=` verbalises digits
  (T3 evidence). Midnight/noon edge: re-ask near 23:59/00:00 if convenient.
- **P4 Speaker matching (only with real models).** `uv sync --extra voice` +
  trained keyword model + ECAPA embeddings, then
  `assist-voice-test run --source pipewire` (owner) vs TV/other-speaker
  negatives (expect no LED/log accept), `report` rates, `corpus-check`
  consistency. Without models, run `--source synthetic`/`wav:` only and
  label results PLUMBING ONLY — do not report accuracy numbers (§3.2 caution).
- **Evidence to return:** P0 outputs, doctor capture/voice lines, frame_probe
  summaries, limiter_readings rows, journal greps for
  `silence.verdict|speech.mismatch|tts.synthesised|capture.lifecycle`
  (`journalctl --user -u assistant -o cat | grep -E …`), P3 via/reply table,
  gain before/after. Attach to this report's follow-up; A will adjudicate
  T3 from the `heard=` texts.

## 7. Tested vs unverified — exactly

Tested here: §3.4 suites + synthetic probes (§3.1–3.3, §5 routing/TZ/ladder).
**Not verified (no claim):** real microphone levels/pop/gain, limiter on real
hot input, Live ASR/TTS behaviour incl. digit verbalisation and first-ack
warm window, Piper/faster-whisper/ONNX legs, voiceprint accuracy on the
owner's voice, wake false-trigger rate, `pw-play` audibility/latency, T1–T3
fixes (awaiting C/Z/owner). Full-suite green is **not** claimed (A-owned sets
above only; PR #245 repair report likewise leaves full suite uncertified).

## 8. Handoffs summary

| To | Ask | Blocking laptop packet? |
|---|---|---|
| C | Rule on T1 pattern additions; confirm T2 UX in command mode | No (packet records evidence) |
| Z + owner | Decide T3 only after P3 `heard=` evidence; own the 2 unowned PR245 paths | No |
| I | None — UTC journal split confirmed OK | — |
| J/F | None — wake/source-check instruments reused read-only in §6 | — |
