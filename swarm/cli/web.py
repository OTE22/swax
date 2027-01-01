"""Live Web Mission Control Cockpit (`swax --web [--web-port 8787]`).

Pure-stdlib asyncio HTTP + Server-Sent Events (SSE) server attached directly to `Hub.events`:
  - GET  /                Dark-mode Mission Control dashboard (nodes, blackboard, live stream, approvals)
  - GET  /api/state       Live JSON snapshot (sessions, board, sandbox, permissions, network, pending approvals)
  - GET  /api/events      Real-time Server-Sent Events (`text/event-stream`) of every Hub event
  - POST /api/prompt      Send prompt / steer / btw / stop to any session
  - POST /api/perm        Approve or deny a pending permission request
  - POST /api/net_decide  Approve or decline a pending Swax Network confirmation
  - POST /api/board       Add a task or post a finding to the shared Swarm Blackboard

Whoever can use this page can give the agent work and approve what it does. So it opens only with the link that
swax shows (`?key=…`, new at every start; it becomes a cookie), answers only to this computer's own names, and takes
only JSON from its own page: other web pages and other users of this computer stay out. Scripts send `X-Swax-Key`.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import secrets
import time
from collections import deque
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlsplit

from swarm.artifacts import (
    render_artifact_document,
    render_gallery_html,
    render_viewer_shell,
)
from swarm.bus import _plain
from swarm.within import end_server, within

if TYPE_CHECKING:
    from swarm.hub import Hub

DEFAULT_WEB_PORT = 8787
MAX_HEADER_LINES = 100
MAX_BODY_BYTES = 1024 * 1024
MAX_CLIENTS = 100
_NUMBER = re.compile(r"[0-9]{1,9}")          # "²" is a digit for Python too
REQUEST_SECONDS = 10.0          # for a whole request to arrive
RATE_WINDOW_SECONDS = 60.0
DEFAULT_RATE_LIMIT = 300
AUTH_FAIL_LIMIT = 30
ALLOWED_PROMPT_KINDS = frozenset({"prompt", "steer", "btw", "followup", "stop"})
_REASONS = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
            413: "Content Too Large", 415: "Unsupported Media Type", 429: "Too Many Requests", 500: "Internal Server Error"}
_CLOSED = (b"<!doctype html><meta charset=utf-8><title>SWAX</title><p>Open the whole link that swax shows, with its key. "
           b"It is new at every start: <code>/web status</code> shows it again.")


class _Refused(Exception):
    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status = status


_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>SWAX · Mission Control</title>
<style nonce="@NONCE@">
  :root { --bg:#0b0f17; --card:#121826; --border:#1f2937; --fg:#e5e7eb; --muted:#94a3b8;
          --cyan:#38bdf8; --green:#22c55e; --mag:#c084fc; --yellow:#facc15; --red:#ef4444; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:Inter,system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--fg); }
  header { display:flex; align-items:center; justify-content:space-between; padding:14px 20px;
           border-bottom:1px solid var(--border); background:#0f1623; }
  header h1 { margin:0; font-size:16px; letter-spacing:1px; color:var(--cyan); }
  .pills { display:flex; gap:8px; flex-wrap:wrap; font-size:12px; }
  .pill { background:#1e293b; border:1px solid var(--border); padding:4px 10px; border-radius:999px; color:var(--muted); }
  .pill strong { color:var(--fg); }
  main { display:grid; grid-template-columns:1.1fr 1.5fr 1.1fr; gap:14px; padding:16px; max-width:1600px; margin:0 auto; }
  @media (max-width: 1000px) { main { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; display:flex; flex-direction:column; gap:10px; }
  .card h2 { margin:0; font-size:13px; text-transform:uppercase; letter-spacing:.08em; color:var(--cyan); }
  .item { background:#0d1320; border:1px solid var(--border); border-radius:8px; padding:9px 11px; font-size:13px; }
  .muted { color:var(--muted); font-size:12px; }
  .badge { display:inline-block; padding:2px 7px; border-radius:6px; font-size:11px; font-weight:600; }
  .ok { background:#052e16; color:#86efac; } .warn { background:#422006; color:#fde047; }
  .err { background:#450a0a; color:#fca5a5; } .info { background:#0c4a6e; color:#7dd3fc; }
  #events { height:420px; overflow-y:auto; font-family:ui-monospace,Consolas,monospace; font-size:12px; display:flex; flex-direction:column; gap:6px; }
  form.row { display:flex; gap:8px; }
  input, button { font:inherit; border-radius:8px; border:1px solid var(--border); padding:8px 10px; }
  input { flex:1; background:#0b1120; color:var(--fg); }
  button { background:#0ea5e9; color:#fff; font-weight:600; cursor:pointer; border:none; }
  button.sec { background:#334155; } button.okbtn { background:var(--green); } button.nobtn { background:var(--red); }
  a { color:var(--cyan); text-decoration:none; } a:hover { text-decoration:underline; } .more { float:right; font-size:11px; }
  #trouble { background:#450a0a; color:#fca5a5; padding:10px 20px; font-size:13px; } #trouble:empty { display:none; }
  .btnrow { display:flex; gap:6px; margin-top:8px; flex-wrap:wrap; }
</style>
</head>
<body>
<header>
  <h1>✦ SWAX MISSION CONTROL</h1>
  <div class="pills" id="pills"></div>
</header>
<div id="trouble" role="status"></div>
<main>
  <section class="card">
    <h2>⬡ Nodes &amp; Swax Network</h2>
    <div id="nodes"></div>
    <h2>🔑 Pending Approvals</h2>
    <div id="approvals"></div>
  </section>
  <section class="card">
    <h2>⚡ Live Event &amp; Tool Stream</h2>
    <div id="events"></div>
    <form class="row" id="promptForm">
      <input id="promptInput" placeholder="Send prompt to main session..." autocomplete="off" />
      <button type="submit">Send</button>
      <button type="button" class="nobtn" id="stop">Stop</button>
    </form>
  </section>
  <section class="card">
    <h2>▦ Swarm Blackboard</h2>
    <div id="board"></div>
    <form class="row" id="boardForm">
      <input id="boardInput" placeholder="Add shared board task..." autocomplete="off" />
      <button type="submit" class="sec">Add</button>
    </form>
    <h2>✦ Live Artifacts <a class="more" href="/artifacts">Gallery →</a></h2>
    <div id="artifacts"></div>
  </section>
</main>
<script nonce="@NONCE@">
const $ = id => document.getElementById(id);
function esc(s){ return String(s||'').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';'); }
async function post(url, body){
  try {
    const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const said = await r.json();
    if (!r.ok || said.ok === false) throw new Error(said.error || 'swax did not take it');
    trouble(''); return true;
  } catch (e) { trouble('Not done: ' + (e instanceof TypeError ? 'swax cannot be reached.' : e.message)); return false; }
}
function trouble(text){ $('trouble').textContent = text; }
function renderState(s){
  $('pills').innerHTML = [
    `<span class="pill">sandbox <strong>${esc(s.sandbox?.active||'off')}</strong></span>`,
    `<span class="pill">perm <strong>${esc(s.permissions?.mode||'default')}</strong></span>`,
    `<span class="pill">sessions <strong>${(s.sessions||[]).length}</strong></span>`,
    `<span class="pill">net <strong>${esc(s.network?.address||'offline')}</strong></span>`
  ].join('');
  $('nodes').innerHTML = (s.sessions||[]).map(n => `
    <div class="item">
      <div><strong>${esc(n.name)}</strong> <span class="badge ${n.busy?'warn':'ok'}">${n.busy?'working':'idle'}</span></div>
      <div class="muted">${esc(n.model)} · ${esc(n.root)}</div>
    </div>`).join('') || '<div class="muted">No active sessions.</div>';
  const perms = (s.pending_permissions||[]).map(p => `
    <div class="item">
      <div><span class="badge warn">PERM</span> <strong>${esc(p.tool)}</strong> ${esc(p.target)}</div>
      <div class="muted">${esc(p.reason)}</div>
      <div class="btnrow">
        <button class="okbtn" data-perm="${esc(p.req_id)}" data-do="allow_once">Allow Once</button>
        <button class="sec" data-perm="${esc(p.req_id)}" data-do="allow_session">Session</button>
        <button class="nobtn" data-perm="${esc(p.req_id)}" data-do="deny">Deny</button>
      </div>
    </div>`);
  const nets = (s.pending_network||[]).map(n => `
    <div class="item">
      <div><span class="badge info">NET ${esc(n.stage)}</span> <strong>${esc(n.from||n.to||'')}</strong></div>
      <div class="muted">${esc((n.question||'').slice(0,140))}</div>
      <div class="btnrow">
        <button class="okbtn" data-net="${esc(n.req_id)}" data-do="yes">Approve</button>
        <button class="nobtn" data-net="${esc(n.req_id)}" data-do="no">Decline</button>
      </div>
    </div>`);
  $('approvals').innerHTML = [...perms, ...nets].join('') || '<div class="muted">No pending approvals.</div>';
  const tasks = (s.board?.tasks||[]).map(t => `<div class="item"><strong>${esc(t.task_id)}</strong> <span class="badge info">${esc(t.status)}</span> ${esc(t.title)} <span class="muted">${esc(t.owner?'@'+t.owner:'')}</span></div>`);
  const finds = (s.board?.findings||[]).map(f => `<div class="item"><strong>${esc(f.finding_id)}</strong> [${esc(f.topic)}] ${esc(f.content)}</div>`);
  $('board').innerHTML = [...tasks, ...finds].join('') || '<div class="muted">Board is empty.</div>';
  const arts = (s.artifacts||[]).map(a => `<div class="item"><a href="/artifacts/${encodeURIComponent(a.artifact_id)}"><strong>${esc(a.title)}</strong></a> <span class="badge info">${esc(a.kind)}</span> <span class="badge ok">v${esc(a.current_version)}</span></div>`);
  $('artifacts').innerHTML = arts.join('') || '<div class="muted">No live artifacts yet.</div>';
}
function appendEvent(e){
  if (e.kind === 'text_delta' || e.kind === 'thinking_delta') return;
  const el = document.createElement('div');
  el.className = 'item';
  el.innerHTML = `<span class="badge info">${esc(e.session)}</span> <strong>${esc(e.kind)}</strong> <span class="muted">${esc(JSON.stringify(e.data||{}).slice(0,180))}</span>`;
  const box = $('events');
  box.appendChild(el);
  while(box.children.length > 150) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}
let _refreshTimer = null;
let _refreshPending = false;
let _first = true;
async function refresh(){
  _refreshPending = false;
  try {
    const r = await fetch('/api/state');
    if (!r.ok) return;
    const s = await r.json();
    renderState(s);
    if (_first) { _first = false; if (!$('events').children.length) (s.recent_events||[]).forEach(appendEvent); }
  } catch (_) {}                                        // es.onerror says it
}
function scheduleRefresh(){
  if (_refreshTimer) { _refreshPending = true; return; }
  _refreshTimer = setTimeout(() => {
    _refreshTimer = null;
    if (_refreshPending) { refresh(); }
  }, 600);
  refresh();
}
async function decidePerm(id, action){ await post('/api/perm', {req_id:id, action}); refresh(); }
async function decideNet(id, ok){ await post('/api/net_decide', {req_id:id, approved:ok, accepted:ok, action: ok?'draft':'decline'}); refresh(); }
async function sendStop(){ await post('/api/prompt', {to:'main', kind:'stop', text:''}); }
$('stop').addEventListener('click', sendStop);
$('approvals').addEventListener('click', ev => {        // ids come from other people: they are data, never code
  const b = ev.target.closest('button'); if (!b) return;
  if (b.dataset.perm !== undefined) decidePerm(b.dataset.perm, b.dataset.do);
  else if (b.dataset.net !== undefined) decideNet(b.dataset.net, b.dataset.do === 'yes');
});
$('promptForm').addEventListener('submit', async ev => {
  ev.preventDefault(); const v = $('promptInput').value.trim(); if(!v) return;
  if (await post('/api/prompt', {to:'main', kind:'prompt', text:v}) && $('promptInput').value.trim() === v) $('promptInput').value = '';
  refresh();
});
$('boardForm').addEventListener('submit', async ev => {
  ev.preventDefault(); const v = $('boardInput').value.trim(); if(!v) return;
  if (await post('/api/board', {action:'add_task', title:v}) && $('boardInput').value.trim() === v) $('boardInput').value = '';
  refresh();
});
refresh();
const es = new EventSource('/api/events');
let _lost = false;
es.onopen = () => { if (_lost) { _lost = false; trouble(''); refresh(); } };
es.onerror = () => {
  _lost = true;
  trouble(es.readyState === 2 ? 'This page is no longer connected. Type /web status in swax and open the link it shows.'
                              : 'swax cannot be reached. What you see here may be old. Trying again…');
};
es.onmessage = ev => {
  try {
    const parsed = JSON.parse(ev.data);
    if (parsed.kind === 'text_delta' || parsed.kind === 'thinking_delta') return;
    appendEvent(parsed);
    scheduleRefresh();
  } catch(_){}
};
</script>
</body>
</html>
"""


class WebCockpit:
    """Zero-dependency asyncio HTTP + SSE Mission Control server for a running Hub."""

    def __init__(
        self,
        hub: "Hub",
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_WEB_PORT,
        sandbox: Any = None,
        permissions: Any = None,
        main: str = "main",
        rate_limit: int = DEFAULT_RATE_LIMIT,
        auth_fail_limit: int = AUTH_FAIL_LIMIT,
    ):
        self.main = main                        # the session this page calls "main"
        self.hub = hub
        self.host = host
        self.port = port
        self.sandbox = sandbox
        self.permissions = permissions
        self.rate_limit = max(1, int(rate_limit))
        self.auth_fail_limit = max(1, int(auth_fail_limit))
        self._server: asyncio.Server | None = None
        self._recent: deque[dict[str, Any]] = deque(maxlen=150)
        self._req_times: deque[float] = deque()
        self._auth_fail_times: deque[float] = deque()
        self._sse_queues: set[asyncio.Queue[str]] = set()
        self._key = secrets.token_urlsafe(24)
        self._clients = 0
        self._writers: set[asyncio.StreamWriter] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._unsub = self.hub.events.subscribe(self._on_event)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def link(self) -> str:
        """What the person opens: the address with the key."""
        return f"{self.url}/?key={self._key}"

    def artifact_link(self, artifact_id: str) -> str:
        """Authenticated direct link to a live interactive artifact."""
        return f"{self.url}/artifacts/{quote(artifact_id, safe='')}?key={self._key}"

    @staticmethod
    def _offer(q: asyncio.Queue[str], data: str) -> None:
        if q.full():                    # a page that doesn't keep up loses the oldest lines
            q.get_nowait()
        q.put_nowait(data)

    def _on_event(self, event) -> None:
        payload = _plain(event.to_dict())
        if payload.get("session") == self.main:
            payload["session"] = "main"
        if payload.get("kind") not in ("text_delta", "thinking_delta"):       # the letters of one answer would push out all that happened
            self._recent.append(payload)
        data = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        for q in list(self._sse_queues):
            try:
                loop.call_soon_threadsafe(self._offer, q, data)
            except Exception:
                pass

    def state_snapshot(self) -> dict[str, Any]:
        sessions = [
            {
                "name": "main" if s.name == self.main else s.name,
                "model": s.harness.model_name,
                "root": str(s.workspace.root),
                "busy": s.busy,
                "last_outcome": s.last_outcome,
                "parent": s.parent,
                "sandboxed": s.sandboxed,
            }
            for s in self.hub.sessions.values()
        ]
        from swarm.net.iroh_line import relay_name
        net = self.hub.network
        net_info = (
            {
                "connected": net.connected,
                "address": net.identity.address,
                "role": net.role,
                "status": net.status,
                "visibility": getattr(net, "visibility", "public"),
                "relay": relay_name(net.relay_url),
            }
            if net is not None and net.connected else None
        )
        pending_perms: list[dict] = []
        if self.permissions is not None and self.permissions.prompter is not None:
            handler = getattr(self.permissions.prompter, "fallback", self.permissions.prompter)
            if hasattr(handler, "list_pending"):
                pending_perms = handler.list_pending()
        pending_net: list[dict] = []
        if net is not None:
            handler = getattr(net.confirm, "fallback", net.confirm)
            if hasattr(handler, "list_pending"):
                pending_net = handler.list_pending()
        return {
            "sessions": sessions,
            "board": self.hub.board.snapshot(),
            "artifacts": [a.to_dict() for a in self.hub.artifacts.list_all()],
            "sandbox": self.sandbox.describe() if self.sandbox is not None else None,
            "permissions": self.permissions.describe() if self.permissions is not None else None,
            "network": net_info,
            "pending_permissions": pending_perms,
            "pending_network": pending_net,
            "recent_events": list(self._recent)[-40:],
        }

    async def start(self) -> WebCockpit:
        self._loop = asyncio.get_running_loop()
        try:
            self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        except BaseException:
            await self.close()                              # or it goes on listening to the hub
            raise
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        self.hub.web_cockpit = self
        return self

    async def close(self) -> None:
        if getattr(self.hub, "web_cockpit", None) is self:
            self.hub.web_cockpit = None
        if self._unsub:
            self._unsub()
            self._unsub = None
        for q in list(self._sse_queues):
            try:
                self._offer(q, "")
            except Exception:
                pass
        self._sse_queues.clear()
        if self._server is not None:
            await end_server(self._server, self._writers)
            self._server = None

    async def _send_http(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        content_type: str,
        body: bytes,
        extra: str = "",
        nonce: str = "",
        csp: str | None = None,
        frame_options: str = "DENY",
    ) -> None:
        if csp is None:
            own = f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; " if nonce else ""
            csp = f"default-src 'none'; {own}base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        headers = (
            f"HTTP/1.1 {status} {_REASONS[status]}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Content-Security-Policy: {csp}\r\n"
            "X-Content-Type-Options: nosniff\r\n"
            f"X-Frame-Options: {frame_options}\r\n"
            "Referrer-Policy: no-referrer\r\n"
            f"{extra}"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(headers + body)
        await writer.drain()

    @staticmethod
    async def _read_request(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes]:
        parts = (await reader.readline()).decode("latin-1").split()
        if len(parts) < 2:
            raise _Refused(400, "this is not a web request")
        headers: dict[str, str] = {}
        for _ in range(MAX_HEADER_LINES + 1):
            line = await reader.readline()                  # asyncio refuses lines over 64 KB
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        else:
            raise _Refused(413, "too many headers")
        size = headers.get("content-length", "0")
        if not re.fullmatch(r"[0-9]{1,12}", size) or "transfer-encoding" in headers:
            raise _Refused(400, "the length of the request is missing or wrong")
        if int(size) > MAX_BODY_BYTES:
            raise _Refused(413, "the request is too big")
        return parts[0].upper(), parts[1], headers, await reader.readexactly(int(size))

    def _is_key(self, given: str) -> bool:
        return hmac.compare_digest(given.encode("utf-8", "replace"), self._key.encode())

    @property
    def _cookie(self) -> str:
        return f"swax_key_{self.port}"                      # cookies don't tell ports apart

    def _check_host(self, headers: dict[str, str]) -> None:
        host = headers.get("host", "")
        try:
            name = urlsplit(f"//{host}").hostname or ""
        except ValueError:
            name = ""
        if name not in ("127.0.0.1", "localhost", "::1", self.host.lower()):    # a foreign name that points here
            raise _Refused(403, "this address is not one of swax")

    def _rate_check(self, bucket: deque[float], limit: int) -> tuple[bool, int, int]:
        now = time.monotonic()
        cutoff = now - RATE_WINDOW_SECONDS
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry = max(1, int(RATE_WINDOW_SECONDS - (now - bucket[0])) + 1)
            return False, 0, retry
        bucket.append(now)
        return True, max(0, limit - len(bucket)), 0

    def _check(self, method: str, headers: dict[str, str]) -> None:
        """Raises for everybody but the person this page is for."""
        origin = headers.get("origin")
        if origin is not None and origin != f"http://{headers.get('host', '')}":
            raise _Refused(403, "another web page may not use swax")
        cookies = dict(c.strip().partition("=")[::2] for c in headers.get("cookie", "").split(";"))
        if not self._is_key(headers.get("x-swax-key") or cookies.get(self._cookie, "")):
            ok_auth, _, retry = self._rate_check(self._auth_fail_times, self.auth_fail_limit)
            if not ok_auth:
                raise _Refused(429, f"too many failed authentication attempts; retry in {retry}s")
            raise _Refused(401, "the key is missing or old")
        if method == "POST" and headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise _Refused(415, "send JSON")

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients += 1
        self._writers.add(writer)
        try:
            if self._clients > MAX_CLIENTS:
                return
            try:
                method, target, headers, body_bytes = await within(self._read_request(reader), REQUEST_SECONDS)
            except (ValueError, asyncio.IncompleteReadError) as exc:
                raise _Refused(400, "the request is broken") from exc
            self._check_host(headers)
            path, _, query = target.partition("?")
            qs = parse_qs(query)
            given = qs.get("key", [""])[0]
            _login_ok = (
                path == "/"
                or path == "/artifacts"
                or bool(re.fullmatch(r"/artifacts/[a-z0-9_-]+", path))
            )
            if method == "GET" and _login_ok and self._is_key(given):      # out of the address, into a cookie
                version = qs.get("v", [""])[0]
                there = f"{path}?v={version}" if re.fullmatch(r"[0-9]{1,9}", version) else path
                await self._send_http(writer, 303, "text/plain", b"", extra=(
                    f"Location: {there}\r\nSet-Cookie: {self._cookie}={self._key}; HttpOnly; SameSite=Strict; Path=/\r\n"))
                return
            try:
                self._check(method, headers)
            except _Refused as exc:
                if exc.status == 401 and method == "GET" and _login_ok:
                    await self._send_http(writer, 401, "text/html; charset=utf-8", _CLOSED)
                    return
                raise

            # Safety/control actions (Stop, Permission & Network Approvals) ALWAYS get through even under rate limit!
            is_control = False
            if method == "POST":
                if path in ("/api/perm", "/api/net_decide"):
                    is_control = True
                elif path == "/api/prompt":
                    try:
                        parsed_peek = json.loads(body_bytes) if body_bytes else {}
                        if isinstance(parsed_peek, dict) and str(parsed_peek.get("kind") or "").strip().lower() == "stop":
                            is_control = True
                    except (ValueError, RecursionError):
                        pass

            rem_rl = self.rate_limit
            if not is_control:
                ok_rl, rem_rl, retry_rl = self._rate_check(self._req_times, self.rate_limit)
                if not ok_rl:
                    await self._send_http(
                        writer, 429, "application/json",
                        json.dumps({"ok": False, "error": "rate limit exceeded"}).encode(),
                        extra=f"Retry-After: {retry_rl}\r\nX-RateLimit-Limit: {self.rate_limit}\r\nX-RateLimit-Remaining: 0\r\n",
                    )
                    return

            if method == "GET" and path == "/":
                nonce = secrets.token_urlsafe(16)
                await self._send_http(writer, 200, "text/html; charset=utf-8",
                                      _DASHBOARD_HTML.replace("@NONCE@", nonce).encode("utf-8"), nonce=nonce)
                return
            if method == "GET" and path == "/artifacts":
                nonce = secrets.token_urlsafe(16)
                page = render_gallery_html(self.hub.artifacts.list_all(), nonce=nonce)
                await self._send_http(writer, 200, "text/html; charset=utf-8", page.encode("utf-8"), nonce=nonce)
                return
            if method == "GET" and (m_art := re.fullmatch(r"/artifacts/([a-z0-9_-]+)", path)):
                aid = m_art.group(1)
                rec = self.hub.artifacts.get(aid)
                if rec is None:
                    await self._send_http(writer, 404, "text/plain; charset=utf-8", b"Artifact not found")
                    return
                v_param = qs.get("v", [""])[0]
                ver_num = int(v_param) if _NUMBER.fullmatch(v_param) else rec.current_version
                try:
                    rec.version_info(ver_num)
                except KeyError:
                    ver_num = rec.current_version
                nonce = secrets.token_urlsafe(16)
                page = render_viewer_shell(rec, ver_num, nonce=nonce)
                shell_csp = (
                    f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                    f"connect-src 'self'; frame-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                )
                await self._send_http(writer, 200, "text/html; charset=utf-8", page.encode("utf-8"), csp=shell_csp)
                return
            if method == "GET" and (m_frame := re.fullmatch(r"/artifacts/([a-z0-9_-]+)/frame", path)):
                aid = m_frame.group(1)
                v_param = qs.get("v", [""])[0]
                ver_arg = int(v_param) if _NUMBER.fullmatch(v_param) else None
                try:
                    rec, ver, content = self.hub.artifacts.read_content(aid, version=ver_arg)
                except (LookupError, KeyError):
                    await self._send_http(writer, 404, "text/plain; charset=utf-8", b"Artifact version not found")
                    return
                doc = render_artifact_document(rec, ver, content)
                # Strict opaque-origin sandbox CSP: artifact JS can run locally but NEVER access cockpit cookies or APIs
                frame_csp = (
                    "sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
                )
                await self._send_http(
                    writer,
                    200,
                    "text/html; charset=utf-8",
                    doc.encode("utf-8"),
                    csp=frame_csp,
                    frame_options="SAMEORIGIN",
                )
                return
            if method == "GET" and path == "/api/artifacts":
                raw = json.dumps(
                    {"ok": True, "artifacts": [a.to_dict() for a in self.hub.artifacts.list_all()]},
                    ensure_ascii=False,
                ).encode("utf-8")
                await self._send_http(writer, 200, "application/json; charset=utf-8", raw)
                return
            if method == "GET" and (m_api := re.fullmatch(r"/api/artifacts/([a-z0-9_-]+)", path)):
                rec = self.hub.artifacts.get(m_api.group(1))
                if rec is None:
                    await self._send_http(writer, 404, "application/json", b'{"ok":false,"error":"artifact not found"}')
                    return
                raw = json.dumps({"ok": True, "artifact": rec.to_dict()}, ensure_ascii=False).encode("utf-8")
                await self._send_http(writer, 200, "application/json; charset=utf-8", raw)
                return
            if method == "GET" and (m_exp := re.fullmatch(r"/api/artifacts/([a-z0-9_-]+)/export", path)):
                aid = m_exp.group(1)
                v_param = qs.get("v", [""])[0]
                ver_arg = int(v_param) if _NUMBER.fullmatch(v_param) else None
                try:
                    rec, ver, content = self.hub.artifacts.read_content(aid, version=ver_arg)
                except (LookupError, KeyError):
                    await self._send_http(writer, 404, "application/json", b'{"ok":false,"error":"artifact not found"}')
                    return
                doc = render_artifact_document(rec, ver, content)
                disp = f'Content-Disposition: attachment; filename="{rec.artifact_id}-v{ver.version}.html"\r\n'
                exp_csp = (
                    "sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; img-src data: blob:; font-src data:; base-uri 'none'; frame-ancestors 'none'"
                )
                await self._send_http(writer, 200, "text/html; charset=utf-8", doc.encode("utf-8"), extra=disp, csp=exp_csp)
                return
            if method == "GET" and path == "/api/state":
                raw = json.dumps(_plain(self.state_snapshot()), ensure_ascii=False).encode("utf-8")
                await self._send_http(writer, 200, "application/json; charset=utf-8", raw)
                return
            if method == "GET" and path == "/api/events":
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"X-Content-Type-Options: nosniff\r\n"
                    b"Connection: keep-alive\r\n\r\n"
                )
                await writer.drain()
                q: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
                self._sse_queues.add(q)
                try:
                    while True:
                        try:
                            chunk = await within(q.get(), timeout=20.0)
                        except asyncio.TimeoutError:
                            writer.write(b": keepalive\n\n")
                            await writer.drain()
                            continue
                        if not chunk:
                            break
                        writer.write(chunk.encode("utf-8"))
                        await writer.drain()
                finally:
                    self._sse_queues.discard(q)
                return
            if method == "POST" and path.startswith("/api/"):
                try:
                    payload = json.loads(body_bytes) if body_bytes else {}
                except (ValueError, RecursionError) as exc:
                    raise _Refused(400, "this is not JSON") from exc
                if not isinstance(payload, dict):
                    raise _Refused(400, "send one JSON object")
                try:
                    res = await self._handle_post(path, payload)
                except LookupError as exc:
                    res = {"ok": False, "error": str(exc.args[0]) if exc.args else "not found"}
                except ValueError as exc:
                    raise _Refused(400, str(exc) or "invalid input") from exc
                raw = json.dumps(_plain(res), ensure_ascii=False).encode("utf-8")
                await self._send_http(
                    writer, 200, "application/json; charset=utf-8", raw,
                    extra=f"X-RateLimit-Limit: {self.rate_limit}\r\nX-RateLimit-Remaining: {rem_rl}\r\n",
                )
                return
            await self._send_http(writer, 404, "application/json", b'{"error":"not found"}')
        except (asyncio.TimeoutError, ConnectionError):         # too slow, or gone
            pass
        except Exception as exc:
            status, why = (exc.status, str(exc)) if isinstance(exc, _Refused) else (500, "swax could not do this")
            try:
                await self._send_http(writer, status, "application/json", json.dumps({"ok": False, "error": why}).encode())
            except Exception:
                pass
        finally:
            self._clients -= 1
            self._writers.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "/api/prompt":
            to = str(body.get("to") or "main").strip()
            kind = str(body.get("kind") or "prompt").strip().lower()
            if kind not in ALLOWED_PROMPT_KINDS:
                raise _Refused(400, f"unsupported prompt kind {kind!r}")
            text = str(body.get("text") or "")
            if kind != "stop" and not text.strip():
                raise _Refused(400, "text is required")
            sent = self.hub.send(self.main if to == "main" else to, kind, text, sender="web")
            if sent is not None and sent.done() and not sent.cancelled() and isinstance(sent.exception(), KeyError):
                return {"ok": False, "error": f"there is no session {to!r}"}
            return {"ok": True}
        if path == "/api/perm":
            req_id = str(body.get("req_id") or "").strip()
            if not req_id:
                raise _Refused(400, "req_id is required")
            if self.permissions is None or self.permissions.prompter is None:
                return {"ok": False, "error": "no permission prompter"}
            handler = getattr(self.permissions.prompter, "fallback", self.permissions.prompter)
            if not hasattr(handler, "decide"):
                return {"ok": False, "error": "answer this in the editor"}
            ok = handler.decide(req_id, str(body.get("action", "deny")),
                                rule=str(body.get("rule", "")))
            return {"ok": ok}
        if path == "/api/net_decide":
            req_id = str(body.get("req_id") or "").strip()
            if not req_id:
                raise _Refused(400, "req_id is required")
            net = self.hub.network
            if net is None:
                return {"ok": False, "error": "not connected to Swax Network"}
            handler = getattr(net.confirm, "fallback", net.confirm)
            try:
                ok = handler.decide(req_id, body) if hasattr(handler, "decide") else False
            except ValueError as exc:
                raise _Refused(400, str(exc)) from None
            return {"ok": ok}
        if path == "/api/board":
            action = str(body.get("action") or "add_task")
            if action == "add_task":
                title = str(body.get("title") or "").strip()
                if not title:
                    raise _Refused(400, "title is required")
                t = self.hub.board.add_task(title, str(body.get("description", "")), created_by="web")
                return {"ok": True, "task": t.to_dict()}
            if action == "post_finding":
                content = str(body.get("content") or "").strip()
                if not content:
                    raise _Refused(400, "content is required")
                f = self.hub.board.post_finding(str(body.get("topic", "general")), content, author="web")
                return {"ok": True, "finding": f.to_dict()}
            if action == "clear":
                self.hub.board.clear()
                return {"ok": True}
            raise _Refused(400, f"unknown board action {action!r}")
        if path == "/api/artifacts":
            rec = self.hub.artifacts.publish(
                title=str(body.get("title") or "Untitled Artifact"),
                content=str(body.get("content") or ""),
                kind=str(body.get("kind") or "html"),
                artifact_id=str(body.get("artifact_id") or ""),
                summary=str(body.get("summary") or ""),
                author="web",
            )
            return {"ok": True, "artifact": rec.to_dict()}
        if m_rb := re.fullmatch(r"/api/artifacts/([a-z0-9_-]+)/rollback", path):
            raw_ver = body.get("version")
            if raw_ver is None or isinstance(raw_ver, bool):
                raise _Refused(400, "version integer is required")
            try:
                ver = int(raw_ver)
            except (TypeError, ValueError, OverflowError) as exc:
                raise _Refused(400, "version must be a positive integer") from exc
            if ver < 1:
                raise _Refused(400, "version must be >= 1")
            rec = self.hub.artifacts.rollback(m_rb.group(1), ver, author="web")
            return {"ok": True, "artifact": rec.to_dict()}
        raise _Refused(404, "unknown endpoint")
