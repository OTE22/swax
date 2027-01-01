'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');
const L = require('../media/lib.js');

const used = () => { const c = process.cpuUsage(); return Math.round((c.user + c.system) / 1000); };

test('fuzz: 300 random multi-hunk mutations converge back to exact original via revertHunkText', () => {
  let seed = 20261231;
  const rnd = (n) => ((seed = (seed * 1103515245 + 12345) % 2147483648) % n);
  for (let trial = 0; trial < 300; trial++) {
    const n = 4 + rnd(40), endNl = rnd(2) === 1;
    const base = Array.from({ length: n }, (_, i) => `L${i}_v${rnd(8)}`);
    const before = base.join('\n') + (endNl ? '\n' : '');
    const cur = [...base];
    const ops = 1 + rnd(7);
    for (let k = 0; k < ops; k++) {
      if (!cur.length) { cur.push('added'); continue; }
      const op = rnd(4), pos = rnd(cur.length);
      if (op === 0) cur[pos] = `MOD_${trial}_${k}`;
      else if (op === 1) cur.splice(pos, 0, `INS_${trial}_${k}`);
      else if (op === 2) cur.splice(pos, 1);
      else cur.splice(pos, 0, '');
    }
    const after = cur.join('\n') + (cur.length && rnd(2) === 1 ? '\n' : '');
    if (before === after) continue;

    let working = after, guard = 0;
    while (true) {
      const hunks = L.changeHunks(before, working, 3);
      if (!hunks.length) break;
      const pick = 1 + rnd(hunks.length);
      const next = L.revertHunkText(before, working, pick, 3);
      assert.notEqual(next, null, `trial ${trial} hunk ${pick}`);
      working = next;
      assert.ok(++guard < 100, `trial ${trial} infinite loop`);
    }
    assert.equal(working, before, `trial ${trial} mismatch (endNl=${endNl})`);
  }
});

test('revertHunkText handles CRLF inputs, blank trailing lines, and Unicode cleanly', () => {
  const before = 'α line 1\r\nline 2\r\nline 3\r\nline 4\r\nline 5\r\nline 6\r\nline 7\r\nline 8\r\nline 9\r\n🚀 end\r\n';
  const after = before.replace('α line 1', 'β changed').replace('🚀 end', '🌟 done');
  const hunks = L.changeHunks(before, after, 1);
  assert.equal(hunks.length, 2);
  const rev1 = L.revertHunkText(before, after, 1, 1);
  assert.ok(!rev1.includes('\r'), 'revertHunkText should return normalized LF text without stray CR');
  assert.ok(rev1.includes('α line 1\n') && rev1.includes('🌟 done\n'));
  const revAll = L.revertHunkText(before, rev1, 1, 1);
  assert.equal(revAll, before.replace(/\r\n/g, '\n'));

  // Adding a trailing blank line and reverting it
  const b2 = 'one\ntwo\n', a2 = 'one\ntwo\n\n';
  assert.equal(L.revertHunkText(b2, a2, 1), b2);
});

test('scale: 6000-line file with 60 hunks extracts and reverts quickly', () => {
  const lines = Array.from({ length: 6000 }, (_, i) => `const v_${i} = ${i};`);
  const before = lines.join('\n') + '\n';
  const mod = [...lines];
  for (let i = 0; i < 6000; i += 100) mod[i] = `const v_${i} = ${i * 2}; // changed`;
  const after = mod.join('\n') + '\n';

  const t0 = used();
  const hunks = L.changeHunks(before, after, 2);
  assert.equal(hunks.length, 60);
  let cur = after;
  for (let i = 0; i < 10; i++) cur = L.revertHunkText(before, cur, 1, 2);
  assert.equal(L.changeHunks(before, cur, 2).length, 50);
  assert.ok(used() - t0 < 2000, `too slow: ${used() - t0} ms`);
});

test('splitStableMarkdown stress: adversarial markdown, nested fences, CRLF, and 100KB speed', () => {
  // CRLF safely returns 0 so offsets never drift
  assert.equal(L.splitStableMarkdown('# Hi\r\n\r\nPara\r\n\r\nMore'), 0);

  // Nested fences: ``` inside ```` must NOT split mid-fence
  const nested = 'Intro\n\n````md\n```js\nconst x = 1;\n```\n\nStill inside outer fence!\n````\n\nAfter fence\n';
  for (let n = 1; n <= nested.length; n += 5) {
    const partial = nested.slice(0, n);
    const cut = L.splitStableMarkdown(partial);
    const combined = [...L.markdown(partial.slice(0, cut)), ...L.markdown(partial.slice(cut))];
    assert.deepEqual(combined, L.markdown(partial), `nested fence mismatch at ${n}`);
  }

  // Blockquotes & loose lists across blank lines
  const quoted = '> line 1\n>\n> line 2\n\n> still quote\n\nFresh paragraph\n\n- a\n\n- b\n\nEnd\n';
  for (let n = 1; n <= quoted.length; n += 3) {
    const partial = quoted.slice(0, n);
    const cut = L.splitStableMarkdown(partial);
    const combined = [...L.markdown(partial.slice(0, cut)), ...L.markdown(partial.slice(cut))];
    assert.deepEqual(combined, L.markdown(partial), `quote/list mismatch at ${n}`);
  }

  // 100 KB markdown performance check
  const big = Array.from({ length: 800 }, (_, i) => `## Section ${i}\n\nParagraph ${i} with **bold** and \`code_${i}\`.\n`).join('\n');
  const t0 = used();
  const cut = L.splitStableMarkdown(big);
  assert.ok(cut > big.length * 0.9);
  assert.ok(used() - t0 < 500, `splitStableMarkdown 100KB too slow: ${used() - t0} ms`);
});

test('Swax.undoHunk rapid sequential random-order stress on disk + out-of-order gate events', async () => {
  const uriOf = (p) => ({ scheme: 'file', fsPath: p, toString: () => `file://${p}` });
  const vscodeMock = {
    Uri: { file: uriOf },
    window: { showInformationMessage: async () => {}, showWarningMessage: async () => {} },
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

  const tmp = await fsp.mkdtemp(path.join(os.tmpdir(), 'swax-stress-'));
  try {
    // 15 hunks separated by 10 lines each
    const base = Array.from({ length: 160 }, (_, i) => `line_${i}`);
    const before = base.join('\n') + '\n';
    const mod = [...base];
    for (let i = 0; i < 150; i += 10) mod[i] = `CHANGED_${i}`;
    const after = mod.join('\n') + '\n';

    const file = path.join(tmp, 'stress.py');
    await fsp.writeFile(file, after.replace(/\n/g, '\r\n'), 'utf8');

    const s = new Session(tmp, () => {});
    s.id = 's1';
    s.changes.set(file, { before, after });
    const h = Object.create(Swax.prototype);
    Object.assign(h, { active: s, sessions: new Map([[s.id, s]]), refresh() {}, log: { appendLine() {} } });

    assert.equal(s.changed()[0].hunks.length, 15);
    // Revert in reverse/middle/first mixed order
    for (const pick of [15, 7, 1, 10, 5, 1, 9, 4, 7, 2, 5, 3, 2, 2, 1]) {
      await h.undoHunk(file, pick);
    }
    assert.deepEqual(s.changed(), []);
    const finalRaw = await fsp.readFile(file, 'utf8');
    assert.equal(finalRaw.replace(/\r\n/g, '\n'), before);
    assert.equal(finalRaw.split('\r\n').length, finalRaw.split('\n').length);

    // Out-of-order / error / XSS-payload gate events never throw
    h.heard('_swax/event', { sessionId: 's1', kind: 'gate_result', name: '<script>alert(1)</script>', command: '<img src=x onerror=alert(1)>', ok: false, exit_code: 2, seconds: 1.2, output: '<b>boom</b>', required: true, timed_out: false });
    h.heard('_swax/event', { sessionId: 's1', kind: 'gates_done', ok: false, error: '<svg onload=alert(1)>', retry: false });
    const gates = s.log.filter((e) => e.k === 'gates' || e.k === 'gate');
    assert.equal(gates.length, 2);
    assert.equal(gates[0].name, '<script>alert(1)</script>');
    assert.equal(gates[1].error, '<svg onload=alert(1)>');

    // Edge case 1: changeHunks normalizes CRLF consistently with revertHunkText (unchanged CRLF lines don't create bogus diffs)
    const crlfA = 'one\r\ntwo\r\nthree\r\n';
    const crlfB = 'one\ntwo\nTHREE\n';
    const crlfHunks = L.changeHunks(crlfA, crlfB, 1);
    assert.equal(crlfHunks.length, 1);
    assert.equal(crlfHunks[0].added, 1);
    assert.equal(crlfHunks[0].removed, 1);

    // Edge case 2: undoHunk with CRLF `c.before` removes the entry cleanly on final hunk revert (no 0-hunk zombie)
    const crlfFile = path.join(tmp, 'crlf_before.py');
    await fsp.writeFile(crlfFile, 'one\r\ntwo\r\nTHREE\r\n', 'utf8');
    s.changes.set(crlfFile, { before: crlfA, after: crlfB });
    await h.undoHunk(crlfFile, 1);
    assert.equal(s.changes.has(crlfFile), false, 'CRLF baseline must clear from s.changes after reverting final hunk');
    assert.equal(await fsp.readFile(crlfFile, 'utf8'), crlfA);

    // Edge case 3: undoHunk and undo on a deleted file (after: null) recreate the file cleanly
    const delFile = path.join(tmp, 'deleted_by_swax.py');
    s.changes.set(delFile, { before: 'restored line\n', after: null });
    await h.undoHunk(delFile, 1);
    assert.equal(fs.existsSync(delFile), true);
    assert.equal(await fsp.readFile(delFile, 'utf8'), 'restored line\n');
    assert.equal(s.changes.has(delFile), false);

    // Edge case 4: undoHunk ignores out-of-range / NaN / non-numeric hunk indices safely
    const safeFile = path.join(tmp, 'safe.py');
    await fsp.writeFile(safeFile, 'new\n', 'utf8');
    s.changes.set(safeFile, { before: 'old\n', after: 'new\n' });
    for (const badIdx of [0, -1, 99, NaN, 'abc', null, undefined]) {
      await h.undoHunk(safeFile, badIdx);
    }
    assert.equal(await fsp.readFile(safeFile, 'utf8'), 'new\n');
    assert.equal(s.changes.has(safeFile), true);
  } finally {
    await fsp.rm(tmp, { recursive: true, force: true });
  }
});
