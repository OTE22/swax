'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const L = require('../media/lib.js');

const TEN = Array.from({ length: 20 }, (_, i) => `line ${i + 1}\n`).join('');
const edited = (text, ...pairs) => pairs.reduce((t, [a, b]) => t.replace(a, b), text);

test('changeHunks and revertHunkText selectively revert individual hunks without touching others', () => {
  const after = edited(TEN, ['line 2\n', 'two\n'], ['line 10\n', 'ten\n'], ['line 19\n', 'nineteen\n']);
  const hunks = L.changeHunks(TEN, after, 1);
  assert.equal(hunks.length, 3);
  assert.deepEqual(hunks.map((h) => [h.index, h.added, h.removed]), [[1, 1, 1], [2, 1, 1], [3, 1, 1]]);

  const onlyMiddle = L.revertHunkText(TEN, after, 2, 1);
  assert.ok(onlyMiddle.includes('two\n'));
  assert.ok(onlyMiddle.includes('line 10\n') && !onlyMiddle.includes('ten\n'));
  assert.ok(onlyMiddle.includes('nineteen\n'));

  let cur = after;
  for (let i = 0; i < 3; i++) cur = L.revertHunkText(TEN, cur, 1, 1);
  assert.equal(cur, TEN);

  assert.equal(L.revertHunkText(TEN, after, 0, 1), null);
  assert.equal(L.revertHunkText(TEN, after, 4, 1), null);
  assert.equal(L.revertHunkText(TEN, TEN, 1, 1), null);
  assert.equal(L.revertHunkText(null, 'hello\n', 1), '');
  assert.equal(L.revertHunkText('hello\n', '', 1), 'hello\n');
});

test('/changes and /gates are grouped under Code and project in VS Code command palette', () => {
  const groups = L.commandGroups([], [
    { name: '/changes', about: 'Review what swax changed' },
    { name: '/gates', about: 'Verification gates' },
  ]);
  const byName = Object.fromEntries(groups.map((g) => [g.name, g]));
  assert.equal(byName['/changes'].group, 'Code and project');
  assert.equal(byName['/gates'].group, 'Code and project');
});

test('Swax.undoHunk reverts one hunk on disk, keeps CRLF, and never clobbers external edits', async () => {
  const warnings = [], infos = [];
  const uriOf = (p) => ({ scheme: 'file', fsPath: p, toString: () => `file://${p}` });
  const vscodeMock = {
    Uri: { file: uriOf },
    window: {
      showInformationMessage: async (m) => { infos.push(m); },
      showWarningMessage: async (m) => { warnings.push(m); },
    },
    workspace: {
      textDocuments: [],
      getConfiguration: () => ({ get: () => true }),
      fs: {
        writeFile: async (uri, buf) => fsp.writeFile(uri.fsPath, buf),
        delete: async (uri) => fsp.unlink(uri.fsPath),
      },
    },
    commands: { executeCommand: async () => {} },
  };
  const origLoad = Module._load;
  Module._load = (name, ...rest) => (name === 'vscode' ? vscodeMock : origLoad(name, ...rest));
  let Swax, Session;
  try {
    delete require.cache[require.resolve('../src/extension.js')];
    ({ Swax } = require('../src/extension.js'));
    ({ Session } = require('../src/session.js'));
  } finally {
    Module._load = origLoad;
  }

  const tmp = await fsp.mkdtemp(path.join(os.tmpdir(), 'swax-hunk-'));
  try {
    const file = path.join(tmp, 'app.py');
    const after = edited(TEN, ['line 2\n', 'two\n'], ['line 19\n', 'nineteen\n']);
    await fsp.writeFile(file, after.replace(/\n/g, '\r\n'), 'utf8');

    const s = new Session(tmp, () => {});
    s.id = 's1';
    s.changes.set(file, { before: TEN, after });
    assert.equal(s.changed()[0].hunks.length, 2);

    const h = Object.create(Swax.prototype);
    Object.assign(h, { active: s, sessions: new Map([[s.id, s]]), refresh() {}, log: { appendLine() {} } });

    // Refuses while busy
    s.busy = true;
    await h.undoHunk(file, 1);
    assert.equal(infos.length, 1);
    assert.equal(s.changed()[0].hunks.length, 2);
    s.busy = false;

    // Reverts only hunk #1 and preserves CRLF + hunk #2
    await h.undoHunk(file, 1);
    const raw = await fsp.readFile(file, 'utf8');
    assert.ok(raw.includes('line 2\r\n'));
    assert.ok(raw.includes('nineteen\r\n'));
    assert.equal(raw.split('\r\n').length, raw.split('\n').length);
    assert.equal(s.changed()[0].hunks.length, 1);

    // Refuses if modified externally since swax edited it
    await fsp.writeFile(file, raw + 'manual\r\n', 'utf8');
    await h.undoHunk(file, 1);
    assert.equal(warnings.length, 1);
    assert.ok((await fsp.readFile(file, 'utf8')).includes('manual\r\n'));

    // Restoring expected content lets final hunk revert cleanly and clears file from changes
    await fsp.writeFile(file, raw, 'utf8');
    await h.undoHunk(file, 1);
    assert.equal((await fsp.readFile(file, 'utf8')).replace(/\r\n/g, '\n'), TEN);
    assert.deepEqual(s.changed(), []);

    // Newly created file is deleted when its only hunk is reverted
    const created = path.join(tmp, 'brand_new.py');
    await fsp.writeFile(created, 'hello\n', 'utf8');
    s.changes.set(created, { before: null, after: 'hello\n' });
    await h.undoHunk(created, 1);
    assert.equal(fs.existsSync(created), false);
    assert.deepEqual(s.changed(), []);

    // Live gates events are recorded onto the session log via heard()
    h.heard('_swax/event', { sessionId: 's1', kind: 'gates_start', gates: ['lint', 'tests'], files: ['app.py'] });
    h.heard('_swax/event', { sessionId: 's1', kind: 'gate_result', name: 'lint', command: 'ruff check .', ok: true, exit_code: 0, seconds: 0.4, output: '', required: true, timed_out: false });
    h.heard('_swax/event', { sessionId: 's1', kind: 'gates_done', ok: true, total: 1, failed: [], retry: false, attempt: 1, max_retries: 2 });
    const gateEvents = s.log.filter((e) => e.k === 'gates' || e.k === 'gate');
    assert.deepEqual(gateEvents.map((e) => [e.k, e.phase || e.name]), [['gates', 'start'], ['gate', 'lint'], ['gates', 'done']]);
  } finally {
    await fsp.rm(tmp, { recursive: true, force: true });
  }
});

test('extension.js and app.js wire per-hunk revert and verification gates safely without innerHTML', () => {
  const extSrc = fs.readFileSync(path.join(__dirname, '..', 'src', 'extension.js'), 'utf8');
  for (const needle of [
    "p.kind === 'gates_start'",
    "p.kind === 'gate_result'",
    "p.kind === 'gates_done'",
    "'_swax/changes'",
    "'_swax/gates'",
    'this.changesAble',
    'this.gatesAble',
    "case 'undoHunk':",
    "case 'keepFile':",
  ]) {
    assert.ok(extSrc.includes(needle), `extension.js missing ${needle}`);
  }
  const appSrc = fs.readFileSync(path.join(__dirname, '..', 'media', 'app.js'), 'utf8');
  for (const needle of ["case 'gates':", "case 'gate':", "send('undoHunk'", "send('keepFile'", 'Undo hunk']) {
    assert.ok(appSrc.includes(needle), `app.js missing ${needle}`);
  }
  assert.ok(!appSrc.includes('innerHTML'), 'app.js must stay XSS-safe without innerHTML');
});
