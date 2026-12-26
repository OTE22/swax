// Adding things to a message with +, and search by meaning: everything added and the whole project in one space.
'use strict';
const vscode = require('vscode');
const crypto = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const { aboutMedia, kindOf, relative } = require('./text.js');

const PICTURES = ['png', 'jpg', 'jpeg', 'gif', 'webp'];
const RECORDINGS = ['wav', 'mp3', 'm4a', 'ogg', 'opus', 'flac', 'aac', 'wma', 'amr', 'mp4', 'mov', 'mkv', 'webm', 'avi', 'm4v', '3gp'];
const KINDS = [['code', 'Code', 'code'], ['text', 'Texts', 'book'], ['chat', 'Earlier chats', 'comment-discussion'], ['image', 'Pictures', 'file-media'], ['sound', 'Sound', 'unmute'], ['video', 'Videos', 'device-camera-video']];
const DATABASES = ['db', 'sqlite', 'sqlite3', 'db3'], OFFICE = ['docx', 'docm', 'xlsx', 'xlsm', 'pptx', 'pptm', 'pdf', 'doc', 'xls', 'ppt', 'rtf', 'odt', 'ods', 'odp'];
const typeOf = (name) => name.split('.').pop().toLowerCase();
const MAX_PICTURE = 8e6, MAX_TEXT = 100000;
const WHAT = 'With it, swax finds code, chats, pictures, voice and video by what they are about. It runs only on this computer.';
const clock = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
const mb = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(n / 1e6))} MB`);

/** The text of a file, or null when it is something else. Excel on Windows saves CSV in the old Arabic or Western letters. */
function decode(bytes, name = '') {
  const wide = bytes[0] === 0xff && bytes[1] === 0xfe;
  if (!wide && bytes.includes(0)) return null;
  try { return new TextDecoder(wide ? 'utf-16le' : 'utf-8', { fatal: true }).decode(bytes); } catch { if (wide || !/\.(csv|tsv|txt)$/i.test(name)) return null; }
  const arabic = new TextDecoder('windows-1256').decode(bytes), count = (r) => (arabic.match(r) || []).length;
  return count(/[\u0621-\u064a]{2,}/g) > count(/[a-z][^\x00-\x7f]|[^\x00-\x7f][a-z]/gi) ? arabic : new TextDecoder('windows-1252').decode(bytes);
}

/** One line for the list of results: {label, description, detail}. */
function describe(hit, icon) {
  const name = hit.name.replace(/^added:/, '').replace(/^chat:/, ''), short = name.split('/').pop(), folder = name.slice(0, -short.length - 1);
  const where = hit.kind === 'chat' ? `message ${hit.a}` : hit.kind === 'sound' || hit.kind === 'video' ? `at ${clock(hit.a)}` : hit.kind === 'image' ? '' : `line ${hit.a}`;
  const text = (hit.text || '').replace(/^User: /, hit.kind === 'chat' ? '' : 'User: ').replace(/\s+/g, ' ').trim();
  return { label: `$(${icon}) ${hit.kind === 'chat' ? text.slice(0, 70) || name : short}`, description: [where, hit.kind === 'chat' ? '' : folder, hit.name.startsWith('added:') ? 'added by you' : ''].filter(Boolean).join('  ·  '),
    detail: hit.kind === 'chat' ? undefined : text.slice(0, 160) || undefined };
}

class Find {
  constructor(swax) { this.swax = swax; this.able = false; this.info = null; this.reading = []; this.progress = null; }

  ask(request) {
    if (!this.swax.client) throw new Error('swax is not running.');
    return this.swax.client.request('_swax/find', { cwd: this.swax.folder, ...request });
  }

  /** After swax has started. */
  async begin(able) {
    this.able = able; this.info = null;
    if (!able) return;
    this.info = await this.ask({ do: 'state' });
    this.swax.refresh();
    if (this.info.wanted) await this.download('', true);
    else if (!this.info.installed && !this.info.downloading && !this.info.offered) {
      await this.ask({ do: 'offered' });
      this.info.offered = true;
      this.offer("Do you want to download Google's EmbeddingGemma 2?").catch((e) => this.swax.fail(e));
    }
  }
  ended() { this.able = false; this.info = null; this.reading = []; this.heard({}); }

  state() {
    const i = this.info || {};
    return { able: this.able, on: Boolean(i.on), installed: Boolean(i.installed), downloading: Boolean(i.downloading), part: i.part || 0, text: i.text || '', size: i.needed ? mb(i.needed) : '', reading: this.reading };
  }

  // -------------------------------------------------------------- the download ---

  /** Asks before anything is downloaded. */
  async offer(question) {
    const i = this.info || {}, small = i.free < i.needed;
    const yes = await vscode.window.showInformationMessage(
      `${question} ${WHAT} It needs ${mb(i.needed)}${small ? `, and the drive of ${i.home} has only ${mb(i.free)} free, so choose a folder on another drive` : ` in ${i.home}`}.`,
      ...(small ? ['Choose Folder…', 'Not Now'] : ['Download', 'Choose Folder…', 'Not Now']));
    if (yes === 'Download') await this.download();
    else if (yes === 'Choose Folder…') {
      const at = await vscode.window.showOpenDialog({ canSelectFolders: true, canSelectFiles: false, openLabel: 'Download Here', title: 'A folder for the search model' });
      if (at && at[0]) await this.download(path.basename(at[0].fsPath).toLowerCase().startsWith('swax') ? at[0].fsPath : path.join(at[0].fsPath, 'swax-search'));
    }
  }

  async download(folder = '', again = false) {
    this.info = await this.ask({ do: 'setup', folder });
    this.quiet = again;
    this.swax.refresh();
    if (this.progress) return;
    vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: 'swax search', cancellable: true }, (progress, token) => new Promise((done) => {
      let before = 0;
      this.progress = { done, say: (i) => { const now = 100 * (i.part || 0); progress.report({ message: i.text, increment: Math.max(0, now - before) }); before = Math.max(before, now); } };
      token.onCancellationRequested(() => { this.pause().catch((e) => this.swax.fail(e)); });
    }));
  }
  async pause() {
    this.paused = true;
    await this.ask({ do: 'stop' });
    vscode.window.showInformationMessage('The download is paused. The + in the chat goes on with it.');
  }

  /** News of the download, or nothing when swax has ended. */
  heard(news) {
    if (news.home) this.info = news;
    this.swax.refresh();
    if (this.progress && news.downloading) { this.progress.say(news); return; }
    if (!this.progress) return;
    this.progress.done(); this.progress = null;
    const paused = this.paused; this.paused = false;
    if (news.problem) { if (!paused && !(this.quiet && /Another swax/.test(news.problem))) vscode.window.showWarningMessage(`swax search: ${news.problem}`, 'Try Again').then((x) => x && this.download().catch((e) => this.swax.fail(e))); }
    else if (news.on) vscode.window.showInformationMessage('Search by meaning is ready.', 'Try It').then((x) => x && this.open().catch((e) => this.swax.fail(e)));
  }

  /** True when the search can be used. Otherwise it says why, and what to do. */
  async ready(why) {
    if (!this.able) { vscode.window.showInformationMessage(`${why} This swax is too old for it. Update it: npm install -g @ote22/swax`); return false; }
    if (this.info.on) return true;
    if (this.info.downloading) vscode.window.showInformationMessage(`${why} It is still being downloaded (${Math.round(100 * this.info.part)}%).`);
    else if (!this.info.installed) await this.offer(`${why} Do you want to download it?`);
    else if (await vscode.window.showInformationMessage(`${why} It is turned off.`, 'Turn On')) { await this.turn(true); return this.info.on; }
    return false;
  }
  async turn(on) { this.info = await this.ask({ do: on ? 'on' : 'off' }); this.swax.refresh(); }

  // ------------------------------------------------------------ the + button ---

  async pick(what) {
    const filters = what === 'image' ? { Pictures: PICTURES } : what === 'media' ? { 'Voice and video': RECORDINGS } : undefined;
    if (what === 'media' && !await this.ready('swax uses the search by meaning for voice and video.')) return;
    const found = await vscode.window.showOpenDialog({ canSelectMany: true, openLabel: 'Add', title: 'Add to your message', filters, defaultUri: vscode.Uri.file(this.swax.root()) });
    if (found) await this.attach(found.map((u) => u.fsPath));
  }

  /** Something dropped or pasted into the chat. The panel sees what is in it, but not where it is. */
  async dropped(name, data) {
    const folder = path.join(this.swax.context.globalStorageUri.fsPath, 'swax-added', crypto.randomBytes(6).toString('hex'));
    const file = path.join(folder, path.basename(String(name)).replace(/[<>:"/\\|?*\x00-\x1f]/g, '-').replace(/^\.+$/, '') || 'file');
    await fs.mkdir(folder, { recursive: true });
    try {
      await fs.writeFile(file, Buffer.from(data));
      await this.attach([file], true);
    } finally { await fs.rm(folder, { recursive: true, force: true }); }
  }

  /** Puts files into the message box, and into the space that swax searches. */
  async attach(files, copy = false) {
    for (const file of files.slice(0, 20)) {
      const name = path.basename(file), entry = { name };
      this.reading = [...this.reading, entry]; this.swax.refresh();
      try {
        this.swax.post({ t: 'insert', text: '', focus: true, add: true, ...await this.read(file, name, copy) });
        if (this.swax.masking && this.swax.maskViews && !['image', 'sound', 'video'].includes(kindOf(name))) this.swax.post({ t: 'maskChecked', file: await this.swax.previewMask(file) });
      } catch (e) {
        vscode.window.showWarningMessage(`${name} was not added. ${e.message}`);
      } finally { this.reading = this.reading.filter((x) => x !== entry); this.swax.refresh(); }
    }
    if (files.length > 20) vscode.window.showInformationMessage('Only the first 20 files were added.');
  }

  async read(file, name, copy) {
    const about = await fs.stat(file), kind = kindOf(name), inside = relative(this.swax.root(), file), mine = !copy && !path.isAbsolute(inside);
    if (about.isDirectory()) throw new Error('It is a folder. Add the files in it, or mention the folder in your message.');
    if (kind === 'sound' || kind === 'video') {
      if (!await this.ready('swax uses the search by meaning for voice and video.')) throw new Error('It needs the search by meaning.');
      const at = mine ? inside : (await this.ask({ do: 'add', path: file, name })).path;
      return { files: [{ name, kind, file: { uri: at, text: aboutMedia(name, at, kind) } }] };
    }
    if (kind === 'image') {
      if (about.size > MAX_PICTURE) throw new Error('Pictures can be up to 8 MB.');
      const type = { jpg: 'jpeg' }[name.split('.').pop().toLowerCase()] || name.split('.').pop().toLowerCase();
      return { images: [{ name, data: `data:image/${type};base64,${(await fs.readFile(file)).toString('base64')}` }] };
    }
    if (mine) return { text: `@${/\s/.test(inside) ? `"${inside}"` : inside} ` };
    if (this.swax.documents ? [...DATABASES, ...OFFICE].includes(typeOf(name)) : this.swax.maskViews && DATABASES.includes(typeOf(name))) {
      if (about.size > 5e7) throw new Error('Documents and databases can be up to 50 MB.');
      const { text } = await this.swax.client.request('_swax/mask_view', { sessionId: this.swax.active.id, path: file, read: true });
      return { files: [{ name, kind: 'code', file: { uri: copy ? name : file, text } }] };
    }
    if (about.size > 5e6) throw new Error('Texts can be up to 5 MB.');
    const text = decode(await fs.readFile(file), name);
    if (text === null) throw new Error('swax can read texts, code, CSV, JSON, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), PDF, SQLite databases, pictures, sound and video.');
    const long = text.length > MAX_TEXT;
    if (this.info && this.info.on) { const kept = this.keep(file, name); if (copy) await kept; }
    return { files: [{ name, kind: 'code', file: { uri: copy ? name : file, text: long ? `${text.slice(0, MAX_TEXT)}\n[Cut here: ${text.length - MAX_TEXT} more characters. search_meaning finds the rest if the search is on.]` : text } }] };
  }

  /** Also into the space, if there is one. The message doesn't depend on it. */
  async keep(file, name) {
    if (!this.info || !this.info.on) return;
    try { await this.ask({ do: 'add', path: file, name }); } catch (e) { this.swax.log.appendLine(`Search: ${name}: ${e.message}`); }
  }

  // -------------------------------------------------------------- searching ---

  async open(text = '') {
    if (!await this.ready('Search by meaning finds things by what they are about.')) return;
    const p = vscode.window.createQuickPick(), byFile = { iconPath: new vscode.ThemeIcon('file-media'), tooltip: 'Search with a picture, a recording or a video' };
    p.title = 'Search by meaning'; p.placeholder = 'Describe what you are looking for, in any language'; p.value = text; p.buttons = [byFile]; p.matchOnDescription = p.matchOnDetail = true;
    let turn = 0, timer = 0;
    const run = async (request, again = 0) => {
      const mine = ++turn;
      p.busy = true;
      try {
        const r = await this.ask({ do: 'search', limit: 6, wait: again ? 3 : 1, ...request });
        if (mine !== turn) return;
        const items = [];
        const nearest = ([kind]) => Math.max(0, ...(r.hits[kind] || []).map((hit) => hit.score));
        for (const [kind, title, icon] of [...KINDS].sort((a, b) => nearest(b) - nearest(a))) {
          const hits = r.hits[kind] || [];
          if (hits.length) items.push({ label: title, kind: vscode.QuickPickItemKind.Separator }, ...hits.map((hit) => ({ ...describe(hit, icon), alwaysShow: true, hit })));
        }
        if (r.left) items.unshift({ label: `$(loading~spin) Reading the project: ${r.left} files left`, detail: 'Only the first time. The results get better while it reads.', alwaysShow: true });
        p.items = items.length ? items : [{ label: 'Nothing found', alwaysShow: true }];
        if (r.left && again < 200) { timer = setTimeout(() => run(request, again + 1), 1500); return; }
      } catch (e) { if (mine === turn) p.items = [{ label: `$(warning) ${e.message}`, alwaysShow: true }]; }
      if (mine === turn) p.busy = false;
    };
    const typed = (value) => { clearTimeout(timer); if (value.trim()) timer = setTimeout(() => run({ text: value }), 350); else { turn += 1; p.busy = false; p.items = []; } };
    p.onDidChangeValue(typed);
    p.onDidTriggerButton(async () => {
      p.ignoreFocusOut = true;
      const at = await vscode.window.showOpenDialog({ openLabel: 'Search With This', filters: { 'Pictures, voice and video': [...PICTURES, ...RECORDINGS] } });
      p.ignoreFocusOut = false;
      if (!at || !at[0]) return;
      p.busy = true; p.placeholder = `Like ${path.basename(at[0].fsPath)}`; p.value = '';
      try {
        const inside = relative(this.swax.root(), at[0].fsPath);
        await run({ file: path.isAbsolute(inside) ? (await this.ask({ do: 'add', path: at[0].fsPath })).path : inside });
      } catch (e) { p.busy = false; p.items = [{ label: `$(warning) ${e.message}`, alwaysShow: true }]; }
    });
    p.onDidAccept(() => { const it = p.selectedItems[0]; if (it && it.hit) { p.hide(); this.show(it.hit).catch((e) => this.swax.fail(e)); } });
    p.onDidHide(() => { turn += 1; clearTimeout(timer); p.dispose(); });
    p.show();
    if (text) typed(text);
  }

  async show(hit) {
    if (hit.kind === 'chat') { await this.swax.show(); await this.swax.open(hit.name.replace(/^chat:/, '')); return; }
    if (hit.kind === 'code' || hit.kind === 'text') { await this.swax.openFile(hit.path, hit.a); return; }
    await vscode.commands.executeCommand('vscode.open', vscode.Uri.file(hit.path));
    if (hit.kind !== 'image' && hit.a) vscode.window.setStatusBarMessage(`swax: it is at ${clock(hit.a)}`, 15000);
  }
}

module.exports = { Find, READABLE: ['csv', 'tsv', 'json', ...DATABASES, ...OFFICE.slice(0, 7)], decode, describe };
