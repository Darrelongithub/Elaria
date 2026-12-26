# Tiema — personal AI assistant

She was called Elaria until 2026-12-26. The repo, folder, services and other internal names still are.

A local-first daemon on Fedora/Hyprland that transcribes by hotkey, organises
files invasively but reversibly, calls Gemini only when code genuinely can't
decide, and has a personality engine that *governs* a contextual voice —
loyal, candid, occasionally funny, and willing to say no.

Design: [`assistant-blueprint.md`](assistant-blueprint.md) (v29) ·
Setup/build order: [`GETTING-STARTED.md`](GETTING-STARTED.md) ·
Personality profile: [`humour.toml`](humour.toml)

**Status: Phases 0–8 built** (the full §9 sequence, on the
§9-order-first `assist-voice-test`). Dictation runs end-to-end with
visible state (Waybar + overlay); the organiser indexes, plans
(Tier 0 → Tier 1/2), executes on live roots behind the §4 spine
(journal, review, undo); memory + hybrid recall answers “where's
that March invoice” locally; meeting mode records both call sides
with exact channel labels; Kiswahili flips on by config with
code-switch guards armed; offline mode keeps local dictation,
recall, Tier 0 and the one local speaking voice working while
cloud-bound work queues durably for reconnect. Test suite passes
with **no API key**. The real Gemini Live transport, Piper/
Whisper runtime quality, and all Wayland surfaces are UNVERIFIED
until first run on the owner's Fedora box (Step 0; `ui/README.md`
checklist). File execution only earns existence after shadow logs
the owner agrees with.

---

## Wave 1: ownership and shared hook requests

[`OWNERS.yaml`](OWNERS.yaml) assigns each repository path to one cluster. It uses
JSON syntax within YAML 1.2 so the guard runs with only Python 3.11+ and Git.
Globs are case-sensitive and relative to the repo root. `*`, `?`, and character
classes match within one path segment; a trailing `/**` matches descendants.
Every indexed path must match exactly one rule, even if two matching rules name
the same cluster. A new path not covered by an existing rule needs a reviewed
map-only change by Z before the feature edit can pass the guard. An ownership
entry is not permission to start a held lane.

A test file belongs to the cluster owning the feature it verifies, regardless
of the fixtures, helpers, or transport it uses. Tests that verify a contract
across feature clusters belong to L.

```sh
python scripts/check_ownership.py lint
python scripts/check_ownership.py self-test
python scripts/check_ownership.py check --cluster A --base <reviewed-base-sha> --staged
python scripts/check_ownership.py check --cluster Z --base <reviewed-base-sha> --head <candidate-sha>
```

`lint` checks the worktree map against the index. `check` uses the reviewed
base's map to authorize adds, deletions, and both endpoints of moves, then
lints the candidate map against the candidate tree. Exit `0` means pass, `1`
means a policy violation, and `2` means invalid input or a Git error. For a PR,
the reviewer runs a trusted copy of the guard with a reviewed base SHA and the
verified authoring cluster. `--cluster` does not authenticate authors or
approve requests. There is no bypass for a feature agent editing Z-owned files.
The initial bootstrap itself needs manual review because its parent has no map.
For Wave 1 branches that predate the guard or a new ownership rule, update the
branch onto a reviewed base containing the current `OWNERS.yaml` before running
`check`. A missing map or rule is not a pass. Each `reports/RPT-<cluster>-*`
pattern belongs only to its named cluster. Use
`RPT-<cluster>-r<round>-<timestamp>.md` for protocol reports; the directory
itself has no blanket owner.

### Intake and integration log

File one [GitHub issue](https://github.com/Darrelongithub/Elaria/issues/new) per
request. Use `HR-<cluster>-<n>: <short summary>` as the title; pick a unique,
increasing number within your cluster. Include this payload in the issue body:

```text
HR-<cluster>-<n>: {files_needed:[...], contract_ref:"IF-x", rationale:"...", acceptance_delta:"..."}
```

Include repo-relative paths in `files_needed` and a measurable test outcome in
`acceptance_delta`. Link the feature branch or PR if one exists. The feature
cluster stubs against the frozen interface until the request lands; it does not
edit Z's shared files.

The [HR issue queue](https://github.com/Darrelongithub/Elaria/issues?q=is%3Aissue+in%3Atitle+HR-)
is also the durable log. Z acknowledges requests in the issue, processes them
one at a time in issue-number order (oldest first), and records any blocker in
the issue instead of guessing or silently skipping it. Before changing runtime
wiring, Z verifies the referenced contract against `CONTRACT-MANIFEST.sha256`.
Each approved request gets one Z-authored commit (`[Z] Apply HR-<cluster>-<n>`),
with no feature logic added to the daemon. Z posts the commit SHA, PR link, and
test counts to the issue. Only the owner approves the PR; close the issue as
landed after merge. Unmerged or blocked requests stay open.

---

## ⚠️ Before anything live: two verifications only you can do

This code was built and tested in a headless container (no Hyprland, no
PipeWire, no API key — `assist doctor` says so honestly). On your Fedora box:

### 1. Step 0 — quota shape (**now verified in config**)

The owner-verified shape (2026-10-20) is committed in `[quota]`:
Flash **5 RPM / 250K TPM / 20 RPD**, Flash-Lite **15 / 250K / 500**,
Transcribe Live **unlimited / 20K TPM**, batch Transcribe **25 RPD**.
`[quota] verified = true` makes `assist doctor` print these real figures and
stops the old assumed-number warning; remove the marker and the warning comes
back deliberately.

Still confirm, once, on your own account:
1. **Live** models are free-tier eligible. If they are not, **stop** —
   transcription falls back to batch (§12.7) and Phase 1 changes shape.
2. The **exact Live model id** offered to your project:
   ```bash
   assist voice models     # real models.list + the voice catalogue warm will use
   ```
   Stage A defaults to `gemini-3.8-live` (GA, Live native audio). The key is
   `[gemini] gemini_voice_model`; a TTS-preview model there is a doctor FAILURE.
4. One project, one key (§12.8 — key rotation gets projects zeroed):
   ```bash
   mkdir -p ~/.config/assistant
   printf 'GEMINI_API_KEY=your-key-here\n' > ~/.config/assistant/gemini.env
   chmod 600 ~/.config/assistant/gemini.env && chmod 700 ~/.config/assistant
   ```
   Never put the key in `config.toml`, the repo, or a chat. Mentors get repo
   access + fixtures, never credentials (§12.9).

### 2. Hyprland version → bind syntax

`assist doctor` parses `hyprctl version` for you:
- **≥ 0.55** → Lua config (`hl.bind(...)`)
- **older** → `.conf` (`bind`/`bindr`)

Both snippets are in `GETTING-STARTED.md` Step 6. Phase 0 doesn't need the
hotkey yet (`assist ptt start/stop` already ack locally); wire it in Phase 1.

---

## Install (Fedora target)

```bash
sudo dnf install -y git pipewire-utils wireplumber wl-clipboard libnotify uv
# Fedora 44 CPython 3.14 works; no separate wake-only interpreter required.
git clone <this repo> ~/Elaria && cd ~/Elaria
uv sync                      # runtime + dev; optional shelves: GETTING-STARTED.md
uv run assist doctor          # the honest check — paste into every bug report

cp config.toml.example ~/.config/assistant/config.toml   # then edit VERIFY values
cp humour.toml ~/.local/share/assistant/persona/humour.toml  # (mkdir -p first)

# Daemon under systemd --user:
mkdir -p ~/.local/bin ~/.config/systemd/user
ln -sf "$PWD/.venv/bin/assistd" ~/.local/bin/assistd
ln -sf "$PWD/.venv/bin/assist" ~/.local/bin/assist
cp systemd/assistant.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now assistant
assist status; assist cost
```

No key yet? Everything still runs — `GEMINI_MODE` defaults to **mock**
(fixtures/synthetic, zero network). That is by design (§12.9), not an error.

## What's built (Phase 0 + voice-test)

| Piece | Where | Notes |
|---|---|---|
| `assist-voice-test` (§13.10) | `src/assistant/voicetest.py` | Ring buffer (never persisted), LED (terminal + Waybar state file), event log `{ts, keyword_score, speaker_score, latency_ms}`, one-key/`label` labelling, accuracy `report` with threshold suggested *from labelled impostor data*, `corpus-check`/`enroll` for ECAPA sidecars. Models are pluggable: `--source synthetic` runs anywhere today; real keyword inference uses the same ONNX adapter as the daemon (`--extra voice` + a trained “Tiema” `.onnx`); ECAPA stays an external command. Wake is paused at 0 takes; the default harness is plumbing only. Baseline: consistency **0.96**, **3.9h** negative corpus. |
| Daemon (`assistd`) | `daemon.py` | asyncio, systemd `--user`, Unix socket `0600` NDJSON, no TCP. Handlers: `status/cost/ack/halt/resume/ptt.start/stop/result/ask` (`ptt.stop` acks the release immediately; `ptt.result` returns the transcript when it exists, optionally waiting). Startup recovery reports uncommitted journal intents (§4.2). |
| `assist` CLI | `cli.py` | Thin IPC client; `doctor/status/cost/halt/resume/ask/ptt`; `status --waybar` emits Waybar JSON. `doctor`/`cost` work with the daemon down. |
| Gemini client + harness | `gemini_client.py` | Models by role, per-model RPM limiter, backoff, **ledger write on every call**, cheapest-first with escalation only on *verified* failure (§17: `escalate_after_failures=2`, `max_scaffold_calls=6`). |
| Cost ledger | `store.py` + `cost.py` | SQLite `llm_calls` from day one. Free tier bills $0 — reports requests/tokens vs quota plus shadow cost at paid rates. |
| Fixture harness | `fixtures.py` | `live/record/mock`, hash-keyed replay, session-sequence fixtures for Live (Phase 1). Mock misses return deterministic **flagged-synthetic** replies. |
| Persona governor | `persona.py` | §13.2: governs *whether/when*, serious-gates read from `humour.toml`, tone read from writing (never emoji), teasing/roasting licence earned by familiarity, factual narration only. A bare wake gets one neutral word; customer-service filler is rejected from generated replies. |
| Safety spine primitives | `safety.py` | Policy checks (protected paths, never-overwrite→`_Conflicts`, no-`rm`, 15-min guard), blast-radius tripwire, write-ahead journal, halt flag. Executor itself is Phase 4. |
| Local ack (§18) | `persona.ack` + daemon | Pure in-process code, zero network by construction; tests assert <300ms with sockets sabotaged. Cached-audio acks arrive with TTS in Phase 2. |
| ASR seam + capture helpers | `asr.py`, `capture.py` | `live → batch → local` chain (§12.7), language pinned (`en`; Kiswahili = Phase 7 config flip), `pw-record` target trap (object.id) guarded in code. |
| **Dictation (Phase 1)** | `transcribe.py`, `live_client.py`, `cleanup.py`, `inbox.py`, `clipboard.py` | PTT session: `pw-record` frames → WAV sink (raw always kept) + rolling 30s buffer + VAD gate → Live manual-activity streaming with interim events; disconnect/GoAway → resumption + tail replay; unrecoverable → batch on the saved WAV. Silence ladder emits ONE soft check-in per segment, per-mode thresholds. Cleanup pass with diff-gate + language gate (raw is the record); note lands in the markdown inbox + `wl-copy`. `assist dictate` (Enter-to-stop in a terminal; until-quiet when stdin is not a TTY), `assist transcribe FILE.wav`, `assist events` (overlay feed; `assist events --recent N` replays the stored persona step-log — `ptt.lifecycle`, `capture.stats` — after a hardware run, no live tail needed). Live-session fixtures are recordable *sequences* (hashes only — no audio in git). |

| **Surfaces (Phase 2)** | `waybar.py`, `overlay.py`, `ui/` | Event-driven Waybar (`assist status --waybar --follow`: idle/listening/transcribing/halted/mock/offline, last-transcript + queue/voice tooltip, click=PTT, right-click=halt) + voice-test LED module. Overlay state machine in tested Python (`assist events --overlay`); `ui/quickshell/shell.qml` is a dumb binder (layer-shell, `WlrKeyboardFocus.None` — tests static-guard the QML). Hyprland binds in both Lua/.conf syntaxes. |
| **Offline mode + one voice (Phase 8)** | `modes.py`, `tts.py`, `offline_queue.py`, `asr.py` | `assist mode auto|online|offline` distinguishes detected `OFFLINE` from deliberate `FORCED_OFFLINE`; Waybar/status show it and an in-progress session is finished before a parked switch applies. **INTERIM + AMENDED (owner decisions 2026-10-20 — the one-voice rule is deferred, not cancelled):** online conversation and replies are voiced by **Gemini native audio, `[gemini] voice = "Flare"`** — the only voice Tiema ever speaks with in normal operation. **Offline mode has no voice output at all**: replies land as text on the Waybar, overlay, notification and log surfaces. The owned local Piper voice (`en_GB-southern_english_female-low`) stays wired but **dormant** behind config, so the endgame — one locally owned voice in every mode, adopted in a single switch — needs no re-plumbing: `[tts] online_voice = "local"` (every mode) or `offline_voice = "local"` (offline speech back). A missing key, `GEMINI_MODE=mock`, or any cloud failure produces **reported silence** (`muted: true` plus the reason in `assist voice status`), never a hidden fallback and never a mystery. Nothing routes speech to a second cloud voice. Acks keep the §18 shape — one cached file lookup — warmed off the hot path, and online that file is Flare audio. Native Piper length scale only, never time-stretching; the dormant path is untouched. Offline dictation uses faster-whisper/whisper.cpp behind the §12.7 seam, always saves WAV, and queues low-confidence redo/cleanup. Tier 1/2, chat and other cloud work queue in SQLite; reconnect drains automatic items, gates downloads/external actions behind approval, and speaks a short summary. See [`docs/voice-audition.md`](docs/voice-audition.md). |

**Definitions of done:** Phase 0 — `assist doctor/status/cost` ✓ · keyless
tests ✓. Phase 1 — “you dictate a note and it appears” ✓ in mock/simulated
mode everywhere; on Fedora with a key it's the same code path with
`pw-record` + the real Live transport (verify model/quotas first, Step 0).
Phase 2 — state visible ✓, partials render ✓ (overlay feed), no focus
steal ✓ by construction + test guards; on-screen QML rendering itself
awaits the Fedora checklist in `ui/README.md`.
Phase 3 — indexer (stdlib extraction incl. OOXML; `pdftotext`/PyMuPDF
guarded; sha256 + FTS5; `.assistant-ignore`/protected/never-send honoured),
Tier 0 cascade (folder-keyword, keyword-seed, screenshot/date rules,
content-keyword, extension class; abstains rather than guesses; frozen
taxonomy only), polling watcher with debounce, shadow logs in
`~/.local/share/assistant/shadow/`. On the test chaos tree Tier 0 placed
70% with the blast-radius tripwire correctly firing. **The human half of
Phase 3's done-when — “a week of shadow logs you actually agree with” —
is yours: configure one real root, build plans, argue with them.**
Phase 4 — executor (live-gate in code, halt per op, index-identity
re-verified, write-ahead journal → move → hash-verify → commit,
`_Conflicts/` never overwrites, trash-with-manifest, no `rm` anywhere),
review queue, `assist undo --plan/--since/<op>`, `assist verify`,
Tier 1/2 batched classification behind the §17 harness (schema-strict,
taxonomy-only, never-send = filename-only). 500-file round trip tested.
Phase 5 — §16 memory (stated vs inferred-with-evidence, inspectable via
`assist memory`, forgettable without argument), local embeddings
(stdlib hashing baseline; `sentence-transformers` extra), hybrid recall
(FTS5 + vectors + filename exactness, relevance floor, no bluffing),
and `assist ask` on the §13.4 ladder: local intents + memory at zero
tokens (`via` says which), open questions climb to the cheapest-first
harness with assembled context.
Phase 6 — meeting mode: mic + sink as separate channels, energy
segmentation, per-utterance batch transcription, You/Them channel
diarization (optional pyannote refine of the far side,
`--extra diarize` + HF_TOKEN), timestamped markdown notes.
Rehearse: `assist meeting transcribe mic.wav sys.wav`; node plan:
`assist meeting setup` (Step 3C).
Phase 7 — Kiswahili: `languages = ["sw", "en"]` +
`preserve_code_switching = true` flips it (config only, §12.4 pinned,
never auto-detected). Guards: bilingual batch prompt, proportional
(≥50%) Swahili-marker retention gate in cleanup, subset language-tag
assertion, Kiswahili intent ladder (`kumbuka`, `tafuta`, `iko wapi`,
`simama`, `rudisha`…), doctor reports guards ARMED. Swahili ASR
accuracy on your voice is a live-key Step-0 measurement.
Phase 8 — offline competence without a second personality: local
search/memory/Tier 0/undo keep working; dictation and meetings use
local Whisper with raw audio retained; cloud judgement queues
instead of vanishing; and offline mode is TEXT-ONLY by owner amendment
(2026-10-20) — online replies are voiced by Flare, offline replies are
never voiced. Required Phase 8 tests cover a simulated
network drop mid-dictation (offline transcript + queued Gemini redo),
forced-offline zero-network behaviour, the single-voice route plus
reported silence in both modes, and reconnect drain with external work
still approval-gated. 196 tests, all offline and keyless.

### Hands-free: "Tiema, ..."

With `[hotword] anyone_can_call = true`, anybody's "Tiema" gets a tone and the floor, and the
voice lock judges the request. After an answer she keeps listening for 12 seconds, no name
needed; "that's all" or a quiet spell ends it with a falling tone. `assist conversation` (bind it to
a key) switches a conversation on or off by hand; it ends by itself after two quiet minutes.

**F2** (`assist lock press`) turns the voice lock off and on; it is on again whenever she starts.
With it off, anyone near the laptop can ask her anything. While she is listening, thinking or
talking, F2 means "nobody called you" instead: she stops at once and the lock stays as it was.

`assist hotword enroll` learns your voice from five sentences (audio stays in memory; only a
voiceprint is kept), then `assist hotword start`, or `[hotword] autostart = true`. Say her name
and the request in one breath. Everything up to "that was you, calling her" is decided on the
laptop; only then does the request go to the same transcriber as push-to-talk. It costs about
15% of one core while waiting. Checked on recordings
from this laptop's microphone (the owner scored 0.35-0.55, five clips of other
speakers 0.08 or less), not yet live; the name spotter missed some synthetic requests.

### Laptop actions in plain code (`desk.py`, `[desk] enabled = true`)

No model call for any of these, and each reply reports what was checked afterwards:

- Files: "find my CV", "what's in my Downloads folder", "what projects do I have",
  "what did I work on this week", "open it". Backed by a private index of names
  (`desk-index.json`, never contents, never sent anywhere, refreshed every 10 minutes).
- Reading one file: "summarise my essay". Plain code finds and extracts it, then one
  Gemini call. Names that look secret and `never_send_to_cloud` paths are refused.
- Sound, brightness, media, screenshots, apps and websites. Independent steps in one
  request run together: "open Firefox and set the volume to 20".
- Reminders, alarms and timers, once or repeating (daily, on set weekdays, every few hours). The popup never shows the content (the
  notification privacy rule); her voice says it, or ask "what was my reminder?".
- Playbooks: after something works, "save that as study mode", then "study mode".
- Screen control (`[desk] screen = true`): "click Save in Kate", "type hello in the
  search box", "press ctrl+s", "scroll down", "switch to Chrome", "move it to
  workspace 3", or a whole job: "in kcalc, work out 12 times 9". Controls are
  pressed by name through the accessibility bus. Sending, deleting, paying and the
  like wait for a yes; terminals, password managers and password boxes are refused.
  SUPER+Escape stops a job between steps. A whole job sends that window's button
  names and box contents to Gemini, except in chat, mail and bank windows. An
  ordinary Chrome window hides its controls unless started with
  `--force-renderer-accessibility`.
- **Clicking by sight** (`[desk] mouse`): when an app doesn't name its buttons, she
  reads the window on this laptop and clicks the words asked for. Words written
  twice, or a covered window, get no click; risky words wait for a yes.
- **Whole jobs** (`[helper]`): "research X and make me a page about it". With
  `run_code` she writes and runs code in a locked box (no internet, no home folder).
  With `your_files` she works on copies of files you name and of your code projects;
  code goes back into the real project only after your yes, and the old versions are
  kept in the job's folder under `~/Elaria Jobs`.
  A stronger model plans each job, helps when it is stuck and checks the result; what
  went wrong is kept as a short lesson in `lessons.jsonl` for the next job like it.
  Google's models do that. With `open_models` and an `OPENROUTER_API_KEY`, OpenRouter's
  free models step in when those are used up, only for jobs that touch nothing of yours.
- **Your old chats** (`scripts/learn_from_chats.py`): ordinary things she can use when she
  talks to you. Health, love, faith, family and money sit in a separate table no model
  is given: ask "what did I say about my health" and she opens them in a window here.
- **Unread Gmail** (`[mail]`, `assist mail connect`): a small extension of its own, added to
  each Chrome profile with mail she should read. It can fetch Gmail and nothing else. Only
  accounts named in `read` are looked into.
- **Building with Arena**: "get Arena to build me a budget app". She writes the full prompt and
  a list of checks, copies it and opens the site; you paste, send and download. "Arena is
  done": she runs what it made in her locked box, clicks through it, and writes the next
  prompt from what failed. She never drives the site herself, its terms forbid that, and
  nothing private goes in a prompt because prompts there can be published.
- **Scheduled jobs and a brief**: "every Friday at 6pm, research new phones and make me a
  page", "brief me every weekday at 7", "brief me" for one now. The brief is the day's
  reminders plus what matters in unread mail; bank, login-code and private mail is only
  counted. "What jobs are scheduled", "cancel my morning brief". What was missed while the
  laptop was off is done when it is next on.
- **She learns from you**: "from now on keep it short" is a rule she follows when she talks
  and works; "when I say study time, open Spotify and mute the laptop" is a phrase; "no, I
  meant Spotify" is done at once and learned the second time. Loose words she has twice
  understood the same way need no model after that, and a job plan that worked is used
  again. "What have you learned?" lists it, "forget that rule" drops the last one. It is all
  in `learned.json`, yours to edit; rules go to her models, so private ones are refused.
- **A scorecard** (`scripts/scorecard.py`): ten practice jobs with known answers, so a
  change to her can be measured. `--plain` leaves out the planning and checking.
- WhatsApp (`[desk] whatsapp = true`): "Mum's number is 0712 345 678", then
  "WhatsApp Mum: on my way". She reads it back and sends only after a yes, from her
  own browser window, which needs linking to your phone once. Tested against a
  stand-in page only, not yet against the real WhatsApp.

She asks only when the request can't be done without the answer (a reminder with no time).
`assist tasks` shows time, model calls and questions asked for each request.

### Her voice: one name, pinned, with documented precedence

`[gemini] voice` is the whole story while online (Flare, the owner's
pick). The legacy `assist voice select` row (`tts.selected_voice`) and
`[tts] voice_id`/`model` belong to the **dormant local path only** and
are ignored online — `assist voice status` reports
`legacy_selection_ignored_online: true` instead of leaving it to be
guessed, and `assist doctor` names which voice is actually live.

Two keys, deliberately: `[gemini] allowed_voices` (default
`["Flare"]`) is the one-voice rule as data. A `voice` that is not in
that list is never silently adopted — she refuses to speak, says the
reason in `voice status`, and `assist doctor` FAILS until you either
correct `voice` or widen `allowed_voices` on purpose. Changing her
voice therefore means editing both keys and running `assist voice warm`:
spoken audio and the ack cache are keyed on the voice and model that are
actually live, so old audio can never be served under a new identity.

**Stage A (2026-10-20) — Flare is a Live voice, so native audio rides a Live
model.** The live repro (`Voice name Flare is not supported`) came from
`gemini-2.5-flash-preview-tts`. Now:
- `[gemini] gemini_voice_model = "gemini-3.8-live"` (replaces that TTS id).
- ack warm, `voice say`, command replies and conversational speech all open a
  **Live** session (`response_modalities: ["AUDIO"]`), never a TTS-preview call;
- at warm time the model is checked against a real `models.list` and the voice
  against that model's **real catalogue** (`voices.list()`, cached in the
  store). A mismatch fails with the allowed list in the error — never a
  substitution and never a mid-sentence 400;
- `voice_identity()` now says *verified* when it passes (the old code claimed
  `allowed=true` while its `reason` still said "refused … not canonical");
- `assist doctor` reads quota from config and prints `VERIFIED`, not assumptions.
- `model_transcribe_batch = "gemini-3.5-transcribe"` (dedicated batch STT, not
  Flash-Lite).

### Her console + class mode (Stage B, §19.1)

```bash
assist talk                 # the console in your terminal (interactive)
assist talk "..."           # one console turn — same conversation as voice
assist console --json       # the snapshot the Quickshell panel renders
assist console --follow     # streaming snapshots (one JSON per daemon event)
assist class on|off|toggle|status
```

One conversation, two channels: a turn started by voice continues in the
console with full context, and the reverse works too. The store has a single
conversation id; `messages.channel` records `voice` or `console` for display
only. There is no per-channel history to fork.

The console shows the conversation, pending plans, parked review/unsorted
items, the offline queue, job progress and the **holding shelf** (follow-ups and
findings that are hers to keep). The Quickshell panel lives at
`ui/quickshell/console/` and binds the same snapshot — dumb renderer, no logic.

**Class mode** is one toggle. Voice out OFF, spoken acks OFF, knocks become
silent visual pulses (Stage C), initiative restricted to urgent-only; the
console and every local tool keep working. It is visible in the console header,
in Waybar (`·class`) and in `assist status` (`class_mode`). A schedule can
*suggest* class mode, but it never switches it by itself — the toggle stays the
owner's. Spoken acks are suppressed in the daemon and the speech route reports
silence with the reason, so nothing can accidentally speak around the toggle.

### Initiative — the knock (Stage C, §19.2 as amended)

```bash
assist knock list                 # pending knocks, reason first
assist knock raise --topic tax --reason "..." --kind finding --referent "the tax folder"
assist knock accept 3             # opens console/voice with her REASON as line one
assist knock decline 3            # no follow-up on that topic, ever
assist knock later 3 --hours 24   # snooze into commitment memory
assist knock ignore 3             # same topic 3× → retired
assist knock status               # posture: budget = "none"
assist commitment add "chase the tax office"   # the user's own follow-up
```

A knock is the **only** signal that means "Tiema wants to talk". It has its own
Waybar state (`✦` / `·wants to talk`), its own notification identity
(`Tiema · knock`) and its own short sound (`ui/sounds/knock.wav`). Errors,
completions and system events never borrow it, and an AST test enforces that
`knock_signal.emit` is reachable only from the two knock handlers.

**There is no knock budget.** No daily counter, spacing rule, cooldown or rate
rationing exists anywhere — `assist knock status` says so, and the tests raise a
dozen knocks in a row without refusal. The control is the **reason gate**: a
knock requires a stored, citable reason, enforced by a `NOT NULL CHECK` in SQLite
and again in `InitiativeService.raise_knock()`. No reason → no knock.

A follow-up can only cite a commitment created by an explicit user request or an
accepted proposal (`assist commitment add …`, or "later" on a knock). She cannot
invent an obligation and then use her own invention as a reason.

**Anti-psychosis is runtime, not policy prose.** Needy framing (loneliness,
missing-you, neglect, "you haven't talked to me", simulated feelings) and
temporal initiation ("it's been three days…") are refused in the reason text and
in every rendered opener; the generation prompts carry the same prohibition and
tests lint both. A check-in needs a concrete referent; an urgency needs a real
one. Class mode restricts knocks to urgent-only and renders them as silent
visual pulses — no popup, no sound.

Decline stops that topic. "Later" writes a commitment and snoozes; when it comes
due, `assist knock due` raises a fresh knock whose reason is the user's own
request ("You asked me to chase this, and it is due…"). Ignoring the same topic
three times retires it.

### Show-off mode (Stage D, §19.3)

```bash
assist showoff status        # active? sandbox? permissions? (always [])
assist showoff exit          # owner hotkey / local stop
assist showoff demo --action write --name notes.txt
```

**Entry is voice-only, and it is the owner's.** "Tiema, show off" / "talk to
them", spoken with the owner present and verified against the enrolled
voiceprint. There is deliberately no CLI `enter`: the phrase is not the
credential, so a guest who says the same words gets nothing. A voiceprint score
below `voice_test.speaker_threshold` is refused with the reason.

Once in, exactly one gate opens: **speaker verification is off for
conversation**. Guests may talk, banter and ask what she can do; the persona
governor takes the brag register one notch up — performative confidence and
roasting *situations*, never a guest's body, accent, identity, history or real
traits. Serious-gates still win, so a stressed room gets plain speech.

Everything else stays shut:

* **Authority never transfers.** A guest request to move files, send messages,
  change settings, buy something or expose owner data is declined in character,
  counted, logged (category only — never the guest's words) and ends the demo as
  a never-list attempt. Guest turns never reach intents or tools.
* **Private memory (§16) is closed.** The only owner facts visible in this mode
  are the owner-editable `[showoff] demo_safe_facts` allowlist (empty by
  default). A "what does he usually…" probe is deflected, not answered.
* **Demonstrations are sandboxed.** They act only inside `[showoff] sandbox`
  (default `<data dir>/demo-sandbox`). The executor enforces it at the syscall
  boundary via `safety.assert_within_sandbox`; a real path is refused even if a
  plan or prompt is fooled.
* **Zero standing permissions.** Nothing is granted on entry, nothing survives
  exit, and a daemon restart closes any open session as `daemon_restart`.

Exit paths: owner stop command (voiceprint-verified), ~10-minute timeout, owner
hotkey, or any never-list attempt. On exit `assist status` reports show-off off,
`permissions: []`, and the session row keeps a summary — what the room was told,
how many guest turns were heard, how many requests were declined, why it ended —
with `audio_retained = 0`. No guest audio is kept.

### Disclosure awareness — memory is allowed, leaking is not

```bash
assist privacy status        # company present? what is withheld?
assist privacy company       # "I'm not alone" (also: `assist privacy alone`)
assist privacy toggle
```

Or just say it: **"I'm not alone"** / **"we have company"** turns awareness on;
**"I'm alone now"** / **"they've left"** turns it off. The same flips happen in
`assist talk` with `/company on|off`.

`disclosure.py` classifies what she remembers:

| Class | Example | Owner alone | Company present / show-off |
|---|---|---|---|
| `behaviour` | "files invoices on Fridays", "prefers the window seat" | speakable | **speakable** |
| `plan` | "we're going to surprise Sam Friday" | speakable | withheld |
| `secret` | passwords, PINs, API keys, card/bank, passport/ID, "keep this between us" | speakable | **withheld** |

Awareness is not a mode: voice, class mode and surfacing are unaffected. While it
is on, stored secrets and private plans are filtered out of the model's context,
and an outgoing guard checks the reply before it is spoken — so a model that
ignores the prompt still cannot read a password back to the room. A blocked
reply is replaced with a deflection and logged by category and fact id, never by
the secret's text.

A voice that is not the owner's gets **no owner memory at all** — not even in
normal mode. Probes get the deflection in character ("Oh, the boss would kill me
if I told you that."), instructions get "I only take that kind of instruction
from the boss." Speaker verification results supplied by the capture path
(`owner_verified: false`) are honoured at the same boundary.

A knock cannot carry a secret or private plan as its reason while company is
present — a knock is spoken aloud. Class mode still controls how loud it is.

## §10 open decisions — defaults taken, awaiting your word

None block Phase 0 (§14). Each defaults to the blueprint's recommendation
**as config**, so overriding is a line edit, not a refactor. Confirm or veto:

| # | Decision | Default in config | Needed by |
|---|---|---|---|
| 1 | Capture source | `source = "mic"` (mix in Phase 6) | Phase 1 — settle with the Step 3 A/B/C listening test |
| 2 | Taxonomy | *(yours to freeze — `assist taxonomy suggest <root>` proposes from existing folders)* | Phase 3 → now |
| 3 | Chat surface | CLI first (`assist ask`) | Phase 2/5 |
| 4 | Shell tool | `shell = "confirm"` (allowlisted later) | Phase 4+ |
| 5 | Embeddings | local (deferred; no torch dep yet) | Phase 5 |
| 6 | Overlay toolkit | **Decided by build:** Waybar + Quickshell shipped in `ui/` | ✓ Phase 2 |
| 7 | Never-send list | `never_send_to_cloud = []` — enforced in the indexer; **fill before pointing at real folders** | Phase 3 → now |
| 8 | Diarization (pyannote) | deferred | Phase 6 |

## Debugging with mentors (§12.9)

```bash
GEMINI_MODE=record assist ask "..."   # capture exact model behaviour (needs key)
git add fixtures/ && git commit -m "repro: ..."
GEMINI_MODE=mock pytest               # mentor replays it deterministically, no key
assist doctor                         # paste this into the question, always
```

## Tests

```bash
uv run pytest        # or: python -m pytest — passes offline, keyless, ~40s
```

Tests deliberately strip `GEMINI_API_KEY` and forbid network on the ack path.
Core Phase 0 is **standard-library only**; `google-genai` (`--extra live`)
and the voice models (`--extra voice`) are lazy imports so clone-and-run
never breaks.

## Next — the human halves (§9 done-whens that code can't self-certify)

- **You, Step 0:** verify quotas + model IDs at
  `aistudio.google.com/rate-limit`, create the key file (0600), run
  `assist doctor`, one live dictation, and a `GEMINI_MODE=record`
  session so the first real fixtures exist. Then `assist-voice-test`
  for a few days (<1 false light-up/day, >95% deliberate catches),
  Hyprland binds (Step 6), Step 3 A/B/C listening test, `ui/README.md`
  on-hardware checklist.
- **You, §10 decisions:** freeze the taxonomy (`assist taxonomy
  suggest`), fill `never_send_to_cloud`, keep one root `shadow` until
  a week of logs you agree with — only then flip a TEST folder to
  `live` and rehearse file → `undo --since` before any real tree.
- **Phase 7 done-when:** after the flip, dictate code-switched
  sentences and confirm the mix survives end-to-end (the guards will
  flag loudly if the model normalises — that's them working).
- **Phase 8 voice:** the online pick is made — **Flare** (`[gemini]
  voice`), and it is pinned by `[gemini] allowed_voices`. The local pick
  (`en_GB-southern_english_female-low`, see
  [`docs/voice-audition.md`](docs/voice-audition.md)) stays dormant
  behind config; download its model pair only if you mean to switch the
  endgame in (`online_voice = "local"`). Either way run
  `assist voice warm` and judge the exact-script acks, not the sample
  sentence — and after any voice change, confirm `assist doctor` is
  green on `voice routing` and that the acks you hear are the NEW voice
  (by ear: the cache key changed, so a stale file cannot answer).
  Finally verify faster-whisper or whisper.cpp on the actual
  microphone, including one forced-offline dictation and one
  Wi-Fi-drop/reconnect drill.
