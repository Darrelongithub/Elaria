// Elaria Arena Link — content adapter (isolated world, injected on demand
// by the service worker via chrome.scripting files injection).
//
// PROTOTYPE. Every selector, role marker, completion marker, stable-id
// strategy, and composer assumption below is an UNVERIFIED placeholder
// for the real Arena site. Nothing here was derived from a real Arena
// page. The pilot (README.md) must establish the real values before any
// real-tab use; until then the adapter fails closed whenever a signal
// it needs is absent or ambiguous.
//
// Hard rules enforced by construction:
// - touches only the designated conversation's composer/send/messages DOM;
// - NEVER focuses any element, NEVER synthesizes keyboard/OS input;
// - NEVER reads cookies or web storage (local/session), NEVER page tokens;
// - identity (origin + conversation + page instance) is re-checked in-page
//   immediately before the single send click;
// - the page-side stop generation is re-checked in-page immediately
//   before the click: if the service worker processed a STOP after the
//   compose call was issued but before this page task runs, the click is
//   refused here (page tasks never interleave mid-task);
// - the draft's exact value is verified before clicking; mismatch refuses.
//
// Evidence discipline (review round for PR #228):
// - completion requires POSITIVE node-level evidence (data-complete="true")
//   AND no page-level busy/streaming marker. Absence of markers is
//   reported as completionState "unknown" with complete=false, never as
//   complete:true. A global busy marker downgrades even marked nodes.
// - stable identity requires a DOM attribute id (data-message-id).
//   Cursor nodeIds are WeakMap-assigned per DOM node object: stable only
//   while that exact node object lives in the page, so they are used for
//   pagination cursors ONLY and never reported as identityStable. An
//   index-based fallback is never used.

globalThis.__elariaAdapter = (() => {
  "use strict";

  // ---- UNVERIFIED site assumptions (pilot must replace/confirm) ----
  const CONFIG = {
    composerSelectors: [
      "[data-elaria-composer]",
      "textarea[name='message']",
      "form textarea",
      "textarea",
    ],
    sendSelectors: ["[data-elaria-send]", "button[type='submit']", "form button"],
    // Discovery must find message nodes even when they lack stable-id or
    // role markers, so missing evidence is REPORTED (fail-closed rows),
    // never silently dropped. Broad placeholders; pilot must narrow.
    messageNodeSelectors: [
      "[data-elaria-message]",
      "[data-message-id]",
      "[data-message-node-id]",
    ],
    loginSelectors: ["input[type='password']"],
    // Page-level busy/streaming markers (global generation state).
    streamingSelectors: ["[aria-busy='true']", "[data-streaming='true']"],
    // Marker attributes. Presence/values are UNVERIFIED placeholders.
    stableIdAttr: "data-message-id",
    roleAttr: "data-speaker", // "assistant" | "owner" | "user"
    completeAttr: "data-complete", // "true" = positively complete; "false" = streaming
    truncatedAttr: "data-truncated", // "true" = extraction known truncated
    conversationPathPattern: "/chat/([^/?#]+)",
    maxTextChars: 20000,
  };

  const PAGE_INSTANCE_ATTR = "data-elaria-page-instance";
  const VERSION = "2";

  // Per-page adapter state, created once and reused across re-injection
  // so cursor ids stay monotonic for the life of this page instance.
  let state = globalThis.__elariaAdapterState;
  if (!state) {
    state = {
      cursorIds: new WeakMap(),
      nextCursorId: 1,
      manualOwnSends: 0,
    };
    globalThis.__elariaAdapterState = state;
  }

  function documentElement() {
    return document.documentElement;
  }

  function pageInstanceId() {
    const root = documentElement();
    let existing = root.getAttribute(PAGE_INSTANCE_ATTR);
    if (!existing) {
      existing =
        "page-" +
        Date.now().toString(36) +
        "-" +
        Math.floor(Math.random() * 1e9).toString(36);
      root.setAttribute(PAGE_INSTANCE_ATTR, existing);
    }
    return existing;
  }

  function conversationKey() {
    const candidates = [];
    const byAttr = document.querySelector("[data-conversation-id]");
    if (byAttr) candidates.push(byAttr.getAttribute("data-conversation-id"));
    const canonical = document.querySelector("link[rel='canonical']");
    if (canonical) candidates.push(canonical.getAttribute("href"));
    candidates.push(location.pathname || "");
    for (const candidate of candidates) {
      if (!candidate) continue;
      const match = String(candidate).match(
        new RegExp(CONFIG.conversationPathPattern)
      );
      if (match && /^[A-Za-z0-9_-]{1,128}$/.test(match[1])) return match[1];
      if (/^[A-Za-z0-9_-]{1,128}$/.test(String(candidate))) {
        return String(candidate);
      }
    }
    return null;
  }

  function firstMatch(selectors) {
    for (const selector of selectors) {
      const el = document.querySelector(selector);
      if (el) return el;
    }
    return null;
  }

  function findComposer() {
    return firstMatch(CONFIG.composerSelectors);
  }

  function findSendButton() {
    return firstMatch(CONFIG.sendSelectors);
  }

  function messageNodes() {
    for (const selector of CONFIG.messageNodeSelectors) {
      const nodes = Array.from(document.querySelectorAll(selector));
      if (nodes.length > 0) return nodes;
    }
    return [];
  }

  // Page-level busy: any global streaming/busy marker present. Absence is
  // reported as false ONLY as "no busy marker observed"; completion still
  // requires positive per-node evidence, so a site without these markers
  // yields completionState "unknown", never a guessed complete:true.
  function pageStreaming() {
    return CONFIG.streamingSelectors.some(
      (selector) => document.querySelector(selector) !== null
    );
  }

  function cursorIdOf(el) {
    let id = state.cursorIds.get(el);
    if (id === undefined) {
      id = state.nextCursorId;
      state.nextCursorId += 1;
      state.cursorIds.set(el, id);
    }
    return id;
  }

  function roleOf(el) {
    const raw = el.getAttribute(CONFIG.roleAttr);
    if (raw === "assistant") return { role: "assistant", roleVerified: true };
    if (raw === "owner" || raw === "user") return { role: "own", roleVerified: true };
    return { role: null, roleVerified: false };
  }

  function completionOf(el, busy) {
    const marker = el.getAttribute(CONFIG.completeAttr);
    const nodeBusy =
      el.getAttribute("aria-busy") === "true" ||
      el.getAttribute("data-streaming") === "true";
    let nodeState;
    if (marker === "true" && !nodeBusy) nodeState = "complete";
    else if (marker === "false" || nodeBusy) nodeState = "streaming";
    else nodeState = "unknown"; // no positive evidence either way
    let completionState = nodeState;
    if (busy && completionState === "complete") {
      // Page is mid-generation somewhere: a node snapshot cannot be
      // trusted complete this round. Conservative downgrade.
      completionState = "streaming";
    }
    return { complete: completionState === "complete", completionState };
  }

  function probe() {
    const loginWall = CONFIG.loginSelectors.some(
      (selector) => document.querySelector(selector) !== null
    );
    let lastNodeId = 0;
    for (const el of messageNodes()) {
      lastNodeId = Math.max(lastNodeId, cursorIdOf(el));
    }
    const busy = pageStreaming();
    return {
      origin: location.origin,
      conversationKey: conversationKey(),
      pageInstanceId: pageInstanceId(),
      loginWall,
      composerPresent: !loginWall && findComposer() !== null,
      sendPresent: !loginWall && findSendButton() !== null,
      streaming: busy,
      pageStreaming: busy,
      lastNodeId,
      manualOwnSends:
        typeof globalThis.__elariaManualOwnSends === "number"
          ? globalThis.__elariaManualOwnSends
          : null,
    };
  }

  function readMessages(afterNodeId, limit) {
    const cap = Number.isInteger(limit) && limit > 0 ? limit : 50;
    const busy = pageStreaming();
    const out = [];
    for (const el of messageNodes()) {
      const nodeId = cursorIdOf(el);
      if (nodeId <= afterNodeId) continue;
      const fullText = el.innerText !== undefined ? el.innerText : el.textContent || "";
      const text = String(fullText);
      const stableRaw = el.getAttribute(CONFIG.stableIdAttr);
      const messageId =
        typeof stableRaw === "string" && stableRaw.length > 0 ? stableRaw : null;
      const { role, roleVerified } = roleOf(el);
      const { complete, completionState } = completionOf(el, busy);
      const truncated =
        el.getAttribute(CONFIG.truncatedAttr) === "true" ||
        text.length > CONFIG.maxTextChars;
      out.push({
        nodeId,
        messageId,
        identityStable: messageId !== null,
        role,
        roleVerified,
        text: text.slice(0, CONFIG.maxTextChars),
        truncated,
        complete,
        completionState,
        pageStreaming: busy,
      });
    }
    out.sort((a, b) => a.nodeId - b.nodeId);
    return out.slice(0, cap);
  }

  function setDraftValue(composer, text) {
    // Textarea/input only in this prototype. Contenteditable composers are
    // refused by the caller: setting them exact without focus/selection
    // is not established (UNVERIFIED) and must not be guessed.
    const proto = composer.constructor && composer.constructor.prototype;
    const descriptor = proto && Object.getOwnPropertyDescriptor(proto, "value");
    if (descriptor && typeof descriptor.set === "function") {
      descriptor.set.call(composer, text);
    } else {
      composer.value = text;
    }
    composer.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function draftValue(composer) {
    return composer.value !== undefined ? composer.value : null;
  }

  function composeAndSend(
    text,
    attemptId,
    expectedOrigin,
    expectedConversationKey,
    expectedPageInstanceId,
    expectedStopGeneration,
    sessionId
  ) {
    if (expectedOrigin != null && location.origin !== expectedOrigin) {
      return { clicked: false, reason: "identity_changed" };
    }
    if (
      expectedConversationKey != null &&
      conversationKey() !== expectedConversationKey
    ) {
      return { clicked: false, reason: "identity_changed" };
    }
    if (
      expectedPageInstanceId != null &&
      pageInstanceId() !== expectedPageInstanceId
    ) {
      return { clicked: false, reason: "identity_changed" };
    }
    if (document.querySelector("input[type='password']")) {
      return { clicked: false, reason: "login_wall" };
    }
    const composer = findComposer();
    const button = findSendButton();
    if (!composer || !button) {
      return { clicked: false, reason: "composer_missing" };
    }
    if (pageStreaming()) {
      return { clicked: false, reason: "streaming" };
    }
    if (!("value" in composer)) {
      return { clicked: false, reason: "composer_unsupported" };
    }
    // Stop-generation guard, checked synchronously in this page task
    // immediately before the write-ahead/click sequence. If the worker
    // processed STOP (and queued its flag task) before this compose task
    // started, the flag is already visible here and the click is refused.
    // Generations are PER-SESSION: the page flag is a sessionId ->
    // generation map, so stopping session A never blocks session B's
    // dispatches to this tab (and vice versa).
    if (typeof expectedStopGeneration === "number") {
      const generations =
        globalThis.__elariaStopGenerations &&
        typeof globalThis.__elariaStopGenerations === "object"
          ? globalThis.__elariaStopGenerations
          : {};
      const pageGeneration =
        typeof generations[sessionId] === "number" ? generations[sessionId] : 0;
      if (pageGeneration !== expectedStopGeneration) {
        return { clicked: false, reason: "session_stopped_in_page" };
      }
    }
    const marker = "data-elaria-attempt-" + attemptId;
    const root = documentElement();
    if (root.getAttribute(marker) === "1") {
      return { clicked: false, reason: "duplicate_attempt_in_page" };
    }
    // Owner-draft guard — the atomicity boundary for concurrent use
    // of the designated tab. From this empty-check through the click
    // below, everything runs SYNCHRONOUSLY in this one page task: no
    // owner input task can interleave between check, write, verify,
    // and click. (Framework handlers fired synchronously by our own
    // `input` event are covered by the post-write exact verify.)
    // Edits made during earlier ASYNC stages (worker queue, probe,
    // injection) are therefore seen here, at the last possible moment.
    // A non-empty composer — ANY content, whitespace-only included,
    // or text identical to ours (e.g. leftover from a crashed
    // attempt) — is treated as an existing owner draft: never
    // overwrite it, never submit it, refuse without touching it.
    // The refusal carries only a reason code, never draft content.
    if (draftValue(composer) !== "") {
      return { clicked: false, reason: "composer_not_empty" };
    }
    setDraftValue(composer, text);
    if (draftValue(composer) !== text) {
      return { clicked: false, reason: "draft_mismatch" };
    }
    // In-page write-ahead, then exactly one click. No focus call anywhere.
    root.setAttribute(marker, "1");
    button.click();
    return { clicked: true, reason: "ok" };
  }

  return { probe, readMessages, composeAndSend, VERSION, _config: CONFIG };
})();
