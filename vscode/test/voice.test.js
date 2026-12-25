'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const Module = require('node:module');

const said = [], answers = [];
const ask = (text) => { said.push(text); return Promise.resolve(answers.shift()); };
const vscode = {
  window: { showInformationMessage: ask, showWarningMessage: ask, showOpenDialog: async () => answers.shift(), showQuickPick: async (items) => { said.push(items.map((i) => `${i.label} ${i.description}`)); return items[answers.shift()]; },
    withProgress: (_, work) => work({ report() {} }, { onCancellationRequested() {} }) },
  workspace: { getConfiguration: () => ({ get: () => 'ar' }) }, ProgressLocation: {},
};
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? vscode : load(name, ...rest));
const { Voice } = require('../src/voice.js');

const MODELS = [{ name: 'cohere', title: 'Cohere', about: '', needed: 1e9, ready: false }, { name: 'whisper', title: 'Whisper', about: '', needed: 2e8, ready: false }];
function make(state, reply = {}) {
  said.length = answers.length = 0;
  const asked = [], posted = [], info = { chosen: 'cohere', downloading: false, free: 9e9, home: 'H', part: 0, models: MODELS, ...state };
  const swax = { refresh() {}, post: (m) => posted.push(m), client: { request: async (_, r) => { asked.push(r); return reply[r.do] ? reply[r.do](r) : info; } } };
  return { voice: new Voice(swax), swax, asked, posted, does: () => asked.map((r) => r.do) };
}

test('what was spoken goes into the box, in the chosen language', async () => {
  const t = make({}, { record: () => ({}), finish: () => ({ text: 'افتح الملف', seconds: 2, heard: true }) });
  await t.voice.begin(true); await t.voice.act('start');
  assert.equal(t.voice.state().phase, 'recording');
  await t.voice.act('finish');
  assert.deepEqual(t.posted, [{ t: 'insert', spoken: true, text: 'افتح الملف' }]);
  assert.equal(t.voice.state().phase, ''); assert.equal(t.asked.at(-1).language, 'ar');
});

test('letting go or Esc while the microphone starts is not lost', async () => {
  for (const what of ['finish', 'cancel']) {
    let started;
    const t = make({}, { record: () => new Promise((r) => { started = r; }), finish: () => ({ text: '', seconds: 0.1, heard: false }), cancel: () => ({}) });
    await t.voice.begin(true);
    const begun = t.voice.act('start'); await new Promise(setImmediate);
    await t.voice.act(what); await t.voice.act('start');
    started({}); await begun;
    assert.deepEqual(t.does(), ['state', 'record', what]);
    assert.deepEqual([t.voice.state().phase, t.posted.length, said.length], ['', 0, 0]);
  }
});

test('silence and a missing microphone are explained', async () => {
  const quiet = make({}, { record: () => ({}), finish: () => ({ text: '', seconds: 4, heard: false }) });
  await quiet.voice.begin(true); await quiet.voice.press(); await quiet.voice.press();
  assert.match(said[0], /heard nothing/);
  const none = make({}, { record: () => { throw new Error('No microphone can be used'); } });
  await none.voice.begin(true); await none.voice.press();
  assert.match(said[0], /No microphone/); assert.equal(none.voice.state().phase, '');
});

test('nothing is downloaded or recorded without a yes', async () => {
  const t = make({ chosen: '' });
  await t.voice.begin(true); await t.voice.press();
  assert.deepEqual(t.does(), ['state']); assert.deepEqual(said[0], ['Cohere 1.0 GB', 'Whisper 200 MB']);
  answers.push(1); await t.voice.press();
  assert.deepEqual([t.asked.at(-1).do, t.asked.at(-1).model], ['setup', 'whisper']);
});

test('a full drive leads to another folder, not to a failed download', async () => {
  const t = make({ chosen: '', free: 1e6 });
  await t.voice.begin(true);
  answers.push(0, 'Choose Folder…', [{ fsPath: 'E:' }]); await t.voice.press();
  assert.equal(t.asked.at(-1).do, 'setup'); assert.match(t.asked.at(-1).folder, /swax-voice$/);
});

test('swax ending while it records leaves nothing behind', async () => {
  const t = make({}, { record: () => ({}) });
  await t.voice.begin(true); await t.voice.press();
  t.swax.client = null; t.voice.ended();
  assert.deepEqual(t.voice.state(), { able: false, ready: false, phase: '', since: 0, downloading: false, part: 0 });
});
