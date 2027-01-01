'use strict';
// What is typed after a command of the editor: wrong words, other cases, names that every JavaScript object has.
const test = require('node:test'), assert = require('node:assert'), fs = require('fs'), path = require('path'), Module = require('module'), load = Module._load;
Module._load = (n, ...r) => (n === 'vscode' ? { window: {}, workspace: {}, commands: {} } : load(n, ...r));
const { route } = require('../src/commands.js');

test('a word that every JavaScript object knows is a wrong word like any other', () => {
  for (const word of ['constructor', 'toString', '__proto__', 'hasOwnProperty', 'valueOf']) {
    for (const cmd of ['/computer', '/mask', '/cache', '/verbose']) assert.equal(route(`${cmd} ${word}`).do, 'about', `${cmd} ${word}`);
    for (const cmd of ['/list', '/model']) { const to = route(`${cmd} ${word}`); for (const v of Object.values(to)) assert.equal(typeof v, 'string', `${cmd} ${word}`); }
    assert.equal(route(`/model ${word}`).do, 'model');
  }
});
test('full access is given only for just that', () => {
  assert.equal(route('/permissions yolo').do, 'yolo'); assert.equal(route('/perm YOLO ').do, 'yolo');
  for (const line of ['/permissions yolo --help', '/permissions yolo please not', '/perm yolo -h']) assert.equal(route(line).do, 'swax', line);
  for (const line of ['/mode yolo --help', '/mode yolo or plan', '/mode plan now']) assert.equal(route(line).do, 'about', line);
  assert.deepEqual(route('/mode PLAN'), { do: 'mode', id: 'plan' });
});
test('words after a command that takes none are not lost in silence', () => {
  for (const cmd of ['/new', '/clear', '/exit', '/quit', '/restart', '/settings', '/voice']) {
    assert.notEqual(route(cmd).do, 'about', cmd);
    const to = route(`${cmd} fix the login`);
    assert.equal(to.do, 'about', cmd); assert.match(to.text, new RegExp(`${cmd} .*(nothing|no words)`), cmd);
  }
  assert.equal(route('/stop now please').do, 'stop');                     // to stop is never wrong
});
test('/verbose on and off mean what they say', () => {
  assert.deepEqual(route('/verbose'), { do: 'show', what: 'verbose', on: undefined });
  assert.deepEqual(route('/verbose ON'), { do: 'show', what: 'verbose', on: true }); assert.deepEqual(route('/verbose off'), { do: 'show', what: 'verbose', on: false });
  assert.equal(route('/verbose of').do, 'about');
  const page = fs.readFileSync(path.join(__dirname, '../media/app.js'), 'utf8');
  assert.match(page, /verbose = typeof on === 'boolean' \? on : !verbose/);
});
test('/cache takes one word', () => { assert.equal(route('/cache 5m').keep, '5m'); assert.equal(route('/cache OFF').keep, ''); for (const x of ['5m 1h', 'soon', '5 minutes']) assert.equal(route(`/cache ${x}`).do, 'about', x); });
