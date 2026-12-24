// Elaria's hands in Chrome. One tab that she opened, and nothing else.
// What she may press is decided in Elaria (src/assistant/browser.py), not here.
const HOST = 'com.elaria.chrome';
const MAY = new Set(['Page.enable', 'Page.navigate', 'Page.getFrameTree', 'Page.createIsolatedWorld',
  'Page.addScriptToEvaluateOnNewDocument', 'Page.handleJavaScriptDialog', 'Runtime.evaluate', 'Fetch.enable',
  'Fetch.continueRequest', 'Fetch.failRequest', 'Input.dispatchMouseEvent', 'Input.dispatchKeyEvent', 'Input.insertText']);
const TELL = new Set(['Fetch.requestPaused', 'Page.javascriptDialogOpening']);
let port = null, tab = null;

const say = (m) => { try { port && port.postMessage(m); } catch { /* Elaria went away */ } };

async function letGo(close) {
  const mine = tab;
  tab = null;
  if (mine === null) return;
  try { await chrome.debugger.detach({tabId: mine}); } catch { /* already gone */ }
  if (close) try { await chrome.tabs.remove(mine); } catch { /* already gone */ }
}

async function act({method, params}) {
  if (method === 'tab.open') {
    await letGo(false);
    const made = await chrome.tabs.create({url: 'about:blank', active: true});
    await chrome.debugger.attach({tabId: made.id}, '1.3');
    tab = made.id;
    return {};
  }
  if (method === 'tab.leave') { await letGo(false); return {}; }
  if (method === 'tab.close') { await letGo(true); return {}; }
  if (tab === null || !MAY.has(method)) throw new Error('not allowed');
  return await chrome.debugger.sendCommand({tabId: tab}, method, params || {});
}

function connect() {
  if (port) return;
  port = chrome.runtime.connectNative(HOST);
  port.onMessage.addListener(async (m) => {
    try { say({id: m.id, result: await act(m) || {}}); }
    catch (e) { say({id: m.id, error: {message: String(e && e.message || e).slice(0, 200)}}); }
  });
  port.onDisconnect.addListener(() => { void chrome.runtime.lastError; port = null; letGo(false); });
}

chrome.debugger.onEvent.addListener((from, method, params) => {
  if (from.tabId === tab && !from.sessionId && TELL.has(method)) say({method, params});
});
chrome.debugger.onDetach.addListener((from, reason) => {
  if (from.tabId !== tab) return;
  tab = null;
  say({gone: reason === 'canceled_by_user' ? 'user' : 'closed'});
});
// Elaria may start after Chrome does, or restart.
chrome.alarms.create('connect', {periodInMinutes: 0.5});
chrome.alarms.onAlarm.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();
