'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { Session } = require('../src/session.js');
const { draftOf, promptBlocks, readPrompt, titleOf, relative, inEditorWords } = require('../src/text.js');

const root = path.resolve('/work'), file = path.join(root, 'src', 'a.py');
const edit = (id, oldText, newText) => ({ sessionUpdate: 'tool_call_update', toolCallId: id, status: 'completed', content: [{ type: 'diff', path: file, oldText, newText }] });

test('streamed words become one entry, and every piece is passed on', () => {
  const seen = [], s = new Session(root, (e) => seen.push(e));
  for (const d of ['Hel', 'lo']) s.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: d } });
  s.update({ sessionUpdate: 'agent_thought_chunk', content: { type: 'text', text: 'hm' } });
  assert.deepEqual(s.log.map((e) => [e.k, e.d]), [['text', 'Hello'], ['think', 'hm']]);
  assert.equal(seen.length, 3);
});
test('changes add up over several edits and vanish when undone by swax itself', () => {
  const s = new Session(root, () => {});
  s.update(edit('1', 'a\n', 'b\n')); s.update(edit('2', 'b\n', 'b\nc\n'));
  const [one] = s.changed();
  assert.deepEqual({ path: one.path, name: one.name, created: one.created, added: one.added, removed: one.removed }, { path: file, name: 'src/a.py', created: false, added: 2, removed: 1 });
  assert.equal(one.hunks.length, 1);
  s.update(edit('3', 'b\nc\n', 'a\n'));
  assert.deepEqual(s.changed(), []);
  s.update(edit('4', null, 'new\n'));
  assert.equal(s.changed()[0].created, true);
  s.update(edit('5', 'new\n', ''));
  assert.deepEqual(s.changed(), []);
});
test('a reopened chat shows its old diffs but does not offer to undo them', () => {
  const s = new Session(root, () => {});
  s.loading = true;
  s.update(edit('1', 'a', 'b'));
  assert.equal(s.log[0].diffs[0].part, true); assert.equal(s.changes.size, 0);
});
test('a question is answered once, and dropped ones are cancelled', () => {
  const s = new Session(root, () => {}), got = [];
  const q = { toolCall: { toolCallId: 'c', title: 't' }, options: [{ optionId: 'yes', kind: 'allow_once', name: 'Allow' }] };
  s.ask(q, (r) => got.push(r)); s.ask(q, (r) => got.push(r));
  s.answer('p1', 'yes'); s.answer('p1', 'yes'); s.dropQuestions();
  assert.deepEqual(got, [{ outcome: { outcome: 'selected', optionId: 'yes' } }, { outcome: { outcome: 'cancelled' } }]);
});
test('a question of the model is answered with an option, with own words, or not at all', () => {
  const s = new Session(root, () => {}), got = [], q = { toolCallId: 'c', question: 'Which mail?', options: ['Gmail', 'Outlook'] };
  for (let i = 0; i < 4; i++) s.askUser(q, (r) => got.push(r));
  const [first] = s.log;
  assert.deepEqual([first.ask, first.question, first.options], [true, 'Which mail?', [{ id: '0', name: 'Gmail' }, { id: '1', name: 'Outlook' }]]);
  s.answer('p1', '1'); s.answer('p1', '0'); s.answer('p2', '', ' the one from work '); s.answer('p3', ''); s.dropQuestions();
  assert.deepEqual(got, [{ answer: 'Outlook' }, { answer: 'the one from work' }, { answer: null }, { answer: null }]);
});
test('a question about an app keeps the words swax chose for it', () => {
  const s = new Session(root, () => {}), said = { tool: 'computer_click', question: 'Click “Send” in Mail?', note: 'swax asks before every step like this.', step: 'Click “Send” in Mail', danger: 'it can send something' };
  s.ask({ toolCall: { toolCallId: 'c', title: 'Click “Send” in Mail' }, options: [], _meta: { swax: said } }, () => {});
  const { tool, question, note, step, danger } = s.log[0];
  assert.deepEqual({ tool, question, note, step, danger }, said);
  s.ask({ toolCall: { toolCallId: 'd', title: 'bash: ls' }, options: [] }, () => {});
  assert.deepEqual([s.log[1].question, s.log[1].note, s.log[1].step], ['', '', '']);
});
test('what was attached is recognised in a saved chat', () => {
  const blocks = promptBlocks('Why?', [{ uri: 'src/a.py:3-4', text: 'x\ny' }], ['C:\\s\\swax-images\\shot-1a2b3c.png']);
  const saved = blocks.map((b) => (b.type === 'text' ? b.text : `<file uri="${b.resource.uri}">\n${b.resource.text}\n</file>`)).join('\n\n');
  assert.deepEqual(readPrompt(saved), { text: 'Why?', chips: [{ kind: 'code', name: 'a.py:3-4' }, { kind: 'image', name: 'shot-1a2b3c.png' }] });
  assert.equal(readPrompt('look at @"my file.png"').text, 'look at @"my file.png"');
});
test('small words', () => {
  assert.equal(titleOf('\n  Fix it \nnow'), 'Fix it'); assert.equal(titleOf('x'.repeat(90)).length, 60);
  assert.equal(relative(root, file), 'src/a.py'); assert.ok(relative(root, path.resolve('/other/b')).endsWith('/other/b'));
  assert.equal(inEditorWords('Bad key. Set a new one with /provider connect.'), 'Bad key. Set up a new one.');
});

test('a waiting message is taken by its own id, once, wherever it is in the queue', () => {
  const s = new Session(root, () => {});
  for (const text of ['one', 'two', 'three']) s.enqueue({ text });
  const [a, b] = s.queue.map((q) => q.id);
  s.queue.shift();                                   // swax has started on the first one
  assert.equal(s.take(a), undefined);
  assert.equal(s.take(b).text, 'two');
  assert.equal(s.take(b), undefined);
  assert.deepEqual(s.queue.map((q) => q.text), ['three']);
});
test('messages handed back to the message box keep what was attached', () => {
  const file = { name: 'a.py:1', file: { uri: 'a.py:1', text: 'x' } }, image = { name: 'p.png', data: 'data:' };
  assert.deepEqual(draftOf([{ text: 'one', files: [file], images: [] }, { text: '', files: [], images: [image] }, { text: 'two' }]), { text: 'one\n\ntwo', files: [file], images: [image] });
});

test('the cache time counts from when the request left', () => {
  const s = new Session(process.cwd(), () => {});
  s.cached({ read: 10, write: 5, asked: '5m', began: 1000.5, seconds: 300 });
  assert.equal(s.cache.until, 1300500);
  s.cached({ read: 10, write: 0, asked: '', began: 1000.5, seconds: null });
  assert.equal(s.cache.until, 0);
});

test('the effort of another model is forgotten', () => {
  const s = new Session('/w', () => {}), models = (id) => ({ models: { availableModels: [], currentModelId: id } });
  s.setup(models('a')); s.effort = { levels: [], default: '', now: '' };
  s.setup(models('a')); assert.ok(s.effort);
  s.setup(models('b')); assert.equal(s.effort, null);
});

test('a card that was answered on a channel goes away, and only that one', () => {
  const s = new Session('/w', () => {}), answers = [];
  const card = (id) => s.ask({ toolCall: { toolCallId: id, title: id }, options: [{ optionId: 'allow_once', name: 'Allow', kind: 'allow_once' }] }, (r) => answers.push([id, r.outcome.outcome]));
  card('one'); card('two');
  s.answeredElsewhere('one'); s.answeredElsewhere('one'); s.answeredElsewhere('nothing');
  assert.deepEqual(answers, [['one', 'cancelled']]);
  assert.equal(s.questions.size, 1);
});

test("what a helper asks stays open when the chat's own turn ends", () => {
  const s = new Session('/w', () => {}), answers = [];
  const card = (id, helper) => s.ask({ toolCall: { toolCallId: id, title: id }, options: [{ optionId: 'allow_once', name: 'Allow', kind: 'allow_once' }], _meta: { swax: { helper } } }, (r) => answers.push([id, r.outcome.outcome]));
  card('mine', ''); card('his', 'bg_1');
  s.dropQuestions();
  assert.deepEqual(answers, [['mine', 'cancelled']]);
  assert.equal(s.log.find((e) => e.id === 'his').helper, 'bg_1');
  s.answer('p2', 'allow_once');
  assert.deepEqual(answers[1], ['his', 'selected']);
});
