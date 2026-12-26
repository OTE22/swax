"""One relay, many people, and some of them trouble."""

from __future__ import annotations

import asyncio
import os
import socket
import time

import pytest

import swarm.net.node as node_module
import swarm.net.relay as relay_module
from swarm.hub import Hub
from swarm.net import iroh_line
from swarm.net.identity import Identity, hello_bytes
from swarm.net.node import SwaxNode
from swarm.net.relay import Relay
from swarm.net.ws import WebSocket, _mask_bytes, ws_connect


async def line(relay, who, friends=(), visibility="private"):
    ws = await ws_connect(relay.url)
    nonce = (await ws.recv_json())["nonce"]
    await ws.send_json({"type": "hello", "handle": who.handle, "ed25519_pub": who.ed25519_pub_b64, "x25519_pub": who.x25519_pub_b64,
                        "x25519_sig": who.x25519_sig_b64, "sig": who.sign_bytes(hello_bytes(nonce)), "visibility": visibility, "friends": list(friends)})
    assert (await ws.recv_json())["type"] == "welcome"
    return ws


def run(work, seconds=40):
    asyncio.run(asyncio.wait_for(work, seconds))


@pytest.mark.parametrize("size", [0, 1, 3, 4, 5, 125, 126, 70_001])
def test_the_fast_mask_is_the_one_of_the_standard(size):
    data, mask = os.urandom(size), b"\x00\xff\x12\x80"
    masked = _mask_bytes(data, mask)
    assert masked == bytes(b ^ mask[i % 4] for i, b in enumerate(data)) and _mask_bytes(masked, mask) == data


def test_a_big_message_does_not_keep_others_waiting():
    data = os.urandom(2 * 1024 * 1024)
    began = time.process_time()
    _mask_bytes(data, b"abcd")
    assert time.process_time() - began < 0.1                        # it was 0.4 s on a fast PC


@pytest.mark.parametrize("small", [False, True])
def test_a_friend_who_stops_reading_is_dropped_and_holds_up_nobody_for_long(monkeypatch, small):
    monkeypatch.setattr(relay_module, "SEND_TIMEOUT", 0.5)

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        omar, stuck = Identity.generate("omar"), Identity.generate("stuck")
        deaf = await line(relay, stuck, [omar.address])             # never reads again
        ws = await line(relay, omar)
        if small:                                                   # how much a system holds back for a reader differs
            relay.peers[stuck.address].ws._writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        began, answers = time.monotonic(), []
        for i in range(10):
            await ws.send_json({"type": "direct", "req_id": str(i), "to": stuck.address, "envelope": "a" * (1_900_000 if i else 10)})
            answers.append((await ws.recv_json())["ok"])
        assert answers[0] and not answers[-1] and stuck.address not in relay.peers
        assert time.monotonic() - began < 8                         # one wait, not one for each message
        deaf.abort()
        ws.abort()
        await relay.close()
    run(main())


def test_the_list_has_an_end_and_friends_come_first(monkeypatch):
    monkeypatch.setattr(relay_module, "MAX_LIST", 5)

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        omar, friend = Identity.generate("omar"), Identity.generate("friend")
        others = [await line(relay, Identity.generate(f"p{i}"), visibility="public") for i in range(8)]
        others.append(await line(relay, friend, [omar.address]))    # came last
        ws = await line(relay, omar, [friend.address])
        await ws.send_json({"type": "list_peers", "req_id": "1"})
        peers = (await ws.recv_json())["peers"]
        assert len(peers) == 5 and peers[0]["address"] == friend.address
        for x in (*others, ws):
            x.abort()
        await relay.close()
    run(main())


def test_after_disconnect_it_never_connects_again_by_itself(tmp_path, monkeypatch):
    """Also when the line breaks in the same moment."""
    monkeypatch.setattr(node_module, "RECONNECT_DELAYS", (0.05,))

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        for steps in range(25):
            hub = Hub()
            node = SwaxNode(hub, Identity.generate("omar"), relay_url=relay.url, friends_path=tmp_path / "f",
                            audit_path=tmp_path / "a", loans_path=tmp_path / "l")
            await node.connect()
            closing = asyncio.ensure_future(next(iter(relay.peers.values())).ws.close())
            for _ in range(steps):
                await asyncio.sleep(0)
            await node.disconnect()
            await closing
            assert not [t for t in asyncio.all_tasks() if "reconnect" in t.get_name() and not t.done()], steps
            await hub.close()
        await relay.close()
    run(main())


def test_one_bad_call_does_not_close_the_door(monkeypatch):
    monkeypatch.setattr(iroh_line, "RETRY_SECONDS", 0.01)

    class Endpoint:
        calls = [RuntimeError("no"), RuntimeError("no"), "friend", None]

        async def accept_next(self):
            call = self.calls.pop(0)
            seen.append(door.online)
            if isinstance(call, Exception):
                raise call
            return call

        async def close(self):
            pass

    async def main():
        nonlocal door
        door = iroh_line.Door(1)
        door._endpoint = Endpoint()
        door._now(reached=True)
        monkeypatch.setattr(door, "_let_in", let_in)
        await door._listen()
        await asyncio.sleep(0)
        assert came == ["friend"] and seen == [True, False, False, True]
        assert not door.online                                      # iroh ended: the page must not say it is open
        await door.close()

    async def let_in(who):
        came.append(who)
    came, seen, door = [], [], None
    run(main())


def test_a_door_that_is_not_open_has_no_code_to_renew(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    door = iroh_line.Door(1)
    with pytest.raises(RuntimeError, match="not open"):
        door.renew()
    assert door.address == ""


@pytest.mark.parametrize("internet_first", [True, False])
def test_an_error_while_opening_does_not_leave_the_door_marked_as_closed(monkeypatch, internet_first):
    """And the page hears of every change at once: nobody may call for hours."""
    pytest.importorskip("iroh")
    monkeypatch.setattr(iroh_line, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(iroh_line, "CALM_SECONDS", 0.1)
    monkeypatch.setattr(iroh_line, "_keys", lambda renew=False: (b"k" * 32, "x" * 22))

    class Endpoint:
        def __init__(self):
            self.internet, self.errors = asyncio.Event(), 1

        def id(self):
            return self

        def to_bytes(self):
            return b"a" * 32

        async def accept_next(self):
            if self.errors:
                self.errors -= 1
                raise RuntimeError("once")
            await asyncio.sleep(0.3)
            self.errors = 1 if not came else 0                      # one more error later, then silence
            came.append(1)
            if self.errors:
                return await self.accept_next()
            await asyncio.Event().wait()

        async def online(self):
            await self.internet.wait()

        async def close(self):
            pass

    async def main():
        endpoint = Endpoint()

        async def bind(*_, **__):
            return endpoint
        monkeypatch.setattr(iroh_line, "_endpoint", bind)
        door, said = iroh_line.Door(1), []
        if internet_first:
            endpoint.internet.set()
        await door.open(0.02)
        door.changed = lambda: said.append(door.online)
        endpoint.internet.set()                                     # or it comes back only now
        await asyncio.sleep(1)
        assert door.online and said == [True, False, True], said
        await door.close()
        assert not door.online and len(said) == 3
    came = []
    run(main())


def test_a_line_over_iroh_also_tells_what_waits():
    async def main():
        async def nothing():
            pass
        ws = WebSocket(asyncio.StreamReader(), iroh_line.Writer(None, nothing), is_client=True)      # type: ignore[arg-type]
        assert ws.backlog == 0
        ws._writer.write(b"abc")
        assert ws.backlog == 3
    run(main())
