'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const { Client, findSwax } = require('../src/client.js');

const FAKE = `
const rl=require('readline').createInterface({input:process.stdin});
const out=(m)=>process.stdout.write(JSON.stringify({jsonrpc:'2.0',...m})+'\\n');
rl.on('line',(l)=>{const m=JSON.parse(l);
 if(m.method==='hi'){console.log('stray text');out({method:'note',params:{t:'h\\u00e9llo \\u{1F41D}'}});out({id:'q1',method:'ask',params:{x:1}})}
 else if(m.id==='q1')out({id:1,result:{answer:m.result}});
 else if(m.method==='bad')out({id:m.id,error:{code:-32000,message:'no key'}});
 else if(m.method==='die'){console.error('oh no');process.exit(3)}});`;
function start() {
  const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'swaxext-')), 'fake.js');
  fs.writeFileSync(f, FAKE);
  return new Client(process.execPath, [f]);
}

test('requests, notifications and questions both ways', async () => {
  const c = start(), notes = [];
  c.on('notification', (m, p) => notes.push(p.t));
  c.on('request', (m, p, answer) => answer({ got: p.x }));
  assert.deepEqual(await c.request('hi'), { answer: { got: 1 } });
  assert.deepEqual(notes, ['héllo 🐝']);
  await assert.rejects(c.request('bad'), (e) => e.code === -32000 && e.message === 'no key');
  c.stop();
  await new Promise((r) => c.child.once('close', r));
});
test('a crash fails what was waiting and says why', async () => {
  const c = start(), gone = new Promise((r) => c.once('exit', (reason, said) => r([reason, said])));
  await assert.rejects(c.request('die'), /exit code 3/);
  assert.deepEqual(await gone, ['swax stopped (exit code 3)', 'oh no']);
  await assert.rejects(c.request('hi'), /not running/);
});
test('a program that is not there', async () => {
  const c = new Client(path.join(os.tmpdir(), 'no-such-swax.exe'), []);
  assert.match(await new Promise((r) => c.once('exit', r)), /ENOENT/);
});
test('finding swax', () => {
  const has = (...files) => (p) => files.includes(p);
  const win = { platform: 'win32', home: 'C:\\U', env: { PATH: 'C:\\npm;.;C:\\b', APPDATA: 'C:\\A' } };
  assert.equal(findSwax('', { ...win, exists: has('C:\\npm\\swax.cmd', 'C:\\U\\.local\\bin\\swax.exe') }), 'C:\\U\\.local\\bin\\swax.exe');
  assert.equal(findSwax('', { ...win, exists: has('C:\\A\\npm\\swax.cmd') }), 'C:\\A\\npm\\swax.cmd');
  assert.equal(findSwax('', { ...win, exists: has('swax.exe') }), '');               // never from the open folder
  assert.equal(findSwax('C:\\x\\swax.exe', { ...win, exists: () => false }), '');
  assert.equal(findSwax('', { platform: 'darwin', home: '/U', env: { PATH: '/bin' }, exists: has('/opt/homebrew/bin/swax') }), '/opt/homebrew/bin/swax');
});
test('refuses shell metacharacters when spawning .cmd/.bat launchers', () => {
  assert.throws(() => new Client('C:\\Users\\a&calc\\swax.cmd', ['--acp']), /shell metacharacters/);
  assert.throws(() => new Client('C:\\npm\\swax.cmd', ['--acp', 'a&calc']), /shell metacharacters/);
});
