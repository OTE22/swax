'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const L = require('../media/lib.js');

const side = (rows, drop) => rows.filter((r) => r.type !== drop).map((r) => r.text);

/** Processor time this program has used, in ms. Other programs keeping the computer busy do not count. */
const used = () => { const c = process.cpuUsage(); return Math.round((c.user + c.system) / 1000); };

test('a diff rebuilds both texts, with the right line numbers', () => {
  let seed = 7;
  const rnd = (n) => (seed = (seed * 1103515245 + 12345) % 2147483648) % n;
  for (let t = 0; t < 400; t++) {
    const a = Array.from({ length: rnd(25) }, () => 'l' + rnd(6)), b = Array.from({ length: rnd(25) }, () => 'l' + rnd(6));
    const rows = L.diffLines(a.map((x) => x + '\n').join(''), b.map((x) => x + '\n').join(''));
    assert.deepEqual(side(rows, '+'), a); assert.deepEqual(side(rows, '-'), b);
    for (const r of rows) { if (r.a) assert.equal(a[r.a - 1], r.text); if (r.b) assert.equal(b[r.b - 1], r.text); }
  }
});
test('a small change in a big file stays small and quick', () => {
  const a = Array.from({ length: 8000 }, (_, i) => 'line ' + i), b = [...a];
  b[10] = 'new'; b.splice(7000, 1);
  const t = used(), rows = L.diffLines(a.join('\n'), b.join('\n'));
  assert.deepEqual(L.countChanges(rows), { added: 1, removed: 2 });
  assert.ok(L.hunks(rows).length < 25 && used() - t < 1000);
});
test('two unrelated big texts do not hang', () => {
  const t = used();
  const rows = L.diffLines(Array.from({ length: 5000 }, (_, i) => 'a' + i).join('\n'), Array.from({ length: 5000 }, (_, i) => 'b' + i).join('\n'));
  assert.equal(rows.length, 10000); assert.ok(used() - t < 3000);
});
test('new, deleted and equal files', () => {
  assert.deepEqual(L.countChanges(L.diffLines(null, 'a\nb\n')), { added: 2, removed: 0 });
  assert.deepEqual(L.countChanges(L.diffLines('a\nb\n', '')), { added: 0, removed: 2 });
  assert.deepEqual(L.hunks(L.diffLines('a', 'a')), [{ type: 'gap', count: 1 }]);
});
test('the changed part of a line is marked', () => {
  const [x, y] = L.hunks(L.diffLines('const a = 1;', 'const a = 25;'));
  assert.equal(x.text.slice(...x.mark), '1'); assert.equal(y.text.slice(...y.mark), '25');
});
test('colouring and marking never lose text', () => {
  for (const [lang, code] of [['js', 'const a = "x\\"y"; // hi\n`a${b}`'], ['py', 'def f(x): return """doc'], ['sh', 'echo "$A" # x'], ['html', '<a href="x">&amp;</a>'], ['sql', "SELECT 'it''s'"], ['css', 'a{color:#fff}'], ['', 'plain']]) {
    const parts = L.colour(code, lang);
    assert.equal(parts.map((p) => p[1]).join(''), code);
    assert.equal(L.withMark(parts, [3, 9]).map((p) => p[1]).join(''), code);
    assert.equal(L.withMark(parts, [3, 9]).filter((p) => p[2]).map((p) => p[1]).join(''), code.slice(3, 9));
  }
  assert.equal(L.colour('def f', 'py')[0][0], 'k');
  assert.equal(L.langOf('src/App.TSX'), 'js'); assert.equal(L.langOf('Dockerfile'), 'sh');
});
test('markdown blocks', () => {
  const md = L.markdown('# Hi **you**\n\ntext `a*b*` and\nmore\n\n- one\n  - two\n- [x] three\n\n1. a\n2. b\n\n| a | b |\n|---|--:|\n| 1 | 2 |\n\n> q\n\n---\n```js\nlet a\n```');
  assert.deepEqual(md.map((n) => n[0]), ['h1', 'p', 'ul', 'ol', 'table', 'blockquote', 'hr', 'pre']);
  assert.deepEqual(md[1], ['p', {}, 'text ', ['code', {}, 'a*b*'], ' and\nmore']);
  assert.equal(md[2][2][3][0], 'ul'); assert.equal(md[2][3][1].task, 'done');
  assert.equal(md[4][3][2][3][1].align, 'right');
  assert.deepEqual(md[7], ['pre', { lang: 'js', open: false }, 'let a']);
});
test('half a message, as it streams in, never breaks', () => {
  const all = '# T\n\nSome **bold** and `code` [x](http://a.b)\n\n- a\n  1. b\n\n| a | b |\n|---|---|\n| 1 | 2\n\n```py\nx = 1\n```\n> done';
  for (let i = 0; i <= all.length; i++) L.markdown(all.slice(0, i));
  assert.equal(L.markdown('```py\nx')[0][1].open, true);
});
test('only web links and file paths become links', () => {
  assert.deepEqual(L.inline('[x](javascript:alert(1))')[0][0], 'span');
  assert.deepEqual(L.inline('[x](command:foo)')[0][0], 'span');
  assert.deepEqual(L.inline('[x](src/a.py)')[0][1], { file: 'src/a.py' });
  assert.deepEqual(L.inline('[x](C:/a/b.py)')[0][1], { file: 'C:/a/b.py' });
  assert.deepEqual(L.inline('see https://a.b/c.')[1][1], { href: 'https://a.b/c' });
  assert.deepEqual(L.inline('snake_case_name and 2*3*4'), ['snake_case_name and 2', ['em', {}, '3'], '4']);
  assert.deepEqual(L.inline('<img src=x onerror=alert(1)>'), ['<img src=x onerror=alert(1)>']);
});
test('long hard-to-match text stays quick', () => {
  const t = used();
  L.markdown('*a '.repeat(4000)); L.markdown('['.repeat(4000)); L.markdown('`a'.repeat(4000)); L.markdown('**a'.repeat(3000));
  assert.ok(used() - t < 3000, `${used() - t} ms`);
});
test('numbers, times and terminal output', () => {
  assert.deepEqual([0, 950, 1000, 17640, 64000, 1250000].map(L.short), ['0', '950', '1k', '18k', '64k', '1.3M']);
  assert.deepEqual([400, 12000, 59900, 125000].map(L.duration), ['0.4s', '12s', '1m 0s', '2m 5s']);
  assert.equal(L.plainOutput('\x1b[31mred\x1b[0m\n10%\r50%\r100%\nend\r\n'), 'red\n100%\nend\n');
  assert.ok(L.rank('src/app.py', 'app.py') < L.rank('src/my_app.py', 'app.py')); assert.equal(L.rank('a.py', 'zz'), -1);
});
test('text made to be slow is drawn quickly', () => {
  const nasty = ['*'.repeat(20000), '['.repeat(20000), '`'.repeat(9999), '> '.repeat(5000) + 'x', '<b>'.repeat(9000), '_a'.repeat(20000), '~~a'.repeat(9000), '- '.repeat(3000) + 'x', '![]('.repeat(8000),
    '# ' + ' '.repeat(20000) + 'x', '# ' + '#'.repeat(20000) + 'x', '- a\n' + '\n'.repeat(20000) + 'x', 'a|b\n' + ' '.repeat(20000) + 'x', '|'.repeat(20000) + '\n|-|\n', '**a '.repeat(9000), '- - '.repeat(5000) + 'x'];
  for (const text of nasty) {
    const t = used(); L.markdown(text);
    assert.ok(used() - t < 1500, `${text.slice(0, 8)}: ${used() - t} ms`);
  }
  assert.deepEqual(L.markdown('# C# \n\n## T ##').map((n) => n[2]), ['C#', 'T']);
});
test('a big file with changes all over it is compared quickly', () => {
  const a = Array.from({ length: 6000 }, (_, i) => `line ${i}`), b = a.map((x, i) => (i % 5 ? x : x + '!'));
  const t = used(), rows = L.diffLines(a.join('\n'), b.join('\n'));
  assert.deepEqual([side(rows, '+').length, side(rows, '-').length], [6000, 6000]); assert.ok(used() - t < 500, `${used() - t} ms`);
});

test('the cache clock shows only a time the provider confirmed', () => {
  const now = 1e12, at = (s, more) => L.cacheView({ read: 0, write: 2000, asked: '5m', until: now + s * 1000, ...more }, '5m', now);
  assert.equal(at(300).clock, '5:00');
  assert.equal(at(3600).clock, '60:00');
  assert.deepEqual([at(9.2).clock, at(9.2).low, at(61).low], ['0:10', true, false]);
  assert.equal(at(-1).clock, ''); assert.match(at(-1).say, /time is over/);
  const own = L.cacheView({ read: 900, write: 0, asked: '', until: 0 }, '', now);
  assert.equal(own.clock, ''); assert.match(own.say, /does not say how long/);
  assert.match(L.cacheView({ read: 0, write: 0, asked: '1h', until: 0 }, '1h', now).say, /did not keep/);
  assert.match(L.cacheView(null, '1h', now).say, /starts with the next answer/);
  assert.equal(L.cacheView(null, '', now).say, '');
});

test('hidden values are named in plain words', () => {
  assert.equal(L.maskKinds({ email: 1, name: 3, card: 2 }), '3 names, 2 bank cards, 1 e-mail');
  assert.equal(L.maskKinds({ new_kind: 2 }), '2 new_kind'); assert.equal(L.maskKinds(undefined), '');
});

test('shares of the context window', () => {
  assert.deepEqual([[0, 100], [1, 64000], [2000, 64000], [6380, 64000], [58000, 64000], [5, 0]].map(([n, of]) => L.percent(n, of)), ['0%', '<0.1%', '3.1%', '10%', '91%', '0%']);
});

test('an invitation is found in a whole message, and a cut-off one is noticed', () => {
  const far = `/net join iroh://${'ab'.repeat(32)}/${'x'.repeat(22)} @omar#1a2b3c`;
  assert.deepEqual(L.invitation(`Hi!\n\n${far}\n\nSee you`), { friend: '@omar', reach: 'anywhere', broken: false });
  assert.deepEqual(L.invitation('/net join ws://192.168.1.5:8765 @omar#1a2b3c --as lina'), { friend: '@omar', reach: 'here', broken: false });
  assert.deepEqual(L.invitation('ws://192.168.1.5:8765 @omar#1a2b3c').friend, '@omar');
  assert.equal(L.invitation('/net join wss://relay.example.com @omar#1a2b3c').reach, 'anywhere');
  for (const cut of [20, 60, 90, far.length - 13]) assert.equal(L.invitation(far.slice(0, cut)).broken, true, String(cut));
  for (const none of ['', 'hello', '/net join', 'mail me at omar@example.com']) assert.equal(L.invitation(none), null, none);
});

test('where commands run is said plainly, and Docker is offered only when it is there', () => {
  const v = { active: 'win-job', container: false, wants_docker: false, network: 'not blocked', allow_network: false, image: 'alpine', suggested: 'python:3.12', docker: { installed: true, ready: false } };
  assert.match(L.sandboxSay(v), /on this computer.*can reach your files and the network/);
  const items = L.sandboxItems(v);
  assert.deepEqual(items.map((x) => x.change), [{ where: 'auto' }, { where: 'docker' }]);
  assert.match(items[1].title, /python:3.12/); assert.match(items[1].note, /does not answer now/); assert.ok(items[0].current);
  assert.equal(L.sandboxItems({ ...v, docker: { installed: false } }).length, 1);
  assert.match(L.sandboxSay({ ...v, wants_docker: true }), /Docker does not answer.*runs nothing outside/);
  const inside = { ...v, container: true, wants_docker: true, network: 'blocked', image: 'python:3.12' };
  assert.match(L.sandboxSay(inside), /in the image python:3.12, without the network/);
  assert.deepEqual(L.sandboxItems(inside)[2].change, { network: true });
});

test('auto-compact says in tokens when it starts', () => {
  assert.equal(L.autoCompact({ size: 983616, trim_at: 0.6, summarize_at: 0.8 }), 'Auto-compact is on: at 590k tokens (60%) swax shortens old tool results, at 787k tokens (80%) it summarizes older messages.');
});

test('the tokens of a turn say how often the model was called and what came from the cache', () => {
  const t = L.turnTokens({ inputTokens: 1009957, cachedReadTokens: 975936, outputTokens: 1799, totalTokens: 1011756, thoughtTokens: 0 }, 16);
  assert.deepEqual(t.parts, ['in 34k new + 976k cached', 'out 1.8k', '16 calls']);
  assert.match(t.tip, /16 times.*whole chat again: 1M tokens in all\.\n976k of them/);
  assert.deepEqual(L.turnTokens({ inputTokens: 13774, outputTokens: 105, totalTokens: 13879, thoughtTokens: 40 }, 1).parts, ['in 14k', 'out 105', '40 thinking']);
  assert.deepEqual(L.turnTokens({ inputTokens: 500, cachedReadTokens: 900, outputTokens: 5, totalTokens: 505 }).parts, ['in 0 new + 500 cached', 'out 5']);      // an older swax names no calls
  for (const none of [undefined, {}, { totalTokens: 0 }]) assert.deepEqual(L.turnTokens(none, 0), { parts: [], tip: '' });
});

test('the steps in a page can be read, and a password is not shown', () => {
  assert.equal(L.pageSteps({ url: 'http://127.0.0.1:8000', steps: ['type "Username" = admin', 'type "Password" = secret=1', 'click "Log in"'], width: 390 }),
    'http://127.0.0.1:8000\n1. type "Username" = admin\n2. type "Password" = ••••\n3. click "Log in"\nWindow: 390 px wide');
  assert.equal(L.pageSteps({ url: 'index.html' }), 'index.html');
  assert.equal(L.inputLines({ target: '', failed_only: false, keyword: '', timeout: 180 }, 'run_tests'), '');
  assert.equal(L.inputLines({ target: 'tests/test_a.py', failed_only: true, timeout: 180 }, 'run_tests'), 'target: tests/test_a.py\nfailed only: true');
  assert.equal(L.inputLines({ url: 'https://example.com', verify: false, timeout: 9, body: 'a\nurl: https://x' }, 'http_request'),
    'url: https://example.com\nverify: false\ntimeout: 9\nbody: a\n    url: https://x');
});

test('splitStableMarkdown freezes only complete top-level blocks with exact AST equivalence', () => {
  const sample = [
    '# Heading One',
    '',
    'First paragraph with **bold** and `inline`.',
    '',
    '```js',
    'function fast(x) {',
    '  // blank line inside fence must NOT split!',
    '',
    '  return x * 2;',
    '}',
    '```',
    '',
    '- item one',
    '',
    '- loose list item two',
    '  continued indent',
    '',
    '| Col A | Col B |',
    '| --- | --- |',
    '| 1 | 2 |',
    '',
    'Final trailing paragraph still streaming...',
  ].join('\n');

  // Verify open fence never splits inside the fence
  const midFence = sample.slice(0, sample.indexOf('return x * 2;'));
  const cutOpen = L.splitStableMarkdown(midFence);
  assert.ok(cutOpen > 0 && cutOpen <= midFence.indexOf('```js'));
  assert.deepEqual(
    [...L.markdown(midFence.slice(0, cutOpen)), ...L.markdown(midFence.slice(cutOpen))],
    L.markdown(midFence),
  );

  // Verify incremental streaming prefix freezing matches full L.markdown(sample) at every chunk
  let frozen = 0;
  const built = [];
  for (let n = 10; n <= sample.length; n += 17) {
    const partial = sample.slice(0, n);
    const rel = L.splitStableMarkdown(partial.slice(frozen));
    if (rel > 0) {
      built.push(...L.markdown(partial.slice(frozen, frozen + rel)));
      frozen += rel;
    }
    const combined = [...built, ...L.markdown(partial.slice(frozen))];
    assert.deepEqual(combined, L.markdown(partial), `mismatch at char ${n}`);
  }
  const finalCombined = [...built, ...L.markdown(sample.slice(frozen))];
  assert.deepEqual(finalCombined, L.markdown(sample));
  assert.ok(frozen > sample.length / 2, 'should freeze completed blocks before the end');
});

test('the Windows sandbox is offered where it can be used, and says what it downloads', () => {
  const v = { active: 'win-job', network: 'not blocked', allow_network: false, docker: { installed: false }, mxc: { possible: true, ready: false, running: false, percent: 0, problem: '', megabytes: 43 } };
  const item = L.sandboxItems(v)[1];
  assert.deepEqual(item.change, { where: 'mxc' }); assert.match(item.note, /43 MB.*diagnostics/); assert.ok(!item.current);
  assert.equal(L.sandboxItems({ ...v, mxc: { ...v.mxc, possible: false } }).length, 1);
  assert.match(L.sandboxSay({ ...v, mxc: { ...v.mxc, running: true, percent: 34 } }), /34%/);
  assert.match(L.sandboxSay({ ...v, mxc: { ...v.mxc, problem: 'The download failed.' } }), /failed.*as before/);
  const on = { ...v, active: 'mxc', network: 'blocked', mxc: { ...v.mxc, ready: true } };
  assert.match(L.sandboxSay(on), /Windows sandbox, without the network/);
  assert.deepEqual(L.sandboxItems(on).map((x) => [x.current, x.change]), [[false, { where: 'auto' }], [true, { where: 'mxc' }], [false, { network: true }]]);
});
