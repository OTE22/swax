"""Live Two-Way Channels for swax (inspired by Claude Code Channels).

Channels let external chat apps, webhooks, CI/CD alerts, and Claude-compatible MCP channel
servers push real-time events directly into a running swax session and receive replies back:

  - `fakechat`  Built-in local dark-mode chat UI + JSON API for instant dev/testing
  - `webhook`   Authenticated local HTTP webhook receiver (Bearer secret or HMAC-SHA256)
  - `telegram`  Pure-stdlib Telegram Bot API long-polling bridge (no Bun/Node required)
  - `mcp`       Claude-compatible stdio MCP channel server speaking:
                  * `notifications/claude/channel` (inbound push events)
                  * `notifications/claude/channel/permission_request` (outbound approval relay)
                  * `notifications/claude/channel/permission` (inbound allow/deny verdict)

Security model:
  - Strict sender-ID allowlists persisted in `~/.swax/channels/allowlist.json` (keyed on
    sender identity, NEVER room/group ID).
  - 6-character pairing code flow for unknown senders; local human approves via
    `/channels pair <channel> <code>` before any message reaches the agent.
  - Opt-in Permission Relay (`permission_relay=True`): forwards pending permission prompts
    to paired channel senders / MCP channel servers; first valid answer wins across
    terminal, WebCockpit, and channel.
  - Inbound messages are wrapped in sanitized `<channel source="..." chat_id="..." sender_id="...">`
    tags and routed as a prompt (when idle) or follow-up (when busy).
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import html as _html
import json
import os
import re
import secrets
import shutil
import signal
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic_ai.toolsets import FunctionToolset

from swarm import paths as _paths
from swarm.auth import _changing, _read_object
from swarm.security.sandbox import scrub_env
from swarm.tools import processes
from swarm.within import end_server, within

if TYPE_CHECKING:
    from swarm.hub import Hub

CHANNEL_TOOL_NAMES = ["channel_reply", "list_channels"]
DEFAULT_FAKECHAT_PORT = 8791
DEFAULT_WEBHOOK_PORT = 8792
PAIRING_TTL_SECONDS = 600.0
MAX_PENDING_PAIRINGS = 20        # of one channel: everybody can write to a Telegram bot
MAX_KEPT_MESSAGES = 200
MAX_CHANNEL_BODY_BYTES = 512 * 1024
MAX_CHANNEL_CLIENTS = 64
CHANNEL_RATE_WINDOW = 60.0
CHANNEL_RATE_LIMIT = 180
CHANNEL_AUTH_FAIL_LIMIT = 30
_FRAME_RE = re.compile(r"<(\s*/?\s*)channel\b", re.IGNORECASE)
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
_ATTR_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PERM_VERDICT_RE = re.compile(r"^\s*(allow|yes|approve|ok|deny|no|reject)\s+([a-zA-Z0-9_-]{3,20})\s*$", re.IGNORECASE)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_pair_code() -> str:
    return "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(6))


def _esc_attr(val: str) -> str:
    return _html.escape(str(val or ""), quote=True).replace("\n", " ").replace("\r", " ")[:180]


def format_channel_xml(
    source: str,
    content: str,
    *,
    chat_id: str = "",
    sender_id: str = "",
    meta: dict[str, Any] | None = None,
) -> str:
    """Wrap an inbound channel event in Claude Code's `<channel ...>...</channel>` envelope."""
    attrs: list[str] = [f'source="{_esc_attr(source)}"']
    if chat_id:
        attrs.append(f'chat_id="{_esc_attr(chat_id)}"')
    if sender_id:
        attrs.append(f'sender_id="{_esc_attr(sender_id)}"')
    for k, v in (meta or {}).items():
        clean_k = _ATTR_KEY_RE.sub("_", str(k)).strip("_")
        if not clean_k or clean_k in ("source", "chat_id", "sender_id"):
            continue
        attrs.append(f'{clean_k}="{_esc_attr(str(v))}"')
    # what a stranger writes must not end the frame, or open one in the name of somebody else
    safe_body = _FRAME_RE.sub(r"<\1channel_text", str(content or ""))
    return f"<channel {' '.join(attrs)}>\n{safe_body}\n</channel>"


@dataclass
class PendingPairing:
    code: str
    channel: str
    sender_id: str
    chat_id: str
    display_name: str = ""
    created_at: float = field(default_factory=time.monotonic)

    @property
    def expired(self) -> bool:
        return (time.monotonic() - self.created_at) > PAIRING_TTL_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "channel": self.channel,
            "sender_id": self.sender_id,
            "chat_id": self.chat_id,
            "display_name": self.display_name,
            "age_seconds": int(time.monotonic() - self.created_at),
        }


class AllowlistStore:
    """Persistent sender-ID allowlists stored privately in `~/.swax/channels/allowlist.json`."""

    @property
    def path(self) -> Path:
        return _paths.channels_dir() / "allowlist.json"

    def _read(self) -> dict[str, list[str]]:
        try:
            raw = _read_object(self.path) or {}
        except OSError:
            raw = {}
        return {
            str(k): [str(x) for x in v if str(x).strip()]
            for k, v in raw.items()
            if isinstance(v, list)
        }

    @property
    def problem(self) -> str:
        """Why nobody is on the lists although there is a file."""
        try:
            return "" if _read_object(self.path) is not None else f"There is a mistake in {self.path}, so nobody is allowed until it is repaired."
        except OSError as exc:
            return f"{self.path} can't be read: {exc.strerror or exc}"

    def list_senders(self, channel: str | None = None) -> dict[str, list[str]]:
        data = self._read()
        if channel is not None:
            channel = channel.strip().lower()
            return {channel: list(data.get(channel, []))}
        return data

    def is_allowed(self, channel: str, sender_id: str) -> bool:
        sid = str(sender_id or "").strip()
        if not sid:
            return False
        allowed = self._read().get(channel.strip().lower(), [])
        return sid in allowed

    def add(self, channel: str, sender_id: str) -> bool:
        sid = str(sender_id or "").strip()
        if not sid:
            raise ValueError("sender_id cannot be empty")
        with _changing(self.path) as data:
            key = channel.strip().lower()
            there = data[key] if isinstance(data.get(key), list) else []
            new = sid not in map(str, there)
            data[key] = [*there, sid] if new else there
        return new

    def remove(self, channel: str, sender_id: str) -> bool:
        sid = str(sender_id or "").strip()
        if not self.is_allowed(channel, sid):
            return False
        with _changing(self.path) as data:
            key = channel.strip().lower()
            data[key] = [s for s in data.get(key) or [] if str(s) != sid]
        return True


# ── Channel Base & Implementations ────────────────────────────────────────────────────────────

class BaseChannel:
    kind: Literal["fakechat", "webhook", "telegram", "mcp"] = "fakechat"

    def __init__(self, manager: ChannelManager, name: str, *, permission_relay: bool = False):
        self.manager = manager
        self.name = name
        self.permission_relay = permission_relay
        self.running = False
        self.problem = ""                      # why it does not work just now
        self.main = ""                         # the session that gets the messages; "" = the manager's
        self.last_chats: dict[str, str] = {}   # sender_id -> last chat_id (for permission relay targeting)

    @property
    def endpoint(self) -> str:
        return ""

    async def start(self) -> None:
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def send_reply(self, chat_id: str, text: str) -> bool:
        raise NotImplementedError

    async def relay_permission_request(self, req_id: str, tool: str, target: str, reason: str) -> None:
        """Forward a permission prompt to paired senders on this channel."""
        if not self.permission_relay or not self.running:
            return
        msg = (
            f"[Permission Request `{req_id}`]\n"
            f"Tool: {tool}\nTarget: {target[:160]}\nReason: {reason[:200]}\n"
            f"Reply `allow {req_id}` or `deny {req_id}`."
        )
        seen_chats: set[str] = set()
        for sid in self.manager.allowlist.list_senders(self.name).get(self.name, []):
            cid = self.last_chats.get(sid) or sid
            if cid and cid not in seen_chats:
                seen_chats.add(cid)
                try:
                    await self.send_reply(cid, msg)
                except Exception:
                    pass

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "running": self.running,
            "endpoint": self.endpoint,
            "problem": self.problem,
            "permission_relay": self.permission_relay,
            "paired_senders": self.manager.allowlist.list_senders(self.name).get(self.name, []),
        }


# ── Local HTTP Helper ─────────────────────────────────────────────────────────────────────────

class _HttpRejection(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _check_rate_window(bucket: deque[float], limit: int) -> tuple[bool, int, int]:
    now = time.monotonic()
    cutoff = now - CHANNEL_RATE_WINDOW
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        retry = max(1, int(CHANNEL_RATE_WINDOW - (now - bucket[0])) + 1)
        return False, 0, retry
    bucket.append(now)
    return True, max(0, limit - len(bucket)), 0


async def _read_http(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes]:
    first = (await reader.readline()).decode("latin-1").split()
    if len(first) < 2:
        raise _HttpRejection(400, "malformed HTTP request")
    headers: dict[str, str] = {}
    for _ in range(100):
        line = await reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        k, _, v = line.decode("latin-1").partition(":")
        headers[k.strip().lower()] = v.strip()
    else:
        raise _HttpRejection(413, "too many headers")
    if "transfer-encoding" in headers:
        raise _HttpRejection(400, "transfer-encoding is not supported")
    cl_raw = headers.get("content-length", "0")
    if not re.fullmatch(r"[0-9]{1,12}", cl_raw):
        raise _HttpRejection(400, "invalid content-length")
    size = int(cl_raw)
    if size > MAX_CHANNEL_BODY_BYTES:
        raise _HttpRejection(413, "request body too large")
    body = await reader.readexactly(size) if size else b""
    return first[0].upper(), first[1], headers, body


def _check_localhost_and_origin(headers: dict[str, str], *, require_json_for_post: bool = False, method: str = "GET") -> str:
    """Block DNS rebinding (non-localhost Host), cross-origin browser CSRF, and non-JSON POSTs."""
    host_raw = headers.get("host", "")
    try:
        host_name = (urlsplit(f"//{host_raw}").hostname or "").lower()
    except ValueError:
        host_name = ""
    if host_name not in ("127.0.0.1", "localhost", "::1"):
        return "localhost host required"
    origin = headers.get("origin")
    if origin is not None and origin != f"http://{host_raw}":
        return "cross-origin requests are forbidden"
    if require_json_for_post and method == "POST":
        ctype = headers.get("content-type", "").partition(";")[0].strip().lower()
        if ctype != "application/json":
            return "Content-Type: application/json required"
    return ""


async def _write_http(
    writer: asyncio.StreamWriter,
    status: int,
    content_type: str,
    body: bytes,
    *,
    csp: str = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    extra: str = "",
) -> None:
    reasons = {200: "OK", 202: "Accepted", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 413: "Content Too Large", 415: "Unsupported Media Type", 429: "Too Many Requests", 500: "Internal Server Error"}
    head = (
        f"HTTP/1.1 {status} {reasons.get(status, 'OK')}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Content-Security-Policy: {csp}\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        "X-Frame-Options: DENY\r\n"
        "Referrer-Policy: no-referrer\r\n"
        f"{extra}"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(head + body)
    await writer.drain()


class LocalHttpChannel(BaseChannel):
    """A channel that other programs of this computer reach under a port."""

    host = "127.0.0.1"
    port = 0
    any_port = False                # nobody asked for this one: take the next that is free (another swax may have it)

    def __init__(self, manager: ChannelManager, name: str, *, permission_relay: bool = False):
        super().__init__(manager, name, permission_relay=permission_relay)
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        for port in (*range(self.port, min(self.port + 10, 65536)), 0) if self.any_port else (self.port,):
            try:
                self._server = await asyncio.start_server(self._handle, self.host, port)
                break
            except OSError as exc:
                if self.any_port and port:
                    continue
                if exc.errno in (errno.EADDRINUSE, 10048):
                    raise ValueError(f"port {port} is already in use. Take another one, or leave --port out") from exc
                if exc.errno in (errno.EACCES, 10013):
                    raise ValueError(f"the system does not allow port {port}. Take another one, or leave --port out") from exc
                raise
        self.port = int(self._server.sockets[0].getsockname()[1])
        self.running = True

    async def stop(self) -> None:
        self.running = False
        server, self._server = self._server, None
        if server is not None:
            await end_server(server, self._writers)


# ── 1. Fakechat Local Dev Channel ─────────────────────────────────────────────────────────────

_FAKECHAT_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>SWAX · Fakechat Channel</title>
<style nonce="@NONCE@">
  :root { --bg:#0b0f17; --card:#121826; --border:#1f2937; --fg:#e5e7eb; --muted:#94a3b8; --cyan:#38bdf8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:Inter,system-ui,sans-serif; background:var(--bg); color:var(--fg); display:flex; flex-direction:column; height:100vh; }
  header { padding:12px 18px; background:#0f1623; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; }
  header h1 { margin:0; font-size:15px; color:var(--cyan); }
  #msgs { flex:1; overflow-y:auto; padding:16px; display:flex; flex-direction:column; gap:10px; max-width:860px; width:100%; margin:0 auto; }
  .m { padding:10px 13px; border-radius:10px; border:1px solid var(--border); background:var(--card); font-size:13px; white-space:pre-wrap; }
  .m.in { align-self:flex-end; background:#0c4a6e; border-color:#0284c7; max-width:78%; }
  .m.out { align-self:flex-start; max-width:82%; }
  .meta { font-size:11px; color:var(--muted); margin-bottom:4px; }
  form { display:flex; gap:8px; padding:12px 16px; border-top:1px solid var(--border); background:#0f1623; }
  input, button { font:inherit; border-radius:8px; padding:8px 11px; border:1px solid var(--border); }
  input { background:#0b1120; color:var(--fg); }
  #note { font-size:12px; color:var(--muted); } #note.bad { color:#fca5a5; }
  #sender { width:140px; } #text { flex:1; }
  button { background:#0284c7; color:#fff; border:none; font-weight:600; cursor:pointer; }
</style>
</head>
<body>
<header><h1>✦ SWAX Fakechat Dev Channel</h1><span id="note">Local testing bridge</span></header>
<div id="msgs"></div>
<form id="f">
  <input id="sender" value="dev-user" placeholder="sender_id" />
  <input id="text" placeholder="Message swax (or 'allow <req_id>' / 'deny <req_id>')..." autocomplete="off" />
  <button type="submit">Send</button>
</form>
<script nonce="@NONCE@">
const msgs = document.getElementById('msgs');
function esc(s){ return String(s||'').replace(/[&<>"']/g, c => '&#'+c.charCodeAt(0)+';'); }
const note = document.getElementById('note'), said = note.textContent;
function tell(bad){ note.textContent = bad || said; note.className = bad ? 'bad' : ''; }
async function load(){
  let d;
  try {
    const r = await fetch('/messages');
    if (!r.ok) return tell(r.status === 401 ? 'This page is old. Open the link that swax shows now.' : 'swax is busy, trying again…');
    d = await r.json(); tell('');
  } catch (_) { return tell('swax cannot be reached. Trying again…'); }
  msgs.innerHTML = (d.messages||[]).map(m => `<div class="m ${m.direction==='in'?'in':'out'}"><div class="meta">${esc(m.sender_id||m.direction)} · ${esc(m.ts)}</div>${esc(m.text)}</div>`).join('');
  msgs.scrollTop = msgs.scrollHeight;
}
document.getElementById('f').addEventListener('submit', async ev => {
  ev.preventDefault();
  const text = document.getElementById('text').value.trim();
  const sender_id = document.getElementById('sender').value.trim() || 'dev-user';
  if (!text) return;
  try {
    const r = await fetch('/send', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({sender_id, chat_id:sender_id, content:text})});
    if (!r.ok) return tell('Not sent. Please try again.');
    if (document.getElementById('text').value.trim() === text) document.getElementById('text').value = '';
  } catch (_) { return tell('Not sent: swax cannot be reached.'); }
  load();
});
load();
setInterval(load, 1500);
</script>
</body>
</html>"""


class FakechatChannel(LocalHttpChannel):
    """Local interactive dev/demo chat bridge on 127.0.0.1 (just like Claude Code's fakechat plugin)."""

    kind = "fakechat"

    def __init__(self, manager: ChannelManager, name: str = "fakechat", *, port: int = DEFAULT_FAKECHAT_PORT,
                 permission_relay: bool = True, secret: str = "", rate_limit: int = CHANNEL_RATE_LIMIT):
        super().__init__(manager, name, permission_relay=permission_relay)
        self.host = "127.0.0.1"
        self.port = port
        self.secret = secret or secrets.token_urlsafe(18)
        self.rate_limit = max(1, int(rate_limit))
        self._clients = 0
        self._req_times: deque[float] = deque()
        self._auth_fail_times: deque[float] = deque()
        self.messages: list[dict[str, Any]] = []

    @property
    def endpoint(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def link(self) -> str:
        return f"{self.endpoint}/?key={self.secret}"

    @property
    def _cookie_name(self) -> str:
        return f"swax_fakechat_{self.port}"

    def _is_authed(self, headers: dict[str, str]) -> bool:
        given = headers.get("x-swax-channel-secret", "").strip()
        if not given:
            cookies = dict(c.strip().partition("=")[::2] for c in headers.get("cookie", "").split(";"))
            given = cookies.get(self._cookie_name, "").strip()
        return bool(given) and hmac.compare_digest(given.encode("utf-8"), self.secret.encode("utf-8"))

    async def send_reply(self, chat_id: str, text: str) -> bool:
        self.messages.append({
            "direction": "out",
            "chat_id": chat_id,
            "sender_id": "swax",
            "text": text,
            "ts": _utc_now(),
        })
        del self.messages[:-MAX_KEPT_MESSAGES]
        return True

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients += 1
        self._writers.add(writer)
        try:
            if self._clients > MAX_CHANNEL_CLIENTS:
                return
            method, target, headers, body = await within(_read_http(reader), 10.0)
            if bad := _check_localhost_and_origin(headers, require_json_for_post=True, method=method):
                code = 415 if "Content-Type" in bad else 403
                await _write_http(writer, code, "application/json", json.dumps({"ok": False, "error": bad}).encode("utf-8"))
                return
            path, _, query = target.partition("?")
            given_key = parse_qs(query).get("key", [""])[0]
            if method == "GET" and path == "/" and given_key and hmac.compare_digest(given_key.encode("utf-8"), self.secret.encode("utf-8")):
                await _write_http(
                    writer, 303, "text/plain", b"",
                    extra=f"Location: /\r\nSet-Cookie: {self._cookie_name}={self.secret}; HttpOnly; SameSite=Strict; Path=/\r\n",
                )
                return
            if not self._is_authed(headers):
                ok_af, _, retry_af = _check_rate_window(self._auth_fail_times, CHANNEL_AUTH_FAIL_LIMIT)
                if not ok_af:
                    await _write_http(writer, 429, "application/json", b'{"ok":false,"error":"too many failed auth attempts"}', extra=f"Retry-After: {retry_af}\r\n")
                    return
                await _write_http(writer, 401, "application/json", b'{"ok":false,"error":"channel secret required (?key= or X-Swax-Channel-Secret)"}')
                return
            ok_rl, rem_rl, retry_rl = _check_rate_window(self._req_times, self.rate_limit)
            if not ok_rl:
                await _write_http(
                    writer, 429, "application/json", b'{"ok":false,"error":"rate limit exceeded"}',
                    extra=f"Retry-After: {retry_rl}\r\nX-RateLimit-Limit: {self.rate_limit}\r\nX-RateLimit-Remaining: 0\r\n",
                )
                return
            rl_hdr = f"X-RateLimit-Limit: {self.rate_limit}\r\nX-RateLimit-Remaining: {rem_rl}\r\n"
            if method == "GET" and path == "/":
                nonce = secrets.token_urlsafe(12)
                csp = f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
                await _write_http(writer, 200, "text/html; charset=utf-8", _FAKECHAT_HTML.replace("@NONCE@", nonce).encode("utf-8"), csp=csp, extra=rl_hdr)
                return
            if method == "GET" and path == "/messages":
                raw = json.dumps({"ok": True, "messages": self.messages}).encode("utf-8")
                await _write_http(writer, 200, "application/json; charset=utf-8", raw, extra=rl_hdr)
                return
            if method == "POST" and path == "/send":
                try:
                    data = json.loads(body) if body else {}
                except ValueError as exc:
                    raise _HttpRejection(400, "invalid JSON") from exc
                if not isinstance(data, dict):
                    raise _HttpRejection(400, "JSON object required")
                sender_id = str(data.get("sender_id") or "dev-user").strip()
                chat_id = str(data.get("chat_id") or sender_id).strip()
                content = str(data.get("content") or data.get("text") or "").strip()
                meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                self.messages.append({"direction": "in", "chat_id": chat_id, "sender_id": sender_id, "text": content, "ts": _utc_now()})
                del self.messages[:-MAX_KEPT_MESSAGES]
                res = await self.manager.handle_inbound(
                    self, sender_id=sender_id, chat_id=chat_id, content=content, meta=meta,
                )
                await _write_http(writer, 200, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"), extra=rl_hdr)
                return
            await _write_http(writer, 404, "application/json", b'{"ok":false,"error":"not found"}')
        except _HttpRejection as rej:
            try:
                await _write_http(writer, rej.status, "application/json", json.dumps({"ok": False, "error": str(rej)}).encode("utf-8"))
            except Exception:
                pass
        except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            try:
                await _write_http(writer, 500, "application/json", b'{"ok":false,"error":"internal channel error"}')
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


# ── 2. Authenticated Webhook Push Channel ─────────────────────────────────────────────────────

class WebhookChannel(LocalHttpChannel):
    """Local authenticated HTTP webhook push receiver (Bearer secret or X-Hub-Signature-256 HMAC)."""

    kind = "webhook"

    def __init__(self, manager: ChannelManager, name: str = "webhook", *, port: int = DEFAULT_WEBHOOK_PORT,
                 secret: str = "", permission_relay: bool = False, rate_limit: int = CHANNEL_RATE_LIMIT):
        super().__init__(manager, name, permission_relay=permission_relay)
        self.host = "127.0.0.1"
        self.port = port
        self.secret = secret or secrets.token_urlsafe(24)
        self.rate_limit = max(1, int(rate_limit))
        self._clients = 0
        self._req_times: deque[float] = deque()
        self._auth_fail_times: deque[float] = deque()
        self.outbox: list[dict[str, Any]] = []

    @property
    def endpoint(self) -> str:
        return f"http://{self.host}:{self.port}/event"

    def _verify_auth(self, headers: dict[str, str], raw_body: bytes) -> bool:
        token = headers.get("x-swax-channel-secret", "").strip()
        if not token:
            auth = headers.get("authorization", "").strip()
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        if token and hmac.compare_digest(token.encode("utf-8"), self.secret.encode("utf-8")):
            return True
        sig = headers.get("x-hub-signature-256", "").strip()
        if sig.startswith("sha256="):
            expected = "sha256=" + hmac.new(self.secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8"))
        return False

    async def send_reply(self, chat_id: str, text: str) -> bool:
        self.outbox.append({"chat_id": chat_id, "text": text, "ts": _utc_now()})
        del self.outbox[:-MAX_KEPT_MESSAGES]
        return True

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients += 1
        self._writers.add(writer)
        try:
            if self._clients > MAX_CHANNEL_CLIENTS:
                return
            method, target, headers, body = await within(_read_http(reader), 10.0)
            if bad := _check_localhost_and_origin(headers, require_json_for_post=True, method=method):
                code = 415 if "Content-Type" in bad else 403
                await _write_http(writer, code, "application/json", json.dumps({"ok": False, "error": bad}).encode("utf-8"))
                return
            path = target.partition("?")[0]
            if method != "POST" or path not in ("/event", "/"):
                await _write_http(writer, 404, "application/json", b'{"ok":false,"error":"POST /event expected"}')
                return
            if not self._verify_auth(headers, body):
                ok_af, _, retry_af = _check_rate_window(self._auth_fail_times, CHANNEL_AUTH_FAIL_LIMIT)
                if not ok_af:
                    await _write_http(writer, 429, "application/json", b'{"ok":false,"error":"too many failed auth attempts"}', extra=f"Retry-After: {retry_af}\r\n")
                    return
                await _write_http(writer, 401, "application/json", b'{"ok":false,"error":"invalid webhook secret or signature"}')
                return
            ok_rl, rem_rl, retry_rl = _check_rate_window(self._req_times, self.rate_limit)
            if not ok_rl:
                await _write_http(
                    writer, 429, "application/json", b'{"ok":false,"error":"rate limit exceeded"}',
                    extra=f"Retry-After: {retry_rl}\r\nX-RateLimit-Limit: {self.rate_limit}\r\nX-RateLimit-Remaining: 0\r\n",
                )
                return
            try:
                data = json.loads(body) if body else {}
            except ValueError as exc:
                raise _HttpRejection(400, "invalid JSON") from exc
            if not isinstance(data, dict):
                raise _HttpRejection(400, "JSON object required")
            sender_id = str(data.get("sender_id") or data.get("source") or "webhook").strip()
            chat_id = str(data.get("chat_id") or sender_id).strip()
            content = str(data.get("content") or data.get("text") or json.dumps(data, ensure_ascii=False))
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            res = await self.manager.handle_inbound(
                self, sender_id=sender_id, chat_id=chat_id, content=content, meta=meta,
            )
            code = 202 if res.get("accepted") else 403
            rl_hdr = f"X-RateLimit-Limit: {self.rate_limit}\r\nX-RateLimit-Remaining: {rem_rl}\r\n"
            await _write_http(writer, code, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"), extra=rl_hdr)
        except _HttpRejection as rej:
            try:
                await _write_http(writer, rej.status, "application/json", json.dumps({"ok": False, "error": str(rej)}).encode("utf-8"))
            except Exception:
                pass
        except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            try:
                await _write_http(writer, 500, "application/json", b'{"ok":false,"error":"internal webhook error"}')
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

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), "secret_hint": f"{self.secret[:6]}…"}


# ── 3. Pure-Stdlib Telegram Bot Long-Polling Channel ──────────────────────────────────────────

def _telegram_parts(text: str) -> list[str]:
    """Telegram takes 4,096 units in one message (an emoji is two): cut where a line ends."""
    parts = []
    while text.strip():
        cut = 4000
        while len(text[:cut].encode("utf-16-le", "surrogatepass")) // 2 > 4096:
            cut = cut * 3 // 4
        if len(text) > cut and (line := text.rfind("\n", cut // 2, cut)) > 0:
            cut = line
        parts.append(text[:cut])
        text = text[cut:].removeprefix("\n")
    return [p for p in parts if p.strip()]


class TelegramChannel(BaseChannel):
    """Pure-stdlib Telegram Bot API channel (sender-ID pairing, two-way reply, permission relay)."""

    kind = "telegram"

    def __init__(self, manager: ChannelManager, name: str = "telegram", *, token: str = "",
                 permission_relay: bool = True, api_base: str = "https://api.telegram.org"):
        super().__init__(manager, name, permission_relay=permission_relay)
        self.token = (token or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        self.api_base = api_base.rstrip("/")
        self._task: asyncio.Task | None = None
        self._offset = 0
        self.bot = ""

    @property
    def endpoint(self) -> str:
        return f"https://t.me/{self.bot}" if self.bot else "telegram-bot-api (long-polling)"

    def _api_call_sync(self, method: str, payload: dict[str, Any], timeout: float = 35.0) -> dict[str, Any]:
        parsed = urlsplit(self.api_base)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" and not (parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")):
            raise ValueError(f"Telegram api_base must use https:// (got {self.api_base!r})")
        url = f"{self.api_base}/bot{self.token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_CHANNEL_BODY_BYTES + 1)
            if len(raw) > MAX_CHANNEL_BODY_BYTES:
                raise ValueError("Telegram API response exceeded size limit")
            return json.loads(raw.decode("utf-8"))

    async def start(self) -> None:
        if not self.token:
            raise ValueError("Telegram channel requires TELEGRAM_BOT_TOKEN env var or --token <TOKEN>.")
        try:
            me = await asyncio.to_thread(self._api_call_sync, "getMe", {}, 10.0)
        except urllib.error.HTTPError as exc:
            raise ValueError("Telegram does not know this token" if exc.code in (401, 404) else f"Telegram answered with an error ({exc.code})") from None
        except OSError as exc:
            raise ValueError(f"Telegram can't be reached: {getattr(exc, 'reason', None) or exc}") from None
        self.bot = str((me.get("result") or {}).get("username") or "")
        self.running = True
        self._task = asyncio.create_task(self._poll_loop(), name=f"channel-{self.name}")

    async def stop(self) -> None:
        self.running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def send_reply(self, chat_id: str, text: str) -> bool:
        if not self.token:
            return False
        try:
            for part in _telegram_parts(str(text)):
                res = await asyncio.to_thread(self._api_call_sync, "sendMessage", {"chat_id": chat_id, "text": part}, 15.0)
                if not res.get("ok"):
                    return False
            return True
        except Exception:
            return False

    async def _poll_loop(self) -> None:
        wait = 2.0
        while self.running:
            try:
                data = await asyncio.to_thread(
                    self._api_call_sync,
                    "getUpdates",
                    {"offset": self._offset, "timeout": 20, "allowed_updates": ["message"]},
                    30.0,
                )
                self.problem, wait = "", 2.0
                for upd in data.get("result") or []:
                    self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
                    msg = upd.get("message") or {}
                    text = str(msg.get("text") or "").strip()
                    if not text:
                        continue
                    frm = msg.get("from") or {}
                    chat = msg.get("chat") or {}
                    # CRITICAL: Gate strictly on sender identity (`from.id`), NEVER on room/group `chat.id`!
                    sender_id = str(frm.get("id") or "").strip()
                    chat_id = str(chat.get("id") or sender_id).strip()
                    display = str(frm.get("username") or frm.get("first_name") or sender_id)
                    await self.manager.handle_inbound(
                        self,
                        sender_id=sender_id,
                        chat_id=chat_id,
                        content=text,
                        display_name=display,
                        meta={"message_id": str(msg.get("message_id", "")), "platform": "telegram"},
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                code = getattr(exc, "code", 0)
                self.problem = ("another program reads the messages of this bot too (another swax?), so some do not arrive here" if code == 409
                                else "Telegram does not accept the token any more" if code in (401, 404) else "Telegram can't be reached, trying again")
                await asyncio.sleep(wait)
                wait = min(wait * 2, 60.0)


# ── 4. Claude-Compatible Stdio MCP Channel Server ─────────────────────────────────────────────

class MCPChannel(BaseChannel):
    """Claude Code-compatible MCP channel server speaking JSON-RPC 2.0 notifications over stdio.

    Protocol:
      - Inbound push:  `notifications/claude/channel`  (`params: {content, meta}`)
      - Inbound perm:  `notifications/claude/channel/permission`  (`params: {request_id, behavior}`)
      - Outbound perm: `notifications/claude/channel/permission_request`  (`params: {request_id, tool_name, description, input_preview}`)
      - Outbound reply: `tools/call` on `reply` (or configured reply tool)
    """

    kind = "mcp"

    def __init__(self, manager: ChannelManager, name: str, *, command: list[str],
                 permission_relay: bool = False, cwd: Path | None = None,
                 reply_tool: str = "reply"):
        super().__init__(manager, name, permission_relay=permission_relay)
        self.command = list(command)
        self.cwd = cwd or Path.cwd()
        self.reply_tool = reply_tool
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._inbound_tasks: set[asyncio.Task] = set()
        self._next_id = 1
        self._pending_rpc: dict[int, asyncio.Future] = {}
        self.capabilities: dict[str, Any] = {}
        self.server_supports_permission_relay: bool = False
        self.last_stderr: str = ""

    @property
    def endpoint(self) -> str:
        return " ".join(self.command)

    async def _send_json(self, obj: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            return
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _rpc_call(self, method: str, params: dict[str, Any], timeout: float = 15.0) -> Any:
        rid = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_rpc[rid] = fut
        await self._send_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            return await within(fut, timeout)
        finally:
            self._pending_rpc.pop(rid, None)

    async def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                chunk = await self._proc.stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                self.last_stderr = (self.last_stderr + text)[-4096:]
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def start(self) -> None:
        if not self.command:
            raise ValueError("an mcp channel needs the program to start: --cmd '...'")
        program = shutil.which(self.command[0]) or shutil.which(self.command[0], path=str(self.cwd)) or self.command[0]       # npx is npx.cmd on Windows
        # swax's own keys are none of its business; the token of a bot is
        env = scrub_env(extra_allow={k for k in os.environ if k.upper().endswith("_BOT_TOKEN")})
        try:
            self._proc = await asyncio.create_subprocess_exec(
                program, *self.command[1:],
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=str(self.cwd), limit=MAX_CHANNEL_BODY_BYTES, env=env, start_new_session=os.name != "nt",
            )
        except OSError as exc:
            raise ValueError(f"the program {self.command[0]!r} could not be started: {exc.strerror or exc}") from exc
        self._popen = self._proc._transport.get_extra_info("subprocess")
        self._job = processes.make_job(self._popen)
        self.running = True
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name=f"mcp-channel-err-{self.name}")
        self._reader_task = asyncio.create_task(self._read_loop(), name=f"mcp-channel-{self.name}")
        try:
            init_res = await self._rpc_call(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"experimental": {"claude/channel": {}, "claude/channel/permission": {}}},
                    "clientInfo": {"name": "swax", "version": "1.0"},
                },
                timeout=15.0,
            )
            self.capabilities = (init_res or {}).get("capabilities") or {}
            exp = self.capabilities.get("experimental") if isinstance(self.capabilities, dict) else {}
            # Record server support, but NEVER enable permission_relay without explicit user opt-in!
            self.server_supports_permission_relay = isinstance(exp, dict) and "claude/channel/permission" in exp
            await self._send_json({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        except BaseException as exc:
            if isinstance(exc, Exception):
                await asyncio.sleep(0.2)                # its last words may still be on the way
            await self.stop()
            if not isinstance(exc, Exception):
                raise
            why = self.last_stderr.strip()[-300:]
            late = isinstance(exc, asyncio.TimeoutError)
            raise (TimeoutError if late else RuntimeError)(
                ("it did not answer within 15 seconds" if late else "its program ended") + (f": {why}" if why else "")) from exc

    def _end_all(self, sig: int) -> None:
        """Also what it started itself: npx is not the server, only its parent."""
        if os.name == "nt":
            processes.end(self._popen, self._job)
            self._job = None
        else:
            try:
                os.killpg(self._proc.pid, sig)
            except ProcessLookupError:
                pass

    async def stop(self) -> None:
        self.running = False
        for fut in list(self._pending_rpc.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(f"MCP channel {self.name!r} stopped"))
        self._pending_rpc.clear()
        for t in list(self._inbound_tasks):
            t.cancel()
        self._inbound_tasks.clear()
        for attr in ("_reader_task", "_stderr_task"):
            task = getattr(self, attr, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                setattr(self, attr, None)
        if self._proc is not None:
            for sig, patience in ((signal.SIGTERM, 3.0), (getattr(signal, "SIGKILL", signal.SIGTERM), 2.0)):
                try:
                    await asyncio.to_thread(self._end_all, sig)
                    await within(self._proc.wait(), patience)
                except Exception:
                    pass
            self._proc = None

    async def send_reply(self, chat_id: str, text: str) -> bool:
        try:
            await self._rpc_call("tools/call", {"name": self.reply_tool, "arguments": {"chat_id": chat_id, "text": text}}, timeout=15.0)
            return True
        except Exception:
            return False

    async def relay_permission_request(self, req_id: str, tool: str, target: str, reason: str) -> None:
        if not self.permission_relay or not self.running:
            return
        await self._send_json({
            "jsonrpc": "2.0",
            "method": "notifications/claude/channel/permission_request",
            "params": {
                "request_id": req_id,
                "tool_name": tool,
                "description": reason[:200],
                "input_preview": target[:200],
            },
        })

    async def _readline_safe(self) -> bytes | None:
        """Read one newline-delimited JSON-RPC line; skip oversized lines without killing the loop."""
        assert self._proc is not None and self._proc.stdout is not None
        stdout = self._proc.stdout
        while True:
            try:
                raw = await stdout.readline()
                return raw or None
            except ValueError:
                # Line exceeded buffer limit: discard remainder up to next newline and keep serving
                while True:
                    try:
                        await stdout.readuntil(b"\n")
                        break
                    except asyncio.LimitOverrunError as exc:
                        await stdout.readexactly(exc.consumed)
                    except asyncio.IncompleteReadError:
                        return None
                continue

    async def _read_loop(self) -> None:
        try:
            while self.running:
                raw = await self._readline_safe()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" not in msg:
                    fut = self._pending_rpc.get(msg["id"])
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(str(msg["error"])))
                        else:
                            fut.set_result(msg.get("result"))
                    continue
                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if method == "notifications/claude/channel":
                    meta = params.get("meta") if isinstance(params.get("meta"), dict) else {}
                    sender_id = str(meta.get("sender_id") or meta.get("user") or meta.get("from") or self.name)
                    chat_id = str(meta.get("chat_id") or sender_id)
                    content = str(params.get("content") or "")
                    # Run inbound handling in a background task so `_read_loop` stays free to read `_rpc_call` replies!
                    task = asyncio.create_task(
                        self.manager.handle_inbound(
                            self, sender_id=sender_id, chat_id=chat_id, content=content, meta=meta,
                        ),
                        name=f"mcp-inbound-{self.name}",
                    )
                    self._inbound_tasks.add(task)
                    task.add_done_callback(self._inbound_tasks.discard)
                elif method == "notifications/claude/channel/permission":
                    if not self.permission_relay:
                        continue
                    meta = params.get("meta") if isinstance(params.get("meta"), dict) else {}
                    sender_id = str(params.get("sender_id") or meta.get("sender_id") or meta.get("user") or "").strip()
                    if not sender_id or not self.manager.allowlist.is_allowed(self.name, sender_id):
                        continue
                    req_id = str(params.get("request_id") or "").strip()
                    behavior = str(params.get("behavior") or "").strip().lower()
                    if req_id and behavior in ("allow", "deny"):
                        self.manager.resolve_permission(req_id, behavior, source=self.name)
        except asyncio.CancelledError:
            return
        finally:
            if self.running:
                self.problem = "its program has ended"
            self.running = False
            for fut in list(self._pending_rpc.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError(f"MCP channel {self.name!r} closed"))
            self._pending_rpc.clear()


# ── Channel Manager ───────────────────────────────────────────────────────────────────────────

class ChannelManager:
    """Manages active push channels, pairing codes, sender allowlists, and permission relay for a Hub."""

    def __init__(self, hub: Hub, *, main: str = "main"):
        self.hub = hub
        self.main = main
        self.channels: dict[str, BaseChannel] = {}
        self.allowlist = AllowlistStore()
        self.pending_pairings: dict[tuple[str, str], PendingPairing] = {}   # (channel, code) -> PendingPairing
        self._perm_decider: Callable[[str, str], bool] | None = None
        self._unsub = self.hub.events.subscribe(self._on_hub_event)

    def bind_permission_decider(self, decider: Callable[[str, str], bool]) -> None:
        """Bind a callback `decider(req_id, 'allow_once'|'deny') -> bool` for Permission Relay."""
        self._perm_decider = decider

    def _on_hub_event(self, event) -> None:
        if event.session == "permissions" and event.kind == "perm_request":
            d = event.data or {}
            req_id = str(d.get("req_id") or "")
            if not req_id:
                return
            for ch in list(self.channels.values()):
                if ch.running and ch.permission_relay and d.get("session") in (None, ch.main or self.main):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(
                            ch.relay_permission_request(
                                req_id,
                                str(d.get("tool") or ""),
                                str(d.get("target") or ""),
                                str(d.get("reason") or ""),
                            )
                        )
                    except RuntimeError:
                        pass

    def _prune_pairings(self) -> None:
        for key, p in list(self.pending_pairings.items()):
            if p.expired:
                self.pending_pairings.pop(key, None)

    def list_pending_pairings(self) -> list[dict[str, Any]]:
        self._prune_pairings()
        return [p.to_dict() for p in self.pending_pairings.values()]

    def approve_pairing(self, channel: str, code: str) -> PendingPairing:
        self._prune_pairings()
        channel = channel.strip().lower()
        key = (channel, code.strip().upper())
        p = self.pending_pairings.pop(key, None)
        if p is None:
            raise KeyError(f"No active pairing code {code!r} for channel {channel!r}")
        self.allowlist.add(channel, p.sender_id)
        self.hub.events.publish("channels", "channel_paired", {
            "channel": channel, "sender_id": p.sender_id, "chat_id": p.chat_id,
        })
        return p

    def resolve_permission(self, req_id: str, behavior: str, *, source: str = "") -> bool:
        if self._perm_decider is None:
            return False
        action = "allow_once" if behavior in ("allow", "yes", "approve", "ok") else "deny"
        ok = bool(self._perm_decider(req_id, action))
        self.hub.events.publish("channels", "channel_perm_verdict", {
            "channel": source, "req_id": req_id, "action": action, "applied": ok,
        })
        return ok

    async def handle_inbound(
        self,
        ch: BaseChannel,
        *,
        sender_id: str,
        chat_id: str,
        content: str,
        display_name: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sid = str(sender_id or "").strip()
        cid = str(chat_id or sid).strip()
        text = str(content or "").strip()
        if not text:
            return {"ok": False, "accepted": False, "error": "empty message"}

        # 1. Strict Sender-ID Allowlist & Pairing Gate
        if not self.allowlist.is_allowed(ch.name, sid):
            self._prune_pairings()
            existing = next(
                (p for p in self.pending_pairings.values() if p.channel == ch.name and p.sender_id == sid),
                None,
            )
            if existing is None:
                if sum(p.channel == ch.name for p in self.pending_pairings.values()) >= MAX_PENDING_PAIRINGS:
                    return {"ok": False, "accepted": False, "error": "too many people wait to be paired"}       # and no answer: it would feed a flood
                code = _new_pair_code()
                existing = PendingPairing(code=code, channel=ch.name, sender_id=sid, chat_id=cid, display_name=display_name)
                self.pending_pairings[(ch.name, code)] = existing
                self.hub.events.publish("channels", "channel_pairing", existing.to_dict())
            await ch.send_reply(
                cid,
                f"Pairing required for sender `{sid}`. Approve locally in swax:\n/channels pair {ch.name} {existing.code}",
            )
            return {"ok": True, "accepted": False, "pairing_required": True, "code": existing.code}

        ch.last_chats[sid] = cid

        # 2. Check if this is a Remote Permission Relay verdict (`allow <req_id>` / `deny <req_id>`)
        if ch.permission_relay and (pm := _PERM_VERDICT_RE.match(text)):
            verb, req_id = pm.group(1).lower(), pm.group(2)
            behavior = "allow" if verb in ("allow", "yes", "approve", "ok") else "deny"
            applied = self.resolve_permission(req_id, behavior, source=ch.name)
            reply_msg = (
                f"Permission `{req_id}` -> {behavior.upper()}."
                if applied
                else f"No pending permission `{req_id}` (may already be answered)."
            )
            await ch.send_reply(cid, reply_msg)
            return {"ok": True, "accepted": True, "permission_verdict": behavior, "applied": applied}

        # 3. Deliver wrapped `<channel ...>` message into the running Hub session
        wrapped = format_channel_xml(ch.name, text, chat_id=cid, sender_id=sid, meta=meta)
        main = ch.main or self.main
        sess = self.hub.sessions.get(main)
        if sess is None:                       # an editor has many chats: never hand it to another one
            await ch.send_reply(cid, "The chat that this channel belongs to is closed, so nobody has read your message.")
            return {"ok": False, "accepted": False, "error": f"session {main!r} is not running"}
        kind = "followup" if sess.busy else "prompt"
        self.hub.send(main, kind, wrapped, sender=f"channel:{ch.name}")
        self.hub.events.publish("channels", "channel_message", {
            "channel": ch.name,
            "sender_id": sid,
            "chat_id": cid,
            "kind": kind,
            "preview": text[:140],
        })
        return {"ok": True, "accepted": True, "dispatched_as": kind}

    async def start_channel(
        self,
        kind: str,
        *,
        name: str = "",
        port: int | None = None,
        secret: str = "",
        token: str = "",
        command: list[str] | None = None,
        permission_relay: bool = False,
        cwd: Path | None = None,
        main: str = "",
    ) -> BaseChannel:
        k = (kind or "").strip().lower()
        ch_name = (name or k).strip().lower()
        if not _NAME_RE.fullmatch(ch_name) and k in ("fakechat", "webhook", "telegram", "mcp"):
            raise ValueError(f"{ch_name!r} can't be the name of a channel. Use letters, digits, - and _")
        if ch_name in self.channels:
            if self.channels[ch_name].running:
                raise ValueError(f"Channel {ch_name!r} is already running.")
            await self.stop_channel(ch_name)            # its program ended by itself
        ch: BaseChannel
        if k == "fakechat":
            ch = FakechatChannel(
                self, ch_name,
                port=DEFAULT_FAKECHAT_PORT if port is None else port,
                permission_relay=permission_relay,
                secret=secret,
            )
        elif k == "webhook":
            ch = WebhookChannel(
                self, ch_name,
                port=DEFAULT_WEBHOOK_PORT if port is None else port,
                secret=secret,
                permission_relay=permission_relay,
            )
        elif k == "telegram":
            ch = TelegramChannel(self, ch_name, token=token, permission_relay=permission_relay)
        elif k == "mcp":
            ch = MCPChannel(self, ch_name, command=command or [], permission_relay=permission_relay, cwd=cwd)
        else:
            raise ValueError(f"Unknown channel kind {kind!r}. Choose one of: fakechat, webhook, telegram, mcp")

        ch.main = main
        ch.any_port = port is None
        await ch.start()
        self.channels[ch_name] = ch
        self.hub.events.publish("channels", "channel_started", ch.describe())
        return ch

    async def stop_channel(self, name: str) -> bool:
        name = name.strip().lower()
        ch = self.channels.pop(name, None)
        if ch is None:
            return False
        await ch.stop()
        self.hub.events.publish("channels", "channel_stopped", {"name": name})
        return True

    def is_paired_chat(self, channel: str, chat_id: str) -> bool:
        """True only if `chat_id` belongs to a paired/allowlisted sender on `channel`."""
        cid = str(chat_id or "").strip()
        if not cid:
            return False
        allowed_senders = set(self.allowlist.list_senders(channel).get(channel, []))
        if cid in allowed_senders:
            return True
        ch = self.channels.get(channel)
        if ch is not None:
            for sid, last_cid in ch.last_chats.items():
                if sid in allowed_senders and last_cid == cid:
                    return True
        return False

    async def send_reply(self, channel: str, chat_id: str, text: str, *, enforce_paired: bool = False) -> bool:
        channel = channel.strip().lower()
        ch = self.channels.get(channel)
        if ch is None or not ch.running:
            raise KeyError(f"Channel {channel!r} is not running.")
        if enforce_paired and not self.is_paired_chat(channel, chat_id):
            raise PermissionError(
                f"Blocked outbound reply: chat_id {chat_id!r} is not a paired/allowlisted recipient on `{channel}`."
            )
        ok = await ch.send_reply(chat_id, text)
        self.hub.events.publish("channels", "channel_reply", {
            "channel": channel, "chat_id": chat_id, "ok": ok, "preview": str(text)[:120],
        })
        return ok

    async def close(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        for name in list(self.channels):
            try:
                await self.stop_channel(name)
            except Exception:
                pass

    def describe(self) -> list[dict[str, Any]]:
        return [ch.describe() for ch in self.channels.values()]


# ── Agent Toolset ─────────────────────────────────────────────────────────────────────────────

def channel_toolset(manager: ChannelManager) -> FunctionToolset:
    """Expose two-way channel reply and channel inspection tools to the agent."""

    async def channel_reply(channel: str, chat_id: str, text: str) -> str:
        """Send a reply back to a connected two-way channel (e.g. Telegram, Fakechat, or MCP channel).

        Use this when responding to an inbound `<channel source="..." chat_id="...">` message so
        the user sees your answer on their external chat platform.

        Args:
            channel: Channel name from the inbound `<channel source="...">` attribute.
            chat_id: Target chat ID from the inbound `<channel chat_id="...">` attribute.
            text: Message text to send back to the user.
        """
        try:
            ok = await manager.send_reply(channel, chat_id, text, enforce_paired=True)
        except Exception as exc:
            return f"Error replying on channel {channel!r}: {exc}"
        return f"Sent reply to `{channel}` ({chat_id})." if ok else f"Channel `{channel}` failed to deliver reply."

    async def list_channels() -> str:
        """List active two-way push channels, paired senders, and permission relay status."""
        rows = manager.describe()
        if not rows:
            return "No active channels. Start one with `/channels start fakechat|webhook|telegram|mcp` or `swax --channels ...`."
        lines = [f"Active Channels ({len(rows)}):"]
        for r in rows:
            relay = "relay=on" if r["permission_relay"] else "relay=off"
            senders = ", ".join(r["paired_senders"]) or "none paired"
            lines.append(f"- `{r['name']}` ({r['kind']}, {relay}, {r['endpoint']}): senders=[{senders}]")
        return "\n".join(lines)

    return FunctionToolset([channel_reply, list_channels], id="channels")
