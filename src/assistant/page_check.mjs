// Opens a page the way a person's browser would, and says what went wrong.
//   check_page FILE_OR_LOCAL_ADDRESS [--phone] [--shot out.png] [--pdf out.pdf] ['some javascript' ...]
// Each piece of JavaScript runs in the page in turn, and its value is printed.
// Runs only inside the locked box (sandbox.py), so nothing here can reach the internet.
import {spawn} from 'node:child_process';
import {existsSync, mkdtempSync, readFileSync, writeFileSync} from 'node:fs';
import {resolve} from 'node:path';

const args = process.argv.slice(2), steps = [];
let target = '', phone = false, shot = '', pdf = '';
for (let i = 0; i < args.length; i++) {
  if (args[i] === '--phone') phone = true;
  else if (args[i] === '--shot') shot = args[++i];
  else if (args[i] === '--pdf') pdf = args[++i];
  else if (!target) target = args[i];
  else steps.push(args[i]);
}
if (!target) { console.log('Say which page: check_page index.html'); process.exit(2); }
const file = !/^https?:/.test(target);
if (file && !existsSync(target)) { console.log(`There is no ${target} here.`); process.exit(2); }
const url = file ? 'file://' + encodeURI(resolve(target)) : target;

const home = mkdtempSync('/tmp/page-');
const chrome = spawn('/opt/google/chrome/chrome', ['--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage', '--no-first-run',
  '--allow-file-access-from-files', '--mute-audio', '--remote-debugging-port=0', `--user-data-dir=${home}`, 'about:blank'], {stdio: 'ignore'});
const stop = (code) => { chrome.kill('SIGKILL'); process.exit(code); };
setTimeout(() => { console.log('The page never settled; stopped after 60 seconds.'); stop(1); }, 60_000).unref();
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
chrome.on('error', () => { console.log('No browser is available here.'); process.exit(2); });

let port = '';
for (let i = 0; i < 150 && !port; i++) {
  await wait(100);
  try { port = readFileSync(`${home}/DevToolsActivePort`, 'utf8').split('\n')[0]; } catch { /* not up yet */ }
}
if (!port) { console.log('The browser did not start.'); stop(2); }
const tab = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((t) => t.type === 'page');
const line = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((r) => { line.onopen = r; });
const answers = new Map(), wrong = [], missing = new Set(), names = new Map();
let n = 0;
const ask = (method, params = {}) => new Promise((r) => { answers.set(++n, r); line.send(JSON.stringify({id: n, method, params})); });
const note = (what) => { const s = String(what).replace(/\s+/g, ' ').slice(0, 300); if (!wrong.includes(s) && wrong.length < 25) wrong.push(s); };
line.onmessage = ({data}) => {
  const m = JSON.parse(data), p = m.params;
  if (m.id) { answers.get(m.id)?.(m.result ?? {error: m.error}); answers.delete(m.id); return; }
  if (m.method === 'Runtime.exceptionThrown') note(p.exceptionDetails.exception?.description ?? p.exceptionDetails.text);
  if (m.method === 'Runtime.consoleAPICalled' && p.type === 'error') note('console.error: ' + p.args.map((a) => a.value ?? a.description).join(' '));
  if (m.method === 'Network.requestWillBeSent') names.set(p.requestId, p.request.url);
  if (m.method === 'Network.loadingFailed' && !p.canceled) missing.add(names.get(p.requestId));
  if (m.method === 'Network.responseReceived' && p.response.status >= 400 && !p.response.url.endsWith('/favicon.ico')) missing.add(`${p.response.url} (${p.response.status})`);
  if (m.method === 'Page.javascriptDialogOpening') { console.log(`A ${p.type} box said: ${p.message}`); ask('Page.handleJavaScriptDialog', {accept: true, promptText: ''}); }
};
for (const part of ['Page', 'Runtime', 'Network']) await ask(`${part}.enable`);
const [width, height] = phone ? [390, 844] : [1280, 800];
await ask('Emulation.setDeviceMetricsOverride', {width, height, deviceScaleFactor: 1, mobile: phone});
await ask('Page.navigate', {url});
const run = async (code) => {
  if (/^\s*(?:\(\s*async\b|new Promise\b|Promise\.)/.test(code)) code = 'await ' + code;     // else its answer is an empty {}
  const got = await ask('Runtime.evaluate', {expression: code, awaitPromise: true, returnByValue: true, userGesture: true, replMode: true});
  if (got.exceptionDetails) return 'FAILED: ' + (got.exceptionDetails.exception?.description ?? got.exceptionDetails.text).split('\n')[0];
  return got.result?.value === undefined ? '(nothing)' : JSON.stringify(got.result.value).slice(0, 1500);
};
for (let i = 0; i < 60 && await run('document.readyState') !== '"complete"'; i++) await wait(100);
await wait(700);
console.log(await run(`(() => {
  const seen = (e) => { const b = e.getBoundingClientRect(), s = getComputedStyle(e); return b.width > 0 && b.height > 0 && s.visibility !== 'hidden'; };
  const say = (e) => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (e.type && e.tagName === 'INPUT' ? '[' + e.type + ']' : '') + ' ' + (e.innerText || e.placeholder || e.name || '').trim().slice(0, 40);
  return {title: document.title, text: document.body.innerText.trim().slice(0, 500),
    controls: [...document.querySelectorAll('button,a[href],input,select,textarea,[onclick]')].filter(seen).slice(0, 40).map(say),
    wider_than_screen: document.documentElement.scrollWidth > innerWidth + 2};
})()`));
for (const step of steps) { console.log(`> ${step.slice(0, 200)}\n${await run(step)}`); await wait(300); }
if (shot) writeFileSync(shot, Buffer.from((await ask('Page.captureScreenshot', {format: 'png'})).data, 'base64'));
if (!phone) {
  // What a printer would get, so nobody has to install a converter to find out.
  const printed = await ask('Page.printToPDF', {printBackground: true, preferCSSPageSize: true, paperWidth: 8.27, paperHeight: 11.69});
  if (printed.data) {
    const sheet = Buffer.from(printed.data, 'base64'), pages = (sheet.toString('latin1').match(/\/Type\s*\/Page\b/g) ?? []).length;
    if (pages) console.log(`Printed, it takes ${pages} page${pages > 1 ? 's' : ''} of A4.`);
    if (pdf) { writeFileSync(pdf, sheet); console.log(`Saved ${pdf}.`); }
  } else if (pdf) console.log('It could not be saved as a PDF.');
}
console.log(wrong.length ? 'ERRORS IN THE PAGE:\n- ' + wrong.join('\n- ') : 'No script errors.');
if (missing.size) console.log('DID NOT LOAD (there is no internet here):\n- ' + [...missing].slice(0, 12).join('\n- '));
stop(wrong.length ? 1 : 0);
