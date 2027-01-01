// The Authorized Apps page: pre-authorize desktop apps, web domains, and MCP connectors by role
// with per-app read / write / send-delete policies and a live policy inspector.
(function () {
  'use strict';
  const { el, icon, iconButton, send, copyButton } = window.SwaxUI;

  const POPULAR_WEB = [
    ['mail', 'Gmail', 'mail.google.com'],
    ['mail', 'Outlook Web', 'outlook.office.com'],
    ['spreadsheet', 'Google Sheets', 'sheets.google.com'],
    ['docs', 'Google Docs', 'docs.google.com'],
    ['calendar', 'Google Calendar', 'calendar.google.com'],
    ['chat', 'Slack Web', 'app.slack.com'],
    ['chat', 'Teams Web', 'teams.microsoft.com'],
    ['chat', 'WhatsApp Web', 'web.whatsapp.com'],
    ['notes', 'Notion', 'www.notion.so'],
    ['design', 'Figma', 'www.figma.com'],
  ];

  const CHECK_SAMPLES = ['olk.exe', 'excel.exe', 'https://mail.google.com', 'https://unlisted.example.com', 'cmd.exe', '1password.exe'];

  let state = {}, data = null, installed = null, suggestions = null, totalScanned = 0, scanning = false, suggesting = false, checkResult = null, open = false;
  let tab = 'list', addKind = 'desktop', scanQuery = '', notice = null, confirmRemove = '', busy = false, onboarding = false;
  let pickedKeys = new Set();
  let draft = { role: 'mail', customRole: '', target: '', label: '', read: 'allow', write: 'allow', risky: 'ask', exact: false };
  let checkInputVal = '';

  const title = el('h2', null, 'Authorized Apps');
  const modePill = el('button.btn.small.appsmode', {
    onclick: () => {
      const next = data && data.strict ? 'balanced' : 'strict';
      req({ do: 'mode', mode: next });
    },
  });
  const compPill = el('button.btn.small', { onclick: () => send('computer') });
  const tabs = el('div.tabs', { role: 'tablist' });
  const banner = el('div.appsbanner', { hidden: true });
  const body = el('div.netbody.appsbody', { tabIndex: -1 });

  const page = el('section.net.appspage', { hidden: true, 'aria-label': 'Authorized Apps' },
    el('header', null,
      iconButton('left', 'Back to the chat', () => close()),
      title,
      modePill,
      compPill,
      iconButton('x', 'Close (Esc)', () => close())),
    tabs,
    banner,
    body);

  document.getElementById('app').append(page);
  page.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } });

  function req(params) {
    busy = true;
    if (params.do === 'scan') scanning = true;
    if (params.do === 'suggest') suggesting = true;
    draw();
    send('apps', { params });
  }

  function show(where, opts = {}) {
    open = true;
    page.hidden = false;
    notice = null;
    confirmRemove = '';
    onboarding = Boolean(opts && opts.onboarding);
    if (where) tab = where;
    else if (data && data.needs_onboarding) tab = 'discover';
    req({ do: 'state' });
    if (tab === 'discover') {
      pickedKeys.clear();
      req({ do: 'suggest' });
    } else if (tab === 'add' && addKind === 'desktop' && installed === null) {
      req({ do: 'scan' });
    }
    draw();
    (tabs.querySelector('[aria-selected=true]') || body).focus();
  }

  function close() {
    if (onboarding || (data && data.needs_onboarding)) {
      onboarding = false;
      send('apps', { params: { do: 'dismiss_onboarding' } });
    }
    open = false;
    page.hidden = true;
    confirmRemove = '';
    window.SwaxUI.focus();
  }

  function showNotice(text, bad = false) {
    notice = { text, bad };
    drawBanner();
  }

  function drawBanner() {
    if (!notice) { banner.hidden = true; banner.replaceChildren(); return; }
    banner.hidden = false;
    banner.className = 'appsbanner' + (notice.bad ? ' bad' : '');
    banner.replaceChildren(
      icon(notice.bad ? 'shield' : 'check'),
      el('span', null, notice.text),
      iconButton('x', 'Dismiss', () => { notice = null; drawBanner(); })
    );
  }

  function seg(label, current, options, onPick, tip) {
    return el('div.polrow', null,
      el('span.pollbl', { title: tip || '' }, label),
      el('div.seg', null, options.map(([val, text]) =>
        el('button', {
          className: current === val ? `p-${val}` : '',
          'aria-pressed': String(current === val),
          disabled: busy,
          onclick: () => onPick(val),
        }, text))));
  }

  // ------------------------------------------------------------------ Tab 1: Authorized list ---

  function quickStart(role) {
    draft = {
      role,
      customRole: '',
      target: '',
      label: '',
      read: 'allow',
      write: role === 'chat' || role === 'calendar' || role === 'finance' ? 'ask' : 'allow',
      risky: role === 'finance' ? 'block' : 'ask',
      exact: false,
    };
    tab = 'add';
    addKind = 'desktop';
    if (installed === null && !scanning) req({ do: 'scan' });
    draw();
  }

  function drawCard(app) {
    const p = app.policy || { read: 'ask', write: 'ask', risky: 'ask' };
    const isConfirm = confirmRemove === app.role;
    const setPol = (patch) => req({ do: 'update', role: app.role, ...patch });
    const kindLabel = { desktop: 'Desktop', web: 'Web', mcp: 'MCP' }[app.kind] || app.kind;
    return el('article.appcard' + (app.enabled ? '' : '.paused'), null,
      el('div.apphead', null,
        el('span.approle', null, app.role),
        el('strong.appname', null, app.label),
        el('span.appkind.' + app.kind, null, kindLabel),
        !app.enabled && el('span.apppaused', null, 'Paused'),
        el('span.grow'),
        el('button.btn.small', {
          disabled: busy,
          title: app.enabled ? 'Pause without removing' : 'Re-enable this authorization',
          onclick: () => req({ do: 'update', role: app.role, enabled: !app.enabled }),
        }, app.enabled ? 'Pause' : 'Resume'),
        isConfirm
          ? el('button.btn.small.danger', { disabled: busy, onclick: () => { confirmRemove = ''; req({ do: 'remove', role: app.role }); } }, 'Confirm remove')
          : iconButton('delete', `Remove ${app.role}`, () => { confirmRemove = app.role; draw(); })),
      el('div.apptarget', null,
        el('code.mono', null, app.kind === 'web' ? `https://${app.target}` : app.target),
        app.aliases && app.aliases.length > 0 && el('span.dim', { title: `Also matches: ${app.aliases.join(', ')}` }, ` (+${app.aliases.length} variant${app.aliases.length === 1 ? '' : 's'})`)),
      el('div.apppresets', null,
        el('span.dim', null, 'Presets:'),
        el('button.linkish', { disabled: busy, onclick: () => setPol({ read: 'allow', write: 'allow', risky: 'ask' }) }, 'Standard'),
        el('button.linkish', { disabled: busy, onclick: () => setPol({ read: 'allow', write: 'allow', risky: 'block' }) }, 'Draft-only (no send)'),
        el('button.linkish', { disabled: busy, onclick: () => setPol({ read: 'allow', write: 'block', risky: 'block' }) }, 'Read-only')),
      el('div.apppols', null,
        seg('Read / Look', p.read, [['allow', 'Allow'], ['ask', 'Ask'], ['block', 'Block']], (v) => setPol({ read: v }), 'Looking at and scrolling the window'),
        seg('Write / Edit', p.write, [['allow', 'Allow'], ['ask', 'Ask'], ['block', 'Block']], (v) => setPol({ write: v }), 'Clicking, typing, and editing inside the app'),
        seg('Send / Delete', p.risky, [['ask', 'Ask'], ['block', 'Block']], (v) => setPol({ risky: v }), 'Sending, deleting, paying, and signing in can never auto-send silently')));
  }

  function drawList() {
    const apps = (data && data.apps) || [];
    const strict = Boolean(data && data.strict);
    const out = [
      el('div.appsmodebox' + (strict ? '.strict' : ''), null,
        icon('shield'),
        el('div', null,
          el('strong', null, strict ? 'Strict Allowlist active' : 'Balanced Mode active'),
          el('p.dim', null, strict
            ? 'swax only sees and uses the authorized apps below. Every other open window on your desktop is hidden from the model.'
            : 'swax prefers your authorized apps for each role and never guesses, while still allowing you to approve other apps per chat.'))),
    ];
    if (data && data.load_error) {
      out.push(el('div.appsbanner.bad', null, icon('shield'), el('span', null, `${data.load_error}${data.failed_closed === false ? '' : ' — failed closed in strict mode.'}`)));
    }
    if (!apps.length) {
      out.push(
        el('div.netintro', null,
          el('h1', null, 'Pre-authorize the apps swax may use'),
          el('p', null, 'Bind each role (Mail, Spreadsheets, Documents, Chat, or any custom app) up front so swax goes straight to the right app with your exact read/write/send rules.')),
        el('div.quickgrid', null,
          ...[['mail', 'Mail', 'Outlook, Apple Mail, Thunderbird, Gmail'],
              ['spreadsheet', 'Spreadsheets', 'Excel, LibreOffice Calc, Google Sheets'],
              ['docs', 'Documents', 'Word, LibreOffice Writer, Google Docs'],
              ['chat', 'Messaging', 'Teams, Slack, WhatsApp, Discord']].map(([r, t, d]) =>
            el('button.door', { onclick: () => quickStart(r) },
              icon('plus'),
              el('div.t', null, el('div', null, `Authorize ${t}`), el('small', null, d)),
              icon('right', 'i chev')))),
        el('div.acts', { style: 'margin-top:10px' },
          el('button.btn.main', { onclick: () => { tab = 'discover'; pickedKeys.clear(); req({ do: 'suggest' }); draw(); } }, icon('shield'), 'Auto-detect my apps'),
          el('button.btn', { onclick: () => { tab = 'add'; addKind = 'desktop'; if (installed === null) req({ do: 'scan' }); draw(); } }, icon('search'), 'Browse all installed'),
          el('button.btn', { onclick: () => { tab = 'add'; addKind = 'web'; draw(); } }, 'Authorize a web app')));
      return out;
    }
    out.push(...apps.map(drawCard));
    out.push(el('div.acts', { style: 'margin-top:12px' },
      el('button.btn.main', { onclick: () => { tab = 'discover'; pickedKeys.clear(); req({ do: 'suggest' }); draw(); } }, icon('shield'), 'Auto-detect apps'),
      el('button.btn', { onclick: () => { tab = 'add'; draw(); } }, icon('plus'), 'Add manually'),
      el('button.btn', { onclick: () => { tab = 'inspect'; draw(); } }, icon('search'), 'Test policy')));
    return out;
  }

  // ------------------------------------------------------------------ Tab 0: Smart Discovery ---

  const sugKey = (it) => `${it.kind}:${it.role}:${it.target}`;

  function drawDiscover() {
    const items = suggestions || [];
    const available = items.filter((it) => !it.already_authorized);
    const selectedItems = available.filter((it) => pickedKeys.has(sugKey(it)));

    const out = [
      el('div.appsmodebox.strict', null,
        icon('shield'),
        el('div', null,
          el('strong', null, onboarding ? 'Welcome to swax — pick the apps swax may connect to' : 'Recommended apps detected on this computer'),
          el('p.dim', null, 'Detected locally on this computer — nothing is uploaded. Nothing is selected until you choose it, and everything else stays hidden in Strict mode.'))),
    ];

    if (suggesting && !suggestions) {
      out.push(el('p.none', null, 'Checking your OS default handlers, running windows, installed work apps, and MCP connectors…'));
      return out;
    }

    if (!items.length) {
      out.push(
        el('div.netintro', null,
          el('h1', null, 'No desktop work apps auto-detected'),
          el('p', null, 'You can still authorize any desktop app, web app domain (like Gmail or Google Sheets), or MCP server manually.')),
        el('div.acts', null,
          el('button.btn.main', { onclick: () => { tab = 'add'; addKind = 'web'; draw(); } }, 'Authorize a web app'),
          el('button.btn', { onclick: () => { tab = 'add'; addKind = 'desktop'; draw(); } }, 'Add app manually'),
          onboarding && el('button.btn', { onclick: () => close() }, 'Skip for now')));
      return out;
    }

    out.push(
      el('div.discoverbar', null,
        el('span.dim', null, `${items.length} curated from ${totalScanned} scanned apps`),
        el('span.grow'),
        el('button.btn.small', {
          disabled: busy || !available.length,
          title: 'Check the top OS defaults and running work apps',
          onclick: () => {
            pickedKeys.clear();
            const rec = available.filter((it) => it.recommended);
            for (const it of (rec.length ? rec : available.slice(0, 3))) pickedKeys.add(sugKey(it));
            draw();
          },
        }, 'Select Recommended'),
        pickedKeys.size > 0 && el('button.btn.small', { disabled: busy, onclick: () => { pickedKeys.clear(); draw(); } }, 'Clear'),
        el('button.btn.small', { disabled: suggesting, onclick: () => { pickedKeys.clear(); req({ do: 'suggest' }); } }, suggesting ? 'Scanning…' : 'Rescan')));

    for (const it of items) {
      const k = sugKey(it);
      const checked = pickedKeys.has(k);
      const pol = it.default_policy || { read: 'allow', write: 'allow', risky: 'ask' };
      const kindLabel = { desktop: 'Desktop', web: 'Web', mcp: 'MCP' }[it.kind] || it.kind;
      const togglePick = () => {
        if (it.already_authorized || busy) return;
        if (pickedKeys.has(k)) pickedKeys.delete(k); else pickedKeys.add(k);
        draw();
      };
      out.push(
        el('div.sugcard' + (checked ? '.picked' : '') + (it.already_authorized ? '.done' : ''), {
          role: 'checkbox',
          tabIndex: it.already_authorized ? -1 : 0,
          'aria-checked': String(it.already_authorized || checked),
          onclick: togglePick,
          onkeydown: (e) => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); togglePick(); } },
        },
          el('span.sugchk', { 'aria-hidden': 'true' }, (it.already_authorized || checked) ? icon('check') : ''),
          el('div.sugmain', null,
            el('div.apphead', null,
              el('span.approle', null, it.role),
              el('strong.appname', null, it.label),
              el('span.appkind.' + it.kind, null, kindLabel),
              it.is_default && el('span.vbadge.good', null, 'System default'),
              it.is_running && el('span.vbadge.warn', null, 'Running now'),
              it.already_authorized && el('span.scanbadge', null, 'Authorized')),
            el('small.dim', null, `${it.reason}  ·  ${it.kind === 'web' ? `https://${it.target}` : it.target}`),
            el('small.dim', null, `Default policy: Read ${pol.read} · Write ${pol.write} · Send/Delete ${pol.risky}`))));
    }

    out.push(
      el('div.acts', { style: 'margin-top:12px' },
        el('button.btn.main', {
          disabled: busy || !selectedItems.length,
          onclick: () => {
            const batch = selectedItems.map((it) => ({
              role: it.role,
              kind: it.kind,
              target: it.target,
              label: it.label,
              exact: true,
              read: (it.default_policy || {}).read,
              write: (it.default_policy || {}).write,
              risky: (it.default_policy || {}).risky,
            }));
            req({ do: 'add_batch', items: batch });
          },
        }, icon('check'), selectedItems.length ? `Authorize Selected (${selectedItems.length})` : 'Select apps above to authorize'),
        el('button.btn', { onclick: () => { tab = 'add'; draw(); } }, 'Add other app / Web / MCP'),
        onboarding && el('button.btn', { onclick: () => close() }, 'Skip for now')));

    return out;
  }

  // ------------------------------------------------------------------ Tab 2: Add App ---

  function activeRole() {
    return draft.role === '__custom__' ? draft.customRole.trim().toLowerCase() : draft.role;
  }

  function submitAdd() {
    const role = activeRole();
    const target = draft.target.trim();
    if (!role) { showNotice('Enter a role name (e.g. mail, spreadsheet, crm).', true); return; }
    if (!target) { showNotice('Choose or enter an app, web domain, or MCP server.', true); return; }
    req({
      do: 'add',
      role,
      kind: addKind,
      target,
      label: draft.label.trim() || target,
      read: draft.read,
      write: draft.write,
      risky: draft.risky,
      exact: draft.exact,
    });
  }

  function drawAdd() {
    const roles = (data && data.roles) || [];
    const roleSelect = el('select.appsselect', {
      'aria-label': 'Role',
      onchange: (e) => {
        draft.role = e.target.value;
        const meta = roles.find((r) => r.id === draft.role);
        if (meta && meta.default_policy) {
          draft.read = meta.default_policy.read;
          draft.write = meta.default_policy.write;
          draft.risky = meta.default_policy.risky;
        }
        draw();
      },
    },
      ...roles.map((r) => el('option', { value: r.id, selected: draft.role === r.id }, `${r.title} (${r.id})`)),
      el('option', { value: '__custom__', selected: draft.role === '__custom__' }, 'Custom role…'));

    const kindBar = el('div.seg', null,
      [['desktop', 'Desktop App'], ['web', 'Web App (Domain)'], ['mcp', 'MCP Connector']].map(([k, lbl]) =>
        el('button', {
          'aria-pressed': String(addKind === k),
          onclick: () => {
            addKind = k;
            draft.target = '';
            draft.label = '';
            draft.exact = false;
            if (k === 'desktop' && installed === null && !scanning) req({ do: 'scan' });
            draw();
          },
        }, lbl)));

    const sections = [
      el('div.netform', null,
        el('div.appsrow', null, el('span.dim', null, 'Type'), kindBar)),
    ];

    if (addKind === 'desktop') {
      const searchBox = el('div.search', null,
        icon('search'),
        el('input', {
          type: 'text',
          value: scanQuery,
          placeholder: 'Filter installed apps (e.g. Outlook, Excel, Word, Slack)…',
          oninput: (e) => { scanQuery = e.target.value; const l = page.querySelector('.appscanlist'); if (l) l.scrollTop = 0; draw(); },
        }),
        el('button.btn.small', { disabled: scanning, onclick: () => req({ do: 'scan' }) }, scanning ? 'Scanning…' : 'Rescan'));

      const q = scanQuery.trim().toLowerCase();
      const list = (installed || []).filter((it) => !q || it.name.toLowerCase().includes(q) || it.target.toLowerCase().includes(q) || it.suggested_role.includes(q));
      const picker = el('div.appscanlist', null,
        scanning && !installed
          ? el('p.none', null, 'Scanning installed apps on this computer…')
          : list.length
            ? list.slice(0, 60).map((it) =>
                el('button.scanrow' + (draft.target === it.target && draft.label === it.name ? '.selected' : ''), {
                  onclick: () => {
                    const isPreset = roles.some((r) => r.id === it.suggested_role);
                    draft.role = isPreset ? it.suggested_role : '__custom__';
                    draft.customRole = isPreset ? '' : it.suggested_role;
                    draft.target = it.resolved ? it.target : it.name;
                    draft.label = it.name;
                    draft.exact = it.resolved;
                    const meta = roles.find((r) => r.id === draft.role);
                    if (meta && meta.default_policy) {
                      draft.read = meta.default_policy.read;
                      draft.write = meta.default_policy.write;
                      draft.risky = meta.default_policy.risky;
                    }
                    draw();
                  },
                },
                  el('div.t', null,
                    el('div', null, el('strong', null, it.name), it.authorized_roles.length > 0 && el('span.scanbadge', null, `Authorized: ${it.authorized_roles.join(', ')}`)),
                    el('small.mono', null, `${it.target}  ·  suggested: ${it.suggested_role}${it.every_step ? '  ·  confirms every step' : ''}`))))
            : el('p.none', null, data && !data.computer_supported
                ? 'Desktop scanning is unavailable here. Enter an app executable or bundle ID below.'
                : 'No matching installed apps found. You can enter any app name or executable below.'));

      sections.push(searchBox, picker);
    } else if (addKind === 'web') {
      sections.push(
        el('div.webchips', null,
          el('small.dim', null, 'Popular web apps (click to pre-fill):'),
          el('div.chips', null, POPULAR_WEB.map(([r, lbl, dom]) =>
            el('button.chip.clickable', {
              onclick: () => {
                draft.role = r;
                draft.customRole = '';
                draft.target = dom;
                draft.label = lbl;
                draft.exact = false;
                draw();
              },
            }, el('span', null, `${lbl} (${dom})`))))));
    } else {
      const servers = (data && data.mcp_servers) || [];
      sections.push(
        el('div.webchips', null,
          el('small.dim', null, servers.length ? 'Configured MCP servers (click to bind to a role):' : 'No MCP servers configured yet. Add one with /mcp add or type its name below:'),
          servers.length > 0 && el('div.chips', null, servers.map((s) =>
            el('button.chip.clickable', {
              onclick: () => { draft.target = s.name; draft.label = s.name; draw(); },
            }, el('span', null, `${s.name} (${s.tools} tools)`))))));
    }

    const targetPlaceholder = addKind === 'web'
      ? 'e.g. mail.google.com or *.office.com'
      : addKind === 'mcp'
        ? 'e.g. gmail-mcp'
        : 'e.g. Outlook, excel.exe, com.microsoft.excel, thunderbird';

    sections.push(
      el('div.netform.appsform', null,
        el('div.field', null,
          el('span', null, 'Role'),
          roleSelect),
        draft.role === '__custom__' && el('div.field', null,
          el('span', null, 'Custom role name'),
          el('input', {
            type: 'text',
            value: draft.customRole,
            placeholder: 'e.g. crm, accounting, spotify, jira',
            oninput: (e) => { draft.customRole = e.target.value; },
          })),
        el('div.field', null,
          el('span', null, addKind === 'web' ? 'Authorized Domain or URL' : addKind === 'mcp' ? 'MCP Server Name' : 'App Name or Executable / Bundle ID'),
          el('input', {
            type: 'text',
            value: draft.target,
            placeholder: targetPlaceholder,
            oninput: (e) => { draft.target = e.target.value; draft.exact = false; },
          })),
        el('div.field', null,
          el('span', null, 'Display Label (optional)'),
          el('input', {
            type: 'text',
            value: draft.label,
            placeholder: 'e.g. Work Outlook, Finance Excel',
            oninput: (e) => { draft.label = e.target.value; },
          })),
        el('div.apppols', null,
          seg('Read / Look', draft.read, [['allow', 'Allow'], ['ask', 'Ask'], ['block', 'Block']], (v) => { draft.read = v; draw(); }),
          seg('Write / Edit', draft.write, [['allow', 'Allow'], ['ask', 'Ask'], ['block', 'Block']], (v) => { draft.write = v; draw(); }),
          seg('Send / Delete', draft.risky, [['ask', 'Ask'], ['block', 'Block']], (v) => { draft.risky = v; draw(); })),
        el('div.acts', null,
          el('button.btn.main', { disabled: busy, onclick: submitAdd }, icon('check'), 'Authorize App'),
          el('button.btn', { onclick: () => { tab = 'list'; draw(); } }, 'Cancel'))));

    return sections;
  }

  // ------------------------------------------------------------------ Tab 3: Policy Inspector ---

  function badgeOf(v) {
    const cls = v === 'allow' ? 'good' : (v === 'deny' || v === 'block') ? 'bad' : 'warn';
    return el(`span.vbadge.${cls}`, null, String(v || 'ask').toUpperCase());
  }

  function drawInspect() {
    const runCheck = () => {
      if (!checkInputVal.trim()) return;
      req({ do: 'check', target: checkInputVal.trim() });
    };
    const promptPreview = (data && data.prompt_preview) || '(No custom manifest injected — Balanced mode with 0 authorized apps.)';
    const out = [
      el('div.netform', null,
        el('h4', null, 'Test an App, Executable, or URL'),
        el('p.dim', null, 'Simulate what swax will allow, ask, or block before running a task.'),
        el('div.search', null,
          icon('search'),
          el('input', {
            type: 'text',
            value: checkInputVal,
            placeholder: 'e.g. olk.exe, excel.exe, cmd.exe, https://mail.google.com',
            oninput: (e) => { checkInputVal = e.target.value; },
            onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); runCheck(); } },
          }),
          el('button.btn.small.main', { disabled: busy, onclick: runCheck }, 'Check')),
        el('div.chips', null, CHECK_SAMPLES.map((sample) =>
          el('button.chip.clickable', { onclick: () => { checkInputVal = sample; runCheck(); } }, el('span.mono', null, sample))))),
    ];

    if (checkResult) {
      out.push(
        el('div.appcard' + (checkResult.off_limits ? '.dangerbox' : ''), null,
          el('div.apphead', null,
            el('strong.mono', null, checkResult.target),
            el('span.appkind.' + (checkResult.kind || 'desktop'), null, checkResult.kind || 'desktop'),
            checkResult.off_limits && el('span.vbadge.bad', null, 'OFF-LIMITS')),
          el('div.checkgrid', null,
            ...[['Read / Look', checkResult.read], ['Write / Click', checkResult.write], ['Send / Delete', checkResult.risky]].map(([lbl, r]) =>
              el('div.checkrow', null, el('span.pollbl', null, lbl), badgeOf(r && r.verdict), el('span.dim', null, (r && r.reason) || ''))))));
    }

    out.push(
      el('div.appcard', null,
        el('div.apphead', null, el('strong', null, 'Exact Model Prompt Manifest'), el('span.grow'), copyButton(() => promptPreview)),
        el('pre.out', null, promptPreview)),
      el('div.appcard', null,
        el('div.apphead', null, icon('shield'), el('strong', null, 'Immutable Safety Boundaries')),
        el('p.dim', { style: 'margin:6px 0 0' },
          'Terminals, code editors, password managers, OS security/UAC dialogs, remote desktop apps, and swax itself are permanently off-limits and can never be authorized. Sending, deleting, paying, and signing in can never be silently auto-approved. Rules live only in ~/.swax/apps.json (never inside project folders).')));

    return out;
  }

  // ------------------------------------------------------------------ main render ---

  /** Draws `make` again without taking the keyboard, the cursor or the place in a list away from the user. */
  function keeping(make) {
    const FIELDS = 'input, select, button, .sugcard';
    const all = () => [...page.querySelectorAll(FIELDS)];
    const nameOf = (n) => [n.tagName, n.placeholder || n.title || (n.getAttribute && n.getAttribute('aria-label')) || n.textContent].join('|');
    const was = document.activeElement, before = was && was !== page ? all() : [], at = before.indexOf(was);
    const name = at < 0 ? '' : nameOf(was), nth = at < 0 ? 0 : before.slice(0, at).filter((n) => nameOf(n) === name).length;
    const typing = at >= 0 && was.tagName === 'INPUT', from = typing ? was.selectionStart : 0, to = typing ? was.selectionEnd : 0;
    const list = page.querySelector('.appscanlist'), down = list ? list.scrollTop : 0, top = body.scrollTop;
    make();
    const again = page.querySelector('.appscanlist');
    if (again && down) again.scrollTop = down;
    if (body.scrollTop !== top) body.scrollTop = top;
    if (at < 0) return;
    const next = all().filter((n) => nameOf(n) === name)[nth];
    if (!next || next === document.activeElement) return;
    next.focus({ preventScroll: true });
    if (typing && next.setSelectionRange) next.setSelectionRange(from, to);
  }

  function draw() { if (open) keeping(drawNow); }

  function drawNow() {
    const strict = Boolean(data && data.strict);
    const compOn = Boolean((state.computer && state.computer.on) || (data && data.computer_on));
    const count = (data && data.apps) ? data.apps.length : 0;

    modePill.textContent = strict ? 'Mode: Strict' : 'Mode: Balanced';
    modePill.className = 'btn small appsmode' + (strict ? ' strict' : '');
    modePill.title = strict
      ? 'Strict allowlist: only authorized apps are visible and usable\nClick to switch to Balanced mode'
      : 'Balanced mode: prefers authorized apps, asks for unlisted apps\nClick to switch to Strict allowlist';

    compPill.textContent = compOn ? 'Computer: On' : 'Computer: Off';
    compPill.title = compOn ? 'Click to turn Computer off' : 'Click to turn Computer on';
    compPill.hidden = state.computer && !state.computer.able;

    tabs.replaceChildren(...[
      ['list', `Authorized (${count})`],
      ['discover', 'Recommended'],
      ['add', 'Add App'],
      ['inspect', 'Policy Inspector'],
    ].map(([id, lbl]) => el('button', {
      role: 'tab',
      'aria-selected': String(tab === id),
      onclick: () => {
        tab = id;
        confirmRemove = '';
        if (id === 'discover' && suggestions === null && !suggesting) req({ do: 'suggest' });
        if (id === 'add' && addKind === 'desktop' && installed === null && !scanning) req({ do: 'scan' });
        draw();
        body.scrollTop = 0;
      },
    }, lbl)));

    drawBanner();
    body.replaceChildren(...(tab === 'discover' ? drawDiscover() : tab === 'add' ? drawAdd() : tab === 'inspect' ? drawInspect() : drawList()).filter(Boolean));
  }

  window.addEventListener('message', ({ data: m }) => {
    if (m.t === 'state') {
      const before = JSON.stringify(state.computer);
      state = m.state;
      if (open && JSON.stringify(state.computer) !== before) draw();      // swax tells its state often while it works
    } else if (m.t === 'apps') {
      busy = false;
      if (m.req === 'scan') scanning = false;
      if (m.req === 'suggest') suggesting = false;
      if (m.error) {
        showNotice(m.error, true);
        draw();
        return;
      }
      if (m.data) {
        data = m.data;
        if (Array.isArray(m.data.installed)) installed = m.data.installed;
        if (Array.isArray(m.data.suggestions)) {
          suggestions = m.data.suggestions;
          totalScanned = Number(m.data.total_scanned || 0);
        }
        if (m.data.check) checkResult = m.data.check;
        if (m.req === 'add_batch' && m.data.batch) {
          onboarding = false;
          pickedKeys.clear();
          suggestions = null;
          const n = (m.data.batch.added || []).length;
          const errs = (m.data.batch.errors || []).length;
          tab = 'list';
          showNotice(
            n
              ? `Authorized ${n} app${n === 1 ? '' : 's'} (${data.strict ? 'Strict allowlist active' : 'Balanced'}).${errs ? ` ${errs} skipped.` : ''}`
              : (errs ? `Could not authorize ${errs} item(s).` : 'No apps selected.'),
            !n && errs > 0
          );
        } else if (m.req === 'add' && m.data.saved) {
          onboarding = false;
          suggestions = null;
          tab = 'list';
          draft = { role: 'mail', customRole: '', target: '', label: '', read: 'allow', write: 'allow', risky: 'ask', exact: false };
          showNotice(`Authorized ${m.data.saved.role} -> ${m.data.saved.label} (${data.strict ? 'Strict allowlist active' : 'Balanced'}).`);
        } else if (m.req === 'remove' && m.data.removed) {
          suggestions = null;
          showNotice(`Removed ${m.data.removed.role} (${m.data.removed.label}).`);
        } else if (m.req === 'mode') {
          showNotice(data.strict ? 'Strict allowlist enabled: unauthorized desktop windows are now hidden.' : 'Balanced mode enabled: authorized apps are preferred.');
        }
      }
      draw();
    }
  });

  window.SwaxUI.apps = (where, opts) => (open && !where ? close() : show(where, opts));
})();
