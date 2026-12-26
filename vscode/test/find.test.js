'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');

const said = [], answers = [];                       // what the user was told, and what they press next
const ask = (text, ...buttons) => { said.push([text, ...buttons.filter((b) => typeof b === 'string')]); return Promise.resolve(answers.shift()); };
const vscode = {
  window: { showInformationMessage: ask, showWarningMessage: ask, showOpenDialog: async () => answers.shift(), setStatusBarMessage() {},
    withProgress: (_, work) => work({ report: (r) => said.push(['progress', r.message]) }, { onCancellationRequested() {} }) },
  Uri: { file: (fsPath) => ({ fsPath }) }, ProgressLocation: {},
};
const load = Module._load;
Module._load = (name, ...rest) => (name === 'vscode' ? vscode : load(name, ...rest));
const { Find, decode, describe } = require('../src/find.js');
const { promptBlocks, readPrompt } = require('../src/text.js');

const STATE = { installed: false, on: false, downloading: false, home: 'C:\\u\\.swax\\search', free: 9e9, needed: 7e8, part: 0, text: '', problem: '', wanted: false, offered: false };
function make(state = {}, reply = {}) {
  said.length = answers.length = 0;
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'swax-find-')), asked = [], posted = [];
  const info = { ...STATE, ...state };
  const swax = { folder: root, root: () => root, refresh() {}, post: (m) => posted.push(m), fail: (e) => { throw e; }, log: { appendLine() {} }, context: { globalStorageUri: { fsPath: path.join(root, 'storage') } },
    client: { request: async (_, r) => { asked.push(r); if (r.do in reply) return reply[r.do](r); return { ...info, ...(r.do === 'setup' ? { downloading: true } : {}) }; } } };
  return { find: new Find(swax), swax, root, asked, posted, done: () => fs.rmSync(root, { recursive: true, force: true }) };
}
const does = (t) => t.asked.map((r) => r.do);
const tick = () => new Promise((r) => { setTimeout(r, 5); });

test('the download is offered once, and only a yes starts it', async () => {
  const t = make();
  await t.find.begin(true); await tick();
  assert.match(said[0][0], /Google's EmbeddingGemma 2\?.*needs 700 MB in C:/); assert.deepEqual(said[0].slice(1), ['Download', 'Choose Folder…', 'Not Now']);
  assert.deepEqual(does(t), ['state', 'offered']);
  t.done();
  const again = make({ offered: true }); await again.find.begin(true); await tick(); assert.deepEqual([said.length, does(again)], [0, ['state']]); again.done();
  const old = make(); await old.find.begin(false); assert.equal(old.asked.length, 0); assert.equal(old.find.state().able, false); old.done();
});
test('yes downloads, shows how far it is, and says when it is ready', async () => {
  const t = make(); answers.push('Download');
  await t.find.begin(true); await tick();
  assert.deepEqual(does(t), ['state', 'offered', 'setup']);
  t.find.heard({ ...STATE, downloading: true, part: 0.5, text: 'half' });
  assert.equal(t.find.state().part, 0.5); assert.deepEqual(said.at(-1), ['progress', 'half']);
  t.find.heard({ ...STATE, installed: true, on: true });
  assert.match(said.at(-1)[0], /is ready/); assert.equal(t.find.state().on, true);
  t.done();
});
test('a full drive leaves only another folder', async () => {
  const t = make({ free: 1e8 }); answers.push('Choose Folder…', [{ fsPath: path.join('E:', 'models') }]);
  await t.find.begin(true); await tick();
  assert.deepEqual(said[0].slice(1), ['Choose Folder…', 'Not Now']);
  assert.deepEqual(t.asked.at(-1), { cwd: t.root, do: 'setup', folder: path.join('E:', 'models', 'swax-search') });
  t.done();
});
test('a download that was cut off goes on without asking, and leaves another window alone', async () => {
  const t = make({ wanted: true });
  await t.find.begin(true); assert.deepEqual(does(t), ['state', 'setup']); said.length = 0;
  t.find.heard({ ...STATE, problem: 'Another swax is downloading it already' });
  assert.equal(said.length, 0); t.done();
});
test('texts, pictures and recordings go into the message', async () => {
  const t = make({}, { add: (r) => ({ name: r.name, path: `/space/${r.name}`, kind: 'sound' }) }); t.find.able = true; t.find.info = { ...STATE, on: true };
  const out = fs.mkdtempSync(path.join(os.tmpdir(), 'swax-out-')), put = (n, d, at = out) => { fs.writeFileSync(path.join(at, n), d); return path.join(at, n); };
  await t.find.attach([put('my note.txt', 'héllo'), put('a.PNG', 'x'), put('talk.wav', 'x'), put('in side.py', 'x', t.root), put('mine.mp3', 'x', t.root), put('doc.pdf', Buffer.from([37, 0, 1])), out]);
  const [note, image, talk, mention, mine] = t.posted;
  assert.equal(note.files[0].file.text, 'héllo'); assert.match(image.images[0].data, /^data:image\/png;base64,eA==$/);
  assert.equal(talk.files[0].kind, 'sound'); assert.equal(talk.files[0].file.uri, '/space/talk.wav'); assert.match(talk.files[0].file.text, /can't hear it.*file="\/space\/talk\.wav"/s);
  assert.equal(mention.text, '@"in side.py" '); assert.equal(mine.files[0].file.uri, 'mine.mp3');
  assert.equal(t.posted.length, 5); assert.deepEqual(said.map((s) => s[0].split(' was')[0]), ['doc.pdf', path.basename(out)]);
  assert.deepEqual(t.asked.filter((r) => r.do === 'add').map((r) => r.name), ['my note.txt', 'talk.wav']);
  assert.deepEqual(t.find.reading, []);
  fs.rmSync(out, { recursive: true }); t.done();
});
test('without the search a text still goes in, and a recording leads to the offer', async () => {
  const t = make(); t.find.able = true; t.find.info = { ...STATE };
  await t.find.dropped('../../a.txt', new TextEncoder().encode('hi').buffer); await t.find.dropped('b.wav', new ArrayBuffer(4));
  assert.equal(t.posted.length, 1); assert.equal(t.posted[0].files[0].file.uri, 'a.txt'); assert.equal(t.asked.length, 0);
  assert.match(said[0][0], /voice and video.*download it\?/); assert.match(said[1][0], /b\.wav was not added/);
  assert.deepEqual(fs.readdirSync(path.join(t.root, 'storage', 'swax-added')), []);
  t.done();
});
test('a long text is cut, and says so', async () => {
  const t = make(); t.find.info = { ...STATE };
  await t.find.dropped('l.txt', new TextEncoder().encode('x'.repeat(100010)).buffer);
  assert.match(t.posted[0].files[0].file.text, /x\n\[Cut here: 10 more characters/); t.done();
});
test('small parts', () => {
  assert.equal(decode(Buffer.from([0xff, 0xfe, 104, 0])), 'h'); assert.equal(decode(Buffer.from([0xc3, 0x28])), null);
  assert.equal(decode(Buffer.from([0x63, 0x2c, 0xd3, 0xc7, 0xe3, 0xd1]), 'a.csv'), 'c,سامر'); assert.equal(decode(Buffer.from('Ren\u00e9,T\u00e9l', 'latin1'), 'a.csv'), 'René,Tél');
  assert.deepEqual(describe({ name: 'added:talk-12.wav', kind: 'sound', a: 75, text: '' }, 'unmute'), { label: '$(unmute) talk-12.wav', description: 'at 1:15  ·  added by you', detail: undefined });
  assert.equal(describe({ name: 'src/a.py', kind: 'code', a: 3, text: 'def  f():\n  x' }, 'code').description, 'line 3  ·  src');
  const saved = promptBlocks('What is it?', [{ uri: 'C:\\s\\talk-12.wav', text: 'about' }]).map((b) => (b.type === 'text' ? b.text : `<file uri="${b.resource.uri}">\n${b.resource.text}\n</file>`)).join('\n\n');
  assert.deepEqual(readPrompt(saved), { text: 'What is it?', chips: [{ kind: 'sound', name: 'talk-12.wav' }] });
});

test('with masking on, a file that is added is checked first; databases and documents come in as text', async () => {
  const t = make({ offered: true }), out = fs.mkdtempSync(path.join(os.tmpdir(), 'swax-out-')), looked = [];
  const put = (name, dir = out) => { const at = path.join(dir, name); fs.writeFileSync(at, 'x'); return at; };
  Object.assign(t.swax, { active: { id: 's1' }, masking: true, maskViews: true, documents: true, previewMask: async (file) => { assert.ok(fs.existsSync(file)); looked.push(path.basename(file)); return { name: path.basename(file), hidden: 2 }; } });
  t.swax.client.request = async (method, r) => { assert.equal(method, '_swax/mask_view'); assert.equal(r.read, true); return { text: 'Table a: 1 rows' }; };
  await t.find.attach([put('people.csv'), put('note.txt'), put('shop.DB'), put('cv.docx'), put('paper.PDF'), put('in.sqlite', t.root), put('photo.png')]);
  await t.find.dropped('dropped.csv', new TextEncoder().encode('name'));
  assert.deepEqual(looked, ['people.csv', 'note.txt', 'shop.DB', 'cv.docx', 'paper.PDF', 'in.sqlite', 'dropped.csv']);
  const files = t.posted.filter((m) => m.files).map((m) => m.files[0]);
  for (const name of ['shop.DB', 'cv.docx', 'paper.PDF']) assert.equal(files.find((f) => f.name === name).file.text, 'Table a: 1 rows');
  assert.equal(t.posted.filter((m) => m.t === 'maskChecked').length, 7);
  t.swax.masking = false; await t.find.attach([put('more.csv')]); assert.equal(looked.length, 7);
  fs.rmSync(out, { recursive: true, force: true }); t.done();
});
