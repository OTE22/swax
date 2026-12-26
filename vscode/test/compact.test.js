// /compact: the chat says that older messages are being summarized, until that is done or has failed.
'use strict';
const test = require('node:test'), assert = require('node:assert'), Module = require('node:module');
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? { window: {}, workspace: { getConfiguration: () => ({ get: () => true }) }, commands: {} } : load(name, ...rest));
const { Swax } = require('../src/extension.js');
const { Session } = require('../src/session.js');

function make(answer) {
  const h = Object.create(Swax.prototype), s = new Session('/w', () => {}), drawn = [];
  s.id = 's1'; s.add({ k: 'user', text: 'hi', chips: [] });
  Object.assign(h, { active: s, sessions: new Map([[s.id, s]]), refresh: () => drawn.push(Boolean(s.summarizing)), asked: 0 });
  h.client = { request: async () => { h.asked += 1; return answer(h, s); } };
  return { h, s, drawn, notes: () => s.log.filter((e) => e.k === 'note').map((e) => e.text) };
}
const event = (h, p) => h.heard('_swax/event', { sessionId: 's1', ...p });

test('it is shown from the start to the end, and asked for only once', async () => {
  const { h, s, drawn, notes } = make(async () => {
    event(h, { kind: 'compacting', on: true }); assert.ok(s.summarizing);
    await h.compact();
    event(h, { kind: 'compacting', on: false }); event(h, { kind: 'compacted' });
    return { used: 5, size: 100, note: '' };
  });
  await h.compact();
  assert.equal(drawn[0], true); assert.equal(drawn[drawn.length - 1], false);
  assert.equal(h.asked, 1); assert.equal(s.usage.used, 5); assert.deepEqual(notes(), ['Older messages were summarized to make room.']);
});

test('it ends when it fails or there is nothing to do', async () => {
  const failed = make(() => { throw new Error('swax ended'); });
  await assert.rejects(failed.h.compact(), /swax ended/); assert.equal(failed.s.summarizing, 0); assert.equal(failed.drawn.pop(), false);
  const none = make(() => ({ used: 1, size: 2, note: 'nothing old enough to summarize' }));
  await none.h.compact(); assert.equal(none.s.summarizing, 0); assert.match(none.notes()[0], /Not summarized: nothing old/);
  const empty = make(() => ({})); empty.s.log = [];
  await empty.h.compact(); assert.equal(empty.h.asked, 0); assert.deepEqual(empty.notes(), ['Nothing to summarize yet.']);
});

test('while swax works it waits for the next step, says so, and ends with the turn at the latest', async () => {
  const { h, s, notes } = make(() => ({ queued: true, note: '' }));
  s.busy = true; await h.compact();
  assert.equal(s.summarizing, 0); assert.match(notes()[0], /before its next step/);
  event(h, { kind: 'compacting', on: true }); assert.ok(s.summarizing);
  event(h, { kind: 'turn_end', cancelled: true }); assert.equal(s.summarizing, 0);
});
