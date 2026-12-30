'use strict';
// The same command again, while the first still runs or answers late.
const test = require('node:test'), assert = require('node:assert'), Module = require('module'), load = Module._load;
Module._load = (n, ...r) => (n === 'vscode' ? { window: {}, workspace: {}, commands: {} } : load(n, ...r));
const { Commands } = require('../src/commands.js'), { Session } = require('../src/session.js');
function desk() {
  const s = new Session('/w', () => {}), sent = [], open = []; s.id = 's1'; s.setup = () => {};
  const host = { active: s, folder: '/w', refresh() {}, async open() {}, client: { request: (m, p) => { sent.push(p); return p.stop ? Promise.resolve({}) : new Promise((ok) => open.push(ok)); } } };
  return { s, sent, open, c: new Commands(host) };
}
test('the answer of the first one is not lost when the same command is typed again while it runs', async () => {
  const { s, c, open } = desk();
  const one = c.swax(s, '/subagent find the bug', 80), two = c.swax(s, '/subagent find the bug', 80);
  c.heard(s, { kind: 'command', id: 'c1', text: 'REPORT ONE' }); open[0]({}); await one; open[1]({}); await two;
  assert.match(JSON.stringify(s.log), /REPORT ONE/);
});
test('the first one keeps its block, and so its Stop', async () => {
  const { s, c, sent } = desk();
  c.swax(s, '/subagent find the bug', 80); c.swax(s, '/subagent find the bug', 80); await null;
  assert.ok(s.log.some((e) => e.id === 'c1') || sent.some((p) => p.stop === 'c1'), JSON.stringify({ log: s.log, sent }));
});
test('commands that differ in upper and lower case are two commands', async () => {
  const { s, c, open } = desk();
  const a = c.swax(s, '/scratch README', 80); open[0]({}); await a; const b = c.swax(s, '/scratch readme', 80); open[1]({}); await b;
  assert.equal(s.log.filter((e) => e.k === 'cmd').length, 2);
});
test('an answer that comes later is shown, also after the same line was sent again', async () => {
  const { s, c, open } = desk();
  const a = c.swax(s, '/net ask @bob ready?', 80); open[0]({}); await a; const b = c.swax(s, '/net ask @bob ready?', 80); open[1]({}); await b;
  c.heard(s, { kind: 'command', id: 'c1', text: 'bob: yes' });
  assert.match(JSON.stringify(s.log), /bob: yes/);
});
test('close keeps other events', () => {
  const { s, c } = desk(); s.add({ k: 'user', text: 'x' }); s.add({ k: 'tool', id: 't1' }); s.add({ k: 'cmd', id: 'c1', line: '/x' }); s.add({ k: 'cmdout', id: 'c1', d: 'x' });
  c.close('c1'); assert.deepEqual(s.log.map((e) => e.k), ['user', 'tool']); c.close(undefined); assert.equal(s.log.length, 2);
});
for (const how of ['stop', 'close and stop']) test(`${how}: what the command would have done next does not happen`, async () => {
  const { s, c, open } = desk(), did = [];
  Object.assign(c.host, { async run() { did.push('run'); }, async open() { did.push('open'); }, network: { async open() { did.push('page'); } } });
  for (const answer of [{ prompt: 'Review it' }, { open: 's2' }, { page: '' }]) {
    const running = c.swax(s, '/review', 80), { id } = s.log.filter((e) => e.k === 'cmd').at(-1);
    if (how !== 'stop') c.close(id);
    await c.stop(id); open.shift()(answer); await running;
  }
  assert.deepEqual(did, []);
});
