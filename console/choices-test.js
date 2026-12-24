/* Starter buttons and her yes/no. Local DOM only, no daemon or model. */
'use strict';
const assert = require('node:assert/strict');
const { load } = require('./harness.js');
(async () => {
  const c = await load();
  const sent = [];
  const replies = { 'text mum': 'To mum (+254700000000) on WhatsApp: "hi" Send it?', yes: 'Sent to mum on WhatsApp.' };
  try {
    assert.equal(c.$('starters').hidden, false);
    c.window.ElariaShell.connect({ name: 't', send: async (t) => { sent.push(t); return { text: replies[t] || 'Is that a question?' }; } });
    await c.type('text mum'); await c.tick(2600);
    assert.equal(c.$('starters').hidden, true);
    let buttons = c.qa('.choices button');
    assert.deepEqual(Array.from(buttons, (b) => b.textContent), ['Yes', 'No']);
    await c.click(buttons[0]); await c.tick(2600);
    assert.deepEqual(sent, ['text mum', 'yes']);
    assert.equal(c.qa('.choices').length, 0, 'an answered question must not stay clickable');
    await c.type('hello'); await c.tick(2600);
    assert.equal(c.qa('.choices').length, 0, 'an ordinary question gets no yes/no');
    assert.deepEqual(c.errors, []);
    console.log('PASS: starters, one yes, no stale choices');
  } finally { c.close(); }
})().then(() => process.exit(0), (error) => { console.error(error); process.exit(1); });
