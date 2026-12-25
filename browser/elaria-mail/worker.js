// Elaria reading Gmail. Three kinds of address, each only ever fetched, never acted on:
// the unread feed, the mailbox page (for the key its print view needs) and one mail's print view.
const HOST = 'com.elaria.mail';
const MAY = /^\/mail\/u\/\d\/(?:feed\/atom|\?ui=2&ik=[0-9a-f]{6,20}&view=pt&search=all&permmsgid=msg-f:\d{10,25}|)$/;
const MOST = 8_000_000;
let port = null;

async function read(path) {
  if (typeof path !== 'string' || !MAY.test(path)) throw new Error('not allowed');
  const got = await fetch('https://mail.google.com' + path, {method: 'GET', credentials: 'include', cache: 'no-store'});
  return {status: got.status, url: got.url, text: (await got.text()).slice(0, MOST)};
}

function connect() {
  if (port) return;
  const mine = port = chrome.runtime.connectNative(HOST);
  const say = (m) => { try { mine.postMessage(m); } catch { /* Elaria went away */ } };
  mine.onMessage.addListener(async (m) => {
    try { say({id: m.id, result: await read(m.path)}); }
    catch (e) { say({id: m.id, error: String(e && e.message || e).slice(0, 200)}); }
  });
  mine.onDisconnect.addListener(() => { void chrome.runtime.lastError; if (port === mine) port = null; });
}

// Elaria may start after Chrome does, or restart.
chrome.alarms.create('connect', {periodInMinutes: 0.5});
chrome.alarms.onAlarm.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
connect();
