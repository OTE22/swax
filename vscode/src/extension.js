'use strict';
const vscode = require('vscode');
const crypto = require('node:crypto');
const { isUtf8 } = require('node:buffer');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { Client, findSwax } = require('./client.js');
const { Commands } = require('./commands.js');
const { Find, READABLE } = require('./find.js');
const { Providers } = require('./provider');
const { Network } = require('./network.js');
const { Problems } = require('./problems.js');
const { Session } = require('./session.js');
const { Voice } = require('./voice.js');
const { inEditorWords, draftOf, kindOf, promptBlocks, relative, titleOf } = require('./text.js');
const { rank, revertHunkText, withLineEnds } = require('../media/lib.js');

const NO_KEY = -32000;
const GOES_ON = 12 * 3600e3;            // so long after its last message a chat is opened again with the window
const SKIP = '**/{node_modules,.git,.venv,venv,__pycache__,.pytest_cache,dist,build,.next,target}/**';
const config = (name) => vscode.workspace.getConfiguration('swax').get(name);

class Swax {
  constructor(context) {
    this.context = context;
    this.views = new Set();                 // the side bar view and any editor tabs: all show the same chat
    this.sessions = new Map(); this.active = null;
    this.client = null; this.starting = null;
    this.problem = null;                    // {kind: 'missing'|'folder'|'key'|'failed', text}
    this.texts = new Map();                 // contents behind our read-only diff documents
    this.selection = null; this.files = null; this.setupTerminal = null;
    this.masks = false; this.masking = false;       // whether this swax can hide personal data, and does
    this.caches = false;                            // whether it can ask providers to keep the prompt
    this.computes = false; this.computing = false;  // whether it can use the user's apps, and may. Off again with every start
    this.network = new Network(this);
    this.find = new Find(this);
    this.providers = new Providers(this);
    this.voice = new Voice(this);
    this.problems = new Problems(); context.subscriptions.push(this.problems.listen());
    this.commands = new Commands(this);
    this.log = vscode.window.createOutputChannel('swax');
    this.status = vscode.window.createStatusBarItem('swax.status', vscode.StatusBarAlignment.Right, 90);
    this.status.name = 'swax'; this.status.command = 'swax.open';
    const w = vscode.window, on = (e, f) => context.subscriptions.push(e(f, this));
    context.subscriptions.push(this.log, this.status,
      w.registerWebviewViewProvider('swax.chat', this, { webviewOptions: { retainContextWhenHidden: true } }),
      vscode.workspace.registerTextDocumentContentProvider('swax-diff', { provideTextDocumentContent: (uri) => this.texts.get(uri.query) ?? '' }),
      vscode.languages.registerCodeActionsProvider({ scheme: 'file' }, { provideCodeActions: (doc, range, ctx) => this.fixes(doc, ctx) },
        { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }),
      { dispose: () => { if (this.client) this.client.stop(); } });
    on(w.onDidChangeActiveTextEditor, () => this.readSelection());
    on(w.onDidChangeTextEditorSelection, () => this.readSelection());
    on(vscode.workspace.onDidCreateFiles, () => { this.files = null; });
    on(vscode.workspace.onDidDeleteFiles, () => { this.files = null; });
    on(vscode.workspace.onDidChangeWorkspaceFolders, () => { if (this.problem && this.problem.kind === 'folder') this.start(); });
    on(vscode.workspace.onDidChangeConfiguration, (e) => {
      if (e.affectsConfiguration('swax.path') && this.problem) this.restart();
      if (e.affectsConfiguration('swax.attachSelection')) this.readSelection();
      if (e.affectsConfiguration('swax.promptCache')) this.applyCache().catch((x) => this.fail(x));
      if (e.affectsConfiguration('swax.maskData') || e.affectsConfiguration('swax.maskWords')) {
        if (this.problem && !this.client) this.restart(); else this.applyMask(true).catch((x) => this.fail(x));
      }
    });
    on(w.onDidCloseTerminal, (t) => { if (t === this.setupTerminal) { this.setupTerminal = null; if (this.problem) this.restart(); } });
    const command = (name, f) => context.subscriptions.push(vscode.commands.registerCommand(`swax.${name}`, f));
    command('open', () => this.show());
    command('newChat', async () => { await this.show(); await this.newChat(); });
    command('commands', async () => { await this.show(); this.post({ t: 'show', what: 'commands' }); });
    command('history', async () => { await this.show(); this.post({ t: 'show', what: 'history' }); });
    command('model', async () => { await this.show(); this.post({ t: 'show', what: 'models' }); });
    command('network', () => this.network.open());
    command('openInTab', () => this.openTab());
    command('stop', () => this.stop());
    command('mask', () => this.toggleMask());
    command('computer', () => this.toggleComputer());
    command('apps', async () => { await this.show(); this.post({ t: 'show', what: 'apps' }); });
    command('add', async () => { await this.show(); await this.find.pick(); });
    command('find', async (text) => { if (!this.client) await this.start(); await this.find.open(typeof text === 'string' ? text : ''); });
    command('voice', async () => { await this.show(); await this.voice.press(); });
    command('artifacts', async () => { await this.show(); await this.commands.run('/artifact list', 80); });
    command('channels', async () => { await this.show(); await this.commands.run('/channels status', 80); });
    command('hooks', async () => { await this.show(); await this.commands.run('/hooks list', 80); });
    command('teams', async () => { await this.show(); await this.commands.run('/team status', 80); });
    command('workflows', async () => { await this.show(); await this.commands.run('/workflows list', 80); });
    command('setup', () => this.providers.open());
    command('restart', () => this.restart());
    command('fix', async (text) => { await this.show(); await this.send({ text }); });
    this.readSelection();
    this.drawStatus();
  }

  // ------------------------------------------------------------- the panel ---

  resolveWebviewView(view) {
    this.sideView = view;
    this.attach(view, () => view.visible);
    view.onDidChangeVisibility(() => this.seen());
  }

  openTab() {
    const tab = vscode.window.createWebviewPanel('swax.tab', 'swax', vscode.ViewColumn.Beside, { retainContextWhenHidden: true });
    tab.iconPath = vscode.Uri.joinPath(this.context.extensionUri, 'media', 'icon.png');
    this.attach(tab, () => tab.visible);
    tab.onDidChangeViewState(() => this.seen());
    this.tab = tab;
    this.refresh();
    tab.onDidDispose(() => { if (this.tab === tab) this.tab = null; });
  }

  attach(view, visible) {
    const media = vscode.Uri.joinPath(this.context.extensionUri, 'media'), web = view.webview;
    const entry = { view, web, visible, ready: false };
    web.options = { enableScripts: true, localResourceRoots: [media] };
    const nonce = crypto.randomBytes(16).toString('base64'), at = (f) => web.asWebviewUri(vscode.Uri.joinPath(media, f));
    web.onDidReceiveMessage((m) => this.receive(entry, m).catch((e) => this.fail(e)));
    web.html = `<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data: blob:; style-src ${web.cspSource}; script-src 'nonce-${nonce}'">
<link rel="stylesheet" href="${at('app.css')}"><title>swax</title></head>
<body><div id="app"></div><script nonce="${nonce}" src="${at('lib.js')}"></script><script nonce="${nonce}" src="${at('app.js')}"></script><script nonce="${nonce}" src="${at('net.js')}"></script><script nonce="${nonce}" src="${at('mask.js')}"></script><script nonce="${nonce}" src="${at('apps.js')}"></script></body></html>`;
    this.views.add(entry);
    view.onDidDispose(() => this.views.delete(entry));
  }

  post(message) { for (const v of this.views) if (v.ready) v.web.postMessage(message); }
  visible() { return [...this.views].some((v) => v.visible()); }

  async show() {
    if (this.tab) this.tab.reveal(); else await vscode.commands.executeCommand('swax.chat.focus');
    this.post({ t: 'show', what: 'input' });
  }

  seen() { if (this.active && this.visible()) { this.active.unread = false; this.drawStatus(); } }

  /** Everything around the conversation. Many changes at once are sent as one. */
  refresh() {
    if (this.pending) return;
    this.pending = setImmediate(() => {
      this.pending = null;
      this.post({ t: 'state', state: this.state() });
      if (this.sideView) this.sideView.description = this.active ? this.active.title : '';
      if (this.tab) this.tab.title = (this.active && this.active.title) || 'swax';
      this.drawStatus();
    });
  }

  state() {
    const s = this.active;
    return {
      problem: this.problem, ready: Boolean(s && s.id), opening: Boolean(this.opening), old: this.old, selection: this.selection,
      folder: this.root() ? path.basename(this.root()) : '',
      computer: { able: this.computes, on: this.computing },
      apps: {
        able: Boolean(this.appsAble),
        count: (this.appsInfo && this.appsInfo.count) || 0,
        strict: Boolean(this.appsInfo && this.appsInfo.strict),
        mode: (this.appsInfo && this.appsInfo.mode) || 'balanced',
        onboarded: Boolean(this.appsInfo && this.appsInfo.onboarded),
        needsOnboarding: Boolean(this.appsInfo && this.appsInfo.needs_onboarding),
      },
      strategy: {
        able: Boolean(this.budgetAble),
        mode: (this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.mode) || 'off',
        effectiveMode: (this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.effective_mode) || 'off',
        pinSingle: Boolean(this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.pin_single),
        poolCount: (this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.pool_count) || 0,
        activePoolCount: (this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.active_pool_count) || 0,
        routeSubagents: Boolean(!this.budgetInfo || !this.budgetInfo.route || this.budgetInfo.route.route_subagents !== false),
        cacheStickyTokens: (this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.cache_sticky_tokens) ?? 25000,
        pool: (this.budgetInfo && this.budgetInfo.route && this.budgetInfo.route.pool) || [],
        savedSession: Number((this.budgetInfo && this.budgetInfo.session && this.budgetInfo.session.router_saved_usd) || 0),
        savedDaily: Number((this.budgetInfo && this.budgetInfo.daily && this.budgetInfo.daily.router_saved_usd) || 0),
      },
      find: this.find.state(), voice: this.voice.state(),
      cache: { able: this.caches, keep: this.keep() },
      contextView: this.contextView,
      mask: { able: this.masks, view: this.maskViews, on: this.masking, count: s ? s.masked : 0 },
      others: [...this.sessions.values()].filter((o) => o !== s && (o.busy || o.questions.size)).map((o) => ({ id: o.id, title: o.title, asks: o.questions.size > 0 })),
      chat: s && {
        id: s.id, title: s.title, busy: s.busy, since: s.since, summarizing: s.summarizing, summary: s.summary, queue: s.queue.map((q) => ({ id: q.id, text: q.text, chips: q.chips.map((c) => c.name) })), mode: s.mode, modes: s.modes,
        model: s.model, models: s.models, usage: s.usage, cache: s.cache, effort: s.effort, sandbox: this.sandboxes, changes: s.changed(),
      },
    };
  }

  drawStatus() {
    const all = [...this.sessions.values()], asks = all.some((s) => s.questions.size), busy = all.some((s) => s.busy);
    this.status.text = asks ? '$(question) swax' : busy ? '$(loading~spin) swax' : all.some((s) => s.unread) ? '$(check) swax' : '$(comment-discussion) swax';
    this.status.tooltip = asks ? 'swax needs your answer' : busy ? 'swax is working' : 'Open the swax chat';
    this.status.backgroundColor = asks ? new vscode.ThemeColor('statusBarItem.warningBackground') : undefined;
    this.status.show();
  }

  fail(e) {
    this.log.appendLine(String((e && e.stack) || e));
    if (this.active) this.active.add({ k: 'error', text: (e && e.message) || String(e), key: Boolean(e && e.code === NO_KEY) });
    else vscode.window.showErrorMessage(`swax: ${(e && e.message) || e}`);
    this.refresh();
  }

  // ----------------------------------------------------------- running swax ---

  root() {
    const editor = vscode.window.activeTextEditor;
    const folder = (editor && vscode.workspace.getWorkspaceFolder(editor.document.uri)) || (vscode.workspace.workspaceFolders || [])[0];
    return this.folder || (folder && folder.uri.scheme === 'file' ? folder.uri.fsPath : '');
  }

  /** Starts swax and a first chat, once, however often it is called. */
  start() {
    if (!this.starting) this.starting = this._start().finally(() => { this.starting = null; this.refresh(); });
    return this.starting;
  }

  async _start() {
    if (this.active && this.client) return;
    this.problem = null;
    this.refresh();
    this.folder = this.root();
    if (!this.folder) { this.problem = { kind: 'folder' }; return; }
    if (!this.client) {
      const program = findSwax(config('path'));
      if (!program) { this.problem = { kind: 'missing', text: config('path') }; return; }
      this.program = program;
      this.log.appendLine(`Starting ${program} in ${this.folder}`);
      const client = this.client = new Client(program, ['--acp', '--permissions', config('permissionMode')], { cwd: this.folder });
      client.on('notification', (m, p) => { if (this.client === client) this.heard(m, p); });
      client.on('request', (m, p, answer) => this.asked(m, p, answer));
      client.on('exit', (reason, said) => this.gone(client, reason, said));
      try {
        const hello = await client.request('initialize', {
          protocolVersion: 1, clientInfo: { name: 'swax-vscode', version: this.context.extension.packageJSON.version },
          clientCapabilities: { _meta: { swax: true, swaxAsk: true, swaxProblems: true, swaxTidy: true, swaxComputer: true } },
        });
        const caps = hello.agentCapabilities || {};
        this.old = !(caps._meta && caps._meta.swax);
        this.masks = Boolean(!this.old && caps._meta.swax.mask);
        this.documents = Boolean(!this.old && caps._meta.swax.documents);
        this.contextView = Boolean(!this.old && caps._meta.swax.context);
        this.maskViews = Boolean(!this.old && caps._meta.swax.maskView);
        this.computes = Boolean(!this.old && caps._meta.swax.computer); this.computing = false;
        this.appsAble = Boolean(!this.old && caps._meta.swax.apps);
        this.budgetAble = Boolean(!this.old && caps._meta.swax.budget);
        this.memoryAble = Boolean(!this.old && caps._meta.swax.memory);
        this.changesAble = Boolean(!this.old && caps._meta.swax.changes);
        this.gatesAble = Boolean(!this.old && caps._meta.swax.gates);
        if (this.appsAble) this.refreshApps();
        if (this.budgetAble) this.refreshBudget();
        if (!await this.applyMask()) return;
        this.caches = Boolean(!this.old && caps._meta.swax.cache);
        await this.applyCache();
        this.efforts = Boolean(!this.old && caps._meta.swax.effort);
        this.sandboxes = Boolean(!this.old && caps._meta.swax.sandbox);
        this.network.begin(Boolean(!this.old && caps._meta.swax.network)).catch((e) => this.log.appendLine(`Swax Network: ${e.message}`));
        this.find.begin(Boolean(!this.old && caps._meta.swax.find)).catch((e) => this.log.appendLine(`Search: ${e.message}`));
        this.voice.begin(Boolean(!this.old && caps._meta.swax.voice)).catch((e) => this.log.appendLine(`Voice: ${e.message}`));
        this.commands.begin(Boolean(!this.old && caps._meta.swax.commands)).catch((e) => this.log.appendLine(`Commands: ${e.message}`));
        this.log.appendLine(`swax ${hello.agentInfo && hello.agentInfo.version} is running${this.old ? ' (too old for diffs and thinking)' : ''}`);
      } catch (e) {
        this.problem = { kind: 'failed', text: `${e.message}\n${client.complaints}`.trim() };
        return;
      }
    }
    await this.firstChat();
  }

  /** After a reload of the window the chat that was open goes on, when it was used in the last hours. */
  async firstChat() {
    const id = this.old ? '' : this.context.workspaceState.get('lastChat');
    if (id) {
      try {
        const saved = ((await this.client.request('session/list', { cwd: this.folder })).sessions || []).find((r) => r.sessionId === id);
        if (saved && Date.now() - Date.parse(saved.updatedAt) < GOES_ON) {
          await this.open(id);
          this.active.add({ k: 'note', text: 'This is your last chat, and swax remembers it. For something else, press New Chat.' });
          return;
        }
      } catch (e) { this.log.appendLine(`The last chat could not be opened: ${e.message}`); }
    }
    await this.newChat();
  }

  /** Tells swax whether to hide personal data. When it should but can't, swax is stopped: nothing may leave unmasked. */
  async applyMask(say = false) {
    const client = this.client, on = Boolean(config('maskData')), was = this.masking;
    if (!client) return false;
    try {
      if (this.masks) await client.request('_swax/mask', { on, words: config('maskWords') || [] });
      else if (on) throw new Error('This swax is too old for it. Update it: npm install -g @ote22/swax');
    } catch (e) {
      if (!on) throw e;
      client.stop();
      const why = 'Data masking is on, but it does not work here. swax was stopped so that nothing is sent without it. You can turn masking off in the settings (swax: Mask Data).';
      this.gone(client, why, e.message);
      if (this.active) this.active.add({ k: 'error', mask: true, text: `${why}\n${e.message}` });
      return false;
    }
    this.masking = on;
    if (say && on !== was && this.active && this.active.log.length) {
      this.active.add({ k: 'note', text: on ? 'Data masking is on. From now on the model gets placeholders instead of personal data. It has already seen what was sent before.'
        : 'Data masking is off. The model now gets the real values, also those from earlier in this chat.' });
    }
    this.refresh();
    return true;
  }

  /** How long providers are asked to keep the prompt: '', '5m' or '1h'. */
  keep() { const k = config('promptCache'); return k === '5m' || k === '1h' ? k : ''; }
  async applyCache() {
    if (this.client && this.caches) await this.client.request('_swax/cache', { keep: this.keep() });
    this.refresh();
  }

  /** Asks how hard the model of this chat may be told to think, or chooses it (`level`, '' for the model's own choice). */
  async applyEffort(s, level) {
    if (!this.client || !this.efforts || !s || !s.id) return;
    const model = s.model, r = await this.client.request('_swax/effort', { sessionId: s.id, ...(level !== undefined && { level }) });
    for (const o of this.sessions.values()) if (o.model === model) o.effort = r;       // swax remembers it for the model
    this.refresh();
  }
  /** Where the commands of this chat run: shows it, or changes it (`change`: {where} or {network}). */
  async showSandbox(s, change, reply = (m) => this.post(m)) {
    if (!this.client || !s || !s.id) return;
    if (!this.sandboxes) { vscode.window.showInformationMessage('This swax is too old for it. Update it: npm install -g @ote22/swax'); return; }
    reply({ t: 'sandbox', chat: s.id, view: await this.client.request('_swax/sandbox', { sessionId: s.id, look: true, ...change }) });
  }
  askEffort(s) { this.applyEffort(s).catch((e) => this.log.appendLine(`Effort: ${e.message}`)); }

  /** The setting is what counts; changing it calls applyMask in every window. */
  async toggleMask(on = !config('maskData')) { await vscode.workspace.getConfiguration('swax').update('maskData', on, vscode.ConfigurationTarget.Global); }

  /** A table as it is, and as the model would get it. Nothing is sent. */
  async previewMask(file) {
    const s = this.active, name = path.basename(file);
    try { return { ...await this.client.request('_swax/mask_view', { sessionId: s.id, path: file }), name }; } catch (e) { return { name, error: e.message }; }
  }
  async checkMask(reply) {
    if (!this.active || !this.active.id || !this.client) return;
    const at = await vscode.window.showOpenDialog({ openLabel: 'Check', title: 'See what the model would get', defaultUri: vscode.Uri.file(this.root()), filters: { 'Tables, documents and texts': [...READABLE, 'txt', 'md', 'sql', 'xml', 'log'], 'All files': ['*'] } });
    if (at && at[0]) reply({ t: 'maskFile', show: true, file: await this.previewMask(at[0].fsPath) });
  }

  /** The Computer button. It is for this window and until swax ends, so nobody finds it on by surprise. */
  async toggleComputer(on = !this.computing) {
    if (!this.client) await this.start();
    if (!this.client || on === this.computing) return;
    if (!this.computes) {
      vscode.window.showInformationMessage(process.platform !== 'linux' || process.env.DISPLAY || process.env.WAYLAND_DISPLAY ? 'This swax is too old for the Computer button. Update it: npm install -g @ote22/swax' : 'The Computer button needs a desktop. This swax runs without one, for example over SSH or in a container.');
      return;
    }
    if (on && !this.context.globalState.get('computerExplained')) {
      const turnOn = 'Turn it on';
      if (await this.choose(this.active, 'Let swax use the apps on this computer?', [turnOn, 'Not now'],
        'swax can then read the windows of your apps as text, and click and type in them. What it reads goes to the model you have chosen.\n'
          + 'It asks before it uses an app for the first time in a chat, unless the chat has full access, and always before it sends, deletes or pays. It never touches terminals, code editors, password apps or password fields.\n'
          + 'It finds risky buttons by their names, so keep an eye on what it does. Stop ends it at once, and so does Esc pressed twice in any window.'
          + (process.platform === 'darwin' ? '\nmacOS asks you to allow it first, in System Settings under Privacy & Security, Accessibility.' : '')) !== turnOn) return;
      await this.context.globalState.update('computerExplained', true);
    }
    const client = this.client;
    if (!client) return;
    const now = (await client.request('_swax/computer', { on })).on;
    if (this.client !== client) return;
    this.showComputer(now, this.active);
    if (now && this.appsAble && this.appsInfo && !this.appsInfo.count) {
      this.post({ t: 'show', what: 'apps', tab: 'discover', onboarding: Boolean(this.appsInfo.needs_onboarding) });
    }
  }
  showComputer(on, s) {
    this.computing = on;
    if (s && s.log.length) {
      s.add({ k: 'note', text: on ? 'Computer is on. swax can use your apps, and asks before each new one (not with full access). Press Esc twice to stop it.' : 'Computer is off. swax can no longer see or use your apps and your browser. When it needs them, it asks you.' });
    }
    this.refresh();
  }

  gone(client, reason, said) {
    this.log.appendLine(`${reason}\n${said}`);
    if (this.client !== client) return;
    this.client = null; this.masking = false; this.computing = false;
    this.budgetInfo = null; this.budgetAble = false; this.appsInfo = null;
    this.network.ended(); this.find.ended(); this.voice.ended(); this.commands.ended();
    for (const s of this.sessions.values()) { s.questions.clear(); s.busy = false; s.summarizing = 0; }
    this.problem = { kind: 'failed', text: `${reason}\n${said}`.trim() };
    this.refresh();
  }

  async restart() {
    const reopen = this.active && this.active.id && this.active.log.length && !this.old ? this.active.id : '';
    if (this.client) this.client.stop();
    this.client = null; this.active = null; this.sessions.clear(); this.folder = ''; this.computing = false;
    this.budgetInfo = null; this.budgetAble = false; this.appsInfo = null;
    this.post({ t: 'log', log: [] });
    await this.start();
    if (reopen && this.client && !this.problem) await this.open(reopen).catch(() => {});
  }

  /** /exit: ends swax and closes its panel. Chats are saved. */
  async quit() {
    const working = [...this.sessions.values()].filter((s) => s.busy);
    if (working.length) {
      const yes = await vscode.window.showWarningMessage('swax is still working. Stop it and close?', { modal: true, detail: working.map((s) => s.title).join('\n') }, 'Stop and Close');
      if (!yes) return;
    }
    const client = this.client;
    this.client = null; this.active = null; this.sessions.clear(); this.folder = ''; this.masking = false; this.computing = false;
    this.budgetInfo = null; this.budgetAble = false; this.appsInfo = null;
    if (client) client.stop();
    this.network.ended(); this.find.ended(); this.voice.ended(); this.commands.ended();
    this.problem = { kind: 'closed' };
    this.post({ t: 'log', log: [] });
    this.refresh();
    if (this.tab) this.tab.dispose(); else await vscode.commands.executeCommand('workbench.action.closeSidebar');
  }

  setup() {
    const program = this.program || findSwax(config('path'));
    if (!program) { this.problem = { kind: 'missing', text: '' }; this.refresh(); return; }
    const script = /\.(cmd|bat)$/i.test(program);
    this.setupTerminal = vscode.window.createTerminal({
      name: 'swax setup', cwd: this.root() || os.homedir(),
      shellPath: script ? process.env.ComSpec || 'cmd.exe' : program, shellArgs: script ? ['/d', '/c', program, '--setup'] : ['--setup'],
    });
    this.setupTerminal.show();
  }

  heard(method, p) {
    if (method === '_swax/net') { this.network.heard(p); return; }
    if (method === '_swax/find') { this.find.heard(p); return; }
    if (method === '_swax/voice') { this.voice.heard(p); return; }
    if (method === '_swax/computer') { this.showComputer(Boolean(p.on), this.sessions.get(p.sessionId)); return; }       // turned on in a card of the chat
    const s = this.sessions.get(p.sessionId);
    if (!s) return;
    if (method === 'session/update') {
      s.update(p.update || {});
      if (['usage_update', 'current_mode_update', 'tool_call_update'].includes((p.update || {}).sessionUpdate)) this.refresh();
    } else if (method === '_swax/event') {
      if (p.kind === 'output') s.add({ k: 'out', id: p.toolCallId, d: p.line.replace(/\r?\n$/, '') + '\n' });
      else if (p.kind === 'wait') s.add({ k: 'note', text: `${p.why === 'no connection' ? 'No model can be reached. Is the internet on?' : p.why === 'overloaded' ? 'The provider says that this model is overloaded.' : p.why === 'broke off' ? 'The answer broke off in the middle. It is asked for again.' : p.why ? 'The model does not answer.' : 'The model gets too many requests this minute.'} Going on by itself in ${Math.max(1, Math.round(p.seconds))}s.` });
      else if (p.kind === 'model_switched') s.add({ k: 'note', text: `${p.old} ${p.why}. This turn uses ${p.new} instead.` });
      else if (p.kind === 'route_selected') s.add({ k: 'note', text: `⇄ Smart Router: fast tier ${p.display_name || p.spec} (${p.reason || 'routine'}).` });
      else if (p.kind === 'route_escalated') s.add({ k: 'note', text: `↑ Smart Router escalated to ${p.to_display || p.to} (${p.reason || ''}).` });
      else if (p.kind === 'budget_warning') s.add({ k: 'note', text: `⚠ ${p.reason || 'Approaching spending cap.'}` });
      else if (p.kind === 'budget_exceeded') s.add({ k: 'note', text: `🛑 ${p.reason || 'Spending cap reached.'}` });
      else if (p.kind === 'memory_suggestion' && p.rule) s.add({ k: 'memsug', rule: String(p.rule), scope: p.scope === 'global' ? 'global' : 'project', reason: String(p.reason || '') });
      else if (p.kind === 'episode_recalled') this.log.appendLine('Episodic memory: injected a matching past verified fix');
      else if (p.kind === 'episode_learned') this.log.appendLine(`Episodic memory learned fix: ${p.fix || ''}`);
      else if (p.kind === 'gates_start') s.add({ k: 'gates', phase: 'start', gates: p.gates || [], files: p.files || [] });
      else if (p.kind === 'gate_result') s.add({ k: 'gate', name: p.name || '', command: p.command || '', ok: Boolean(p.ok), exitCode: p.exit_code ?? 0, seconds: Number(p.seconds || 0), output: p.output || '', required: p.required !== false, timedOut: Boolean(p.timed_out) });
      else if (p.kind === 'gates_done') s.add({ k: 'gates', phase: 'done', ok: Boolean(p.ok), total: Number(p.total || 0), failed: p.failed || [], retry: Boolean(p.retry), attempt: Number(p.attempt || 1), maxRetries: Number(p.max_retries || 0), error: p.error || '' });
      else if (p.kind === 'tests' && p.text) s.add({ k: 'tests', state: String(p.state || 'not_run'), text: String(p.text) });
      else if (p.kind === 'cache') { s.cached(p); this.refresh(); }
      else if (p.kind === 'masked') { s.masked = p.count; if (p.new && Object.keys(p.new).length) s.add({ k: 'mask', kinds: p.new }); this.refresh(); }
      else if (p.kind === 'compacting') { s.summarizing = p.on ? s.summarizing || Date.now() : 0; s.summary = p.on && p.parts > 1 ? `part ${p.part} of ${p.parts}` : ''; this.refresh(); }
      else if (p.kind === 'compact_failed') { s.add({ k: 'note', text: `Not summarized: ${p.text}.` }); }
      else if (p.kind === 'compacted') { s.cache = null; s.add({ k: 'note', text: 'Older messages were summarized to make room.' }); if (s === this.active) this.refreshBudget(); }
      else if (p.kind === 'outside_changes') s.add({ k: 'note', text: 'Files changed outside swax while it worked — swax saw the diff and will reconcile before editing.' });
      else if (p.kind === 'pruned') this.log.appendLine(`Pruned ${p.count || 0} superseded tool output(s): ${p.before || 0} -> ${p.after || 0} tokens`);
      else if (p.kind === 'delivered' && p.how === 'followup') s.add({ k: 'user', text: p.text, chips: [] });
      else if (p.kind === 'delivered') s.add({ k: 'note', text: 'swax has read your message.' });
      else if (p.kind === 'note') s.add({ k: 'note', text: p.text });
      else if (p.kind === 'answered') { s.answeredElsewhere(p.toolCallId); this.refresh(); }
      else if (p.kind === 'command' || p.kind === 'helper') this.commands.heard(s, p);
      else if (p.kind === 'settings') { s.setup(p); this.refresh(); this.askEffort(s); }
      else if (p.kind === 'title') { s.title = p.title; this.refresh(); }
      else if (p.kind === 'replay') s.replay();
      else if (p.kind === 'replayed') { s.replayed(); if (s === this.active) this.post({ t: 'log', log: s.log }); this.refresh(); }
      else if (p.kind === 'turn') { s.busy = true; s.since = Date.now(); if (!s.title || s.title.startsWith('/')) s.title = titleOf(p.text); s.add({ k: 'user', text: p.text, chips: [] }); this.refresh(); }
      else if (p.kind === 'turn_end') {
        if (p.error) s.add({ k: 'error', text: inEditorWords(p.error) });
        s.dropQuestions(); s.busy = false; s.summarizing = 0; s.add({ k: 'end', reason: p.error ? 'error' : p.cancelled ? 'cancelled' : 'end_turn', ms: Date.now() - s.since }); this.refresh();
        if (s === this.active) this.refreshBudget();
        if (s.queue.length && !p.error && !p.cancelled) this.run(s, s.queue.shift()).catch((e) => this.fail(e));
      }
    }
  }

  asked(method, p, answer) {
    const s = this.sessions.get(p.sessionId);
    if (method === '_swax/problems') {
      const none = { problems: [], more: 0 };
      if (!s || !config('checkEdits')) { answer(none); return; }
      this.problems.of(String(p.path), Number(p.since) || 0, this.folder).then(answer, () => answer(none));
      return;
    }
    if (method === '_swax/tidy') {
      if (!s || !config('checkEdits')) { answer({ text: null }); return; }
      this.problems.tidy(String(p.path), String(p.text), p.lines, p.options || {}, this.folder).then((text) => answer({ text }), () => answer({ text: null }));
      return;
    }
    if (method === '_swax/ask') {
      if (!s) { answer({ answer: null }); return; }
      s.askUser(p, answer);
      this.refresh();
      if (s !== this.active || !this.visible()) this.notify(s, `swax has a question: ${p.question}`);
      return;
    }
    if (method !== 'session/request_permission' || !s) { answer({ outcome: { outcome: 'cancelled' } }); return; }
    s.ask(p, answer);
    this.refresh();
    if (s !== this.active || !this.visible()) this.notify(s, `swax needs your permission: ${(p.toolCall || {}).title || s.title}`);
  }

  /** Asks in the chat itself, not in a window of VS Code. The option that was chosen, or null. */
  async choose(s, question, options, note = '') {
    if (!s || s.choosing) return null;
    s.choosing = true;
    try {
      await this.show();
      return await new Promise((done) => { s.askUser({ question, options, note, own: false }, (r) => done(r.answer)); this.refresh(); });
    } finally { s.choosing = false; }
  }

  async notify(s, text) {
    if (!config('notifications')) return;
    if (await vscode.window.showInformationMessage(text, 'Open Chat') && this.sessions.has(s.id)) { this.activate(s); await this.show(); }
  }

  // ----------------------------------------------------------------- chats ---

  makeSession() {
    const s = new Session(this.folder, (event) => { if (s === this.active && !s.loading) this.post({ t: 'event', event }); });
    return s;
  }

  activate(s) {
    this.active = s;
    s.unread = false;
    if (this.context && s.id) this.context.workspaceState.update('lastChat', s.id);
    this.post({ t: 'log', log: s.log });
    this.refresh(); this.askEffort(s); this.refreshBudget();
  }

  async newChat() {
    if (!this.client) { await this.start(); return; }
    if (this.active && this.active.id && !this.active.log.length) { this.post({ t: 'show', what: 'input' }); return; }
    const s = this.makeSession();
    try {
      const made = await this.client.request('session/new', { cwd: this.folder, mcpServers: [] });
      s.id = made.sessionId;
      s.setup(made);
      await this.keepAccess(s);
      this.sessions.set(s.id, s);
      this.problem = null;
      this.activate(s);
    } catch (e) {
      this.problem = { kind: e.code === NO_KEY ? 'key' : 'failed', text: e.message };
      this.refresh();
    }
  }

  /** Opens a saved chat. What the user writes until it is there is for that chat, not for the one that is still on the screen. */
  open(id) {
    const opening = this.opening = this._open(id).finally(() => { if (this.opening === opening) { this.opening = null; this.refresh(); } });
    this.refresh();
    return opening;
  }

  async _open(id) {
    const known = this.sessions.get(id);
    if (known && !known.loading) { this.activate(known); return; }
    if (known) { await known.opened; this.activate(known); return; }
    const s = this.makeSession();
    s.id = id; s.loading = true;
    this.sessions.set(id, s);
    try {
      s.opened = this.client.request('session/load', { sessionId: id, cwd: this.folder, mcpServers: [] });
      s.setup(await s.opened || {});
      await this.keepAccess(s);
      s.loading = false;
      this.activate(s);
    } catch (e) { this.sessions.delete(id); throw e; }
  }

  async history() {
    const saved = this.client && !this.old ? (await this.client.request('session/list', { cwd: this.folder })).sessions : [];
    const live = [...this.sessions.values()].filter((s) => s.busy && !saved.some((r) => r.sessionId === s.id));
    this.post({ t: 'history', active: this.active && this.active.id, items: [
      ...live.map((s) => ({ id: s.id, title: s.title, at: Date.now(), busy: true })),
      ...saved.map((r) => ({ id: r.sessionId, title: r.title || 'Untitled', at: Date.parse(r.updatedAt) || 0, turns: ((r._meta || {}).swax || {}).turns, busy: Boolean((this.sessions.get(r.sessionId) || {}).busy) })),
    ] });
  }

  async remove(id) {
    const s = this.sessions.get(id), title = s ? s.title : '';
    const yes = await vscode.window.showWarningMessage(`Delete this chat${title ? ` (${title})` : ''}? It can't be brought back.`, { modal: true }, 'Delete');
    if (yes) {
      await this.client.request('_swax/delete_session', { sessionId: id });
      this.sessions.delete(id);
      if (this.active === s) { this.active = null; await this.newChat(); }
    }
    await this.history();
  }

  /** `m`: {text, images: [{name, data}], files: code from an edited message, selection: whether to send the selected code along}. */
  async send(m) {
    const text = (m.text || '').trim();
    if (!text && !(m.images || []).length && !(m.files || []).length) return;
    if (!this.active || !this.client) await this.start();
    const s = this.active;
    if (!s || !s.id || !this.client) return;
    const files = [...(m.files || [])];
    if (m.selection) {
      const picked = this.readSelection(true);
      if (picked && !files.some((f) => f.file.uri === picked.file.uri)) files.push(picked);
    }
    const chips = files.map((f) => ({ kind: f.kind || 'code', name: f.name }));
    const images = [];
    for (const image of (m.images || []).slice(0, 8)) {
      const saved = await this.saveImage(image);
      images.push(saved); chips.push({ kind: 'image', name: path.basename(saved), data: image.data });
      this.find.keep(saved, image.name || path.basename(saved));
    }
    if (images.length && this.masking) s.add({ k: 'note', text: 'Pictures are sent as they are. Data masking can\'t hide what is in them.' });
    const message = { text, chips, blocks: promptBlocks(text || (images.length ? 'See the image.' : `See what I attached: ${files.map((f) => f.name).join(', ')}`), files.map((f) => f.file), images), files, images: m.images || [] };
    if (s.busy) { s.enqueue(message); this.refresh(); return; }
    await this.run(s, message);
  }

  async run(s, message) {
    s.busy = true; s.since = Date.now(); s.cancelled = false;
    if (!s.title || s.title.startsWith('/')) s.title = titleOf(message.text || (message.chips[0] || { name: 'Image' }).name);
    if (!message.hidden) s.add({ k: 'user', text: message.text, chips: message.chips });        // hidden: the command above says it
    this.refresh();
    const end = { k: 'end', reason: 'end_turn' };
    try {
      const r = await this.client.request('session/prompt', { sessionId: s.id, prompt: message.blocks });
      end.reason = r.stopReason; end.usage = r.usage; end.calls = r._meta?.swax?.turn_usage?.llm_calls; end.why = r._meta?.swax?.paused || '';
    } catch (e) {
      end.reason = 'error';
      s.add({ k: 'error', text: inEditorWords(e.message), key: e.code === NO_KEY || /API key/i.test(e.message) });
    }
    s.dropQuestions();
    s.busy = false; s.summarizing = 0; end.ms = Date.now() - s.since;
    s.add(end);
    this.files = null;
    if (s !== this.active || !this.visible()) {
      s.unread = true;
      if (!s.queue.length && end.reason !== 'cancelled') this.notify(s, end.reason === 'error' ? `swax hit a problem: ${s.title}` : end.reason === 'max_turn_requests' ? `swax has paused and asks to go on: ${s.title}` : `swax has finished: ${s.title}`);
    }
    this.refresh();
    if (s === this.active) this.refreshBudget();
    if (!s.queue.length) return;
    if (end.reason === 'end_turn' && this.client) { await this.run(s, s.queue.shift()); return; }
    if (s === this.active) this.post({ t: 'insert', ...draftOf(s.queue) });     // stopped: hand it back
    s.queue = [];
    this.refresh();
  }

  /** Gives a waiting message to swax while it works. If swax has just finished, the message is sent as usual. */
  async steer(s, id) {
    const q = s.take(id);
    if (!q) return;
    this.refresh();
    const text = q.blocks.map((b) => (b.type === 'text' ? b.text : `<file uri="${b.resource.uri}">\n${b.resource.text}\n</file>`)).join('\n\n');
    try {
      await this.client.request('_swax/steer', { sessionId: s.id, text });
    } catch (e) {
      if (!s.busy && this.client) { await this.run(s, q); return; }
      s.queue.unshift(q);
      this.refresh();
      return;
    }
    s.add({ k: 'user', text: q.text, chips: q.chips, steer: true });
  }

  stop() {
    const s = this.active;
    if (!s || !s.busy || !this.client) return;
    this.client.notify('session/cancel', { sessionId: s.id });
    s.dropQuestions();
    this.refresh();
  }

  async saveImage({ data, name }) {
    const m = /^data:image\/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/=]+)$/.exec(data || '');
    if (!m) throw new Error('Only PNG, JPEG, GIF and WebP images can be attached.');
    const dir = path.join(this.context.globalStorageUri.fsPath, 'swax-images');
    await fs.mkdir(dir, { recursive: true });
    const base = path.basename(name || 'image').replace(/\.[^.]*$/, '').replace(/[^\w-]+/g, '-').slice(0, 40) || 'image';
    const file = path.join(dir, `${base}-${crypto.randomBytes(3).toString('hex')}.${m[1] === 'jpeg' ? 'jpg' : m[1]}`);
    await fs.writeFile(file, Buffer.from(m[2], 'base64'));
    return file;
  }

  // -------------------------------------------------------- the user's code ---

  readSelection(withText = false) {
    const e = vscode.window.activeTextEditor;
    if (!e) { if (!vscode.window.visibleTextEditors.length) this.setSelection(null); return null; }
    if (e.document.uri.scheme !== 'file') return null;
    const name = relative(this.root(), e.document.uri.fsPath), sel = e.selection;
    const some = !sel.isEmpty && config('attachSelection');
    const last = sel.end.character === 0 && sel.end.line > sel.start.line ? sel.end.line : sel.end.line + 1;
    const lines = some ? [sel.start.line + 1, last] : null;
    this.setSelection({ name, lines });
    if (!withText || !some) return null;
    const range = new vscode.Range(sel.start.line, 0, last - 1, e.document.lineAt(last - 1).text.length);
    const where = lines[0] === last ? `${lines[0]}` : `${lines[0]}-${last}`;
    return { name: `${path.basename(name)}:${where}`, file: { uri: `${name}:${where}`, text: e.document.getText(range).slice(0, 100000) } };
  }

  setSelection(v) {
    if (JSON.stringify(v) === JSON.stringify(this.selection)) return;
    this.selection = v;
    this.refresh();
  }

  async findFiles(typed) {
    if (!this.files || Date.now() - this.files.at > 30000) {
      const found = await vscode.workspace.findFiles('**/*', SKIP, 20000);
      this.files = { at: Date.now(), names: found.map((u) => relative(this.root(), u.fsPath)) };
    }
    return this.files.names.map((n) => [rank(n, typed), n]).filter((r) => r[0] >= 0)
      .sort((a, b) => a[0] - b[0] || a[1].localeCompare(b[1])).slice(0, 12).map((r) => r[1]);
  }

  fixes(doc, ctx) {
    if (ctx.diagnostics.length === 0) return [];
    const d = ctx.diagnostics[0], where = `${relative(this.root(), doc.uri.fsPath)}:${d.range.start.line + 1}`;
    const action = new vscode.CodeAction('Fix with swax', vscode.CodeActionKind.QuickFix);
    action.diagnostics = [d];
    action.command = { command: 'swax.fix', title: 'Fix with swax', arguments: [`Fix this problem in ${where}:\n\n${d.source ? `${d.source}: ` : ''}${d.message}`] };
    return [action];
  }

  async openFile(name, line) {
    let at = Number(line) || 0, file = String(name).replace(/^file:\/\/\/?(?=[A-Za-z]:|\/)/, '');
    const m = /^(.*?)(?::(\d+)(?:[-:]\d+)*|#L(\d+)(?:-L?\d+)?)$/.exec(file);
    if (m) { file = m[1]; at = at || Number(m[2] || m[3]); }
    const full = path.isAbsolute(file) ? file : path.join(this.root(), file);
    try {
      const where = at ? { selection: new vscode.Range(at - 1, 0, at - 1, 0) } : {};
      await vscode.window.showTextDocument(vscode.Uri.file(full), { preview: true, viewColumn: this.tab && this.tab.active ? vscode.ViewColumn.One : undefined, ...where });
    } catch { vscode.window.showInformationMessage(`Can't open ${file}.`); }
  }

  virtual(file, text) {
    const query = crypto.createHash('sha1').update(text).digest('hex');
    this.texts.set(query, text);
    return vscode.Uri.from({ scheme: 'swax-diff', path: vscode.Uri.file(file).path, query });
  }

  /** What is in the file now, line endings aside; null when it is gone. */
  async now(file) {
    const doc = vscode.workspace.textDocuments.find((d) => d.uri.scheme === 'file' && d.uri.fsPath === vscode.Uri.file(file).fsPath);
    try { return (doc ? doc.getText() : await fs.readFile(file, 'utf8')).replace(/\r\n/g, '\n'); } catch { return null; }
  }

  async showDiff(file, before, after) {
    const live = (await this.now(file)) === after;        // the right side can be edited when it is the real file
    await vscode.commands.executeCommand('vscode.diff', this.virtual(file, before ?? ''), live ? vscode.Uri.file(file) : this.virtual(file, after),
      `${path.basename(file)} (${before === null ? 'new' : 'swax'})`, { preview: true, viewColumn: this.tab && this.tab.active ? vscode.ViewColumn.One : undefined });
  }

  /** A file that is not UTF-8 can't be written from here without breaking its letters: the user is told how it is done. */
  async otherLetters(file) {
    const raw = await fs.readFile(file).catch(() => null);
    if (!raw || isUtf8(raw)) return false;
    vscode.window.showInformationMessage(`${path.basename(file)} is not UTF-8 text, so it can't be undone from here. Type /changes revert ${path.basename(file)} to put it back exactly as it was.`);
    return true;
  }

  /** Puts a file back as it was before swax changed it, unless someone else has changed it since. */
  async undo(file) {
    const s = this.active, c = s && s.changes.get(file);
    if (!c) return;
    if (s.busy) { vscode.window.showInformationMessage('swax is still working. Stop it first, then undo.'); return; }
    if (await this.otherLetters(file)) return;
    const now = await this.now(file);
    const afterNorm = c.after == null ? '' : String(c.after).replace(/\r\n?/g, '\n');
    if ((now ?? '') !== afterNorm) {
      if (await vscode.window.showWarningMessage(`${path.basename(file)} has changed since swax edited it, so it was left alone.`, 'Show Diff')) await this.showDiff(file, c.before, now ?? '');
      return;
    }
    const uri = vscode.Uri.file(file);
    if (c.before === null) await vscode.workspace.fs.delete(uri, { useTrash: true });
    else {
      let text = c.before;
      const raw = now === null ? '' : await fs.readFile(file, 'utf8');
      if (raw.includes('\r\n')) text = withLineEnds(raw, text.replace(/\r\n?/g, '\n'));
      const doc = vscode.workspace.textDocuments.find((d) => d.uri.toString() === uri.toString());
      if (doc && doc.isDirty) await doc.save();
      await vscode.workspace.fs.writeFile(uri, Buffer.from(text));
    }
    s.changes.delete(file);
    s.add({ k: 'note', text: `Undid the changes to ${relative(s.root, file)}.` });
    this.refresh();
  }

  /** Puts only hunk `index` (1-based) of a file back as it was before swax changed it, keeping every other change. */
  async undoHunk(file, index) {
    const s = this.active, c = s && s.changes.get(file);
    if (!c) return;
    if (s.busy) { vscode.window.showInformationMessage('swax is still working. Stop it first, then undo.'); return; }
    if (await this.otherLetters(file)) return;
    const now = await this.now(file);
    const afterNorm = c.after == null ? '' : String(c.after).replace(/\r\n?/g, '\n');
    if ((now ?? '') !== afterNorm) {
      if (await vscode.window.showWarningMessage(`${path.basename(file)} has changed since swax edited it, so it was left alone.`, 'Show Diff')) await this.showDiff(file, c.before, now ?? '');
      return;
    }
    const n = Number(index), next = revertHunkText(c.before, c.after, n);
    if (next === null) return;
    const uri = vscode.Uri.file(file);
    if (c.before === null && next === '') {
      await vscode.workspace.fs.delete(uri, { useTrash: true });
    } else {
      let text = next;
      const raw = now === null ? '' : await fs.readFile(file, 'utf8');
      text = withLineEnds(raw, text);
      const doc = vscode.workspace.textDocuments.find((d) => d.uri.toString() === uri.toString());
      if (doc && doc.isDirty) await doc.save();
      await vscode.workspace.fs.writeFile(uri, Buffer.from(text));
    }
    const beforeNorm = c.before === null ? null : String(c.before).replace(/\r\n?/g, '\n');
    if ((beforeNorm ?? '') === next && (c.before !== null || !next)) s.changes.delete(file);
    else s.changes.set(file, { before: beforeNorm, after: next });
    s.add({ k: 'note', text: `Undid hunk #${n} in ${relative(s.root, file)}.` });
    this.refresh();
  }

  // ------------------------------------------------- messages from the panel ---

  /** Waits until the chat that is being opened is there. When it can't be opened, the user has already been told. */
  async there() { while (this.opening) await this.opening.catch(() => {}); }

  async receive(view, m) {
    const s = this.active, reply = (x) => view.web.postMessage(x);
    switch (m.t) {
      case 'ready':
        view.ready = true;
        reply({ t: 'log', log: s ? s.log : [] });
        reply({ t: 'state', state: this.state() });
        this.network.push();
        this.commands.push(reply);
        if (!s && !this.problem) await this.start();
        return;
      case 'send': await this.there(); await this.send(m); return;
      case 'command': await this.there(); await this.commands.run(m.line, m.columns); return;
      case 'commandStop': await this.commands.stop(m.id); return;
      case 'commandClose': this.commands.close(m.id); return;
      case 'stop': this.stop(); return;
      case 'new': await this.newChat(); return;
      case 'open': await this.open(m.id); return;
      case 'delete': await this.remove(m.id); return;
      case 'history': await this.history(); return;
      case 'models': reply({ t: 'models', ...(await this.client.request('_swax/models')) }); return;
      case 'files': reply({ t: 'files', typed: m.typed, names: await this.findFiles(m.typed) }); return;
      case 'answer': if (s) { s.answer(m.key, m.option, m.text); this.refresh(); } return;
      case 'unqueue': if (s && s.take(m.id)) this.refresh(); return;
      case 'editQueued': {
        const q = s && s.take(m.id);
        if (q) { this.refresh(); reply({ t: 'insert', ...draftOf([q]), focus: true }); }
        return;
      }
      case 'steer': if (s) await this.steer(s, m.id); return;
      case 'mode': await this.setMode(m.id); return;
      case 'network': await this.network.act(m, reply); return;
      case 'mask': await this.toggleMask(m.on); return;
      case 'context': {
        if (!s || !s.id || !this.client || !this.contextView) return;
        const view = await this.client.request('_swax/context', { sessionId: s.id }).catch((e) => { this.log.appendLine(`Context: ${e.message}`); return null; });
        if (view) { s.usage.used = view.used; s.usage.size = view.size; }
        reply({ t: 'context', chat: s.id, view }); if (view) this.refresh();
        return;
      }
      case 'maskView': if (s && s.id && this.client) reply({ t: 'maskView', view: await this.client.request('_swax/mask_view', { sessionId: s.id }) }); return;
      case 'maskFile': await this.checkMask(reply); return;
      case 'maskWords': await vscode.commands.executeCommand('workbench.action.openSettings', 'swax.maskWords'); return;
      case 'cache': await this.setCache(m.keep); return;
      case 'effort': await this.applyEffort(s, m.level); return;
      case 'sandbox': await this.showSandbox(s, { ...(m.where && { where: m.where }), ...(m.network !== undefined && { network: m.network }) }, reply); return;
      case 'computer': await this.toggleComputer(); return;
      case 'apps': await this.handleApps(m.params || { do: 'state' }, reply); return;
      case 'budget': await this.handleBudget(m.params || { do: 'state' }, reply); return;
      case 'memory': await this.handleMemory(m.params || { do: 'state' }, reply); return;
      case 'changes': await this.handleChanges(m.params || { do: 'state' }, reply); return;
      case 'gates': await this.handleGates(m.params || { do: 'state' }, reply); return;
      case 'add': await this.find.pick(m.what); return;
      case 'voice': await this.voice.act(m.what); return;
      case 'dropped': await this.find.dropped(m.name, m.data); return;
      case 'droppedFiles': await this.find.attach(m.uris.map((u) => vscode.Uri.parse(u)).filter((u) => u.scheme === 'file').map((u) => u.fsPath)); return;
      case 'cantAdd': vscode.window.showWarningMessage(`${m.name} was not added. ${m.why}`); return;
      case 'find': await this.find.open(m.text || ''); return;
      case 'findSetup': await this.findSetup(); return;
      case 'findPause': await this.find.pause(); return;
      case 'findOff': await this.find.turn(false); return;
      case 'model': await this.setModel(m.id); return;
      case 'compact': await this.compact(); return;
      case 'file': await this.openFile(m.name, m.line); return;
      case 'diff': await this.showDiff(m.path, m.old, m.new); return;
      case 'review': { const c = s && s.changes.get(m.path); if (c) await this.showDiff(m.path, c.before, c.after); return; }
      case 'undo': await this.undo(m.path); return;
      case 'undoHunk': await this.undoHunk(m.path, m.index); return;
      case 'keepFile': if (s) { s.changes.delete(m.path); if (this.client && this.changesAble && s.id) this.client.request('_swax/changes', { sessionId: s.id, do: 'keep_file', file: m.path }).catch(() => {}); this.refresh(); } return;
      case 'keep': if (s) { s.changes.clear(); if (this.client && this.changesAble && s.id) this.client.request('_swax/changes', { sessionId: s.id, do: 'keep_all' }).catch(() => {}); this.refresh(); } return;
      case 'insert': {
        const e = vscode.window.activeTextEditor || vscode.window.visibleTextEditors[0];
        if (e) await e.edit((b) => b.replace(e.selection, m.text)); else await vscode.window.showTextDocument(await vscode.workspace.openTextDocument({ content: m.text }));
        return;
      }
      case 'copy': await vscode.env.clipboard.writeText(m.text); return;
      case 'link': if (/^(https?:|mailto:)/i.test(m.href)) await vscode.env.openExternal(vscode.Uri.parse(m.href)); return;
      case 'setup': case 'provider': await this.providers.open(); return;
      case 'usedModel': await this.usedModel(); return;
      case 'retry': await this.restart(); return;
      case 'folder': await vscode.commands.executeCommand('workbench.action.files.openFolder'); return;
      case 'settings': await vscode.commands.executeCommand('workbench.action.openSettings', 'swax.'); return;
      case 'log': this.log.show(); return;
      default:
    }
  }

  setCache(keep) { return vscode.workspace.getConfiguration('swax').update('promptCache', keep || 'automatic', vscode.ConfigurationTarget.Global); }

  async findSetup() { if (this.find.info && this.find.info.installed) await this.find.turn(true); else await this.find.offer("Download Google's EmbeddingGemma 2?"); }

  /** `focus`: what the summary should keep, in the user's words. */
  async compact(focus = '') {
    const s = this.active;
    if (!s.log.some((e) => e.k === 'user')) { s.add({ k: 'note', text: 'Nothing to summarize yet.' }); return; }
    if (s.summarizing) return;                       // it is on the way, and the chat says so
    if (!s.busy) { s.summarizing = Date.now(); this.refresh(); }
    try {
      const r = await this.client.request('_swax/compact', { sessionId: s.id, text: focus });
      if (r.queued) { s.add({ k: 'note', text: 'swax summarizes older messages before its next step.' }); return; }
      s.usage.used = r.used; s.usage.size = r.size; s.summarizing = 0;
      if (r.note) s.add({ k: 'note', text: `Not summarized: ${r.note}.` });
    } catch (e) { s.summarizing = 0; throw e; } finally { this.refresh(); }
  }

  async usedModel() {
    const s = this.active, r = await this.client.request('_swax/model', { sessionId: s.id });
    s.add({ k: 'note', text: `Current Model: ${r.name}\nProvider: ${r.provider}` });
  }

  refreshApps() {
    if (!this.client || !this.appsAble) return;
    this.client.request('_swax/apps', { do: 'state' }).then((data) => {
      this.appsInfo = data;
      this.post({ t: 'apps', data });
      this.refresh();
      if (data.needs_onboarding && !this.appsOnboardPrompted && !this.problem) {
        this.appsOnboardPrompted = true;
        this.post({ t: 'show', what: 'apps', tab: 'discover', onboarding: true });
      }
    }).catch((e) => this.log.appendLine(`Apps: ${e.message}`));
  }

  async handleApps(params, reply) {
    if (!this.client || !this.appsAble) {
      reply({ t: 'apps', error: 'Update swax CLI to manage Authorized Apps.' });
      return;
    }
    try {
      const data = await this.client.request('_swax/apps', params);
      this.appsInfo = data;
      this.post({ t: 'apps', data, req: params.do || 'state' });
      this.refresh();
    } catch (e) {
      reply({ t: 'apps', error: e.message || String(e), req: params.do || 'state' });
    }
  }

  refreshBudget() {
    if (!this.client || !this.budgetAble) return;
    const s = this.active;
    const reqSid = s && s.id ? s.id : null;
    this.client.request('_swax/budget', { ...(reqSid ? { sessionId: reqSid } : {}), do: 'state' }).then((data) => {
      if (reqSid && this.active && this.active.id !== reqSid) return;
      this.budgetInfo = data;
      this.post({ t: 'budget', data, req: 'state' });
      this.refresh();
    }).catch((e) => this.log.appendLine(`Budget: ${e.message}`));
  }

  async handleBudget(params, reply) {
    if (!this.client || !this.budgetAble) {
      reply({ t: 'budget', error: 'Update swax CLI to manage Spending Caps & Smart Routing.' });
      return;
    }
    try {
      const s = this.active;
      const data = await this.client.request('_swax/budget', { ...(s && s.id ? { sessionId: s.id } : {}), ...params });
      this.budgetInfo = data;
      this.post({ t: 'budget', data, req: params.do || 'state' });
      this.refresh();
    } catch (e) {
      reply({ t: 'budget', error: e.message || String(e), req: params.do || 'state' });
    }
  }

  async handleMemory(params, reply) {
    if (!this.client || !this.memoryAble) {
      reply({ t: 'memory', error: 'Update swax CLI to manage Auto-Learned Memory.', req: params.do || 'state', rule: params.rule });
      return;
    }
    try {
      const s = this.active;
      const data = await this.client.request('_swax/memory', { ...(s && s.id ? { sessionId: s.id } : {}), cwd: this.folder || '', ...params });
      reply({ t: 'memory', data, req: params.do || 'state', rule: params.rule });
    } catch (e) {
      reply({ t: 'memory', error: e.message || String(e), req: params.do || 'state', rule: params.rule });
    }
  }

  async handleChanges(params, reply) {
    if (!this.client || !this.changesAble) {
      reply({ t: 'changes', error: 'Update swax CLI to review per-hunk changes.' });
      return;
    }
    try {
      const s = this.active;
      const data = await this.client.request('_swax/changes', { ...(s && s.id ? { sessionId: s.id } : {}), ...params });
      reply({ t: 'changes', data, req: params.do || 'state' });
    } catch (e) {
      reply({ t: 'changes', error: e.message || String(e), req: params.do || 'state' });
    }
  }

  async handleGates(params, reply) {
    if (!this.client || !this.gatesAble) {
      reply({ t: 'gates', error: 'Update swax CLI to manage Verification Gates.' });
      return;
    }
    try {
      const s = this.active;
      const data = await this.client.request('_swax/gates', { ...(s && s.id ? { sessionId: s.id } : {}), ...params });
      reply({ t: 'gates', data, req: params.do || 'state' });
    } catch (e) {
      reply({ t: 'gates', error: e.message || String(e), req: params.do || 'state' });
    }
  }

  async setMode(id) {
    const s = this.active;
    if (!s || id === s.mode) return;
    let every = false;
    if (id === 'yolo') {
      const here = 'Yes, in this chat', always = 'Yes, in every chat of this folder';
      const said = await this.choose(s, 'Give swax full access?', [here, always, 'No'],
        'It will edit files, run any command and use your apps without asking you first. It still asks before it sends, deletes or pays in an app. Safer: "Auto-edit", which still asks before commands.');
      if (said !== here && said !== always) { this.refresh(); return; }
      every = said === always;
    }
    await this.client.request('session/set_mode', { sessionId: s.id, modeId: id });
    s.mode = id;
    if (id === 'yolo') s.allowOpen();                             // what it was asking when the user said yes to everything
    await this.context.workspaceState.update('fullAccess', every || undefined);
    this.refresh();
  }

  /** Full access for every chat of this folder, once the user has chosen that. Kept by VS Code, not in the folder: a project can't ask for it. */
  async keepAccess(s) {
    if (!this.context.workspaceState.get('fullAccess') || s.mode === 'yolo' || !s.modes.some((m) => m.id === 'yolo')) return;
    await this.client.request('session/set_mode', { sessionId: s.id, modeId: 'yolo' });
    s.mode = 'yolo';
  }

  async setModel(id) {
    const s = this.active;
    if (!s) return;
    try {
      const r = await this.client.request('session/set_model', { sessionId: s.id, modelId: id });
      const now = (r._meta || {}).swax || {};
      if (s.model !== (now.id || id)) s.cache = s.effort = null;          // each model has its own
      s.model = now.id || id;
      s.models = [{ modelId: s.model, name: now.name || id }, ...s.models.filter((x) => x.modelId !== s.model)];
      if (now.fullName) s.add({ k: 'note', text: `Model changed to ${now.fullName} (${now.provider}).` });
      if (now.note) s.add({ k: 'note', text: now.note });                // it could not be saved, or the settings had a mistake
      this.refresh(); this.askEffort(s); this.refreshBudget();
    } catch (e) {
      if (e.code !== NO_KEY) throw e;
      if (await vscode.window.showInformationMessage(e.message, 'Set Up API Key')) await this.providers.open();
    }
  }

  async chooseModel(provider) { await this.show(); this.post({ t: 'show', what: 'models', find: provider }); }
}

let swax;
exports.Swax = Swax;            // for the tests
exports.activate = (context) => { swax = new Swax(context); return { swax }; };
exports.deactivate = () => {};
