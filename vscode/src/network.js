// The Swax Network: passes what the user does on the Network page to swax, and tells them when a person needs them.
'use strict';
const vscode = require('vscode');

const OFF = { status: 'off', handle: '', relay: '', friends: [], requests: [], group: [], drafting: [], hosting: 0 };
const ASKS = { greet: 'wants to be your friend', inbound: 'asks you a question', loan: 'wants to borrow tokens' };

class Network {
  /** `host`: the extension: client, post(message), visible(), show(). */
  constructor(host) { this.host = host; this.state = OFF; this.able = true; this.shown = false; }

  /** A new swax program is running. */
  async begin(able) {
    this.able = able; this.state = OFF; this.push();
    if (!able) return;
    this.state = (await this.host.client.request('_swax/net', { action: 'state' })).state;
    this.push();
    if (vscode.workspace.getConfiguration('swax').get('network.connectOnStart') && this.state.handle && this.state.relay) {
      const r = await this.host.client.request('_swax/net', { action: 'connect' });
      this._take(r.state); this.push();
    }
  }

  ended() { this.state = OFF; this.push(); }

  push() {
    const auto = Boolean(vscode.workspace.getConfiguration('swax').get('network.connectOnStart'));
    this.host.post({ t: 'net', state: { ...this.state, able: this.able, running: Boolean(this.host.client), auto } });
  }

  /** swax leaves out a chat that did not change since the last time. */
  _take(state) {
    const known = new Map((this.state.friends || []).map((f) => [f.address, f.log]));
    this.state = { ...state, friends: state.friends.map((f) => (f.log ? f : { ...f, log: known.get(f.address) || [] })) };
  }

  /** From swax: the new state, and maybe something to point out. */
  heard({ state, event }) {
    this._take(state);
    this.push();
    if (!event) return;
    if (event.kind === 'note') this.host.post({ t: 'netNote', text: event.text, bad: event.bad });
    if (this.shown && this.host.visible()) return;                  // they are looking at it
    if (event.kind === 'message') this.tell(`${event.name} sent you a message`);
    else if (event.kind === 'request' && ASKS[event.stage]) this.tell(`${event.name} ${ASKS[event.stage]}`);
    else if (event.kind === 'answer') this.tell('Your question to the Swax Network has an answer');
  }

  async tell(text) {
    if (!vscode.workspace.getConfiguration('swax').get('notifications')) return;
    if (await vscode.window.showInformationMessage(text, 'Open Network')) await this.open();
  }

  /** `friend`: the address of the one to talk to. */
  async open(friend = '') { await this.host.show(); this.host.post({ t: 'show', what: 'network', friend }); }

  /** What the user did. `reply` answers only the panel they did it in. */
  async act({ t, call, ...m }, reply) {
    if (m.action === 'shown') { this.shown = m.on; return; }
    if (m.action === 'auto') { await vscode.workspace.getConfiguration('swax').update('network.connectOnStart', m.on, true); this.push(); return; }
    if (m.action === 'unfriend') {
      const yes = await vscode.window.showWarningMessage(m.block ? `Block ${m.name}?` : `Remove ${m.name} from your friends?`, {
        modal: true, detail: m.block ? 'They can no longer reach you, and your messages with them are cleared.' : 'You can no longer write to each other, and your messages with them are cleared.',
      }, m.block ? 'Block' : 'Remove');
      if (!yes) return;
    }
    if (!this.host.client) { reply({ t: 'netDone', call, error: 'swax is not running.' }); return; }
    try {
      const { state, ...result } = await this.host.client.request('_swax/net', m);
      this._take(state);
      this.push();
      reply({ t: 'netDone', call, result });
    } catch (e) { reply({ t: 'netDone', call, error: e.message }); }
  }
}

module.exports = { Network };
