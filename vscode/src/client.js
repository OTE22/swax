// Talks to `swax --acp`: one JSON message per line over the program's stdin and stdout.
'use strict';
const { spawn, execFile } = require('node:child_process');
const { EventEmitter } = require('node:events');
const { StringDecoder } = require('node:string_decoder');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

/** The swax program: the user's setting, then the usual install folders, then PATH. '' when there is none. */
function findSwax(setting = '', { platform = process.platform, env = process.env, home = os.homedir(), exists = isFile } = {}) {
  const P = platform === 'win32' ? path.win32 : path.posix;
  if (setting.trim()) {
    const own = setting.trim().replace(/^~(?=[\\/])/, home);
    return exists(own) ? own : '';
  }
  const names = platform === 'win32' ? ['swax.exe', 'swax.cmd'] : ['swax'];
  const folders = [P.join(home, '.local', 'bin')];
  if (platform !== 'win32') folders.push('/opt/homebrew/bin', '/usr/local/bin', P.join(home, '.npm-global', 'bin'));
  folders.push(...String(env.PATH || env.Path || '').split(P.delimiter).filter((d) => P.isAbsolute(d)));
  if (env.APPDATA) folders.push(P.join(env.APPDATA, 'npm'));
  for (const dir of folders) for (const n of names) if (exists(P.join(dir, n))) return P.join(dir, n);
  return '';
}
function isFile(p) { try { return fs.statSync(p).isFile(); } catch { return false; } }

class RpcError extends Error {
  constructor(e) { super(((e && e.message) || 'swax reported an error').replace(/^bad params: /, '')); this.code = e && e.code; }
}

/** Events: 'notification' (method, params), 'request' (method, params, answer), 'exit' (reason, last messages). */
class Client extends EventEmitter {
  constructor(program, args, { cwd, env } = {}) {
    super();
    this.nextId = 1; this.waiting = new Map(); this.buffer = ''; this.complaints = ''; this.closed = false;
    const script = /\.(cmd|bat)$/i.test(program);       // npm's launcher needs cmd.exe; reject shell metacharacters
    if (script && (/[&|<>^%"\r\n\0]/.test(program) || args.some((a) => /[&|<>^%"\r\n\0]/.test(String(a))))) {
      throw new Error('Refused to launch .cmd/.bat with shell metacharacters in path or arguments.');
    }
    this.child = spawn(script ? `"${program}"` : program, args,
      { cwd, env: { ...process.env, ...env, PYTHONIOENCODING: 'utf-8' }, stdio: 'pipe', shell: script, windowsHide: true });
    const text = new StringDecoder('utf8');
    this.child.stdout.on('data', (d) => this._read(text.write(d)));
    this.child.stderr.on('data', (d) => { this.complaints = (this.complaints + d).slice(-4000); });
    this.child.stdin.on('error', () => {});
    this.child.on('error', (e) => this._end(e.message));
    this.child.on('close', (code) => this._end(`swax stopped (exit code ${code})`));
  }

  _read(chunk) {
    this.buffer += chunk;
    const lines = this.buffer.split('\n');
    this.buffer = lines.pop();
    for (const line of lines) {
      if (!line.trim()) continue;
      let m;
      try { m = JSON.parse(line); } catch { this.complaints = (this.complaints + line + '\n').slice(-4000); continue; }
      if (m.method && m.id !== undefined) this.emit('request', m.method, m.params || {}, (result) => this._write({ id: m.id, result }));
      else if (m.method) this.emit('notification', m.method, m.params || {});
      else {
        const w = this.waiting.get(m.id);
        this.waiting.delete(m.id);
        if (w) { if (m.error) w.no(new RpcError(m.error)); else w.ok(m.result); }
      }
    }
  }

  _write(m) { if (!this.closed) this.child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...m }) + '\n'); }

  request(method, params = {}) {
    if (this.closed) return Promise.reject(new Error('swax is not running'));
    return new Promise((ok, no) => {
      const id = this.nextId++;
      this.waiting.set(id, { ok, no });
      this._write({ id, method, params });
    });
  }

  notify(method, params = {}) { this._write({ method, params }); }

  _end(reason) {
    if (this.closed) return;
    this.closed = true;
    for (const w of this.waiting.values()) w.no(new Error(reason));
    this.waiting.clear();
    this.emit('exit', reason, this.complaints.trim());
  }

  /** Closing its input ends swax cleanly; what is still there after 4 seconds is ended by force. */
  stop() {
    const child = this.child;
    this.removeAllListeners('exit');
    try { child.stdin.end(); } catch { /* already gone */ }
    const timer = setTimeout(() => {
      if (child.exitCode !== null || !child.pid) return;
      if (process.platform === 'win32') execFile('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true }, () => {});
      else child.kill('SIGKILL');
    }, 4000);
    timer.unref();
    child.once('close', () => clearTimeout(timer));
  }
}

module.exports = { Client, RpcError, findSwax };
