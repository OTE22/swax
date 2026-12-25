// The Data masking page: on the left what is on this computer, on the right what the model has, and how a value goes there and back.
(function () {
  'use strict';
  const { el, icon, iconButton, send } = window.SwaxUI, L = window.SwaxLib;

  let state = {}, open = false, tab = 'chat', view = null, file = null, stamp = '';
  const title = el('h2', null, 'Data masking'), toggle = el('button.btn.small', { onclick: () => send('mask') });
  const tabs = el('div.tabs', { role: 'tablist' }), body = el('div.netbody.maskbody', { tabIndex: -1 });
  const page = el('section.net.maskpage', { hidden: true, 'aria-label': 'Data masking' },
    el('header', null, iconButton('left', 'Back to the chat', () => close()), title, toggle, iconButton('x', 'Close', () => close())), tabs, body);
  document.getElementById('app').append(page);
  page.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } });

  function show(where) { open = true; page.hidden = false; if (where) tab = where; ask(); draw(); (tabs.querySelector('[aria-selected=true]') || body).focus(); }
  function close() { open = false; page.hidden = true; window.SwaxUI.focus(); }
  const ask = () => { if (state.chat && (state.mask || {}).view) send('maskView'); };

  // ------------------------------------------------------- values in a text ---

  /** `side` 0: the real value, 1: the placeholder. Pointing at one marks it everywhere. */
  function text(pieces, side) {
    return pieces.map((p) => (typeof p === 'string' ? p : el(side ? 'span.held' : 'span.real', { 'data-v': p[0], tabIndex: 0, 'aria-label': `${L.maskKind(p[2], 1)}: ${p[side]}`,
      title: side ? `${L.maskKind(p[2], 1)}, hidden\nReally: ${p[0]}` : `${L.maskKind(p[2], 1)}\nThe model gets: ${p[1]}` }, p[side])));
  }
  function mark(e) {
    const on = e.type === 'mouseover' || e.type === 'focusin', v = e.target.closest && e.target.closest('[data-v]');
    body.querySelectorAll('.same').forEach((x) => x.classList.remove('same'));
    if (on && v) body.querySelectorAll('[data-v]').forEach((x) => { if (x.dataset.v === v.dataset.v) x.classList.add('same'); });
  }
  for (const kind of ['mouseover', 'mouseleave', 'focusin', 'focusout']) body.addEventListener(kind, mark);

  const HERE = 'On your computer', THERE = 'What the model has';
  const heads = () => el('div.pair.heads', null, el('h3', null, icon('computer'), HERE), el('h3', null, icon('masked'), THERE));

  // ---------------------------------------------------------------- the chat ---

  const WAY = { file: ['', 'send'], out: ['Your message', 'send'], in: ['The model’s answer', 'back'], call: ['The model uses ', 'back'] };
  function step(s) {
    const flat = s.text || s.tables.flatMap((t) => t.rows.flat(2)), [name, way] = WAY[s.way], label = s.way === 'call' ? name + s.what : s.way === 'file' ? s.what : s.what === 'ask_user' ? 'Your answer' : s.what ? `What ${s.what} found` : name, hidden = new Set(flat.filter((p) => typeof p !== 'string').map((p) => p[1])).size;
    const say = way === 'send' ? (hidden ? `${hidden} hidden before it was sent` : 'Nothing to hide here') : hidden ? `${hidden} put back for you` : 'No hidden values in it';
    if (s.tables) return el('div', null, el('section.maskstep', null, el('h4', null, el('b', null, label), el('span', null, 'The file you added'))), s.tables.map(table));
    return el(`section.maskstep.${way}`, null, el('h4', null, el('b', null, label), el('span', null, say)),
      el('div.pair', null, el('div.half', { dir: 'auto' }, text(s.text, 0)), el('div.way', { 'aria-hidden': 'true' }, icon(way === 'send' ? 'right' : 'left')), el('div.half.model', { dir: 'auto' }, text(s.text, 1))),
      s.cut && el('p.dim', null, 'Only the beginning is shown.'));
  }
  function drawChat() {
    const steps = view ? view.steps : [];
    if (!steps.length) {
      return [el('div.netintro', null, el('h1', null, state.mask && state.mask.on ? 'Nothing sent yet' : 'Masking is off'),
        el('p', null, state.mask && state.mask.on ? 'After your next message you see here what stayed on your computer, what the model got, and how its answer was turned back.'
          : 'The model gets your messages and files as they are. Turn masking on to replace personal data with placeholders before anything is sent.')),
      el('div.bar', null, !(state.mask && state.mask.on) && el('button.btn.main', { onclick: () => send('mask') }, 'Turn masking on'), el('button.btn', { onclick: () => send('maskFile') }, icon('files'), 'Check a CSV file or database'))];
    }
    return [heads(), ...steps.map(step), how()];
  }
  const how = () => el('div.maskhow', null, el('h3', null, 'How the real values come back'),
    el('p', null, 'The model only ever has the placeholder. When it writes one in an answer, or uses it with a tool, swax looks it up in a list on this computer and puts the real value in its place. The list is only in memory and is gone when swax closes.'),
    el('p', null, 'Look for anything on the right that should not be there. An unusual name that nothing introduces, and text in pictures, are not found. ', el('button.linkish', { onclick: () => send('maskWords') }, 'Add names and words to hide')));

  // ---------------------------------------------------------------- a file ---

  function sheet(t, side, name) {
    return el('div.sheet', { tabIndex: 0, role: 'region', 'aria-label': name }, el('table', null, el('thead', null, el('tr', null, t.head.map((c) => el('th', null, text(c, side))))),
      el('tbody', null, t.rows.map((r) => el('tr', null, r.map((c) => el('td', { dir: 'auto' }, text(c, side))))))));
  }
  function table(t) {
    const a = sheet(t, 0, HERE), b = sheet(t, 1, THERE);
    let from = null;
    for (const [x, y] of [[a, b], [b, a]]) x.addEventListener('scroll', () => { if (from === y) { from = null; return; } if (y.scrollLeft !== x.scrollLeft || y.scrollTop !== x.scrollTop) { from = x; y.scrollLeft = x.scrollLeft; y.scrollTop = x.scrollTop; } });
    return el('section.maskstep.table', null, el('h4', null, t.name && el('b', null, t.name), el('span', null, t.rows.length < t.total ? `First ${t.rows.length} of ${t.total.toLocaleString()} rows` : `${t.total} ${t.total === 1 ? 'row' : 'rows'}`)), el('div.pair.sheets', null, a, b));
  }
  function drawFile() {
    if (!file) return [];
    if (file.error) return [el('p.none', null, `${file.name}: ${file.error}`)];
    const kinds = L.maskKinds(file.kinds), on = state.mask && state.mask.on;
    return [el('div.netintro', null, el('h1', null, file.name), el('p', null, file.hidden ? `${on ? 'Hidden from the model' : 'With masking on, hidden from the model would be'}: ${kinds}${file.whole ? '' : ' or more; only the first part of this big file was read'}.` : 'swax found nothing personal in this file.')),
      heads(), ...(file.tables ? file.tables.map(table) : [el('section.maskstep.send', null, el('div.pair', null, el('div.half', { dir: 'auto' }, text(file.text, 0)), el('div.way', { 'aria-hidden': 'true' }, icon('right')), el('div.half.model', { dir: 'auto' }, text(file.text, 1))))]),
      el('p.dim', null, 'The model gets only the parts that swax reads for your question, always with the same placeholders.'), how()];
  }

  // ------------------------------------------------------------ the values ---

  function drawValues() {
    const all = view ? view.values : [];
    if (!all.length) return [el('p.none', null, 'No values were hidden in this chat yet.')];
    return [el('div.sheet.values', null, el('table', null, el('thead', null, el('tr', null, el('th', null, 'Kind'), el('th', null, HERE), el('th', null, THERE))),
      el('tbody', null, all.map((v) => el('tr', null, el('td', null, L.maskKind(v.kind, 1)), el('td', { dir: 'auto' }, text([[v.real, v.token, v.kind]], 0)), el('td', null, text([[v.real, v.token, v.kind]], 1))))))), how()];
  }

  function draw() {
    if (!open) return;
    const m = state.mask || {}, n = view ? view.values.length : 0;
    toggle.textContent = m.on ? 'Turn off' : 'Turn on'; toggle.title = m.on ? 'Masking is on' : 'Masking is off';
    tabs.replaceChildren(...[['chat', 'This chat'], ['values', `Hidden values${n ? ` (${n})` : ''}`], ...(file ? [['file', file.name]] : [])].map(([id, name]) =>
      el('button', { role: 'tab', 'aria-selected': tab === id, onclick: () => { tab = id; draw(); body.scrollTop = 0; } }, name)));
    const low = body.scrollTop + body.clientHeight > body.scrollHeight - 40 && body.scrollTop > 0, at = body.scrollTop;
    body.replaceChildren(...(tab === 'file' && file ? drawFile() : tab === 'values' ? drawValues() : drawChat()).filter(Boolean));
    body.scrollTop = low ? body.scrollHeight : at;
  }

  window.addEventListener('message', ({ data: m }) => {
    if (m.t === 'state') {
      state = m.state;
      const c = state.chat || {}, k = state.mask || {}, now = [c.id, c.busy, k.on, k.count, k.view].join();
      if (now !== stamp) { if (stamp.split(',')[0] !== String(c.id)) { view = null; if (tab === 'file') tab = 'chat'; } stamp = now; if (open) { ask(); draw(); } }
    } else if (m.t === 'maskView') { view = m.view; draw(); } else if (m.t === 'maskFile') { file = m.file; if (m.show) show('file'); else draw(); }
  });
  window.SwaxUI.masking = (where) => (open && !where ? close() : show(where));
})();
