// Opening a saved chat takes some seconds. What the user writes in that time is for that chat.
'use strict';
const test = require('node:test'), assert = require('node:assert'), Module = require('node:module');
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? { window: {}, workspace: { getConfiguration: () => ({ get: () => true }) }, commands: {} } : load(name, ...rest));
const { Swax } = require('../src/extension.js');
const { Session } = require('../src/session.js');

function make() {
  const h = Object.create(Swax.prototype), now = new Session('/w', () => {}), went = [];
  now.id = 'new'; let done;
  Object.assign(h, { active: now, folder: '/w', sessions: new Map([['new', now]]), refresh() {}, post() {}, askEffort() {}, makeSession: () => new Session('/w', () => {}), keepAccess: async () => {},
    send: async (m) => { went.push([h.active.id, m.text]); }, commands: { run: async (line) => { went.push([h.active.id, line]); } } });
  h.client = { request: (method) => { assert.equal(method, 'session/load'); h.loads = (h.loads || 0) + 1; return new Promise((ok, no) => { done = { ok, no }; }); } };
  return { h, went, done: () => done, view: { web: { postMessage() {} } } };
}
const later = () => new Promise((r) => setImmediate(r));

test('a message and a command written meanwhile go to the opened chat', async () => {
  const t = make(), opened = t.h.open('old');
  assert.ok(t.h.opening);
  const a = t.h.receive(t.view, { t: 'send', text: 'go on' }), b = t.h.receive(t.view, { t: 'command', line: '/todos' });
  await later(); assert.deepEqual(t.went, []);
  t.done().ok({}); await Promise.all([opened, a, b]);
  assert.deepEqual(t.went, [['old', 'go on'], ['old', '/todos']]); assert.equal(t.h.opening, null);
});

test('opened twice, it is loaded once and is never shown half', async () => {
  const t = make(), one = t.h.open('old'), two = t.h.open('old');
  await later(); assert.equal(t.h.active.id, 'new');
  t.done().ok({}); await Promise.all([one, two]);
  assert.equal(t.h.loads, 1); assert.equal(t.h.active.id, 'old'); assert.equal(t.h.active.loading, false); assert.equal(t.h.opening, null);
});

test('when it can\'t be opened, the message goes to the chat that is on the screen', async () => {
  const t = make(), opened = t.h.open('old'), a = t.h.receive(t.view, { t: 'send', text: 'hello' });
  t.done().no(new Error('gone')); await assert.rejects(opened, /gone/); await a;
  assert.deepEqual(t.went, [['new', 'hello']]);
});
