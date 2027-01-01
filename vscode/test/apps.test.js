'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const Module = require('node:module');
const load = Module._load;
Module._load = function (name, ...rest) {
  return name === 'vscode' ? { commands: { executeCommand: async () => {} } } : load.call(this, name, ...rest);
};
const { Commands, route } = require('../src/commands.js');
const { Session } = require('../src/session.js');
const lib = require('../media/lib.js');

test('/apps routes bare command to the VS Code Authorized Apps panel and subcommands to swax CLI', () => {
  assert.deepEqual(route('/apps'), { do: 'show', what: 'apps' });
  assert.deepEqual(route('/app'), { do: 'show', what: 'apps' });
  assert.deepEqual(route('/APPS'), { do: 'show', what: 'apps' });
  assert.deepEqual(route('/apps wizard'), { do: 'show', what: 'apps', tab: 'discover' });
  assert.deepEqual(route('/apps   discover'), { do: 'show', what: 'apps', tab: 'discover' });
  assert.deepEqual(route('/app wizard'), { do: 'show', what: 'apps', tab: 'discover' });
  // Extra args on wizard/discover fall through to swax CLI so it prints the proper usage warning
  assert.deepEqual(route('/apps wizard extra'), { do: 'swax' });
  assert.deepEqual(route('/apps suggest'), { do: 'swax' });
  assert.deepEqual(route('/apps add mail Outlook'), { do: 'swax' });
  assert.deepEqual(route('/apps policy mail risky block'), { do: 'swax' });
  assert.deepEqual(route('/apps check mail.google.com'), { do: 'swax' });
  assert.deepEqual(route('/apps --describe'), { do: 'swax' });
  assert.deepEqual(route('/apps --help'), { do: 'swax' });
  assert.deepEqual(route('/apps -h'), { do: 'swax' });
});

test('/apps is grouped under Safety and permissions in the VS Code command menu', () => {
  const groups = lib.commandGroups([], [
    { name: '/apps', summary: 'Authorized apps by role', kind: 'command' },
    { name: '/computer', summary: 'Let swax use your apps', kind: 'command' },
  ]);
  const safety = groups.find((g) => g.group === 'Safety and permissions' || g.title === 'Safety and permissions');
  assert.ok(safety, 'Safety and permissions group exists');
  const items = safety.items || groups.filter((g) => g.group === 'Safety and permissions');
  assert.ok(items.some((c) => c.name === '/apps'), '/apps is inside Safety and permissions');
});

test('/apps subcommand triggers refreshApps on the extension host after execution', async () => {
  const s = new Session('/w', () => {});
  s.id = 's1';
  s.usage = {};
  s.setup = () => {};
  let refreshed = 0;
  const host = {
    active: s,
    post() {},
    refresh() {},
    refreshApps() { refreshed += 1; },
    client: { async request() { return { used: 0, size: 1000 }; } },
  };
  const cmds = new Commands(host);
  await cmds.run('/apps mode strict', 80);
  assert.equal(refreshed, 1);
});

// ------------------------------------------------------------ apps.js DOM & XSS interactive tests ---

function mountAppsUI() {
  const sent = [];
  const listeners = [];
  class FakeEl {
    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.attrs = {};
      this.listeners = {};
      this.className = '';
      this.hidden = false;
      this.disabled = false;
      this.value = '';
      this.scrollTop = 0;
      this._text = '';
    }
    set textContent(v) { this._text = String(v == null ? '' : v); this.children = []; }
    get textContent() { return this._text + this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join(''); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k]; }
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
    dispatch(type, ev = {}) { for (const fn of (this.listeners[type] || [])) fn({ stopPropagation() {}, preventDefault() {}, ...ev }); }
    append(...kids) { for (const k of kids) if (k !== null && k !== undefined && k !== false) this.children.push(k); }
    replaceChildren(...kids) { this.children = []; this._text = ''; this.append(...kids); }
    focus() {}
    querySelectorAll(sel) {
      const out = [];
      const match = (n) => {
        if (!(n instanceof FakeEl)) return false;
        if (sel === 'script' || sel === 'img') return n.tagName.toLowerCase() === sel;
        if (sel === '.sugcard') return n.className.split(' ').includes('sugcard');
        if (sel === '.appcard') return n.className.split(' ').includes('appcard');
        if (sel === 'button') return n.tagName === 'BUTTON';
        if (sel === '[aria-selected=true]') return n.attrs['aria-selected'] === 'true';
        return false;
      };
      const walk = (n) => {
        for (const c of n.children) {
          if (c instanceof FakeEl) {
            if (match(c)) out.push(c);
            walk(c);
          }
        }
      };
      walk(this);
      return out;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  }
  const appRoot = new FakeEl('div');
  const el = (spec, attrs, ...kids) => {
    const [tag, ...cls] = spec.split('.');
    const node = new FakeEl(tag || 'div');
    if (cls.length) node.className = cls.join(' ');
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === 'className') node.className = (node.className ? `${node.className} ` : '') + v;
        else if (k === 'hidden') node.hidden = Boolean(v);
        else if (k === 'disabled') node.disabled = Boolean(v);
        else if (k === 'value') node.value = String(v);
        else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v);
      }
    }
    const flat = kids.flat(Infinity);
    for (const k of flat) {
      if (k === null || k === undefined || k === false || k === '') continue;
      if (typeof k === 'string') node.children.push(k);
      else node.children.push(k);
    }
    return node;
  };
  const win = {
    SwaxUI: {
      el,
      icon: (name) => el('svg.i', { 'data-icon': name }),
      iconButton: (name, title, onclick) => el('button.ib', { title, 'aria-label': title, onclick }),
      copyButton: () => el('button.ib', { title: 'Copy' }),
      send: (t, payload = {}) => sent.push({ t, ...payload }),
      focus: () => {},
    },
    addEventListener(type, fn) { if (type === 'message') listeners.push(fn); },
  };
  const doc = { getElementById: (id) => (id === 'app' ? appRoot : null) };
  const fs = require('node:fs');
  const path = require('node:path');
  const vm = require('node:vm');
  const src = fs.readFileSync(path.join(__dirname, '..', 'media', 'apps.js'), 'utf8');
  vm.runInNewContext(src, { window: win, document: doc, Set, Array, Number, Boolean, String });
  const pushMsg = (data) => { for (const fn of listeners) fn({ data }); };
  const page = appRoot.children[0];
  return { win, page, sent, pushMsg };
}

test('apps.js renders XSS payloads purely as text with zero injected HTML elements', () => {
  const { win, page, pushMsg } = mountAppsUI();
  win.SwaxUI.apps('list');
  pushMsg({
    t: 'apps',
    req: 'state',
    data: {
      mode: 'strict',
      strict: true,
      apps: [{
        role: 'mail',
        kind: 'desktop',
        target: '<img src=x onerror=alert(1)>',
        label: '<script>evil()</script>Outlook',
        enabled: true,
        policy: { read: 'allow', write: 'allow', risky: 'ask' },
      }],
      roles: [],
    },
  });
  assert.equal(page.querySelectorAll('script').length, 0);
  assert.equal(page.querySelectorAll('img').length, 0);
  assert.ok(page.textContent.includes('<script>evil()</script>Outlook'));
});

test('apps.js Select Recommended skips already-authorized cards, Escape dismisses onboarding, and Remove requires 2 clicks', () => {
  const { win, page, sent, pushMsg } = mountAppsUI();
  win.SwaxUI.apps('discover', { onboarding: true });
  pushMsg({
    t: 'apps',
    req: 'suggest',
    data: {
      mode: 'balanced',
      strict: false,
      needs_onboarding: true,
      apps: [],
      roles: [],
      total_scanned: 10,
      suggestions: [
        { role: 'mail', kind: 'desktop', target: 'olk.exe', label: 'Outlook', is_default: true, is_running: false, already_authorized: false, recommended: true, reason: 'Default', default_policy: { read: 'allow', write: 'allow', risky: 'ask' } },
        { role: 'spreadsheet', kind: 'desktop', target: 'excel.exe', label: 'Excel', is_default: false, is_running: false, already_authorized: true, recommended: false, reason: 'Installed', default_policy: { read: 'allow', write: 'allow', risky: 'ask' } },
      ],
    },
  });
  const selectRecBtn = page.querySelectorAll('button').find((b) => b.textContent === 'Select Recommended');
  selectRecBtn.dispatch('click');
  const cards = page.querySelectorAll('.sugcard');
  assert.equal(cards[0].getAttribute('aria-checked'), 'true');

  // Escape during onboarding dismisses onboarding cleanly
  sent.length = 0;
  page.dispatch('keydown', { key: 'Escape' });
  assert.equal(page.hidden, true);
  assert.ok(sent.some((m) => m.t === 'apps' && m.params && m.params.do === 'dismiss_onboarding'));

  // Two-click safe Remove confirmation on Authorized tab
  win.SwaxUI.apps('list');
  pushMsg({
    t: 'apps',
    req: 'state',
    data: {
      mode: 'strict',
      strict: true,
      needs_onboarding: false,
      apps: [{ role: 'mail', kind: 'desktop', target: 'olk.exe', label: 'Outlook', enabled: true, policy: { read: 'allow', write: 'allow', risky: 'ask' } }],
      roles: [],
    },
  });
  sent.length = 0;
  const delIcon = page.querySelectorAll('button').find((b) => b.getAttribute('aria-label') === 'Remove mail');
  delIcon.dispatch('click');
  assert.equal(sent.filter((m) => m.params && m.params.do === 'remove').length, 0, 'first click must NOT remove');
  const confirmBtn = page.querySelectorAll('button').find((b) => b.textContent === 'Confirm remove');
  assert.ok(confirmBtn, 'Confirm remove button appeared');
  confirmBtn.dispatch('click');
  assert.equal(sent.filter((m) => m.params && m.params.do === 'remove' && m.params.role === 'mail').length, 1, 'second click removes');
});
