// Elaria Arena Link — MV3 service worker bridge (local prototype).
//
// Responsibilities (policy/ledger/readback live in the Python transport;
// this worker is the privileged browser bridge):
// - bindings registry + session stop latch in chrome.storage.session
//   (survives worker restarts within one browser run; cleared at browser
//   restart, which correctly invalidates bindings);
// - popup messages: designate current tab / stop / status (visible state);
// - native-messaging port ops from the local host: probe/read/send/
//   register/stop/status/tabOrigin — sender-side validation on every op:
//   binding fields (incl. expiry) must match storage, session not stopped;
// - injection only via chrome.scripting into the ONE designated tab;
//   never activates/focuses any tab or window, never synthesizes keys.
// Attempt write-ahead is mirrored here (storage.session ledger) before
// the click; a lost injection result is reported as uncertain, and the
// Python transport alone decides confirmation from readback evidence.

const KEY = "elaria-arena-link-v1";
const NATIVE_HOST = "com.elaria.arena_link";

async function loadState() {
  const got = await chrome.storage.session.get(KEY);
  const state = got[KEY];
  if (state && state.bindings && state.stopped) return state;
  return { bindings: {}, stopped: {}, ledger: {}, audit: [] };
}

async function saveState(state) {
  // Monotonic stop latch: never let a stale snapshot drop a stop.
  const current = await loadState();
  for (const [sessionId, reason] of Object.entries(current.stopped || {})) {
    if (!(sessionId in state.stopped)) state.stopped[sessionId] = reason;
  }
  await chrome.storage.session.set({ [KEY]: state });
}

function audit(state, event, fields) {
  const row = { event, ts: Date.now() };
  Object.assign(row, fields || {});
  state.audit = (state.audit || []).concat([row]).slice(-200);
}

async function inject(tabId, func, args) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func,
    args: args || [],
  });
  if (!results || !results[0]) throw new Error("injection_empty");
  return results[0].result;
}

async function probeTab(tabId) {
  return inject(tabId, () => globalThis.__elariaAdapter.probe(), []);
}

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
  if (state.stopped[binding.sessionId]) return state.stopped[binding.sessionId];
  if (Date.now() / 1000 > stored.expiresAt) return "session_expired";
  return null;
}

async function opProbe(msg) {
  return { ok: true, result: await probeTab(msg.tabId) };
}

async function opRead(msg) {
  const state = await loadState();
  const binding = state.bindings[msg.bindingId];
  const problem = bindingProblem(state, binding);
  if (problem) return { ok: false, error: problem };
  const result = await inject(
    binding.tabId,
    (after, limit) => globalThis.__elariaAdapter.readMessages(after, limit),
    [msg.afterNodeId || 0, msg.limit || 50]
  );
  return { ok: true, result };
}

async function opSend(msg) {
  const state = await loadState();
  const binding = state.bindings[msg.bindingId];
  const problem = bindingProblem(state, binding);
  if (problem) return { ok: false, error: problem };
  // Write-ahead mirror before any click can happen.
  state.ledger[msg.attemptId] = {
    bindingId: binding.bindingId,
    state: "dispatched",
    ts: Date.now(),
  };
  audit(state, "send_dispatch", { attemptId: msg.attemptId });
  await saveState(state);
  let result;
  try {
    result = await inject(
      binding.tabId,
      (text, attemptId, origin, conversationKey, pageInstanceId) =>
        globalThis.__elariaAdapter.composeAndSend(
          text,
          attemptId,
          origin,
          conversationKey,
          pageInstanceId
        ),
      [
        msg.text,
        msg.attemptId,
        binding.origin,
        binding.conversationKey,
        binding.pageInstanceId,
      ]
    );
  } catch (err) {
    // The click may or may not have happened: report ack loss honestly.
    return { ok: false, error: "ack_lost", uncertain: true };
  }
  const after = await loadState();
  if (after.ledger[msg.attemptId]) {
    after.ledger[msg.attemptId].state = result && result.clicked ? "dispatched" : "refused";
    await saveState(after);
  }
  return { ok: true, result };
}

async function opRegister(msg) {
  const binding = msg.binding;
  if (!binding || !binding.bindingId) return { ok: false, error: "binding_invalid" };
  const probe = await probeTab(binding.tabId);
  if (probe.origin !== binding.origin) return { ok: false, error: "origin_mismatch" };
  if (probe.conversationKey !== binding.conversationKey) {
    return { ok: false, error: "conversation_mismatch" };
  }
  if (probe.pageInstanceId !== binding.pageInstanceId) {
    return { ok: false, error: "stale_page" };
  }
  const state = await loadState();
  state.bindings[binding.bindingId] = binding;
  audit(state, "bind", { sessionId: binding.sessionId, tabId: binding.tabId });
  await saveState(state);
  return { ok: true, result: { registered: true } };
}

async function opStop(msg) {
  const state = await loadState();
  state.stopped[msg.sessionId] = msg.reason || "owner_stop";
  audit(state, "stop", { sessionId: msg.sessionId });
  await saveState(state);
  return { ok: true, result: { stopped: true } };
}

async function opStatus(msg) {
  const state = await loadState();
  const owned = Object.values(state.bindings).filter(
    (b) => b.sessionId === msg.sessionId
  );
  const now = Date.now() / 1000;
  let visible = "ARMED";
  let reason = "ok";
  if (state.stopped[msg.sessionId]) {
    visible = "STOPPED";
    reason = state.stopped[msg.sessionId];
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

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== "elaria-arena-link") return;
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
        port.postMessage({
          id: msg && msg.id,
          ok: false,
          error: String((err && err.message) || err),
        });
      }
    })();
  });
});

// Popup channel: visible designation + stop. The popup designates its own
// (active) tab only; nothing here can designate a background tab secretly.
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      if (!msg || typeof msg.type !== "string") {
        sendResponse({ ok: false, error: "bad_message" });
        return;
      }
      if (msg.type === "stop") {
        sendResponse(await opStop({ sessionId: msg.sessionId, reason: "owner_stop" }));
        return;
      }
      if (msg.type === "status") {
        sendResponse(await opStatus({ sessionId: msg.sessionId }));
        return;
      }
      if (msg.type === "designate") {
        const sessionId = msg.sessionId;
        const ttlSeconds = Number(msg.ttlSeconds) || 3600;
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
        const state = await loadState();
        if (state.stopped[sessionId]) {
          sendResponse({ ok: false, error: "session_stopped" });
          return;
        }
        state.bindings[binding.bindingId] = binding;
        audit(state, "bind", { sessionId, tabId: tab.id, via: "popup" });
        await saveState(state);
        // Notify the local host (best effort; host may not be running).
        try {
          const port = chrome.runtime.connectNative(NATIVE_HOST);
          port.postMessage({ type: "binding", binding });
          port.disconnect();
        } catch (err) {
          // Host absent is not fatal to the visible popup designation.
        }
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
