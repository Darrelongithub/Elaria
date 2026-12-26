/* The built shell against the real bootstrap's demands. Both halves used to pass their own
   tests while the live page refused to start, so this one uses the real shell. */
'use strict';
const assert = require('node:assert/strict');
const { load } = require('./harness.js');
const { createConsumer } = require('./bridge-client.js');
(async () => {
  const c = await load();
  const shell = c.window.ElariaShell, sent = [];
  let sock;
  c.window.WebSocket = class { constructor() { sock = this; this.readyState = 1; } send(x) { sent.push(JSON.parse(x)); }
    close() { this.readyState = 3; this.closed = true; } };
  const got = (m) => sock.onmessage({ data: JSON.stringify(m) });
  try {
    assert.equal(shell.configureTransport({ simulate: true }), false);
    assert.equal(shell.configureTransport({ simulate: false }), true);
    const consumer = createConsumer((e) => shell.onDraftEvent(e));
    shell.setState('offline');
    shell.attachSocket('ws://127.0.0.1:8744/elaria?token=x',
      { onFrame: consumer.receive, onDisconnect: consumer.disconnect, sendDraft: consumer.command });
    sock.onopen();
    assert.equal(sent[0].t, 'hello');
    got({ t: 'hello-ok', v: 1, simulate: false, name: 't' });
    assert.equal(shell.state.daemon, true);
    for (const name of ['thinking', 'idle', 'error', 'pending-draft', 'phone-connected']) got({ t: 'state', name });
    assert(!sock.closed);
    got({ event: 'draft.pending', draft: { draft_id: 'd1', state: 'pending', conversation_id: 'c', recipient: 'Sam',
      snippet: '<b>hi</b>', created_at: '2026-12-24T10:00:00Z' } });
    assert.equal(shell.draftState('d1'), 'pending');
    assert(!c.$('body-drafts').querySelector('b b'));
    const approve = c.qa('#body-drafts button').find((b) => /approve/i.test(b.textContent));
    await c.click(approve); await c.tick(50);
    assert.deepEqual(sent.at(-1), { command: 'draft.approve', draft_id: 'd1' });
    assert.equal(shell.draftState('d1'), 'pending', 'only the daemon decides');
    got({ event: 'draft.resolved', draft: { draft_id: 'd1', state: 'sent', outcome: 'ok' } });
    assert.equal(shell.draftState('d1'), 'sent');
    await c.type('open the calculator'); await c.tick(60);
    const turn = sent.at(-1);
    assert.equal(turn.text, 'open the calculator');
    got({ t: 'reply', id: turn.id, text: 'KCalc is open.' }); await c.tick(1800);
    assert(c.$('logpad').textContent.includes('KCalc is open.'));
    got({ t: 'state', name: 'nonsense' });
    assert(sock.closed, 'a frame off contract ends the connection');
    assert.deepEqual(c.errors, []);
    console.log('PASS: bootstrap, states, drafts and a turn through the real shell');
  } finally { c.close(); }
})().then(() => process.exit(0), (e) => { console.error(e); process.exit(1); });
