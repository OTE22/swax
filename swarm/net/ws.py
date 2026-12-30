"""Stdlib-only asyncio RFC 6455 WebSocket client and server (ws:// and wss://).

Zero external dependencies: uses asyncio streams, hashlib, base64, struct and ssl.
Works with reverse proxies (Nginx, Caddy, Cloudflare, Fly.io) and offline loopback tests.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import ssl
import struct
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

from swarm.within import within

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 2 * 1024 * 1024       # 2 MB cap per message
MAX_PIECES = 4_096                      # of one message; a proxy may cut 2 MB into pieces of 4 KB, nobody into smaller ones
MAX_CONTROL = 500                       # pings, pongs in CONTROL_SECONDS
CONTROL_SECONDS = 10.0
MAX_LINES = 2_000                       # open connections of one server
MAX_LINES_PER_ADDRESS = 200             # an office behind one address fits. Not for this PC: friends over iroh come from here

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BIN = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WebSocketClosed(ConnectionError):
    """Raised when reading from or writing to a closed WebSocket."""


def _accept_key(key: str) -> str:
    digest = hashlib.sha1((key.strip() + _GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _mask_bytes(data: bytes, mask: bytes) -> bytes:
    """All at once, as one big number: byte by byte, a 2 MB message kept everybody on a relay waiting."""
    n = len(data)
    key = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(key, "little")).to_bytes(n, "little")


class WebSocket:
    """Async RFC 6455 WebSocket connection supporting JSON & text frames."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, is_client: bool):
        self._reader = reader
        self._writer = writer
        self._is_client = is_client
        self._send_lock = asyncio.Lock()
        self.closed = False
        self._pongs: dict[bytes, asyncio.Future[bool]] = {}
        self._control, self._control_since = 0, 0.0
        self.path: Callable[[], str] = lambda: ""       # over iroh: whether the line is direct

    def _mark_closed(self) -> None:
        self.closed = True
        for fut in self._pongs.values():
            if not fut.done():
                fut.set_result(False)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            raise WebSocketClosed("WebSocket is closed")
        if len(payload) > MAX_FRAME_BYTES:
            raise ValueError(f"Frame exceeds max size ({MAX_FRAME_BYTES} bytes)")
        header = bytearray([0x80 | (opcode & 0x0F)])
        mask_bit = 0x80 if self._is_client else 0x00
        length = len(payload)
        if length < 126:
            header.append(mask_bit | length)
        elif length < 65536:
            header.append(mask_bit | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(mask_bit | 127)
            header.extend(struct.pack("!Q", length))
        if self._is_client:
            mask = os.urandom(4)
            header.extend(mask)
            body = _mask_bytes(payload, mask)
        else:
            body = payload
        async with self._send_lock:
            if self.closed:
                raise WebSocketClosed("WebSocket is closed")
            try:
                self._writer.write(bytes(header) + body)
                await self._writer.drain()
            except (ConnectionError, OSError) as exc:
                self._mark_closed()
                raise WebSocketClosed(str(exc)) from exc

    async def send_text(self, text: str) -> None:
        await self._send_frame(OP_TEXT, text.encode("utf-8"))

    async def send_json(self, obj: Any) -> None:
        await self.send_text(json.dumps(obj, ensure_ascii=False))

    async def ping(self, payload: bytes = b"swax") -> None:
        await self._send_frame(OP_PING, payload)

    async def confirm(self) -> bool:
        """True once the other side has read everything sent so far; False if the line closed first.

        Frames are handled in order, so a pong proves that what went before the ping arrived. Someone
        must be reading this socket meanwhile, and the caller sets the time limit.
        """
        token = os.urandom(8).hex().encode()
        fut = self._pongs[token] = asyncio.get_running_loop().create_future()
        try:
            await self.ping(token)
            return await fut
        except WebSocketClosed:
            return False
        finally:
            self._pongs.pop(token, None)

    async def _recv_frame(self) -> tuple[bool, int, bytes]:
        try:
            head = await self._reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self._mark_closed()
            raise WebSocketClosed("connection closed") from exc
        b1, b2 = head[0], head[1]
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        try:
            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            if opcode >= OP_CLOSE and (length > 125 or self._too_many_controls()):
                self.abort()
                raise WebSocketClosed("the other side does not keep to the protocol")
            if length > MAX_FRAME_BYTES:
                await self.close(1009)
                raise WebSocketClosed("frame too large")
            mask = await self._reader.readexactly(4) if masked else b""
            payload = await self._reader.readexactly(length) if length else b""
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
            self._mark_closed()
            raise WebSocketClosed("connection closed") from exc
        if masked:
            payload = _mask_bytes(payload, mask)
        return fin, opcode, payload

    def _too_many_controls(self) -> bool:
        now = asyncio.get_running_loop().time()
        if now - self._control_since > CONTROL_SECONDS:
            self._control, self._control_since = 0, now
        self._control += 1
        return self._control > MAX_CONTROL

    async def recv_text(self) -> str:
        chunks: list[bytes] = []
        total = 0
        while True:
            fin, opcode, payload = await self._recv_frame()
            if opcode == OP_PING:
                if not self.closed:
                    try:
                        await self._send_frame(OP_PONG, payload[:125])
                    except WebSocketClosed:
                        pass
                continue
            if opcode == OP_PONG:
                fut = self._pongs.get(payload)
                if fut is not None and not fut.done():
                    fut.set_result(True)
                continue
            if opcode == OP_CLOSE:
                await self.close()
                raise WebSocketClosed("peer closed")
            if opcode in (OP_TEXT, OP_BIN, OP_CONT):
                total += len(payload)
                if total > MAX_FRAME_BYTES or len(chunks) >= MAX_PIECES:        # empty pieces have no size, and need no end
                    await self.close(1009)
                    raise WebSocketClosed("message too large")
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8")

    async def recv_json(self) -> dict:
        text = await self.recv_text()
        try:
            obj = json.loads(text)
            if "\\ud" in text.lower():          # half an emoji can be read, but never be sent on
                json.dumps(obj, ensure_ascii=False).encode("utf-8")
        except RecursionError:
            raise ValueError("the message is nested too deeply") from None
        if not isinstance(obj, dict):
            raise ValueError("expected JSON object frame")
        return obj

    @property
    def backlog(self) -> int:
        """Bytes that wait here because the other side doesn't read."""
        return self._writer.transport.get_write_buffer_size()

    def abort(self) -> None:
        """Drop the connection at once, without waiting for a peer that may be gone."""
        self._mark_closed()
        self._writer.transport.abort()

    async def close(self, code: int = 1000) -> None:
        if self.closed:
            self._writer.close()        # the peer vanished: our side of the socket still has to go
            return
        try:
            await self._send_frame(OP_CLOSE, struct.pack("!H", code))
        except Exception:
            pass
        self._mark_closed()
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass


async def _read_http_headers(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw.decode("iso-8859-1").split("\r\n")
    first = lines[0]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
    return first, headers


async def ws_connect(url: str, *, timeout: float = 15.0, ssl_context: ssl.SSLContext | None = None) -> WebSocket:
    """Open an outbound RFC 6455 WebSocket connection to ws:// or wss://, or to a relay behind iroh://."""
    if url.startswith("iroh://"):
        from swarm.net import iroh_line
        reader, writer, path = await within(iroh_line.dial(url), timeout=timeout)
        try:
            ws = await _greet(reader, writer, "/", "swax", timeout)          # type: ignore[arg-type]
        except BaseException:
            writer.close()
            raise
        ws.path = path
        return ws
    parsed = urlparse(url)
    if parsed.scheme not in ("ws", "wss"):
        raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}; use ws:// or wss://")
    host = parsed.hostname
    if not host:
        raise ValueError(f"Missing host in {url!r}")
    secure = parsed.scheme == "wss"
    port = parsed.port or (443 if secure else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    ctx = (ssl_context or ssl.create_default_context()) if secure else None

    reader, writer = await within(asyncio.open_connection(host, port, ssl=ctx), timeout=timeout)
    return await _greet(reader, writer, path, f"{host}:{port}" if parsed.port else host, timeout)


async def _greet(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str, host_header: str, timeout: float) -> WebSocket:
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    writer.write(req.encode("ascii"))
    await within(writer.drain(), timeout=timeout)
    status_line, headers = await within(_read_http_headers(reader), timeout=timeout)
    if " 101 " not in status_line or headers.get("sec-websocket-accept") != _accept_key(key):
        writer.close()
        raise ConnectionError(f"WebSocket handshake failed: {status_line}")
    return WebSocket(reader, writer, is_client=True)


class WSServer:
    def __init__(self, server: asyncio.AbstractServer, host: str, port: int):
        self._server = server
        self.host = host
        self.port = port

    @property
    def url(self) -> str:
        connect_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"ws://{connect_host}:{self.port}"

    async def close(self) -> None:
        self._server.close()
        await self._server.wait_closed()


async def ws_serve(handler: Callable[[WebSocket], Awaitable[None]], host: str = "127.0.0.1",
                   port: int = 0) -> WSServer:
    """Start an asyncio RFC 6455 WebSocket server. For programs: a web page (it always sends its Origin) is refused."""
    lines: Counter[str] = Counter()

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ws: WebSocket | None = None
        who = str((writer.get_extra_info("peername") or ("",))[0])
        near = who in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
        if lines.total() >= MAX_LINES or (lines[who] >= MAX_LINES_PER_ADDRESS and not near):
            writer.transport.abort()
            return
        lines[who] += 1
        try:
            _, headers = await within(_read_http_headers(reader), timeout=10.0)
            key = headers.get("sec-websocket-key")
            if not key or headers.get("upgrade", "").lower() != "websocket" or "origin" in headers:
                writer.write(b"HTTP/1.1 %s\r\nContent-Length: 0\r\n\r\n" % (b"403 Forbidden" if "origin" in headers else b"400 Bad Request"))
                await writer.drain()
                writer.close()
                return
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {_accept_key(key)}\r\n\r\n"
            )
            writer.write(resp.encode("ascii"))
            await writer.drain()
            ws = WebSocket(reader, writer, is_client=False)
            await handler(ws)
        except Exception:
            pass
        finally:
            lines[who] -= 1
            if not lines[who]:
                del lines[who]
            if ws is not None:
                await ws.close()
            else:
                try:
                    writer.close()
                except Exception:
                    pass

    server = await asyncio.start_server(on_client, host, port)
    sock = server.sockets[0]
    actual_port = sock.getsockname()[1]
    return WSServer(server, host, actual_port)
