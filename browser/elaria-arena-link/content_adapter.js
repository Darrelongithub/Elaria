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
  const VERSION = "3";
  const SURVEY_VERSION = 1;
  const SURVEY_MAX_ELEMENTS = 5000;
  const SURVEY_MAX_NODES = 50;
  const SURVEY_MAX_CANDIDATES = 20;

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

  // ---------------------------------------------------------- read-only survey
  // Owner-clicked in the popup on the ACTIVE tab (worker "survey"
  // message); never exposed over the native port and never needs a
  // binding. Census of candidate shapes only: NO message text, NO
  // composer value, NO raw conversation key / stable-id values leave
  // the page — lengths and 32-bit change-detection fingerprints only
  // (FNV-1a; NOT a security hash, never sufficient to reconstruct).
  // The ONLY DOM mutation is the same page-instance stamp probe()
  // already makes. No clicks, no focus, no writes, no key events.

  function fingerprint(value) {
    const text = String(value);
    let hash = 0x811c9dc5;
    for (let i = 0; i < text.length; i += 1) {
      hash ^= text.charCodeAt(i);
      hash = Math.imul(hash, 0x01000193) >>> 0;
    }
    return hash.toString(16).padStart(8, "0");
  }

  function attrShape(name, value) {
    // Short enum-like UI vocabulary (role/complete/busy values) is
    // structural and exported verbatim; everything else fingerprint.
    if (
      typeof value === "string" &&
      /^[a-z][a-z0-9_-]{0,31}$/.test(value) &&
      /speaker|role|complete|stream|busy|state|truncated/i.test(name)
    ) {
      // Field named enumValue (never "value"): the offline scrubber
      // treats any "value" string as potential content and shapes it.
      return { name, enumValue: value };
    }
    return { name, length: String(value).length, fingerprint: fingerprint(value) };
  }

  function attrSummary(el) {
    const names =
      typeof el.getAttributeNames === "function" ? el.getAttributeNames() : [];
    return names.slice(0, 24).map((name) => attrShape(name, el.getAttribute(name)));
  }

  function textLengthOf(el) {
    const text = el.innerText !== undefined ? el.innerText : el.textContent || "";
    return String(text).length;
  }

  function composerKindOf(el) {
    if (!el) return null;
    const tag = String(el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA") return "textarea";
    if (tag === "INPUT") return "input";
    const editable = el.getAttribute("contenteditable");
    if (editable !== null || el.isContentEditable === true) return "contenteditable";
    return "other";
  }

  function composerEmptyOf(el) {
    if (!el) return null;
    if (composerKindOf(el) === "contenteditable") {
      return textLengthOf(el) === 0;
    }
    return "value" in el ? el.value === "" : null;
  }

  function dedupeElements(selectors, cap) {
    const seen = new Set();
    const out = [];
    for (const selector of selectors) {
      let found = [];
      try {
        found = Array.from(document.querySelectorAll(selector));
      } catch (err) {
        found = [];
      }
      for (const el of found) {
        if (seen.has(el)) continue;
        seen.add(el);
        out.push(el);
        if (out.length >= cap) return out;
      }
    }
    return out;
  }

  function pathTemplateOf(pathname, key) {
    return String(pathname || "")
      .split("/")
      .map((segment) => {
        if (segment === "") return "";
        if (key && segment === key) return "<conversationKey>";
        if (/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(segment)) return segment;
        return "<segment>";
      })
      .join("/");
  }

  function keyEvidenceOf(raw) {
    if (typeof raw !== "string" || raw.length === 0) {
      return { patternMatched: false, keyLength: 0, keyFingerprint: null };
    }
    const match = raw.match(new RegExp(CONFIG.conversationPathPattern));
    const key =
      match && /^[A-Za-z0-9_-]{1,128}$/.test(match[1])
        ? match[1]
        : /^[A-Za-z0-9_-]{1,128}$/.test(raw)
          ? raw
          : null;
    if (!key) {
      return { patternMatched: false, keyLength: 0, keyFingerprint: null };
    }
    return {
      patternMatched: true,
      keyLength: key.length,
      keyFingerprint: fingerprint(key),
    };
  }

  function survey() {
    const root = documentElement();
    const all = Array.from(document.querySelectorAll("*"));
    const scanned = all.slice(0, SURVEY_MAX_ELEMENTS);
    const busyHits = {};
    for (const selector of CONFIG.streamingSelectors) {
      busyHits[selector] = document.querySelectorAll(selector).length;
    }
    const ariaBusyCount = scanned.filter(
      (el) => el.getAttribute && el.getAttribute("aria-busy") === "true"
    ).length;

    const nodes = messageNodes();
    const nodeSummaries = nodes.slice(0, SURVEY_MAX_NODES).map((el) => ({
      tag: String(el.tagName || "").toLowerCase(),
      textLength: textLengthOf(el),
      attrs: attrSummary(el),
    }));

    const composerSelectors = CONFIG.composerSelectors.concat([
      "textarea",
      "[contenteditable]",
      "[role='textbox']",
      "input[type='text']",
      "input[type='search']",
    ]);
    const composers = dedupeElements(composerSelectors, SURVEY_MAX_CANDIDATES).map(
      (el) => ({
        tag: String(el.tagName || "").toLowerCase(),
        kind: composerKindOf(el),
        typeAttr: el.getAttribute("type"),
        contentEditableAttr: el.getAttribute("contenteditable"),
        hasValueProperty: "value" in el,
        readOnly: el.readOnly === true,
        disabled: el.disabled === true,
        nameAttr: attrShape("name", el.getAttribute("name") || ""),
        placeholderPresent: el.getAttribute("placeholder") !== null,
        valueLength:
          typeof el.value === "string" ? el.value.length : null,
        textLength: textLengthOf(el),
      })
    );

    const sendSelectors = CONFIG.sendSelectors.concat(["button"]);
    const sendButtons = dedupeElements(sendSelectors, SURVEY_MAX_CANDIDATES).map(
      (el) => {
        const label = String(el.innerText !== undefined ? el.innerText : el.textContent || "").trim();
        return {
          tag: String(el.tagName || "").toLowerCase(),
          typeAttr: el.getAttribute("type"),
          disabled: el.disabled === true,
          ariaLabel: attrShape("aria-label", el.getAttribute("aria-label") || ""),
          textLength: label.length,
          // Short button labels are UI chrome ("Send"), not content.
          textVerbatim:
            label.length >= 1 && label.length <= 40 && !label.includes("\n")
              ? label
              : null,
        };
      }
    );

    const primaryKey = conversationKey();
    const conversationSources = [];
    const byAttr = document.querySelector("[data-conversation-id]");
    if (byAttr) {
      conversationSources.push({
        source: "data-conversation-id",
        ...keyEvidenceOf(byAttr.getAttribute("data-conversation-id")),
      });
    }
    const canonical = document.querySelector("link[rel='canonical']");
    if (canonical) {
      conversationSources.push({
        source: "canonical",
        ...keyEvidenceOf(canonical.getAttribute("href")),
      });
    }
    conversationSources.push({
      source: "pathname",
      ...keyEvidenceOf(location.pathname || ""),
    });

    const searchNames = [];
    try {
      const params = new URLSearchParams(location.search || "");
      for (const name of params.keys()) searchNames.push(name);
    } catch (err) {
      // opaque/unparseable query: names stay empty, shape stays honest
    }

    return {
      surveyVersion: SURVEY_VERSION,
      adapterVersion: VERSION,
      ts: Date.now(),
      origin: location.origin,
      pageInstanceId: pageInstanceId(),
      href: {
        pathTemplate: pathTemplateOf(location.pathname || "", primaryKey),
        searchParamNames: searchNames.slice(0, 16),
        hashPresent: Boolean(location.hash),
      },
      conversation: {
        primaryKeyPresent: primaryKey !== null,
        primaryKeyLength: primaryKey ? primaryKey.length : 0,
        primaryKeyFingerprint: primaryKey ? fingerprint(primaryKey) : null,
        sources: conversationSources,
      },
      login: {
        passwordInputCount: document.querySelectorAll("input[type='password']").length,
      },
      busy: {
        pageStreaming: pageStreaming(),
        ariaBusyCount,
        streamingSelectorHits: busyHits,
      },
      scan: {
        elementsScanned: scanned.length,
        scanTruncated: all.length > SURVEY_MAX_ELEMENTS,
        rootTag: String(root.tagName || "").toLowerCase(),
      },
      messages: {
        nodeCount: nodes.length,
        nodes: nodeSummaries,
      },
      composers,
      sendButtons,
    };
  }

  function probe() {
    const loginWall = CONFIG.loginSelectors.some(
      (selector) => document.querySelector(selector) !== null
    );
    const nodes = messageNodes();
    let lastNodeId = 0;
    for (const el of nodes) {
      lastNodeId = Math.max(lastNodeId, cursorIdOf(el));
    }
    const busy = pageStreaming();
    const composer = findComposer();
    return {
      origin: location.origin,
      conversationKey: conversationKey(),
      pageInstanceId: pageInstanceId(),
      loginWall,
      composerPresent: !loginWall && composer !== null,
      sendPresent: !loginWall && findSendButton() !== null,
      streaming: busy,
      pageStreaming: busy,
      lastNodeId,
      manualOwnSends:
        typeof globalThis.__elariaManualOwnSends === "number"
          ? globalThis.__elariaManualOwnSends
          : null,
      // Pilot read-only observations (no content): composer shape and
      // emptiness only. composerEmpty===false lets the transport
      // refuse before dispatch when an owner draft exists; the
      // adapter's synchronous guard stays the atomic authority.
      composerKind: composerKindOf(composer),
      composerEmpty: composerEmptyOf(composer),
      composerCount: dedupeElements(CONFIG.composerSelectors, 20).length,
      sendCount: dedupeElements(CONFIG.sendSelectors, 20).length,
      messageNodeCount: nodes.length,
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

  return { probe, readMessages, composeAndSend, survey, VERSION, _config: CONFIG };
})();
