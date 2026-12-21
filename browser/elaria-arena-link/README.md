# Elaria Arena Link — Chrome extension (issue #223 Phase 2, Z lane)

Local-only Chrome (MV3) extension + native-messaging host relay that
lets Elaria exchange **completed** messages with owner-designated
Arena tabs while the owner is away from the laptop, without focusing
tabs or sending global keyboard input.

**Status: prototype verified against fake pages only.** Nothing in
this directory has run against the real Arena site, a real Chrome
profile, or the owner's account. Every site-specific fact (host
pattern, selectors, DOM identity/completion semantics, framework
input behavior) is marked `UNVERIFIED` in code and fails closed until
the owner-supervised pilot below replaces the placeholders with
measured values. Do not load this into a daily-driver profile before
the pilot.

## Layout

| File | Role |
|---|---|
| `manifest.json` | MV3 manifest. Permissions: `scripting`, `storage`, `nativeMessaging`; host permission `https://arena.ai/*` (UNVERIFIED pattern). No cookies/tabs/debugger permissions, no `<all_urls>`. The adapter is deliberately NOT a manifest content script: it is injected on demand into designated tabs only (no code runs in non-designated tabs). |
| `content_adapter.js` | Isolated-world adapter. The worker ping-verifies or injects it via `chrome.scripting` files injection before every page interaction. Probe (identity/login/composer/page-streaming, manual-own counter), cursor-bounded read with positive-evidence completion/role/identity reporting, draft-verified single-click send with an in-page stop-generation guard. Sets values via native setter + `input` events; clicks the send button; **never focuses, never synthesizes keys, never uses contenteditable composers**. |
| `service_worker.js` | Binding registry, synchronous in-memory stop latch + generation counter and monotonic storage latch in `chrome.storage.session`, attempt ledger, metadata-only audit ring; validates every op against the stored binding and current page instance (navigation/replacement → `stale_page`); owns ONE persistent `connectNative` port to the host relay with disconnect/reconnect backoff. The popup never touches the native port. |
| `popup.html` / `popup.js` | Visible control surface: designate current tab, STOP session, refresh status (runtime messages to the worker only). Shows no message content. |
| `test/fake_page_harness.js` | Local-only Node harness: real worker and adapter in SEPARATE vm contexts, real files-injection, real native-port listener. 16 scenario checks (`node test/fake_page_harness.js`); bridge mode drives the full chain with the Python native host for the pytest E2E. |
| `../../src/assistant/browser_link/` | Python coordinator seam: contract/caps, framed transport (daemon side), native-host relay (`com.elaria.arena_link`). |

## How a session works

1. Owner opens an Arena tab, clicks the extension popup, **Designate
   current tab** (binding TTL defaults to 30 min; daemon caps at 8 h).
2. The daemon (`ScopedTabTransport.designate`) probes the tab, matches
   origin + conversation key, and registers the binding with both the
   worker and the transport's storage. Each operation re-validates
   identity, conversation, page instance, expiry, and stop latch
   against the trusted stored binding before touching the page.
3. Reads return cursor-bounded rows in the canonical bundle-v1
   vocabulary (`node_id` cursor-only, stable `message_id`, `text`,
   `speaker`, `metadata_verified`, `identity_stable`,
   `completion_state`, consistent `complete` bool, `state`,
   `truncated`, `relay_echo`). The page adapter keeps internal role
   vocabulary; the transport normalizes at its boundary.
   Completion is `True` only with POSITIVE node-level evidence and no
   page-level busy marker; missing/ambiguous evidence is
   `complete=false` with `completion_state` `"streaming"` (known,
   coordinator waits) or `"unknown"` (metadata unverified,
   coordinator pauses fail-closed).
   Stable identity requires a DOM attribute id — cursor `node_id`s are
   pagination evidence only and never prove identity. Missing facts
   surface as `False`/`None`, never defaults; unverified rows make the
   coordinator refuse, not guess.
4. Sends assemble and verify ONE exact draft, then click once.
   Splitting into portions happens only with explicit portion consent
   (the coordinator's continuation protocol); the receiving AI is NOT
   assumed to wait for later portions — that semantics is unverified
   until the pilot, and any uncertainty stops the batch. A lost ack,
   ambiguous readback (owner typed the same text, or multiple
   candidates), identity change, login wall, streaming state, or
   expiry stops the session and the attempt is UNCERTAIN — never
   blindly retried. **Owner-draft guard:** the designated tab is
   shared with the owner. The adapter refuses (`composer_not_empty`)
   without touching the composer whenever it already holds ANY text
   — an unsent owner draft, whitespace included — and refuses
   (`draft_mismatch`) if a written draft does not verify exactly
   before the click. The check/write/verify/click sequence is
   synchronous within one page task (the atomicity boundary; edits
   during earlier async stages are caught at this last moment), the
   transport then stops the session (REFUSED attempt, no automatic
   retry), and draft content never appears in reasons or audit
   (content-free reporting). Whether Arena ever populates the
   composer with whitespace fixtures of its own is UNVERIFIED and is
   a pilot check item.
5. **STOP** (popup or daemon) latches synchronously in the worker —
   generation bumped and page-side flag set before any dispatch can
   proceed — and durably in both stores; subsequent reads/sends
   refuse before any page effect. A click already in flight when STOP
   lands is reported honestly (`stoppedDuringFlight` → transport
   UNCERTAIN), never hidden and never retried.

The daemon connects to the native host over a 0600 Unix socket in a
private (0700, euid-owned) directory under `$XDG_RUNTIME_DIR`
(override: `ELARIA_BROWSER_LINK_SOCK` to a private dir; there is no
`/tmp` fallback — the host refuses to start otherwise). Binding
refuses non-socket paths, live sockets, and group/world-accessible
parents; peer uids are verified (SO_PEERCRED). Stdout of the host
process is protocol-only; diagnostics go to stderr; no message
content is logged anywhere (audit rows carry sha256 prefixes,
lengths, counts, node ids only).

## Local-only verification (no real browser needed)

```bash
node --check browser/elaria-arena-link/content_adapter.js
node browser/elaria-arena-link/test/fake_page_harness.js   # 16 checks, ALL PASS
PYTHONPATH=src pytest tests/test_z_browser_link.py tests/test_z_browser_transport.py
```

These prove the prototype's own logic on fakes. They establish
**nothing** about the real Arena site.

## Owner-supervised laptop pilot (DESIGNED — NOT EXECUTED)

Run only on the owner's laptop, hand on keyboard, with a throwaway
test account/conversation first. Do not run against a daily-driver
profile or an account you cannot afford to have automated.

1. **Environment.** Fetch this branch; create a fresh Chrome profile
   dedicated to the pilot. Install the Python seam in a venv.
   Register the native host `com.elaria.arena_link` pointing at
   `python -m assistant.browser_link.native_host` (Chrome native-host
   manifest at the platform location for the *test* profile).
   Load the extension unpacked (`chrome://extensions` → Developer
   mode → Load unpacked → this directory).
2. **Site mapping (read-only first).** Open Arena in the test
   profile. Record, in `content_adapter.js` `CONFIG` and the manifest
   host pattern: the real origin/URL shape, conversation-key source,
   composer element + how React/framework state accepts programmatic
   values, send-button identity, message node marks (stable id?
   role?), streaming/running marker, login-wall marker. Replace every
   `UNVERIFIED` placeholder with the measured value; keep fail-closed
   behavior for anything unmeasurable.
3. **Background-tab check.** With a second tab in the foreground,
   designate the background Arena tab and confirm: probe works on a
   non-active tab, no focus change occurs, the laptop remains fully
   usable (type in another window throughout).
4. **Read check.** Let the test account's AI reply; verify read
   returns completed messages with `metadata_verified`/
   `identity_stable` true ONLY when a real speaker marker and a
   stable DOM id attribute exist (record both, or fix the CONFIG
   placeholders to the real marks); verify that while the page shows
   a busy/streaming marker every row reports `complete: false`, and
   that a node with no completion marker reports
   `completion_state: "unknown"` with `metadata_verified: false` —
   absence of evidence must never read as complete. Also establish whether
   the receiving AI waits for continuation portions; if it does not,
   multi-portion relay stays disabled.
5. **Send check (single, supervised).** Send one short test message
   through the seam; verify exactly one composer fill, one click,
   readback confirmation, and no draft residue. Verify the
   owner-draft guard: type (don't send) a draft in the designated
   tab, trigger a relay send, and confirm refusal with the draft
   preserved verbatim and the session stopped; clear the draft and
   confirm no automatic retry occurs. Then test STOP from the popup
   mid-session and confirm the latch blocks further sends.
6. **Failure drills.** (a) Restart Chrome mid-session → binding must
   die as stale, not resurrect. (b) Navigate the designated tab to a
   different conversation → send must refuse. (c) Let the binding
   expire → all ops refuse. (d) Kill the native host mid-send →
   attempt must land UNCERTAIN, session stopped, zero re-clicks.
7. **Content check.** Grep extension storage, host stderr, and daemon
   logs: no message bodies anywhere (hashes/lengths/counts only).

Exit criteria for the pilot: real selectors/identity/completion
recorded with evidence; background use confirmed without focus or
keyboard theft; stop/expiry/stale paths observed working. Anything
not observed stays `UNVERIFIED` and fails closed.

## Not in scope here

No credentials/cookies/profile copies, no remote-debugging exposure,
no real-account sends from any sandbox, no installation or deployment
automation, no watcher (#218) wiring, no coordinator policy (that is
O's `src/assistant/hands/` surface; this seam supplies the
Observation-shaped metadata it requires).
