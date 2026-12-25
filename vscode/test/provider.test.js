'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const Module = require('node:module');

const said = [], answers = [], boxes = [];         // what the user was told, what they choose next, the input boxes shown
const tell = (text, ...rest) => { said.push(text + ((rest[0] || {}).detail ? ` | ${rest[0].detail}` : '')); return Promise.resolve(answers.shift()); };
const vscode = {
  window: { showInformationMessage: tell, showWarningMessage: tell, withProgress: (_, work) => work(),
    showQuickPick: async (items) => { const want = answers.shift(); return items.find((x) => x.act === want || (x.p && x.p.id === want)); },
    showInputBox: async (o) => { boxes.push(o); return answers.shift(); } },
  ProgressLocation: {}, QuickPickItemKind: { Separator: -1 },
};
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? vscode : load(name, ...rest));
const { Providers, actions } = require('../src/provider.js');

const P = { id: 'groq', name: 'Groq', about: '', state: 'not configured', detail: '', ready: false, needsKey: true, hasKey: false, keyUrl: 'https://x', address: null, saved: false };
function make(p, replies) {
  said.length = answers.length = boxes.length = 0;
  const asked = [], host = { setups: 0, chosen: [], setup() { this.setups++; }, chooseModel(x) { this.chosen.push(x); },
    client: { request: async (_, q) => { asked.push(q); if (q.do === 'list') return { providers: [{ ...P, ...p }] }; const r = replies.shift(); if (r instanceof Error) throw r; return r; } } };
  return { it: new Providers(host), host, asked };
}
const now = (p) => ({ providers: [{ ...P, ...p }] });

test('connecting asks for the key in a password box, and shows the state after the test', async () => {
  const t = make({}, [now({ state: 'connected', ready: true })]);
  answers.push('groq', ' sk-1 ', 'Choose a Model');
  await t.it.open();
  assert.equal(boxes[0].password, true);
  assert.deepEqual(t.asked[1], { do: 'connect', key: 'sk-1', address: '', id: 'groq' });
  assert.deepEqual(said, ['Groq: connected.']);
  assert.ok(!JSON.stringify(said).includes('sk-1'));
  assert.deepEqual(t.host.chosen, ['Groq']);
});

test('a refused key is said, and no model is offered', async () => {
  const t = make({}, [now({ state: 'authentication failed', detail: 'HTTP 401' })]);
  answers.push('groq', 'sk-1');
  await t.it.open();
  assert.deepEqual(said, ['Groq: authentication failed (HTTP 401).']);
  assert.deepEqual(t.host.chosen, []);
});

test('a test that may cost something needs a yes', async () => {
  const ask = { ask: { model: 'm1', free: false }, ...now({ state: 'not tested', ready: true }) };
  const no = make({}, [ask]);
  answers.push('groq', 'sk-1', undefined);
  await no.it.open();
  assert.equal(no.asked.length, 2);
  assert.match(said[0], /can cost a very small amount/);
  const yes = make({}, [ask, now({ state: 'connected' })]);
  answers.push('groq', 'sk-1', 'Test');
  await yes.it.open();
  assert.deepEqual(yes.asked[2], { do: 'test', key: 'sk-1', address: '', id: 'groq', agreed: true, model: 'm1' });
});

test('removing asks first', async () => {
  const mine = { state: 'connected', ready: true, hasKey: true, saved: true };
  const no = make(mine, []);
  answers.push('groq', 'disconnect', undefined);
  await no.it.open();
  assert.equal(no.asked.length, 1);
  const yes = make(mine, [now({})]);
  answers.push('groq', 'disconnect', 'Remove');
  await yes.it.open();
  assert.equal(yes.asked[1].do, 'disconnect');
});

test('an older swax, or none, opens the setup in a terminal', async () => {
  const t = make({}, []);
  t.host.client.request = async () => { throw Object.assign(new Error('method not found'), { code: -32601 }); };
  await t.it.open();
  t.host.client = null;
  await t.it.open();
  assert.equal(t.host.setups, 2);
});

test('what can be done fits the state', () => {
  const names = (p) => actions({ ...P, ...p }).map((a) => a[0]);
  assert.deepEqual(names({}), ['connect']);
  assert.deepEqual(names({ state: 'disabled' }), ['enable', 'disconnect']);
  assert.deepEqual(names({ state: 'authentication failed', saved: true }), ['test', 'refresh', 'usage', 'connect', 'disable', 'disconnect']);
});
