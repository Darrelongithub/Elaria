// Elaria Arena Link popup: visible designation, stop, and status only.
// Never displays message content.
(function () {
  "use strict";
  const sessionEl = document.getElementById("session");
  const statusEl = document.getElementById("status");

  function sessionId() {
    const value = (sessionEl.value || "").trim();
    return value || "default";
  }

  function render(result) {
    if (!result || result.ok === false) {
      statusEl.textContent = "error: " + ((result && result.error) || "unknown");
      return;
    }
    const r = result.result || {};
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
