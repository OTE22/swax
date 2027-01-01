// One chat: everything that happened in it as a list of events, which the panel draws.
// The list can be replayed at any time, so the panel may be closed, moved or reloaded.
'use strict';
const { diffLines, countChanges, changeHunks } = require('../media/lib.js');
const { readPrompt, relative, titleOf } = require('./text.js');

const MAX_TEXT = 60000;

class Session {
  /** `emit(event)` is called with each new event. */
  constructor(root, emit) {
    this.root = root; this.emit = emit;
    this.id = ''; this.title = ''; this.busy = false; this.loading = false; this.unread = false;
    this.log = []; this.queue = []; this.questions = new Map(); this.helpers = new Set();
    this.changes = new Map();             // path -> {before, after}: what swax did to it in this chat
    this.modes = []; this.mode = 'default'; this.models = []; this.model = '';
    this.usage = { used: 0, size: 0, input: 0, output: 0, thinking: 0, cached: 0, cost: 0 };
    this.summary = '';                    // "part 2 of 4", for a very long chat
    this.summarizing = 0;                 // since when older messages are being summarized; 0: they are not
    this.masked = 0;                      // how many values data masking has hidden from the model
    this.effort = null;                   // how hard the model may be told to think: {levels, default, now}
    this.cache = null;                    // what the provider said about its prompt cache, with the last answer
    this.nextKey = 1;
  }

  add(event) {
    const now = Date.now(), last = this.log[this.log.length - 1];
    const joins = last && last.k === event.k && (event.k === 'text' || event.k === 'think' || ((event.k === 'out' || event.k === 'cmdout') && last.id === event.id));
    if (joins && last.d.length < MAX_TEXT * 4) { last.d += event.d; last.end = now; } else this.log.push({ ...event, t: now, end: now });
    this.emit({ ...event, t: now });
  }

  /** The conversation is another one now (/rewind): swax sends it again. The command that did it stays below it. */
  replay() {
    const at = this.log.map((e) => e.k).lastIndexOf('cmd');
    this.kept = at < 0 ? [] : this.log.slice(at).filter((e) => e.k.startsWith('cmd'));
    this.log = []; this.changes.clear(); this.loading = true;
  }
  replayed() { this.loading = false; this.log.push(...this.kept.splice(0)); }

  /** A message for later: swax gets it when it is done, unless the user steers, edits or deletes it first. */
  enqueue(message) { this.queue.push({ ...message, id: this.nextKey++ }); }

  /** Takes a waiting message out of the queue; undefined when it has already been sent. */
  take(id) {
    const i = this.queue.findIndex((q) => q.id === id);
    return i < 0 ? undefined : this.queue.splice(i, 1)[0];
  }

  setup(result) {
    if (result.modes) { this.modes = result.modes.availableModes; this.mode = result.modes.currentModeId; }
    if (result.models) {
      if (this.model !== result.models.currentModelId) this.effort = null;
      this.models = result.models.availableModels; this.model = result.models.currentModelId;
    }
  }

  /** After each answer of the model. The time counts from when the request left. */
  cached(c) { this.cache = { read: c.read, write: c.write, asked: c.asked, until: c.seconds ? Math.round((c.began + c.seconds) * 1000) : 0 }; }

  update(u) {
    const text = (u.content && u.content.text) || '';
    switch (u.sessionUpdate) {
      case 'user_message_chunk': {
        const said = readPrompt(text);
        if (!this.title) this.title = titleOf(said.text);
        return this.add({ k: 'user', ...said });
      }
      case 'agent_message_chunk': return this.add({ k: 'text', d: text });
      case 'agent_thought_chunk': return this.add({ k: 'think', d: text });
      case 'tool_call': return this.add({
        k: 'tool', id: u.toolCallId, title: u.title || '', kind: u.kind || 'other', status: u.status || 'pending',
        input: u.rawInput || {}, ...this._meta(u), ...this._content(u.content),
      });
      case 'tool_call_update': {
        const got = this._content(u.content);
        if (u.status === 'completed' && !this.loading) for (const d of got.diffs) this._changed(d);
        return this.add({ k: 'toolup', id: u.toolCallId, status: u.status || 'in_progress', ...got });
      }
      case 'plan': return this.add({ k: 'plan', entries: (u.entries || []).map((e) => ({ text: e.content, status: e.status })) });
      case 'current_mode_update': this.mode = u.currentModeId; return undefined;
      case 'usage_update': {
        if (u.size) { this.usage.used = u.used; this.usage.size = u.size; }
        if (u.cost) this.usage.cost = u.cost.amount;
        if (this._swax(u).price_unknown) this.usage.unpriced = true;
        const all = this._swax(u).session_usage;
        if (all) Object.assign(this.usage, { input: all.input_tokens, output: all.output_tokens, thinking: all.reasoning_tokens, cached: all.cached_tokens, calls: all.llm_calls });
        return undefined;
      }
      default: return undefined;
    }
  }

  _swax(u) { return (u._meta && u._meta.swax) || {}; }
  _meta(u) { const m = this._swax(u); return { tool: m.tool || '', sub: m.subagent || '' }; }

  _content(content) {
    const diffs = [], texts = [];
    for (const c of content || []) {
      if (c.type === 'diff') diffs.push({ path: c.path, name: relative(this.root, c.path), old: c.oldText ?? null, new: c.newText, ...(this.loading && c.oldText ? { part: true } : {}) });
      else if (c.type === 'content' && c.content && c.content.type === 'text') texts.push(c.content.text);
    }
    let text = texts.join('\n');
    if (text.length > MAX_TEXT) text = `${text.slice(0, MAX_TEXT)}\n… ${text.length - MAX_TEXT} more characters`;
    return { diffs, text };
  }

  _changed(d) {
    const known = this.changes.get(d.path);
    const before = known ? known.before : d.old;
    if ((before ?? '') === d.new && (before !== null || !d.new)) this.changes.delete(d.path);
    else this.changes.set(d.path, { before, after: d.new });
  }

  /** For the "files changed" bar. */
  changed() {
    return [...this.changes].map(([p, c]) => {
      if (!c.counts) c.counts = countChanges(diffLines(c.before, c.after));
      if (!c.hunks) {
        c.hunks = changeHunks(c.before, c.after).map((h) => ({
          index: h.index, line: h.line, added: h.added, removed: h.removed,
          rows: h.rows.slice(0, 24), more: Math.max(0, h.rows.length - 24),
        }));
      }
      return { path: p, name: relative(this.root, p), created: c.before === null, ...c.counts, hunks: c.hunks };
    });
  }

  ask(params, answer) {
    const key = `p${this.nextKey++}`, call = params.toolCall || {}, meta = this._swax(params);
    this.questions.set(key, answer);
    if (meta.helper) this.helpers.add(key);
    this.add({
      k: 'ask', key, helper: meta.helper || '', id: call.toolCallId, title: call.title || '', kind: call.kind || 'other', tool: meta.tool || '',
      input: call.rawInput || {}, danger: meta.danger || '', outside: Boolean(meta.outside), rule: meta.rule || '', reason: meta.reason || '',
      question: meta.question || '', note: meta.note || '', step: meta.step || '',
      options: (params.options || []).map((o) => ({ id: o.optionId, name: o.name, kind: o.kind })), ...this._content(call.content),
    });
  }

  /** A question of the model (ask_user), not one about permission. The answer is one of the options or the user's own words. */
  askUser(params, answer) {
    const key = `p${this.nextKey++}`, options = (params.options || []).map(String);
    this.questions.set(key, { options, answer });
    this.add({ k: 'ask', ask: true, key, id: params.toolCallId, tool: 'ask_user', title: params.question || '', kind: 'other', input: { question: params.question || '' }, question: params.question || '', note: params.note || '', own: params.own !== false,
      options: options.map((name, i) => ({ id: String(i), name })), diffs: [], text: '' });
  }

  answer(key, optionId, text = '') {
    const reply = this.questions.get(key);
    if (!reply) return;
    this.questions.delete(key);
    if (typeof reply !== 'function') {
      reply.answer({ answer: text.trim() || reply.options[optionId === '' ? -1 : Number(optionId)] || null });
      this.add({ k: 'answered', key, option: optionId || '' });
      return;
    }
    reply({ outcome: optionId ? { outcome: 'selected', optionId } : { outcome: 'cancelled' } });
    this.add({ k: 'answered', key, option: optionId || '' });
  }

  /** A paired person on a channel, or the /web page, was faster: swax does not wait for this card any more. */
  answeredElsewhere(call) {
    for (const e of [...this.log]) if (e.k === 'ask' && !e.ask && e.id === call && this.questions.has(e.key)) this.answer(e.key, '');
  }

  /** Full access was given: the open questions about permission are answered. Not the risky steps in an app (only yes or no) and the user's own always-ask rules. */
  allowOpen() {
    for (const e of [...this.log]) {
      if (e.k !== 'ask' || e.ask || !this.questions.has(e.key) || /always-ask/.test(e.reason) || !e.options.some((o) => o.kind === 'allow_always')) continue;
      const once = e.options.find((o) => o.kind === 'allow_once');
      if (once) this.answer(e.key, once.id);
    }
  }

  /** The turn is over. A helper of this chat goes on working, so what it asks stays open. */
  dropQuestions() { for (const key of [...this.questions.keys()]) if (!this.helpers.has(key)) this.answer(key, ''); }
}

module.exports = { Session };
