// The chat panel. It draws the list of events it gets from the extension and sends back what the user does.
(function () {
  'use strict';
  const L = window.SwaxLib, vscode = acquireVsCodeApi(), $app = document.getElementById('app');
  const send = (t, more) => vscode.postMessage({ t, ...more });

  // ---------------------------------------------------------------- pieces ---

  const ICONS = {
    slash: 'M2.2 2.8h11.600v10.400H2.200zM9.600 5.300l-3.200 5.400',
    sound: 'M3 6v4M5.500 3.500v9M8 5.500v5M10.500 2.500v11M13 6v4', video: 'M1.800 4h8.400v8H1.800zM10.200 7l4-2.300v6.600l-4-2.300',
    computer: 'M1.800 2.800h12.400v8.400H1.800zM8 11.200v2.300M5.200 13.500h5.600', computing: 'M14.200 6.500V2.800H1.800v8.400h4.700M4.500 13.500h2.700M8.200 6.800l5.900 2.300-2.500 1.100-1.100 2.600z',
    mic: 'M8 1.800a2 2 0 00-2 2v4a2 2 0 004 0v-4a2 2 0 00-2-2zM3.800 7.500a4.200 4.200 0 008.400 0M8 11.700v2.500M5.800 14.200h4.400',
    eye: 'M1.700 8C2.700 5.800 4.800 3.500 8 3.500S13.300 5.800 14.300 8c-1 2.200-3.100 4.500-6.300 4.500S2.700 10.200 1.700 8zM8 6a2 2 0 100 4 2 2 0 000-4z', masked: 'M2.500 2.500l11 11M6.300 3.700A6.500 6.500 0 018 3.500c3.200 0 5.300 2.300 6.300 4.500a9.500 9.500 0 01-1.900 2.700M4.200 5A9.300 9.300 0 001.700 8c1 2.200 3.100 4.500 6.300 4.500 1.100 0 2.100-.3 2.900-.7M6.600 6.600a2 2 0 002.800 2.800',
    net: 'M8 1.700a1.900 1.900 0 100 3.800 1.900 1.900 0 000-3.800zM3.600 10.300a1.900 1.900 0 100 3.800 1.900 1.900 0 000-3.800zM12.400 10.300a1.900 1.900 0 100 3.800 1.900 1.900 0 000-3.800zM7.100 5.300l-2.600 5.200M8.900 5.300l2.600 5.200M5.500 12.200h5', left: 'M10 3.500L5.500 8l4.500 4.500', off: 'M8 2v5.500M4.700 4.200a5.200 5.200 0 106.600 0',
    block: 'M8 2.200a5.800 5.800 0 100 11.600A5.800 5.800 0 008 2.200zM4 4l8 8', unfriend: 'M6.500 2.500a2.600 2.600 0 100 5.200 2.600 2.600 0 000-5.200zM1.800 13.500c0-2.600 2-4 4.700-4s4.700 1.400 4.700 4M10.500 6h4', bolt: 'M9 1.800L3.500 9H8l-1 5.200L12.500 7H8z',
    read: 'M9.5 1.8h-6v12.4h9V4.8zM9.5 1.8v3h3M5.7 8h4.6M5.7 10.8h4.6', edit: 'M10.9 2.4l2.7 2.7-8 8-3.3.6.6-3.3zM9.3 4l2.7 2.7', execute: 'M1.8 3h12.4v10H1.8zM4.3 6l2.2 2-2.2 2M8 10.2h3.3',
    search: 'M7 2.5a4.5 4.5 0 100 9 4.5 4.5 0 000-9zM10.3 10.3l3.4 3.4', delete: 'M2.8 4.2h10.4M6 4.2V2.5h4v1.7M4.2 4.2l.6 9.3h6.4l.6-9.3', move: 'M2 8h11M9.5 4.5L13 8l-3.5 3.5',
    fetch: 'M8 1.8a6.2 6.2 0 100 12.4A6.2 6.2 0 008 1.8zM1.8 8h12.4M8 1.8c4 3.6 4 8.800 0 12.400M8 1.800c-4 3.600-4 8.800 0 12.400', think: 'M8 1.600l1.500 4.900L14.400 8l-4.900 1.500L8 14.400l-1.500-4.900L1.600 8l4.900-1.500z',
    agent: 'M8 1.500l2.600 1.500v3L8 7.500 5.400 6V3zM4.900 7.700l2.600 1.500v3l-2.600 1.500-2.600-1.500v-3zM11.100 7.700l2.600 1.500v3l-2.600 1.500-2.600-1.500v-3z', other: 'M8 5.500a2.500 2.500 0 100 5 2.500 2.500 0 000-5z',
    chev: 'M6 3.500L10.500 8 6 12.500', down: 'M3.500 6L8 10.500 12.500 6', check: 'M3 8.500l3.300 3.300L13 5', x: 'M4 4l8 8M12 4l-8 8', copy: 'M5.500 5.500h8v8h-8zM3.500 10.500h-1v-8h8v1', insert: 'M8 2v8M4.800 7L8 10.200 11.200 7M2.500 13.500h11',
    steer: 'M3 2.500v4.300a3 3 0 003 3h7.200M10 6.600l3.200 3.200L10 13', up: 'M8 13V3.500M3.800 7.500L8 3.300l4.200 4.200', stop: 'M4.500 4.500h7v7h-7z', undo: 'M5.500 3L2.500 6l3 3M2.500 6h7a4 4 0 010 8H6', code: 'M5.500 4.500L2 8l3.500 3.500M10.500 4.500L14 8l-3.500 3.500', image: 'M2 3h12v10H2zM2 11l3.500-3.500L9 11l2-2 3 3M10.500 6h.01',
    right: 'M3 8h10M9 4l4 4-4 4', effort: 'M2.800 12.200a6.200 6.200 0 1110.400 0M8 9.300l2.800-3.300M8 9.300v.01', clock: 'M8 1.800a6.200 6.200 0 100 12.400A6.200 6.200 0 008 1.800zM8 4.500V8l2.500 1.500', files: 'M5 1.800h5.500l2.500 2.500v7H5zM3 4.500v9.700h7.500', warn: 'M8 2L1.500 13.500h13zM8 6.500v3.300M8 11.700v.01', list: 'M6 4h8M6 8h8M6 12h8M2.500 4h.01M2.500 8h.01M2.500 12h.01', plus: 'M8 3v10M3 8h10', circle: 'M8 3a5 5 0 100 10A5 5 0 008 3z', shield: 'M8 1.700l5 1.800v4c0 3.400-2.200 5.700-5 6.800-2.800-1.100-5-3.400-5-6.800v-4z', chip: 'M4 4h8v8H4zM6.500 1.500V4M9.500 1.500V4M6.500 12v2.500M9.500 12v2.500M1.500 6.500H4M1.500 9.500H4M12 6.500h2.500M12 9.500h2.500', fold: 'M8 1.500v4M5.800 3.500L8 5.700l2.200-2.200M8 14.500v-4M5.800 12.500L8 10.300l2.200 2.200M2 8h12',
  };
  const SVG = 'http://www.w3.org/2000/svg';
  function svg(attrs, ...paths) {
    const s = document.createElementNS(SVG, 'svg');
    for (const [k, v] of Object.entries(attrs)) s.setAttribute(k, v);
    for (const [tag, a] of paths) { const p = document.createElementNS(SVG, tag); for (const [k, v] of Object.entries(a)) p.setAttribute(k, v); s.append(p); }
    s.setAttribute('aria-hidden', 'true');
    return s;
  }
  const icon = (name, cls = 'i') => svg({ viewBox: '0 0 16 16', class: name === 'chev' ? 'i chev' : cls }, ['path', { d: ICONS[name] || ICONS.other }]);

  /** el('div.a.b', {title, onclick...}, ...children) */
  function el(spec, props, ...kids) {
    const [tag, ...cls] = spec.split('.'), e = document.createElement(tag || 'div');
    if (cls.length) e.className = cls.join(' ');
    if (tag === 'button') e.type = 'button';
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else if (k in e && !k.startsWith('aria')) e[k] = v; else e.setAttribute(k, v);
    }
    e.append(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false && k !== ''));
    return e;
  }
  const iconButton = (name, label, onclick, cls = '') => el('button.ib' + cls, { title: label, 'aria-label': label, onclick }, icon(name));

  function copyButton(text) {
    const b = iconButton('copy', 'Copy', (e) => {
      e.stopPropagation(); send('copy', { text: typeof text === 'function' ? text() : text });
      b.replaceChildren(icon('check')); setTimeout(() => b.replaceChildren(icon('copy')), 1200);
    });
    return b;
  }

  const PATHY = /^(?:[\w.@~-]+[\\/])*[\w.@-]+\.[A-Za-z]\w{0,7}(?::\d+(?:[-:]\d+)?)?$/;
  function fromTree(node) {
    if (typeof node === 'string') return document.createTextNode(node);
    const [tag, a, ...kids] = node;
    if (tag === 'pre') return codeBlock(kids[0], a.lang, a.open);
    if (tag === 'table') return el('div.tablebox', null, el('table', null, kids.map(fromTree)));
    if (tag === 'code' && PATHY.test(kids[0]) && (kids[0].includes('/') || kids[0].includes(':') || L.langOf(kids[0]))) {
      return el('a', { title: 'Open file', tabIndex: 0, onclick: () => send('file', { name: kids[0] }) }, el('code', null, kids[0]));
    }
    const e = document.createElement(tag);
    if (a.href) { e.href = a.href; e.title = a.href; e.addEventListener('click', (ev) => { ev.preventDefault(); send('link', { href: a.href }); }); }
    if (a.file) { e.tabIndex = 0; e.title = a.file; e.addEventListener('click', () => send('file', { name: a.file })); }
    if (a.align) e.dataset.align = a.align;
    if (a.start) e.start = a.start;
    if (a.task) e.className = 'task ' + a.task;
    e.append(...kids.map(fromTree));
    return e;
  }
  const paint = (text, lang, mark) => L.withMark(L.colour(text, lang), mark).map(([c, s, m]) => {
    const t = c ? el('span.tk-' + c, null, s) : document.createTextNode(s);
    return m ? el('mark', null, t) : t;
  });
  function codeBlock(text, lang, open) {
    return el('div.block', null,
      el('header', null, el('span', null, lang || 'text'), !open && iconButton('insert', 'Insert at the cursor', () => send('insert', { text })), copyButton(text)),
      el('pre', { tabIndex: 0 }, el('code', null, paint(text, L.langOf(lang)))));
  }

  const CAP = 14, compared = new WeakMap();
  const linesOf = (d) => { if (!compared.has(d)) compared.set(d, L.diffLines(d.old, d.new)); return compared.get(d); };
  function diffView(d, { full = false } = {}) {
    const rows = L.hunks(linesOf(d)), lang = L.langOf(d.name), inner = el('div');
    const draw = (list) => list.map((r) => (r.type === 'gap'
      ? el('div.gap', null, `${r.count} unchanged line${r.count > 1 ? 's' : ''}`)
      : el('div.ln' + (r.type === '+' ? '.p' : r.type === '-' ? '.m' : ''), null, el('i', null, d.part ? '' : String(r.b || r.a)), el('span', null, paint(r.text, r.text.length < 600 ? lang : '', r.mark)))));
    const first = full || rows.length <= CAP + 6 ? rows.length : CAP, LIMIT = 3000;
    inner.append(...draw(rows.slice(0, Math.min(first, LIMIT))));
    const hidden = rows.length - first;
    const more = hidden > 0 && el('button', { onclick: (e) => { inner.append(...draw(rows.slice(first, LIMIT))); e.target.remove(); } }, `Show ${hidden} more lines`);
    return el('div.diff' + (d.part ? '.part' : ''), null, el('div.lines', { tabIndex: 0, role: 'group', 'aria-label': `Changes to ${d.name}` }, inner),
      el('div.bar', null, more, el('button', { onclick: () => send('diff', { path: d.path, old: d.old, new: d.new }) }, 'Open diff'),
        el('button', { onclick: () => send('file', { name: d.path }) }, 'Open file')));
  }
  function counts(diffs) {
    const c = { added: 0, removed: 0 };
    for (const d of diffs) { const n = L.countChanges(linesOf(d)); c.added += n.added; c.removed += n.removed; }
    return countText(c);
  }
  const countText = (c) => [c.added > 0 && el('span.plus.num', null, `+${c.added}`), c.removed > 0 && el('span.minus.num', null, `−${c.removed}`)];

  // --------------------------------------------------------- the skeleton ---

  const banner = el('div'), scroll = el('div.scroll', { tabIndex: -1 }), feed = el('div.feed', { role: 'log', 'aria-label': 'Conversation' }), hello = el('div.hello');
  const dock = el('div.dock'), strips = el('div.strips'), askBox = el('div');
  const jump = el('button.jump', { title: 'Jump to the latest', 'aria-label': 'Jump to the latest', hidden: true, onclick: () => { stick = true; toEnd(); } }, icon('down'));
  const chips = el('div.chips'), maskBox = el('div.maskbox', { hidden: true });
  const input = el('textarea', { rows: 1, dir: 'auto', placeholder: 'Ask swax, or type / for commands', 'aria-label': 'Message to swax' });
  const addButton = el('button.pick.addpick', { 'aria-label': 'Add to your message', 'aria-haspopup': 'true', onclick: () => addMenu() }, icon('plus'));
  const commandsButton = el('button.pick.cmdpick', { title: 'All commands\nEverything swax can do, with a search\nOr type / in the message box', 'aria-haspopup': 'true', onclick: () => commandsMenu() }, icon('slash'), el('span', null, 'Commands'));
  const modeButton = el('button.pick.mode', { onclick: () => modesMenu() });
  const modelButton = el('button.pick.modelpick', { onclick: () => modelsMenu() });
  const effortButton = el('button.pick.effortpick', { hidden: true, 'aria-haspopup': 'true', onclick: () => effortMenu() });
  const computerButton = el('button.pick.maskpick', { hidden: true, onclick: () => send('computer') });
  const appsButton = el('button.pick.maskpick.appspick', { hidden: true, onclick: () => window.SwaxUI.apps && window.SwaxUI.apps() });
  const maskButton = el('button.pick.maskpick', { hidden: true, 'aria-haspopup': 'true', onclick: () => maskMenu() });
  const netButton = el('button.pick.netpick', { hidden: true, onclick: () => window.SwaxUI.network() });
  const voiceButton = el('button.pick.maskpick.voicepick', { hidden: true, 'aria-label': 'Speak' });
  const cacheButton = el('button.pick.maskpick', { hidden: true, 'aria-haspopup': 'true', onclick: () => cacheMenu() });
  const usageButton = el('button.pick.usage', { onclick: () => usageMenu() });
  const go = el('button.go', { onclick: () => (chat() && chat().busy && !hasDraft() ? send('stop') : submit()) });
  const composer = el('div.composer', null, chips, el('div.typing', null, input, voiceButton), el('div.tools', null, addButton, commandsButton, modeButton, modelButton, effortButton, el('div.gapper'), appsButton, computerButton, maskButton, netButton, cacheButton, usageButton, go));
  dock.append(jump, strips, askBox, maskBox, composer);
  $app.append(banner, scroll, dock);
  scroll.append(hello);

  let state = {}, images = [], files = [], useSelection = true, stick = true, pop = null, openStrips = new Set(), openChangedFiles = new Set(), recent = null;
  const chat = () => state.chat;
  const hasDraft = () => Boolean(input.value.trim() || images.length || files.length);
  const reading = () => ((state.find || {}).reading || []);

  let lastTop = 0;
  scroll.addEventListener('scroll', () => {
    const atEnd = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 40;
    if (atEnd) stick = true; else if (scroll.scrollTop < lastTop) stick = false;      // only the user scrolls up
    lastTop = scroll.scrollTop;
    jump.hidden = stick || !feed.isConnected;
  });
  const toEnd = () => { scroll.scrollTop = scroll.scrollHeight; lastTop = scroll.scrollTop; jump.hidden = true; };
  new ResizeObserver(() => { if (stick) toEnd(); }).observe(feed);
  new ResizeObserver(() => { if (stick && feed.isConnected) toEnd(); }).observe(scroll);

  // ------------------------------------------------------- the conversation ---

  let verbose = false;                     // /verbose: every step stays open
  let cmds = new Map(), closedCmds = new Set(); // /commands that were run, by id
  let cur = null, curGate = null, steps = new Map(), asks = new Map(), plan = null, working = null, lastText = '', older = [], group = null;
  const PAGE = 300;                       // events drawn at once; the rest of a long chat comes with a button

  /** Where to start drawing so that about PAGE events are drawn: at a message of the user. */
  function pageStart(log) {
    let i = log.length - PAGE;
    while (i > 0 && log[i].k !== 'user') i--;
    const answered = new Set(log.filter((e) => e.k === 'answered').map((e) => e.key)), waiting = log.findIndex((e) => e.k === 'ask' && !answered.has(e.key));
    return Math.max(0, waiting < 0 ? i : Math.min(i, waiting));
  }
  function drawOlder() {
    const from = pageStart(older), part = older.slice(from), now = [...feed.childNodes].filter((n) => !n.classList.contains('older')), was = [cur, curGate, working, lastText, steps, asks, plan, stick, group], bottom = scroll.scrollHeight - scroll.scrollTop;
    older = older.slice(0, from); cur = curGate = working = plan = group = null; steps = new Map(); asks = new Map(); stick = false;
    feed.replaceChildren();
    for (const e of part) if (e.k !== 'plan') draw(e, e.t, e.end);
    settle();
    const olderSteps = steps;
    [cur, curGate, working, lastText, steps, asks, plan, stick, group] = was;
    for (const [id, s] of olderSteps) if (!steps.has(id)) steps.set(id, s);
    feed.append(...now); moreButton(); showAsk(); drawStrips();
    stick = false; scroll.scrollTop = scroll.scrollHeight - bottom; lastTop = scroll.scrollTop;
  }
  function moreButton() { if (older.length) feed.prepend(el('button.older', { onclick: drawOlder }, icon('clock'), 'Show earlier messages')); }

  function reset(log) {
    feed.replaceChildren(); cur = null; curGate = null; steps = new Map(); asks = new Map(); cmds = new Map(); closedCmds = new Set(); plan = null; working = null; lastText = ''; group = null; outs.clear();
    const from = pageStart(log);
    older = log.slice(0, from);
    for (let i = from - 1; i >= 0; i--) if (log[i].k === 'plan') { plan = log[i].entries; break; }
    for (const e of log.slice(from)) draw(e, e.t, e.end);
    moreButton();
    if (cur && !(chat() && chat().busy)) settle();
    stick = true;
    showAsk(); drawState(); toEnd();
  }

  /** The current text or thinking block is finished. */
  function settle(at) {
    if (cur && cur.kind === 'think') {
      cur.step.box.classList.remove('live', 'open');
      cur.step.verb.textContent = cur.end - cur.t > 900 ? `Thought for ${L.duration((at || cur.end) - cur.t)}` : 'Thought';
    } else if (cur && cur.kind === 'text') cur.render(true);
    cur = null;
  }

  const put = (node) => { group = null; if (working) working.box.before(node); else feed.append(node); return node; };

  /** Reading and searching one after the other becomes one line: "Looked at 6 things". */
  function putStep(s, looks) {
    if (!looks) { put(s.box); return; }
    const last = group;
    if (!last) { put(s.box); group = { first: s, list: [s] }; return; }
    if (!last.box) {
      last.head = step('search', ''); last.box = last.head.box; last.box.classList.add('group');
      last.first.box.before(last.box); last.head.body.append(last.first.box);
    }
    last.list.push(s); last.head.body.append(s.box); s.group = last.first.group = last;
  }
  function drawGroup(g) {
    const live = g.list.find((s) => s.box.classList.contains('live')), bad = g.list.filter((s) => s.box.classList.contains('bad')).length, n = (k) => g.list.filter((s) => (s.e.kind === 'read') === k).length;
    const read = n(true), found = n(false), words = [read && `read ${read} file${read > 1 ? 's' : ''}`, found && `searched ${found} time${found > 1 ? 's' : ''}`].filter(Boolean).join(', ');
    g.box.classList.toggle('live', Boolean(live));
    g.head.verb.textContent = words[0].toUpperCase() + words.slice(1);
    g.head.target.textContent = live ? live.target.textContent : '';
    g.head.side.textContent = bad ? `${bad} failed` : '';
  }

  function step(iconName, verb, target = '') {
    const s = { diffs: [], text: '', live: '' };
    s.verb = el('span.verb', null, verb); s.target = el('span.target', null, target); s.side = el('span.side.num'); s.body = el('div.body'); s.icon = icon(iconName);
    s.row = el('button.row', { 'aria-expanded': 'false', onclick: () => { s.touched = true; s.toggle(); } }, s.icon, el('span.what', null, s.verb, s.target), s.side, icon('chev'));
    s.box = el('div.step', null, s.row, s.body);
    s.toggle = (open = !s.box.classList.contains('open')) => {
      s.box.classList.toggle('open', open); s.row.setAttribute('aria-expanded', open);
      if (open && s.fill) { s.fill(); }
    };
    return s;
  }

  const outs = new Set();                  // commands with new output, drawn together: many lines can come at once
  function drawOuts() {
    for (const s of outs) { s.res.textContent = L.plainOutput(s.live).trimEnd(); s.pre.scrollTop = s.pre.scrollHeight; }
    outs.clear();
  }

  const base = (p) => String(p || '').split(/[\\/]/).pop();
  const LABELS = {
    read_file: ['Read', 'Reading', (i) => base(i.file_path) + (i.offset ? `:${i.offset}` : '')], write_file: ['Wrote', 'Writing', (i) => base(i.file_path)], str_replace: ['Edited', 'Editing', (i) => base(i.path)],
    multi_edit: ['Edited', 'Editing', (i) => base(i.path)], delete_path: ['Deleted', 'Deleting', (i) => base(i.path)], move_path: ['Moved', 'Moving', (i) => `${base(i.src)} → ${i.dst}`],
    bash: ['Ran', 'Running', (i) => i.command], powershell: ['Ran', 'Running', (i) => i.script], bash_background: ['Started', 'Starting', (i) => i.command], run_tests: ['Ran tests', 'Running tests', (i) => i.target],
    list_dir: ['Listed', 'Listing', (i) => (i.path && i.path !== '.' ? i.path : 'this folder')], glob: ['Found files', 'Finding files', (i) => i.pattern], grep: ['Searched', 'Searching', (i) => i.pattern], file_info: ['Checked', 'Checking', (i) => base(i.path)],
    ask_user: ['Asked you:', 'Asking you:', (i) => i.question], task: ['Asked a helper', 'A helper is working', (i) => i.description], http_request: ['Fetched', 'Fetching', (i) => i.url], open_page: ['Tried the page', 'Trying the page', (i) => i.url + ((i.steps || []).length ? `, ${i.steps.length} ${i.steps.length === 1 ? 'step' : 'steps'}` : '')], web_search: ['Searched the web', 'Searching the web', (i) => i.query], web_fetch: ['Fetched', 'Fetching', (i) => i.url],
    git_status: ['Checked git status', 'Checking git status', () => ''], git_diff: ['Looked at the changes', 'Looking at the changes', () => ''], git_log: ['Read the git log', 'Reading the git log', () => ''], read_skill: ['Read a skill', 'Reading a skill', (i) => i.name],
  };
  // a step in one of the user's apps comes in plain words: Click “Send” in Mail
  const STEPS = [['Look at', 'Looked at', 'Looking at'], ['List', 'Listed', 'Listing'], ['Click', 'Clicked', 'Clicking'], ['Right-click', 'Right-clicked', 'Right-clicking'], ['Double-click', 'Double-clicked', 'Double-clicking'],
    ['Type', 'Typed', 'Typing'], ['Press', 'Pressed', 'Pressing'], ['Scroll', 'Scrolled', 'Scrolling'], ['Wait for', 'Waited for', 'Waiting for'], ['Open', 'Opened', 'Opening']];
  function label(e) {
    if (/^computer_/.test(e.tool)) {
      const said = e.step || e.title || '', s = STEPS.find((x) => said.startsWith(`${x[0]} `));
      return s ? [s[1], s[2], said.slice(s[0].length + 1)] : ['Used the computer', 'Using the computer', said];
    }
    const l = LABELS[e.tool], first = (v) => String(v ?? '').split('\n').find((x) => x.trim()) || '';
    if (l) return [l[0], l[1], first(l[2](e.input || {}))];
    const name = (e.tool || e.title || 'tool').replace(/_/g, ' ');
    return [name[0].toUpperCase() + name.slice(1), name[0].toUpperCase() + name.slice(1), first(Object.values(e.input || {}).find((v) => typeof v === 'string'))];
  }
  const commandOf = (i) => i && (i.command || i.script);

  function draw(e, t, end) {
    if (e.k !== 'text' && e.k !== 'think' && e.k !== 'out' && !(e.k.startsWith('cmd') && cmds.has(e.id))) settle(t);     // a command's output has its own place
    switch (e.k) {
      case 'user': {
        const body = el('div', null, e.text);
        for (const b of feed.querySelectorAll('.goon')) b.remove();
        put(el('div.me', { tabIndex: -1 }, e.text && el('div.over', null, copyButton(e.text), iconButton('edit', 'Use again\nPuts this message back in the box', () => { input.value = e.text; changed(); input.focus(); })), body, e.text.length > 700 || e.text.split('\n').length > 8 ? (body.className = 'long', el('button.more', { onclick: (ev) => { body.className = ''; ev.target.remove(); } }, 'Show all')) : null,
          e.chips && e.chips.length ? el('div.chips', null, e.chips.map((c) => el('span.chip', null, c.data ? el('img', { src: c.data, alt: '' }) : icon(ICONS[c.kind] ? c.kind : 'code'), el('span', null, c.name)))) : null));
        stick = true; break;
      }
      case 'text': {
        if (!cur || cur.kind !== 'text') {
          settle(t);
          const box = put(el('div.say.md')), me = cur = { kind: 'text', text: '', box };
          let frozenOffset = 0, frozenCount = 0, tailDrawn = [];
          me.render = (final = false) => {        // freeze completed prefix blocks so long answers stream in O(1)
            clearTimeout(me.timer); me.timer = 0;
            const start = performance.now();
            if (!final && typeof L.splitStableMarkdown === 'function') {
              const relCut = L.splitStableMarkdown(me.text.slice(frozenOffset));
              if (relCut > 0) {
                const prefixTree = L.markdown(me.text.slice(frozenOffset, frozenOffset + relCut));
                const prefixKeys = prefixTree.map((n) => JSON.stringify(n));
                let same = 0;
                while (same < prefixKeys.length && prefixKeys[same] === tailDrawn[same]) same++;
                while (box.childNodes.length > frozenCount + same) box.lastChild.remove();
                box.append(...prefixTree.slice(same).map(fromTree));
                frozenOffset += relCut;
                frozenCount += prefixTree.length;
                tailDrawn = [];
              }
            }
            const tail = me.text.slice(frozenOffset);
            const tree = tail ? L.markdown(tail) : [];
            const keys = tree.map((n) => JSON.stringify(n));
            let same = 0;
            while (same < keys.length && keys[same] === tailDrawn[same]) same++;
            while (box.childNodes.length > frozenCount + same) box.lastChild.remove();
            box.append(...tree.slice(same).map(fromTree));
            tailDrawn = keys;
            me.pause = Math.min(200, Math.max(32, 4 * (performance.now() - start)));
          };
          lastText = '';
        }
        cur.text += e.d; lastText = cur.text;
        if (!cur.timer) cur.timer = setTimeout(cur.render, cur.pause || 32);
        break;
      }
      case 'think': {
        if (!cur || cur.kind !== 'think') {
          settle(t);
          const s = step('think', 'Thinking'); s.thought = el('div.thought'); s.body.append(s.thought); s.box.classList.add('live');
          s.toggle(true); put(s.box); cur = { kind: 'think', step: s, t, end: t };
        }
        cur.end = end || t;
        const th = cur.step.thought; th.append(e.d); if (cur.step.box.classList.contains('live')) th.scrollTop = th.scrollHeight;
        break;
      }
      case 'tool': tool(e, t); break;
      case 'toolup': { const s = steps.get(e.id); if (s) finish(s, e, t); break; }
      case 'out': { const s = steps.get(e.id); if (s) { s.live = (s.live + e.d).slice(-30000); if (s.res) { if (!outs.size) setTimeout(drawOuts, 60); outs.add(s); } } break; }
      case 'plan': plan = e.entries; if (openStrips.touched === undefined) openStrips.add('plan'); drawStrips(); break;
      case 'ask': {
        asks.set(e.key, e);
        if (!steps.has(e.id) && e.tool !== 'more_files' && e.own !== false) tool({ ...e, status: 'pending' }, t);
        showAsk(); break;
      }
      case 'answered': {
        const q = asks.get(e.key), s = q && steps.get(q.id);
        if (s && s.waited) {                            // a helper's step tells nothing more here; one of this chat goes on from this
          const o = (q.options || []).find((x) => x.id === e.option);
          s.waited = false; s.box.classList.remove('live');
          s.verb.textContent = !o ? 'Not answered here:' : /^allow/.test(o.kind || '') ? 'Allowed:' : 'Denied:';
        }
        asks.delete(e.key); showAsk(); break;
      }
      case 'cmd': case 'cmdout': case 'cmdstat': case 'cmdend': command(e); break;
      case 'note': put(el('div.note', null, e.text)); break;
      case 'tests': put(el('div.note.tests.' + (['passed', 'failed'].includes(e.state) ? e.state : 'not_run'), { title: 'What swax saw in the last test run' }, icon(e.state === 'passed' ? 'check' : e.state === 'failed' ? 'warn' : 'circle'), el('span', null, e.text))); break;
      case 'memsug': {
        const card = el('div.note.memsug');
        const msg = el('span.memtext', null, 'Remember this rule? ', el('strong', null, e.rule));
        const acts = el('span.memacts');
        const save = (scope, label) => el('button.membtn' + (e.scope === scope ? '.primary' : ''), {
          onclick: () => {
            card.replaceChildren(icon('bolt'), el('span', null, `Saving: ${e.rule}`));
            saving.push({ rule: e.rule, done: (error) => {
              if (error) { card.replaceChildren(icon('warn'), msg, el('span.minus', null, `Not saved: ${error}`), acts); return; }
              card.replaceChildren(icon('check'), el('span', null, `Saved to ${scope} memory: ${e.rule}`));
              card.classList.add('saved');
            } });
            send('memory', { params: { do: 'add', rule: e.rule, scope } });
          },
        }, label);
        const dismiss = el('button.membtn', {
          onclick: () => { send('memory', { params: { do: 'dismiss', rule: e.rule } }); card.remove(); },
        }, 'Dismiss');
        acts.append(save('project', 'Save for project'), save('global', 'Save globally'), dismiss);
        card.append(icon('bolt'), msg, acts);
        put(card);
        break;
      }
      case 'mask': put(el('div.note.masknote', null, icon('masked'), el('span', null, `Hidden from the model: ${L.maskKinds(e.kinds)}`), el('button.linkish', { onclick: () => window.SwaxUI.masking('chat') }, 'See how'))); break;
      case 'gates': {
        if (e.phase === 'start') {
          const names = Array.isArray(e.gates) ? e.gates : [];
          const s = step('check', `Checking ${names.length} gate${names.length === 1 ? '' : 's'}…`, names.join(', '));
          s.box.classList.add('live', 'gates-card');
          s.rows = el('div.gate-list');
          s.body.append(s.rows);
          s.results = [];
          put(s.box);
          curGate = s;
        } else {
          let s = curGate;
          if (!s) {
            s = step('check', 'Verification gates');
            s.box.classList.add('gates-card');
            s.rows = el('div.gate-list');
            s.body.append(s.rows);
            s.results = [];
            put(s.box);
          }
          s.box.classList.remove('live');
          s.box.classList.toggle('bad', !e.ok);
          s.box.classList.toggle('good', Boolean(e.ok));
          if (e.error) {
            s.verb.textContent = 'Verification gates error';
            s.target.textContent = '';
            s.side.textContent = 'error';
            s.rows.append(el('div.gate-row.gate-fail', null, icon('warn'), el('span.gate-name', null, e.error)));
            if (!s.touched) s.toggle(true);
          } else if (e.ok) {
            const n = e.total || s.results.length;
            s.verb.textContent = 'Verification gates passed';
            s.side.replaceChildren(el('span.plus.num', null, `${n} passed`));
          } else {
            const failed = Array.isArray(e.failed) ? e.failed : [];
            s.verb.textContent = e.retry
              ? `Verification gates failed — repairing (${e.attempt}/${e.maxRetries})`
              : 'Verification gates failed';
            s.target.textContent = failed.join(', ');
            s.side.replaceChildren(el('span.minus.num', null, `${failed.length || 1} failed`));
            if (!s.touched) s.toggle(true);
          }
          curGate = null;
        }
        break;
      }
      case 'gate': {
        let s = curGate;
        if (!s) {
          s = step('check', 'Checking gates…');
          s.box.classList.add('live', 'gates-card');
          s.rows = el('div.gate-list');
          s.body.append(s.rows);
          s.results = [];
          put(s.box);
          curGate = s;
        }
        s.results.push(e);
        const cls = e.ok ? '.gate-pass' : e.required === false ? '.gate-opt' : '.gate-fail';
        const status = e.ok ? 'passed' : e.timedOut ? 'timed out' : `exit ${e.exitCode ?? 1}`;
        const sec = e.seconds ? `${Number(e.seconds).toFixed(1)}s` : '';
        s.rows.append(el('div.gate-row' + cls, null,
          icon(e.ok ? 'check' : e.required === false ? 'warn' : 'x'),
          el('span.gate-name', null, e.name || 'gate'),
          e.command && el('span.gate-cmd.mono', { title: e.command }, e.command),
          el('span.gate-stat.num', null, [status, e.required === false && !e.ok ? 'optional' : '', sec].filter(Boolean).join(' · '))));
        if (!e.ok && e.output) {
          s.rows.append(el('pre.out.gate-out', { tabIndex: 0 }, el('span.res', null, e.output)));
        }
        break;
      }
      case 'error': put(el('div.error', { role: 'alert' }, el('b', null, 'swax hit a problem'), e.text,
        el('div.acts', null, e.key && el('button.btn', { onclick: () => send('setup') }, 'Set up API key'), e.mask
          ? el('button.btn', { onclick: () => send('mask', { on: false }) }, 'Turn masking off') : el('button.btn', { onclick: () => modelsMenu() }, 'Choose another model')))); break;
      case 'end': ended(e); break;
      default:
    }
  }

  const normCommand = (line) => String(line || '').trim().replace(/\s+/g, ' ').replace(/^\S+/, (w) => w.toLowerCase());      // as in src/commands.js
  /** A /command and what it prints, with the terminal's colours. A helper's lines come in the same way. */
  function command(e) {
    if (e.k !== 'cmd' && closedCmds.has(e.id)) return;
    let c = cmds.get(e.id);
    if (!c && e.k === 'cmd' && e.line) {
      const norm = normCommand(e.line);
      const ended = new Set(older.filter((x) => x.k === 'cmdend').map((x) => x.id)), again = new Set(older.filter((x) => x.k === 'cmd' && x.line && ended.has(x.id) && normCommand(x.line) === norm).map((x) => x.id));
      if (again.size) older = older.filter((x) => !again.has(x.id));       // else "Show earlier messages" brings it back
      const same = [...cmds.values()].filter((x) => x.own && x.norm === norm && x.box.isConnected && !x.box.classList.contains('live')), prev = same.pop();
      for (const x of same) { cmds.delete(x.id); closedCmds.add(x.id); x.box.remove(); }
      if (prev) {
        cmds.delete(prev.id); closedCmds.add(prev.id);
        prev.id = e.id; prev.text = ''; prev.style = {};
        prev.label.textContent = e.line; prev.label.title = e.line;
        prev.pre.replaceChildren(); prev.pre.hidden = true;
        prev.copy.replaceChildren(); prev.copy.hidden = true;
        prev.state.textContent = '';
        prev.box.hidden = false; prev.box.classList.add('live');
        if (prev.stop && !prev.stop.isConnected) prev.close.before(prev.stop);
        cmds.set(e.id, prev); put(prev.box);
        return;
      }
    }
    if (!c) {
      if (e.k !== 'cmd' && e.k !== 'cmdout') return;
      const name = e.line || (e.helper === 'Swax Network' ? e.helper : `Helper ${e.helper || e.id.split(':')[1] || ''}`);
      c = { id: e.id, norm: e.line ? normCommand(e.line) : '', style: {}, state: el('span.dim'), label: el('span.line', { title: name }, name), pre: el('pre.term', { tabIndex: 0, hidden: true }), own: Boolean(e.line) };
      c.stop = c.own && iconButton('stop', 'Stop this command', () => send('commandStop', { id: c.id })); c.copy = el('span', { hidden: true });
      c.close = iconButton('x', 'Close', () => {
        const live = c.own && c.box.classList.contains('live');
        closedCmds.add(c.id); cmds.delete(c.id); c.box.remove();
        send('commandClose', { id: c.id });
        if (live) send('commandStop', { id: c.id });
      }, '.cmdclose');
      c.box = el('div.cmd.live', null, el('div.head', null, icon(e.helper ? 'agent' : 'execute'), c.label, c.state, c.copy, c.stop, c.close), c.pre);
      c.text = ''; cmds.set(e.id, c); put(c.box);
      if (e.k === 'cmd') return;
    }
    if (e.k === 'cmdstat') { c.state.textContent = c.box.classList.contains('live') ? e.text || '' : ''; return; }
    if (e.k === 'cmdend') {
      c.box.classList.remove('live'); if (c.stop) c.stop.remove();
      c.state.textContent = e.stopped ? 'Stopped' : c.text.trim() ? '' : 'Done'; c.box.hidden = Boolean(e.gone);
      if (c.text.trim()) { c.copy.replaceChildren(copyButton(L.plainOutput(c.text).trim())); c.copy.hidden = false; }
      return;
    }
    if (e.k !== 'cmdout') return;
    c.text += e.d; c.pre.hidden = false;
    c.pre.append(...L.ansi(e.d, c.style).map((p) => (p.href ? el('a', { href: p.href, class: p.c, onclick: (ev) => { ev.preventDefault(); send('link', { href: p.href }); } }, p.t) : p.c ? el('span', { class: p.c }, p.t) : p.t)));
  }
  /** How many characters of a command's output fit in a line here. */
  function columns() {
    const probe = el('pre.term', null, el('span', null, 'M'.repeat(50))); feed.isConnected ? feed.append(probe) : scroll.append(probe);
    const one = probe.firstChild.getBoundingClientRect().width / 50, room = probe.clientWidth - 36 - (scroll.scrollHeight > scroll.clientHeight ? 0 : 16); probe.remove();      // 20 around the text, 16 for a scroll bar
    return one ? Math.max(34, Math.min(140, Math.floor(room / one))) : 80;
  }

  function tool(e, t) {
    if (e.tool === 'write_todos') return;
    let s = steps.get(e.id);
    const [, doing, target] = label(e);
    if (!s) {
      s = step(e.tool === 'task' ? 'agent' : /^computer_/.test(e.tool) ? 'computer' : ICONS[e.kind] ? e.kind : 'other', doing, target);
      s.target.classList.toggle('mono', Boolean(commandOf(e.input))); s.t = t;
      if (e.sub) s.box.classList.add('sub');
      steps.set(e.id, s); putStep(s, !e.sub && e.status !== 'pending' && ['read_file', 'grep', 'glob', 'list_dir', 'file_info'].includes(e.tool));
    }
    Object.assign(s, { e, t: s.waited ? t : s.t });
    s.waited = e.status === 'pending';
    s.row.title = target;
    s.verb.textContent = s.waited ? target ? 'Waiting for you:' : 'Waiting for you' : doing;
    s.box.classList.toggle('live', e.status === 'in_progress' || s.waited);
    if (commandOf(e.input) && e.status === 'in_progress') { shell(s); s.toggle(true); }
    if (s.group) drawGroup(s.group);
    if (e.status === 'completed' || e.status === 'failed') finish(s, e, t);
  }

  function setVerbose(on) {
    verbose = typeof on === 'boolean' ? on : !verbose;
    for (const s of steps.values()) if (!s.row.disabled && !s.box.classList.contains('live')) { s.touched = false; s.toggle(verbose); }
    put(el('div.note', null, `Full tool output: ${verbose ? 'on. Every step stays open.' : 'off. Click a step to open it.'}`));
  }

  function shell(s) {
    if (s.pre) return;
    s.res = el('span.res'); s.pre = el('pre.out', { tabIndex: 0 }, el('span.cmd', null, commandOf(s.e.input)), s.res);
    s.body.append(s.pre);
  }

  function finish(s, e, t) { outs.delete(s); finished(s, e, t); if (s.group) drawGroup(s.group); }
  function finished(s, e, t) {
    const failed = e.status === 'failed', ms = t - s.t, refused = failed && /^\[(Permission denied|Skipped|Guardrail blocked)/.test(e.text || ''), command = commandOf(s.e.input);
    s.box.classList.remove('live'); s.box.classList.toggle('bad', failed && !refused);
    s.verb.textContent = refused ? (/cancelled|Skipped/.test(e.text) ? 'Stopped:' : 'Not allowed:') : failed ? (command ? 'Ran' : `${label(s.e)[1]} failed:`) : label(s.e)[0];
    s.side.replaceChildren(...(e.diffs && e.diffs.length ? counts(e.diffs) : [refused ? '' : failed ? 'failed' : ms > 1500 ? L.duration(ms) : '']).filter(Boolean));
    if (e.diffs && e.diffs.length) {
      if (e.diffs.length && e.diffs.every((d) => d.old === null)) s.verb.textContent = 'Created';
      s.body.replaceChildren(...e.diffs.map((d) => diffView(d)));
      if (!s.touched) s.toggle(true);
      return;
    }
    const text = L.plainOutput(e.text || '').trim();
    if (s.e.tool === 'ask_user' && !failed) {
      const own = text.startsWith('The user answered: ') ? text.slice(19) : text.startsWith('The user skipped') ? 'Skipped' : text;
      s.body.replaceChildren(el('div.answer', { dir: 'auto' }, own)); s.side.replaceChildren(); s.toggle(true); return;
    }
    if (command) { shell(s); s.res.textContent = text; s.pre.scrollTop = 0; } else if (text) {
      s.fill = () => { s.fill = null; s.body.replaceChildren(s.e.tool === 'task' ? el('div.md', null, L.markdown(text).map(fromTree)) : el('pre.out', { tabIndex: 0 }, el('span.res', null, text))); };
    } else s.row.disabled = true;
    if (!s.touched) s.toggle((failed && !refused) || (verbose && !s.row.disabled));
  }

  function ended(e) {
    for (const s of steps.values()) {
      if (!s.box.classList.contains('live')) continue;
      s.box.classList.remove('live'); s.verb.textContent = 'Stopped:'; s.toggle(false);
    }
    const used = L.turnTokens(e.usage, e.calls), said = lastText;
    const parts = [e.reason === 'cancelled' ? 'Stopped' : '', L.duration(e.ms), ...used.parts];
    if (e.reason === 'max_turn_requests' || e.reason === 'max_tokens') {
      const cut = e.reason === 'max_tokens';
      put(el('div.goon', { role: 'status' }, el('div', null, el('b', null, cut ? 'The answer is not complete' : 'Paused'), el('span', null, cut ? 'It reached the most that this model writes at once.' : `${e.why || 'It has made many steps.'} The work so far is kept. Check it, or let swax go on.`)),
        el('button.btn.main', { onclick: (ev) => { ev.target.disabled = true; send('send', { text: cut ? 'Continue exactly where your answer was cut off.' : 'Continue where you stopped.', images: [], files: [], selection: false }); } }, 'Continue')));
    }
    put(el('div.foot.num', null, said && copyButton(said), el('span', { title: used.tip }, parts.filter(Boolean).join(' · '))));
    lastText = '';
  }

  // ----------------------------------------------------------- permission ---

  /** The question of the model that waits for an answer, if one is next. What is typed in the message box is the answer then. */
  const openQuestion = () => { const [q] = asks.values(); return q && q.ask && q.own !== false ? q : null; };
  function questionCard(q) {
    const answer = (option) => { send('answer', { key: q.key, option }); input.focus(); };
    const card = el('div.ask.question', { tabIndex: -1, role: 'dialog', 'aria-label': q.question },
      el('h3', null, el('span', { dir: 'auto' }, q.question), asks.size > 1 && el('small', null, `1 of ${asks.size}`)),
      q.note && el('div.why', null, q.note.split('\n').map((line) => el('p', null, line))),
      el('div.choices', null, q.options.map((o, i) => el('button.choice', { dir: 'auto', onclick: () => answer(o.id) }, el('kbd', null, String(i + 1)), el('span', null, o.name)))),
      q.own !== false && el('div.rule', null, q.options.length ? 'Or write your own answer below.' : 'Write your answer below.', el('button.btn', { title: 'swax goes on without your answer', onclick: () => answer('') }, 'Skip')));
    card.addEventListener('keydown', (ev) => {
      const o = q.options[Number(ev.key) - 1];
      if (o && !ev.ctrlKey && !ev.altKey && !ev.metaKey) { ev.preventDefault(); answer(o.id); }
    });
    if (!hasDraft() && document.hasFocus()) setTimeout(() => (q.options.length ? card : input).focus());
    return card;
  }

  function showAsk() {
    const [q] = asks.values();
    if ((askBox.dataset.key || '') === (q ? q.key : '') && askBox.childElementCount === (q ? 1 : 0)) return;
    askBox.dataset.key = q ? q.key : '';
    askBox.replaceChildren();
    drawGo();
    if (!q) return;
    if (q.ask) { askBox.append(questionCard(q)); return; }
    const command = commandOf(q.input), d = q.diffs[0], name = d ? d.name : label(q)[2];
    const more = q.tool === 'more_files', computer = /^computer_/.test(q.tool);
    const question = q.question || (more ? q.title.replace(/^more_files: /, '') : command ? (q.tool === 'powershell' ? 'Run this in PowerShell?' : 'Run this command?') : q.tool === 'open_page' ? 'Try this page in a hidden browser?' : q.tool === 'run_tests' ? 'Run the tests?' : q.kind === 'delete' ? `Delete ${name}?` : d ? `${d.old === null ? 'Create' : 'Edit'} ${name}?` : `Let swax use ${(q.tool || q.title).replace(/_/g, ' ')}?`);
    const answer = (o) => { send('answer', { key: q.key, option: o.id }); input.focus(); };
    const names = { allow_once: 'Allow', allow_always: 'Allow for this chat', reject_once: 'Deny', reject_always: 'Always deny', ...(more ? { allow_once: 'Go on', allow_always: 'No limit in this chat', reject_once: 'Stop here' } : {}) };
    const options = q.options.filter((o) => o.kind !== 'reject_always');
    if (computer && options.length > 2) {         // an app is allowed for the chat; one step at a time is the exception
      names.allow_once = 'Only this step';
      options.sort((a, b) => (b.kind === 'allow_always') - (a.kind === 'allow_always'));
    }
    const rest = q.tool === 'open_page' ? L.pageSteps(q.input) : !command && !d && !computer && L.inputLines(q.input, q.tool);
    const card = el('div.ask', { tabIndex: -1, role: 'alertdialog', 'aria-label': question },
      el('h3', null, el('span', null, question), (asks.size > 1 || q.helper) && el('small', null, [q.helper && `Helper ${q.helper}`, asks.size > 1 && `1 of ${asks.size}`].filter(Boolean).join(' · '))),
      (more || q.note) && el('p', null, more ? q.reason : q.note),
      q.danger && el('div.warn', null, icon('warn'), el('span', null, `Careful: ${q.danger}`)),
      q.outside && el('div.warn', null, icon('warn'), el('span', null, 'This is outside the open folder.')),
      (command || d || rest) && el('div.show', null, command ? el('pre.out', { tabIndex: 0 }, el('span.cmd', null, command)) : d ? q.diffs.map((x) => diffView(x, { full: true })) : el('pre.out', { tabIndex: 0 }, rest)),
      el('div.acts', null, options.map((o, i) => el('button.btn' + (i === 0 ? '.main' : ''), { onclick: () => answer(o) }, names[o.kind] || o.name, el('kbd', null, String(i + 1))))),
      q.rule && !more && !computer && el('div.rule', null, '“Allow for this chat” covers ', el('span.mono', null, q.rule)));
    card.addEventListener('keydown', (ev) => {
      const o = options[Number(ev.key) - 1];
      if (o && !ev.ctrlKey && !ev.altKey && !ev.metaKey) { ev.preventDefault(); answer(o); }
    });
    askBox.append(card);
    if (!hasDraft() && document.hasFocus()) card.focus();       // never take the keyboard from someone typing
  }

  // --------------------------------------------------------- plan, changes ---

  function strip(name, iconName, title, side, items) {
    const box = el('div.strip' + (openStrips.has(name) ? '.open' : ''));
    box.append(el('div.head', null, el('button.toggle', { 'aria-expanded': openStrips.has(name), onclick: () => { openStrips.touched = true; if (!openStrips.delete(name)) openStrips.add(name); drawStrips(); } },
      icon('chev'), icon(iconName), el('span.grow', null, title)), side), el('div.items', null, items));
    return box;
  }

  let drawnStrips = '';
  function drawStrips() {
    const c = chat(), out = [];
    // drawing again while nothing changed would take the button away from under the mouse
    const now = JSON.stringify([plan, [...openStrips], [...openChangedFiles], c && [c.id, c.busy, c.changes, c.queue]]);
    if (now === drawnStrips) return;
    drawnStrips = now;
    if (plan && plan.length) {
      const done = plan.filter((p) => p.status === 'completed').length, now = plan.find((p) => p.status === 'in_progress');
      const bar = el('i'); bar.style.width = `${(100 * done) / plan.length}%`;
      if (done < plan.length || (c && c.busy)) {
        out.push(strip('plan', 'list', openStrips.has('plan') ? 'Plan' : now ? now.text : 'Plan', [el('span.dim.num', null, `${done} of ${plan.length}`), el('span.meter', null, bar)],
          plan.map((p) => el('div.todo.' + p.status, null, icon(p.status === 'completed' ? 'check' : p.status === 'in_progress' ? 'chev' : 'circle', 'i'), el('span', null, p.text)))));
      }
    }
    if (c && c.changes.length) {
      const sum = c.changes.reduce((a, x) => ({ added: a.added + x.added, removed: a.removed + x.removed }), { added: 0, removed: 0 }), n = c.changes.length;
      const keep = el('button.linkish', { title: 'Keep all changes and clear this list', onclick: () => send('keep') }, 'Keep all');
      let anyOpenHunks = false;
      const rows = c.changes.map((x) => {
        const hunks = Array.isArray(x.hunks) ? x.hunks : [];
        const expanded = openChangedFiles.has(x.path) && hunks.length > 0;
        if (expanded) anyOpenHunks = true;
        const lang = L.langOf(x.name);
        return el('div.change-wrap' + (expanded ? '.expanded' : ''), null,
          el('div.change', null,
            hunks.length > 0 && el('button.ib.hunk-toggle', {
              title: expanded ? 'Hide hunks' : `Inspect ${hunks.length} hunk${hunks.length > 1 ? 's' : ''} and revert individually`,
              'aria-expanded': String(expanded),
              onclick: () => { if (!openChangedFiles.delete(x.path)) openChangedFiles.add(x.path); drawStrips(); },
            }, icon('chev')),
            el('button.name', { title: `${x.name}: show what changed`, onclick: () => send('review', { path: x.path }) }, el('bdi', null, x.name)),
            x.created && el('small.dim', null, 'new'),
            hunks.length > 1 && el('small.dim.hunk-cnt', null, `${hunks.length} hunks`),
            countText(x),
            iconButton('check', `Keep the changes to ${base(x.name)}`, () => send('keepFile', { path: x.path })),
            iconButton('undo', `Undo all changes to ${base(x.name)}`, () => send('undo', { path: x.path }))),
          expanded && el('div.change-hunks', null, hunks.map((h) => el('div.hunk-card', null,
            el('div.hunk-head', null,
              el('button.linkish.mono', { title: `Open ${base(x.name)} at line ${h.line}`, onclick: () => send('file', { name: x.path, line: h.line }) }, `Hunk #${h.index} · L${h.line}`),
              ...countText(h),
              el('button.hunk-undo', { title: `Revert only hunk #${h.index} in ${base(x.name)}`, onclick: () => send('undoHunk', { path: x.path, index: h.index }) }, icon('undo'), el('span', null, 'Undo hunk'))),
            el('div.diff.hunk-diff', null, el('div.lines', { tabIndex: 0 },
              ...(h.rows || []).map((r) => el('div.ln' + (r.type === '+' ? '.p' : r.type === '-' ? '.m' : ''), null,
                el('i', null, String(r.b || r.a || '')),
                el('span', null, paint(r.text, r.text.length < 600 ? lang : '', r.mark)))),
              h.more > 0 && el('div.gap', null, `… ${h.more} more line${h.more > 1 ? 's' : ''}`)))))));
      });
      const box = strip('changes', 'files', `${n} file${n > 1 ? 's' : ''} changed`, [...countText(sum), keep].filter(Boolean), rows);
      if (anyOpenHunks) box.classList.add('has-hunks');
      out.push(box);
    }
    if (c && c.queue.length) {
      out.push(el('div.strip.queue', { role: 'list', 'aria-label': 'Messages waiting for swax' }, c.queue.map((q) => {
        const act = (name, label, title, type) => el('button.act.' + name, { title, onclick: () => send(type, { id: q.id }) }, icon(name), label);
        return el('div.queued', { role: 'listitem' }, icon('clock'), el('div.grow', null,
          el('div.said', { title: q.text }, q.text || 'Image'), q.chips.length > 0 && el('div.with', null, `With ${q.chips.join(', ')}`),
          el('div.actions', null, act('steer', 'Steer', 'Tell swax now: it reads this before its next step', 'steer'),
            act('edit', 'Edit', 'Put it back in the message box', 'editQueued'), act('delete', 'Delete', "Don't send this message", 'unqueue'))));
      })));
    }
    strips.replaceChildren(...out);
  }

  // ------------------------------------------------------- everything else ---

  const HEX = 'M12 2.200l4.100 2.350v4.700L12 11.600 7.900 9.250v-4.700z', HEX2 = 'M7.400 11.100l4.100 2.350v4.700L7.400 20.500l-4.100-2.350v-4.700z', HEX3 = 'M16.600 11.100l4.100 2.350v4.700l-4.100 2.350-4.100-2.350v-4.700z';
  const cells = () => svg({ viewBox: '2 1 20 20.500', class: 'cells' }, ['path', { d: HEX }], ['path', { d: HEX3 }], ['path', { d: HEX2 }]);

  function drawState() {
    const c = chat(), empty = !c || !feed.childElementCount;
    // first screen or conversation
    if (empty) { drawHello(); if (!hello.isConnected) scroll.replaceChildren(hello); } else if (!feed.isConnected) { scroll.replaceChildren(feed); toEnd(); }
    composer.hidden = Boolean(state.problem && empty);
    // banner
    banner.replaceChildren();
    if (state.old) banner.append(el('div.banner', null, icon('warn'), el('span', null, 'This swax is too old to show thinking and diffs. Update it: '), el('button.linkish', { onclick: () => send('copy', { text: 'npm install -g @ote22/swax' }) }, 'Copy command')));
    if (state.opening) banner.append(el('div.banner', { role: 'status' }, cells(), el('span', null, 'Opening the chat. What you write now goes there')));
    for (const o of state.others || []) banner.append(el('div.banner', null, o.asks ? icon('warn') : cells(), el('span', null, o.asks ? `“${o.title}” needs your answer` : `“${o.title}” is still working`), el('button.linkish', { onclick: () => send('open', { id: o.id }) }, 'Open')));
    if (state.problem && !empty) banner.append(el('div.banner', null, icon('warn'), el('span', null, 'swax is not running.'), el('button.linkish', { onclick: () => send('retry') }, 'Restart')));
    // toolbar
    if (c) {
      const mode = c.modes.find((m) => m.id === c.mode), model = c.models.find((m) => m.modelId === c.model);
      modeButton.className = `pick mode ${c.mode}`;
      modeButton.replaceChildren(icon(MODE_ICONS[c.mode] || 'shield'), el('span', null, mode ? mode.name : 'Ask first'));
      modeButton.title = `${mode ? `${mode.name}\n${mode.description}` : 'Permissions'}\nShift+Tab switches`;
      const strat = state.strategy || {};
      const effStrat = strat.able ? (strat.effectiveMode || 'off') : 'off';
      const stratTag = strat.able && strat.pinSingle && strat.mode !== 'off'
        ? 'Pinned'
        : (effStrat === 'auto' ? 'Smart' : (effStrat === 'eco' ? 'Eco' : ''));
      const modelLabel = shortModel((model && model.name) || c.model) || 'Model';
      modelButton.title = `Model\n${(model && model.name) || c.model}${strat.able ? `\nStrategy: ${stratTag || 'Single model'}${strat.activePoolCount ? ` (${strat.activePoolCount} in pool)` : ''}${strat.savedSession > 0 ? ` · saved $${strat.savedSession.toFixed(4)}` : ''}` : ''}`;
      modelButton.replaceChildren(
        el('span', null, modelLabel),
        stratTag ? el('span.stratbadge' + (effStrat === 'eco' ? '.eco' : (strat.pinSingle ? '.pin' : '')), null, stratTag) : '',
        icon('down')
      );
      const share = c.usage.size ? Math.min(1, c.usage.used / c.usage.size) : 0, round = 2 * Math.PI * 7;
      usageButton.title = `Context ${Math.round(share * 100)}% full\n${L.short(c.usage.used)} of ${L.short(c.usage.size)} tokens`; usageButton.setAttribute('aria-label', usageButton.title);
      usageButton.replaceChildren(svg({ viewBox: '0 0 18 18', class: 'ring' + (share > 0.8 ? ' hot' : '') }, ['circle', { cx: 9, cy: 9, r: 7 }], ['circle', { cx: 9, cy: 9, r: 7, 'stroke-dasharray': `${share * round} ${round}`, opacity: share ? 1 : 0 }]), el('span.num', null, `${Math.round(share * 100)}%`));
    }
    const k = state.mask || {};
    maskButton.hidden = !k.able || !c; maskButton.className = 'pick maskpick' + (k.on ? ' on' : ''); maskButton.setAttribute('aria-pressed', String(Boolean(k.on)));
    maskButton.replaceChildren(icon(k.on ? 'masked' : 'eye'), k.on && k.count ? el('span.num', null, String(k.count)) : '');
    maskButton.setAttribute('aria-label', 'Data masking');
    maskButton.title = k.on ? `Data masking is on\nThe model gets placeholders instead of names, e-mails, phones, addresses, cards, ID numbers and keys\n${k.count ? `Hidden in this chat: ${k.count}` : 'Nothing to hide so far'}\nNot hidden: pictures, and unusual names that nothing introduces. Add names in /settings\nClick to see what the model gets, or to turn it off`
      : 'Data masking is off\nThe model sees your messages and files as they are\nClick to hide personal data from it';
    drawCache(); drawVoice(); drawEffort();
    const p = state.computer || {};
    computerButton.hidden = !p.able || !c; computerButton.className = 'pick maskpick' + (p.on ? ' on' : ''); computerButton.setAttribute('aria-pressed', String(Boolean(p.on)));
    computerButton.replaceChildren(icon(p.on ? 'computing' : 'computer')); computerButton.setAttribute('aria-label', 'Computer');
    computerButton.title = p.on ? 'Computer is on\nswax can look at your apps and click and type in them\nEsc twice stops it, in any window\nIt asks before it uses a new app, and before it sends, deletes or pays\nOff limits: terminals, code editors and password apps\nClick to turn it off'
      : 'Computer is off\nswax works with files and commands only\nClick to let it use your apps too';
    const a = state.apps || {};
    appsButton.hidden = !a.able || !c;
    appsButton.className = 'pick maskpick appspick' + (a.strict ? ' on' : '');
    appsButton.replaceChildren(icon('shield'), a.count ? el('span.num', null, String(a.count)) : '');
    appsButton.setAttribute('aria-label', 'Authorized Apps');
    appsButton.title = a.strict
      ? `Authorized Apps (Strict Allowlist: ${a.count})\nswax only sees and uses your pre-authorized apps\nOther open windows are hidden\nClick to manage roles and read/write/send policies`
      : `Authorized Apps (${a.count ? `${a.count} bound` : 'not set up'})\nPre-authorize Mail, Excel, Web & MCP apps by role so swax never guesses\nClick to configure`;
    const f = state.find || {}; addButton.hidden = !c; addButton.className = 'pick addpick' + (f.downloading ? ' on' : '');
    addButton.title = `Add to your message\nText, code, pictures, voice and video${f.downloading ? `\nThe search is being downloaded: ${Math.round(100 * f.part)}%` : f.on ? '\nswax can search all of it by meaning' : ''}`;
    modeButton.hidden = modelButton.hidden = usageButton.hidden = !c || !c.modes.length;
    drawGo(); drawChips(); drawStrips(); drawWorking();
  }
  // tap to start and tap again to stop, or hold while speaking
  const voice = () => state.voice || {};
  let voiceTimer = 0, pressed = 0;
  voiceButton.addEventListener('pointerdown', (e) => {
    if (e.button) return;
    e.preventDefault(); input.focus();
    if (voice().phase === 'recording') { pressed = 0; send('voice', { what: 'finish' }); } else if (!voice().phase) { pressed = Date.now(); voiceButton.setPointerCapture(e.pointerId); send('voice', { what: 'start' }); }
  });
  voiceButton.addEventListener('pointerup', () => { if (pressed && Date.now() - pressed > 400) send('voice', { what: 'finish' }); pressed = 0; });
  voiceButton.addEventListener('pointercancel', () => { if (pressed) send('voice', { what: 'cancel' }); pressed = 0; });
  voiceButton.addEventListener('click', (e) => { if (!e.detail) send('voice', { what: voice().phase === 'recording' ? 'finish' : 'start' }); });      // from the keyboard
  function drawVoice() {
    const v = voice(), on = v.phase === 'recording', secs = on ? Math.max(0, Math.floor((Date.now() - v.since) / 1000)) : 0;
    clearTimeout(voiceTimer);
    voiceButton.hidden = !v.able || !chat(); voiceButton.className = 'pick maskpick voicepick' + (on ? ' rec' : v.phase || v.downloading ? ' on' : ''); voiceButton.setAttribute('aria-pressed', String(on));
    voiceButton.replaceChildren(icon(on ? 'stop' : 'mic'), on ? el('span.num', null, `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, '0')}`) : v.phase === 'writing' ? el('span', null, '…') : '');
    voiceButton.title = on ? 'Listening\nClick to stop and get the text. Esc throws it away' : v.phase === 'writing' ? 'Turning it into text' : v.phase ? 'Starting the microphone'
      : `Speak\nClick to start and to stop, or hold while you speak${v.downloading ? `\nThe speech model is being downloaded: ${Math.round(100 * v.part)}%` : v.ready ? '\nIt stays on this computer' : ''}`;
    if (on) voiceTimer = setTimeout(drawVoice, 250);
  }
  const effortNow = (e) => e.levels.find((x) => x.id === e.now);
  function drawEffort() {
    const c = chat(), e = c && c.effort, has = Boolean(e && e.levels.length);
    effortButton.hidden = !has; if (!has) return;
    const now = effortNow(e), name = now ? now.name : e.default;
    effortButton.className = 'pick effortpick' + (now ? ' on' : '');
    effortButton.replaceChildren(icon('effort'), el('span', null, name || 'Effort'));
    effortButton.setAttribute('aria-label', `Effort: ${name || "the model's own choice"}`);
    effortButton.title = `Effort: ${now ? now.name : `the model's own choice${e.default ? ` (${e.default})` : ''}`}\nHow hard the model thinks before it answers\nClick to choose`;
  }
  let cacheTimer = 0;
  function drawCache() {
    const k = state.cache || {}, c = chat(), v = L.cacheView(c && c.cache, k.keep);
    clearTimeout(cacheTimer);
    cacheButton.hidden = !k.able || !c; cacheButton.className = 'pick maskpick cachepick' + (v.clock ? ' on' : '') + (v.low ? ' low' : '');
    cacheButton.replaceChildren(icon('clock'), v.clock ? el('span.num', null, v.clock) : '');
    cacheButton.setAttribute('aria-label', 'Prompt cache');
    cacheButton.title = [`Prompt cache: ${v.chosen}`, v.say, 'Click to choose the time'].filter(Boolean).join('\n');
    const said = pop && pop.kind === 'cache' && pop.box.querySelector('.cachesay'); if (said) said.textContent = v.say;
    if (v.clock) cacheTimer = setTimeout(drawCache, (c.cache.until - Date.now()) % 1000 + 5);
  }
  const shortModel = (n) => String(n || '').split('/').pop().replace(/^[a-z]+:(?=.)/, '').replace(/:free$/, '');

  function drawGo() {
    const c = chat(), halt = Boolean(c && c.busy && !hasDraft()), q = openQuestion(), text = halt ? 'Stop (Esc)' : q ? 'Answer (Enter)' : c && c.busy ? 'Send when swax is done (Enter)' : 'Send (Enter)';
    go.className = 'go' + (halt ? ' halt' : ''); go.title = text; go.setAttribute('aria-label', text); go.disabled = !halt && (!hasDraft() || reading().length > 0);
    go.replaceChildren(icon(halt ? 'stop' : 'up'));
    if (q) input.placeholder = 'Write your own answer…'; else if (state.selection && state.selection.lines) input.placeholder = 'Ask about the selected code…'; else input.placeholder = c && c.busy ? 'Add something for swax to do next…' : 'Ask swax, or type / for commands';
  }

  /** What masking does with a table that was just added, before it is sent. */
  let checked = [];
  function drawChecked() {
    maskBox.hidden = !checked.length || !(state.mask || {}).on;
    maskBox.replaceChildren(...checked.map((f) => el('div.maskline', { role: 'status' }, icon('masked'), el('span', null, f.error ? `${f.name}: ${f.error}` : f.hidden ? `${f.name}: ${L.maskKinds(f.kinds)} will be hidden` : `${f.name}: nothing personal found`),
      !f.error && el('button.linkish', { onclick: () => window.postMessage({ t: 'maskFile', file: f, show: true }, '*') }, 'Compare'), iconButton('x', 'Dismiss', () => { checked = checked.filter((x) => x !== f); drawChecked(); }))));
  }

  function drawChips() {
    const s = state.selection, out = [];
    const where = s && s.lines && (s.lines[0] === s.lines[1] ? s.lines[0] : s.lines.join('-'));
    if (s && s.lines && files.some((f) => f.file.uri === `${s.name}:${where}`)) { /* already there, from the message being edited */ } else if (s && s.lines) {
      out.push(el('span.chip' + (useSelection ? '' : '.off'), { title: useSelection ? 'This code is sent with your message' : 'Not sent' }, icon('code'), el('span', null, `${base(s.name)}:${where}`),
        el('button', { 'aria-label': useSelection ? 'Leave it out' : 'Send it along', onclick: () => { useSelection = !useSelection; drawChips(); } }, icon(useSelection ? 'x' : 'plus'))));
    } else {
      useSelection = true;
      if (s && !input.value.includes('@' + s.name) && !(chat() && feed.childElementCount)) out.push(el('button.chip', { title: `Mention ${s.name}`, onclick: () => insertText(`@${quote(s.name)} `) }, icon('plus'), el('span', null, base(s.name))));
    }
    images.forEach((im, i) => out.push(el('span.chip', null, el('img', { src: im.data, alt: '' }), el('span', null, im.name), el('button', { 'aria-label': 'Remove', onclick: () => { images.splice(i, 1); drawChips(); drawGo(); } }, icon('x')))));
    files.forEach((f, i) => out.push(el('span.chip', null, icon(ICONS[f.kind] ? f.kind : 'code'), el('span', null, f.name), el('button', { 'aria-label': 'Remove', onclick: () => { files.splice(i, 1); drawChips(); drawGo(); } }, icon('x')))));
    reading().forEach((f) => out.push(el('span.chip.reading', { title: 'swax is reading it' }, icon('circle'), el('span', null, f.name))));
    chips.replaceChildren(...out);
  }

  function drawWorking() {
    const c = chat();
    if (!c || !(c.busy || c.summarizing)) { if (working) { clearInterval(working.timer); working.box.remove(); working = null; } return; }
    if (!working) {
      const time = el('span.num'), text = el('span'), box = el('div.working', { role: 'status' }, cells(), text, time);
      working = { box, time, text }; feed.append(box);
      working.tick = () => {
        const now = chat(); if (!now || !working) return;
        const sums = now.summarizing, shown = !sums && ((cur && cur.kind === 'think') || [...steps.values()].some((s) => s.box.classList.contains('live')));     // the step above says it
        working.text.textContent = shown ? '' : sums ? `Summarizing older messages${now.summary ? `, ${now.summary}` : ''}` : cur && cur.kind === 'text' ? 'Writing' : 'Thinking'; working.text.hidden = shown;
        working.time.textContent = L.duration(Math.floor((Date.now() - (sums || now.since)) / 1000) * 1000);
      };
      working.timer = setInterval(working.tick, 500);
    } else if (feed.lastChild !== working.box) feed.append(working.box);
    working.tick();
  }

  const IDEAS = [['search', 'Explain how this project works'], ['warn', 'Find a bug and fix it'], ['execute', 'Run the tests and fix what fails']];
  function drawHello() {
    const p = state.problem, mark = svg({ viewBox: '0 0 24 24', class: 'mark', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.1, 'stroke-linejoin': 'round' }, ['path', { d: HEX, fill: 'currentColor' }], ['path', { d: HEX2 }], ['path', { d: HEX3 }]);
    const say = (h, text, ...acts) => hello.replaceChildren(mark, el('h1', null, h), el('p', null, text), el('div.acts', null, acts));
    const b = (text, t, main) => el('button.btn' + (main ? '.main' : ''), { onclick: () => send(t, t === 'copy' ? { text: 'npm install -g @ote22/swax' } : {}) }, text);
    if (p && p.kind === 'folder') return say('Open a folder to start', 'swax reads, edits and runs code in one folder at a time.', b('Open folder', 'folder', true));
    if (p && p.kind === 'missing') return say('Install swax first', p.text ? `There is no swax program at ${p.text}. Correct the path in the settings, or install swax:\nnpm install -g @ote22/swax` : 'Run this in a terminal, then try again:\nnpm install -g @ote22/swax', b('Copy command', 'copy', true), b('Try again', 'retry'), b('Settings', 'settings'));
    if (p && p.kind === 'closed') return say('swax is closed', 'Your chats are saved.', b('Start swax', 'retry', true));
    if (p && p.kind === 'key') return say('Add an API key', 'swax needs a key from a model provider. Some of them have free models. The setup opens in a terminal; the key stays on this computer.', b('Set up', 'setup', true), b('Try again', 'retry'));
    if (p) return say('swax did not start', (p.text || '').split('\n').slice(-6).join('\n'), b('Try again', 'retry', true), b('Show log', 'log'), b('Settings', 'settings'));
    if (!recent && state.ready) { recent = []; send('history'); }
    hello.replaceChildren(mark, el('h1', null, state.folder ? `What should we do in ${state.folder}?` : 'What should we do?'), el('p', null, state.ready ? 'swax asks before it changes files or runs commands.' : early ? 'Starting swax… Your message goes as soon as it is ready.' : 'Starting swax…'),
      ...IDEAS.map(([i, text]) => el('button.start', { onclick: () => { input.value = text; changed(); input.focus(); } }, icon(i), el('span', null, text))),
      el('button.start.all', { onclick: () => commandsMenu() }, icon('slash'), el('span', null, 'Show all commands'), el('small', null, canRun ? String(allCommands().length) : '')),
      ...(state.apps && state.apps.able && !state.apps.count ? [el('button.start', { onclick: () => window.SwaxUI.apps && window.SwaxUI.apps('discover') }, icon('shield'), el('span', null, 'Auto-detect & authorize your apps'), el('small', null, 'Mail, Excel, Web & MCP'))] : []),
      ...(recent && recent.length ? [el('h2', null, 'Recent chats'), ...recent.slice(0, 4).map((r) => el('button.start', { onclick: () => send('open', { id: r.id }) }, icon('clock'), el('span', null, r.title), el('small', null, ago(r.at))))] : []));
    return undefined;
  }
  function ago(at) {
    const m = (Date.now() - at) / 60000;
    return m < 1 ? 'now' : m < 60 ? `${Math.floor(m)} min` : m < 1440 ? `${Math.floor(m / 60)} h` : m < 43200 ? `${Math.floor(m / 1440)} d` : new Date(at).toLocaleDateString();
  }

  // ----------------------------------------------------------------- menus ---

  function closePop(focus) { if (pop) { pop.box.remove(); pop = null; if (focus) input.focus(); } }

  /** A list above the message box. `items`: [{group, title, note, side, icon, current, run, remove}] */
  function openPop({ items = [], find = '', tabs, empty = 'Nothing found', kind, head }) {
    closePop();
    const list = el('div.list', { role: 'listbox' }), me = { kind, items, index: 0, tab: 0, box: el('div.pop' + (kind === 'slash' || kind === 'commands' ? `.${kind}` : '')) };
    const search = find && el('input', { type: 'text', placeholder: find, 'aria-label': find });
    const tabBar = tabs && el('div.tabs', null, tabs.map(([name], i) => el('button', { 'aria-pressed': i === 0, onclick: () => { me.tab = i; me.index = 0; [...tabBar.children].forEach((x, j) => x.setAttribute('aria-pressed', i === j)); me.draw(); search.focus(); } }, name)));
    me.draw = () => {
      const q = search ? search.value.trim().toLowerCase().split(/\s+/).filter(Boolean) : [];
      me.shown = me.items.filter((x) => q.every((w) => `${x.title} ${x.note || ''} ${x.group || ''} ${x.words || ''}`.toLowerCase().includes(w)) && (!tabs || !tabs[me.tab][1] || tabs[me.tab][1](x))).slice(0, 300);
      me.index = Math.max(0, Math.min(me.index, me.shown.length - 1));
      list.replaceChildren();
      let group = null;
      me.shown.forEach((x, i) => {
        if (x.group && x.group !== group) { group = x.group; list.append(el('h4', null, group, kind === 'commands' && el('span.num', null, String(me.shown.filter((y) => y.group === group).length)))); }
        x.el = el('div.opt' + (i === me.index ? '.on' : ''), { role: 'option', 'aria-selected': i === me.index, title: x.tip, onmousemove: () => me.move(i, true), onmousedown: (e) => e.preventDefault(), onclick: () => me.run(i) },
          x.icon && icon(x.icon), el('div.t', null, el('div', null, x.title), x.note && el('small', null, x.note)), x.side, x.current && icon('check', 'i cur'), x.remove && iconButton('delete', 'Delete', (e) => { e.stopPropagation(); x.remove(); }, '.del'));
        list.append(x.el);
      });
      if (!me.shown.length) list.append(el('div.none', null, typeof me.items.wait === 'string' ? me.items.wait : empty));
    };
    me.move = (i, mouse) => {
      if (!me.shown.length || i === me.index) return;
      me.shown[me.index].el.classList.remove('on'); me.index = (i + me.shown.length) % me.shown.length;
      const on = me.shown[me.index].el; on.classList.add('on'); if (!mouse) on.scrollIntoView({ block: 'nearest' });
    };
    me.run = (i = me.index) => { const x = me.shown[i]; if (x) { if (!x.keepOpen) closePop(true); x.run(); } };
    me.key = (e) => {
      if (e.key === 'ArrowDown') me.move(me.index + 1); else if (e.key === 'ArrowUp') me.move(me.index - 1);
      else if (e.key === 'Tab' && !e.shiftKey && me.shown.length && me.shown[me.index].complete) me.shown[me.index].complete();
      else if ((e.key === 'Enter' || (e.key === 'Tab' && !search)) && !e.shiftKey) { if (!me.shown.length) return false; me.run(); } else if (e.key === 'Escape') closePop(true); else return false;
      e.preventDefault(); e.stopPropagation(); return true;
    };
    const closeBtn = iconButton('x', 'Close (Esc)', (e) => {
      e.stopPropagation();
      if (kind === 'slash' && input.value.trim() === '/') { input.value = ''; changed(); }
      closePop(true);
    }, '.popclose');
    closeBtn.addEventListener('mousedown', (e) => e.preventDefault());
    if (search) {
      const wide = tabs && tabs.length > 3;
      search.addEventListener('input', () => { me.index = 0; me.draw(); });
      me.box.addEventListener('keydown', me.key);
      me.box.append(el('div.find' + (wide ? '.wide' : ''), null, icon('search'), search, wide ? closeBtn : tabBar, wide ? tabBar : closeBtn));
    } else {
      closeBtn.classList.add('float');
      me.box.classList.add('has-float');
      me.box.append(closeBtn);
    }
    if (head) me.box.append(head);
    if (!head || items.length || search || kind === 'pool') { me.box.append(list); me.draw(); }
    dock.append(me.box); pop = me;
    if (search) search.focus();
    return me;
  }
  document.addEventListener('mousedown', (e) => { if (pop && !pop.box.contains(e.target) && !composer.contains(e.target)) closePop(); });

  const MODE_ICONS = { default: 'shield', 'auto-edit': 'edit', plan: 'list', yolo: 'bolt' };
  function modesMenu() {
    const c = chat(); if (!c) return;
    if (pop && pop.kind === 'modes') { closePop(true); return; }
    const p = openPop({ kind: 'modes', items: c.modes.map((m) => ({ group: 'What may swax do by itself?', title: m.name, note: m.description, icon: MODE_ICONS[m.id] || 'shield', current: m.id === c.mode, run: () => send('mode', { id: m.id }) })).concat(c.sandbox ? [{ group: 'Where do commands run?', title: 'On this computer, or in Docker', note: 'See it and change it for this chat', icon: 'computer', run: () => sandboxMenu() }] : []) });
    p.index = Math.max(0, c.modes.findIndex((m) => m.id === c.mode)); p.draw(); input.focus();
  }
  const MODEL_TABS = [['Ready', (x) => x.ready], ['Free', (x) => x.tier === 'free'], ['Paid', (x) => x.tier === 'paid'], ['Plan', (x) => x.tier === 'plan'], ['Local', (x) => x.tier === 'local'], ['All', null]];
  const TIER = { free: 'Free', plan: 'Plan', local: 'Local' };
  const COST_CYCLE = ['local', 'subscribed', 'free', 'paid'];
  const TIER_CYCLE = ['fast', 'balanced', 'strong'];
  let poolDetected = null, poolLoading = false, poolNotice = '';
  function strategyHead() {
    const st = state.strategy || {};
    if (!st.able) return undefined;
    const mode = st.mode || 'off';
    const setMode = (m) => send('budget', { params: { do: 'route', mode: m } });
    return el('div.stratbar', null,
      el('div.stratrow', null,
        el('span.stratlbl', null, 'Strategy'),
        el('div.stratseg', null,
          [['off', 'Single model', 'Always stick to the model you selected'],
           ['auto', 'Smart', 'Route routine turns to your registered cheap/local/subscribed pool; stay on warm cache'],
           ['eco', 'Eco', 'Start almost every turn on your cheapest pool model and escalate on failure']].map(([id, lbl, tip]) =>
            el('button', {
              className: mode === id ? 'on' : '',
              'aria-pressed': String(mode === id),
              title: tip,
              onclick: (e) => { e.stopPropagation(); setMode(id); },
            }, lbl)))),
      el('div.stratrow.sub', null,
        mode !== 'off' && el('button.linkish', {
          title: 'Pin this chat to Single model without changing your global strategy',
          onclick: (e) => { e.stopPropagation(); send('budget', { params: { do: 'route', pin_single: !st.pinSingle } }); },
        }, st.pinSingle ? 'Unpin this chat' : 'Pin single for this chat'),
        el('span.grow'),
        el('button.linkish', {
          title: 'Register your local, subscribed, free, or paid models for cost-efficient routing',
          onclick: (e) => { e.stopPropagation(); poolMenu(); },
        }, `Model Pool (${st.activePoolCount || 0})…`)));
  }
  function modelsMenu(find = '') {
    if (!chat()) return;
    if (pop && pop.kind === 'models' && !find) { closePop(true); return; }
    const p = openPop({ kind: 'models', head: strategyHead(), find: 'Search models', tabs: MODEL_TABS, empty: 'No model like that here. Try the "All" tab.' });
    const [word, ...more] = find.split(' '), tab = MODEL_TABS.findIndex(([name]) => name.toLowerCase() === word.toLowerCase());      // "Free qwen"
    if (tab >= 0) p.box.querySelectorAll('.tabs button')[tab].click();
    const search = tab >= 0 ? more.join(' ') : find;
    if (search) p.box.querySelector('input').value = search;
    p.items.wait = 'Loading models…'; p.draw(); send('models');
  }
  function poolMenu() {
    if (!chat()) return;
    const st = state.strategy || {};
    const pool = st.pool || [];
    const nextOf = (arr, cur) => arr[(arr.indexOf(cur) + 1) % arr.length];
    const head = el('div.stratbar.poolhead', null,
      el('div.stratrow', null,
        el('button.linkish', { onclick: () => modelsMenu() }, '← Models'),
        el('strong', null, `My Model Pool (${pool.length})`),
        el('span.grow'),
        el('button.linkish', {
          disabled: poolLoading,
          onclick: () => { poolLoading = true; poolNotice = ''; poolMenu(); send('budget', { params: { do: 'pool_detect' } }); },
        }, poolLoading ? 'Detecting…' : 'Auto-detect')),
      el('div.stratrow.sub', null,
        el('span.dim', null, 'Only these models are used in Smart / Eco mode.'),
        el('span.grow'),
        el('button.linkish', {
          title: 'Route read-only research/exploration subagents to your cheapest pool model',
          onclick: () => send('budget', { params: { do: 'route', route_subagents: !st.routeSubagents } }),
        }, `Subagents: ${st.routeSubagents ? 'Pool' : 'Inherit'}`)),
      poolNotice && el('div.stratrow.sub', null, el('span.dim', null, poolNotice)),
      pool.length > 0 && el('div.poollist', null, pool.flatMap((e) => [
        el('div.poolrow' + (e.enabled ? '' : '.paused'), null,
          el('span.poolspec', { title: `${e.spec} (vision: ${e.effective_vision ? 'yes' : 'no'})` }, e.label || e.spec),
          el('button.pooltag', {
            title: 'Click to change billing tag (local / subscribed / free / paid)',
            onclick: () => send('budget', { params: { do: 'pool_update', spec: e.spec, cost: nextOf(COST_CYCLE, e.cost) } }),
          }, e.cost),
          el('button.pooltag', {
            title: 'Click to change tier (fast / balanced / strong)',
            onclick: () => send('budget', { params: { do: 'pool_update', spec: e.spec, tier: nextOf(TIER_CYCLE, e.tier) } }),
          }, e.tier),
          el('button.linkish', {
            onclick: () => send('budget', { params: { do: 'pool_update', spec: e.spec, enabled: !e.enabled } }),
          }, e.enabled ? 'Pause' : 'On'),
          el('button.linkish', {
            onclick: () => send('budget', { params: { do: 'pool_remove', spec: e.spec } }),
          }, '×')),
        ...(e.note ? [el('div.poolnote', { role: 'note' }, icon('warn'), el('span', null, e.note))] : [])])));
    const normSpec = (s) => {
      const low = String(s || '').trim().toLowerCase();
      return low.startsWith('ollama:') && low.endsWith(':latest') ? low.slice(0, -7) : low;
    };
    const inPool = new Set(pool.map((e) => normSpec(e.spec)));
    const items = (poolDetected || []).filter((c) => !inPool.has(normSpec(c.spec))).map((c) => ({
      group: 'Detected local & connected models (click to add)',
      title: c.label || c.spec,
      note: `${c.spec} · ${c.cost} · ${c.tier}${c.vision ? ' · vision' : ''}${c.price ? ` · ${c.price}` : ''}`,
      side: el('small.free', null, '+ Add'),
      keepOpen: true,
      run: () => send('budget', { params: { do: 'pool_add', spec: c.spec, cost: c.cost, tier: c.tier, label: c.label, vision: c.vision, max_context: c.max_context } }),
    }));
    const p = openPop({ kind: 'pool', head, items, empty: poolDetected ? 'All detected models are already in your pool.' : 'Click "Auto-detect" above to find your local & connected models, or run /route pool add <model>.' });
    p.draw();
  }
  const saving = [];             // rules on their way to the memory file
  function gotMemory(m) {
    const at = m.req === 'add' ? saving.findIndex((x) => x.rule === m.rule) : -1;
    if (at >= 0) saving.splice(at, 1)[0].done(m.error);
  }
  function gotBudget(m) {
    if (m.req === 'pool_detect') poolLoading = false;
    if (m.error) { poolNotice = m.error; if (pop && pop.kind === 'pool') poolMenu(); return; }
    if (m.data && Array.isArray(m.data.candidates)) poolDetected = m.data.candidates;
    if (m.req === 'pool_add' && m.data && m.data.saved) {
      poolNotice = `Added ${m.data.saved.spec} (${m.data.saved.cost}, ${m.data.saved.tier}).`;
      if (poolDetected) poolDetected = poolDetected.map((c) => (c.spec === m.data.saved.spec ? { ...c, already_in_pool: true } : c));
    } else if (m.req === 'pool_remove' && m.data && m.data.removed) {
      poolNotice = `Removed ${m.data.removed.spec}.`;
      if (poolDetected) poolDetected = poolDetected.map((c) => (c.spec === m.data.removed.spec ? { ...c, already_in_pool: false } : c));
    }
    if (pop && pop.kind === 'pool') poolMenu();
    else if (pop && pop.kind === 'models') {
      const old = pop.box.querySelector('.stratbar');
      const next = strategyHead();
      if (old && next) old.replaceWith(next);
    }
  }
  function gotModels(m) {
    if (!pop || pop.kind !== 'models') return;
    const c = chat(), item = (x, group) => ({ group, title: x.name, note: [x.id, x.price, x.note, x.can].filter(Boolean).join(' · '), ready: x.ready, tier: x.tier || (x.free ? 'free' : ''), current: x.id === c.model, side: el('small' + (x.free ? '.free' : ''), null, x.ready ? TIER[x.tier || (x.free && 'free')] || '' : 'Needs a key'), run: () => send('model', { id: x.id }) });
    const seen = m.recent.map((id) => m.models.find((x) => x.id === id) || { id, name: shortModel(id), ready: true, free: /:free$/.test(id) });
    const start = m.ollama === 'stopped' ? [{ group: 'On this computer', title: 'Start Ollama', note: 'It is installed, but not running. Its models are shown when it runs', icon: 'circle', ready: true, tier: 'local', run: () => runCommand('/provider start ollama') }] : [];
    pop.items = [...start, ...seen.map((x) => item(x, 'Recent')), ...m.models.filter((x) => !m.recent.includes(x.id)).map((x) => item(x, x.provider))]; pop.draw();
  }
  function historyMenu() {
    const p = openPop({ kind: 'history', find: 'Search chats', empty: 'No saved chats in this folder yet' });
    p.items.wait = 'Loading…'; p.draw(); send('history');
  }
  function gotHistory(m) {
    recent = m.items;
    if (hello.isConnected) drawHello();
    if (!pop || pop.kind !== 'history') return;
    const day = new Date().setHours(0, 0, 0, 0), group = (at) => (at >= day ? 'Today' : at >= day - 864e5 ? 'Yesterday' : at >= day - 7 * 864e5 ? 'Last 7 days' : 'Older');
    pop.items = m.items.map((r) => ({ group: group(r.at), title: r.title, current: r.id === m.active, side: el('small', null, r.busy ? 'Working' : ago(r.at)), run: () => send('open', { id: r.id }), remove: () => send('delete', { id: r.id }) })); pop.draw();
  }
  function addMenu() {
    if (pop && pop.kind === 'add') { closePop(true); return; }
    const f = state.find || {}, add = 'Add to your message', by = 'Search by meaning', search = [];
    if (f.on) search.push({ group: by, title: 'Search everything', note: 'Code, texts, chats, pictures, voice and video', icon: 'search', run: () => send('find') }, { group: by, title: 'Turn the search off', icon: 'off', run: () => send('findOff') });
    else if (f.downloading) search.push({ group: by, title: `Downloading, ${Math.round(100 * f.part)}%`, note: `${f.text}\nClick to pause`, icon: 'insert', run: () => send('findPause') });
    else if (f.installed) search.push({ group: by, title: 'Turn the search on', note: 'Find things by what they are about', icon: 'search', run: () => send('findSetup') });
    else if (f.able) search.push({ group: by, title: 'Download the search', note: `Google's EmbeddingGemma 2, about ${f.size}. Finds code, chats, pictures, voice and video by what they are about, on this computer`, icon: 'insert', run: () => send('findSetup') });
    openPop({ kind: 'add', items: [
      { group: add, title: 'Files from this computer', note: 'Text, code, pictures, voice or video', icon: 'files', run: () => send('add') },
      { group: add, title: 'Picture', icon: 'image', run: () => send('add', { what: 'image' }) },
      { group: add, title: 'Voice or video', note: f.on ? '' : 'Needs the search by meaning', icon: 'sound', run: () => send('add', { what: 'media' }) },
      { group: add, title: 'File of this project', icon: 'read', run: () => insertText(input.selectionStart && !/\s$/.test(input.value.slice(0, input.selectionStart)) ? ' @' : '@') },
      ...search] }); input.focus();
  }
  function cacheMenu() {
    const c = chat(); if (!c) return;
    if (pop && pop.kind === 'cache') { closePop(true); return; }
    const keep = (state.cache || {}).keep || '', group = 'How long the provider keeps what the model has read', say = L.cacheView(c.cache, keep).say;
    const p = openPop({ kind: 'cache', head: c.cache && say ? el('div.cachesay', { role: 'status' }, say) : undefined, items: [
      { group, title: 'Automatic', note: 'swax asks for nothing. Some providers keep a cache by themselves', icon: 'circle', current: !keep, run: () => send('cache', { keep: '' }) },
      { group, title: '5 minutes', note: 'Keeping costs a little more, reading it again much less. Good while you work', icon: 'clock', current: keep === '5m', run: () => send('cache', { keep: '5m' }) },
      { group, title: '1 hour', note: 'Keeping costs about twice as much. Good if you take breaks between messages', icon: 'clock', current: keep === '1h', run: () => send('cache', { keep: '1h' }) }] });
    p.index = ['', '5m', '1h'].indexOf(keep); p.draw(); input.focus();
  }
  function effortMenu() {
    const c = chat(); if (!c) return;
    if (pop && pop.kind === 'effort') { closePop(true); return; }
    const e = c.effort || { levels: [] }, group = 'How hard the model thinks before it answers';
    if (!e.levels.length) { openPop({ kind: 'effort', head: el('div.cachesay', { role: 'status' }, `${shortModel(c.model)} has no effort to choose. Other models do.`) }); input.focus(); return; }
    const p = openPop({ kind: 'effort', items: [
      { group, title: "Model's own choice", note: e.default ? `${e.default}, for this model` : 'swax asks for nothing', icon: 'circle', current: !e.now, run: () => send('effort', { level: '' }) },
      ...e.levels.map((x) => ({ group, title: x.name, note: x.note, icon: 'effort', current: x.id === e.now, run: () => send('effort', { level: x.id }) }))] });
    p.index = 1 + e.levels.findIndex((x) => x.id === e.now); p.draw(); input.focus();
  }
  function sandboxMenu(change) {
    const c = chat(); if (!c) return;
    if (!change && pop && pop.kind === 'sandbox') { closePop(true); return; }
    const p = openPop({ kind: 'sandbox' }); p.items.wait = 'Asking Docker…'; p.draw(); send('sandbox', change); input.focus();
  }
  function gotSandbox(m) {
    const c = chat(); if (!c || c.id !== m.chat || !pop || pop.kind !== 'sandbox') return;
    openPop({ kind: 'sandbox', head: el('div.cachesay', { role: 'status' }, L.sandboxSay(m.view)), items: L.sandboxItems(m.view).map((x) => ({ ...x, run: () => sandboxMenu(x.change) })) }); input.focus();
  }
  function maskMenu() {
    const c = chat(), k = state.mask || {}; if (!c) return;
    if (!k.view) { send('mask'); return; }
    if (pop && pop.kind === 'mask') { closePop(true); return; }
    const group = 'Personal data in your messages and files';
    openPop({ kind: 'mask', items: [
      { group, title: k.on ? 'Hide it from the model: on' : 'Hide it from the model', note: k.on ? 'Click to turn it off. The model then gets everything as it is' : 'The model gets placeholders. You and your files keep the real values', icon: k.on ? 'masked' : 'eye', current: k.on, run: () => send('mask') },
      { group, title: 'See what the model got', note: k.count ? `${k.count} ${k.count === 1 ? 'value' : 'values'} hidden in this chat, and how they come back` : 'Your data, the placeholders, the answer, and how the values come back', icon: 'list', run: () => window.SwaxUI.masking('chat') },
      { group, title: 'Check a file: Word, Excel, CSV, PDF, JSON, database', note: 'Shows it next to what the model would get. Nothing is sent', icon: 'files', run: () => send('maskFile') }] }); input.focus();
  }
  let fullFor = -1;                                   // the total that the open view shows
  function usageMenu() {
    const c = chat(); if (!c) return;
    if (pop && pop.kind === 'usage') { closePop(true); return; }
    const u = c.usage, line = (k, v) => [el('dt', null, k), el('dd.num', null, v)], full = el('div.fullness');
    drawFullness(full, u, null); if (state.contextView) send('context');
    openPop({ kind: 'usage', head: el('div.stats', null, full, el('h4', null, 'This chat so far'),
      el('dl', null, u.calls > 0 && line('Model calls', String(u.calls)), line(u.cached > 0 ? 'In, new' : 'In', L.short(Math.max(0, u.input - u.cached))), u.cached > 0 && line('In, cached', L.short(u.cached)), line('Out', L.short(u.output)), u.thinking > 0 && line('Out, of which thinking', L.short(u.thinking)), (u.cost > 0 || u.unpriced) && line('Estimated cost', u.cost > 0 ? `${u.unpriced ? 'More than ' : ''}$${u.cost < 0.01 ? u.cost.toFixed(4) : u.cost.toFixed(2)}` : 'Price unknown')),
      feed.childElementCount > 0 && el('button.btn', { title: 'Replaces older messages by a summary', onclick: () => { closePop(true); send('compact'); } }, icon('fold'), 'Summarize older messages')) });
  }

  /** What fills the context window. `view` comes a moment later; without it (an older swax) there is only the total. */
  function drawFullness(box, u, view) {
    const size = view ? view.size : u.size, used = view ? view.used : u.used, open = new Set([...box.querySelectorAll('details[open]')].map((d) => d.dataset.part));
    const say = (p) => `${p.title}: ${L.short(p.tokens)} tokens, ${L.percent(p.tokens, size)}`;
    const parts = view ? view.parts : [{ id: 'messages', title: 'In use', tokens: used }], filled = parts.filter((p) => p.tokens > 0);
    const bar = el('div.parts', { role: 'img', 'aria-label': [...filled, { title: 'Free space', tokens: Math.max(0, size - used) }].map(say).join('. ') },
      filled.map((p) => { const i = el(`i.p-${p.id}`, { title: `${p.title}\n${L.short(p.tokens)} tokens, ${L.percent(p.tokens, size)}` }); i.style.flexGrow = String(p.tokens); return i; }));
    const rest = el('i.p-free', { title: `Free space\n${L.short(Math.max(0, size - used))} tokens, ${L.percent(Math.max(0, size - used), size)}` }); rest.style.flexGrow = String(Math.max(0, size - used)); bar.append(rest);
    const row = (p) => [el(`i.dot.p-${p.id}`), el('span.name', null, p.title, p.note && el('small', null, p.note)), el('span.num.dim', null, L.short(p.tokens)), el('b.num', null, L.percent(p.tokens, size))];
    const inside = (items) => {
      let group = '';
      return items.flatMap((x) => { const h = x.group && x.group !== group ? el('div.sub.of', null, x.group) : null; group = x.group || ''; return [h, el('div.sub', null, el('span.name', null, x.title), el('span.num.dim', null, L.short(x.tokens)), el('span.num.dim', null, L.percent(x.tokens, size)))]; });
    };
    box.replaceChildren(el('div.total', null, 'Context ', el('b.num', null, L.short(used)), el('span.dim.num', null, ` of ${L.short(size)} tokens`), el('b.num.share', null, `${L.percent(used, size)} full`)), bar,
      ...(view ? [el('div.fills', null, view.parts.map((p) => (p.items && p.items.length
        ? el('details', { 'data-part': p.id, open: open.has(p.id) }, el('summary.fill', { title: `${p.title}\nShow what is in it` }, icon('down', 'i turn'), row(p)), inside(p.items))
        : el('div.fill', null, el('span.turn'), row(p)))), el('div.fill.free', null, el('span.turn'), row({ id: 'free', title: 'Free space', tokens: view.free }))),
      el('small.dim', null, L.autoCompact(view)),
        el('div.sizes', null, el('small.dim', null, view.limit ? `You set the most for this model to ${L.short(view.limit)} tokens.` : view.window ? `This model takes ${L.short(view.window)} tokens. swax uses all of it, less the room for the answer.` : 'Nobody says how much this model takes.'),
          el('button.btn', { title: 'A smaller chat is faster, and costs less with a paid model', onclick: () => { closePop(true); complete('/context'); } }, 'Change the size'))] : []));
  }

  const COMMANDS = [
    ['/new', 'Start a new chat', 'plus', () => send('new')], ['/history', 'Open an earlier chat', 'clock', () => historyMenu()], ['/model', 'Show the model in use', 'chip', () => send('usedModel')],
    ['/list', 'Choose a model', 'list', () => modelsMenu()], ['/provider', 'Connect, test or remove model providers and their keys', 'insert', () => send('provider')],
    ['/clear', 'Start again with an empty chat', 'delete', () => send('new')],
    ['/mode', 'Choose what swax may do without asking', 'shield', () => modesMenu()], ['/usage', 'Show context and tokens', 'circle', () => usageMenu()], ['/compact', 'Summarize older messages to make room', 'fold', () => send('compact')],
    ['/effort', 'Choose how hard the model thinks', 'effort', () => effortMenu()],
    ['/sandbox', 'Choose where commands run: on this computer, in the Windows sandbox or in Docker', 'shield', () => sandboxMenu()],
    ['/cache', 'Choose how long the provider keeps the prompt', 'clock', () => cacheMenu()],
    ['/add', 'Add files, pictures, voice or video', 'plus', () => send('add')], ['/voice', 'Speak a message instead of typing it', 'mic', () => send('voice', { what: 'start' })], ['/find', 'Search everything by meaning', 'search', () => send('find')],
    ['/help', 'Show all commands', 'search', () => showCommands()], ['/restart', 'Restart swax', 'undo', () => send('retry')], ['/mask', 'Hide personal data from the model, and see what it gets', 'masked', () => maskMenu()], ['/computer', 'Let swax use your Windows apps, or stop it', 'computer', () => send('computer')], ['/net', 'Open the Swax Network', 'net', () => window.SwaxUI.network()], ['/settings', 'Open the settings', 'list', () => send('settings')],
  ];

  // The rest comes from swax: all the commands of its terminal.
  let listed = [], canRun = false;
  const COMMAND = /^\/[a-z?][\w?-]*(\s|$)/i, isCommand = (text) => canRun && COMMAND.test(text.trim());
  /** Every command: the editor's own and swax's, in groups. */
  const allCommands = () => L.commandGroups(COMMANDS.map(([name, about, ic, run]) => ({ name, about, ic, run })), listed);
  function commandsMenu() {
    if (pop && pop.kind === 'commands') { closePop(true); return; }
    const items = () => allCommands().map((c) => ({ title: c.name, note: c.about, group: c.group, icon: c.ic, words: c.aliases.join(' '), tip: L.commandTip(c),
      side: c.aliases.length ? el('small.aka', null, c.aliases.slice(0, 2).join(' ')) : undefined, run: () => pick(c) }));
    openPop({ kind: 'commands', items: items(), find: `Search ${items().length} commands`, empty: 'No command like that',
      head: canRun ? undefined : el('div.cachesay', { role: 'status' }, 'The commands of swax itself appear here as soon as it has started.') });
  }
  /** From the panel: what is already written in the message box stays. */
  function pick(c) {
    if (c.run) c.run();
    else if (c.needs) { const draft = input.value.trim(); complete(c.name); if (draft) insertText(draft); }
    else { stick = true; send('command', { line: c.name, columns: columns() }); }
  }
  const showCommands = () => { if (!pop || pop.kind !== 'commands') commandsMenu(); };
  function runCommand(line) { closePop(); input.value = ''; changed(); stick = true; send('command', { line, columns: columns() }); }
  function complete(name) { input.value = `${name} `; changed(); input.focus(); input.setSelectionRange(input.value.length, input.value.length); }
  function commandItems(typed) {
    const items = allCommands().filter((c) => c.name.startsWith(typed)).map((c) => ({ name: c.name, note: c.about, ic: c.ic, group: typed === '/' ? c.group : '',
      run: () => { if (c.run) { input.value = ''; changed(); c.run(); } else if (c.needs) complete(c.name); else runCommand(c.name); } }));
    if (typed.length > 1) for (const c of listed) for (const a of c.aliases) if (a.startsWith(typed) && !items.some((x) => x.name === a || x.name === c.name)) items.push({ name: a, note: `Same as ${c.name}`, ic: 'execute', run: () => runCommand(a) });
    return L.typedFirst(items, typed).map((x) => ({ title: x.name, icon: x.ic, group: x.group, side: el('small', null, x.note), run: x.run, complete: () => complete(x.name) }));
  }
  /** How to write the command that is being typed. */
  function usageOf(name) {
    const c = listed.find((x) => x.name === name || x.aliases.includes(name));
    return c && c.usage !== c.name && el('div.usageof', null, el('code', null, c.usage), c.options.length > 0 && el('dl', null, c.options.flatMap(([k, v]) => [el('dt', null, k), el('dd', null, v)])));
  }

  // ---------------------------------------------------------------- typing ---

  const quote = (n) => (/\s/.test(n) ? `"${n}"` : n);
  function insertText(text, from = input.selectionStart) { input.setRangeText(text, from, input.selectionEnd, 'end'); changed(); input.focus(); }
  const typedFile = () => L.typedFile(input.value.slice(0, input.selectionStart));

  function changed() {
    input.style.height = 'auto'; input.style.height = `${input.scrollHeight}px`;
    drawGo(); drawChips();
    vscode.setState({ draft: input.value });
    const at = typedFile(), slash = /^\/([\w?-]*)$/.exec(input.value), started = /^(\/[\w?-]+)\s[^\n]*$/.exec(input.value);
    if (slash) {
      const items = commandItems(input.value.toLowerCase());
      if (items.length) { openPop({ kind: 'slash', items }); return; }
    }
    const head = started && canRun && usageOf(started[1].toLowerCase());
    if (head) { if (!pop || pop.kind !== 'usageof' || pop.name !== started[1]) { openPop({ kind: 'usageof', head }); pop.name = started[1]; } if (!at) return; }
    if (at) { send('files', { typed: at[1] }); return; }
    if (pop && (pop.kind === 'slash' || pop.kind === 'files' || (pop.kind === 'usageof' && !head))) closePop();
  }
  function gotFiles(m) {
    const at = typedFile();
    if (!at || at[1] !== m.typed || document.activeElement !== input) return;
    if (!m.names.length) { if (pop && pop.kind === 'files') closePop(); return; }
    openPop({ kind: 'files', items: m.names.map((n) => ({ title: base(n), icon: 'read', side: el('small', null, n.includes('/') ? n.slice(0, n.lastIndexOf('/')) : ''), run: () => insertText(`@${quote(n)} `, input.selectionStart - at[1].length - 1) })) });
  }

  function submit(now) {
    if (!hasDraft()) return;
    if (!state.ready && !state.problem && !COMMANDS.some((x) => x[0] === input.value.trim().toLowerCase())) { closePop(); wait(true); return; }
    if (!now && !canRun && state.ready && COMMAND.test(input.value.trim())) { closePop(); wait(true); sendEarly(); return; }    // never to the model
    if (isCommand(input.value)) { const line = input.value.trim(); if (!/^\/(provider|connect|login|setup|auth|key)\b/i.test(line)) said.push(line); back = -1; runCommand(line); return; }
    const words = /^\/find\s+(\S[^]*)$/i.exec(input.value.trim());
    if (words) { input.value = ''; changed(); closePop(); send('find', { text: words[1] }); return; }
    const typed = input.value.trim().toLowerCase(), more = /^\/(list|models|model)\s+(\S+)$/i.exec(input.value.trim());
    if (more && chat()) { input.value = ''; changed(); closePop(); if (more[1].toLowerCase() === 'model') send('model', { id: more[2] }); else modelsMenu(more[2]); return; }
    const c = COMMANDS.find((x) => x[0] === ({ '/models': '/list', '/key': '/provider', '/connect': '/provider' }[typed] || typed));
    if (!c && (!state.ready || reading().length)) return;
    const text = input.value, sent = { images, files }, q = c ? null : openQuestion();
    if (q && text.trim() && !images.length && !files.length) { said.push(text); back = -1; input.value = ''; changed(); closePop(); stick = true; send('answer', { key: q.key, option: '', text }); return; }
    input.value = ''; images = []; files = []; checked = []; drawChecked(); changed(); closePop(); stick = true;
    if (c) c[3](); else { if (text.trim()) said.push(text); back = -1; send('send', { text, ...sent, selection: useSelection }); }
  }
  const said = []; let back = -1;

  /** Enter while swax still starts: the message waits in the box, and goes as soon as swax is ready. Typing on takes that back. */
  let early = false;
  function wait(on) { if (early === on) return; early = on; drawState(); }
  function sendEarly(now) {
    if (!early) return;
    if (state.problem || !hasDraft()) wait(false);
    else if (state.ready && !reading().length) {
      if (canRun || now || !input.value.trim().startsWith('/')) { early = false; submit(now); drawState(); }
      else setTimeout(() => sendEarly(true), 3000);       // the list of commands comes a moment later, an old swax has none
    }
  }

  input.addEventListener('input', () => { wait(false); changed(); });
  input.addEventListener('keydown', (e) => {
    if (e.isComposing) return;
    if (pop && !pop.box.contains(e.target) && pop.shown && pop.key(e)) return;
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); }
    else if (e.key === 'Tab' && e.shiftKey && chat()) {
      e.preventDefault();
      const ring = ['default', 'auto-edit', 'plan'], next = ring[(ring.indexOf(chat().mode) + 1) % ring.length]; send('mode', { id: next });
    } else if (e.key === 'ArrowUp' && said.length && (!input.value || back >= 0) && input.selectionStart === 0) {
      e.preventDefault(); back = Math.min(said.length - 1, back + 1); input.value = said[said.length - 1 - back]; changed(); closePop(); input.setSelectionRange(0, 0);
    } else if (back >= 0 && e.key.length === 1) back = -1;
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (voice().phase === 'recording' || voice().phase === 'starting') { send('voice', { what: 'cancel' }); return; }
    if (pop) closePop(true); else if (chat() && chat().busy) send('stop');
  });
  document.addEventListener('keydown', (e) => {            // Alt+Up and Alt+Down: from one of your messages to the next
    if (!e.altKey || e.ctrlKey || e.metaKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') || !feed.isConnected) return;
    e.preventDefault();
    const top = scroll.getBoundingClientRect().top, at = (n) => n.getBoundingClientRect().top - top, mine = [...feed.querySelectorAll('.me')];
    const to = e.key === 'ArrowUp' ? mine.reverse().find((n) => at(n) < 0) : mine.find((n) => at(n) > 20);
    if (to) { stick = false; scroll.scrollTop += at(to) - 10; } else if (e.key === 'ArrowDown') { stick = true; toEnd(); } else if (older.length) drawOlder();
  });

  /** Dropped or pasted: pictures go in at once, the rest is read by the extension. */
  function addFiles(files) {
    for (const f of files) {
      if (!/^image\/(png|jpeg|gif|webp)$/.test(f.type)) {
        if (f.size > 5e7) send('cantAdd', { name: f.name, why: 'It is too big to drop here. Use + instead.' });
        else f.arrayBuffer().then((data) => send('dropped', { name: f.name, data }), () => send('cantAdd', { name: f.name, why: 'It can\'t be read. Folders can\'t be dropped here.' }));
        continue;
      }
      if (f.size > 8e6 || images.length > 7) { send('cantAdd', { name: f.name, why: f.size > 8e6 ? 'Pictures can be up to 8 MB.' : 'A message can have 8 pictures.' }); continue; }
      const r = new FileReader();
      r.onload = () => { images.push({ name: f.name || 'image.png', data: r.result }); drawChips(); drawGo(); };
      r.readAsDataURL(f);
    }
  }
  input.addEventListener('paste', (e) => { const f = [...e.clipboardData.files]; if (f.length) { e.preventDefault(); addFiles(f); } });
  composer.addEventListener('dragover', (e) => { e.preventDefault(); composer.classList.add('drop'); });
  composer.addEventListener('dragleave', () => composer.classList.remove('drop'));
  composer.addEventListener('drop', (e) => { e.preventDefault(); composer.classList.remove('drop');
    const uris = (e.dataTransfer.getData('application/vnd.code.uri-list') || e.dataTransfer.getData('text/uri-list')).split(/\r?\n/).filter((u) => /^file:/i.test(u));
    if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files); else if (uris.length) send('droppedFiles', { uris }); });

  // -------------------------------------------------- from the extension ---

  let chatId = null;
  window.addEventListener('message', ({ data: m }) => {
    if (m.t === 'log') { closePop(); reset(m.log); }
    else if (m.t === 'event') { draw(m.event, m.event.t); if (!feed.isConnected) drawState(); else if (!['text', 'think', 'out'].includes(m.event.k)) { drawWorking(); drawStrips(); } }
    else if (m.t === 'state') {
      state = m.state;
      if (!state.strategy || !state.strategy.able) { poolDetected = null; poolLoading = false; }
      if (chat() && chat().id !== chatId) { chatId = chat().id; openStrips = new Set(); openChangedFiles = new Set(); checked = []; }
      drawChecked();
      drawState();
      sendEarly();
      if (pop && pop.kind === 'usage' && state.contextView && chat() && chat().usage.used !== fullFor) { fullFor = chat().usage.used; send('context'); }
      if (pop && pop.kind === 'pool') poolMenu();
      else if (pop && pop.kind === 'models') { const old = pop.box.querySelector('.stratbar'), next = strategyHead(); if (old && next) old.replaceWith(next); }
    } else if (m.t === 'maskChecked') { checked = [...checked.filter((x) => x.name !== m.file.name), m.file].slice(-3); drawChecked(); }
    else if (m.t === 'context') { const box = document.querySelector('.fullness'); if (m.view && box && chat() && chat().id === m.chat) { fullFor = m.view.used; drawFullness(box, chat().usage, m.view); } }
    else if (m.t === 'models') gotModels(m);
    else if (m.t === 'budget') gotBudget(m);
    else if (m.t === 'memory') gotMemory(m);
    else if (m.t === 'history') gotHistory(m);
    else if (m.t === 'sandbox') gotSandbox(m);
    else if (m.t === 'commands') { listed = m.list; canRun = m.able; if (pop && pop.kind === 'commands') { closePop(); commandsMenu(); } if (!feed.isConnected) drawState(); if (canRun) sendEarly(); }
    else if (m.t === 'files') gotFiles(m);
    else if (m.t === 'insert' && m.spoken) insertText((input.selectionStart && !/\s$/.test(input.value.slice(0, input.selectionStart)) ? ' ' : '') + m.text + (/^\S/.test(input.value.slice(input.selectionEnd)) ? ' ' : ''));
    else if (m.t === 'insert' && m.add) { images = [...images, ...(m.images || [])].slice(0, 8); files = [...files, ...(m.files || [])]; if (m.text) insertText(m.text); else changed(); input.focus(); }
    else if (m.t === 'insert') { input.value = [m.text, input.value].filter(Boolean).join('\n\n'); images = [...(m.images || []), ...images].slice(0, 8); files = [...(m.files || []), ...files]; changed(); if (m.focus) { input.focus(); input.setSelectionRange(m.text.length, m.text.length); } }
    else if (m.t === 'show') { if (m.what === 'history') historyMenu(); else if (m.what === 'effort') effortMenu(); else if (m.what === 'sandbox') sandboxMenu(); else if (m.what === 'mask') maskMenu(); else if (m.what === 'apps') { if (window.SwaxUI.apps) window.SwaxUI.apps(m.tab, { onboarding: Boolean(m.onboarding) }); } else if (m.what === 'models') modelsMenu(m.find); else if (m.what === 'commands') showCommands(); else if (m.what === 'usage') usageMenu(); else if (m.what === 'modes') modesMenu(); else if (m.what === 'cache') cacheMenu(); else if (m.what === 'verbose') setVerbose(m.on); else if (m.what !== 'network') (askBox.firstChild || input).focus(); }
  });

  // ------------------------------------------------------------ tooltips ---
  // Everything with a title gets one: the first line says what it is, the others explain it.

  const tip = el('div.tip', { role: 'tooltip', hidden: true });
  let over = null, tipTimer = 0, tipGone = 0, tipWatch = 0;
  document.body.append(tip);
  function hideTip() { clearTimeout(tipTimer); clearInterval(tipWatch); over = null; if (!tip.hidden) { tip.hidden = true; tipGone = Date.now(); } }
  function tipFor(t) {
    if (t === over) return;
    hideTip(); if (!t) return;
    if (t.title) {                                             // ours instead of the browser's
      t.dataset.tip = t.title; t.removeAttribute('title');
      if (!t.getAttribute('aria-label') && !t.textContent.trim()) t.setAttribute('aria-label', t.dataset.tip); else if (t.dataset.tip.includes('\n')) t.setAttribute('aria-description', t.dataset.tip.split('\n').slice(1).join('. '));
    }
    const text = t.dataset.tip;
    if (!text || (text === t.textContent && t.scrollWidth <= t.clientWidth && t.scrollHeight <= t.clientHeight + 1)) return;     // it can be read already
    over = t;
    tipTimer = setTimeout(() => {
      if (!t.isConnected) { hideTip(); return; }
      const [head, ...rest] = text.split('\n'), r = t.getBoundingClientRect(), w = document.documentElement.clientWidth, h = document.documentElement.clientHeight;
      tip.replaceChildren(el('b', null, head), ...rest.map((x) => el('div', null, x))); tip.hidden = false;
      const above = r.top > h / 2 ? r.top - tip.offsetHeight - 6 : r.bottom + 6;
      tip.style.left = `${Math.max(6, Math.min(w - tip.offsetWidth - 6, r.left + r.width / 2 - tip.offsetWidth / 2))}px`;
      tip.style.top = `${Math.max(4, Math.min(h - tip.offsetHeight - 4, above))}px`;
      tipWatch = setInterval(() => { if (!t.isConnected) hideTip(); else if (t.title && t.title !== text) { hideTip(); tipFor(t); } }, 250);     // gone, or it says something new
    }, Date.now() - tipGone < 400 ? 60 : 400);
  }
  const tipped = (e) => (e.target.closest ? e.target.closest('[title],[data-tip]') : null);
  document.addEventListener('mouseover', (e) => tipFor(tipped(e)));
  document.addEventListener('focusin', (e) => { if (e.target.matches(':focus-visible')) tipFor(tipped(e)); });
  document.documentElement.addEventListener('mouseleave', hideTip);
  for (const e of ['mousedown', 'keydown', 'scroll', 'focusout']) document.addEventListener(e, hideTip, true);
  window.addEventListener('blur', hideTip);

  /** For net.js, the Network page. */
  window.SwaxUI = {
    el, icon, iconButton, send, copyButton, focus: () => input.focus(), insert: (text) => insertText(text),
    md: (text) => el('div.md', null, L.markdown(text).map(fromTree)),
    setBadge(status, news) {
      netButton.hidden = false;
      netButton.className = `pick netpick ${status}`; netButton.replaceChildren(icon('net'), news > 0 ? el('b.count', null, String(news)) : el('i'));
      const say = { off: 'Not connected', online: 'Connected', connecting: 'Reconnecting', elsewhere: 'Moved to another swax' }[status];
      netButton.title = `Swax Network\n${news ? `${news} waiting for you` : say}\nTalk to friends and ask their agents`; netButton.setAttribute('aria-label', `Swax Network: ${news ? `${news} waiting` : say}`);
    },
  };

  const kept = vscode.getState();
  if (kept && kept.draft) input.value = kept.draft;
  if (getComputedStyle(document.body).getPropertyValue('--vscode-sideBar-background') === '') document.body.classList.add('in-tab');
  changed(); drawState();
  setTimeout(() => send('ready'));          // after net.js, which also wants the first state
})();
