"""Two swax nodes on different machines: hostile peers, a dishonest relay, and lines that drop."""

from __future__ import annotations

import asyncio
import time

import pytest

import swarm.net.node as node_mod
import swarm.net.relay as relay_mod
from swarm.hub import Hub
from swarm.net.identity import Identity, clean_remote, default_identity_path, fingerprint_from_pub
from swarm.net.node import (
    GreetDecision,
    InboundDecision,
    OutboundDecision,
    QueueConfirmHandler,
    ReplyDecision,
    SwaxNode,
    normalize_relay_url,
)
from swarm.net.relay import MAX_INBOX_PER_SENDER, Relay


class Confirm:
    """Approves everything and answers by hand."""

    def __init__(self):
        self.asked, self.greeted = [], []

    async def confirm_outbound(self, p):
        return OutboundDecision(True, p.question, p.tags)

    async def confirm_inbound(self, o):
        self.asked.append(o)
        return InboundDecision("manual", "hello back")

    async def confirm_reply(self, d):
        return ReplyDecision(True, d.draft_answer)

    async def confirm_greet(self, o):
        self.greeted.append(o)
        return GreetDecision(True)

    def cancel(self, *_):
        pass


class Net:
    """A relay plus any number of nodes, closed together."""

    def __init__(self, tmp):
        self.tmp, self.nodes = tmp, []

    async def node(self, name, visibility="public", confirm=None):
        n = len(self.nodes)
        node = SwaxNode(Hub(), Identity.generate(name), relay_url=self.relay.url, visibility=visibility,
                        confirm=confirm or Confirm(), friends_path=self.tmp / f"f{n}.json",
                        audit_path=self.tmp / f"a{n}.jsonl")
        node.seen = []
        node.hub.events.subscribe(lambda e: node.seen.append((e.kind, e.data)))
        self.nodes.append(node)
        await node.connect()
        return node

    async def until(self, test, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if test():
                return True
            await asyncio.sleep(0.02)
        return False


@pytest.fixture
def net(tmp_path):
    def go(scenario):
        async def main():
            n = Net(tmp_path)
            n.relay = await Relay("127.0.0.1", 0).start()
            try:
                await scenario(n)
            finally:
                for node in n.nodes:
                    await node.disconnect()
                await n.relay.close()
        asyncio.run(asyncio.wait_for(main(), 25))
    return go


def kinds(node):
    return [k for k, _ in node.seen]


def test_address_is_long_enough_that_it_cannot_be_matched_by_trying_keys():
    ident = Identity.generate("alice")
    assert len(ident.fingerprint) == 16 and fingerprint_from_pub(ident.ed25519_pub_b64) == ident.fingerprint


def test_identity_lives_in_swax_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "h"))
    Identity.load_or_create("alice")
    assert default_identity_path() == (tmp_path / "h").resolve() / "identity.json" and default_identity_path().is_file()


@pytest.mark.parametrize("typed, url", [
    ("192.168.1.5", "ws://192.168.1.5:8765"), ("host:9000", "ws://host:9000"),
    ("https://x.example/", "wss://x.example"), ("wss://x.example", "wss://x.example"),
])
def test_relay_address_forms(typed, url):
    assert normalize_relay_url(typed) == url


def test_terminal_escape_codes_are_removed():
    assert clean_remote("a\x1b]0;t\x07b\n\tc\u202e") == "a]0;tb\n\tc"


def test_blocked_people_cannot_ask_and_block_by_name_finds_the_address(net):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        assert await b.block("@Alice") == a.identity.address
        assert "declined" in await a.ask(from_session="m", to="@bob", question="hi")
        assert b.confirm.asked == []
        with pytest.raises(LookupError):
            await b.block("@nobody")
    net(scenario)


def test_ask_without_at_sign_is_never_broadcast(net):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        assert "Nothing was sent" in await a.ask(from_session="m", to="bob", question="private")
        assert b.confirm.asked == []
    net(scenario)


def test_relay_cannot_swap_the_encryption_key(net):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        evil = Identity.generate("evil")
        n.relay.peers[b.identity.address].x25519_pub = evil.x25519_pub_b64
        assert "security error" in await a.ask(from_session="m", to="@bob", question="top secret")
        n.relay.peers[b.identity.address].x25519_sig = evil.x25519_sig_b64      # signed, but by the wrong person
        assert "security error" in await a.ask(from_session="m", to="@bob", question="top secret")
        assert b.confirm.asked == []
    net(scenario)


def test_nobody_can_make_themselves_your_friend(net):
    async def scenario(n):
        victim, spy = await n.node("victim", "private"), await n.node("spy")
        forged = {"type": "greet_reply", "req_id": "x1", "to": victim.identity.address, "accepted": True}
        await spy._send(forged)
        assert await spy.discover() == []                       # still private
        packet = {"type": "greet_result", "req_id": "x2", "ok": True, "status": "accepted",
                  "from": spy.identity.address, "from_ed25519_pub": spy.identity.ed25519_pub_b64,
                  "from_x25519_pub": spy.identity.x25519_pub_b64, "from_x25519_sig": spy.identity.x25519_sig_b64}
        n.relay._enqueue_offline(victim.identity.address, packet)       # even if the relay plays along
        assert await victim.fetch_inbox() == [] and not victim.friends.friends
        # Claiming the friendship in the login message doesn't reveal a private user either.
        n.relay.peers[spy.identity.address].friends.add(victim.identity.address)
        assert await spy.discover() == []
    net(scenario)


def test_friend_request_survives_a_long_time_offline_and_a_late_answer(net, monkeypatch):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        await b.disconnect()
        assert await n.until(lambda: b.identity.address not in n.relay.peers)
        assert (await a.greet(b.identity.address, "hey"))["status"] == "queued_offline"
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 3600)
        await b.connect()
        assert [i["kind"] for i in await b.fetch_inbox()] == ["greet"]
        assert await n.until(lambda: a.friends.is_friend(b.identity.address) and b.friends.is_friend(a.identity.address))
        assert await n.until(lambda: "net_friend_added" in kinds(a))
    net(scenario)


def test_notes_reach_online_friends_and_only_friends(net):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        with pytest.raises(LookupError):
            await a.send_offline_note("@bob", "hi")
        assert (await a.greet("@BOB"))["ok"]
        assert (await a.send_offline_note("@bob", "see PR 42"))["delivered"]
        assert await n.until(lambda: ("net_note", {"from": a.identity.address, "text": "see PR 42"}) in b.seen)
        b.friends.remove_friend(a.identity.address)
        await a.send_offline_note("@bob", "again")
        await b.list_peers()
        assert kinds(b).count("net_note") == 1
    net(scenario)


def test_note_to_a_friend_who_is_just_leaving_waits_in_the_inbox(net):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        assert (await a.greet("@BOB"))["ok"]
        # Bob's program has stopped reading, but the relay still has him online.
        line = b._ws
        await b._cancel(b._reader_task)
        b._ws = line
        sending = asyncio.create_task(a.send_offline_note("@bob", "don't lose me"))
        await asyncio.sleep(0.2)
        assert b.identity.address in n.relay.peers
        await b.disconnect()
        ack = await sending
        assert ack["queued"] is True and ack["delivered"] is False
        assert (await b.connect())["inbox_count"] == 1
        assert [i["body"]["text"] for i in await b.fetch_inbox()] == ["don't lose me"]
    net(scenario)


def test_silent_friend_does_not_block_others_and_a_note_sent_twice_shows_once(net, monkeypatch):
    monkeypatch.setattr(relay_mod, "CONFIRM_TIMEOUT", 0.5)

    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        assert (await a.greet("@BOB"))["ok"]
        # Both at once: neither side's wait may hold up the other's pong.
        acks = await asyncio.gather(a.send_offline_note("@bob", "one"), b.send_offline_note("@alice", "two"))
        assert all(x["delivered"] for x in acks)
        real = n.relay.peers[b.identity.address].ws.confirm

        async def lost_pong():
            await real()
            await asyncio.sleep(5)
        n.relay.peers[b.identity.address].ws.confirm = lost_pong
        sending = asyncio.create_task(a.send_offline_note("@bob", "three"))
        await asyncio.sleep(0.1)
        await a.list_peers()
        assert not sending.done()
        assert (await sending)["queued"]
        n.relay.peers[b.identity.address].ws.confirm = real
        assert await b.fetch_inbox() == []
        assert kinds(b).count("net_note") == 2
    net(scenario)


def test_inbox_survives_a_cut_while_it_is_fetched_and_big_ones_come_in_parts(net, monkeypatch):
    async def scenario(n):
        a, b = await n.node("alice"), await n.node("bob")
        assert (await a.greet("@BOB"))["ok"]
        await b.disconnect()
        for i in range(4):
            assert (await a.send_offline_note("@bob", f"note {i} " + "x" * 300))["queued"]
        await b.connect()
        line = b._ws
        await b._cancel(b._reader_task)
        b._ws = line
        await b._send({"type": "fetch_inbox", "req_id": "gone"})
        await asyncio.sleep(0.2)
        await b.disconnect()
        assert await n.until(lambda: len(n.relay.offline_inbox.get(b.identity.address, [])) == 4)
        await b.connect()
        monkeypatch.setattr(relay_mod, "MAX_INBOX_REPLY", 2500)
        got = [i["body"]["text"][:6] for i in await b.fetch_inbox()]
        assert got == [f"note {i}" for i in range(4)]
        assert not n.relay.offline_inbox
    net(scenario)


def test_reconnects_by_itself_after_a_cut_and_after_silence(net, monkeypatch):
    monkeypatch.setattr(node_mod, "RECONNECT_DELAYS", (0.05,))
    monkeypatch.setattr(node_mod, "PING_INTERVAL", 0.1)
    monkeypatch.setattr(node_mod, "PONG_TIMEOUT", 0.4)

    async def scenario(n):
        a = await n.node("alice")
        n.relay.peers[a.identity.address].ws.abort()
        assert await n.until(lambda: kinds(a).count("net_connected") == 2)
        real = n.relay._dispatch

        async def silent(*_):
            pass
        n.relay._dispatch = silent
        assert await n.until(lambda: kinds(a).count("net_connection_lost") == 2)
        n.relay._dispatch = real
        assert await n.until(lambda: a.connected)
        assert "Not connected" not in a.offline_reason or a.connected
        await a.disconnect()
        await asyncio.sleep(0.2)
        assert not a.connected and not a.reconnecting           # /net off means off
    net(scenario)


def test_same_identity_twice_signs_out_the_older_one_without_a_fight(net, monkeypatch):
    monkeypatch.setattr(node_mod, "RECONNECT_DELAYS", (0.05,))

    async def scenario(n):
        a = await n.node("alice")
        twin = SwaxNode(Hub(), a.identity, relay_url=n.relay.url, confirm=Confirm(), friends_path=n.tmp / "t.json",
                        audit_path=n.tmp / "t.jsonl")
        n.nodes.append(twin)
        await twin.connect()
        assert await n.until(lambda: a.replaced and not a.connected)
        await asyncio.sleep(0.3)
        assert twin.connected and not a.reconnecting and "another swax" in a.offline_reason
    net(scenario)


def test_answer_to_someone_who_left_is_reported_as_not_delivered(net):
    class Slow(Confirm):
        async def confirm_inbound(self, o):
            await self.gate.wait()
            return InboundDecision("manual", "late")

    async def scenario(n):
        confirm = Slow()
        confirm.gate = asyncio.Event()
        a, b = await n.node("alice"), await n.node("bob", confirm=confirm)
        asking = asyncio.create_task(a.ask(from_session="m", to="@bob", question="q"))
        assert await n.until(lambda: "net_request_received" in kinds(b))
        real = b._claim

        async def claim_then_asker_vanishes(req_id):
            won = await real(req_id)
            n.relay.pending.pop(req_id)
            return won
        b._claim = claim_then_asker_vanishes
        confirm.gate.set()
        assert await n.until(lambda: "net_reply_failed" in kinds(b))
        assert "net_reply_sent" not in kinds(b)
        asking.cancel()
    net(scenario)


def test_relay_error_ends_the_wait_and_bad_status_is_refused(net):
    async def scenario(n):
        a, _ = await n.node("alice"), await n.node("bob")
        with pytest.raises(ValueError):
            await a.set_status("banana")
        assert a.status == "online"
        n.relay.rate_limit = 0
        with pytest.raises(ConnectionError, match="rate_limited"):
            await a.list_peers()
    net(scenario)


def test_one_sender_cannot_fill_an_inbox():
    relay = Relay()
    sent = [relay._enqueue_offline("@bob#1", {"from": "@spam#2"}) for _ in range(MAX_INBOX_PER_SENDER + 1)]
    assert sent == [True] * MAX_INBOX_PER_SENDER + [False]
    assert relay._enqueue_offline("@bob#1", {"from": "@friend#3"})


def test_friend_requests_are_listed_with_their_id():
    async def main():
        q = QueueConfirmHandler(Hub())
        offer = node_mod.GreetOffer("abc", "@x#1", "x", "dev", [], "", "", "hello")
        task = asyncio.create_task(q.confirm_greet(offer))
        await asyncio.sleep(0)
        assert q.list_pending()[0]["stage"] == "greet"
        q.decide("abc", {"accepted": True})
        assert (await task).accepted
    asyncio.run(main())
