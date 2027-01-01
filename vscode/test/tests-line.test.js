// What swax saw in the last test run is a line of its own in the chat, and keeps its kind when the chat is drawn.
'use strict';
const test = require('node:test'), assert = require('node:assert'), Module = require('node:module'), fs = require('node:fs'), path = require('node:path');
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? { window: {}, workspace: { getConfiguration: () => ({ get: () => true }) }, commands: {} } : load(name, ...rest));
const { Swax } = require('../src/extension.js');
const { Session } = require('../src/session.js');

function make() {
  const h = Object.create(Swax.prototype), s = new Session('/w', () => {});
  s.id = 's1'; s.add({ k: 'user', text: 'hi', chips: [] });
  Object.assign(h, { active: s, sessions: new Map([[s.id, s]]), refresh: () => {} });
  return { h, s, event: (p) => h.heard('_swax/event', { sessionId: 's1', ...p }), lines: () => s.log.filter((e) => e.k === 'tests') };
}

test('the line is added with its state and text', () => {
  const { event, lines } = make();
  event({ kind: 'tests', state: 'failed', text: 'Tests: 1 failed (run_tests)' });
  assert.deepEqual(lines().map((e) => [e.state, e.text]), [['failed', 'Tests: 1 failed (run_tests)']]);
});
test('nothing is added without a text, and a broken message does no harm', () => {
  const { event, lines } = make();
  event({ kind: 'tests', state: 'passed' }); event({ kind: 'tests', text: '' });
  assert.equal(lines().length, 0);
  event({ kind: 'tests', text: 5 }); assert.deepEqual(lines().map((e) => [e.state, e.text]), [['not_run', '5']]);
});
test('the page knows the kind, only known states become a class, and both colours exist', () => {
  const app = fs.readFileSync(path.join(__dirname, '..', 'media', 'app.js'), 'utf8'), css = fs.readFileSync(path.join(__dirname, '..', 'media', 'app.css'), 'utf8');
  assert.match(app, /case 'tests':.*\['passed', 'failed'\]\.includes\(e\.state\)/);
  assert.match(css, /\.note\.tests\.passed/); assert.match(css, /\.note\.tests\.failed/);
});
