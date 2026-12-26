/* The rooms: what a board draws, and what a button really sends. Local DOM and a stand-in wire. */
'use strict';
const assert = require('node:assert/strict');
const { load } = require('./harness.js');
const now = Date.now() / 1000;
const board = (more) => ({ owner: 'Sam', private: false, focus: null, now: { mic: 'listening', lock: true, whatsapp: true, instagram: false },
  counts: { asks: 1, reminders: 1, jobs: 0 }, reminders: [{ id: 7, due: now + 600, text: 'call the bank', every: false }],
  settings: { voice_pitch: -1.5, voice_pace: 0.92, candour: 0.7, verbosity: 'normal', wake: 'on', quiet: 'off', company: 'off' }, lists: { shopping: ['milk'] }, jobs: [], done: [], people: [{ id: 'ab12', name: 'Amy <img src=x onerror=alert(1)>', place: 'Instagram', at: now - 60,
    asks: [{ text: 'Can you meet at 3?', at: now - 60 }], last: { who: 'them', text: 'hey' }, turns: [{ who: 'them', text: '<b>hey</b>', at: now - 60 }], notes: [] }], ...more });
(async () => {
  const c = await load(), sent = [], S = c.window.ElariaShell;
  let sock;
  c.window.WebSocket = function () { sock = this; this.readyState = 1; this.close = () => {}; this.send = (s) => sent.push(JSON.parse(s)); };
  const feed = (m) => sock.onmessage({ data: JSON.stringify(m) });
  const last = (t) => sent.filter((m) => m.t === t).pop();
  const room = () => c.$('room');
  try {
    S.configureTransport({ simulate: false }); S.attachSocket(); sock.onopen();
    feed({ t: 'hello-ok', v: 1, simulate: false, name: 'x' });
    assert.deepEqual(last('look'), { t: 'look', view: 'chat', person: '' });
    feed({ t: 'board', board: board() });
    assert(!c.$('waitline').hidden && c.$('waitline').textContent.includes('Can you meet at 3?'));
    await c.click(c.$('waitline')); feed({ t: 'board', board: board() });
    assert.equal(c.$('go-messages').querySelector('.count').textContent, '1');
    assert.equal(room().querySelector('img'), null, 'what people write is never markup');

    // half-written words survive a new board, and an answer is sent once, to that person
    let field = room().querySelector('[data-key="tell:ab12"]');
    field.focus(); field.value = 'yes, see you'; field.dispatchEvent(new c.window.Event('input'));
    feed({ t: 'board', board: board({ counts: { asks: 1, reminders: 2, jobs: 0 } }) });
    field = room().querySelector('[data-key="tell:ab12"]');
    assert.equal(field.value, 'yes, see you'); assert.equal(c.doc.activeElement, field);
    const submit = () => field.form.dispatchEvent(new c.window.Event('submit', { cancelable: true, bubbles: true }));
    submit(); submit(); await c.tick(20);
    const acts = sent.filter((m) => m.t === 'act');
    assert.equal(acts.length, 1); assert.deepEqual({ ...acts[0], id: 0 }, { t: 'act', id: 0, do: 'tell', on: 'ab12', text: 'yes, see you' });
    feed({ t: 'acted', id: acts[0].id, done: false, say: 'That didn’t reach Amy.' }); await c.tick(20);
    assert.equal(room().querySelector('[data-key="tell:ab12"]').value, 'yes, see you', 'a failed answer is kept');
    assert(c.$('toasts').textContent.includes('didn’t reach'));

    await c.click(c.$('go-messages'));
    assert.deepEqual(last('look'), { t: 'look', view: 'messages', person: 'ab12' });
    assert.equal(room().querySelector('.say.them .words').textContent, '<b>hey</b>');
    // his own name for someone
    await c.click([...room().querySelectorAll('.who-is .tiny')].find((b) => b.textContent === 'rename'));
    const nm = room().querySelector('[data-key="name:ab12"]'); nm.value = 'Mercy'; nm.dispatchEvent(new c.window.Event('input'));
    nm.form.dispatchEvent(new c.window.Event('submit', { cancelable: true, bubbles: true })); await c.tick(20);
    assert.deepEqual({ ...last('act'), id: 0 }, { t: 'act', id: 0, do: 'name', on: 'ab12', text: 'Mercy' });
    feed({ t: 'acted', id: last('act').id, done: true, say: 'Saved as Mercy.' }); await c.tick(20);
    assert(!room().querySelector('[data-key="name:ab12"]'));
    await c.click(c.$('go-knows')); feed({ t: 'board', board: board({ facts: [{ id: 4, kind: 'profile', text: 'Studies physics' }] }) });
    const forget = () => room().querySelector('.facts .tiny');
    await c.click(forget()); assert.equal(last('act').do, 'name', 'one click forgets nothing');
    await c.click(forget()); assert.equal(last('act').do, 'forget'); assert.equal(last('act').on, '4');

    await c.click(c.$('go-activity')); feed({ t: 'board', board: board({ happened: [{ at: now, where: 'instagram', who: 'Amy', text: 'hey', id: 'ab12' }, { at: now, where: 'voice', who: 'you', text: 'open maps' }] }) });
    assert(room().textContent.includes('open maps')); await c.click(room().querySelector('.did.link')); assert.equal(c.window.TiemaRooms.room, 'messages');
    assert.equal(c.$('ears').textContent, '● listening'); await c.click(c.$('ears'));
    assert.deepEqual({ ...last('act'), id: 0 }, { t: 'act', id: 0, do: 'set', on: 'wake', text: 'off' });
    await c.click(c.$('go-settings'));
    const pitch = room().querySelector('[data-key="dial:voice_pitch"]'); assert.equal(pitch.value, '-1.5');
    pitch.value = '-2'; pitch.dispatchEvent(new c.window.Event('change'));
    assert.deepEqual({ ...last('act'), id: 0 }, { t: 'act', id: 0, do: 'set', on: 'voice_pitch', text: '-2' });
    await c.click([...room().querySelectorAll('.opt')].find((b) => b.textContent === 'talkative')); assert.equal(last('act').text, 'chatty');
    feed({ t: 'board', board: { owner: 'Sam', private: true, settings: board().settings, focus: null, now: board().now, counts: { asks: 1, reminders: 1, jobs: 0 } } });
    for (const r of ['chat', 'messages', 'activity', 'plans', 'work', 'knows', 'settings']) {
      await c.click(c.$('go-' + r)); assert(!/Amy|bank|physics|milk/.test((r === 'chat' ? c.$('waitline') : room()).textContent) || c.$('waitline').hidden && r === 'chat', r + ' keeps quiet in company');
    }
    feed({ t: 'board', board: board({ focus: { view: 'messages', at: Date.now() / 1000 } }) });
    assert.equal(c.window.TiemaRooms.room, 'messages', 'a clicked notice opens the messages');
    await c.click(c.$('go-chat'));
    feed({ t: 'board', board: board({ chat: [{ id: 5, who: 'you', text: 'open the calculator', at: new Date().toISOString(), channel: 'voice' }] }) });
    assert(c.$('logpad').textContent.includes('open the calculator'));
    feed({ t: 'board', board: board({ chat: [{ id: 6, who: 'you', text: 'typed here', at: '', channel: 'console' }, { id: 7, who: 'her', text: 'said aloud', at: '', channel: 'voice' }] }) });
    assert(c.$('logpad').textContent.includes('said aloud') && !c.$('logpad').textContent.includes('typed here'));
    feed({ t: 'board', board: board() }); await c.click(c.$('go-messages')); feed({ t: 'board', board: board() });
    // the two threads that belong to no guest: him and her, and what went out in his name
    const own = { mine: [{ who: 'you', text: 'third chapati', at: now - 50, where: 'voice' }, { who: 'her', text: 'third?', at: now - 49, where: 'voice' }], says: [{ id: 'ab12', name: 'Amy', place: 'Instagram', text: '3pm works', at: now - 40 }] };
    feed({ t: 'board', board: board({ own }) });
    await c.click(room().querySelectorAll('.person.own')[0]); assert.deepEqual(last('look'), { t: 'look', view: 'messages', person: '0' });
    assert.equal(room().querySelectorAll('.say').length, 2); assert(!room().querySelector('.thread').textContent.includes('hey'), 'no guest in his own thread');
    let mine = room().querySelector('[data-key="mine"]'); mine.value = 'hello you'; mine.dispatchEvent(new c.window.Event('input'));
    mine.form.dispatchEvent(new c.window.Event('submit', { cancelable: true, bubbles: true })); await c.tick(20);
    assert.equal(last('send').text, 'hello you'); assert.equal(room().querySelector('[data-key="mine"]').value, '');
    assert([...room().querySelectorAll('.say.you .words')].pop().textContent === 'hello you', 'his words show at once');
    assert.equal(c.window.TiemaRooms.room, 'messages', 'sending keeps him where he was');
    await c.click(room().querySelectorAll('.person.own')[1]); assert.equal(last('look').person, '1');
    assert.equal(room().querySelector('.say .words').textContent, '3pm works'); assert(room().querySelector('[data-key="tell:ab12"]'));
    sock.onclose(); await c.click(c.$('go-plans')); assert(!room().textContent.includes('Amy'));
    assert.deepEqual(c.errors, []);
    console.log('PASS: rooms draw the board, keep half-written words, send each press once, stay quiet in company');
  } finally { c.close(); }
})().then(() => process.exit(0), (e) => { console.error(e); process.exit(1); });
