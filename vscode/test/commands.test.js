'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const Module = require('node:module');
const asked = [];
const load = Module._load;
Module._load = function (name, ...rest) { return name === 'vscode' ? { commands: { executeCommand: async (...a) => { asked.push(a); } } } : load.call(this, name, ...rest); };
const { Commands, route } = require('../src/commands.js');
const { Session } = require('../src/session.js');
const L = require('../media/lib.js');

test('a line is a command only when it starts with one', () => {
  for (const line of ['hello', 'a /status', '/usr/bin/env', '/ status', '// note', '/src/app.py is wrong']) assert.equal(route(line), null, line);
  for (const line of ['/status', ' /STATUS ', '/diff --stat', '/to bob look at\nthis']) assert.deepEqual(route(line), { do: 'swax' }, line);
});
test('what the editor does itself never goes to swax, and the rest always does', () => {
  const does = (line) => { const r = route(line); return [r.do, r.what || r.id || r.find || r.text || r.keep || r.act || ''].join(' ').trim(); };
  const want = {
    '/new': 'new', '/clear': 'new', '/exit': 'exit', '/quit': 'exit', '/help': 'show commands', '/?': 'show commands', '/history': 'show history', '/resume': 'show history', '/resume latest': 'swax',
    '/model': 'usedModel', '/model anthropic:claude-x': 'model anthropic:claude-x', '/model list': 'show models', '/list free': 'show models', '/provider': 'providers', '/connect': 'providers', '/provider list': 'swax',
    '/provider test groq': 'provider groq', '/permissions': 'swax', '/permissions plan': 'swax', '/permissions yolo': 'yolo', '/mode plan': 'mode plan', '/mode': 'show modes', '/compact keep the plan': 'compact keep the plan',
    '/mask': 'show mask', '/effort': 'show effort', '/sandbox': 'show sandbox', '/sandbox docker': 'swax', '/effort high': 'swax', '/cache 5m': 'cache 5m', '/cache 1h': 'cache 1h', '/cache soon': 'about Choose how long the provider keeps the prompt: /cache [5m | 1h | automatic]', '/find': 'find', '/find login code': 'find login code', '/find status': 'swax', '/find status page': 'find status page', '/find setup': 'findSetup',
    '/net': 'show network', '/net on omar': 'swax', '/chat': 'show network', '/chat @bob hi': 'swax', '/verbose': 'show verbose', '/usage': 'show usage', '/review --describe': 'swax', '/spawn bob --worktree': 'swax',
    '/artifact list': 'swax', '/artifacts open pr': 'swax', '/channels status': 'swax', '/channel pair telegram K7M9P2': 'swax', '/hooks list': 'swax', '/team status': 'swax', '/workflows list': 'swax', '/peers': 'swax', '/bg fix tests': 'swax',
  };
  for (const [line, answer] of Object.entries(want)) assert.equal(does(line), answer, line);
  assert.equal(route('/mask on').on, true); assert.equal(route('/mask off').on, false); assert.equal(route('/mask').on, undefined); assert.equal(route('/mask maybe').do, 'about');
});

/** An extension with a swax that answers `answer`. */
function host(answer = {}) {
  const s = new Session('/w', () => {}); s.id = 's1'; s.usage = {}; s.setup = () => {};
  const h = { active: s, sent: [], ran: [], opened: [], post() {}, refresh() {}, async run(chat, m) { h.ran.push(m); }, async open(id) { h.opened.push(id); }, stop() { h.stopped = true; },
    network: { async open(friend) { h.friend = friend; } }, providers: { async act() { return false; }, async open() { h.asked = true; } },
    client: { async request(method, params) { h.sent.push([method, params]); if (answer.before) answer.before(s, params); if (answer.fails) throw new Error(answer.fails); return answer; } } };
  h.commands = new Commands(h);
  return h;
}

test('a command shows its line, its output and its end', async () => {
  const h = host({ before: (s, p) => { h.commands.heard(s, { kind: 'command', id: p.id, text: 'a' }); h.commands.heard(s, { kind: 'command', id: p.id, text: 'b' }); } });
  await h.commands.run('/status', 44);
  assert.deepEqual(h.active.log.map((e) => [e.k, e.line || e.d || '']), [['cmd', '/status'], ['cmdout', 'ab'], ['cmdend', '']]);
  assert.deepEqual([h.sent[0][0], h.sent[0][1].text, h.sent[0][1].columns], ['_swax/command', '/status', 44]);
});
test('a failure is shown in the block and does not stay open', async () => {
  const h = host({ fails: 'swax stopped' });
  await h.commands.run('/tools', 80);
  assert.match(h.active.log[1].d, /swax stopped/); assert.equal(h.active.log[2].k, 'cmdend');
});
test('a key after the command is neither shown nor sent', async () => {
  for (const line of ['/provider connect groq gsk_secret', '/connect groq gsk_secret', '/key groq gsk_secret']) {
    const h = host();
    await h.commands.run(line, 80);
    assert.ok(!JSON.stringify([h.active.log, h.sent]).includes('gsk_secret'), line);
    assert.equal(h.sent.length, 1, line);
  }
});
test('a command can start a turn, open a chat or open a friend', async () => {
  let h = host({ prompt: 'long text for the model' });
  await h.commands.run('/followup run the tests', 80);
  assert.deepEqual([h.ran[0].text, h.ran[0].blocks[0].text, h.ran[0].hidden], ['/followup run the tests', 'long text for the model', false]);
  h = host({ prompt: 'x', before: (s, p) => h.commands.heard(s, { kind: 'command', id: p.id, text: 'Starting…' }) });
  await h.commands.run('/review', 80);
  assert.equal(h.ran[0].hidden, true);                          // the block already says what runs
  h = host({ prompt: 'x' }); h.active.busy = true;
  await h.commands.run('/followup later', 80);
  assert.deepEqual([h.ran.length, h.active.queue.length], [0, 1]);
  h = host({ open: 's9' }); await h.commands.run('/resume s9', 80); assert.deepEqual(h.opened, ['s9']);
  h = host({ page: 'bob#1' }); await h.commands.run('/chat @bob', 80); assert.equal(h.friend, 'bob#1');
  assert.equal(h.active.log.at(-1).gone, true);
  h = host({ page: 'bob#1', keep: true }); await h.commands.run('/net ask @bob why?', 80);        // the answer comes into this box
  assert.deepEqual([h.friend, h.active.log.at(-1).gone], ['bob#1', false]);
});
test('/stop stops the turn, and asks swax when nothing runs', async () => {
  const h = host(); h.active.busy = true;
  await h.commands.run('/stop', 80); assert.equal(h.stopped, true); assert.equal(h.sent.length, 0);
  h.active.busy = false; await h.commands.run('/stop', 80); assert.equal(h.sent.length, 1);
});
test('colours, links and control codes of the terminal', () => {
  const style = {}, a = L.ansi('\x1b[1;31mred', style), b = L.ansi(' still\x1b[0m plain \x1b[2K\x1b]8;;http://x\x1b\\see http://127.0.0.1:8787/a.\r\n', style);
  assert.deepEqual(a, [{ t: 'red', c: 'fg1 b' }]);
  assert.deepEqual(b.map((p) => p.t).join(''), ' still plain see http://127.0.0.1:8787/a.\r\n');
  assert.equal(b[0].c, 'fg1 b'); assert.equal(b.find((p) => p.href).href, 'http://127.0.0.1:8787/a');
  assert.deepEqual(L.ansi('\x1b[38;2;1;2;3mx\x1b[92my'), [{ t: 'x', c: '' }, { t: 'y', c: 'fg10' }]);
});

test('re-running the same command replaces its previous block in the log while keeping other commands', async () => {
  let n = 0;
  const h = host({ before: (s, p) => { h.commands.heard(s, { kind: 'command', id: p.id, text: `run-${++n}` }); } });
  await h.commands.run('/sessions', 80);
  await h.commands.run('/status', 80);
  await h.commands.run(' /SESSIONS ', 80);
  assert.deepEqual(
    h.active.log.map((e) => [e.k, e.line || e.d || '']),
    [['cmd', '/status'], ['cmdout', 'run-2'], ['cmdend', ''], ['cmd', '/SESSIONS'], ['cmdout', 'run-3'], ['cmdend', '']],
  );
});

test('closing a command result removes all of its events from the log and ignores late chunks', async () => {
  const h = host({ before: (s, p) => { h.commands.heard(s, { kind: 'command', id: p.id, text: 'hello' }); } });
  await h.commands.run('/sessions', 80);
  await h.commands.run('/status', 80);
  const sessionsId = h.active.log.find((e) => e.k === 'cmd' && e.line === '/sessions').id;
  h.commands.close(sessionsId);
  h.commands.heard(h.active, { kind: 'command', id: sessionsId, text: 'late chunk' });
  assert.deepEqual(
    h.active.log.map((e) => [e.k, e.line || e.d || '']),
    [['cmd', '/status'], ['cmdout', 'hello'], ['cmdend', '']],
  );
});
