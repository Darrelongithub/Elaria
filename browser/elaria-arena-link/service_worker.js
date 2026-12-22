// Elaria Arena Link — MV3 service worker bridge (local prototype).
//
// Responsibilities (policy/ledger/readback live in the Python transport;
// this worker is the privileged browser bridge):
// - bindings registry + session stop latch in chrome.storage.session
//   (survives worker restarts within one browser run; cleared at browser
//   restart, which correctly invalidates bindings), plus an in-memory
//   synchronous stop latch + generation counter (see below);
// - popup messages: designate current tab / stop / status (visible state);
// - ONE persistent native-messaging port to the local host
//   (chrome.runtime.connectNative), with disconnect/reconnect handling;
//   host requests arrive on that port's onMessage — there is no other
//   request channel;
// - adapter loading: the content adapter is NOT preloaded. Every page
//   interaction first verifies (ping) or injects content_adapter.js via
//   chrome.scripting files injection into the designated tab only;
// - stop/dispatch synchronization: stop is latched SYNCHRONOUSLY in
//   memory (and the per-session generation bumped) before any await;
//   sends run on a per-session queue and re-check the latch+generation
//   immediately before dispatch; the injected compose call also checks
//   a page-side generation flag synchronously before clicking. A stop
//   processed after the click is reported as stoppedDuringFlight — the
//   outcome is surfaced honestly, never retried here.
// - sender-side validation on every op: binding fields (incl. expiry)
//   must match storage, session not stopped, page instance must match
//   the binding (navigation/replacement fails closed as stale_page);
// - read-only site survey: served ONLY to the popup (owner click on
//   the active tab, before any binding exists). Deliberately absent
//   from PORT_OPS below — the daemon/native host can never trigger a
//   survey of an unattended tab. Reports are metadata-only by
//   construction in the adapter (see survey() in content_adapter.js).
// Injection only via chrome.scripting into the ONE designated tab;
// never activates/focuses any tab or window, never synthesizes keys.
// Attempt write-ahead is mirrored here (storage.session ledger) before
// the click; a lost injection result is reported as uncertain, and the
// Python transport alone decides confirmation from readback evidence.

const KEY = "elaria-arena-link-v1";
const NATIVE_HOST = "com.elaria.arena_link";
const ADAPTER_FILE = "content_adapter.js";
const ADAPTER_VERSION = "3";
const SCRIPT_TIMEOUT_MS = 8000;

// Synchronous in-memory stop state. Updated before any await in stop
// handlers so a send issued concurrently cannot slip past a processed
// stop. Storage remains the durable mirror across worker restarts.
const memoryStopped = new Map(); // sessionId -> reason
const stopGenerations = new Map(); // sessionId -> integer generation

function generationOf(sessionId) {
  return stopGenerations.get(sessionId) || 0;
}

function latchStopMemory(sessionId, reason) {
  memoryStopped.set(sessionId, reason);
  stopGenerations.set(sessionId, generationOf(sessionId) + 1);
}

// Per-session serialization for side-effecting ops (send, stop persist,
// register, designate). Reads/probes are side-effect free and only
// consult the synchronous latch.
const sessionQueues = new Map();

function enqueueSession(sessionId, fn) {
  const previous = sessionQueues.get(sessionId) || Promise.resolve();
  const run = previous.then(fn, fn);
  sessionQueues.set(sessionId, run.catch(() => {}));
  return run;
}

async function loadState() {
  const got = await chrome.storage.session.get(KEY);
  const state = got[KEY];
  const base =
    state && state.bindings && state.stopped
      ? state
      : { bindings: {}, stopped: {}, ledger: {}, audit: [] };
  // Memory latch wins over any stale stored snapshot.
  for (const [sessionId, reason] of memoryStopped) {
    base.stopped[sessionId] = reason;
  }
  return base;
}

async function saveState(state) {
  // Monotonic stop latch: never let a stale snapshot drop a stop.
  const current = await loadState();
  for (const [sessionId, reason] of Object.entries(current.stopped || {})) {
    if (!(sessionId in state.stopped)) state.stopped[sessionId] = reason;
  }
  for (const [sessionId, reason] of memoryStopped) {
    state.stopped[sessionId] = reason;
  }
  await chrome.storage.session.set({ [KEY]: state });
}

function audit(state, event, fields) {
  const row = { event, ts: Date.now() };
  Object.assign(row, fields || {});
  state.audit = (state.audit || []).concat([row]).slice(-200);
}

// ------------------------------------------------------------- injection

function executeScriptTimed(spec) {
  let timer = null;
  const timeout = new Promise((resolve, reject) => {
    timer = setTimeout(() => reject(new Error("injection_timeout")), SCRIPT_TIMEOUT_MS);
  });
  return Promise.race([chrome.scripting.executeScript(spec), timeout]).finally(() => {
    if (timer !== null) clearTimeout(timer);
  });
}

async function pingAdapter(tabId) {
  const results = await executeScriptTimed({
    target: { tabId },
    func: () => {
      const adapter = globalThis.__elariaAdapter;
      return adapter ? { version: adapter.VERSION || null } : null;
    },
    args: [],
  });
  return results && results[0] ? results[0].result : null;
}

async function ensureAdapter(tabId) {
  let ping = null;
  try {
    ping = await pingAdapter(tabId);
  } catch (err) {
    ping = null; // fall through to files injection below
  }
  if (ping && ping.version === ADAPTER_VERSION) return;
  try {
    await executeScriptTimed({
      target: { tabId },
      files: [ADAPTER_FILE],
    });
  } catch (err) {
    throw new Error("adapter_unavailable");
  }
  ping = await pingAdapter(tabId);
  if (!ping || ping.version !== ADAPTER_VERSION) {
    throw new Error("adapter_unavailable");
  }
}

async function callAdapter(tabId, func, args) {
  await ensureAdapter(tabId);
  const results = await executeScriptTimed({
    target: { tabId },
    func,
    args: args || [],
  });
  if (!results || !results[0]) throw new Error("injection_empty");
  return results[0].result;
}

async function probeTab(tabId) {
  return callAdapter(tabId, () => globalThis.__elariaAdapter.probe(), []);
}

// ------------------------------------------------------------- validation

function bindingProblem(state, binding) {
  if (!binding) return "binding_unknown";
  const stored = state.bindings[binding.bindingId];
  if (!stored) return "binding_unknown";
  if (
    stored.sessionId !== binding.sessionId ||
    stored.tabId !== binding.tabId ||
    stored.origin !== binding.origin ||
    stored.conversationKey !== binding.conversationKey ||
    stored.pageInstanceId !== binding.pageInstanceId ||
    stored.expiresAt !== binding.expiresAt
  ) {
    return "wrong_tab";
  }
  if (memoryStopped.has(binding.sessionId)) {
    return memoryStopped.get(binding.sessionId);
  }
  if (state.stopped[binding.sessionId]) return state.stopped[binding.sessionId];
  if (Date.now() / 1000 > stored.expiresAt) return "session_expired";
  return null;
}

function probeProblem(probe, binding) {
  if (!probe) return "adapter_unavailable";
  if (probe.origin !== binding.origin) return "origin_mismatch";
  if (probe.conversationKey !== binding.conversationKey) {
    return "conversation_mismatch";
  }
  if (probe.pageInstanceId !== binding.pageInstanceId) return "stale_page";
  if (probe.loginWall) return "login_wall";
  return null;
}

// ------------------------------------------------------------------- ops

async function opProbe(msg) {
  return { ok: true, result: await probeTab(msg.tabId) };
}

async function opRead(msg) {
  const state = await loadState();
  const binding = state.bindings[msg.bindingId];
  const problem = bindingProblem(state, binding);
  if (problem) return { ok: false, error: problem };
  const probe = await probeTab(binding.tabId);
  const probeBad = probeProblem(probe, binding);
  if (probeBad) return { ok: false, error: probeBad };
  const result = await callAdapter(
    binding.tabId,
    (after, limit) => globalThis.__elariaAdapter.readMessages(after, limit),
    [msg.afterNodeId || 0, msg.limit || 50]
  );
  return { ok: true, result };
}

async function opSend(msg) {
  const initial = await loadState();
  const binding = initial.bindings[msg.bindingId];
  const initialProblem = bindingProblem(initial, binding);
  // preDispatch: refusal decided before ANY injection — the host can
  // prove zero page effect, so the transport must never call this
  // UNCERTAIN (see PreDispatchRefused in contract.py).
  if (initialProblem) return { ok: false, error: initialProblem, preDispatch: true };
  const sessionId = binding.sessionId;
  return enqueueSession(sessionId, async () => {
    const state = await loadState();
    const problem = bindingProblem(state, binding);
    if (problem) return { ok: false, error: problem, preDispatch: true };
    // Re-check the synchronous latch/generation immediately before any
    // page effect. A stop processed while this send waited in the queue
    // (or during earlier awaits) refuses here, pre-click.
    if (memoryStopped.has(sessionId)) {
      return { ok: false, error: memoryStopped.get(sessionId), preDispatch: true };
    }
    const generationAtDispatch = generationOf(sessionId);
    // Write-ahead mirror before any click can happen.
    state.ledger[msg.attemptId] = {
      bindingId: binding.bindingId,
      state: "dispatched",
      ts: Date.now(),
    };
    audit(state, "send_dispatch", { attemptId: msg.attemptId });
    await saveState(state);
    if (memoryStopped.has(sessionId)) {
      const refused = await loadState();
      if (refused.ledger[msg.attemptId]) {
        refused.ledger[msg.attemptId].state = "refused";
        await saveState(refused);
      }
      return { ok: false, error: memoryStopped.get(sessionId), preDispatch: true };
    }
    let result;
    try {
      result = await callAdapter(
        binding.tabId,
        (
          text,
          attemptId,
          origin,
          conversationKey,
          pageInstanceId,
          stopGeneration,
          sessionId
        ) =>
          globalThis.__elariaAdapter.composeAndSend(
            text,
            attemptId,
            origin,
            conversationKey,
            pageInstanceId,
            stopGeneration,
            sessionId
          ),
        [
          msg.text,
          msg.attemptId,
          binding.origin,
          binding.conversationKey,
          binding.pageInstanceId,
          generationAtDispatch,
          sessionId,
        ]
      );
    } catch (err) {
      // The click may or may not have happened: report ack loss honestly.
      return { ok: false, error: "ack_lost", uncertain: true };
    }
    const stoppedDuringFlight =
      generationOf(sessionId) !== generationAtDispatch || memoryStopped.has(sessionId);
    const after = await loadState();
    if (after.ledger[msg.attemptId]) {
      after.ledger[msg.attemptId].state =
        result && result.clicked ? "dispatched" : "refused";
      await saveState(after);
    }
    if (result && typeof result === "object" && stoppedDuringFlight) {
      return { ok: true, result: { ...result, stoppedDuringFlight: true } };
    }
    return { ok: true, result };
  });
}

async function opRegister(msg) {
  const binding = msg.binding;
  if (!binding || !binding.bindingId) return { ok: false, error: "binding_invalid" };
  const probe = await probeTab(binding.tabId);
  const probeBad = probeProblem(probe, binding);
  if (probeBad) return { ok: false, error: probeBad };
  const sessionId = binding.sessionId;
  return enqueueSession(sessionId, async () => {
    const state = await loadState();
    if (memoryStopped.has(sessionId) || state.stopped[sessionId]) {
      return { ok: false, error: "session_stopped" };
    }
    state.bindings[binding.bindingId] = binding;
    audit(state, "bind", { sessionId, tabId: binding.tabId });
    await saveState(state);
    return { ok: true, result: { registered: true } };
  });
}

async function stopSession(sessionId, reason) {
  const effectiveReason = reason || "owner_stop";
  // Synchronous latch FIRST: any send checking after this point refuses
  // pre-click, and the page-side flag task below is queued before any
  // compose task issued later.
  latchStopMemory(sessionId, effectiveReason);
  const generation = generationOf(sessionId);
  const state = await loadState();
  const tabIds = Object.values(state.bindings)
    .filter((b) => b.sessionId === sessionId)
    .map((b) => b.tabId);
  for (const tabId of tabIds) {
    executeScriptTimed({
      target: { tabId },
      // Per-session page flag map: stopping this session must not
      // block other sessions' dispatches to the same tab.
      func: (gen, sid) => {
        const generations =
          globalThis.__elariaStopGenerations &&
          typeof globalThis.__elariaStopGenerations === "object"
            ? globalThis.__elariaStopGenerations
            : {};
        generations[sid] = gen;
        globalThis.__elariaStopGenerations = generations;
      },
      args: [generation, sessionId],
    }).catch(() => {
      // Best effort: if the flag cannot be set (tab gone etc.), the
      // worker-side latch still blocks every new dispatch; a click in a
      // task already running is reported as stoppedDuringFlight.
    });
  }
  // Persist directly (NOT via the session queue): saveState merges the
  // synchronous memory latch monotonically, so this is race-safe without
  // queueing behind an in-flight send — stop must never wait on dispatch.
  state.stopped[sessionId] = effectiveReason;
  audit(state, "stop", { sessionId });
  await saveState(state);
  emitEvent({ type: "event", event: "session_stopped", sessionId, reason: effectiveReason });
  return { ok: true, result: { stopped: true } };
}

async function opStop(msg) {
  return stopSession(msg.sessionId, msg.reason || "owner_stop");
}

async function opStatus(msg) {
  const state = await loadState();
  const owned = Object.values(state.bindings).filter(
    (b) => b.sessionId === msg.sessionId
  );
  const now = Date.now() / 1000;
  let visible = "ARMED";
  let reason = "ok";
  if (memoryStopped.has(msg.sessionId) || state.stopped[msg.sessionId]) {
    visible = "STOPPED";
    reason = memoryStopped.get(msg.sessionId) || state.stopped[msg.sessionId];
  } else if (owned.length === 0) {
    visible = "UNBOUND";
    reason = "no_binding";
  } else if (owned.every((b) => now > b.expiresAt)) {
    visible = "EXPIRED";
    reason = "session_expired";
  }
  return {
    ok: true,
    result: {
      state: visible,
      reason,
      bindings: owned.map((b) => ({
        bindingId: b.bindingId,
        tabId: b.tabId,
        origin: b.origin,
        conversationKey: b.conversationKey,
      })),
    },
  };
}

async function opTabOrigin(msg) {
  const tab = await chrome.tabs.get(msg.tabId);
  let origin = null;
  try {
    origin = tab && tab.url ? new URL(tab.url).origin : null;
  } catch (err) {
    origin = null;
  }
  return { ok: true, result: { origin } };
}

const PORT_OPS = {
  probe: opProbe,
  read: opRead,
  send: opSend,
  register: opRegister,
  stop: opStop,
  status: opStatus,
  tabOrigin: opTabOrigin,
};

// ---------------------------------------------------------- native port

let nativePort = null;
let nativeRetryTimer = null;
let nativeRetryMs = 250;
let nativeWanted = false;

function scheduleNativeReconnect() {
  if (!nativeWanted || nativeRetryTimer !== null || nativePort) return;
  nativeRetryTimer = setTimeout(() => {
    nativeRetryTimer = null;
    if (!nativePort) {
      connectNativePort();
      if (!nativePort) scheduleNativeReconnect();
    }
  }, nativeRetryMs);
  nativeRetryMs = Math.min(nativeRetryMs * 2, 5000);
}

function connectNativePort() {
  if (nativePort) return nativePort;
  let port;
  try {
    port = chrome.runtime.connectNative(NATIVE_HOST);
  } catch (err) {
    scheduleNativeReconnect();
    return null;
  }
  nativePort = port;
  nativeRetryMs = 250;
  port.onMessage.addListener((msg) => {
    (async () => {
      try {
        if (!msg || typeof msg.op !== "string" || !(msg.op in PORT_OPS)) {
          port.postMessage({ id: msg && msg.id, ok: false, error: "unsupported_op" });
          return;
        }
        const reply = await PORT_OPS[msg.op](msg);
        port.postMessage({ id: msg.id, ...reply });
      } catch (err) {
        try {
          port.postMessage({
            id: msg && msg.id,
            ok: false,
            error: String((err && err.message) || err),
          });
        } catch (postErr) {
          // Port already gone; the host will surface extension_down.
        }
      }
    })();
  });
  port.onDisconnect.addListener(() => {
    if (nativePort === port) nativePort = null;
    scheduleNativeReconnect();
  });
  return port;
}

function emitEvent(evt) {
  const port = connectNativePort();
  if (!port) return;
  try {
    port.postMessage(evt);
  } catch (err) {
    // Host down: daemon learns of the state from op validation instead.
  }
}

// Connector lifecycle: keep exactly one persistent native channel while
// the worker lives. The host process (re)launched by Chrome attaches to
// this port; disconnects trigger reconnect with bounded backoff.
nativeWanted = true;
connectNativePort();

// Popup channel: visible designation + stop. The popup designates its
// own (active) tab only; nothing here can designate a background tab
// secretly. The popup never touches the native port — the worker owns it.
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      if (!msg || typeof msg.type !== "string") {
        sendResponse({ ok: false, error: "bad_message" });
        return;
      }
      if (msg.type === "stop") {
        // stopSession latches synchronously on entry, before any await.
        sendResponse(await stopSession(msg.sessionId, "owner_stop"));
        return;
      }
      if (msg.type === "status") {
        sendResponse(await opStatus({ sessionId: msg.sessionId }));
        return;
      }
      if (msg.type === "survey") {
        // Read-only first pilot step. Owner-clicked, active tab only
        // (same visible surface as designate). No binding/session is
        // required or created; nothing is sent, written, or clicked
        // in the page beyond the adapter's page-instance stamp.
        const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
        const tab = tabs && tabs[0];
        if (!tab) {
          sendResponse({ ok: false, error: "no_active_tab" });
          return;
        }
        const report = await callAdapter(
          tab.id,
          () => globalThis.__elariaAdapter.survey(),
          []
        ).catch(() => null);
        if (!report || typeof report !== "object") {
          sendResponse({ ok: false, error: "adapter_unavailable" });
          return;
        }
        const state = await loadState();
        audit(state, "survey", {
          tabId: tab.id,
          origin: typeof report.origin === "string" ? report.origin : null,
          messages:
            report.messages && typeof report.messages.nodeCount === "number"
              ? report.messages.nodeCount
              : null,
          composers: Array.isArray(report.composers) ? report.composers.length : null,
        });
        await saveState(state);
        sendResponse({ ok: true, result: { survey: report } });
        return;
      }
      if (msg.type === "designate") {
        const sessionId = msg.sessionId;
        const ttlSeconds = Number(msg.ttlSeconds) || 3600;
        if (memoryStopped.has(sessionId)) {
          sendResponse({ ok: false, error: "session_stopped" });
          return;
        }
        const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
        const tab = tabs && tabs[0];
        if (!tab) {
          sendResponse({ ok: false, error: "no_active_tab" });
          return;
        }
        const probe = await probeTab(tab.id);
        if (probe.loginWall) {
          sendResponse({ ok: false, error: "login_wall" });
          return;
        }
        if (!probe.conversationKey) {
          sendResponse({ ok: false, error: "conversation_unverified" });
          return;
        }
        if (!probe.composerPresent || !probe.sendPresent) {
          sendResponse({ ok: false, error: "composer_missing" });
          return;
        }
        const binding = {
          bindingId:
            "bind-" + Date.now().toString(36) + "-" + Math.floor(Math.random() * 1e9).toString(36),
          sessionId,
          tabId: tab.id,
          origin: probe.origin,
          conversationKey: probe.conversationKey,
          pageInstanceId: probe.pageInstanceId,
          expiresAt: Date.now() / 1000 + ttlSeconds,
        };
        const registered = await enqueueSession(sessionId, async () => {
          const state = await loadState();
          if (memoryStopped.has(sessionId) || state.stopped[sessionId]) {
            return { ok: false, error: "session_stopped" };
          }
          state.bindings[binding.bindingId] = binding;
          audit(state, "bind", { sessionId, tabId: tab.id, via: "popup" });
          await saveState(state);
          return { ok: true };
        });
        if (!registered.ok) {
          sendResponse({ ok: false, error: registered.error });
          return;
        }
        emitEvent({ type: "event", event: "binding_registered", binding });
        sendResponse({ ok: true, result: { binding } });
        return;
      }
      sendResponse({ ok: false, error: "unsupported" });
    } catch (err) {
      sendResponse({ ok: false, error: String((err && err.message) || err) });
    }
  })();
  return true;
});
