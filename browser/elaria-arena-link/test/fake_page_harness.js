// Local-only Node harness for the Elaria Arena Link prototype.
//
// Runs the REAL service_worker.js and content_adapter.js in SEPARATE vm
// contexts (worker globals != page globals), with a chrome.scripting
// stub that genuinely injects content_adapter.js into the page context
// (files injection) and evaluates worker-supplied functions there —
// exactly like Chrome's isolated worlds. The adapter is NEVER preloaded
// by the harness; loading it is the worker's job, and the scenarios
// below prove unloaded/missing/navigation/replacement behavior.
//
// Native messaging is exercised through the worker's real
// chrome.runtime.connectNative port listener (no fabricated onConnect
// port). In bridge mode (ELARIA_HARNESS_BRIDGE=1, used by the pytest
// end-to-end test) that port is framed over a Unix socket to the real
// Python native host, and scenarios are driven over a control socket.
//
// This proves the prototype's own logic on fake pages. It proves
// NOTHING about the real Arena site, real Chrome, or real selectors
// (all UNVERIFIED placeholders in content_adapter.js CONFIG).
//
// Usage:
//   node test/fake_page_harness.js            (scenario checks, exit 0 = pass)
//   ELARIA_HARNESS_BRIDGE=1 ELARIA_BRIDGE_SOCK=<path> \
//   ELARIA_HARNESS_CONTROL_SOCK=<path> node test/fake_page_harness.js

"use strict";
const fs = require("node:fs");
const net = require("node:net");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..");
const SW_SOURCE = fs.readFileSync(path.join(ROOT, "service_worker.js"), "utf8");
const BRIDGE_MODE = process.env.ELARIA_HARNESS_BRIDGE === "1";

// ---------------------------------------------------------------- fake DOM
class FakeEl {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.attrs = new Map();
    this.children = [];
    this.parent = null;
    this.textContent = "";
    this.innerText = undefined;
    this.disabled = false;
    this._registry = null;
  }
  getAttribute(name) {
    return this.attrs.has(name) ? this.attrs.get(name) : null;
  }
  getAttributeNames() {
    return Array.from(this.attrs.keys());
  }
  setAttribute(name, value) {
    this.attrs.set(name, String(value));
  }
  hasAttribute(name) {
    return this.attrs.has(name);
  }
  appendChild(child) {
    child.parent = this;
    this.children.push(child);
    if (this._registry && !this._registry.includes(child)) {
      this._registry.push(child);
    }
    return child;
  }
  removeChild(child) {
    this.children = this.children.filter((c) => c !== child);
    child.parent = null;
    if (child._registry) {
      const i = child._registry.indexOf(child);
      if (i >= 0) child._registry.splice(i, 1);
    }
    return child;
  }
  dispatchEvent(evt) {
    this._lastEvent = evt;
    return true;
  }
  click() {
    this._clicks = (this._clicks || 0) + 1;
    if (typeof this.onclick === "function") this.onclick();
  }
}

class FakeEvent {
  constructor(type, opts) {
    this.type = type;
    this.bubbles = Boolean(opts && opts.bubbles);
  }
}

function matchSimple(el, simple) {
  let rest = simple;
  const tagMatch = rest.match(/^[a-zA-Z][\w-]*/);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  const attrRe = /\[([\w-]+)(?:=(['"])(.*?)\2)?\]/g;
  let m;
  while ((m = attrRe.exec(rest)) !== null) {
    const [, name, , value] = m;
    if (!el.hasAttribute(name)) return false;
    if (value !== undefined && el.getAttribute(name) !== value) return false;
  }
  return true;
}

function matchSelector(el, selector) {
  const parts = selector.trim().split(/\s+/);
  if (!matchSimple(el, parts[parts.length - 1])) return false;
  let ancestor = el.parent;
  for (let i = parts.length - 2; i >= 0; i -= 1) {
    while (ancestor && !matchSimple(ancestor, parts[i])) ancestor = ancestor.parent;
    if (!ancestor) return false;
    ancestor = ancestor.parent;
  }
  return true;
}

function makePage(tabId, { origin = "https://arena.ai", pathname = "/chat/fake-conv-1", corruptDraft = false } = {}) {
  const page = {
    tabId,
    origin,
    corruptDraft,
    clicks: 0,
    _ownSeq: 0,
    _stored: "",
  };
  page.makeEl = (tag) => {
    const el = new FakeEl(tag);
    el._registry = page.registry;
    page.registry.push(el);
    return el;
  };
  page.seedMessage = ({ messageId = null, speaker = null, text = "", completeState = "complete", truncated = false } = {}) => {
    const el = page.makeEl("div");
    el.setAttribute("data-elaria-message", "1");
    if (messageId !== null) el.setAttribute("data-message-id", String(messageId));
    if (speaker) el.setAttribute("data-speaker", speaker);
    if (completeState === "complete") el.setAttribute("data-complete", "true");
    else if (completeState === "streaming") el.setAttribute("data-complete", "false");
    // "unknown": deliberately no completion marker at all.
    if (truncated) el.setAttribute("data-truncated", "true");
    el.innerText = text;
    el.textContent = text;
    page.mainEl.appendChild(el);
    return el;
  };
  page.setBusy = (on) => {
    if (on && !page.busyEl) {
      page.busyEl = page.makeEl("div");
      page.busyEl.setAttribute("aria-busy", "true");
      page.body.appendChild(page.busyEl);
    } else if (!on && page.busyEl) {
      page.body.removeChild(page.busyEl);
      page.busyEl = null;
    }
  };
  page.buildDocument = (newPathname) => {
    page.pathname = newPathname || page.pathname || pathname;
    page.registry = [];
    const docEl = page.makeEl("html");
    const body = page.makeEl("body");
    docEl.appendChild(body);
    const form = page.makeEl("form");
    body.appendChild(form);
    const textarea = page.makeEl("textarea");
    textarea.setAttribute("name", "message");
    if (page.corruptDraft) {
      Object.defineProperty(textarea, "value", {
        configurable: true,
        get() { return page._stored; },
        set(v) { page._stored = String(v).slice(0, 2); },
      });
    }
    textarea.value = "";
    form.appendChild(textarea);
    const btn = page.makeEl("button");
    btn.setAttribute("type", "submit");
    btn.onclick = () => {
      page.clicks += 1;
      page.seedMessage({
        messageId: "own-" + ++page._ownSeq,
        speaker: "owner",
        text: textarea.value || "",
        completeState: "complete",
      });
      textarea.value = "";
    };
    form.appendChild(btn);
    const mainEl = page.makeEl("main");
    body.appendChild(mainEl);
    page.documentElement = docEl;
    page.body = body;
    page.textarea = textarea;
    page.sendButton = btn;
    page.mainEl = mainEl;
    page.busyEl = null;
    page.sandbox = {
      console,
      Event: FakeEvent,
      document: {
        documentElement: docEl,
        querySelector(sel) {
          return page.registry.find((el) => matchSelector(el, sel)) || null;
        },
        querySelectorAll(sel) {
          return page.registry.filter((el) => matchSelector(el, sel));
        },
      },
      location: { origin: page.origin, pathname: page.pathname },
    };
    page.sandbox.globalThis = page.sandbox;
    page.ctx = vm.createContext(page.sandbox);
    page.url = page.origin + page.pathname;
  };
  // Navigation/replacement: brand-new document + JS world. The injected
  // adapter and its state are gone; page clicks counter survives as a
  // harness-side observation only.
  page.navigate = (newPathname) => {
    page.buildDocument(newPathname);
  };
  page.buildDocument(pathname);
  return page;
}

// ------------------------------------------------------- chrome.* environment
function makeEnv() {
  return {
    tabs: new Map(),
    storageBacking: {},
    activeTabId: null,
    denyInjection: false,
    injections: 0,
    holdCompose: false,
    composeGate: null,
    holdComposeEntered: null,
    holdProbe: false,
    probeGate: null,
    holdProbeEntered: null,
    dropNextComposeAck: false,
    afterCompose: null,
  };
}

async function executeScript(env, spec) {
  const page = env.tabs.get(spec.target && spec.target.tabId);
  if (!page) throw new Error("tab_gone");
  if (env.denyInjection) throw new Error("injection_denied");
  if (spec.files) {
    env.injections += 1;
    for (const file of spec.files) {
      const source = fs.readFileSync(path.join(ROOT, file), "utf8");
      vm.runInContext(source, page.ctx, { filename: file });
    }
    return [{}];
  }
  const src = spec.func.toString();
  const isCompose = src.includes("composeAndSend");
  const isProbeCall = src.includes("__elariaAdapter.probe()");
  if (isCompose && env.holdCompose) {
    if (env.holdComposeEntered) env.holdComposeEntered();
    await env.composeGate;
  }
  if (isProbeCall && env.holdProbe) {
    if (env.holdProbeEntered) env.holdProbeEntered();
    await env.probeGate;
  }
  const argsJson = JSON.stringify(spec.args || []);
  const result = vm.runInContext(`(${src})(...${argsJson})`, page.ctx);
  if (isCompose) {
    if (env.afterCompose) {
      const hook = env.afterCompose;
      env.afterCompose = null;
      hook();
    }
    if (env.dropNextComposeAck) {
      env.dropNextComposeAck = false;
      throw new Error("injection result lost (simulated)");
    }
  }
  return [{ result: result === undefined ? null : JSON.parse(JSON.stringify(result)) }];
}

class FakeNativePort {
  constructor() {
    this.name = "com.elaria.arena_link";
    this.sent = [];
    this._messageListeners = [];
    this._disconnectListeners = [];
    this.onMessage = { addListener: (fn) => this._messageListeners.push(fn) };
    this.onDisconnect = { addListener: (fn) => this._disconnectListeners.push(fn) };
  }
  postMessage(msg) {
    this.sent.push(JSON.parse(JSON.stringify(msg)));
    if (this._bridgeSend) this._bridgeSend(msg);
  }
  disconnectFromHost() {
    for (const fn of this._disconnectListeners) fn(this);
  }
  receiveFromHost(msg) {
    const copy = JSON.parse(JSON.stringify(msg));
    for (const fn of this._messageListeners) fn(copy);
  }
}

let bridgeAttach = null; // set in bridge mode

function makeChromeStub(env) {
  const stub = {
    _messageListeners: [],
    _nativePorts: [],
    storage: {
      session: {
        async get(key) {
          const v = env.storageBacking[key];
          return { [key]: v === undefined ? undefined : JSON.parse(JSON.stringify(v)) };
        },
        async set(obj) {
          for (const [k, v] of Object.entries(obj)) {
            env.storageBacking[k] = JSON.parse(JSON.stringify(v));
          }
        },
      },
    },
    scripting: {
      executeScript: (spec) => executeScript(env, spec),
    },
    tabs: {
      async query() {
        const page = env.tabs.get(env.activeTabId);
        return page ? [{ id: env.activeTabId, url: page.url }] : [];
      },
      async get(id) {
        const page = env.tabs.get(id);
        if (!page) throw new Error("tab_gone");
        return { id, url: page.url };
      },
    },
    runtime: {
      onMessage: {
        addListener(fn) { stub._messageListeners.push(fn); },
      },
      connectNative() {
        const port = new FakeNativePort();
        stub._nativePorts.push(port);
        if (bridgeAttach) bridgeAttach(port);
        return port;
      },
    },
  };
  return stub;
}

function makeWorker(chromeStub) {
  const sandbox = {
    console,
    chrome: chromeStub,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    URL,
  };
  sandbox.globalThis = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(SW_SOURCE, ctx, { filename: "service_worker.js" });
  return ctx;
}

function runtimeMessage(stub, msg) {
  return new Promise((resolve) => {
    const listener = stub._messageListeners[0];
    listener(msg, {}, resolve);
  });
}

async function hostRequest(port, msg) {
  port.receiveFromHost(msg);
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline) {
    const reply = port.sent.find((r) => r.id === msg.id);
    if (reply) return reply;
    await new Promise((r) => setImmediate(r));
  }
  throw new Error("no native port reply for id " + msg.id);
}

function waitFor(predicate, timeoutMs, label) {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const tick = () => {
      let value;
      try { value = predicate(); } catch (err) { reject(err); return; }
      if (value) { resolve(value); return; }
      if (Date.now() - started > timeoutMs) {
        reject(new Error("timeout waiting for " + label));
        return;
      }
      setTimeout(tick, 10);
    };
    tick();
  });
}

function makeWorld() {
  const env = makeEnv();
  const world = { env };
  world.addPage = (tabId, opts) => {
    const page = makePage(tabId, opts);
    env.tabs.set(tabId, page);
    if (env.activeTabId === null) env.activeTabId = tabId;
    return page;
  };
  world.startWorker = () => {
    world.stub = makeChromeStub(env);
    world.workerCtx = makeWorker(world.stub);
  };
  world.startWorker();
  world.runtimeMessage = (msg) => runtimeMessage(world.stub, msg);
  world.currentPort = () => world.stub._nativePorts[world.stub._nativePorts.length - 1];
  world.hostRequest = (msg) => hostRequest(world.currentPort(), msg);
  world.designate = async (sessionId = "s1") => {
    const res = await world.runtimeMessage({ type: "designate", sessionId, ttlSeconds: 3600 });
    return res;
  };
  return world;
}

function armGate(env, kind) {
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  let enteredResolve;
  const entered = new Promise((resolve) => { enteredResolve = resolve; });
  if (kind === "compose") {
    env.holdCompose = true;
    env.composeGate = gate;
    env.holdComposeEntered = enteredResolve;
  } else {
    env.holdProbe = true;
    env.probeGate = gate;
    env.holdProbeEntered = enteredResolve;
  }
  return {
    entered,
    release: () => {
      if (kind === "compose") { env.holdCompose = false; env.composeGate = null; }
      else { env.holdProbe = false; env.probeGate = null; }
      release();
    },
  };
}

// ---------------------------------------------------------------- scenarios
const results = [];
let failures = 0;

function assert(cond, message) {
  if (!cond) throw new Error(message || "assertion failed");
}

async function check(name, fn) {
  try {
    await fn();
    results.push("PASS " + name);
  } catch (err) {
    failures += 1;
    results.push("FAIL " + name + ": " + (err && err.stack ? err.stack : err));
  }
}

async function runScenarios() {
  await check("adapter loads on demand via files injection (no preload)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    assert(page.sandbox.__elariaAdapter === undefined, "adapter must start unloaded");
    const res = await w.designate("s1");
    assert(res.ok === true, "designate failed: " + JSON.stringify(res));
    assert(w.env.injections >= 1, "worker never injected content_adapter.js");
    assert(page.sandbox.__elariaAdapter, "adapter missing after designate");
  });

  await check("probe through real native port listener", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.seedMessage({ messageId: "m1", speaker: "assistant", text: "hi" });
    await w.designate("s1");
    const reply = await w.hostRequest({ id: 1, op: "probe", tabId: 101 });
    assert(reply.ok === true, JSON.stringify(reply));
    assert(reply.result.origin === "https://arena.ai");
    assert(reply.result.pageStreaming === false);
    assert(reply.result.composerPresent === true);
  });

  await check("read rows: verified role/completion/identity vocabulary", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.seedMessage({ messageId: "m1", speaker: "assistant", text: "earlier reply" });
    page.seedMessage({ messageId: "m2", speaker: "owner", text: "owner note" });
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const reply = await w.hostRequest({ id: 2, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert(reply.ok === true, JSON.stringify(reply));
    const rows = reply.result;
    assert(rows.length === 2, "expected 2 rows, got " + rows.length);
    assert(rows[0].role === "assistant" && rows[0].roleVerified === true, JSON.stringify(rows[0]));
    assert(rows[0].identityStable === true && rows[0].messageId === "m1");
    assert(rows[0].complete === true && rows[0].completionState === "complete");
    assert(rows[1].role === "own" && rows[1].roleVerified === true);
    assert(rows[0].nodeId < rows[1].nodeId, "cursor ids must increase in DOM order");
  });

  await check("manager completion repro: busy page + unmarked node is NOT complete", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.seedMessage({ messageId: "u1", speaker: "assistant", text: "no marker", completeState: "unknown" });
    page.seedMessage({ messageId: "c1", speaker: "assistant", text: "marked", completeState: "complete" });
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    page.setBusy(true); // global aria-busy, as in the manager repro
    let reply = await w.hostRequest({ id: 3, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert(reply.ok === true, JSON.stringify(reply));
    const byId = Object.fromEntries(reply.result.map((r) => [r.messageId, r]));
    assert(byId.u1.complete === false, "unmarked node under busy page must not be complete");
    assert(byId.u1.completionState === "unknown", "expected unknown, got " + byId.u1.completionState);
    assert(byId.c1.complete === false, "marked node under busy page must be downgraded");
    assert(byId.c1.completionState === "streaming");
    page.setBusy(false);
    reply = await w.hostRequest({ id: 4, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    const byId2 = Object.fromEntries(reply.result.map((r) => [r.messageId, r]));
    assert(byId2.c1.complete === true, "marked node, idle page: complete expected");
    assert(byId2.u1.complete === false, "unmarked node stays unknown-complete-false");
  });

  await check("missing stable id / role evidence stays unverified", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.seedMessage({ speaker: "assistant", text: "no stable id" });
    page.seedMessage({ messageId: "x1", text: "no role marker" });
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const reply = await w.hostRequest({ id: 5, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert(reply.ok === true);
    const [a, b] = reply.result;
    assert(a.identityStable === false && a.messageId === null, JSON.stringify(a));
    assert(Number.isInteger(a.nodeId) && a.nodeId >= 1, "cursor id still numeric");
    assert(b.role === null && b.roleVerified === false, JSON.stringify(b));
  });

  await check("send happy path clicks once; duplicate attempt refused in page", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const s = await w.hostRequest({ id: 6, op: "send", bindingId, text: "hello 🚀", attemptId: "att-1" });
    assert(s.ok === true && s.result.clicked === true, JSON.stringify(s));
    assert(page.clicks === 1, "expected 1 click, got " + page.clicks);
    const dup = await w.hostRequest({ id: 7, op: "send", bindingId, text: "hello 🚀", attemptId: "att-1" });
    assert(dup.ok === true && dup.result.clicked === false, JSON.stringify(dup));
    assert(dup.result.reason === "duplicate_attempt_in_page");
    assert(page.clicks === 1);
  });

  await check("popup stop blocks later sends; status STOPPED", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const stop = await w.runtimeMessage({ type: "stop", sessionId: "s1" });
    assert(stop.ok === true);
    const s = await w.hostRequest({ id: 8, op: "send", bindingId, text: "blocked", attemptId: "att-2" });
    assert(s.ok === false && s.error === "owner_stop", JSON.stringify(s));
    assert(page.clicks === 0);
    const st = await w.hostRequest({ id: 9, op: "status", sessionId: "s1" });
    assert(st.result.state === "STOPPED");
  });

  await check("STOP/SEND RACE regression: stop during compose dispatch => zero clicks", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const gate = armGate(w.env, "compose");
    const sendPromise = w.hostRequest({ id: 10, op: "send", bindingId, text: "racy", attemptId: "race-1" });
    sendPromise.catch(() => {}); // awaited below; silence unhandled-rejection noise
    await gate.entered; // compose call is issued to the page but held
    const stop = await w.runtimeMessage({ type: "stop", sessionId: "s1" });
    assert(stop.ok === true);
    gate.release();
    const reply = await sendPromise;
    assert(page.clicks === 0, "click happened after STOP was processed: " + page.clicks);
    const clicked = reply.ok === true && reply.result && reply.result.clicked === true;
    assert(!clicked, "send must not report clicked after stop: " + JSON.stringify(reply));
  });

  await check("stop after click is surfaced as stoppedDuringFlight (never hidden)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    w.env.afterCompose = () => {
      // Stop is processed after the page executed composeAndSend but
      // before the worker evaluates the outcome.
      w.runtimeMessage({ type: "stop", sessionId: "s1" });
    };
    const reply = await w.hostRequest({ id: 11, op: "send", bindingId, text: "in flight", attemptId: "flight-1" });
    assert(page.clicks === 1, "the in-flight click already happened honestly");
    assert(reply.ok === true && reply.result.clicked === true, JSON.stringify(reply));
    assert(reply.result.stoppedDuringFlight === true, "stoppedDuringFlight flag missing: " + JSON.stringify(reply));
  });

  await check("navigation/replaced page fails closed (stale_page / identity)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    // Same conversation path, brand-new document/world: page instance gone.
    page.navigate("/chat/fake-conv-1");
    const read = await w.hostRequest({ id: 12, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert(read.ok === false && read.error === "stale_page", JSON.stringify(read));
    const send = await w.hostRequest({ id: 13, op: "send", bindingId, text: "x", attemptId: "nav-1" });
    assert(page.clicks === 0, "no click may happen on a replaced page");
    const clicked = send.ok === true && send.result && send.result.clicked === true;
    assert(!clicked, JSON.stringify(send));
  });

  await check("injection denied fails closed with typed error", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    w.env.denyInjection = true;
    const res = await w.designate("s1");
    assert(res.ok === false, "designate must fail when injection is denied");
    assert(/adapter_unavailable/.test(res.error || ""), "expected adapter_unavailable, got " + res.error);
    assert(page.clicks === 0);
  });

  await check("native port disconnect triggers reconnect with backoff", async () => {
    const w = makeWorld();
    w.addPage(101);
    const before = w.stub._nativePorts.length;
    assert(before >= 1);
    w.currentPort().disconnectFromHost();
    await waitFor(() => w.stub._nativePorts.length > before, 4000, "native reconnect");
    const probe = await w.hostRequest({ id: 14, op: "probe", tabId: 101 });
    assert(probe.ok === true, "requests must work on the reconnected port: " + JSON.stringify(probe));
  });

  await check("popup designate/stop emit events to the native host", async () => {
    const w = makeWorld();
    w.addPage(101);
    await w.designate("s1");
    const port = w.currentPort();
    await waitFor(
      () => port.sent.some((m) => m.event === "binding_registered"),
      2000,
      "binding_registered event"
    );
    await w.runtimeMessage({ type: "stop", sessionId: "s1" });
    await waitFor(
      () => port.sent.some((m) => m.event === "session_stopped"),
      2000,
      "session_stopped event"
    );
  });

  await check("worker restart: storage bindings survive, ops validate again", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.seedMessage({ messageId: "m1", speaker: "assistant", text: "before restart" });
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    w.startWorker(); // fresh worker globals; same env/storage/scripting
    const st = await w.hostRequest({ id: 15, op: "status", sessionId: "s1" });
    assert(st.result.state === "ARMED", JSON.stringify(st));
    const read = await w.hostRequest({ id: 16, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert(read.ok === true && read.result.length === 1, JSON.stringify(read));
  });

  await check("lost compose ack reports uncertain after an honest click", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    w.env.dropNextComposeAck = true;
    const s = await w.hostRequest({ id: 17, op: "send", bindingId, text: "ack lost", attemptId: "ack-1" });
    assert(s.ok === false && s.error === "ack_lost" && s.uncertain === true, JSON.stringify(s));
    assert(page.clicks === 1, "click did happen before the ack was lost");
  });

  await check("busy page refuses send at the adapter (streaming)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    page.setBusy(true);
    const s = await w.hostRequest({ id: 18, op: "send", bindingId, text: "x", attemptId: "str-1" });
    assert(s.ok === true && s.result.clicked === false && s.result.reason === "streaming", JSON.stringify(s));
    assert(page.clicks === 0);
  });

  await check("pre-existing owner draft is never overwritten or submitted", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    page.textarea.value = "UNSENT OWNER DRAFT";
    const s = await w.hostRequest({ id: 19, op: "send", bindingId, text: "AUTOMATED RELAY", attemptId: "dr-1" });
    assert(s.ok === true && s.result.clicked === false, JSON.stringify(s));
    assert(s.result.reason === "composer_not_empty", JSON.stringify(s));
    assert(!JSON.stringify(s).includes("UNSENT"), "draft content leaked into reply: " + JSON.stringify(s));
    assert(page.clicks === 0, "owner draft must never be submitted, clicks=" + page.clicks);
    assert(page.textarea.value === "UNSENT OWNER DRAFT", "owner draft overwritten: " + JSON.stringify(page.textarea.value));
    // Refusal is value-based, not sticky: once the owner clears the
    // draft, a fresh attempt clicks exactly once.
    page.textarea.value = "";
    const s2 = await w.hostRequest({ id: 20, op: "send", bindingId, text: "AUTOMATED RELAY", attemptId: "dr-2" });
    assert(s2.ok === true && s2.result.clicked === true, JSON.stringify(s2));
    assert(page.clicks === 1);
  });

  await check("whitespace-only owner draft also blocks the send", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    page.textarea.value = "  \n\t ";
    const s = await w.hostRequest({ id: 21, op: "send", bindingId, text: "AUTOMATED RELAY", attemptId: "dr-3" });
    assert(s.ok === true && s.result.clicked === false && s.result.reason === "composer_not_empty", JSON.stringify(s));
    assert(page.clicks === 0);
    assert(page.textarea.value === "  \n\t ", "whitespace draft must be preserved verbatim");
  });

  await check("owner edits during held compose dispatch are caught in-page", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const gate = armGate(w.env, "compose");
    const sendPromise = w.hostRequest({ id: 22, op: "send", bindingId, text: "AUTOMATED RELAY", attemptId: "dr-4" });
    sendPromise.catch(() => {});
    await gate.entered; // compose issued to the page but held (async stage)
    page.textarea.value = "typed while dispatch was held";
    gate.release();
    const s = await sendPromise;
    assert(s.ok === true && s.result.clicked === false && s.result.reason === "composer_not_empty", JSON.stringify(s));
    assert(page.clicks === 0);
    assert(page.textarea.value === "typed while dispatch was held", "mid-flight owner edit overwritten");
  });

  await check("draft mismatch after write refuses the click (no submit)", async () => {
    const w = makeWorld();
    const page = w.addPage(101, { corruptDraft: true });
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const s = await w.hostRequest({ id: 23, op: "send", bindingId, text: "AUTOMATED RELAY", attemptId: "dr-5" });
    assert(s.ok === true && s.result.clicked === false && s.result.reason === "draft_mismatch", JSON.stringify(s));
    assert(page.clicks === 0, "unverified draft must never be clicked");
  });

  await check("survey is read-only and content-free (draft preserved, zero clicks)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.seedMessage({ messageId: "m-secret-1", speaker: "assistant", text: "SECRET MESSAGE BODY" });
    page.seedMessage({ messageId: "m2", speaker: "owner", text: "owner words here" });
    page.textarea.value = "UNSENT OWNER DRAFT";
    const res = await w.runtimeMessage({ type: "survey" });
    assert(res.ok === true, "survey failed: " + JSON.stringify(res));
    const report = res.result.survey;
    const blob = JSON.stringify(report);
    assert(!blob.includes("SECRET MESSAGE"), "message text leaked into survey");
    assert(!blob.includes("owner words"), "message text leaked into survey");
    assert(!blob.includes("UNSENT OWNER DRAFT"), "draft content leaked into survey");
    assert(!blob.includes("m-secret-1"), "raw stable id leaked into survey");
    assert(!blob.includes("fake-conv-1"), "raw conversation key leaked into survey");
    assert(page.textarea.value === "UNSENT OWNER DRAFT", "survey modified the draft");
    assert(page.clicks === 0, "survey clicked something");
    assert(report.surveyVersion === 1 && report.adapterVersion === "3", JSON.stringify(report));
    assert(report.messages.nodeCount === 2, "expected 2 message nodes: " + blob);
    assert(report.composers.length >= 1 && report.composers[0].kind === "textarea", blob);
    assert(report.composers[0].valueLength === "UNSENT OWNER DRAFT".length, blob);
    assert(report.sendButtons.length >= 1, blob);
    assert(report.conversation.primaryKeyPresent === true, blob);
    assert(/^[0-9a-f]{8}$/.test(report.conversation.primaryKeyFingerprint), blob);
    assert(report.href.pathTemplate === "/chat/<conversationKey>", report.href.pathTemplate);
    assert(report.login.passwordInputCount === 0, blob);
  });

  await check("survey reports busy markers; probe reports composer shape (background-safe)", async () => {
    const w = makeWorld();
    const page101 = w.addPage(101);
    const page102 = w.addPage(102, { pathname: "/chat/fake-conv-2" });
    page101.seedMessage({ messageId: "b1", speaker: "assistant", text: "busy reply", completeState: "streaming" });
    page101.setBusy(true);
    // Owner popup surveys the ACTIVE tab only (102 here)...
    w.env.activeTabId = 102;
    const res = await w.runtimeMessage({ type: "survey" });
    assert(res.ok === true && res.result.survey.href.pathTemplate === "/chat/<conversationKey>", JSON.stringify(res));
    // ...while the daemon probe path still reaches the BACKGROUND tab
    // 101 (pilot phase B uses probe/read, never popup survey, remotely).
    const probe = await w.hostRequest({ id: 31, op: "probe", tabId: 101 });
    assert(probe.ok === true, JSON.stringify(probe));
    assert(probe.result.composerKind === "textarea", JSON.stringify(probe.result));
    assert(probe.result.composerEmpty === true, JSON.stringify(probe.result));
    assert(probe.result.pageStreaming === true, JSON.stringify(probe.result));
    assert(probe.result.messageNodeCount === 1, JSON.stringify(probe.result));
    assert(page101.clicks === 0 && page102.clicks === 0);
    void page102;
  });

  await check("navigation is visible in survey identity (new page instance + fingerprint)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const before = (await w.runtimeMessage({ type: "survey" })).result.survey;
    page.navigate("/chat/other-conv");
    const after = (await w.runtimeMessage({ type: "survey" })).result.survey;
    assert(before.pageInstanceId !== after.pageInstanceId, "page instance must change on navigation");
    assert(
      before.conversation.primaryKeyFingerprint !== after.conversation.primaryKeyFingerprint,
      "conversation fingerprint must change with the conversation"
    );
    assert(before.href.pathTemplate === "/chat/<conversationKey>", before.href.pathTemplate);
    assert(after.href.pathTemplate === "/chat/<conversationKey>", after.href.pathTemplate);
  });

  await check("probe reports non-empty composer without exposing draft content", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.textarea.value = "  \n draft with leading space";
    const probe = await w.hostRequest({ id: 32, op: "probe", tabId: 101 });
    assert(probe.ok === true, JSON.stringify(probe));
    assert(probe.result.composerEmpty === false, JSON.stringify(probe.result));
    assert(probe.result.composerKind === "textarea", JSON.stringify(probe.result));
    assert(!JSON.stringify(probe.result).includes("draft with leading"), "draft leaked via probe");
    assert(page.textarea.value === "  \n draft with leading space", "probe touched the draft");
  });

  await check("survey hostile canaries never cross (button title, slug attr, path, query)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    page.sendButton.innerText = "PRIVATE CONVERSATION TITLE";
    page.seedMessage({ messageId: "c1", speaker: "private-conversation-title", text: "body text" });
    page.sandbox.location.search = "?privatequery=secret&x=1";
    let res = await w.runtimeMessage({ type: "survey" });
    assert(res.ok === true, JSON.stringify(res));
    let blob = JSON.stringify(res.result.survey);
    assert(!blob.includes("PRIVATE CONVERSATION TITLE"), "button label leaked: " + blob);
    assert(!blob.includes("private-conversation-title"), "slug attr value leaked: " + blob);
    assert(!blob.includes("privatequery"), "query name leaked: " + blob);
    assert(!blob.includes("body text"), "message text leaked: " + blob);
    assert(res.result.survey.href.searchParamCount === 2, blob);
    const btn = res.result.survey.sendButtons.find((b) => b.textLength === 26);
    assert(btn && /^[0-9a-f]{8}$/.test(btn.textFingerprint), "button must be length+fingerprint only: " + blob);
    assert(!("textVerbatim" in res.result.survey.sendButtons[0]), "textVerbatim must not exist");
    // Worker audit storage is metadata-only too.
    assert(!JSON.stringify(w.env.storageBacking).includes("PRIVATE CONVERSATION"), "audit/storage leaked canary");
    // Private path segments collapse; only allowlisted route words survive.
    page.navigate("/PRIVATETITLESEGMENT/chat/fake-conv-1");
    res = await w.runtimeMessage({ type: "survey" });
    blob = JSON.stringify(res.result.survey);
    assert(!blob.includes("PRIVATETITLESEGMENT"), "path segment leaked: " + blob);
    assert(res.result.survey.href.pathTemplate === "/<segment>/chat/<conversationKey>", res.result.survey.href.pathTemplate);
  });

  await check("long astral draft reads back full and untruncated (UTF-16 units)", async () => {
    const w = makeWorld();
    const page = w.addPage(101);
    const d = await w.designate("s1");
    const bindingId = d.result.binding.bindingId;
    const text = "🚀".repeat(11000); // 22000 UTF-16 units > old 20000 cap
    const s = await w.hostRequest({ id: 41, op: "send", bindingId, text, attemptId: "long-astral" });
    assert(s.ok === true && s.result.clicked === true, JSON.stringify(s));
    assert(page.clicks === 1);
    const read = await w.hostRequest({ id: 42, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert(read.ok === true, JSON.stringify(read));
    const row = read.result.find((r) => r.role === "own");
    assert(row, "own row missing: " + JSON.stringify(read.result.map((r) => r.role)));
    assert(row.text.length === 22000, "readback truncated at " + row.text.length + " units");
    assert(row.truncated === false, "full readback must not be marked truncated");
    assert(row.text === text, "readback text must be exact");
  });

  for (const line of results) console.log(line);
  console.log(failures === 0 ? "ALL PASS" : failures + " FAILURE(S)");
  process.exit(failures === 0 ? 0 : 1);
}

// ---------------------------------------------------------------- bridge mode
function encodeFrame(message) {
  const payload = Buffer.from(JSON.stringify(message), "utf8");
  const header = Buffer.alloc(4);
  header.writeUInt32LE(payload.length, 0);
  return Buffer.concat([header, payload]);
}

function startBridge() {
  const bridgeSockPath = process.env.ELARIA_BRIDGE_SOCK;
  const controlSockPath = process.env.ELARIA_HARNESS_CONTROL_SOCK;
  if (!bridgeSockPath || !controlSockPath) {
    console.error("bridge mode requires ELARIA_BRIDGE_SOCK and ELARIA_HARNESS_CONTROL_SOCK");
    process.exit(2);
  }
  // bridgeAttach MUST be installed before the worker loads: the service
  // worker calls connectNative() at top level during load.
  bridgeAttach = (port) => {
    console.error("harness bridge attach");
    const socket = net.connect(bridgeSockPath);
    socket.on("connect", () => console.error("harness bridge connected"));
    let buffer = Buffer.alloc(0);
    port._bridgeSend = (msg) => {
      if (!socket.destroyed) socket.write(encodeFrame(msg));
    };
    socket.on("data", (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      while (buffer.length >= 4) {
        const len = buffer.readUInt32LE(0);
        if (buffer.length < 4 + len) break;
        const payload = buffer.subarray(4, 4 + len);
        buffer = buffer.subarray(4 + len);
        try {
          port.receiveFromHost(JSON.parse(payload.toString("utf8")));
        } catch (err) {
          console.error("bridge decode error", err);
        }
      }
    });
    const onGone = () => {
      console.error("harness bridge socket gone");
      port._bridgeSend = null;
      port.disconnectFromHost();
    };
    socket.on("close", onGone);
    socket.on("error", onGone);
  };

  const world = makeWorld();
  const page101 = world.addPage(101, { pathname: "/chat/fake-conv-1" });
  const page102 = world.addPage(102, { pathname: "/chat/fake-conv-2" });
  world.env.activeTabId = 101;
  const pages = { 101: page101, 102: page102 };
  let probeGate = null;
  let composeGate = null;
  let composeEnteredCount = 0;
  world.env.holdComposeEntered = () => {
    composeEnteredCount += 1;
  };

  async function handleControl(cmd) {
    switch (cmd.cmd) {
      case "snapshot":
        return {
          clicks: { 101: page101.clicks, 102: page102.clicks },
          composerValue: { 101: page101.textarea.value, 102: page102.textarea.value },
          composeEntered: composeEnteredCount,
          nativePorts: world.stub._nativePorts.length,
          injections: world.env.injections,
          adapterLoaded: {
            101: Boolean(page101.sandbox.__elariaAdapter),
            102: Boolean(page102.sandbox.__elariaAdapter),
          },
        };
      case "designate":
        return world.runtimeMessage({
          type: "designate",
          sessionId: cmd.sessionId || "s1",
          ttlSeconds: cmd.ttlSeconds || 3600,
        });
      case "stop":
        return world.runtimeMessage({ type: "stop", sessionId: cmd.sessionId || "s1" });
      case "status":
        return world.runtimeMessage({ type: "status", sessionId: cmd.sessionId || "s1" });
      case "hostStatus": {
        const reply = await world.hostRequest({ id: cmd.id || 9901, op: "status", sessionId: cmd.sessionId || "s1" });
        return reply;
      }
      case "setActive":
        world.env.activeTabId = cmd.tabId;
        return { ok: true };
      case "seed":
        pages[cmd.tabId].seedMessage({
          messageId: cmd.messageId ?? null,
          speaker: cmd.speaker ?? null,
          text: cmd.text || "",
          completeState: cmd.completeState || "complete",
          truncated: Boolean(cmd.truncated),
        });
        return { ok: true };
      case "setBusy":
        pages[cmd.tabId].setBusy(Boolean(cmd.busy));
        return { ok: true };
      case "navigate":
        pages[cmd.tabId].navigate(cmd.pathname || "/chat/moved");
        return { ok: true };
      case "holdProbe":
        if (cmd.hold) {
          probeGate = armGate(world.env, "probe");
          return { ok: true, armed: true };
        }
        if (probeGate) { probeGate.release(); probeGate = null; }
        return { ok: true, released: true };
      case "holdCompose":
        if (cmd.hold) {
          composeGate = armGate(world.env, "compose");
          // armGate installs its own entered-hook; chain ours so the
          // snapshot counter still advances.
          const prevEntered = world.env.holdComposeEntered;
          world.env.holdComposeEntered = () => {
            composeEnteredCount += 1;
            if (prevEntered) prevEntered();
          };
          return { ok: true, armed: true };
        }
        if (composeGate) { composeGate.release(); composeGate = null; }
        return { ok: true, released: true };
      case "setDraft":
        pages[cmd.tabId].textarea.value = cmd.text || "";
        return { ok: true };
      case "armStopAfterCompose":
        // One-shot: process STOP synchronously after the page executed
        // composeAndSend but before the worker evaluates the outcome
        // (mirrors the in-process "stop after click" scenario).
        world.env.afterCompose = () => {
          world.runtimeMessage({
            type: "stop",
            sessionId: cmd.sessionId || "s3",
          });
        };
        return { ok: true, armed: true };
      case "denyInjection":
        world.env.denyInjection = Boolean(cmd.deny);
        return { ok: true };
      case "shutdown":
        return { ok: true, shutdown: true };
      default:
        return { ok: false, error: "unsupported_control_cmd" };
    }
  }

  const server = net.createServer((conn) => {
    let buffer = "";
    conn.on("data", async (chunk) => {
      buffer += chunk.toString("utf8");
      let idx;
      while ((idx = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 1);
        if (!line.trim()) continue;
        let reply;
        let shutdown = false;
        try {
          const cmd = JSON.parse(line);
          reply = await handleControl(cmd);
          shutdown = Boolean(reply && reply.shutdown);
        } catch (err) {
          reply = { ok: false, error: String((err && err.message) || err) };
        }
        conn.write(JSON.stringify(reply) + "\n");
        if (shutdown) {
          setTimeout(() => process.exit(0), 10);
        }
      }
    });
    conn.on("error", () => {});
  });
  try { fs.unlinkSync(controlSockPath); } catch (err) { /* fresh path expected */ }
  server.listen(controlSockPath, () => {
    console.error("harness bridge control listening on " + controlSockPath);
  });
  process.on("unhandledRejection", (err) => {
    console.error("harness unhandledRejection", err);
  });
}

if (BRIDGE_MODE) {
  startBridge();
} else {
  runScenarios().catch((err) => {
    console.log("FAIL harness crashed: " + (err && err.stack ? err.stack : err));
    process.exit(1);
  });
}
