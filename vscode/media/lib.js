// Pure helpers of the chat panel: Markdown, code colouring and diffs. No DOM here, so Node can test them.
(function (root) {
  'use strict';

  // ------------------------------------------------------------------ diff ---

  /** Line diff of two texts: [{type:' '|'-'|'+', text, a, b}] with 1-based line numbers. */
  function diffLines(before, after) {
    const split = (t) => {
      if (!t) return [];
      const lines = t.split('\n');
      if (lines[lines.length - 1] === '') lines.pop();
      return lines;
    };
    const A = split(before), B = split(after);
    let start = 0, endA = A.length, endB = B.length;
    while (start < endA && start < endB && A[start] === B[start]) start++;
    while (endA > start && endB > start && A[endA - 1] === B[endB - 1]) { endA--; endB--; }
    const rows = [];
    const same = (i, j) => rows.push({ type: ' ', text: A[i], a: i + 1, b: j + 1 });
    for (let i = 0; i < start; i++) same(i, i);
    for (const [op, i, j] of myers(A, B, start, endA, start, endB)) {
      if (op === ' ') same(i, j);
      else if (op === '-') rows.push({ type: '-', text: A[i], a: i + 1 });
      else rows.push({ type: '+', text: B[j], b: j + 1 });
    }
    for (let i = endA, j = endB; i < A.length; i++, j++) same(i, j);
    return rows;
  }

  function myers(A, B, a0, a1, b0, b1) {
    const n = a1 - a0, m = b1 - b0, out = [];
    const replaceAll = () => {
      for (let i = a0; i < a1; i++) out.push(['-', i]);
      for (let j = b0; j < b1; j++) out.push(['+', 0, j]);
      return out;
    };
    if (!n || !m) return replaceAll();
    const max = Math.min(n + m, 1200);              // beyond this, a line by line diff helps nobody
    const mid = max + 1, v = new Int32Array(2 * mid + 1).fill(-1), trace = [];       // v[mid + k]: how far diagonal k got
    v[mid + 1] = 0;
    let found = false;
    for (let d = 0; d <= max && !found; d++) {
      trace.push(v.slice(mid - d - 1, mid + d + 2));                                 // only what step d can look at
      for (let k = -d; k <= d; k += 2) {
        const down = k === -d || (k !== d && v[mid + k - 1] < v[mid + k + 1]);
        let x = down ? v[mid + k + 1] : v[mid + k - 1] + 1, y = x - k;
        while (x < n && y < m && A[a0 + x] === B[b0 + y]) { x++; y++; }
        v[mid + k] = x;
        if (x >= n && y >= m) { found = true; break; }
      }
    }
    if (!found) return replaceAll();
    let x = n, y = m;
    for (let d = trace.length - 1; d >= 0; d--) {
      const w = trace[d], k = x - y;
      const down = k === -d || (k !== d && w[d + k] < w[d + k + 2]);
      const pk = down ? k + 1 : k - 1, px = d ? w[d + 1 + pk] : 0, py = d ? px - pk : 0;
      while (x > px && y > py) { x--; y--; out.push([' ', a0 + x, b0 + y]); }
      if (d) { if (down) out.push(['+', 0, b0 + --y]); else out.push(['-', a0 + --x]); }
    }
    return out.reverse();
  }

  /** Changed lines with `context` lines around them; {type:'gap', count} stands for what is left out. */
  function hunks(rows, context = 3) {
    const keep = new Array(rows.length).fill(false);
    rows.forEach((r, i) => {
      if (r.type !== ' ') for (let j = Math.max(0, i - context); j <= Math.min(rows.length - 1, i + context); j++) keep[j] = true;
    });
    const out = [];
    for (let i = 0; i < rows.length;) {
      if (keep[i]) { out.push(rows[i++]); continue; }
      let j = i;
      while (j < rows.length && !keep[j]) j++;
      if (j - i < 3 && rows.length > j - i) { while (i < j) out.push(rows[i++]); continue; }       // shorter than the note about it
      out.push({ type: 'gap', count: j - i });
      i = j;
    }
    return markPairs(out);
  }

  /** For a removed line followed by its new version: which part of each really changed (row.mark). */
  function markPairs(rows) {
    for (let i = 0; i < rows.length;) {
      if (rows[i].type !== '-') { i++; continue; }
      let d = i; while (d < rows.length && rows[d].type === '-') d++;
      let p = d; while (p < rows.length && rows[p].type === '+') p++;
      if (d - i === p - d) {
        for (let k = 0; k < d - i; k++) {
          const x = rows[i + k].text, y = rows[d + k].text, most = Math.min(x.length, y.length);
          let s = 0; while (s < most && x[s] === y[s]) s++;
          let e = 0; while (e < most - s && x[x.length - 1 - e] === y[y.length - 1 - e]) e++;
          if ((s + e) * 2 >= most && s + e > 0) {      // mostly the same line
            rows[i + k].mark = [s, x.length - e];
            rows[d + k].mark = [s, y.length - e];
          }
        }
      }
      i = Math.max(p, i + 1);
    }
    return rows;
  }

  function countChanges(rows) {
    let added = 0, removed = 0;
    for (const r of rows) { if (r.type === '+') added++; else if (r.type === '-') removed++; }
    return { added, removed };
  }

  /** The separate changes of a file, as git would group them: [{index, oldStart, oldEnd, newStart, newEnd, added, removed, rows}].
   *  oldStart..oldEnd and newStart..newEnd are 0-based line ranges, so one hunk can be taken back alone. */
  function changeHunks(before, after, context = 3) {
    const norm = (t) => (t == null ? null : String(t).replace(/\r\n?/g, '\n'));
    const rows = diffLines(norm(before), norm(after)), at = [];
    let a = 0, b = 0;
    rows.forEach((r) => { at.push([a, b]); if (r.type !== '+') a++; if (r.type !== '-') b++; });
    at.push([a, b]);
    const out = [];
    for (let i = 0; i < rows.length;) {
      if (rows[i].type === ' ') { i++; continue; }
      let last = i, quiet = 0;
      for (let j = i + 1; j < rows.length; j++) {
        if (rows[j].type !== ' ') { last = j; quiet = 0; } else if (++quiet > context * 2) break;
      }
      const lo = Math.max(0, i - context), hi = Math.min(rows.length, last + 1 + context), shown = rows.slice(lo, hi), first = rows[i];
      out.push({ index: out.length + 1, oldStart: at[i][0], oldEnd: at[last + 1][0], newStart: at[i][1], newEnd: at[last + 1][1],
        ...countChanges(shown), rows: shown, line: first.b || first.a || 1 });
      i = last + 1;
    }
    return out;
  }

  /** The text of `after` with ONLY hunk number `index` (1-based) taken back; every other change stays. null if there is no such hunk. */
  /** `next` (\n only) as it must be written over `raw`: each line that stays keeps its own line end, a new one takes that of the line before it. */
  function withLineEnds(raw, next) {
    if (!raw.includes('\r\n')) return next;
    const old = raw.split('\n'), ends = old.map((l) => (l.endsWith('\r') ? '\r\n' : '\n'));
    if (!ends.slice(0, -1).includes('\n')) return next.replace(/\n/g, '\r\n');
    let at = 0, last = ends[0], out = '';
    const lines = next.split('\n'), tail = lines.pop(), texts = [];
    for (const r of diffLines(raw.replace(/\r\n/g, '\n'), next)) {
      if (r.type !== '+') last = ends[at++] || last;
      if (r.type !== '-') texts.push(last);
    }
    lines.forEach((l, i) => { out += l + (texts[i] || last); });
    return out + tail;
  }

  function revertHunkText(before, after, index, context = 3) {
    const norm = (t) => (t == null ? null : String(t).replace(/\r\n?/g, '\n'));
    const bNorm = norm(before), aNorm = norm(after);
    const h = changeHunks(bNorm, aNorm, context)[index - 1];
    if (!h) return null;
    const split = (t) => { if (!t) return []; const l = t.split('\n'); if (l[l.length - 1] === '') l.pop(); return l; };
    const A = split(bNorm), B = split(aNorm);
    const lines = [...B.slice(0, h.newStart), ...A.slice(h.oldStart, h.oldEnd), ...B.slice(h.newEnd)];
    if (!lines.length) return '';
    if (bNorm !== null && lines.length === A.length && lines.every((l, i) => l === A[i])) return bNorm;
    const endsLine = h.newEnd >= B.length ? (bNorm || '').endsWith('\n') || (!bNorm && (aNorm || '').endsWith('\n')) : (aNorm || '').endsWith('\n');
    return lines.join('\n') + (endsLine ? '\n' : '');
  }
  // ---------------------------------------------------------------- colour ---

  const WORDS = {
    js: 'async await break case catch class const continue default delete do else export extends finally for from function get if import in instanceof let new of return set static super switch this throw try typeof var void while yield interface type enum implements private public protected readonly namespace declare as',
    py: 'and as assert async await break class continue def del elif else except finally for from global if import in is lambda match case nonlocal not or pass raise return try while with yield self',
    sh: 'if then else elif fi for in do done while case esac function return export local echo cd exit set source sudo param foreach',
    c: 'auto break case catch class const continue default defer delete do else enum extern final finally fn for foreach func go goto if impl implements import in include interface let loop match mod move mut namespace new override package private protected pub public range return select sizeof static struct super switch template this throw trait try type typedef typename union unsafe use using var virtual void volatile where while yield string int long bool boolean float double char byte',
    sql: 'select from where insert into values update set delete create table index view drop alter add primary key foreign references join left right inner outer on group by order having limit offset union all distinct as and or not null is in like between case when then else end begin commit rollback',
    css: 'important media supports keyframes import from to',
  };
  const LANG = {};
  for (const [to, names] of Object.entries({
    js: 'js jsx ts tsx mjs cjs javascript typescript json jsonc vue svelte', py: 'py python pyi toml ini cfg',
    sh: 'sh bash zsh shell console powershell ps1 dockerfile docker yaml yml make makefile env', sql: 'sql',
    c: 'c h cpp cc hpp cs java kt kotlin swift go rs rust php rb ruby scala dart zig lua', css: 'css scss less',
    html: 'html xml svg htm',
  })) for (const n of names.split(' ')) LANG[n] = to;
  const LITERAL = new Set('true false null undefined None True False nil NaN'.split(' '));
  const sets = Object.fromEntries(Object.entries(WORDS).map(([k, v]) => [k, new Set(v.split(' '))]));

  const RULES = {
    js: /(\/\/.*|\/\*[\s\S]*?(?:\*\/|$))|("(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?|`(?:[^`\\]|\\.)*`?)|(\b(?:0x[\da-f]+|\d[\d_]*(?:\.\d+)?(?:e[+-]?\d+)?)\b)|([A-Za-z_$][\w$]*)/gi,
    py: /(#.*)|("""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|"(?:[^"\\\n]|\\.)*"?|'(?:[^'\\\n]|\\.)*'?)|(\b(?:0x[\da-f]+|\d[\d_]*(?:\.\d+)?(?:e[+-]?\d+)?)\b)|([A-Za-z_]\w*)/gi,
    sql: /(--.*|\/\*[\s\S]*?(?:\*\/|$))|('(?:[^'\n]|'')*'?|"[^"\n]*"?)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_]\w*)/gi,
    css: /(\/\*[\s\S]*?(?:\*\/|$))|("[^"\n]*"?|'[^'\n]*'?)|(#[\da-f]{3,8}\b|\b\d+(?:\.\d+)?(?:px|em|rem|%|vh|vw|s|ms|fr|deg)?)|([A-Za-z_-][\w-]*)/gi,
    html: /(<!--[\s\S]*?(?:-->|$))|("[^"\n]*"?|'[^'\n]*'?)|(&\w+;)|(<\/?[A-Za-z][\w-]*|\/?>)/gi,
  };
  RULES.c = RULES.js; RULES.sh = /((?<![\w$&{])#.*)|("(?:[^"\\]|\\.)*"?|'[^']*'?)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_][\w-]*)/gi;

  function langOf(name) {
    const n = String(name || '').toLowerCase();
    return LANG[n] || LANG[n.split(/[\\/]/).pop().split('.').pop()] || '';
  }

  /** Coloured parts of `text`: [[class, string]], class '' for plain. */
  function colour(text, lang) {
    const rule = RULES[lang];
    if (!rule || text.length > 60000) return [['', text]];
    const out = [];
    let at = 0;
    const push = (cls, s) => {
      if (!s) return;
      const last = out[out.length - 1];
      if (last && last[0] === cls) last[1] += s; else out.push([cls, s]);
    };
    for (const m of text.matchAll(rule)) {
      push('', text.slice(at, m.index));
      at = m.index + m[0].length;
      let cls = '';
      if (m[1]) cls = 'c'; else if (m[2]) cls = 's'; else if (m[3]) cls = 'n';
      else if (lang === 'html') cls = 'k';
      else if (LITERAL.has(m[4])) cls = 'n';
      else if (sets[lang] && sets[lang].has(lang === 'sql' ? m[4].toLowerCase() : m[4])) cls = 'k';
      else if (text[at] === '(') cls = 'f';
      push(cls, m[0]);
    }
    push('', text.slice(at));
    return out;
  }

  /** Splits coloured parts at a [start, end) range, adding `marked` to the parts inside it. */
  function withMark(parts, mark) {
    if (!mark || mark[0] >= mark[1]) return parts.map(([c, s]) => [c, s, false]);
    const out = [];
    let at = 0;
    for (const [c, s] of parts) {
      const cuts = [0, Math.max(0, Math.min(s.length, mark[0] - at)), Math.max(0, Math.min(s.length, mark[1] - at)), s.length];
      for (let i = 0; i < 3; i++) if (cuts[i + 1] > cuts[i]) out.push([c, s.slice(cuts[i], cuts[i + 1]), i === 1]);
      at += s.length;
    }
    return out;
  }

  // -------------------------------------------------------------- markdown ---
  // Nodes are strings or [tag, attributes, ...children]. The panel makes elements of them with
  // textContent, so nothing a model writes can become HTML.

  const DEEP = 12, WORK = 2e7;          // nesting, and characters looked at: more than any real text needs

  function inline(text, depth = 0) {
    const out = [];
    if (depth > DEEP) return [text];
    let rest = text, work = 0;
    const rules = [
      [/^(`{1,20})([\s\S]*?[^`])\1(?!`)/, (m) => ['code', {}, m[2].replace(/^ (.*) $/, '$1')]],
      [/^\*\*(?=\S)([\s\S]*?\S)\*\*(?!\*)/, (m) => ['strong', {}, ...inline(m[1], depth + 1)]],
      [/^__(?=\S)([\s\S]*?\S)__(?!\w)/, (m) => ['strong', {}, ...inline(m[1], depth + 1)]],
      [/^~~(?=\S)([\s\S]*?\S)~~/, (m) => ['s', {}, ...inline(m[1], depth + 1)]],
      [/^\*(?=[^\s*])([^*]*[^\s*])\*(?!\*)/, (m) => ['em', {}, ...inline(m[1], depth + 1)]],
      [/^_(?=[^\s_])([^_]*[^\s_])_(?!\w)/, (m) => ['em', {}, ...inline(m[1], depth + 1)]],
      [/^!?\[([^\]\n]*)\]\(\s*<?([^\s()<>]*(?:\([^\s()]*\)[^\s()<>]*)*)>?(?:\s+"[^"]*")?\s*\)/, (m) => link(m[2], inline(m[1] || m[2], depth + 1))],
      [/^<(https?:\/\/[^\s<>]+)>/, (m) => link(m[1], [m[1]])],
      [/^https?:\/\/[^\s<>()\[\]"'`]*[^\s<>()\[\]"'`.,;:!?]/, (m) => link(m[0], [m[0]])],
      [/^\\([\\`*_{}\[\]()#+\-.!|~>])/, (m) => m[1]],
      [/^ {2,}\n|^\\\n/, () => ['br', {}]],
    ];
    let plain = '', before = '';
    const flush = () => { if (plain) out.push(plain); plain = ''; };
    while (rest) {
      let hit = null;
      if (/[`*_~\[]/.test(rest[0]) && (work += rest.length) > WORK) { plain += rest; break; }
      if (/[`*_~!\[<h\\ ]/.test(rest[0]) && !((rest[0] === '_' || rest[0] === 'h') && /\w/.test(before))) {
        for (const [re, make] of rules) { const m = re.exec(rest); if (m) { hit = [m, make(m)]; break; } }
      }
      if (hit) {
        flush(); out.push(hit[1]);
        before = hit[0][0].slice(-1); rest = rest.slice(hit[0][0].length);
      } else {
        before = rest[0]; plain += rest[0]; rest = rest.slice(1);
      }
    }
    flush();
    return out;
  }

  function link(href, children) {
    if (/^(https?:|mailto:)/i.test(href)) return ['a', { href }, ...children];
    if (/^[a-z][\w+.-]+:/i.test(href) && !/^[a-z]:[\\/]/i.test(href)) return ['span', {}, ...children];     // javascript:, command: ...
    return ['a', { file: safeDecode(href) }, ...children];
  }
  function safeDecode(s) { try { return decodeURIComponent(s); } catch { return s; } }

  const BULLET = /^(\s*)([-*+]|\d{1,9}[.)])(\s+|$)/;
  const cells = (row) => row.trim().replace(/^\||\|$/g, '').split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, '|'));

  function markdown(text) { return blocks(String(text).replace(/\r\n?/g, '\n').replace(/\t/g, '    ').split('\n')); }

  /** Highest character index in `text` where all preceding top-level blocks are guaranteed complete and
   *  cannot merge with anything appended after it (so streaming render can freeze prefix DOM nodes in O(1)). */
  function splitStableMarkdown(text) {
    const s = String(text || '');
    if (!s) return 0;
    const norm = s.replace(/\r\n?/g, '\n');
    // Only split on raw-index-aligned `\n` positions (if input had `\r`, fall back to 0 so slice offsets stay exact)
    if (norm.length !== s.length) return 0;
    let i = 0, fenceChar = '', fenceLen = 0, inList = false, lastCut = 0;
    while (i < s.length) {
      const nl = s.indexOf('\n', i);
      const end = nl < 0 ? s.length : nl;
      const line = s.slice(i, end);
      const nextPos = nl < 0 ? s.length : nl + 1;
      if (fenceChar) {
        const trimmed = line.trim();
        if (trimmed.length >= fenceLen && trimmed[0] === fenceChar && trimmed === fenceChar.repeat(trimmed.length)) {
          fenceChar = ''; fenceLen = 0;
        }
        i = nextPos; continue;
      }
      const fm = /^(\s*)(`{3,}|~{3,})\s*([^\s`]*)?.*$/.exec(line);
      if (fm) { fenceChar = fm[2][0]; fenceLen = fm[2].length; inList = false; i = nextPos; continue; }
      if (!line.trim()) {
        // Peek ahead past any consecutive blank lines to the next non-blank line
        let j = nextPos;
        while (j < s.length) {
          const nl2 = s.indexOf('\n', j);
          const end2 = nl2 < 0 ? s.length : nl2;
          const peek = s.slice(j, end2);
          if (peek.trim()) {
            const indented = /^\s/.test(peek);
            const isBullet = BULLET.test(peek);
            const isQuote = /^\s{0,3}>/.test(peek);
            // Safe boundary when the next line starts a fresh unindented top-level block
            // and cannot extend a loose list or blockquote
            if (!indented && !(inList && isBullet) && !isQuote) {
              lastCut = j;
              if (!isBullet) inList = false;
            }
            break;
          }
          j = nl2 < 0 ? s.length : nl2 + 1;
        }
        i = nextPos; continue;
      }
      if (BULLET.test(line)) inList = true;
      else if (!/^\s/.test(line)) inList = false;
      i = nextPos;
    }
    return lastCut;
  }

  function blocks(lines, depth = 0) {
    const out = [];
    if (depth > DEEP) return [['p', {}, lines.join('\n')]];
    let i = 0;
    const isStart = (l, next) => /^\s{0,3}(#{1,6}\s|>|(`{3,}|~{3,}))/.test(l) || BULLET.test(l) || /^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(l)
      || (l.includes('|') && (next || '').includes('-') && (next || '').includes('|') && /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(next));
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      let m;
      if ((m = /^(\s*)(`{3,}|~{3,})\s*([^\s`]*)?.*$/.exec(line))) {
        const body = [], close = new RegExp('^\\s*' + m[2][0] + '{' + m[2].length + ',}\\s*$');
        i++;
        while (i < lines.length && !close.test(lines[i])) body.push(lines[i++].replace(new RegExp('^\\s{0,' + m[1].length + '}'), ''));
        const closed = i < lines.length;
        i++;
        out.push(['pre', { lang: m[3] || '', open: !closed }, body.join('\n')]);
      } else if ((m = /^\s{0,3}(#{1,6})\s+(.*)$/.exec(line))) {
        const words = m[2].trimEnd(); let n = words.length;
        while (words[n - 1] === '#') n--;
        const bare = words.slice(0, n);
        out.push(['h' + m[1].length, {}, ...inline(/\s$/.test(bare) || !bare ? bare.trimEnd() : words)]); i++;
      } else if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(line)) {
        out.push(['hr', {}]); i++;
      } else if (/^\s{0,3}>/.test(line)) {
        const body = [];
        while (i < lines.length && lines[i].trim() && (/^\s{0,3}>/.test(lines[i]) || !isStart(lines[i], lines[i + 1]))) body.push(lines[i++].replace(/^\s{0,3}> ?/, ''));
        out.push(['blockquote', {}, ...blocks(body, depth + 1)]);
      } else if (BULLET.test(line)) {
        const got = list(lines, i, depth); out.push(got[0]); i = got[1];
      } else if (isStart(line, lines[i + 1])) {
        const head = cells(line), align = cells(lines[i + 1]).map((c) => (/^:-+:$/.test(c) ? 'center' : /-:$/.test(c) ? 'right' : ''));
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes('|')) rows.push(cells(lines[i++]));
        const tr = (tag, r) => ['tr', {}, ...head.map((_, c) => [tag, align[c] ? { align: align[c] } : {}, ...inline(r[c] || '')])];
        out.push(['table', {}, ['thead', {}, tr('th', head)], ['tbody', {}, ...rows.map((r) => tr('td', r))]]);
      } else {
        const body = [line.trim()];
        i++;
        while (i < lines.length && lines[i].trim() && !isStart(lines[i], lines[i + 1])) body.push(lines[i++].trimStart());
        out.push(['p', {}, ...inline(body.join('\n'))]);
      }
    }
    return out;
  }

  function list(lines, i, depth) {
    const first = BULLET.exec(lines[i]), indent = first[1].length, ordered = /\d/.test(first[2]);
    const items = [];
    let loose = false;
    while (i < lines.length) {
      const m = BULLET.exec(lines[i]);
      if (!m || m[1].length < indent || m[1].length > indent + 1 || /\d/.test(m[2]) !== ordered) break;
      const inner = m[1].length + m[2].length + Math.min(Math.max(m[3].length, 1), 4);
      const body = [lines[i].slice(m[0].length)];
      i++;
      while (i < lines.length) {
        const l = lines[i], lead = l.length - l.trimStart().length;
        if (!l.trim()) {
          let n = i + 1; while (n < lines.length && !lines[n].trim()) n++;
          const next = lines[n];
          if (next === undefined || next.length - next.trimStart().length <= indent) break;
          body.push(''); i++; loose = true; continue;
        }
        if (lead > indent + 1) body.push(l.slice(Math.min(lead, inner)));
        else if (BULLET.test(l) || /^\s{0,3}(#{1,6}\s|>|`{3,}|~{3,})/.test(l)) break;
        else body.push(l.trimStart());
        i++;
      }
      const attrs = {}, task = /^\[([ xX])\]\s+/.exec(body[0]);
      if (task) { attrs.task = task[1] === ' ' ? 'open' : 'done'; body[0] = body[0].slice(task[0].length); }
      let inside = blocks(body, depth + 1);
      if (!loose && inside[0] && inside[0][0] === 'p') inside = [...inside[0].slice(2), ...inside.slice(1)];
      items.push(['li', attrs, ...inside]);
      let j = i;                                   // blank lines between two items
      while (j < lines.length && !lines[j].trim()) j++;
      const nx = j < lines.length && BULLET.exec(lines[j]);
      if (j > i && nx && nx[1].length >= indent && nx[1].length <= indent + 1 && /\d/.test(nx[2]) === ordered) i = j;
    }
    const start = ordered ? parseInt(first[2], 10) : 1;
    return [[ordered ? 'ol' : 'ul', ordered && start !== 1 ? { start } : {}, ...items], i];
  }

  // ----------------------------------------------------------------- words ---

  /** A share of the context window: 14%, 3.1%, <0.1%, 0%. */
  function percent(n, of) {
    const p = of ? (100 * n) / of : 0;
    return !p ? '0%' : p < 0.1 ? '<0.1%' : p < 9.95 ? `${p.toFixed(1)}%` : `${Math.round(p)}%`;
  }
  function short(n) {
    n = Number(n) || 0;
    if (n < 1000) return String(Math.round(n));
    if (n < 999500) return (n / 1000).toFixed(n < 9950 ? 1 : 0).replace(/\.0$/, '') + 'k';
    return (n / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
  }
  /** When swax makes room by itself. In tokens: 80% of a large model is a lot. */
  function autoCompact(v) {
    const at = (share) => `${short(share * v.size)} tokens (${percent(share, 1)})`;
    return `Auto-compact is on: at ${at(v.trim_at)} swax shortens old tool results, at ${at(v.summarize_at)} it summarizes older messages.`;
  }
  /** What a turn has used, for the line under it. Each call of the model reads the whole chat again: "1M in" alone looks wrong. */
  function turnTokens(u, calls) {
    if (!u || !u.totalTokens) return { parts: [], tip: '' };
    const all = u.inputTokens || 0, cached = Math.min(all, u.cachedReadTokens || 0), many = calls > 1;
    const parts = [cached ? `in ${short(all - cached)} new + ${short(cached)} cached` : `in ${short(all)}`, `out ${short(u.outputTokens)}`, u.thoughtTokens && `${short(u.thoughtTokens)} thinking`, many && `${calls} calls`];
    const tip = [many ? `swax called the model ${calls} times. Each call reads the whole chat again: ${short(all)} tokens in all.` : `The model read ${short(all)} tokens.`,
      cached ? `${short(cached)} of them came from the provider's cache, which usually costs much less.` : ''];
    return { parts: parts.filter(Boolean), tip: tip.filter(Boolean).join('\n') };
  }
  function duration(ms) {
    const s = Math.max(0, ms) / 1000;
    if (s < 10) return s.toFixed(1).replace(/\.0$/, '') + 's';
    if (s < 59.5) return Math.round(s) + 's';
    const t = Math.round(s);
    return Math.floor(t / 60) + 'm ' + (t % 60) + 's';
  }
  /** Text without terminal colour codes, and with progress lines (\r) reduced to their last state. */
  function plainOutput(t) {
    return String(t).replace(/\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?/g, '').replace(/\r\n/g, '\n').replace(/^.*\r(?!$)/gm, '');
  }
  /** Text with a terminal's colour codes, in pieces: [{t, c: class names, href}]. `style` goes on from one call to the next. */
  function ansi(text, style = {}) {
    const out = [], add = (t) => {
      const c = [style.r ? 'rev' : '', style.fg !== undefined ? `fg${style.fg}` : '', style.b && 'b', style.d && 'd', style.i && 'i', style.u && 'u'].filter(Boolean).join(' ');
      for (const part of t.split(/(https?:\/\/[^\s<>"'`│]*[^\s<>"'`│.,;:!?)\]])/)) if (part) out.push(/^https?:\/\//.test(part) ? { t: part, c, href: part } : { t: part, c });
    };
    let from = 0;
    for (const m of text.matchAll(/\x1b\[([\d;]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\r(?!\n)/g)) {
      add(text.slice(from, m.index)); from = m.index + m[0].length;
      if (m[2] !== 'm') continue;
      const codes = (m[1] || '0').split(';').map(Number);
      for (let i = 0; i < codes.length; i++) {
        const n = codes[i];
        if (n === 0) for (const k of Object.keys(style)) delete style[k];
        else if (n === 1) style.b = true; else if (n === 2) style.d = true; else if (n === 3) style.i = true; else if (n === 4) style.u = true; else if (n === 7) style.r = true;
        else if (n === 22) { delete style.b; delete style.d; } else if (n === 23) delete style.i; else if (n === 24) delete style.u; else if (n === 27) delete style.r; else if (n === 39) delete style.fg;
        else if (n >= 30 && n <= 37) style.fg = n - 30; else if (n >= 90 && n <= 97) style.fg = n - 82;
        else if (n === 38 || n === 48) i += codes[i + 1] === 5 ? 2 : 4;
      }
    }
    add(text.slice(from));
    return out;
  }

  /** Rank of `path` for what was typed after @ (lower is better), or -1. */
  function rank(path, typed) {
    const p = path.toLowerCase(), q = typed.toLowerCase().replace(/\\/g, '/'), name = p.split('/').pop();
    if (!q) return p.split('/').length;
    if (name === q) return 0;
    if (name.startsWith(q)) return 1 + name.length / 1000;
    if (name.includes(q)) return 2 + name.length / 1000;
    if (p.includes(q)) return 3 + p.length / 1000;
    let at = -1, spread = 0;
    for (const ch of q) { const n = p.indexOf(ch, at + 1); if (n < 0) return -1; if (at >= 0) spread += n - at - 1; at = n; }
    return 4 + spread;
  }

  /** The prompt cache: what the button shows, from what the provider said about the last answer. No confirmed time, no countdown. */
  const KEEP = { '': 'swax asks for nothing', '5m': '5 minutes', '1h': '1 hour' };
  function cacheView(cache, keep, now = Date.now()) {
    const c = cache || {}, left = c.until ? Math.ceil((c.until - now) / 1000) : 0, used = c.read > 0 || c.write > 0;
    const clock = left > 0 ? (left >= 3600 ? '60:00' : `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`) : '';
    const say = clock ? `Kept for another ${clock}. A message sent before that costs less`
      : c.until ? 'The time is over. The next message is read at the full price and starts it again'
      : used ? 'The provider used a cache by itself, and does not say how long it keeps it'
      : !cache ? (keep ? 'The time starts with the next answer' : '')
      : c.asked ? 'The provider did not keep the last message. It may be too short, or this model has no such cache' : 'The provider reported no cache for the last answer';
    return { clock, low: left > 0 && left <= 60, say, chosen: KEEP[keep] || KEEP[''] };
  }

  /** What swax wants to do in a page, line by line. A typed password is not shown. */
  function pageSteps(i) {
    const steps = Array.isArray(i.steps) ? i.steps : i.steps ? String(i.steps).split(/\s+\|\s+|\n/) : [];
    return [i.url, ...steps.map((s, n) => `${n + 1}. ${/^\s*type\b.*pass(word|code)?.*=/i.test(s) ? String(s).replace(/=.*$/s, '= ••••') : s}`), i.width && i.width !== 1280 ? `Window: ${i.width} px wide` : ''].filter(Boolean).join('\n');
  }

  /** Where commands run, in one or two sentences, and what can be chosen instead. */
  function sandboxSay(v) {
    const net = v.network === 'blocked' ? 'without the network' : 'with the network';
    if (v.container) return `Commands run in Docker, in the image ${v.image}, ${net}. They see only this project, not your other files.`;
    if (v.wants_docker) return `You chose Docker (${v.image}), but Docker does not answer. swax asks to start it at the next command, and runs nothing outside of it.`;
    if (v.active === 'mxc') return `Commands run in the Windows sandbox, ${net}. They can change only this project, and read only it and your programs.`;
    if (v.mxc && v.mxc.running) return `Downloading the Windows sandbox: ${v.mxc.percent}%. It is switched on when it is there. Until then commands run as before.`;
    if (v.mxc && v.mxc.problem) return `${v.mxc.problem} Commands run as before.`;
    if (v.active === 'off') return 'Commands run on this computer without any sandbox.';
    if (['win-job', 'workspace'].includes(v.active)) return 'Commands run on this computer. swax hides your keys from them and can stop all they start, but they can reach your files and the network.';
    return `Commands run on this computer in the sandbox ${v.active}, ${net}.`;
  }
  function sandboxItems(v) {
    const where = 'Where commands of this chat run', docker = v.container || v.wants_docker, image = docker ? v.image : v.suggested || v.image;
    const items = [{ group: where, title: 'On this computer', note: 'With the programs you have here', icon: 'computer', current: !docker && v.active !== 'mxc', change: { where: 'auto' } }];
    if (v.mxc && v.mxc.possible) items.push({ group: where, title: 'In the Windows sandbox', note: v.mxc.ready ? 'Commands can change only this project. It sends Microsoft basic diagnostics, which can\'t be turned off'
      : v.mxc.running ? `Downloading: ${v.mxc.percent}%. Click to look again` : `Commands can change only this project. Click to download it from Microsoft once (${v.mxc.megabytes} MB). It sends Microsoft basic diagnostics, which can't be turned off`, icon: 'shield', current: v.active === 'mxc', change: { where: 'mxc' } });
    if (v.docker.installed) items.push({ group: where, title: `In Docker: ${image}`, note: `${v.docker.ready ? 'Docker is running' : 'Docker does not answer now'}. Your programs and packages are not in it: swax installs them there, which needs the network. The first use may download over 1 GB`, icon: 'shield', current: docker, change: { where: 'docker' } });
    if (docker || v.active === 'mxc') items.push({ group: 'Network for these commands', title: v.allow_network ? 'On' : 'Off', note: v.allow_network ? 'Click to turn it off' : docker ? 'Click to turn it on. A web app in Docker needs it, so that a browser can open it' : 'Click to turn it on. swax asks by itself when one command needs it', icon: 'net', current: v.allow_network, change: { network: !v.allow_network } });
    return items;
  }

  /** What kind of value a placeholder stands for, in words. */
  const HIDDEN = { email: ['e-mail', 'e-mails'], name: ['name', 'names'], phone: ['phone number', 'phone numbers'], card: ['bank card', 'bank cards'], iban: ['bank account', 'bank accounts'], ssn: ['social security number', 'social security numbers'],
    id: ['ID number', 'ID numbers'], address: ['address', 'addresses'], born: ['birth date', 'birth dates'], secret: ['key or password', 'keys or passwords'], ip: ['IP address', 'IP addresses'], money: ['salary or amount', 'salaries or amounts'] };
  const maskKind = (kind, n = 1) => (HIDDEN[kind] || [kind, kind])[n === 1 ? 0 : 1];
  /** {name: 2, email: 1} -> "2 names, 1 e-mail" */
  const maskKinds = (kinds) => Object.entries(kinds || {}).sort((a, b) => b[1] - a[1]).map(([kind, n]) => `${n} ${maskKind(kind, n)}`).join(', ');

  /** The invitation in a pasted text: who it is from and how it connects, or null. `broken`: something is missing. */
  function invitation(text) {
    const m = /\/net\s+join\s+(\S+)(?:\s+(@[a-z0-9_-]+#[0-9a-f]+))?/i.exec(text) || /^\s*(\S+:\/\/\S+)\s+(@[a-z0-9_-]+#[0-9a-f]+)\s*$/i.exec(text);
    if (!m) return null;
    const far = /^iroh:/i.test(m[1]);
    return { friend: (m[2] || '').split('#')[0], reach: far || /^wss:/i.test(m[1]) ? 'anywhere' : 'here', broken: !m[2] || (far && !/^iroh:\/\/[0-9a-f]{64}\/[\w-]{22}$/.test(m[1])) };
  }

  // ------------------------------------------------------------- commands ---

  const COMMAND_GROUPS = [
    ['Chat', 'clock', '/new /history /clear /resume /fork /sessions /rename /export /rewind /compact /context /usage /cost /pending /steer /btw /followup /stop'],
    ['Add to your message', 'plus', '/add /voice /find'],
    ['Model', 'chip', '/model /list /provider /route /budget /effort /cache'],
    ['Code and project', 'edit', '/init /plan /review /diff /changes /gates /pr /autopilot /workflows /todos /memory /scratch /lsp'],
    ['Helpers and teams', 'agent', '/spawn /agents /to /close /subagent /bg /view /swarm /team /board /merge'],
    ['Safety and permissions', 'shield', '/mode /permissions /apps /guardrails /sandbox /docker /mask /computer'],
    ['Tools and add-ons', 'execute', '/tools /skills /mcp /hooks /artifact /channels /web'],
    ['Swax Network', 'net', '/net /chat /peers /borrow'],
    ['Settings, help and checks', 'list', '/help /settings /status /doctor /verbose /update /replay /eval /bench /opik /restart /exit'],
  ].map(([title, icon, names]) => ({ title, icon, names: names.split(' ') }));
  const OTHER_GROUPS = { skill: ['Skills', 'read'], project: ['Commands of this project', 'execute'] };

  /** Every command once, in groups and in their order. `own`: what the editor does itself; `listed`: what swax can do. */
  function commandGroups(own, listed) {
    const mine = new Map(own.map((c) => [c.name, c])), rows = new Map();
    for (const c of listed) rows.set(c.name, { usage: c.name, options: [], aliases: [], ...c });
    for (const c of own) { const l = rows.get(c.name); rows.set(c.name, { usage: c.name, options: [], ...l, ...c, aliases: l ? l.aliases : [] }); }
    const place = (c) => { const g = COMMAND_GROUPS.findIndex((x) => x.names.includes(c.name)); return c.kind in OTHER_GROUPS && !c.run ? [COMMAND_GROUPS.length + (c.kind === 'skill' ? 2 : 1), 0] : g < 0 ? [COMMAND_GROUPS.length, 0] : [g, COMMAND_GROUPS[g].names.indexOf(c.name)]; };
    return [...rows.values()].map((c, i) => ({ c, i, at: place(c) })).sort((a, b) => a.at[0] - b.at[0] || a.at[1] - b.at[1] || a.i - b.i).map(({ c, at }) => {
      const g = COMMAND_GROUPS[at[0]], [title, icon] = g ? [g.title, g.icon] : at[0] === COMMAND_GROUPS.length ? ['More commands', 'execute'] : OTHER_GROUPS[c.kind];
      return { ...c, group: title, ic: c.ic || icon, aliases: c.aliases.filter((a) => a.startsWith('/') && !mine.has(a)) };
    });
  }
  /** The first line is how it is written, then what it can be given. */
  function commandTip(c) {
    return [c.usage, c.about, ...c.options.slice(0, 6).map(([k, v]) => `${k}: ${v}`), ...(c.options.length > 6 ? ['…'] : []), ...(c.aliases.length ? [`Also ${c.aliases.join(', ')}`] : [])].join('\n');
  }

  /** Enter takes the first one of the list: that is the command which is written out, not a longer one (/mode, /model). */
  const typedFirst = (items, typed) => [...items].sort((a, b) => (b.name === typed) - (a.name === typed));

  /** The file name being typed after @, or null. After /chat, /net and /borrow an @ is a person. */
  const typedFile = (before) => (/^\/(?:chat|net|borrow)\s/i.test(before) ? null : /(?:^|\s)@([^\s"@]*)$/.exec(before));

  /** What a tool gets, for the question before it runs: a line for each value that says something. Values never look like a line of ours. */
  function inputLines(input, tool) {
    const tests = tool === 'run_tests', says = (k, v) => !(v === '' || v == null || (typeof v === 'object' && !Object.keys(v).length) || (tests && (v === false || k === 'timeout')));
    return Object.entries(input || {}).filter(([k, v]) => says(k, v)).map(([k, v]) => `${k.replace(/_/g, ' ')}: ${(typeof v === 'string' ? v : JSON.stringify(v, null, 2)).replace(/\r?\n|\r/g, '\n    ')}`).join('\n');
  }

  const api = { inputLines, typedFile, typedFirst, commandGroups, commandTip, ansi, invitation, cacheView, sandboxSay, sandboxItems, pageSteps, maskKind, maskKinds, diffLines, hunks, countChanges, changeHunks, revertHunkText, withLineEnds, langOf, colour, withMark, markdown, splitStableMarkdown, inline, short, autoCompact, turnTokens, percent, duration, plainOutput, rank };
  if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.SwaxLib = api;
})(typeof self !== 'undefined' ? self : this);
