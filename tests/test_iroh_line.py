"""The Swax Network over iroh: the way in to a relay from another network. Here iroh runs on this PC only, without the internet."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys

import pytest

from swarm.hub import Hub
from swarm.net import iroh_line, prefs
from swarm.net.identity import Identity
from swarm.net.iroh_line import Door, Refused, Writer
from swarm.net.node import QueueConfirmHandler, SwaxNode, normalize_relay_url
from swarm.net.relay import Relay
from swarm.net.ws import ws_connect
from test_acp_net import Desk, net, until  # noqa: F401
from test_acp_editor import Client, model_of
from test_chat import me, screen  # noqa: F401

ID, CODE = "ab" * 32, "x" * 22
needs_iroh = pytest.mark.skipif(not iroh_line.available(), reason="there is no iroh for this system")


@pytest.fixture
def offline(tmp_path, monkeypatch):
    """Real iroh connections, but only on this PC: no public servers, and the address is known instead of looked up."""
    iroh = pytest.importorskip("iroh")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_RELAY", raising=False)
    where: dict[str, list[str]] = {}

    async def endpoint(_, **options):
        made = await iroh.Endpoint.bind(iroh.EndpointOptions(preset=iroh.preset_minimal(), relay_mode=iroh.RelayMode.disabled(),
                                                             bind_addr="127.0.0.1:0", **options))
        if "secret_key" in options:
            where[made.id().to_bytes().hex()] = list(made.bound_sockets())
        return made

    def address(_, who):
        return iroh.EndpointAddr(iroh.EndpointId.from_bytes(bytes.fromhex(who)), None, where.get(who, []))
    monkeypatch.setattr(iroh_line, "_endpoint", endpoint)
    monkeypatch.setattr(iroh_line, "_where", address)
    real = Door.open
    monkeypatch.setattr(Door, "open", lambda self, seconds=0.1: real(self, seconds))
    return where


def run(work, seconds=40):
    asyncio.run(asyncio.wait_for(work, seconds))


# ------------------------------------------------------------- the address ---

@pytest.mark.parametrize("bad", [f"iroh://{ID}", f"iroh://{ID}/", f"iroh://{ID}/{CODE[:-1]}", f"iroh://{ID[:-2]}/{CODE}",
                                 f"iroh://{ID}/{CODE}x", f"iroh://{ID}/{CODE}\n/etc", f"iroh://{ID.upper()}/{CODE}"])
def test_an_incomplete_address_is_refused_before_anything_connects(bad):
    with pytest.raises(ValueError, match="not complete"):
        normalize_relay_url(bad)


def test_a_whole_address_stays_as_it_is_and_is_not_shown():
    address = f"iroh://{ID}/{CODE}"
    assert normalize_relay_url(f" {address} ") == address
    assert CODE not in iroh_line.relay_name(address) and ID not in iroh_line.relay_name(address)
    assert iroh_line.relay_name("ws://192.168.1.5:8765") == "ws://192.168.1.5:8765"


def test_the_id_and_code_are_kept_and_only_the_code_is_renewed(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    first = iroh_line._keys()
    assert iroh_line._keys() == first and len(first[0]) == 32 and iroh_line.ADDRESS.fullmatch(f"iroh://{ID}/{first[1]}")
    again = iroh_line._keys(renew=True)
    assert again[0] == first[0] and again[1] != first[1] and iroh_line._keys() == again
    file = tmp_path / "net-line.json"
    if sys.platform != "win32":
        assert file.stat().st_mode & 0o777 == 0o600
    for broken in ("", "[]", "{}", '{"key": "zz", "code": 5}', '{"key": "ab", "code": "short"}'):
        file.write_text(broken)
        key, code = iroh_line._keys()
        assert len(key) == 32 and len(code) == 22 and json.loads(file.read_text())["code"] == code


# ----------------------------------------------------------------- the line ---

class Node:
    """One person."""

    def __init__(self, tmp_path, name, relay):
        self.hub, self.notes, self.lost = Hub(), [], []
        self.node = SwaxNode(self.hub, Identity.load_or_create(name, tmp_path / f"{name}.json"), relay_url=relay, visibility="public",
                             confirm=QueueConfirmHandler(self.hub, timeout=20), friends_path=tmp_path / f"{name}-f.json",
                             audit_path=tmp_path / f"{name}-a.jsonl", loans_path=tmp_path / f"{name}-l.json")
        self.hub.events.subscribe(self.heard)

    def heard(self, e):
        if e.kind == "net_note":
            self.notes.append(e.data["text"])
        elif e.kind == "net_disconnected":
            self.lost.append(e.data)

    async def __aenter__(self):
        await self.node.connect()
        return self

    async def __aexit__(self, *_):
        await self.node.disconnect()
        await self.hub.close()


async def befriend(a, b):
    asked = asyncio.ensure_future(a.node.greet(b.node.identity.address))
    req = await until(lambda: next(iter(b.node.confirm.pending), None))
    b.node.confirm.decide(req, {"accepted": True})
    assert (await asked)["ok"]


@needs_iroh
def test_friends_talk_over_iroh_and_through_the_relay_at_the_same_time(offline, tmp_path):
    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        async with Node(tmp_path, "omar", relay.url) as omar, Node(tmp_path, "walid", door.address) as walid:
            assert (omar.node.path, walid.node.path) == ("", "direct")
            await befriend(walid, omar)
            long = "سلام 👋 " + "a long message " * 600
            await walid.node.send_offline_note(omar.node.identity.address, long)
            for i in range(30):
                await omar.node.send_offline_note(walid.node.identity.address, f"line {i}")
            await until(lambda: len(walid.notes) == 30 and omar.notes)
            assert omar.notes == [long.strip()] or omar.notes == [long]
            assert walid.notes == [f"line {i}" for i in range(30)]
            assert CODE not in str(walid.node._info()) and door.address not in str(walid.node._info())
        await door.close()
        await relay.close()
    run(main())


@needs_iroh
def test_a_wrong_or_renewed_code_never_reaches_the_relay(offline, tmp_path, monkeypatch):
    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        reached = []
        real = asyncio.open_connection
        monkeypatch.setattr(iroh_line.asyncio, "open_connection", lambda *a, **k: reached.append(a) or real(*a, **k))
        with pytest.raises(Refused, match="no longer valid"):
            await ws_connect(door.address[:-22] + "y" * 22)
        old = door.address
        door.renew()
        assert old != door.address and old[:-22] == door.address[:-22]
        with pytest.raises(Refused):
            await ws_connect(old)
        assert reached == []
        ws = await ws_connect(door.address)
        assert (await ws.recv_json())["type"] == "challenge" and len(reached) == 1
        await ws.close()
        await door.close()
        await relay.close()
    run(main())


@needs_iroh
def test_the_friend_comes_back_when_the_host_restarts(offline, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.net.node.RECONNECT_DELAYS", (0.1,))

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        address = door.address
        async with Node(tmp_path, "walid", address) as walid:
            await door.close()
            await relay.close()
            await until(lambda: walid.node.reconnecting)
            relay = await Relay("127.0.0.1", 0).start()             # even on another port
            door = Door(relay.port)
            await door.open()
            assert door.address == address
            await until(lambda: walid.node.connected, 20)
            await door.close()
            await relay.close()
    run(main())


@needs_iroh
def test_after_a_new_code_a_friend_is_told_and_does_not_try_for_ever(offline, tmp_path, monkeypatch):
    monkeypatch.setattr("swarm.net.node.RECONNECT_DELAYS", (0.1,))

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        async with Node(tmp_path, "walid", door.address) as walid:
            door.renew()
            assert walid.node.connected                             # who is inside stays
            walid.node._ws.abort()
            await until(lambda: walid.lost)
            assert "Ask your friend for a new one" in walid.lost[0]["refused"] == walid.node.offline_reason
            assert not walid.node.reconnecting and not walid.node.connected
            with pytest.raises(Refused):
                await walid.node.connect_or_keep_trying()
        await door.close()
        await relay.close()
    run(main())


@needs_iroh
def test_callers_that_say_nothing_are_shown_out_and_the_door_leaves_nothing_behind(offline, tmp_path, monkeypatch):
    monkeypatch.setattr(iroh_line, "CODE_SECONDS", 0.5)
    monkeypatch.setattr(iroh_line, "MAX_CALLERS", 5)
    import iroh

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        who, _ = iroh_line.split(door.address)
        callers = await asyncio.gather(*[iroh_line._endpoint(iroh) for _ in range(12)])

        async def call(endpoint):
            try:
                connection = await endpoint.connect(iroh_line._where(iroh, who), iroh_line.ALPN)
                await connection.open_bi()
            except iroh.IrohError:
                pass
        await asyncio.gather(*[call(e) for e in callers])
        assert len(door._tasks) <= 6
        await until(lambda: len(door._tasks) == 1)                  # only the one that listens
        ws = await ws_connect(door.address)                         # and it still opens for a friend
        await ws.close()
        await door.close()
        assert not door._tasks and door.address == ""
        await asyncio.gather(*[e.close() for e in callers])
        await relay.close()
    run(main())


def test_nobody_there_and_no_iroh_are_told_in_words(tmp_path, monkeypatch):
    async def main():
        monkeypatch.setattr(iroh_line, "available", lambda: False)
        with pytest.raises(ConnectionError, match="Update swax, or use a relay"):
            await ws_connect(f"iroh://{ID}/{CODE}")
        with pytest.raises(RuntimeError, match="iroh package is missing"):
            await Door(1).open()
    run(main())


def test_a_writer_sends_in_order_and_says_when_the_line_broke():
    async def main():
        sent = []

        class Out:
            async def write_all(self, data):
                await asyncio.sleep(0)
                if data == b"bad":
                    raise RuntimeError("gone")
                sent.append(data)

        async def hang_up():
            sent.append(b"closed")
        w = Writer(Out(), hang_up)
        w.write(b"a")
        w.write(b"b")
        await asyncio.gather(w.drain(), w.drain())
        w.write(b"bad")
        with pytest.raises(ConnectionResetError, match="gone"):
            await w.drain()
        w.close()
        w.close()
        await w.wait_closed()
        w.write(b"late")
        with pytest.raises(ConnectionResetError):
            await w.drain()
        assert b"".join(sent) == b"abclosed"
    run(main())


# --------------------------------------------------------------- the editor ---

@pytest.fixture
def ports(monkeypatch):
    """Relays of the tests get any free port, and stay on this PC."""
    import swarm.net.relay as relay_module
    asked = []

    class Local(Relay):
        def __init__(self, host, port):
            asked.append(host)
            super().__init__("127.0.0.1", 0)
    monkeypatch.setattr(relay_module, "Relay", Local)
    monkeypatch.setattr(relay_module, "lan_addresses", lambda: ["192.168.1.5"])
    return asked


@needs_iroh
def test_editor_opens_a_network_for_anywhere_and_a_friend_joins_with_the_message(offline, ports, tmp_path):
    async def main():
        async with Client(tmp_path, model_of()) as c:
            desk = Desk(c)
            try:
                s = (await desk("host", handle="omar", reach="anywhere"))["state"]
                assert ports == ["127.0.0.1"]                       # the port without a password is not open to others
                assert (s["status"], s["reach"], s["hosted"], s["internet"]) == ("online", "anywhere", "anywhere", True)
                inv = await desk("invite")
                assert inv["reach"] == "anywhere" and not inv["local"]
                address = re.fullmatch(r"/net join (iroh://\S+) @omar#[0-9a-f]+", inv["invite"])[1]
                async with Node(tmp_path, "walid", address) as walid:
                    asked = asyncio.ensure_future(walid.node.greet(s["address"]))
                    r = await desk.request("greet")
                    await desk("decide", id=r["id"], choice="accept")
                    assert (await asked)["ok"]
                    await until(lambda: desk.state["friends"][0]["status"] == "online")      # at once, not at the next look
                    await desk("say", to=walid.node.identity.address, text="hello from another network")
                    await until(lambda: walid.notes == ["hello from another network"])
                new = await desk("renew")
                assert new["invite"] != inv["invite"] and new["invite"].split("/")[3] == inv["invite"].split("/")[3]
                with pytest.raises(Refused):
                    await ws_connect(address)

                await desk("disconnect")                            # the next day: one click runs it again
                s = (await desk("connect"))["state"]
                assert (s["reach"], s["status"]) == ("anywhere", "online") and (await desk("invite"))["invite"] == new["invite"]

                s = (await desk("host", reach="here"))["state"]      # and it can change
                assert ports[-1] == "0.0.0.0" and (s["reach"], s["hosted"]) == ("here", "here")
                assert "ws://192.168.1.5" in (await desk("invite"))["invite"]
                assert "Only a network" in await desk("renew", ok=False)
                assert "must be" in await desk("host", ok=False, reach="mars")
            finally:
                if c.srv.net:
                    await c.srv.net.close()
    run(main())


@needs_iroh
@pytest.mark.parametrize("around", ["{}", "  {}\n", "Hi! Paste this in swax:\n\n{}\n\nSee you, Omar", "`{}`"])
def test_editor_joins_over_iroh_with_the_line_or_the_whole_message(offline, tmp_path, around):
    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        async with Node(tmp_path, "omar", relay.url) as omar, Client(tmp_path, model_of()) as c:
            desk = Desk(c)
            try:
                line = f"/net join {door.address} {omar.node.identity.address}"
                s = (await desk("join", handle="walid", invite=around.format(line)))["state"]
                assert s["path"] == "direct" and door.address not in s["friendly"] and s["hosted"] == ""
                req = await until(lambda: next(iter(omar.node.confirm.pending), None))
                omar.node.confirm.decide(req, {"accepted": True})
                await until(lambda: desk.state["friends"] and desk.state["friends"][0]["status"] == "online")
                assert prefs.load().relay == door.address

                if around != "{}":
                    return
                door.renew()
                await desk("disconnect")
                assert "Ask your friend for a new one" in await desk("connect", ok=False)
                await door.close()
                assert "can't be reached" in await desk("connect", ok=False)
            finally:
                if c.srv.net:
                    await c.srv.net.close()
        await relay.close()
    run(main(), 90)


def test_editor_without_iroh_still_hosts_for_this_network(ports, tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(iroh_line, "available", lambda: False)

    async def main():
        async with Client(tmp_path, model_of()) as c:
            desk = Desk(c)
            try:
                assert "iroh package is missing" in await desk("host", ok=False, handle="omar", reach="anywhere")
                s = (await desk("host", handle="omar"))["state"]
                assert (s["status"], s["reach"], s["internet"], ports) == ("online", "here", False, ["0.0.0.0"])
            finally:
                if c.srv.net:
                    await c.srv.net.close()
    run(main())


# ------------------------------------------------------------- the terminal ---

@needs_iroh
def test_terminal_opens_the_network_and_shows_the_code_only_in_the_invitation(offline, me, screen, tmp_path):  # noqa: F811
    from swarm.cli import app
    app.route("/net host anywhere")
    app.route("/net on omar")
    assert me.door is not None and prefs.load().host_anywhere and "never your messages" in " ".join(screen.getvalue().split())
    app.route("/net status")
    app.route("/net peers")
    code = me.door.address.rpartition("/")[2]
    assert code not in screen.getvalue()
    app.route("/net invite")
    assert f"/net join {me.door.address} @omar#" in screen.getvalue()

    friend = Node(tmp_path, "walid", me.door.address)
    me.call(friend.__aenter__(), 20)
    assert friend.node.path == "direct"
    me.call(friend.__aexit__(), 20)
    app.route("/net host off")
    assert me.door is None and me.relay is None


# ----------------------------------------------------------------- for real ---

@needs_iroh
@pytest.mark.skipif(os.environ.get("SWAX_TEST_INTERNET") != "1", reason="uses iroh's public servers: set SWAX_TEST_INTERNET=1")
def test_over_the_internet(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))

    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        door = Door(relay.port)
        await door.open()
        assert door.online
        async with Node(tmp_path, "omar", relay.url) as omar, Node(tmp_path, "walid", door.address) as walid:
            await befriend(walid, omar)
            await walid.node.send_offline_note(omar.node.identity.address, "hello")
            await until(lambda: omar.notes == ["hello"])
            assert walid.node.path in ("direct", "relay")
        await door.close()
        await relay.close()
    run(main(), 60)
