'use strict';
// What the language servers of VS Code (Pylance, TypeScript, ...) say about a file that swax has just edited.
// swax asks after each edit, so that a wrong indentation or a name that does not exist is seen at once.
const vscode = require('vscode');
const fs = require('node:fs/promises');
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
    return { problems: found.slice(0, MOST).map((d) => ({ line: d.range.start.line + 1, kind: d.severity === S.Error ? 'error' : 'warning', text: String(d.message).split('\n')[0].slice(0, 240), from: String(d.source || '').slice(0, 40) })), more: Math.max(0, found.length - MOST) };
  }
}
module.exports = { Problems };
