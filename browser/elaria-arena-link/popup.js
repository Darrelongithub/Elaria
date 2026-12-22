// Elaria Arena Link popup: visible designation, stop, status, and the
// read-only site survey (pilot step 0). Never displays message content:
// survey reports are metadata-only by construction (lengths and
// fingerprints), and this file renders counts/shapes only.
(function () {
  "use strict";
  const sessionEl = document.getElementById("session");
  const statusEl = document.getElementById("status");
  const downloadBtn = document.getElementById("download");
  let lastSurvey = null;

  function sessionId() {
    const value = (sessionEl.value || "").trim();
    return value || "default";
  }

  function renderSurvey(report) {
    lastSurvey = report;
    downloadBtn.disabled = !report;
    if (!report) return;
    const conversation = report.conversation || {};
    const messages = report.messages || {};
    const lines = [
      "SURVEY (read-only) adapter v" + (report.adapterVersion || "?"),
      "origin: " + (report.origin || "?"),
      "path: " + ((report.href || {}).pathTemplate || "?"),
      "conversation key: " +
        (conversation.primaryKeyPresent
          ? "present len=" + conversation.primaryKeyLength +
            " fp=" + conversation.primaryKeyFingerprint
          : "NOT FOUND"),
      "messages matched: " + (messages.nodeCount != null ? messages.nodeCount : "?"),
      "composer candidates: " + ((report.composers || []).length) +
        " kinds=" + (report.composers || []).map((c) => c.kind).join(","),
      "send candidates: " + ((report.sendButtons || []).length),
      "busy markers: " + (((report.busy || {}).ariaBusyCount) || 0) +
        " password inputs: " + (((report.login || {}).passwordInputCount) || 0),
      "page instance: " + (report.pageInstanceId || "?"),
      "Compare counts with what you SEE, then assess offline:",
      "python -m assistant.browser_link.survey assess <file>",
      "Download the JSON and keep it with the pilot notes.",
    ];
    statusEl.textContent = lines.join("\n");
  }

  function render(result) {
    if (!result || result.ok === false) {
      statusEl.textContent = "error: " + ((result && result.error) || "unknown");
      return;
    }
    const r = result.result || {};
    if (r.survey) {
      renderSurvey(r.survey);
      return;
    }
    if (r.state) {
      const bindings = (r.bindings || [])
        .map((b) => "tab " + b.tabId + " " + b.origin + " conv:" + b.conversationKey)
        .join("\n");
      statusEl.textContent = r.state + " (" + r.reason + ")\n" + bindings;
      return;
    }
    if (r.binding) {
      const b = r.binding;
      statusEl.textContent =
        "designated tab " + b.tabId + " " + b.origin + " conv:" + b.conversationKey;
      return;
    }
    statusEl.textContent = JSON.stringify(r);
  }

  function send(message) {
    chrome.runtime.sendMessage(message, (response) => {
      render(response);
    });
  }

  document.getElementById("survey").addEventListener("click", () => {
    send({ type: "survey" });
  });
  downloadBtn.addEventListener("click", () => {
    if (!lastSurvey || typeof URL.createObjectURL !== "function") return;
    const blob = new Blob([JSON.stringify(lastSurvey, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "elaria-survey-" + Date.now() + ".json";
    link.click();
    URL.revokeObjectURL(url);
  });
  document.getElementById("designate").addEventListener("click", () => {
    send({ type: "designate", sessionId: sessionId(), ttlSeconds: 3600 });
  });
  document.getElementById("stop").addEventListener("click", () => {
    send({ type: "stop", sessionId: sessionId() });
  });
  document.getElementById("refresh").addEventListener("click", () => {
    send({ type: "status", sessionId: sessionId() });
  });
  send({ type: "status", sessionId: sessionId() });
})();
