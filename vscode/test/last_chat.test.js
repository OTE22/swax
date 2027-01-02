// After a reload of the window the chat goes on. It was a new, empty one, and "continue" had nothing to continue.
'use strict';
const test = require('node:test'), assert = require('node:assert'), Module = require('node:module');
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? { window: {}, workspace: { getConfiguration: () => ({ get: () => true }) }, commands: {} } : load(name, ...rest));
const { Swax } = require('../src/extension.js');
const { Session } = require('../src/session.js');

function make(kept, saved, fail) {
  const h = Object.create(Swax.prototype), asked = [], store = new Map(kept ? [['lastChat', kept]] : []);
  Object.assign(h, { active: null, folder: '/w', sessions: new Map(), refresh() {}, post() {}, askEffort() {}, refreshBudget() {}, makeSession: () => new Session('/w', () => {}), keepAccess: async () => {},
    log: { appendLine() {} }, context: { workspaceState: { get: (k) => store.get(k), update: async (k, v) => { store.set(k, v); } } } });
  h.client = { request: async (m, p) => {
    asked.push(m);
    if (m === 'session/list') { if (fail === 'list') throw new Error('no'); return { sessions: saved }; }
    if (m === 'session/load') { if (fail === 'load') throw new Error('damaged'); return {}; }
    return { sessionId: 'fresh' };
  } };
  return { h, asked, store };
}
const ago = (hours) => new Date(Date.now() - hours * 3600e3).toISOString();
const chat = (hours) => [{ sessionId: 'other', updatedAt: ago(0) }, { sessionId: 'a', updatedAt: ago(hours) }];

test('the chat that was open is there again, and says so', async () => {
  const t = make('a', chat(1)); await t.h.firstChat();
  assert.equal(t.h.active.id, 'a'); assert.ok(!t.asked.includes('session/new'));
  assert.match(t.h.active.log.at(-1).text, /last chat.*New Chat/s);
});
for (const [why, kept, saved, fail] of [['never had one', undefined, chat(1)], ['it was empty and not saved', 'b', chat(1)], ['it is from yesterday', 'a', chat(20)],
  ['the list fails', 'a', chat(1), 'list'], ['it is damaged', 'a', chat(1), 'load'], ['its time is unknown', 'a', [{ sessionId: 'a' }]]]) {
  test(`a new chat when ${why}`, async () => {
    const t = make(kept, saved, fail); await t.h.firstChat();
    assert.equal(t.h.active.id, 'fresh'); assert.equal(t.h.active.log.length, 0);
  });
}
test('the chat on the screen is the one that is kept, also a new one', async () => {
  const t = make('a', chat(1)); await t.h.firstChat(); assert.equal(t.store.get('lastChat'), 'a');
  await t.h.newChat(); assert.equal(t.store.get('lastChat'), 'fresh');
});
