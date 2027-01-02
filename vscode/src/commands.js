// The /commands of a chat. What VS Code shows better itself (lists, questions, pages) is done here; everything else is
// run by swax with the code of its terminal, and its output is shown in the chat.
'use strict';
const vscode = require('vscode');

const LINE = /^(\/[a-z?][\w?-]*)(?:\s+([^]*))?$/i;
/** The same command? Upper and lower case count in its words, not in its name: files and titles differ by them. */
const normCommand = (line) => String(line || '').trim().replace(/\s+/g, ' ').replace(/^\S+/, (w) => w.toLowerCase());
const FIND_WORDS = ['status', 'setup', 'stop', 'on', 'off', 'add', 'forget'];
const TABS = { connected: 'Ready', free: 'Free', paid: 'Paid', plan: 'Plan', local: 'Local', all: 'All' };
/** Only what stands in it: every object also knows words like "constructor". */
const of = (table, word) => (Object.hasOwn(table, word) ? table[word] : undefined);
const KEEP = { '5m': '5m', '5': '5m', '1h': '1h', '1': '1h', automatic: '', auto: '', off: '' };
// The ones that only an editor has: the terminal can't describe them.
const OWN = {
  '/new': 'Start a new chat', '/history': 'Open an earlier chat', '/mode': 'Choose what swax may do without asking: /mode [default | auto-edit | plan | yolo]', '/add': 'Add files, pictures, voice or video to your message',
  '/voice': 'Speak a message instead of typing it', '/cache': 'Choose how long the provider keeps the prompt: /cache [5m | 1h | automatic]', '/mask': 'Hide personal data from the model: /mask [on | off]',
  '/verbose': 'Show the full output of every step: /verbose [on | off]',
  '/computer': 'Let swax use your apps: /computer [on | off]', '/restart': 'Restart swax', '/settings': 'Open the settings', '/usage': 'Show context and tokens',
};

const ALONE = ['/new', '/clear', '/exit', '/quit', '/restart', '/settings', '/voice'];

/** What a typed line means: {do: ..., ...}. null: it is a message, not a command. */
function route(line) {
  const m = LINE.exec(line.trim());
  if (!m) return null;
  const word = m[1].toLowerCase(), rest = (m[2] || '').trim(), first = rest.split(/\s+/)[0].toLowerCase(), more = rest.split(/\s+/).length > 1;
  const swax = { do: 'swax' }, onOff = of({ on: true, off: false }, rest.toLowerCase());
  if (['--describe', '--help', '-h'].includes(first)) return OWN[word] && !['/usage', '/verbose'].includes(word) ? { do: 'about', text: OWN[word] } : swax;
  if (rest && ALONE.includes(word)) return { do: 'about', text: `${word} takes nothing after it, so nothing was done. Send “${rest.length > 80 ? `${rest.slice(0, 80)}…` : rest}” as a message of its own.` };
  switch (word) {
    case '/new': case '/clear': return { do: 'new' };
    case '/exit': case '/quit': return { do: 'exit' };
    case '/history': return { do: 'show', what: 'history' };
    case '/resume': return rest ? swax : { do: 'show', what: 'history' };
    case '/help': case '/?': return { do: 'show', what: 'commands' };
    case '/usage': return { do: 'show', what: 'usage' };
    case '/model': return !rest ? { do: 'usedModel' } : first === 'list' || of(TABS, first) ? { do: 'show', what: 'models', find: of(TABS, first) || '' } : { do: 'model', id: rest };
    case '/list': case '/models': return { do: 'show', what: 'models', find: [of(TABS, first) || first, ...rest.split(/\s+/).slice(1)].join(' ') };
    case '/connect': case '/login': case '/setup': case '/auth': case '/key': return !rest ? { do: 'providers' } : { do: 'provider', act: 'connect', id: first, more };
    case '/provider': case '/providers':
      if (!rest || (first === 'connect' && !more)) return { do: 'providers' };
      return ['connect', 'test', 'disconnect', 'start'].includes(first) && more ? { do: 'provider', act: first, id: rest.split(/\s+/)[1].toLowerCase(), more: rest.split(/\s+/).length > 2 } : swax;
    case '/mode': return more ? { do: 'about', text: OWN[word] } : rest ? { do: 'mode', id: first } : { do: 'show', what: 'modes' };
    case '/permissions': case '/perm': return first === 'yolo' && !more ? { do: 'yolo' } : swax;
    case '/compact': return { do: 'compact', text: rest };
    case '/cache': return !rest ? { do: 'show', what: 'cache' } : !more && of(KEEP, first) !== undefined ? { do: 'cache', keep: KEEP[first] } : { do: 'about', text: OWN[word] };
    case '/sandbox': case '/sb': return rest ? swax : { do: 'show', what: 'sandbox' };
    case '/effort': return rest ? swax : { do: 'show', what: 'effort' };
    case '/add': return { do: 'add' };
    case '/voice': return { do: 'voice' };
    case '/mask': if (!rest) return { do: 'show', what: 'mask' };      // falls through
    case '/computer': return rest && onOff === undefined ? { do: 'about', text: OWN[word] } : { do: word.slice(1), on: onOff };
    case '/apps': case '/app':
      if (!rest) return { do: 'show', what: 'apps' };
      if ((first === 'wizard' || first === 'discover') && !more) return { do: 'show', what: 'apps', tab: 'discover' };
      return swax;
    case '/find': return first === 'setup' && !more ? { do: 'findSetup' } : FIND_WORDS.includes(first) && (!more || first === 'setup' || first === 'add') ? swax : { do: 'find', text: rest };
    case '/net': case '/chat': return rest ? swax : { do: 'show', what: 'network' };
    case '/stop': return { do: 'stop' };
    case '/verbose': return rest && onOff === undefined ? { do: 'about', text: OWN[word] } : { do: 'show', what: 'verbose', on: onOff };
    case '/restart': return { do: 'restart' };
    case '/settings': return { do: 'settings' };
    default: return swax;
  }
}

class Commands {
  /** `host`: the extension. */
  constructor(host) { this.host = host; this.list = []; this.able = false; this.next = 1; this.closed = new Set(); this.now = new Map(); this.stopped = new Set(); }

  async begin(able) {
    this.able = able; this.list = able ? (await this.host.client.request('_swax/commands', { cwd: this.host.folder })).commands : [];
    this.push();
  }
  ended() { this.able = false; this.list = []; this.push(); }
  push(reply = (m) => this.host.post(m)) { reply({ t: 'commands', able: this.able, list: this.list }); }

  /** A line the user typed. `columns`: how many characters fit in the chat. */
  async run(line, columns) {
    const h = this.host, to = route(line);
    if (!h.active || !h.client) await h.start();
    const s = h.active;
    if (!s || !s.id || !h.client) return;
    switch (to.do) {
      case 'new': await h.newChat(); return;
      case 'exit': await h.quit(); return;
      case 'show': if (to.what === 'network') await h.network.open(); else h.post({ t: 'show', what: to.what, find: to.find, tab: to.tab, on: to.on }); return;
      case 'about': s.add({ k: 'note', text: to.text }); return;
      case 'model': await h.setModel(to.id); return;
      case 'usedModel': await h.usedModel(); return;
      case 'providers': await h.providers.open(); return;
      case 'provider': if (to.more || !await h.providers.act(to.act, to.id)) await this.swax(s, line, columns, to.act === 'connect' && to.more); return;
      case 'mode':
        if (s.modes.some((m) => m.id === to.id)) { await h.setMode(to.id); if (s.mode === to.id) s.add({ k: 'note', text: `${s.modes.find((m) => m.id === to.id).name}: ${s.modes.find((m) => m.id === to.id).description}` }); }
        else s.add({ k: 'note', text: `There is no mode “${to.id}”. Use ${s.modes.map((m) => m.id).join(', ')}.` });
        return;
      case 'yolo': await h.setMode('yolo'); if (s.mode === 'yolo') await this.swax(s, line, columns); return;
      case 'compact': await h.compact(to.text); return;
      case 'cache': await h.setCache(to.keep); s.add({ k: 'note', text: to.keep ? `Providers are asked to keep the prompt for ${to.keep === '5m' ? '5 minutes' : '1 hour'}.` : 'swax asks for no prompt cache. Some providers keep one by themselves.' }); return;
      case 'add': await h.find.pick(); return;
      case 'voice': await h.voice.act('start'); return;
      case 'mask': await h.toggleMask(to.on); return;
      case 'computer': await h.toggleComputer(to.on); return;
      case 'find': await h.find.open(to.text); return;
      case 'findSetup': await h.findSetup(); return;
      case 'stop': if (s.busy) h.stop(); else await this.swax(s, line, columns); return;
      case 'restart': await h.restart(); return;
      case 'settings': await vscode.commands.executeCommand('workbench.action.openSettings', 'swax.'); return;
      default: await this.swax(s, line, columns);
    }
  }

  /** Run by swax. A key typed after /provider connect is neither shown nor sent on: swax only says why it must not be there. */
  async swax(s, line, columns, secret = false) {
    const h = this.host, id = `c${this.next++}`, words = line.trim().split(/\s+/);
    if (secret) line = [...words.slice(0, words[0].toLowerCase().startsWith('/provider') ? 3 : 2), '…'].join(' ');
    const trimmed = line.trim(), norm = normCommand(trimmed);
    const done = new Set(s.log.filter((e) => e.k === 'cmdend').map((e) => e.id));      // one that still runs keeps its block and its Stop
    const prev = new Set(s.log.filter((e) => e.k === 'cmd' && e.line && done.has(e.id) && normCommand(e.line) === norm).map((e) => e.id));
    if (prev.size) {
      s.log = s.log.filter((e) => !prev.has(e.id));
      for (const old of prev) this.now.set(old, id);
    }
    s.add({ k: 'cmd', id, line: trimmed });
    let r;
    try {
      r = await h.client.request('_swax/command', { sessionId: s.id, id, text: line, columns, waiting: s.queue.map((q) => q.text || 'Image') });
    } catch (e) {
      if (!this.closed.has(id)) {
        s.add({ k: 'cmdout', id, d: `\x1b[31m${e.message}\x1b[0m\n` });
        s.add({ k: 'cmdend', id, bad: true });
      }
      return;
    }
    const quiet = r.prompt && !s.log.some((e) => e.k === 'cmdout' && e.id === id);
    if (!this.closed.has(id)) s.add({ k: 'cmdend', id, gone: quiet || Boolean(r.open) || ('page' in r && !r.keep) });
    s.setup(r); if (h.askEffort) h.askEffort(s); s.usage.used = r.used; s.usage.size = r.size;
    if (h.refreshApps && /^\/apps?\b/i.test(trimmed)) h.refreshApps();
    if (h.refreshBudget && /^\/(?:route|budget)\b/i.test(trimmed)) h.refreshBudget();
    h.refresh();
    if (this.stopped.delete(id)) return;                            // no turn, no other chat: the user has stopped it
    if (r.open) await h.open(r.open);
    else if ('page' in r) { await h.network.open(r.page); }
    else if (r.prompt) {
      const message = { text: trimmed, chips: [], blocks: [{ type: 'text', text: r.prompt }], files: [], images: [], hidden: !quiet };
      if (s.busy) { s.enqueue(message); h.refresh(); } else await h.run(s, message);
    }
  }

  async stop(id) { const s = this.host.active; if (s) { this.stopped.add(id); await this.host.client.request('_swax/command', { sessionId: s.id, stop: id }); if (!this.closed.has(id)) s.add({ k: 'cmdend', id, stopped: true }); } }

  /** Remove a closed command result card from the session log so reloading does not bring it back. */
  close(id) {
    const s = this.host.active;
    if (!s || !id) return;
    this.closed.add(id);
    s.log = s.log.filter((e) => e.id !== id);
  }

  /** What a command prints, also after its end: a helper goes on working. */
  heard(s, p) {
    let id = p.id;
    while (this.now.has(id)) id = this.now.get(id);                 // a late answer to one that was run again: into the new block
    if (id !== p.id) { if (p.text && !this.closed.has(id)) s.add({ k: 'cmdout', id, d: p.text }); return; }
    if (this.closed.has(p.id) && p.kind !== 'helper') return;
    if (p.kind === 'helper') { this.closed.delete(p.id); s.add({ k: 'cmd', id: p.id, helper: p.name }); }
    if (p.text) s.add({ k: 'cmdout', id: p.id, d: p.text });
    if (p.status !== undefined) s.add({ k: 'cmdstat', id: p.id, text: p.status });
    if (p.done) s.add({ k: 'cmdend', id: p.id });
  }
}

module.exports = { Commands, route };
