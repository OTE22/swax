// Full access and the Computer button are asked in the chat, and full access asks nothing after that.
'use strict';
const test = require('node:test'), assert = require('node:assert'), Module = require('node:module');
const windows = [];
const window = new Proxy({}, { get: (_, name) => (...a) => { windows.push([name, ...a]); return Promise.resolve(); } });
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? { window, workspace: { getConfiguration: () => ({ get: () => true }) }, commands: {} } : load(name, ...rest));
const { Swax } = require('../src/extension.js');
const { Session } = require('../src/session.js');

const store = () => { const kept = new Map(); return { get: (k) => kept.get(k), update: async (k, v) => { if (v === undefined) kept.delete(k); else kept.set(k, v); } }; };
function chat(id = 's1') {
  const s = new Session('/w', () => {});
  Object.assign(s, { id, modes: ['default', 'auto-edit', 'plan', 'yolo'].map((x) => ({ id: x })), mode: 'default' });
  return s;
}
function make(context = { workspaceState: store(), globalState: store() }) {
  windows.length = 0;
  const h = Object.create(Swax.prototype), s = chat();
  Object.assign(h, { context, active: s, sessions: new Map([[s.id, s]]), sent: [], refresh() {}, post() {}, activate(x) { h.active = x; }, async show() {}, computes: true, computing: false });
  h.client = { request: async (method, p) => { h.sent.push([method, p]); return method === '_swax/computer' ? { on: p.on } : { sessionId: 's2', modes: { availableModes: s.modes, currentModeId: 'default' } }; } };
  return { h, s };
}
const tick = () => new Promise((r) => setImmediate(r));
const card = (s) => s.log.filter((e) => e.k === 'ask' && s.questions.has(e.key)).pop();
const press = async (s, name) => { const c = card(s); s.answer(c.key, c.options.find((o) => o.name.startsWith(name)).id); await tick(); };
const ask = (s, reason, kinds = ['allow_once', 'allow_always', 'reject_once']) => { const said = []; s.ask({ toolCall: { title: 't' }, options: kinds.map((k) => ({ optionId: k, name: k, kind: k })), _meta: { swax: { reason } } }, (r) => said.push(r.outcome.optionId)); return said; };

test('full access is asked in the chat, for this chat or for all', async () => {
  const { h, s } = make();
  let done = h.setMode('yolo'); await tick();
  assert.match(card(s).question, /full access/); assert.match(card(s).note, /still asks before it sends/);
  await press(s, 'No'); await done;
  assert.equal(s.mode, 'default'); assert.deepEqual(h.sent, []);
  done = h.setMode('yolo'); await tick(); await press(s, 'Yes, in this chat'); await done;
  assert.equal(s.mode, 'yolo'); assert.deepEqual(h.sent, [['session/set_mode', { sessionId: 's1', modeId: 'yolo' }]]);
  s.log.push({ k: 'user' }); await h.newChat();
  assert.equal(h.active.id, 's2'); assert.equal(h.active.mode, 'default');              // only that chat
  assert.deepEqual(windows, []);
});

test('full access for every chat of the folder also holds for new chats, until another mode is chosen', async () => {
  const { h, s } = make();
  const done = h.setMode('yolo'); await tick(); await press(s, 'Yes, in every chat'); await done;
  await h.newChat();
  assert.equal(h.active.mode, 'yolo'); assert.deepEqual(h.sent.pop(), ['session/set_mode', { sessionId: 's2', modeId: 'yolo' }]);
  await h.setMode('auto-edit');
  h.active.log.push({ k: 'user' }); await h.newChat();
  assert.equal(h.active.mode, 'default');
});

test('full access answers what is open, but not a risky step or an always-ask rule', async () => {
  const { h, s } = make();
  const normal = ask(s, 'exec tool requires approval'), risky = ask(s, 'it sends', ['allow_once', 'reject_once']), rule = ask(s, "always-ask rule 'bash' requires confirmation");
  const done = h.setMode('yolo'); await tick(); await press(s, 'Yes, in this chat'); await done;
  assert.deepEqual([normal, risky, rule], [['allow_once'], [], []]);
});

test('two clicks ask once, and what is typed or a stopped turn is no yes', async () => {
  const { h, s } = make();
  const first = h.setMode('yolo'), second = h.setMode('yolo'); await second;
  assert.equal(s.questions.size, 1);
  s.answer(card(s).key, '', 'yes do it'); await first;
  assert.equal(s.mode, 'default');
  const third = h.setMode('yolo'); await tick(); s.dropQuestions(); await third;
  assert.equal(s.mode, 'default');
});

test('the Computer button explains itself in the chat, once', async () => {
  const { h, s } = make();
  let done = h.toggleComputer(true); await tick();
  assert.match(card(s).note, /password/); await press(s, 'Not now'); await done;
  assert.equal(h.computing, false);
  done = h.toggleComputer(true); await tick(); await press(s, 'Turn it on'); await done;
  assert.equal(h.computing, true);
  await h.toggleComputer(false); await h.toggleComputer(true);
  assert.equal(h.computing, true); assert.equal(s.questions.size, 0); assert.deepEqual(windows, []);
});

test('Computer that is turned on in a card of the chat shows on the button, and in that chat', () => {
  const { h, s } = make(), other = chat('s2'); let drawn = 0;
  h.sessions.set('s2', other); h.refresh = () => { drawn++; };
  for (const x of [s, other]) x.log.push({ k: 'user' });
  h.heard('_swax/computer', { on: true, sessionId: 's2' });
  assert.equal(h.computing, true); assert.equal(drawn, 1);
  assert.match(other.log.at(-1).text, /^Computer is on/); assert.equal(s.log.length, 1);
});

test('what swax wants Computer for is on the card, and turning it off says that swax will ask', async () => {
  const { h, s } = make(); s.log.push({ k: 'user' });
  h.visible = () => true;
  let said; h.asked('_swax/ask', { sessionId: 's1', toolCallId: 'c', question: 'Turn Computer on?', options: ['Turn it on', 'Not now'], note: 'What for: your mail' }, (r) => { said = r; });
  assert.equal(card(s).note, 'What for: your mail');
  await press(s, 'Turn it on'); assert.deepEqual(said, { answer: 'Turn it on' });
  h.computing = true; await h.toggleComputer(false);
  assert.match(s.log.at(-1).text, /off.*it asks you/);
});
