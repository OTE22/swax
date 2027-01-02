// The services that run the models, with VS Code's own lists and input boxes: connect, test, renew, switch off, remove.
// A key goes from a password box straight to swax, which keeps it in the computer's key store. It is not kept or logged here.
'use strict';
const vscode = require('vscode');

const OLD_SWAX = -32601;                // the installed swax does not know _swax/provider yet
const ICONS = { connected: 'pass-filled', 'not tested': 'circle-outline', 'not configured': 'add', disabled: 'circle-slash', 'rate limited': 'watch' };
const words = (state) => state[0].toUpperCase() + state.slice(1);

/** A program that runs models for its owner (Ollama, LM Studio, ...): it has an address and needs no key. */
const own = (p) => p.address !== null && !p.needsKey;
/** What is wrong with an address, "" if nothing. swax adds http://, the port and /v1 itself where they are missing, for programs of one's own. */
const badAddress = (p, v) => (/^https?:\/\/[^\s/]\S*$/i.test(v.trim()) || (own(p) && /^[\w.-]+(:\d+)?(\/\S*)?$|^\[[\da-f:]+\](:\d+)?(\/\S*)?$/i.test(v.trim())) ? '' : own(p) ? 'For example: 192.168.1.50 or http://localhost:11434' : 'An address starts with http:// or https://');

/** What can be done with a provider, best first: [action, label, detail]. */
function actions(p) {
  if (p.canStart) return [['start', '$(play) Start it', 'It is installed on this computer, but not running'], ['connect', '$(edit) Use one on another computer', 'Give its address'], ['disable', '$(circle-slash) Turn off', '']];
  if (p.state === 'disabled') return [['enable', '$(play) Turn on', ''], ['disconnect', '$(trash) Remove', '']];
  if (!p.ready && p.state === 'not configured') return [['connect', '$(key) Connect', '']];
  return [        // its programs run where the address says: on this computer or on another one
    p.ready && ['models', '$(list-unordered) Choose a model', ''], ['test', '$(beaker) Test the connection', ''], ['refresh', '$(refresh) Get the list of models again', ''],
    ['usage', '$(graph) Show credits or balance', ''],
    p.needsKey ? ['connect', '$(key) Replace the API key', ''] : p.address !== null && ['connect', '$(edit) Change the address', ''],
    ['disable', '$(circle-slash) Turn off', 'swax keeps the key but does not use it'],
    p.saved && ['disconnect', '$(trash) Remove', 'Deletes the saved key and address'],
  ].filter(Boolean);
}

class Providers {
  /** `host`: the extension: client, setup(), chooseModel(provider). */
  constructor(host) { this.host = host; }

  ask(params) { return this.host.client.request('_swax/provider', params); }

  async open() {
    if (!this.host.client) { this.host.setup(); return; }
    let all;
    try { all = (await this.ask({ do: 'list' })).providers; } catch (e) {
      if (e.code !== OLD_SWAX) throw e;
      this.host.setup(); return;
    }
    const row = (p) => ({ p, label: `$(${ICONS[p.state] || 'warning'}) ${p.name}`, description: words(p.state) + (p.detail ? ` (${p.detail})` : ''), detail: p.about });
    const [mine, others] = [all.filter((p) => p.state !== 'not configured'), all.filter((p) => p.state === 'not configured')];
    const line = (label) => ({ label, kind: vscode.QuickPickItemKind.Separator });
    const picked = await vscode.window.showQuickPick([line('Yours'), ...mine.map(row), line('Add a provider'), ...others.map(row)],
      { title: 'Model providers', placeHolder: 'Choose a provider', matchOnDescription: true, matchOnDetail: true });
    if (picked) await this.manage(picked.p);
  }

  /** For "/provider <act> <name>". false: there is no such provider. */
  async act(act, name) {
    const all = (await this.ask({ do: 'list' })).providers, named = all.filter((p) => p.name.toLowerCase().startsWith(name));
    const p = all.find((x) => x.id === name || x.name.toLowerCase() === name) || (named.length === 1 ? named[0] : null);
    if (!p) return false;
    if (act === 'connect') await this.connect(p); else if (act === 'disconnect') await this.remove(p); else await this.run(p, { do: act });
    return true;
  }

  async remove(p) {
    const yes = await vscode.window.showWarningMessage(`Remove ${p.name}?`, { modal: true, detail: 'This deletes its saved key and address on this computer. A key in a .env file stays.' }, 'Remove');
    if (yes) await this.run(p, { do: 'disconnect' });
  }

  async manage(p) {
    const can = actions(p);
    const picked = can.length === 1 ? { act: can[0][0] } : await vscode.window.showQuickPick(can.map(([act, label, detail]) => ({ act, label, detail })), { title: p.name, placeHolder: words(p.state) });
    if (!picked) return;
    if (picked.act === 'models') { this.host.chooseModel(p.name); return; }
    if (picked.act === 'connect') { await this.connect(p); return; }
    if (picked.act === 'disconnect') { await this.remove(p); return; }
    await this.run(p, { do: picked.act });
  }

  async connect(p) {
    let address, key;
    if (p.address !== null) {
      address = await vscode.window.showInputBox({ title: `${p.name}: address`, value: p.address, ignoreFocusOut: true, prompt: own(p) ? 'For one on another computer its name or IP is enough, for example 192.168.1.50. Use plain http only in a network you trust.' : '', validateInput: (v) => badAddress(p, v) });
      if (address === undefined) return;
    }
    if (p.needsKey) {
      key = await vscode.window.showInputBox({ title: `${p.name}: API key`, password: true, ignoreFocusOut: true, prompt: p.keyUrl ? `Get one at ${p.keyUrl}. It is kept in your computer's key store.` : "It is kept in your computer's key store.",
        placeHolder: p.hasKey ? 'Leave empty to keep the present key' : 'Paste the key', validateInput: (v) => (v.trim() || p.hasKey ? '' : 'A key is needed') });
      if (key === undefined) return;
    }
    await this.run(p, { do: 'connect', key: (key || '').trim(), address: (address || '').trim() });
  }

  async run(p, params) {
    const call = (more) => vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: `${p.name}…` }, () => this.ask({ ...params, id: p.id, ...more }));
    let r = await call({});
    if (r.ask) {                        // only an answer of a model proves this key
      if (!r.ask.model) {
        const model = await vscode.window.showInputBox({ title: `${p.name}: test the key`, prompt: 'swax sends one word to a model, which can cost a very small amount. Which model?', placeHolder: 'Model id', ignoreFocusOut: true });
        if (!model) return;
        r = await call({ do: 'test', agreed: true, model: model.trim() });
      } else {
        const yes = await vscode.window.showInformationMessage(`Test the ${p.name} key?`, { modal: true, detail: `This sends one word to ${r.ask.model}. ${r.ask.free ? 'It is free.' : 'It can cost a very small amount.'}` }, 'Test');
        if (!yes) return;
        r = await call({ do: 'test', agreed: true, model: r.ask.model });
      }
    }
    const now = r.providers.find((x) => x.id === p.id);
    if (params.do === 'start') {
      if (!r.started) { vscode.window.showWarningMessage(r.said); return; }
      if (await vscode.window.showInformationMessage(r.said, 'Choose a Model')) this.host.chooseModel(p.name);
      return;
    }
    if (params.do === 'usage') { vscode.window.showInformationMessage(r.usage ? `${p.name}: ${r.usage.map(([k, v]) => `${k} ${v}`).join(', ')}` : `${p.name} does not tell its usage to programs.`); return; }
    if (params.do === 'refresh') { (r.problem ? vscode.window.showWarningMessage : vscode.window.showInformationMessage)(r.problem || `${p.name}: ${r.count} models.`); return; }
    if (params.do === 'disconnect') { vscode.window.showInformationMessage(now.hasKey ? `${p.name} was removed. A key from the environment or .env still applies.` : `${p.name} was removed.`); return; }
    const text = `${p.name}: ${now.state}${now.detail ? ` (${now.detail})` : ''}.`;
    if (now.state === 'connected') { if (await vscode.window.showInformationMessage(text, 'Choose a Model')) this.host.chooseModel(p.name); }
    else if (['connect', 'test'].includes(params.do)) vscode.window.showWarningMessage(text); else vscode.window.showInformationMessage(text);
  }
}

module.exports = { Providers, actions, badAddress };
