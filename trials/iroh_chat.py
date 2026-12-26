# /// script
# requires-python = ">=3.11"
# dependencies = ["iroh==2.0.0"]
# ///
"""A trial, not a part of swax: can two PCs on different networks reach each other with iroh, without a server of our own?

    uv run iroh_chat.py                   first PC: shows an invitation
    uv run iroh_chat.py <invitation>      second PC: joins with it

It connects, measures, prints one RESULT line, and then you can chat. /quit ends it.

- The key is new each time and is never saved. The invitation works for one guest, until the first PC stops.
- The invitation contains the first PC's network addresses, so send it privately.
- iroh's free public servers help both PCs to find each other. They see both IP addresses and the time, not the content.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import secrets
import struct
import sys
import threading
import time
import unicodedata

import iroh

ALPN = b"swax-trial/1"
MB = 1 << 20
LONGEST = 2 * MB                    # one frame; a chat line is cut long before
WAIT = 60


def clean(text: str) -> str:
    """What comes from the other PC may not control this terminal."""
    return "".join(c for c in str(text)[:4000] if c == "\t" or unicodedata.category(c) not in ("Cc", "Cs", "Co", "Cn"))


class Line:
    """Whole messages over one iroh stream: the length, then the bytes."""

    def __init__(self, stream):
        self.out, self.inn, self.busy = stream.send(), stream.recv(), asyncio.Lock()

    async def send(self, data: bytes) -> None:
        async with self.busy:
            await self.out.write_all(struct.pack(">I", len(data)) + data)

    async def read(self, longest: int = LONGEST) -> bytes:
        size = struct.unpack(">I", await self.inn.read_exact(4))[0]
        if size > longest:
            raise ValueError(f"The other side sent {size} bytes at once. That is not allowed")
        return await self.inn.read_exact(size) if size else b""

    async def say(self, **what) -> None:
        await self.send(json.dumps(what).encode())

    async def hear(self) -> dict:
        said = json.loads(await self.read(64_000))
        if not isinstance(said, dict):
            raise ValueError("The other side sent something else than a message")
        return said


def path(connection) -> tuple[str, int]:
    """How the two PCs are connected right now, and the time there and back in ms."""
    for p in connection.paths():
        if p.is_selected:
            return ("relay" if p.is_relay else "direct"), p.rtt_ms
    return "unknown", 0


async def settle(connection, seconds: float) -> tuple[str, int]:
    """iroh often starts through a relay and finds the direct path a little later."""
    end = time.monotonic() + seconds
    while (now := path(connection))[0] != "direct" and time.monotonic() < end:
        await asyncio.sleep(0.2)
    return now


async def measure_as_guest(line: Line, connection, took: float) -> dict:
    first, _ = path(connection)
    began = time.monotonic()
    now, _ = await settle(connection, 15)
    found = time.monotonic() - began
    times = []
    for _ in range(20):
        t = time.perf_counter()
        await line.send(b"ping")
        await line.read(16)
        times.append((time.perf_counter() - t) * 1000)
    size = MB if now == "direct" else MB // 16           # the public relays are shared and slow: only a little
    await line.say(size=size)
    data = os.urandom(size)
    t = time.perf_counter()
    await line.send(data)
    if await line.read(64) != hashlib.sha256(data).digest():
        raise ValueError("The data arrived damaged")
    up = time.perf_counter() - t
    t = time.perf_counter()
    if hashlib.sha256(await line.read()).digest() != await line.read(64):
        raise ValueError("The data arrived damaged")
    down = time.perf_counter() - t
    times.sort()
    result = {"path": now, "first_path": first, "connected_s": round(took, 2), "direct_after_s": round(found, 1) if now == "direct" else None,
              "round_trip_ms": round(times[len(times) // 2], 1), "slowest_ms": round(times[-1], 1),
              "up_mbit": round(size * 8e-6 / up, 1), "down_mbit": round(size * 8e-6 / down, 1)}
    await line.say(result=result)
    return result


async def measure_as_host(line: Line) -> dict:
    for _ in range(20):
        await line.send(await line.read(16))
    size = min(MB, max(1, int((await line.hear()).get("size", 1))))
    await line.send(hashlib.sha256(await line.read()).digest())
    data = os.urandom(size)
    await line.send(data)
    await line.send(hashlib.sha256(data).digest())
    return (await line.hear()).get("result") or {}


def show(result: dict) -> None:
    keys = ("path", "first_path", "connected_s", "direct_after_s", "round_trip_ms", "slowest_ms", "up_mbit", "down_mbit")
    print("\nRESULT " + " ".join(f"{k}={clean(result.get(k))}" for k in keys) + f" system={sys.platform}")
    if result.get("path") == "direct":
        print("The two PCs talk directly to each other. No server passes the messages on.")
    else:
        print("No direct path was found, so an iroh relay passes the sealed messages on.")


async def measured(work) -> None:
    try:
        show(await asyncio.wait_for(work, WAIT))
    except asyncio.TimeoutError:
        raise SystemExit(f"\nRESULT too slow: connected, but the measurement took more than {WAIT} seconds. system={sys.platform}") from None
    except iroh.IrohError as exc:
        raise SystemExit(f"\nRESULT lost: the connection ended while it was measured ({clean(exc)}). system={sys.platform}") from None


async def chat(line: Line, connection, friend: str) -> None:
    print(f"\nYou can chat with {friend} now. /path shows how you are connected, /quit ends it.\n", flush=True)
    typed: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def keyboard():
        for text in sys.stdin:
            loop.call_soon_threadsafe(typed.put_nowait, text.rstrip("\r\n"))
        loop.call_soon_threadsafe(typed.put_nowait, "/quit")
    threading.Thread(target=keyboard, daemon=True).start()

    async def listen():
        while True:
            said = await line.hear()
            if said.get("bye"):
                return
            print(f"{friend}: {clean(said.get('text', ''))}", flush=True)

    leaving = False

    async def write():
        nonlocal leaving
        while (text := await typed.get()) != "/quit":
            if text == "/path":
                print("  %s, %d ms" % path(connection), flush=True)
            elif text.strip():
                await line.say(text=text[:4000])
        leaving = True
        await line.say(bye=True)
        await asyncio.sleep(0.5)

    done, rest = await asyncio.wait([asyncio.ensure_future(listen()), asyncio.ensure_future(write())], return_when=asyncio.FIRST_COMPLETED)
    for task in rest:
        task.cancel()
    for task in done:
        if isinstance(task.exception(), iroh.IrohError):
            print("" if leaving else "The connection has ended.")
        else:
            task.result()
    print("Bye.")


async def host(endpoint, name: str, only_test: bool) -> None:
    code = secrets.token_urlsafe(16)
    print("\nSend this whole line to the other person, privately:\n")
    print(f"uv run iroh_chat.py {iroh.EndpointTicket.from_addr(endpoint.addr())}.{code}\n")
    print("Waiting for them. Ctrl+C stops.", flush=True)
    while True:
        incoming = await endpoint.accept_next()
        if incoming is None:
            return
        connection = None
        try:
            connection = await asyncio.wait_for((await incoming.accept()).connect(), 20)
            line = Line(await asyncio.wait_for(connection.accept_bi(), 20))
            hello = await asyncio.wait_for(line.hear(), 20)
            if not hmac.compare_digest(str(hello.get("code", "")).encode(), code.encode()):
                raise PermissionError
        except PermissionError:
            print("Somebody without the right invitation was turned away.", flush=True)
            connection.close(1, b"wrong invitation")
            continue
        except (iroh.IrohError, asyncio.TimeoutError, ValueError) as exc:
            print(f"A connection did not work: {clean(exc) or type(exc).__name__}", flush=True)
            if connection is not None:
                connection.close(1, b"")
            continue
        break
    friend = clean(hello.get("name", "guest"))[:30]
    await line.say(name=name)
    print(f"{friend} is here. Measuring …", flush=True)
    await measured(measure_as_host(line))
    if only_test:
        await asyncio.wait_for(connection.closed(), 20)
    else:
        await chat(line, connection, friend)


async def guest(endpoint, invitation: str, name: str, only_test: bool) -> None:
    ticket, _, code = invitation.strip().rpartition(".")
    try:
        address = iroh.EndpointTicket.from_string(ticket).endpoint_addr()
    except iroh.IrohError:
        raise SystemExit("This is not a complete invitation. Copy the whole line from the first PC.") from None
    print("Connecting …", flush=True)
    t, connection = time.monotonic(), None
    try:
        connection = await asyncio.wait_for(endpoint.connect(address, ALPN), WAIT)
        took = time.monotonic() - t
        line = Line(await connection.open_bi())
        await line.say(code=code, name=name)
        friend = clean((await asyncio.wait_for(line.hear(), 20)).get("name", "host"))[:30]
    except (iroh.IrohError, asyncio.TimeoutError) as exc:
        if connection is not None:
            raise SystemExit("The first PC did not accept this invitation. Ask for its newest one.") from None
        raise SystemExit(f"No connection ({clean(exc) or 'no answer'}). Is the first PC still waiting?") from None
    print(f"Connected to {friend}. Measuring …", flush=True)
    await measured(measure_as_guest(line, connection, took))
    if only_test:
        connection.close(0, b"done")
    else:
        await chat(line, connection, friend)


async def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("invitation", nargs="?")
    p.add_argument("--name", default="", help="how the other person sees you")
    p.add_argument("--test", action="store_true", help="only measure, no chat")
    a = p.parse_args()
    endpoint = await iroh.Endpoint.bind(iroh.EndpointOptions(preset=iroh.preset_n0(), alpns=[ALPN]))
    try:
        try:
            await asyncio.wait_for(endpoint.online(), 20)
        except asyncio.TimeoutError:
            print("iroh's public servers can't be reached. It may still work inside one network.", flush=True)
        if a.invitation:
            await guest(endpoint, a.invitation, a.name or "guest", a.test)
        else:
            await host(endpoint, a.name or "host", a.test)
    finally:
        await endpoint.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")
