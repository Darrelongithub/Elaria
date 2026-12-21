// Elaria Arena Link — content adapter (isolated world, injected on demand).
//
// PROTOTYPE. Every selector, role marker, streaming marker, conversation
// identity strategy, and composer assumption below is an UNVERIFIED
// placeholder for the real Arena site. Nothing here was derived from a
// real Arena page. The pilot (README.md) must establish the real values
// before any real-tab use; until then the adapter fails closed whenever
// a signal it needs is absent or ambiguous.
//
// Hard rules enforced by construction:
// - touches only the designated conversation's composer/send/messages DOM;
// - NEVER focuses any element, NEVER synthesizes keyboard/OS input;
// - NEVER reads cookies or web storage (local/session), NEVER page tokens;
// - identity (origin + conversation + page instance) is re-checked in-page
//   immediately before the single send click;
// - the draft's exact value is verified before clicking; mismatch refuses.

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
    sendSelectors: [
      "[data-elaria-send]",
      "button[type='submit']",
      "form button",
    ],
    messageNodeSelectors: [
      "[data-message-id]",
      "[data-elaria-message]",
      "[data-message-node-id]",
    ],
    loginSelectors: ["input[type='password']"],
    streamingSelectors: ["[aria-busy='true']", "[data-streaming='true']"],
    conversationPathPattern: "/chat/([^/?#]+)",
    maxTextChars: 20000,
  };

  const PAGE_INSTANCE_ATTR = "data-elaria-page-instance";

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

  function isStreamingNode(el) {
    return (
      el.getAttribute("aria-busy") === "true" ||
      el.getAttribute("data-streaming") === "true" ||
      el.getAttribute("data-complete") === "false"
    );
  }

  function nodeIdOf(el, index) {
    const raw =
      el.getAttribute("data-node-id") ||
      el.getAttribute("data-message-node-id");
    const parsed = raw === null ? NaN : Number.parseInt(raw, 10);
    return Number.isInteger(parsed) ? parsed : index + 1;
  }

  function probe() {
    const loginWall = CONFIG.loginSelectors.some(
      (selector) => document.querySelector(selector) !== null
    );
    const nodes = messageNodes();
    let lastNodeId = 0;
    nodes.forEach((el, i) => {
      lastNodeId = Math.max(lastNodeId, nodeIdOf(el, i));
    });
    const streaming =
      CONFIG.streamingSelectors.some(
        (selector) => document.querySelector(selector) !== null
      );
    return {
      origin: location.origin,
      conversationKey: conversationKey(),
      pageInstanceId: pageInstanceId(),
      loginWall,
      composerPresent: !loginWall && findComposer() !== null,
      sendPresent: !loginWall && findSendButton() !== null,
      streaming,
      lastNodeId,
      manualOwnSends:
        typeof globalThis.__elariaManualOwnSends === "number"
          ? globalThis.__elariaManualOwnSends
          : null,
    };
  }

  function readMessages(afterNodeId, limit) {
    const cap = Number.isInteger(limit) && limit > 0 ? limit : 50;
    const out = [];
    messageNodes().forEach((el, index) => {
      const nodeId = nodeIdOf(el, index);
      if (nodeId <= afterNodeId) return;
      const fullText = el.innerText !== undefined ? el.innerText : el.textContent || "";
      const messageId = el.getAttribute("data-message-id");
      const speaker = el.getAttribute("data-speaker");
      const speakerValid =
        speaker === "assistant" || speaker === "owner" || speaker === "user";
      out.push({
        nodeId,
        messageId: messageId || null,
        speaker: speakerValid ? speaker : null,
        text: String(fullText).slice(0, CONFIG.maxTextChars),
        truncated: String(fullText).length > CONFIG.maxTextChars,
        complete: !isStreamingNode(el),
        metadataVerified: Boolean(messageId && speakerValid),
      });
    });
    out.sort((a, b) => a.nodeId - b.nodeId);
    return out.slice(0, cap);
  }

  function setDraftValue(composer, text) {
    // Textarea/input only in this prototype. Contenteditable composers are
    // refused by the caller: setting them exact without focus/selection
    // is not established (UNVERIFIED) and must not be guessed.
    const proto =
      composer.constructor && composer.constructor.prototype;
    const descriptor =
      proto && Object.getOwnPropertyDescriptor(proto, "value");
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
    expectedPageInstanceId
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
    if (
      CONFIG.streamingSelectors.some(
        (selector) => document.querySelector(selector) !== null
      )
    ) {
      return { clicked: false, reason: "streaming" };
    }
    if (!("value" in composer)) {
      return { clicked: false, reason: "composer_unsupported" };
    }
    const marker = "data-elaria-attempt-" + attemptId;
    const root = documentElement();
    if (root.getAttribute(marker) === "1") {
      return { clicked: false, reason: "duplicate_attempt_in_page" };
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

  return { probe, readMessages, composeAndSend, _config: CONFIG };
})();
