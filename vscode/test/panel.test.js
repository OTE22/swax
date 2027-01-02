// The panel with all commands: nothing of the terminal is missing in it, and everything has a place.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path');
const L = require('../media/lib.js');

const read = (...p) => fs.readFileSync(path.join(__dirname, '..', ...p), 'utf8').replace(/\r\n/g, '\n');
const between = (s, a, b) => { const i = s.indexOf(a); assert.ok(i >= 0, a); return s.slice(i, s.indexOf(b, i)); };
const terminal = [...between(read('..', 'swarm', 'cli', 'app.py'), '\nCOMMANDS = {', '\n}').matchAll(/^ {4}"(\/[\w-]+)"/gm)].map((m) => m[1]);
const editor = [...between(read('media', 'app.js'), '  const COMMANDS = [', '\n  ];').matchAll(/\['(\/[\w-]+)', '((?:[^'\\]|\\.)*)', '(\w+)'/g)].map(([, name, about, ic]) => ({ name, about, ic, run() {} }));
const row = (name, more) => ({ name, about: `About ${name}`, usage: `${name} [x]`, options: [], aliases: [], needs: false, kind: 'command', ...more });

test('every command of the terminal and of the editor is shown once, in a group of its own kind', () => {
  assert.ok(terminal.length > 55 && editor.length > 20, `${terminal.length} ${editor.length}`);
  const all = L.commandGroups(editor, terminal.map((n) => row(n))), names = all.map((c) => c.name);
  assert.deepEqual([...names].sort(), [...new Set([...terminal, ...editor.map((c) => c.name)])].sort());
  assert.deepEqual(all.filter((c) => c.group === 'More commands').map((c) => c.name), [], 'give these a group in COMMAND_GROUPS of lib.js');
  const groups = all.map((c) => c.group);
  assert.equal(groups.filter((g, i) => g !== groups[i - 1]).length, new Set(groups).size, 'a group is in one piece');
  for (const c of all) assert.ok(c.about && c.ic, c.name);
});

test('what the editor does itself keeps its own way, and says how swax writes it', () => {
  const run = () => {}, all = L.commandGroups([{ name: '/usage', about: 'Tokens', ic: 'circle', run }], [row('/cost', { aliases: ['/usage', '/spend', 'spend'] }), row('/usage', { usage: '/usage [all]' })]);
  const usage = all.find((c) => c.name === '/usage');
  assert.equal(usage.run, run); assert.equal(usage.about, 'Tokens'); assert.equal(usage.usage, '/usage [all]');
  assert.deepEqual(all.find((c) => c.name === '/cost').aliases, ['/spend']);
});

test('new commands, skills and commands of the project have a place too, also from an older swax', () => {
  const all = L.commandGroups([], [row('/pdf', { kind: 'skill' }), row('/ship', { kind: 'project' }), row('/brandnew'), { name: '/old', about: 'x' }, row('/help')]);
  assert.deepEqual(all.map((c) => [c.name, c.group]), [['/help', 'Settings, help and checks'], ['/brandnew', 'More commands'], ['/old', 'More commands'], ['/ship', 'Commands of this project'], ['/pdf', 'Skills']]);
});

test('Enter takes the command that is written out, not a longer one above it', () => {
  const all = L.commandGroups(editor, terminal.map((n) => row(n)));
  for (const { name } of all) assert.equal(L.typedFirst(all.filter((c) => c.name.startsWith(name)), name)[0].name, name);
  for (const line of ['/chat @omar', '/borrow @omar', '/net ask @omar']) assert.equal(L.typedFile(line), null, line);
  for (const line of ['look at @src/a', '@src/a', '/find @src/a', '/chatter @src/a']) assert.equal(L.typedFile(line)[1], 'src/a', line);
  assert.deepEqual(L.typedFirst([{ name: '/b' }, { name: '/a' }], '/').map((x) => x.name), ['/b', '/a']);
});

test('pointing at a command says how it is written', () => {
  assert.equal(L.commandTip(row('/bg', { usage: '/bg <task>', options: [['--detach', 'Go on alone']], aliases: ['/background'] })), '/bg <task>\nAbout /bg\n--detach: Go on alone\nAlso /background');
});

test('every open command popup has a top-right close button', () => {
  const js = read('media', 'app.js'), css = read('media', 'app.css');
  const openPopSrc = between(js, 'function openPop(', 'document.addEventListener(\'mousedown\'');
  assert.match(openPopSrc, /\.popclose/);
  assert.match(openPopSrc, /closePop\(true\)/);
  assert.match(openPopSrc, /kind === 'slash'/);
  assert.match(css, /\.pop \.popclose\.float\s*\{[^}]*top:\s*5px;\s*right:\s*6px;/);
});

test('every /command result card has a close button and updates in place when re-run', () => {
  const js = read('media', 'app.js'), ext = read('src', 'extension.js');
  const cmdSrc = between(js, 'function command(e)', 'function columns()');
  assert.match(cmdSrc, /\.cmdclose/);
  assert.match(cmdSrc, /send\('commandClose',\s*\{\s*id:\s*c\.id\s*\}\)/);
  assert.match(cmdSrc, /x\.norm === norm && x\.box\.isConnected/);
  assert.match(ext, /case 'commandClose':\s*this\.commands\.close\(m\.id\);/);
});

test('the start screen shows no stray "false": replaceChildren writes every value that is not an element', () => {
  const src = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'media', 'app.js'), 'utf8');
  const from = src.indexOf('hello.replaceChildren(mark'), call = src.slice(from, src.indexOf('return undefined;', from));
  assert.ok(from > 0 && call.includes('Show all commands'));
  assert.deepEqual(call.split('\n').filter((line) => /^\s*state\b.*&& el\(/.test(line)), []);
});
