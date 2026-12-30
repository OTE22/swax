"""The line to a relay in another network, without a server of one's own: iroh (https://iroh.computer).

The person who starts the network runs the relay, as always. With this it can also be reached from outside:

    friend's node ── iroh: direct if both routers allow it, else through an iroh server ──▶ host's PC ──▶ its relay

Only the way there is different. Who somebody is, friend requests, sealing and every approval stay the relay's and the node's.

- The address is `iroh://<id>/<code>`. iroh proves the id: nobody else can answer for it. The code is this network's
  password: without it a caller never gets as far as the relay.
- iroh's public servers help both PCs to find each other. They see the ids, the IP addresses and the times, no content.
- All calls to the iroh package are in this file. It is not there on every system; `available()` tells.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
from collections.abc import Callable
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from swarm import paths as _paths
from swarm.within import within

SCHEME = "iroh://"
ADDRESS = re.compile(r"iroh://([0-9a-f]{64})/([A-Za-z0-9_-]{22})")
ALPN = b"swax/net/1"
CODE_BYTES = 22                         # token_urlsafe(16)
OPEN, WRONG = b"+", b"-"
MAX_CALLERS = 100                       # connections at once
CODE_SECONDS = 10.0
RETRY_SECONDS = 0.2
CALM_SECONDS = 2.0                      # listening so long without an error: it works again
PIECE = 64 * 1024
MAX_AHEAD = 4 * 1024 * 1024             # read ahead of what swax has taken
MISSING = "This swax can't connect over the internet by itself: the iroh package is missing or there is none for this system. Update swax, or use a relay with a public address."


def relay_name(url: str) -> str:
    """To show: the address, but not the one of iroh, which is long and holds the network's code."""
    return "a friend's network (over the internet)" if url.startswith(SCHEME) else url


class Refused(PermissionError):
    """The code is wrong or was renewed. Trying again doesn't help."""


def available() -> bool:
    return find_spec("iroh") is not None


def split(address: str) -> tuple[str, str]:
    m = ADDRESS.fullmatch(address.strip())
    if m is None:
        raise ValueError("This invitation is not complete. Copy the whole line again.")
    return m[1], m[2]


async def _endpoint(iroh: Any, **options: Any) -> Any:
    return await iroh.Endpoint.bind(iroh.EndpointOptions(preset=iroh.preset_n0(), **options))


def _where(iroh: Any, who: str) -> Any:
    """Only the id: iroh looks up where that PC is now."""
    return iroh.EndpointAddr(iroh.EndpointId.from_bytes(bytes.fromhex(who)), None, [])


def path_of(connection: Any) -> str:
    """How the two PCs are connected right now: direct, relay, or "" when that isn't known."""
    try:
        return next(("relay" if p.is_relay else "direct" for p in connection.paths() if p.is_selected), "")
    except Exception:
        return ""


# --------------------------------------------------------------- the host ---

def _keys(renew: bool = False) -> tuple[bytes, str]:
    """The key that is this network's id, and the code. Kept, so that friends find the network again tomorrow."""
    path = Path(_paths.swax_home()) / "net-line.json"
    key = b""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        key, code = bytes.fromhex(raw["key"]), str(raw["code"])
        if len(key) == 32 and len(code) == CODE_BYTES and not renew:
            return key, code
    except (OSError, ValueError, LookupError, TypeError):
        pass
    key, code = key if len(key) == 32 else secrets.token_bytes(32), secrets.token_urlsafe(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump({"key": key.hex(), "code": code}, f)
    os.replace(tmp, path)
    return key, code


class Door:
    """Lets friends from other networks in to the relay on this PC."""

    def __init__(self, port: int):
        self.port, self.address = port, ""
        self.changed: Callable[[], None] = lambda: None     # called when `online` changes
        self._reached = self._failing = False               # iroh's servers know us; friends can't come in just now
        self._calm: asyncio.TimerHandle | None = None
        self._waiting: asyncio.Task | None = None
        self._code = ""
        self._endpoint: Any = None
        self._tasks: set[asyncio.Task] = set()
        self._strangers: dict[asyncio.Task, None] = {}      # callers who haven't shown the code yet, oldest first

    @property
    def online(self) -> bool:
        """Friends in other networks can come in."""
        return self._reached and not self._failing

    def _now(self, *, reached: bool | None = None, failing: bool | None = None) -> None:
        before = self.online
        self._reached = self._reached if reached is None else reached
        self._failing = self._failing if failing is None else failing
        if self.online != before:
            self.changed()

    async def _reach(self) -> None:
        await self._endpoint.online()
        self._now(reached=True)

    async def open(self, seconds: float = 20.0) -> None:
        if not available():
            raise RuntimeError(MISSING)
        import iroh
        key, self._code = _keys()
        self._endpoint = await _endpoint(iroh, secret_key=key, alpns=[ALPN])
        self.address = f"{SCHEME}{self._endpoint.id().to_bytes().hex()}/{self._code}"
        self._spawn(self._listen())
        # Without internet it may still work inside this network, and it goes on waiting for the internet to come back.
        self._waiting = asyncio.create_task(self._reach())
        await asyncio.wait([self._waiting], timeout=seconds)

    def renew(self) -> None:
        """Invitations that were sent before don't open the door any more. Who is inside stays until the line breaks."""
        if not self.address:
            raise RuntimeError("The network is not open.")
        _, self._code = _keys(renew=True)
        self.address = f"{self.address.rpartition('/')[0]}/{self._code}"

    def _spawn(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _listen(self) -> None:
        failed = 0
        while True:
            try:
                incoming = await self._endpoint.accept_next()
                if incoming is None:                        # iroh has stopped: nobody can come in any more
                    self._calm_down(None)
                    self._now(reached=False)
                    return
                failed = 0
                self._calm_down(None)
                self._now(failing=False)
                if len(self._tasks) > MAX_CALLERS and not self._strangers:
                    await incoming.refuse()
                else:
                    if len(self._tasks) > MAX_CALLERS:      # who only holds the line makes room for the next
                        (silent := next(iter(self._strangers))).cancel()
                        del self._strangers[silent]
                    self._spawn(self._let_in(incoming))
            except Exception:                               # one bad call must not close the door for everybody
                failed += 1
                self._now(failing=True)
                wait = min(5.0, RETRY_SECONDS * failed)
                self._calm_down(wait + CALM_SECONDS)
                await asyncio.sleep(wait)

    def _calm_down(self, seconds: float | None) -> None:
        """No friend may call for hours, so silence after an error also means that it works again."""
        if self._calm is not None:
            self._calm.cancel()
        self._calm = asyncio.get_running_loop().call_later(seconds, lambda: self._now(failing=False)) if seconds else None

    async def _let_in(self, incoming: Any) -> None:
        connection = writer = None
        me = asyncio.current_task()
        self._strangers[me] = None
        try:
            async with asyncio.timeout(CODE_SECONDS):
                connection = await (await incoming.accept()).connect()
                stream = await connection.accept_bi()
                out, inn = stream.send(), stream.recv()
                code = bytes(await inn.read_exact(CODE_BYTES))
                if not hmac.compare_digest(code, self._code.encode()):
                    await out.write_all(WRONG)
                    await out.finish()
                    await within(connection.closed(), 3)
                    return
                self._strangers.pop(me, None)
                reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
                await out.write_all(OPEN)
            await _first(_from_iroh(inn, writer), _to_iroh(reader, out))
        except Exception:                                   # a caller that breaks off is no news
            pass
        finally:
            self._strangers.pop(me, None)
            if writer is not None:
                writer.close()
            if connection is not None:
                connection.close(0, b"")

    async def close(self) -> None:
        self.changed = lambda: None
        self._calm_down(None)
        tasks = [*self._tasks, *([self._waiting] if self._waiting else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._endpoint is not None:
            endpoint, self._endpoint = self._endpoint, None
            try:
                await within(endpoint.close(), 5)
            except Exception:
                pass
        self.address, self._reached = "", False


async def _first(*work: Any) -> None:
    """Both directions; when one ends, the other one does too."""
    tasks = [asyncio.ensure_future(w) for w in work]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _from_iroh(inn: Any, writer: asyncio.StreamWriter) -> None:
    while data := bytes(await inn.read(PIECE)):
        writer.write(data)
        await writer.drain()


async def _to_iroh(reader: asyncio.StreamReader, out: Any) -> None:
    while data := await reader.read(PIECE):
        await out.write_all(data)


# -------------------------------------------------------------- the friend ---

class Writer:
    """What a WebSocket needs of an asyncio writer, on an iroh stream."""

    def __init__(self, out: Any, hang_up: Callable[[], Any]):
        self._out, self._hang_up = out, hang_up
        self._waiting = bytearray()
        self._lock = asyncio.Lock()
        self._closing: asyncio.Future | None = None
        self.transport = self                               # for transport.abort()

    def write(self, data: bytes) -> None:
        self._waiting += data

    async def drain(self) -> None:
        async with self._lock:
            data, self._waiting = bytes(self._waiting), bytearray()
            if not data:
                return
            if self._closing is not None:
                raise ConnectionResetError("the line is closed")
            try:
                await self._out.write_all(data)
            except Exception as exc:
                raise ConnectionResetError(f"the line broke ({exc})") from exc

    def get_write_buffer_size(self) -> int:
        return len(self._waiting)

    def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.ensure_future(self._hang_up())

    abort = close

    async def wait_closed(self) -> None:
        if self._closing is not None:
            await self._closing


async def dial(address: str) -> tuple[asyncio.StreamReader, Writer, Callable[[], str]]:
    """Opens the line to a relay behind `iroh://…`. Gives a reader, a writer, and a function that tells the path."""
    if not available():
        raise ConnectionError(MISSING)
    import iroh
    who, code = split(address)
    endpoint = await _endpoint(iroh)
    connection: Any = None
    pump: asyncio.Task | None = None

    async def hang_up() -> None:
        if pump is not None:
            pump.cancel()
        try:
            if connection is not None:
                connection.close(0, b"")
            await within(endpoint.close(), 5)
        except Exception:
            pass

    try:
        connection = await endpoint.connect(_where(iroh, who), ALPN)
        stream = await connection.open_bi()
        out, inn = stream.send(), stream.recv()
        await out.write_all(code.encode())
        answer = bytes(await inn.read_exact(1))
        if answer != OPEN:
            raise Refused("This invitation is no longer valid. Ask your friend for a new one.")
    except iroh.IrohError as exc:
        await hang_up()
        raise ConnectionError(f"your friend's PC can't be reached. Is their swax open and their network started? ({exc})") from exc
    except BaseException:
        await hang_up()
        raise
    reader = asyncio.StreamReader()

    async def feed() -> None:
        try:
            while data := bytes(await inn.read(PIECE)):
                reader.feed_data(data)
                while len(getattr(reader, "_buffer", b"")) > MAX_AHEAD:      # the host may not fill this PC's memory
                    await asyncio.sleep(0.02)
        except Exception:
            pass
        finally:
            reader.feed_eof()
    pump = asyncio.ensure_future(feed())
    return reader, Writer(out, hang_up), lambda: path_of(connection)
