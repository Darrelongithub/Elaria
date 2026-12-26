/*
 * The tabs of the console: messages, activity, plans, work, knows, settings. Chat is shell.js, as it was.
 *
 * Everything drawn here comes from one frame, the board, which the daemon sends when something
 * changes. Words people wrote are only ever set as text, never as markup. A button sends one
 * action and waits for what the daemon says happened; nothing is shown as done before that.
 */
(() => {
  'use strict';
  const S = window.ElariaShell;
  const $ = (id) => document.getElementById(id);
  const h = (tag, cls, ...kids) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    kids.flat().forEach((k) => { if (k != null && k !== false) e.append(k); });
    return e;
  };
  const NAMES = { chat: 'chat', messages: 'messages', activity: 'activity', plans: 'plans', work: 'work', knows: 'knows', settings: 'settings' };
  const ROOMS = Object.keys(NAMES);

  let board = null, room = 'chat', person = '', find = '', only = 'all', holding = false, sure = 0, focusSeen = 0;
  const drafts = new Map(), busyKeys = new Set();
  let seen = {};
  try { seen = JSON.parse(localStorage.getItem('tiema.seen') || '{}') || {}; } catch (e) { seen = {}; }

  /* ---- words ---- */
  const secs = () => Date.now() / 1000;
  function ago(t) {
    if (!t) return '';
    const s = secs() - t;
    if (s < 60) return 'just now';
    if (s < 3600) return Math.floor(s / 60) + ' min ago';
    if (s < 86400 && new Date(t * 1000).getDate() === new Date().getDate()) return clock(t);
    return new Date(t * 1000).toLocaleDateString([], s < 6 * 86400 ? { weekday: 'long' } : { day: 'numeric', month: 'short' });
  }
  const clock = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  function brief(t) {
    const s = secs() - t;
    if (s < 60) return 'now';
    if (s < 3600) return Math.floor(s / 60) + 'm';
    if (s < 86400) return Math.floor(s / 3600) + 'h';
    return new Date(t * 1000).toLocaleDateString([], s < 6 * 86400 ? { weekday: 'short' } : { day: 'numeric', month: 'short' });
  }
  function until(t) {
    const s = t - secs();
    if (s < 60) return 'now';
    if (s < 3600) return 'in ' + Math.round(s / 60) + ' min';
    if (s < 6 * 3600) { const m = Math.round(s / 60); return 'in ' + Math.floor(m / 60) + 'h' + (m % 60 ? ' ' + (m % 60) + 'm' : ''); }
    const d = day(t);
    return d === 'Today' ? clock(t) : (d === 'Tomorrow' ? 'tomorrow' : new Date(t * 1000).toLocaleDateString([], { weekday: 'short', day: 'numeric' })) + ' ' + clock(t);
  }
  function day(t) {
    const d = new Date(t * 1000), a = new Date(); a.setHours(0, 0, 0, 0);
    const n = Math.floor((d.getTime() - a.getTime()) / 86400000);
    return n <= 0 ? 'Today' : n === 1 ? 'Tomorrow' : d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' });
  }
  const live = (fn, t) => { const e = h('time', '', fn(t)); e._tick = () => { e.textContent = fn(t); }; return e; };
  const nameOf = (p) => p.name || 'someone new';
  const people = () => (board && board.people) || [];
  const asking = () => people().filter((p) => p.asks.length);
  const unread = (p) => p.last && p.last.who === 'them' && p.at > (seen[p.id] || 0);

  /* ---- pieces ---- */
  const via = (p) => h('span', 'via ' + p.place.toLowerCase(), p.place.toLowerCase());
  function button(label, cls, fn) {
    const b = h('button', cls || 'act', label); b.type = 'button'; b.addEventListener('click', fn); return b;
  }
  async function act(key, what, on, text) {
    if (busyKeys.has(key)) return false;
    busyKeys.add(key); draw(true);
    let got = { done: false, say: 'She isn’t connected right now.' };
    try { got = await S.act(what, String(on), text || ''); } catch (e) { got.say = (e && e.message) || got.say; }
    busyKeys.delete(key);
    if (got.done) drafts.delete(key);
    if (got.say) S.notify({ text: got.say, log: false });
    draw(true);
    return got.done;
  }
  /* A field that keeps what is half-written when the room is drawn again. */
  function field(key, hint, go, label) {
    const f = h('form', 'field'), i = h('input'), waiting = busyKeys.has(key);
    i.type = 'text'; i.placeholder = hint; i.value = drafts.get(key) || ''; i.dataset.key = key; i.disabled = waiting;
    i.setAttribute('aria-label', hint); i.autocomplete = 'off'; i.maxLength = 1000;
    i.addEventListener('input', () => drafts.set(key, i.value));
    const b = h('button', 'go', waiting ? 'sending…' : label || 'send'); b.type = 'submit'; b.disabled = waiting;
    f.append(i, b);
    f.addEventListener('submit', (e) => { e.preventDefault(); const v = i.value.trim(); if (v) go(v); });
    return f;
  }
  const answer = (p, label) => field('tell:' + p.id, 'answer ' + (p.name.split(' ')[0] || 'them') + '…', (v) => act('tell:' + p.id, 'tell', p.id, v), label);
  const title = (path, words) => h('header', 'whereat', h('b', '', '~/' + path), h('span', '', words));
  const group = (name, ...kids) => h('section', 'group', h('h3', '', name), ...kids);
  const quiet = (...words) => h('p', 'quiet', ...words);
  const say = (text) => S.ask(text);

  /* ---- rows ---- */
  function reminderRow(r) {
    const key = 'drop:' + r.id;
    return h('li', 'line' + (r.due < secs() + 900 ? ' soon' : ''), live(until, r.due), h('span', 'mid', r.text, r.every ? h('em', '', 'repeats') : null),
      button('cancel', 'tiny', () => act(key, 'drop_reminder', r.id)));
  }
  function jobRow(j) {
    return h('li', 'job', h('span', 'pulse' + (j.waiting ? ' wait' : '')), h('div', 'mid', h('b', '', j.said), h('small', '', j.doing + ' · since ' + clock(j.began))),
      button('stop', 'tiny', () => act('stop:' + j.number, 'stop_job', j.number)));
  }
  function doneRow(d) {
    return h('li', 'job', h('span', 'pulse done'), h('div', 'mid', h('b', '', d.said),
      h('small', '', live(ago, d.at), d.files.length ? ' · ' + d.files.join(', ') + (d.more ? ' and ' + d.more + ' more' : '') : ' · no files')),
      button('open', 'tiny', () => act('open:' + d.id, 'open_job', d.id)));
  }
  function listBox(name, items, most) {
    const box = h('ul', 'ticks');
    items.slice(0, most).forEach((item) => {
      const b = button('', 'tick', () => act('tick:' + name + item, 'tick', name, item)); b.setAttribute('aria-label', 'Tick off ' + item);
      box.append(h('li', '', b, h('span', '', item)));
    });
    if (items.length > most) box.append(h('li', 'quiet', items.length - most + ' more'));
    return box;
  }
  /* ---- messages ---- */
  function personRow(p) {
    const b = button('', 'person' + (p.asks.length || unread(p) ? ' new' : ''), () => { person = p.id; go('messages'); });
    if (p.id === person) b.setAttribute('aria-current', 'true');
    b.append(h('span', 'top', h('b', '', nameOf(p)), p.asks.length ? h('i', 'count', String(p.asks.length)) : live(brief, p.at)),
      h('span', 'last', via(p), p.last ? ' ' + ({ her: 'tiema: ', you: 'you: ' }[p.last.who] || '') + p.last.text : ''));
    return b;
  }
  /* Two threads that belong to no guest: you and her, and what went out in your name. */
  const MINE = '0', SAYS = '1';
  let naming = '', sendTo = '', fresh = null;                // fresh: just sent, not on the board yet
  function ownRow(id, name, mark, last) {
    const b = button('', 'person own', () => { person = id; go('messages'); });
    if (id === person) b.setAttribute('aria-current', 'true');
    b.append(h('span', 'top', h('b', '', name), last ? live(brief, last.at) : null), h('span', 'last', h('span', 'via', mark), last ? ' ' + last.text : ' nothing yet'));
    return b;
  }
  function talkOf(rows, draw1, none) {
    const talk = h('div', 'talk'); let last = '';
    rows.forEach((t) => { const d = t.at ? day(t.at) : ''; if (d && d !== last) { talk.append(h('p', 'when', '— ' + d.toLowerCase() + ' —')); last = d; } talk.append(draw1(t)); });
    if (!rows.length) talk.append(quiet(none));
    return talk;
  }
  function mine(rows) {
    const box = h('div', 'thread', h('header', 'who-is', h('b', '', 'you and tiema'), h('span', 'quiet', 'only the two of you, by voice, here or on your phone')));
    if (fresh && (rows.some((t) => t.who === 'you' && t.at >= fresh.at - 2 && t.text === fresh.text.replace(/\s+/g, ' ').slice(0, t.text.length)) || secs() - fresh.at > 120)) fresh = null;
    const shown = fresh ? [...rows, fresh] : rows, open = shown.length && shown[shown.length - 1].who === 'you' && secs() - shown[shown.length - 1].at < 60;
    box.append(talkOf(open ? [...shown, { who: 'her', text: '…', at: secs(), where: '' }] : shown, (t) => h('div', 'say ' + t.who, h('p', 'top', h('b', '', t.who === 'her' ? 'tiema' : 'you'), h('time', '', clock(t.at)), t.where ? h('span', 'via ' + t.where, t.where) : null), h('p', 'words', t.text)), 'Nothing yet. Say something.'));
    box.append(h('footer', 'reply', field('mine', 'message tiema…', (v) => {
      const at = secs();
      if (!S.tell(v)) return;                    // still on the last one: the words stay in the box
      fresh = { who: 'you', text: v, at, where: 'console' }; drafts.delete('mine'); draw(true);
    })));
    return box;
  }
  function says(rows) {
    const box = h('div', 'thread', h('header', 'who-is', h('b', '', board.owner.toLowerCase() + ' says'), h('span', 'quiet', 'everything she passed on in your name')));
    box.append(talkOf(rows, (t) => { const to = button('to ' + nameOf(t), 'tiny', () => { person = t.id; go('messages'); });
      return h('div', 'say you', h('p', 'top', h('b', '', board.owner.toLowerCase() + ' says'), h('time', '', clock(t.at)), via(t), to), h('p', 'words', t.text)); }, 'Nothing yet. Answer someone and it shows up here.'));
    const folk = people(), foot = h('footer', 'reply');
    if (folk.length) {
      if (!folk.some((p) => p.id === sendTo)) sendTo = (asking()[0] || folk[0]).id;
      foot.append(h('div', 'ideas', h('span', 'quiet', 'to'), folk.slice(0, 8).map((p) => { const b = button(nameOf(p), 'idea', () => { sendTo = p.id; draw(true); }); b.setAttribute('aria-pressed', String(p.id === sendTo)); return b; })));
      foot.append(answer(folk.find((p) => p.id === sendTo)), h('p', 'fine', 'sent as “' + board.owner + ' says: …”'));
    } else foot.append(h('p', 'fine', 'nobody has written yet, so there is nobody to answer'));
    box.append(foot);
    return box;
  }
  const QUICK = ['Yes, that works', 'I can’t make it, another day?', 'I’ll text you myself later'];
  function thread(p) {
    const box = h('div', 'thread');
    if (naming === p.id) {
      box.append(h('header', 'who-is naming', field('name:' + p.id, 'your name for ' + nameOf(p) + '…', async (v) => { if (await act('name:' + p.id, 'name', p.id, v)) { naming = ''; draw(true); } }, 'save'),
        button('cancel', 'tiny', () => { naming = ''; drafts.delete('name:' + p.id); draw(true); })));
    } else box.append(h('header', 'who-is', h('b', '', nameOf(p)), via(p), p.own ? h('span', 'quiet', 'calls themselves ' + p.own) : null,
      button('rename', 'tiny', () => { naming = p.id; draw(true); const i = document.querySelector('[data-key="name:' + p.id + '"]'); if (i) i.focus(); }), p.notes && p.notes.length ? h('span', 'quiet', p.notes.join(' · ')) : null));
    const talk = h('div', 'talk');
    let last = '';
    (p.turns || []).forEach((t) => {
      const d = t.at ? day(t.at) : '';
      if (d && d !== last) { talk.append(h('p', 'when', '— ' + d.toLowerCase() + ' —')); last = d; }
      talk.append(h('div', 'say ' + t.who, h('p', 'top', h('b', '', t.who === 'them' ? nameOf(p) : t.who === 'her' ? 'tiema' : 'you'), t.at ? h('time', '', clock(t.at)) : null), h('p', 'words', t.text)));
    });
    if (!p.turns) talk.append(quiet('reading…'));
    else if (p.earlier) talk.prepend(quiet('older messages are kept, but too many to show at once'));
    box.append(talk);
    const foot = h('footer', 'reply');
    if (p.asks.length) {
      foot.append(h('div', 'asked', h('div', 'mid', h('b', '', 'waiting on you'), p.asks.map((a) => h('p', '', a.text))),
        button('clear', 'tiny', () => act('settle:' + p.id, 'settle', p.id))));
      foot.append(h('div', 'ideas', QUICK.map((t) => button(t, 'idea', () => { drafts.set('tell:' + p.id, t); draw(true); const i = document.querySelector('[data-key="tell:' + p.id + '"]'); if (i) i.focus(); }))));
    }
    foot.append(answer(p), h('p', 'fine', 'sent as “' + board.owner + ' says: …”'));
    box.append(foot);
    return box;
  }
  function messages(box) {
    const rows = people();
    const own = board.own || { mine: [], says: [] };
    if (person !== MINE && person !== SAYS && !rows.some((p) => p.id === person)) { person = asking().length ? asking()[0].id : MINE; look(); }
    const p = rows.find((x) => x.id === person);
    if (p && p.at > (seen[p.id] || 0) && document.hasFocus()) {
      seen[p.id] = p.at;
      try { localStorage.setItem('tiema.seen', JSON.stringify(seen)); } catch (e) { /* storage blocked */ }
    }
    box.append(h('div', 'inbox', h('div', 'folk', ownRow(MINE, 'you and tiema', 'private', own.mine[own.mine.length - 1]), ownRow(SAYS, board.owner.toLowerCase() + ' says', 'sent', own.says[own.says.length - 1]), h('p', 'when', '— people —'), rows.length ? null : quiet('nobody has written yet'), [...asking(), ...rows.filter((x) => !x.asks.length)].map(personRow)), person === MINE ? mine(own.mine) : person === SAYS ? says(own.says) : thread(p)));
  }
  const empty = (name, words) => h('div', 'empty', h('b', '', name), h('p', '', words));

  /* ---- activity ---- */
  function activity(box) {
    box.append(title('activity', 'everything that happened, newest at the bottom'));
    const rows = board.happened, bar = h('div', 'filters'), kinds = [...new Set((rows || []).map((r) => r.where))];
    if (!rows) { box.append(quiet('reading…')); return; }
    ['all', ...kinds].forEach((k) => { const b = button(k, 'tiny' + (k === only ? ' on' : ''), () => { only = k; draw(true); }); b.setAttribute('aria-pressed', String(k === only)); bar.append(b); });
    box.append(bar);
    const log = h('div', 'happened'); let last = '';
    rows.filter((r) => only === 'all' || r.where === only).forEach((r) => {
      const d = day(r.at) === 'Today' ? 'today' : new Date(r.at * 1000).toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' }).toLowerCase();
      if (d !== last) { log.append(h('p', 'when', '— ' + d + ' —')); last = d; }
      const row = h('p', 'did', h('time', '', clock(r.at)), h('span', 'via ' + r.where, r.where), h('b', r.who.startsWith('tiema') ? 'her' : r.who.startsWith('you') ? 'me' : 'them', r.who), h('span', 'mid', r.text));
      if (r.id) { row.classList.add('link'); row.title = 'open this conversation'; row.addEventListener('click', () => { person = r.id; go('messages'); }); }
      log.append(row);
    });
    if (!log.children.length) log.append(quiet('nothing yet.'));
    box.append(log);
  }

  /* ---- plans ---- */
  function plans(box) {
    box.append(title('plans', 'reminders and lists'));
    box.append(field('remind', 'remind me to… at…', (v) => { drafts.delete('remind'); say(/^\s*remind/i.test(v) ? v : 'remind me to ' + v); }, 'add'));
    const days = new Map();
    board.reminders.forEach((r) => { const d = day(r.due); days.set(d, [...(days.get(d) || []), r]); });
    days.forEach((rows, d) => box.append(group(d.toLowerCase(), h('ul', 'lines', rows.map(reminderRow)))));
    if (!days.size) box.append(quiet('no reminders set. type one above, or just tell her.'));
    Object.entries(board.lists).forEach(([name, items]) => box.append(group(name === 'notes' ? 'notes' : name + ' list', listBox(name, items, 40),
      name === 'notes' ? null : field('add:' + name, 'add to ' + name + '…', (v) => act('add:' + name, 'add', name, v), 'add'))));
    if (!Object.keys(board.lists).length) box.append(quiet('no lists yet. try “add milk to my shopping list”.'));
  }

  /* ---- work ---- */
  function work(box) {
    box.append(title('work', 'what she is doing, and what she finished'));
    box.append(field('job', 'give her a job: research, build a page, write something…', (v) => { drafts.delete('job'); say(v); }, 'start'));
    box.append(group('running', board.jobs.length ? h('ul', 'jobs', board.jobs.map(jobRow)) : quiet('nothing running.')));
    const done = board.done || [];
    box.append(group('finished', done.length ? h('ul', 'jobs', done.map(doneRow)) : quiet('nothing finished yet.')));
  }

  /* ---- knows ---- */
  const KINDS = { profile: 'about you', preference: 'what you like', commitment: 'what you said you’d do', relationship: 'your people' };
  function knows(box) {
    box.append(title('knows', ((board.counts && board.counts.facts) || 0) + ' things she remembers about you'));
    const search = field('find', 'search…', () => {}, 'search'), i = search.querySelector('input');
    i.value = find; i.addEventListener('input', () => { find = i.value; draw(true); });
    box.append(search);
    if (!board.facts) { box.append(quiet('reading…')); return; }
    const q = find.trim().toLowerCase(), kinds = new Map();
    board.facts.filter((f) => !q || f.text.toLowerCase().includes(q)).forEach((f) => { const k = KINDS[f.kind] || 'other'; kinds.set(k, [...(kinds.get(k) || []), f]); });
    kinds.forEach((rows, k) => box.append(group(k, h('ul', 'lines facts', rows.map((f) => h('li', 'line', h('span', 'mid', f.text),
      button(sure === f.id ? 'sure? forget it' : 'forget', 'tiny' + (sure === f.id ? ' sure' : ''), () => {
        if (sure === f.id) { sure = 0; act('forget:' + f.id, 'forget', f.id); } else { sure = f.id; draw(true); }
      })))))));
    if (!kinds.size) box.append(quiet(q ? 'nothing about that.' : 'nothing yet. tell her “remember that…”.'));
  }

  /* ---- settings ---- */
  const set = (key, value) => act('set:' + key, 'set', key, String(value));
  function dial(key, name, low, high, min, max, step, words) {
    const v = board.settings[key], e = h('input'), shown = h('output', '', words(v));
    Object.assign(e, { type: 'range', min, max, step, value: v }); e.value = v; e.dataset.key = 'dial:' + key; e.setAttribute('aria-label', name);
    e.addEventListener('pointerdown', () => { holding = true; });
    e.addEventListener('input', () => { shown.textContent = words(+e.value); });
    e.addEventListener('change', () => set(key, e.value));
    return h('div', 'setting', h('label', '', name), h('div', 'dial', h('small', '', low), e, h('small', '', high)), shown);
  }
  function pick(key, name, choices, hint) {
    const now = String(board.settings[key]);
    return h('div', 'setting', h('label', '', name), h('div', 'choice', choices.map(([v, label]) => {
      const b = button(label, 'opt', () => set(key, v)); b.setAttribute('aria-pressed', String(v === now)); return b;
    })), hint ? h('small', 'hint', hint) : null);
  }
  const ONOFF = [['on', 'on'], ['off', 'off']];
  function settings(box) {
    const s = board.settings, n = board.now, dot = (on, name, words) => h('div', 'setting', h('label', '', name), h('span', on ? 'yes' : 'no', words));
    box.append(title('settings', 'changes work straight away and are kept'));
    box.append(group('her voice',
      dial('voice_pitch', 'pitch', 'lower', 'higher', -6, 4, 0.5, (v) => (v > 0 ? '+' : '') + v),
      dial('voice_pace', 'pace', 'slower', 'faster', 0.7, 1.3, 0.02, (v) => Math.round(v * 100) + '%'),
      h('div', 'setting', h('label', '', ''), h('div', 'choice', button('▸ hear her', 'opt', () => act('hear', 'hear', 'voice')),
        button('as she was made', 'opt', async () => { await set('voice_pitch', 0); await set('voice_pace', 1); })))));
    const blunt = s.candour <= 0.4 ? '0.3' : s.candour >= 0.9 ? '1' : '0.7';
    box.append(group('how she talks',
      h('div', 'setting', h('label', '', 'honesty'), h('div', 'choice', [['0.3', 'gentle'], ['0.7', 'honest'], ['1', 'blunt']].map(([v, label]) => {
        const b = button(label, 'opt', () => set('candour', v)); b.setAttribute('aria-pressed', String(v === blunt)); return b; }))),
      pick('verbosity', 'answers', [['quiet', 'short'], ['normal', 'normal'], ['chatty', 'talkative']])));
    box.append(group('right now',
      pick('wake', 'listen for her name', ONOFF), pick('quiet', 'class mode', ONOFF, 'silent, nothing spoken'),
      pick('company', 'someone is with me', ONOFF, 'she keeps private things to herself')));
    box.append(group('connected', dot(n.lock, 'voice lock', n.lock ? 'on, only your voice (F2)' : 'off, any voice (F2)'),
      dot(n.whatsapp, 'whatsapp', n.whatsapp ? 'on' : 'off'),
      dot(n.instagram, 'instagram', n.instagram ? 'on' : 'not connected: run “assist instagram connect”')));
  }

  /* ---- drawing ---- */
  const DRAW = { messages, activity, plans, work, knows, settings };
  let drawn = '';
  function draw(force) {
    const asks = board ? board.counts.asks : 0;
    ROOMS.forEach((r) => {
      const b = $('go-' + r); b.setAttribute('aria-current', r === room ? 'page' : 'false');
      const n = r === 'messages' ? asks : r === 'work' && board ? board.counts.jobs : 0;
      const c = b.querySelector('.count'); c.textContent = n || ''; c.hidden = !n;
    });
    const wake = board && board.settings ? board.settings.wake : '', on = wake === 'on', e = $('ears');
    e.hidden = !wake; e.setAttribute('aria-pressed', String(on)); e.textContent = on ? '● listening' : '○ ears off';
    e.title = on ? 'Click to stop her answering to her name. It stays off until you turn it back on.' : 'Click to have her answer to her name again.';
    waiting();
    if (room === 'chat') { if (board && board.chat) S.history(board.chat); return; }
    const fresh = room + person + JSON.stringify(board);
    if (!force && fresh === drawn) return;
    const old = document.activeElement, key = old && old.dataset ? old.dataset.key : '';
    if (holding) return;                       // a slider in the hand stays where it is
    const at = key ? [old.selectionStart, old.selectionEnd] : null;
    const stage = $('room'), top = stage.scrollTop, same = stage.dataset.room === room + person;
    const talked = stage.querySelector('.talk'), low = !talked || talked.scrollHeight - talked.scrollTop - talked.clientHeight < 60, was = talked ? talked.scrollTop : 0;
    const box = h('div', 'in-room ' + room + (same ? ' still' : ''));
    if (!board || (board.private && room !== 'settings')) box.append(empty(board ? 'not while someone is with you' : 'not connected', board ? 'Tell her “I’m alone”, or switch it off in settings, and this opens again.' : 'This fills in as soon as she is back.'));
    else DRAW[room](box);
    stage.replaceChildren(box); stage.dataset.room = room + person; stage.scrollTop = same ? top : 0; drawn = fresh;
    const talk = stage.querySelector('.talk'); if (talk) talk.scrollTop = same && !low ? was : talk.scrollHeight;
    if (key) { const i = stage.querySelector('[data-key=' + JSON.stringify(key) + ']'); if (i) { i.focus(); try { i.setSelectionRange(at[0], at[1]); } catch (e) { /* not a text field */ } } }
  }
  /* Over the prompt, on every tab: who is waiting for an answer. */
  function waiting() {
    const line = $('waitline'), rows = asking(), p = rows[0];
    line.hidden = !p || room === 'messages';
    if (line.hidden) return;
    line.replaceChildren(h('b', '', nameOf(p)), via(p), h('span', 'mid', p.asks[p.asks.length - 1].text), h('span', 'open', rows.length > 1 ? '+' + (rows.length - 1) + ' more · answer' : 'answer'));
    line.onclick = () => { person = p.id; go('messages'); };
  }
  const look = () => S.look(room, room === 'messages' ? person : '');
  function go(name) {
    if (!NAMES[name]) return;
    room = name; sure = 0; document.body.dataset.room = name; look(); draw(true);
    if (name === 'chat') { const log = $('log'); log.scrollTop = log.scrollHeight; $('input').focus(); }
  }

  const nav = $('rooms');
  ROOMS.forEach((r, i) => {
    const b = button('', 'rm', () => go(r)); b.id = 'go-' + r; b.title = NAMES[r] + ' (ctrl+alt+' + (i + 1) + ')';
    const c = h('i', 'count'); c.hidden = true;
    b.append(h('span', '', NAMES[r]), c); nav.append(b);
  });
  /* Her ears, on every tab. Off means the name does nothing; typing and the keys still work. */
  const ears = button('', 'ears', () => { if (board && board.settings && board.settings.wake) set('wake', board.settings.wake === 'on' ? 'off' : 'on'); });
  ears.id = 'ears'; nav.append(ears);
  document.addEventListener('keydown', (e) => {
    if (e.ctrlKey && e.altKey && /^Digit[1-7]$/.test(e.code)) { e.preventDefault(); e.stopImmediatePropagation(); go(ROOMS[e.code.slice(5) - 1]); }
  }, true);
  new MutationObserver(() => { document.body.dataset.her = $('orb').dataset.state; }).observe($('orb'), { attributes: true, attributeFilter: ['data-state'] });
  setInterval(() => { if (!document.hidden) document.querySelectorAll('#room time').forEach((t) => t._tick && t._tick()); }, 20000);
  window.addEventListener('pointerup', () => { if (holding) setTimeout(() => { holding = false; draw(); }, 0); });
  window.addEventListener('focus', () => draw());

  S.onBoard((fresh) => {
    const before = board; board = fresh;
    if (fresh && fresh.focus && fresh.focus.at > focusSeen && secs() - fresh.focus.at < 60) {   // the notice was clicked
      focusSeen = fresh.focus.at; person = ''; return go(fresh.focus.view);
    }
    if (before && fresh && !fresh.private && before.people && room !== 'messages') {
      const had = new Map(before.people.map((p) => [p.id, p.asks.map((a) => a.text).join()]));
      const p = asking().find((x) => had.get(x.id) !== x.asks.map((a) => a.text).join());
      if (p) S.notify({ text: nameOf(p) + ': ' + p.asks[p.asks.length - 1].text, log: false, go: () => { person = p.id; go('messages'); } });
    }
    draw();
  });
  window.TiemaRooms = { go, get room() { return room; } };
  go('chat');
})();
