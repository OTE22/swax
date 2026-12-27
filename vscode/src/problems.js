'use strict';
// What the language servers of VS Code (Pylance, TypeScript, ...) say about a file that swax has just edited.
// swax asks after each edit, so that a wrong indentation or a name that does not exist is seen at once.
const vscode = require('vscode');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');

// TypeScript and others only look at files that have a tab, so the file gets one in the background for a moment.
// Pylance only looks at files on the screen: for Python swax checks the names itself (swarm/tools/local.py).
const SILENT = new Set(['plaintext', 'markdown', 'log', 'csv', 'binary']);
/** A warning that is about code that can't work, not about its style. */
const BROKEN = /undefined|not defined|unbound|could not be resolved|unresolved|cannot find|can't find|attribute|no exported member|indent|unreachable/i;
const MOST = 8, sleep = (ms) => new Promise((r) => setTimeout(r, ms)), plain = (s) => String(s).replace(/^\uFEFF/, '').replace(/\r\n/g, '\n');

class Problems {
  /** `quiet`: how long nothing new must come; `reload`: for VS Code to see the new text; `first`: for the first word of a server, `start`: when it has to be started. */
  constructor({ quiet = 600, reload = 1500, first = 2500, start = 7000, whole = 9000 } = {}) {
    Object.assign(this, { quiet, reload, first, start, whole }); this.heard = new Map();
    this.lays = new Set(); this.waited = new Map();           // languages with a formatter, and how often there was none
    this.speaks = new Set(); this.quietFor = new Map();       // languages with a server, and how often others said nothing
  }
  listen() {
    return vscode.languages.onDidChangeDiagnostics((e) => {
      if (this.heard.size > 2000) this.heard.clear();
      for (const uri of e.uris) this.heard.set(uri.toString(), Date.now());
    });
  }

  /** `file` was written at `since` (ms). Only what was found after that counts: older words are about the older text. */
  async of(file, since, folder) {
    const none = { problems: [], more: 0 }, inside = path.relative(folder, file);
    if (!inside || inside.startsWith('..') || path.isAbsolute(inside)) return none;
    const end = Date.now() + this.whole, uri = vscode.Uri.file(file), key = uri.toString();
    const doc = await vscode.workspace.openTextDocument(uri);
    if (SILENT.has(doc.languageId)) return none;
    if (doc.languageId === 'python' && !vscode.window.visibleTextEditors.some((e) => e.document === doc)) return none;
    if (!this.speaks.has(doc.languageId) && (this.quietFor.get(doc.languageId) || 0) >= 3) return none;       // no server for it: don't wait each time
    const text = plain(await fs.readFile(file, 'utf8')), until = Date.now() + this.reload;
    while (plain(doc.getText()) !== text) {
      if (doc.isDirty || Date.now() > until) return none;                    // the person is typing in it, or VS Code has not seen it yet
      await sleep(50);
    }
    const mine = !this.tab(key);
    if (mine) await vscode.commands.executeCommand('vscode.open', uri, { background: true, preserveFocus: true, preview: false });
    try { return await this.found(uri, key, since, end, doc.languageId, none); }
    finally {
      const tab = mine && this.tab(key);
      if (tab && !tab.isActive) await vscode.window.tabGroups.close(tab, true);         // unless the person looks at it now
    }
  }

  tab(key) { return vscode.window.tabGroups.all.flatMap((g) => g.tabs).find((t) => t.input && t.input.uri && t.input.uri.toString() === key); }

  async found(uri, key, since, end, language, none) {
    const wait = Date.now() + (this.speaks.has(language) || this.quietFor.has(language) ? this.first : this.start);
    while (!(this.heard.get(key) >= since)) {
      if (Date.now() > wait) { this.quietFor.set(language, (this.quietFor.get(language) || 0) + 1); return none; }
      await sleep(50);
    }
    this.speaks.add(language);
    while (Date.now() - this.heard.get(key) < this.quiet && Date.now() < end) await sleep(50);
    const S = vscode.DiagnosticSeverity;
    const code = (d) => String(d.code && typeof d.code === 'object' ? d.code.value : d.code ?? '');
    const found = vscode.languages.getDiagnostics(uri)
      .filter((d) => d.severity === S.Error || (d.severity === S.Warning && BROKEN.test(`${code(d)} ${d.message}`)))
      .sort((a, b) => a.severity - b.severity || a.range.start.line - b.range.start.line);
    return { problems: found.slice(0, MOST).map((d) => ({ line: d.range.start.line + 1, kind: d.severity === S.Error ? 'error' : 'warning', code: code(d).slice(0, 60), text: String(d.message).split('\n')[0].slice(0, 240), from: String(d.source || '').slice(0, 40) })), more: Math.max(0, found.length - MOST), heard: true };
  }

  /** `text` of `file` as the formatter of VS Code writes it, all of it or only the `lines` ([from, to], the first is 0). null: there is none for it. */
  async tidy(file, text, lines, options, folder) {
    const inside = path.relative(folder, file), apart = {};
    if (!inside || inside.startsWith('..') || path.isAbsolute(inside)) return null;
    try { return await this._tidy(file, text, lines, options, apart); } finally { if (apart.folder) await fs.rm(apart.folder, { recursive: true, force: true }).catch(() => {}); }
  }

  /** `text` as a document, when it is not what is in the file. On the disk for a moment: VS Code keeps a document without a file as unsaved work, and shows it after the next start. */
  async _apart(file, text, language, apart) {
    apart.folder = await fs.mkdtemp(path.join(os.tmpdir(), 'swax-layout-'));
    const copy = path.join(apart.folder, path.basename(file));
    await fs.writeFile(copy, text, { mode: 0o600 });
    const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(copy));
    return doc.languageId === language ? doc : vscode.languages.setTextDocumentLanguage(doc, language);
  }

  async _tidy(file, text, lines, options, apart) {
    let doc = await vscode.workspace.openTextDocument(vscode.Uri.file(file));
    if (SILENT.has(doc.languageId)) return null;
    const until = Date.now() + (doc.isDirty ? 0 : this.reload);
    while (plain(doc.getText()) !== text && Date.now() < until && plain(await fs.readFile(file, 'utf8')) === text) await sleep(50);
    if (plain(doc.getText()) !== text) doc = await this._apart(file, text, doc.languageId, apart);         // the file as it was, or a person is typing in it
    const how = { tabSize: Number(options.tabSize) || 4, insertSpaces: options.insertSpaces !== false }, run = vscode.commands.executeCommand;
    const once = async () => {
      if (!lines) return (await run('vscode.executeFormatDocumentProvider', doc.uri, how)) || [];
      const all = [];
      for (const [a, b] of lines) {
        const last = Math.min(b, doc.lineCount - 1);
        all.push(...((await run('vscode.executeFormatRangeProvider', doc.uri, new vscode.Range(a, 0, last, doc.lineAt(last).text.length), how)) || []));
      }
      return all;
    };
    // VS Code says nothing when all is in order, but also when there is no formatter, or when it is still starting: the first files of a language wait for it.
    const language = doc.languageId, tries = this.waited.get(language) || 0, end0 = Date.now() + (this.lays.has(language) || tries >= 2 ? 0 : this.start);
    let edits = await once();
    while (!edits.length && Date.now() < end0) { await sleep(300); edits = await once(); }
    if (edits.length) this.lays.add(language);
    else if (this.lays.has(language)) return text;
    else { this.waited.set(language, tries + 1); return null; }
    let out = doc.getText(), end = out.length + 1;
    for (const [from, to, now] of edits.map((e) => [doc.offsetAt(e.range.start), doc.offsetAt(e.range.end), e.newText]).sort((x, y) => y[0] - x[0] || y[1] - x[1])) {
      if (to > end) continue;                                                 // two parts wanted the same place
      out = out.slice(0, from) + now + out.slice(to); end = from;
    }
    return plain(out);
  }
}
module.exports = { Problems };
