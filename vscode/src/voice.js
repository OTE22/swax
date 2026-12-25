// The microphone button. swax records, because the panel of an extension may not use the microphone, and a small model on
// this computer turns it into text, which goes into the message box.
'use strict';
const vscode = require('vscode');
const path = require('node:path');

const mb = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(n / 1e6))} MB`);

class Voice {
  constructor(swax) { this.swax = swax; this.reset(); this.progress = null; }
  reset() { this.able = false; this.info = null; this.phase = ''; this.since = 0; this.want = ''; }

  ask(request) {
    if (!this.swax.client) throw new Error('swax is not running.');
    return this.swax.client.request('_swax/voice', { language: vscode.workspace.getConfiguration('swax').get('voiceLanguage') || '', ...request });
  }

  /** After swax has started. */
  async begin(able) {
    this.reset(); this.able = able;
    if (able) this.info = await this.ask({ do: 'state' });
    this.swax.refresh();
  }
  ended() { this.reset(); this.close(); }

  state() {
    const i = this.info || {};
    return { able: this.able, ready: Boolean(i.chosen), phase: this.phase, since: this.since, downloading: Boolean(i.downloading), part: i.part || 0 };
  }
  go(phase) { this.phase = phase; this.swax.refresh(); }

  // -------------------------------------------------------------- speaking ---

  press() { return this.act(this.phase === 'recording' ? 'finish' : 'start'); }

  /** 'start', 'finish' or 'cancel'. A quick finish or cancel while the microphone is still starting is done as soon as it has. */
  async act(what) {
    if (what === 'start') { if (!this.phase) await this.start(); return; }
    if (this.phase === 'starting') this.want = what;
    else if (this.phase === 'recording') await (what === 'finish' ? this.finish() : this.cancel());
  }

  async start() {
    if (!await this.ready()) return;
    const client = this.swax.client;
    this.want = ''; this.go('starting');
    try {
      await this.ask({ do: 'record' });
      if (this.swax.client !== client) return;
      this.since = Date.now(); this.go('recording');
    } catch (e) { this.go(''); vscode.window.showWarningMessage(`swax: ${e.message}`); return; }
    if (this.want) await this.act(this.want);
  }

  async finish() {
    const client = this.swax.client;
    this.go('writing');
    try {
      const r = await this.ask({ do: 'finish' });
      if (r.text) this.swax.post({ t: 'insert', spoken: true, text: r.text });
      else if (!r.heard && r.seconds > 0.5) vscode.window.showWarningMessage('swax heard nothing. Is the right microphone chosen in the system settings, and is it on?');
      if (r.full) vscode.window.showInformationMessage('A recording can be 10 minutes long. The rest was left out.');
    } catch (e) { vscode.window.showWarningMessage(`swax: ${e.message}`); }
    if (this.swax.client === client) this.go('');
  }

  async cancel() {
    this.go('');
    await this.ask({ do: 'cancel' });
  }

  // -------------------------------------------------------------- the model ---

  async ready() {
    if (!this.able) { vscode.window.showInformationMessage('This swax is too old for speaking. Update it: npm install -g @ote22/swax'); return false; }
    if (!this.info) this.info = await this.ask({ do: 'state' });
    if (this.info.chosen) return true;
    if (this.info.downloading) vscode.window.showInformationMessage(`The speech model is still being downloaded (${Math.round(100 * this.info.part)}%).`);
    else await this.offer();
    return false;
  }

  /** Asks before anything is downloaded, and which model. */
  async offer() {
    const i = this.info;
    const pick = await vscode.window.showQuickPick(i.models.map((m) => ({ label: m.title, description: m.ready ? 'Downloaded' : mb(m.needed), detail: m.about, model: m })), {
      title: 'Speak instead of typing', placeHolder: 'Choose a speech model. It is downloaded once and runs only on this computer', ignoreFocusOut: true,
    });
    if (!pick) return;
    if (pick.model.ready || i.free > pick.model.needed) { await this.download(pick.model.name); return; }
    if (!await vscode.window.showWarningMessage(`${pick.label} needs ${mb(pick.model.needed)}, and the drive of ${i.home} has only ${mb(i.free)} free.`, 'Choose Folder…')) return;
    const at = await vscode.window.showOpenDialog({ canSelectFolders: true, canSelectFiles: false, openLabel: 'Download Here', title: 'A folder for the speech model' });
    if (at && at[0]) await this.download(pick.model.name, path.join(at[0].fsPath, 'swax-voice'));
  }

  async download(model, folder = '') {
    this.info = await this.ask({ do: 'setup', model, folder });
    this.swax.refresh();
    if (this.progress || !this.info.downloading) return;
    vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: 'swax voice', cancellable: true }, (progress, token) => new Promise((done) => {
      let before = 0;
      this.progress = { done, say: (i) => { const now = 100 * (i.part || 0); progress.report({ message: i.text, increment: Math.max(0, now - before) }); before = Math.max(before, now); } };
      token.onCancellationRequested(() => { this.paused = true; this.ask({ do: 'stop' }).catch((e) => this.swax.fail(e)); });
    }));
  }
  close() { if (this.progress) { this.progress.done(); this.progress = null; } }

  /** News of the download. */
  heard(news) {
    this.info = news;
    this.swax.refresh();
    if (news.downloading) { if (this.progress) this.progress.say(news); return; }
    this.close();
    const paused = this.paused; this.paused = false;
    if (paused) vscode.window.showInformationMessage('The download is paused. The microphone button goes on with it.');
    else if (news.problem) vscode.window.showWarningMessage(`swax voice: ${news.problem}`, 'Try Again').then((x) => x && this.download(news.model).catch((e) => this.swax.fail(e)));
    else if (news.chosen) vscode.window.showInformationMessage('Speaking is ready. Click the microphone below the message box, or hold it while you speak.');
  }
}

module.exports = { Voice };
