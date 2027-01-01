// What the editor does with the user's own files and typing: undo never damages a file, and the Apps page never takes the cursor away.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fsp = require('node:fs/promises');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const Module = require('node:module');

const said = [];
const uriOf = (p) => ({ scheme: 'file', fsPath: p, toString: () => `file://${p}` });
const vscode = {
  Uri: { file: uriOf },
  window: { showInformationMessage: async (m) => { said.push(m); }, showWarningMessage: async (m) => { said.push(m); } },
  workspace: {
    textDocuments: [], getConfiguration: () => ({ get: () => true }),
    fs: { writeFile: (uri, buf) => fsp.writeFile(uri.fsPath, buf), delete: (uri) => fsp.unlink(uri.fsPath) },
  },
  commands: { executeCommand: async () => {} },
};
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? vscode : load(name, ...rest));
delete require.cache[require.resolve('../src/extension.js')];
const { Swax } = require('../src/extension.js');
const { Session } = require('../src/session.js');
Module._load = load;

const LINES = Array.from({ length: 20 }, (_, i) => `line ${i + 1}\n`).join('');
const MIXED = LINES.replace('line 5\n', 'line 5\r\n').replace('line 9\n', 'line 9\r\n');
const edit = (t) => t.replace('line 2\n', 'two\n').replace('line 19\n', 'nineteen\n');

/** A panel with one changed file. */
async function panel(t, { now, before, after }) {
  said.length = 0;
  const dir = await fsp.mkdtemp(path.join(os.tmpdir(), 'swax-undo-'));
  t.after(() => fsp.rm(dir, { recursive: true, force: true }));
  const file = path.join(dir, 'a.txt'), s = new Session(dir, () => {});
  await fsp.writeFile(file, now);
  s.id = 's1';
  s.changes.set(file, { before, after });
  const h = Object.create(Swax.prototype);
  Object.assign(h, { active: s, sessions: new Map([['s1', s]]), refresh() {}, log: { appendLine() {} }, });
  return { h, s, file, bytes: () => fsp.readFile(file) };
}

test('undo of a file with mixed line ends gives back exactly the file that was there', async (t) => {
  const p = await panel(t, { was: MIXED, now: edit(MIXED), before: LINES, after: edit(LINES) });
  await p.h.undo(p.file);
  assert.equal((await p.bytes()).toString(), MIXED);
  assert.equal(p.s.changes.size, 0);
});

test('undo of one change leaves the other line ends of the file as they are', async (t) => {
  const p = await panel(t, { was: MIXED, now: edit(MIXED), before: LINES, after: edit(LINES) });
  await p.h.undoHunk(p.file, 1);
  assert.equal((await p.bytes()).toString(), edit(MIXED).replace('two\n', 'line 2\n'));
  assert.equal(p.s.changed()[0].hunks.length, 1);
});

test('line ends stay with their lines, whatever was added or removed around them', () => {
  const { withLineEnds } = require('../media/lib.js');
  assert.equal(withLineEnds('a\r\nb\nc\r\n', 'a\nx\nb\nc\n'), 'a\r\nx\r\nb\nc\r\n');
  assert.equal(withLineEnds('a\r\nb\nc', 'b\nc'), 'b\nc');
  assert.equal(withLineEnds('a\r\nb\r\n', 'a\nz\nb\n'), 'a\r\nz\r\nb\r\n');
  assert.equal(withLineEnds('a\nb\n', 'a\n'), 'a\n');
  assert.equal(withLineEnds('a\r\nb\n', ''), '');
  let seed = 3; const r = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
  for (let i = 0; i < 400; i++) {
    const raw = Array.from({ length: r(9) }, () => 'abc'[r(3)] + (r(2) ? '\r\n' : '\n')).join('') + (r(2) ? 'end' : '');
    const plain = raw.replace(/\r\n/g, '\n'), next = plain.split('\n').filter(() => r(4)).join('\n');
    assert.equal(withLineEnds(raw, plain), raw);
    assert.equal(withLineEnds(raw, next).replace(/\r\n/g, '\n'), next);
  }
});

test('a file in another encoding is never written back as broken letters', async (t) => {
  const latin = (x) => Buffer.from(x, 'latin1'), was = LINES.replace('line 7', 'caf\u00e9'), broken = (x) => latin(x).toString('utf8');
  const p = await panel(t, { was: latin(was), now: latin(edit(was)), before: broken(was), after: broken(edit(was)) });
  await p.h.undoHunk(p.file, 1);
  await p.h.undo(p.file);
  assert.deepEqual(await p.bytes(), latin(edit(was)));
  assert.equal(said.length, 2);
  assert.match(said[0], /\/changes/);
  assert.equal(p.s.changes.size, 1, 'it is still listed as changed');
});

test('a memory rule is answered with the rule, so that the card knows which one was saved or not', async () => {
  const got = [], h = Object.create(Swax.prototype);
  Object.assign(h, { memoryAble: true, active: null, folder: '/w', client: { request: async (_, p) => { if (p.rule === 'bad') throw new Error('disk is full'); return { saved: p.rule }; } } });
  for (const rule of ['good', 'bad']) await h.handleMemory({ do: 'add', rule }, (m) => got.push([m.rule, m.req, m.error || 'saved']));
  assert.deepEqual(got, [['good', 'add', 'saved'], ['bad', 'add', 'disk is full']]);
  const js = fs.readFileSync(path.join(__dirname, '..', 'media', 'app.js'), 'utf8');
  assert.match(js, /m\.t === 'memory'\) gotMemory\(m\)/);
  assert.match(js, /Not saved: /);
});

test('the Apps page gives the keyboard and the cursor back after it draws itself again', () => {
  const doc = { activeElement: null }, listeners = [];
  class Node {
    constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.on = {}; this.at = {}; this.className = ''; this.value = ''; this.scrollTop = 0; this.selectionStart = this.selectionEnd = 0; this.text = ''; }
    get textContent() { return this.text + this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join(''); }
    set textContent(v) { this.text = String(v); this.children = []; }
    getAttribute(k) { return this.at[k] ?? null; }
    addEventListener(k, f) { this.on[k] = f; }
    append(...k) { this.children.push(...k); }
    replaceChildren(...k) { this.children = k; if (!root.all().includes(doc.activeElement)) doc.activeElement = null; }
    all() { return this.children.flatMap((c) => (c instanceof Node ? [c, ...c.all()] : [])); }
    querySelectorAll(sel) { const want = sel.split(',').map((x) => x.trim()); return this.all().filter((n) => want.some((w) => (w.startsWith('.') ? n.className.split(' ').includes(w.slice(1)) : w.startsWith('[') ? n.at['aria-selected'] === 'true' : n.tagName === w.toUpperCase()))); }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    focus() { doc.activeElement = this; }
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  }
  const root = new Node('div');
  doc.getElementById = () => root;
  const el = (spec, props, ...kids) => {
    const [tag, ...cls] = spec.split('.'), n = new Node(tag || 'div');
    n.className = cls.join(' ');
    for (const [k, v] of Object.entries(props || {})) { if (k.startsWith('on')) n.on[k.slice(2)] = v; else if (k.startsWith('aria')) n.at[k] = v; else n[k] = v; }
    n.children = kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false && k !== '');
    return n;
  };
  const window = { addEventListener: (_, f) => listeners.push(f), SwaxUI: { el, icon: () => el('svg'), iconButton: (_, title, onclick) => el('button', { title, onclick }), copyButton: () => el('button'), send() {}, focus() {} } };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '..', 'media', 'apps.js'), 'utf8'), { window, document: doc });
  const post = (data) => listeners.forEach((f) => f({ data }));
  window.SwaxUI.apps('add');
  const installed = Array.from({ length: 50 }, (_, i) => ({ name: `Tool ${i}`, target: `t${i}.exe`, suggested_role: 'mail', authorized_roles: [], resolved: true }));
  post({ t: 'apps', req: 'scan', data: { apps: [], roles: [{ id: 'mail', title: 'Mail' }], installed } });
  const filter = () => root.querySelectorAll('input').find((n) => /^Filter/.test(n.placeholder));
  filter().focus();
  for (const text of ['T', 'To', 'Too']) {                       // each letter draws the page again
    const box = doc.activeElement;
    assert.equal(box, filter(), `the filter has the keyboard before "${text}"`);
    box.value = text; box.setSelectionRange(text.length, text.length);
    box.on.input({ target: box });
  }
  assert.equal(doc.activeElement, filter());
  assert.equal(filter().selectionStart, 3);
  root.querySelector('.appscanlist').scrollTop = 600;
  root.querySelectorAll('.scanrow')[30].on.click();
  assert.equal(root.querySelector('.appscanlist').scrollTop, 600);
});
