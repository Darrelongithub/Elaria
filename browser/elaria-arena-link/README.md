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
| `manifest.json` | MV3 manifest. Permissions: `scripting`, `storage`, `nativeMessaging`; host permission `https://arena.ai/*` (UNVERIFIED pattern). No cookies/tabs/debugger permissions, no `<all_urls>`. |
| `content_adapter.js` | Isolated-world adapter injected into a designated tab. Probe (identity/login/composer/streaming, manual-own counter), cursor-bounded read, draft-verified single-click send. Sets values via native setter + `input` events; clicks the send button; **never focuses, never synthesizes keys, never uses contenteditable composers**. |
| `service_worker.js` | Binding registry, monotonic stop latch, attempt ledger, metadata-only audit ring in `chrome.storage.session`; validates every port op against the stored binding and current tab identity; opens the native-messaging port to the host relay. |
| `popup.html` / `popup.js` | Visible control surface: designate current tab, STOP session, refresh status. Shows no message content. |
| `test/fake_page_harness.js` | Local-only Node harness (fake DOM + `chrome.*` stubs) exercising the real adapter and worker. `node test/fake_page_harness.js`. |
| `../../src/assistant/browser_link/` | Python coordinator seam: contract/caps, framed transport (daemon side), native-host relay (`com.elaria.arena_link`). |

## How a session works

1. Owner opens an Arena tab, clicks the extension popup, **Designate
   current tab** (binding TTL defaults to 30 min; daemon caps at 8 h).
2. The daemon (`ScopedTabTransport.designate`) probes the tab, matches
   origin + conversation key, and registers the binding with both the
   worker and the transport's storage. Each operation re-validates
   identity, conversation, page instance, expiry, and stop latch
   against the trusted stored binding before touching the page.
3. Reads return cursor-bounded messages with adaptation metadata
   (`metadataVerified`, speaker, completion, relay echo) that the
   transport maps onto O's coordinator `Observation` fields. Missing
   site/DOM facts surface as `false`/`None`, never defaults.
4. Sends assemble one exact-verified draft and click once (multi-part
   only with explicit portion consent, each part confirmed by
   readback before the next). A lost ack, ambiguous readback (owner
   typed the same text, or multiple candidates), identity change,
   login wall, streaming state, or expiry stops the session and the
   attempt is UNCERTAIN — never blindly retried.
5. **STOP** in the popup (or the daemon) latches the session off in
   both stores; subsequent reads/sends refuse before any page effect.

The daemon connects to the native host over a 0600 Unix socket in
`$XDG_RUNTIME_DIR` (override: `ELARIA_BROWSER_LINK_SOCK`). Stdout of
the host process is protocol-only; diagnostics go to stderr; no
message content is logged anywhere (audit rows carry sha256 prefixes,
lengths, counts, node ids only).

## Local-only verification (no real browser needed)

```bash
node --check browser/elaria-arena-link/content_adapter.js
node browser/elaria-arena-link/test/fake_page_harness.js   # 12 checks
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
   returns completed messages with `metadataVerified: true` only
   when a stable DOM id exists; verify streaming snapshots return
   `complete: false` and are never relayed onward.
5. **Send check (single, supervised).** Send one short test message
   through the seam; verify exactly one composer fill, one click,
   readback confirmation, and no draft residue. Then test STOP from
   the popup mid-session and confirm the latch blocks further sends.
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
