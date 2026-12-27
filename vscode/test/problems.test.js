// After an edit swax hears what the language servers of VS Code find wrong in the file.
'use strict';
const test = require('node:test'), assert = require('node:assert'), Module = require('node:module'), fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const load = Module._load;
const state = { found: [], text: '', languageId: 'javascript', isDirty: false, tell: null, opened: 0, closed: 0, active: false };
const uriOf = (fsPath) => ({ fsPath, toString: () => fsPath });
const vscode = {
  window: { visibleTextEditors: [], tabGroups: { all: [{ tabs: [] }], close: async (t) => { vscode.window.tabGroups.all[0].tabs = vscode.window.tabGroups.all[0].tabs.filter((x) => x !== t); state.closed += 1; } } },
  commands: { executeCommand: async (_, uri, how) => { assert.ok(how.background && how.preserveFocus); state.opened += 1; vscode.window.tabGroups.all[0].tabs.push({ input: { uri }, isActive: state.active }); } }, DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2 }, Uri: { file: uriOf },
  workspace: { getConfiguration: () => ({ get: (k) => (k === 'checkEdits' ? state.on !== false : true) }), openTextDocument: async () => ({ languageId: state.languageId, isDirty: state.isDirty, getText: () => state.text }) },
  languages: { getDiagnostics: () => state.found, onDidChangeDiagnostics: (f) => { state.tell = f; return { dispose() {} }; } },
};
Module._load = (name, ...rest) => (name === 'vscode' ? vscode : load(name, ...rest));
const { Problems } = require('../src/problems.js'), { Swax } = require('../src/extension.js');
const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'swax-problems-')), file = path.join(folder, 'a.py');
const d = (line, severity, message, code) => ({ range: { start: { line } }, severity, message, code, source: 'Pylance' });
test.after(() => fs.rmSync(folder, { recursive: true, force: true }));

function make(found, more = {}) {
  Object.assign(state, { found, text: 'x = 1\n', languageId: 'javascript', isDirty: false, on: true, opened: 0, closed: 0, active: false }, more);
  fs.writeFileSync(file, 'x = 1\r\n');
  const p = new Problems({ quiet: 60, reload: 150, first: 200, start: 300, whole: 600 }); p.listen();
  return p;
}
const speak = (ms = 20) => setTimeout(() => state.tell({ uris: [uriOf(file)] }), ms);

test('errors and names that do not exist are told, style is not, errors first', async () => {
  const p = make([d(4, 1, '"nam" is not defined', { value: 'reportUndefinedVariable' }), d(1, 0, 'Unindent not expected\nmore'), d(2, 1, 'Import "os" is not accessed'), d(3, 2, 'a hint')]);
  speak();
  const r = await p.of(file, Date.now(), folder);
  assert.deepEqual([state.opened, state.closed], [1, 1], 'a tab in the background, gone again');
  assert.deepEqual(r.problems.map((x) => [x.line, x.kind, x.text]), [[2, 'error', 'Unindent not expected'], [5, 'warning', '"nam" is not defined']]);
});

test('nothing old and nothing foreign is told', async () => {
  const bad = [d(1, 0, 'old')], empty = { problems: [], more: 0 };
  let p = make(bad); state.tell({ uris: [uriOf(file)] }); await new Promise((r) => setTimeout(r, 15));
  assert.deepEqual(await p.of(file, Date.now(), folder), empty, 'said before the edit');
  p = make(bad, { text: 'typing' }); speak(); assert.deepEqual(await p.of(file, Date.now(), folder), empty, 'VS Code still has the old text');
  p = make(bad, { languageId: 'markdown' }); speak(); assert.deepEqual(await p.of(file, Date.now(), folder), empty);
  p = make(bad); speak(); assert.deepEqual(await p.of(path.join(folder, '..', 'x.py'), Date.now(), folder), empty, 'outside the folder');
});

test('a long list is cut, and the setting turns it off', async () => {
  const p = make(Array.from({ length: 12 }, (_, i) => d(i, 0, `e${i}`)));
  const h = Object.create(Swax.prototype); Object.assign(h, { sessions: new Map([['s', {}]]), folder, problems: p });
  const ask = () => new Promise((done) => h.asked('_swax/problems', { sessionId: 's', path: file, since: Date.now() }, done));
  speak(); let r = await ask(); assert.equal(r.problems.length, 8); assert.equal(r.more, 4);
  state.on = false; r = await ask(); assert.deepEqual(r, { problems: [], more: 0 });
});

test('the tab stays when the person looks at it, Python waits for nobody, and a language without a server is not asked for ever', async () => {
  let p = make([], { active: true }); speak(); await p.of(file, Date.now(), folder);
  assert.equal(state.closed, 0); vscode.window.tabGroups.all[0].tabs = [];
  p = make([d(1, 0, 'x')], { languageId: 'python' });
  let t = Date.now(); await p.of(file, t, folder); assert.ok(Date.now() - t < 100); assert.equal(state.opened, 0);
  p = make([], { languageId: 'cobol' });
  for (let i = 0; i < 3; i++) await p.of(file, Date.now(), folder);
  t = Date.now(); await p.of(file, t, folder); assert.ok(Date.now() - t < 100); assert.equal(state.opened, 3);
});

test('the file is laid out by the formatter of VS Code', async () => {
  const doc = (text) => ({ uri: uriOf(file), languageId: 'javascript', isDirty: false, lineCount: text.split('\n').length, getText: () => text, lineAt: (n) => ({ text: text.split('\n')[n].replace('\r', '') }),
    offsetAt: (p) => text.split('\n').slice(0, p.line).reduce((n, x) => n + x.length + 1, 0) + p.character });
  const open = vscode.workspace.openTextDocument, run = vscode.commands.executeCommand, asked = [];
  vscode.Range = class { constructor(a, b, c, e) { Object.assign(this, { start: { line: a, character: b }, end: { line: c, character: e } }); } };
  const places = [];
  vscode.workspace.openTextDocument = async (what) => { assert.ok(what.fsPath, 'a document without a file stays behind as unsaved work'); places.push(what.fsPath); return doc(fs.readFileSync(what.fsPath, 'utf8')); };
  let edits = [{ range: { start: { line: 1, character: 0 }, end: { line: 1, character: 0 } }, newText: '  ' }];
  vscode.commands.executeCommand = async (name, uri, a) => { asked.push([name, a]); return edits; };
  try {
    const p = make([]); fs.writeFileSync(file, 'if (a) {\r\nb()\r\n}\r\n');
    assert.equal(await p.tidy(file, 'if (a) {\nb()\n}\n', null, { tabSize: 2, insertSpaces: true }, folder), 'if (a) {\n  b()\n}\n');
    assert.deepEqual(asked[0], ['vscode.executeFormatDocumentProvider', { tabSize: 2, insertSpaces: true }]);
    assert.equal(await p.tidy(file, 'if (a) {\nb()\n}\n', [[1, 1]], { tabSize: 2 }, folder), 'if (a) {\n  b()\n}\n');
    assert.deepEqual([asked[1][0], asked[1][1].start, asked[1][1].end], ['vscode.executeFormatRangeProvider', { line: 1, character: 0 }, { line: 1, character: 3 }]);
    assert.equal(await p.tidy(file, 'x\nb()\n', null, {}, folder), 'x\n  b()\n', 'another text than the one in the file');
    const copy = places.find((x) => x !== file);
    assert.ok(path.basename(copy) === path.basename(file) && !fs.existsSync(path.dirname(copy)), 'the copy is gone again');
    edits = undefined; assert.equal(await p.tidy(file, 'if (a) {\nb()\n}\n', null, {}, folder), 'if (a) {\nb()\n}\n', 'there is a formatter, and nothing to change');
    const q = make([]); fs.writeFileSync(file, 'x\n');
    assert.equal(await q.tidy(file, 'x\n', null, {}, folder), null, 'no formatter for it');
    const late = make([]); fs.writeFileSync(file, 'x\nb()\n'); setTimeout(() => { edits = [{ range: { start: { line: 1, character: 0 }, end: { line: 1, character: 0 } }, newText: '  ' }]; }, 100);
    assert.equal(await late.tidy(file, 'x\nb()\n', null, {}, folder), 'x\n  b()\n', 'one that is still starting is waited for');
    assert.equal(await p.tidy(path.join(folder, '..', 'b.js'), 'x', null, {}, folder), null, 'outside of the folder');
  } finally { vscode.workspace.openTextDocument = open; vscode.commands.executeCommand = run; }
});
