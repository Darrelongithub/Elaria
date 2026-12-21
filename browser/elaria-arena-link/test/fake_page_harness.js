// Local-only Node harness for the Elaria Arena Link prototype.
//
// Runs content_adapter.js against a hand-rolled fake DOM and
// service_worker.js against chrome.* stubs. This proves the prototype's
// own logic behaves on fake pages. It proves NOTHING about the real
// Arena site, real Chrome, or real selectors (all UNVERIFIED).
//
// Usage: node test/fake_page_harness.js   (exit 0 = all checks pass)

"use strict";
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..");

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
    this._clicks = 0;
    this._events = [];
  }
  getAttribute(name) {
    return this.attrs.has(name) ? this.attrs.get(name) : null;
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
    register(child);
    return child;
  }
  dispatchEvent(evt) {
    this._events.push(evt);
    return true;
  }
  click() {
    this._clicks += 1;
    if (typeof this.onclick === "function") this.onclick();
  }
}

const registry = [];
function register(el) {
  if (!registry.includes(el)) registry.push(el);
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
    while (ancestor && !matchSimple(ancestor, parts[i])) {
      ancestor = ancestor.parent;
    }
    if (!ancestor) return false;
    ancestor = ancestor.parent;
  }
  return true;
}

const documentElement = new FakeEl("html");
register(documentElement);
const body = new FakeEl("body");
documentElement.appendChild(body);
const form = new FakeEl("form");
body.appendChild(form);
const textarea = new FakeEl("textarea");
textarea.setAttribute("name", "message");
textarea.value = ""; // real textareas always expose a string value
form.appendChild(textarea);
const sendButton = new FakeEl("button");
sendButton.setAttribute("type", "submit");
form.appendChild(sendButton);
const main = new FakeEl("main");
body.appendChild(main);

globalThis.document = {
  documentElement,
  querySelector(sel) {
    return registry.find((el) => matchSelector(el, sel)) || null;
  },
  querySelectorAll(sel) {
    return registry.filter((el) => matchSelector(el, sel));
  },
};
globalThis.location = {
  origin: "https://arena.ai",
  pathname: "/chat/fake-conv-1",
};
globalThis.Event = class Event {
  constructor(type, opts) {
    this.type = type;
    this.bubbles = Boolean(opts && opts.bubbles);
  }
};

let msgSeq = 0;
function seedMessage({ messageId, nodeId, speaker, text, complete = true }) {
  const el = new FakeEl("div");
  el.setAttribute("data-message-id", messageId);
  el.setAttribute("data-message-node-id", String(nodeId));
  el.setAttribute("data-speaker", speaker);
  if (!complete) el.setAttribute("data-complete", "false");
  el.innerText = text;
  el.textContent = text;
  main.appendChild(el);
  return el;
}

sendButton.onclick = () => {
  msgSeq += 1;
  const el = seedMessage({
    messageId: "own-" + msgSeq,
    nodeId: 100 + msgSeq,
    speaker: "owner",
    text: textarea.value || "",
  });
  textarea.value = "";
  return el;
};

seedMessage({ messageId: "m1", nodeId: 1, speaker: "assistant", text: "earlier reply", complete: true });
seedMessage({ messageId: "m2", nodeId: 2, speaker: "owner", text: "owner note", complete: true });
seedMessage({ messageId: "m3", nodeId: 3, speaker: "assistant", text: "partial…", complete: false });

// ------------------------------------------------------------ load adapter
vm.runInThisContext(
  fs.readFileSync(path.join(ROOT, "content_adapter.js"), "utf8"),
  { filename: "content_adapter.js" }
);
const adapter = globalThis.__elariaAdapter;
assert.ok(adapter, "adapter global missing");

const results = [];
function check(name, fn) {
  try {
    fn();
    results.push("PASS " + name);
  } catch (err) {
    results.push("FAIL " + name + ": " + (err && err.stack ? err.stack : err));
  }
}

let probe1;
check("probe identity + surfaces", () => {
  probe1 = adapter.probe();
  assert.strictEqual(probe1.origin, "https://arena.ai");
  assert.strictEqual(probe1.conversationKey, "fake-conv-1");
  assert.strictEqual(probe1.composerPresent, true);
  assert.strictEqual(probe1.sendPresent, true);
  assert.strictEqual(probe1.loginWall, false);
  assert.ok(probe1.pageInstanceId, "page instance present");
  assert.strictEqual(adapter.probe().pageInstanceId, probe1.pageInstanceId);
});

check("readMessages roles/completion/metadata", () => {
  const rows = adapter.readMessages(0, 50);
  assert.strictEqual(rows.length, 3);
  assert.strictEqual(rows[0].speaker, "assistant");
  assert.strictEqual(rows[0].complete, true);
  assert.strictEqual(rows[0].metadataVerified, true);
  assert.strictEqual(rows[1].speaker, "owner");
  assert.strictEqual(rows[2].complete, false);
  const after = adapter.readMessages(2, 50);
  assert.strictEqual(after.length, 1);
  assert.strictEqual(after[0].messageId, "m3");
});

check("composeAndSend happy path clicks once", () => {
  const before = sendButton._clicks;
  const out = adapter.composeAndSend(
    "hello 🚀\nline 2",
    "att-1",
    probe1.origin,
    probe1.conversationKey,
    probe1.pageInstanceId
  );
  assert.strictEqual(out.clicked, true);
  assert.strictEqual(sendButton._clicks, before + 1);
  assert.strictEqual(documentElement.getAttribute("data-elaria-attempt-att-1"), "1");
});

check("composeAndSend duplicate attempt refused in page", () => {
  const before = sendButton._clicks;
  const out = adapter.composeAndSend(
    "hello 🚀\nline 2",
    "att-1",
    probe1.origin,
    probe1.conversationKey,
    probe1.pageInstanceId
  );
  assert.strictEqual(out.clicked, false);
  assert.strictEqual(out.reason, "duplicate_attempt_in_page");
  assert.strictEqual(sendButton._clicks, before);
});

check("composeAndSend identity mismatch refuses", () => {
  const before = sendButton._clicks;
  const out = adapter.composeAndSend(
    "x",
    "att-2",
    "https://evil.example",
    probe1.conversationKey,
    probe1.pageInstanceId
  );
  assert.strictEqual(out.clicked, false);
  assert.strictEqual(out.reason, "identity_changed");
  assert.strictEqual(sendButton._clicks, before);
});

check("draft mismatch refuses before click", () => {
  let stored = "";
  Object.defineProperty(textarea, "value", {
    configurable: true,
    get() { return stored; },
    set(v) { stored = String(v).slice(0, 2); }, // corrupt on purpose
  });
  try {
    const before = sendButton._clicks;
    const out = adapter.composeAndSend(
      "longer than two chars",
      "att-3",
      probe1.origin,
      probe1.conversationKey,
      probe1.pageInstanceId
    );
    assert.strictEqual(out.clicked, false);
    assert.strictEqual(out.reason, "draft_mismatch");
    assert.strictEqual(sendButton._clicks, before);
  } finally {
    delete textarea.value;
    textarea.value = "";
  }
});

check("login wall detected and refuses", () => {
  const input = new FakeEl("input");
  input.setAttribute("type", "password");
  body.appendChild(input);
  try {
    assert.strictEqual(adapter.probe().loginWall, true);
    const out = adapter.composeAndSend(
      "x",
      "att-4",
      probe1.origin,
      probe1.conversationKey,
      probe1.pageInstanceId
    );
    assert.strictEqual(out.reason, "login_wall");
  } finally {
    body.children = body.children.filter((c) => c !== input);
    const i = registry.indexOf(input);
    if (i >= 0) registry.splice(i, 1);
  }
});

check("streaming refuses send", () => {
  const busy = new FakeEl("div");
  busy.setAttribute("aria-busy", "true");
  body.appendChild(busy);
  try {
    const out = adapter.composeAndSend(
      "x",
      "att-5",
      probe1.origin,
      probe1.conversationKey,
      probe1.pageInstanceId
    );
    assert.strictEqual(out.reason, "streaming");
  } finally {
    body.children = body.children.filter((c) => c !== busy);
    const i = registry.indexOf(busy);
    if (i >= 0) registry.splice(i, 1);
  }
});

// ------------------------------------------------------- chrome.* SW stubs
const sessionStore = {};
const chromeStub = {
  _dropNextAck: false,
  storage: {
    session: {
      async get(key) {
        const v = sessionStore[key];
        return { [key]: v === undefined ? undefined : JSON.parse(JSON.stringify(v)) };
      },
      async set(obj) {
        for (const [k, v] of Object.entries(obj)) {
          sessionStore[k] = JSON.parse(JSON.stringify(v));
        }
      },
    },
  },
  scripting: {
    async executeScript({ func, args }) {
      const result = func(...(args || []));
      if (chromeStub._dropNextAck) {
        chromeStub._dropNextAck = false;
        throw new Error("injection result lost (simulated)");
      }
      return [{ result }];
    },
  },
  tabs: {
    async query() {
      return [{ id: 7, url: "https://arena.ai/chat/fake-conv-1" }];
    },
    async get(id) {
      return { id, url: "https://arena.ai/chat/fake-conv-1" };
    },
  },
  runtime: {
    _messageListeners: [],
    _connectListeners: [],
    _nativePosts: [],
    onMessage: {
      addListener(fn) { chromeStub.runtime._messageListeners.push(fn); },
    },
    onConnect: {
      addListener(fn) { chromeStub.runtime._connectListeners.push(fn); },
    },
    connectNative() {
      return {
        postMessage(m) { chromeStub.runtime._nativePosts.push(m); },
        disconnect() {},
      };
    },
  },
};
globalThis.chrome = chromeStub;

vm.runInThisContext(fs.readFileSync(path.join(ROOT, "service_worker.js"), "utf8"), {
  filename: "service_worker.js",
});

function runtimeMessage(msg) {
  return new Promise((resolve) => {
    const listener = chromeStub.runtime._messageListeners[0];
    listener(msg, {}, resolve);
  });
}

function makePort() {
  const port = {
    name: "elaria-arena-link",
    replies: [],
    _fn: null,
    onMessage: {
      addListener(fn) { port._fn = fn; },
    },
    postMessage(m) { port.replies.push(m); },
    disconnect() {},
  };
  chromeStub.runtime._connectListeners[0](port);
  return port;
}

async function portCall(port, msg) {
  port._fn(msg);
  for (let i = 0; i < 50; i += 1) {
    const reply = port.replies.find((r) => r.id === msg.id);
    if (reply) return reply;
    await new Promise((r) => setImmediate(r));
  }
  throw new Error("no port reply for id " + msg.id);
}

(async () => {
  let failures = 0;
  for (const line of results) {
    console.log(line);
    if (line.startsWith("FAIL")) failures += 1;
  }
  const swChecks = [];
  const swCheck = (name, fn) => swChecks.push([name, fn]);

  let bindingId = null;
  swCheck("popup designate binds active tab", async () => {
    const res = await runtimeMessage({ type: "designate", sessionId: "s1", ttlSeconds: 3600 });
    assert.strictEqual(res.ok, true, JSON.stringify(res));
    bindingId = res.result.binding.bindingId;
    assert.strictEqual(res.result.binding.tabId, 7);
    assert.strictEqual(res.result.binding.conversationKey, "fake-conv-1");
    assert.ok(res.result.binding.expiresAt > Date.now() / 1000);
  });

  swCheck("port probe/read/send happy path", async () => {
    const port = makePort();
    const p = await portCall(port, { id: 1, op: "probe", tabId: 7 });
    assert.strictEqual(p.ok, true);
    assert.strictEqual(p.result.origin, "https://arena.ai");
    const r = await portCall(port, { id: 2, op: "read", bindingId, afterNodeId: 0, limit: 50 });
    assert.strictEqual(r.ok, true);
    assert.ok(r.result.length >= 3);
    const clicksBefore = sendButton._clicks;
    const s = await portCall(port, {
      id: 3, op: "send", bindingId, text: "via service worker", attemptId: "sw-att-1",
    });
    assert.strictEqual(s.ok, true, JSON.stringify(s));
    assert.strictEqual(s.result.clicked, true);
    assert.strictEqual(sendButton._clicks, clicksBefore + 1);
    const dup = await portCall(port, {
      id: 4, op: "send", bindingId, text: "via service worker", attemptId: "sw-att-1",
    });
    assert.strictEqual(dup.result.clicked, false);
    assert.strictEqual(dup.result.reason, "duplicate_attempt_in_page");
  });

  swCheck("stop blocks further sends and status shows STOPPED", async () => {
    const stopRes = await runtimeMessage({ type: "stop", sessionId: "s1" });
    assert.strictEqual(stopRes.ok, true);
    const port = makePort();
    const clicksBefore = sendButton._clicks;
    const s = await portCall(port, {
      id: 5, op: "send", bindingId, text: "blocked", attemptId: "sw-att-2",
    });
    assert.strictEqual(s.ok, false);
    assert.strictEqual(s.error, "owner_stop");
    assert.strictEqual(sendButton._clicks, clicksBefore);
    const st = await portCall(port, { id: 6, op: "status", sessionId: "s1" });
    assert.strictEqual(st.result.state, "STOPPED");
  });

  swCheck("lost injection ack reports uncertain", async () => {
    const d = await runtimeMessage({ type: "designate", sessionId: "s2", ttlSeconds: 3600 });
    assert.strictEqual(d.ok, true, JSON.stringify(d));
    const b2 = d.result.binding.bindingId;
    const port = makePort();
    chromeStub._dropNextAck = true;
    const clicksBefore = sendButton._clicks;
    const s = await portCall(port, {
      id: 7, op: "send", bindingId: b2, text: "ack lost", attemptId: "sw-att-3",
    });
    assert.strictEqual(s.ok, false);
    assert.strictEqual(s.error, "ack_lost");
    assert.strictEqual(s.uncertain, true);
    assert.strictEqual(sendButton._clicks, clicksBefore + 1); // click did happen
  });

  for (const [name, fn] of swChecks) {
    try {
      await fn();
      console.log("PASS " + name);
    } catch (err) {
      failures += 1;
      console.log("FAIL " + name + ": " + (err && err.stack ? err.stack : err));
    }
  }
  console.log(failures === 0 ? "ALL PASS" : failures + " FAILURE(S)");
  process.exit(failures === 0 ? 0 : 1);
})();
