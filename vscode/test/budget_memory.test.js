'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const L = require('../media/lib.js');

test('/budget and /route are grouped under Model in VS Code command palette', () => {
  const groups = L.commandGroups([], [
    { name: '/budget', about: 'Hard spending caps' },
    { name: '/route', about: 'Smart Cost Router' },
    { name: '/memory', about: 'Saved rules and episodic fixes' },
  ]);
  const byName = Object.fromEntries(groups.map((g) => [g.name, g]));
  assert.equal(byName['/budget'].group, 'Model');
  assert.equal(byName['/route'].group, 'Model');
  assert.equal(byName['/memory'].group, 'Code and project');
});

test('extension handles Phase 1 budget/route/memory events and RPC forwarding', async () => {
  // Verify extension.js wires heard() and handleBudget/handleMemory cleanly without vscode host
  const fs = require('node:fs');
  const path = require('node:path');
  const extSrc = fs.readFileSync(path.join(__dirname, '..', 'src', 'extension.js'), 'utf8');
  for (const needle of [
    "p.kind === 'route_selected'",
    "p.kind === 'route_escalated'",
    "p.kind === 'budget_warning'",
    "p.kind === 'budget_exceeded'",
    "p.kind === 'memory_suggestion'",
    "'_swax/budget'",
    "'_swax/memory'",
    "this.budgetAble",
    "this.memoryAble",
  ]) {
    assert.ok(extSrc.includes(needle), `extension.js missing ${needle}`);
  }
  const appSrc = fs.readFileSync(path.join(__dirname, '..', 'media', 'app.js'), 'utf8');
  assert.ok(appSrc.includes("case 'memsug':"), 'app.js missing memsug card renderer');
  assert.ok(appSrc.includes("Save for project") && appSrc.includes("Save globally") && appSrc.includes("Dismiss"));
  assert.ok(appSrc.includes('strategyHead') && appSrc.includes('poolMenu') && appSrc.includes('pool_detect'), 'app.js missing strategy & pool UI');
  assert.ok(!appSrc.includes('innerHTML'), 'app.js must stay XSS-safe without innerHTML');
});

test('extension state().strategy, handleBudget, and commands.js refreshBudget stay in sync', async () => {
  const Module = require('node:module');
  const vscodeMock = {
    Uri: { file: (p) => ({ scheme: 'file', fsPath: p, toString: () => `file://${p}` }) },
    window: { showInformationMessage: async () => {}, showWarningMessage: async () => {} },
    workspace: { textDocuments: [], getConfiguration: () => ({ get: () => true }), workspaceFolders: [] },
    commands: { executeCommand: async () => {} },
  };
  const origLoad = Module._load;
  Module._load = (name, ...rest) => (name === 'vscode' ? vscodeMock : origLoad(name, ...rest));
  let Swax, Commands;
  try {
    delete require.cache[require.resolve('../src/extension.js')];
    delete require.cache[require.resolve('../src/commands.js')];
    ({ Swax } = require('../src/extension.js'));
    ({ Commands } = require('../src/commands.js'));
  } finally {
    Module._load = origLoad;
  }

  const posted = [];
  let refreshed = 0;
  const h = Object.create(Swax.prototype);
  Object.assign(h, {
    active: { id: 's1', title: 't', busy: false, since: 0, summarizing: 0, summary: '', queue: [], mode: 'default', modes: [], model: 'anthropic:claude-sonnet-4-6', models: [], usage: { used: 0, size: 0 }, cache: null, effort: null, changed: () => [] },
    sessions: new Map(),
    problem: null, opening: null, old: false, selection: null, folder: '',
    computes: false, computing: false, appsAble: false, appsInfo: null,
    budgetAble: true, budgetInfo: null,
    caches: false, contextView: false, masks: false, maskViews: false, masking: false, sandboxes: false,
    find: { state: () => ({}) }, voice: { state: () => ({}) },
    keep: () => '', root: () => '',
    log: { appendLine() {} },
    post: (m) => posted.push(m),
    refresh: () => { refreshed++; },
    client: {
      request: async (method, params) => {
        if (method === '_swax/budget') {
          return {
            route: {
              mode: params.mode || 'auto',
              effective_mode: params.pin_single ? 'off' : (params.mode || 'auto'),
              pin_single: Boolean(params.pin_single),
              pool_count: 2,
              active_pool_count: 1,
              route_subagents: true,
              cache_sticky_tokens: 25000,
              pool: [{ spec: 'ollama:qwen:14b', cost: 'local', tier: 'fast', enabled: true, effective_vision: false }],
            },
            session: { router_saved_usd: 0.42 },
            daily: { router_saved_usd: 1.25 },
          };
        }
        return { used: 0, size: 0 };
      },
    },
  });

  // handleBudget updates budgetInfo, broadcasts to views, and triggers refresh()
  await h.handleBudget({ do: 'route', mode: 'auto' }, (m) => posted.push({ reply: true, ...m }));
  assert.equal(refreshed, 1);
  const st = h.state().strategy;
  assert.equal(st.able, true);
  assert.equal(st.mode, 'auto');
  assert.equal(st.effectiveMode, 'auto');
  assert.equal(st.poolCount, 2);
  assert.equal(st.activePoolCount, 1);
  assert.equal(st.savedSession, 0.42);
  assert.equal(st.pool.length, 1);

  // Per-chat pin updates effectiveMode to 'off' while preserving global mode 'auto'
  await h.handleBudget({ do: 'route', mode: 'auto', pin_single: true }, () => {});
  assert.equal(h.state().strategy.pinSingle, true);
  assert.equal(h.state().strategy.effectiveMode, 'off');

  // commands.js triggers refreshBudget() after running /route or /budget CLI commands
  let budgetRefreshes = 0;
  h.refreshBudget = () => { budgetRefreshes++; };
  h.active.log = [];
  h.active.add = (e) => h.active.log.push(e);
  h.active.setup = () => {};
  const cmds = new Commands(h);
  await cmds.swax(h.active, '/route smart', 80);
  await cmds.swax(h.active, '/budget turn 0.50', 80);
  await cmds.swax(h.active, '/status', 80);
  assert.equal(budgetRefreshes, 2);
});

test('Fix #10 & #18: activate, setModel, turn_end, compacted refresh budget; race-safe; gone clears stale state', async () => {
  const Module = require('node:module');
  const vscodeMock = {
    Uri: { file: (p) => ({ scheme: 'file', fsPath: p, toString: () => `file://${p}` }) },
    window: { showInformationMessage: async () => {}, showWarningMessage: async () => {} },
    workspace: { textDocuments: [], getConfiguration: () => ({ get: () => true }), workspaceFolders: [] },
    commands: { executeCommand: async () => {} },
  };
  const origLoad = Module._load;
  Module._load = (name, ...rest) => (name === 'vscode' ? vscodeMock : origLoad(name, ...rest));
  let Swax;
  try {
    delete require.cache[require.resolve('../src/extension.js')];
    ({ Swax } = require('../src/extension.js'));
  } finally {
    Module._load = origLoad;
  }

  const chatA = { id: 'chatA', title: 'A', log: [], unread: true, busy: false, since: 0, summarizing: 0, summary: '', queue: [], mode: 'default', modes: [], model: 'm1', models: [], usage: { used: 0, size: 0 }, cache: null, effort: null, questions: new Map(), add(e) { this.log.push(e); }, dropQuestions() {}, changed: () => [] };
  const chatB = { id: 'chatB', title: 'B', log: [], unread: true, busy: false, since: 0, summarizing: 0, summary: '', queue: [], mode: 'default', modes: [], model: 'm2', models: [], usage: { used: 0, size: 0 }, cache: null, effort: null, questions: new Map(), add(e) { this.log.push(e); }, dropQuestions() {}, changed: () => [] };

  const budgetCalls = [];
  let resolveA;
  const fakeClient = {
    request: (method, params) => {
      if (method === '_swax/budget') {
        budgetCalls.push(params.sessionId);
        if (params.sessionId === 'chatA' && !resolveA) {
          return new Promise((r) => { resolveA = r; });
        }
        return Promise.resolve({
          route: { mode: 'auto', effective_mode: params.sessionId === 'chatA' ? 'off' : 'auto', pin_single: params.sessionId === 'chatA', pool_count: 1, active_pool_count: 1, pool: [] },
          session: { router_saved_usd: 0.1 },
          daily: { router_saved_usd: 0.5 },
        });
      }
      if (method === 'session/set_model') {
        return Promise.resolve({ _meta: { swax: { id: params.modelId, name: params.modelId, fullName: params.modelId, provider: 'test' } } });
      }
      return Promise.resolve({});
    },
  };

  const h = Object.create(Swax.prototype);
  Object.assign(h, {
    active: chatA,
    sessions: new Map([['chatA', chatA], ['chatB', chatB]]),
    client: fakeClient,
    budgetAble: true,
    budgetInfo: null,
    appsAble: true,
    appsInfo: { apps: [] },
    masking: false, computing: false, problem: null,
    network: { ended() {} }, find: { ended() {} }, voice: { ended() {} }, commands: { ended() {} },
    log: { appendLine() {} },
    post() {},
    refresh() {},
    askEffort() {},
  });

  // 1. Activate chatA (slow RPC), then immediately switch to chatB (fast RPC): stale chatA response must NOT overwrite chatB!
  h.activate(chatA);
  h.activate(chatB);
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(h.budgetInfo.route.pin_single, false);
  resolveA({ route: { mode: 'auto', effective_mode: 'off', pin_single: true, pool_count: 1, active_pool_count: 1, pool: [] }, session: {}, daily: {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(h.budgetInfo.route.pin_single, false, 'stale chatA response must be ignored after switching to chatB');

  // 2. setModel, compacted, and turn_end all trigger refreshBudget
  const beforeCalls = budgetCalls.length;
  await h.setModel('openai:gpt-4.1');
  h.heard('_swax/event', { sessionId: 'chatB', kind: 'compacted' });
  h.heard('_swax/event', { sessionId: 'chatB', kind: 'turn_end' });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(budgetCalls.length - beforeCalls, 3);

  // 3. gone() clears stale budgetInfo, budgetAble, and appsInfo
  h.gone(fakeClient, 'crashed', 'exit 1');
  assert.equal(h.budgetInfo, null);
  assert.equal(h.budgetAble, false);
  assert.equal(h.appsInfo, null);

  // 4. app.js keeps Model Pool popup open on "+ Add" clicks (keepOpen: true)
  const fs = require('node:fs');
  const path = require('node:path');
  const appSrc = fs.readFileSync(path.join(__dirname, '..', 'media', 'app.js'), 'utf8');
  assert.ok(appSrc.includes('if (!x.keepOpen) closePop(true);'), 'openPop must honor keepOpen');
  assert.ok(appSrc.includes('keepOpen: true'), 'poolMenu candidate items must set keepOpen: true');
  assert.ok(appSrc.includes('!inPool.has(normSpec(c.spec))'), 'poolMenu must filter candidates live against state.strategy.pool');
});
