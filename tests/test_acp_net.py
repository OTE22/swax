"""The Swax Network in an editor: `_swax/net` over `swax --acp`, against a live relay on this PC."""

from __future__ import annotations

import asyncio
import re

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from test_acp_editor import Client, model_of

from swarm.hub import Hub
from swarm.net import prefs
from swarm.net.identity import Identity
from swarm.net.node import QueueConfirmHandler, SwaxNode
from swarm.net.relay import Relay


async def until(check, seconds=10.0):
    async with asyncio.timeout(seconds):
        while not (found := check()):
            await asyncio.sleep(0.02)
        return found


class Desk:
    """The editor's side: calls actions and keeps the last state it was sent."""

    def __init__(self, client):
        self.c = client

    async def __call__(self, action, ok=True, **params):
        r = await self.c.call("_swax/net", {"action": action, **params})
        assert ("result" in r) is ok, r
        return r["result"] if ok else r["error"]["message"]

    @property
    def sent(self):
        return [m["params"] for m in self.c.wire.messages if m.get("method") == "_swax/net"]

    @property
    def state(self):
        """The last state, with the chats that were left out because they did not change."""
        states = [x["state"] for x in (m.get("params") or m.get("result") or {} for m in self.c.wire.messages) if "state" in x]
        logs: dict = {}
        for state in states:
            logs = {f["address"]: f.get("log", logs.get(f["address"], [])) for f in state["friends"]}
        return {**states[-1], "friends": [{**f, "log": logs[f["address"]]} for f in states[-1]["friends"]]}

    def notes(self):
        return [m["event"]["text"] for m in self.sent if m.get("event", {}).get("kind") == "note"]

    async def request(self, stage):
        return await until(lambda: next((r for r in self.state["requests"] if r["stage"] == stage), None))


@pytest.fixture
def net(tmp_path, monkeypatch):
    """scenario(desk, walid): our editor and a friend's swax, both on one relay. They are not friends yet."""
    home = tmp_path / "home"
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.delenv("SWAX_RELAY", raising=False)

    def go(scenario, model=None, connect=True):
        async def main():
            relay = await Relay("127.0.0.1", 0).start()
            hub = Hub()
            walid = SwaxNode(hub, Identity.generate("walid"), relay_url=relay.url, visibility="public",
                             confirm=QueueConfirmHandler(hub, timeout=20), friends_path=tmp_path / "wf.json",
                             audit_path=tmp_path / "wa.jsonl", loans_path=tmp_path / "wl.json")
            walid.notes = []
            hub.events.subscribe(lambda e: walid.notes.append(e.data["text"]) if e.kind == "net_note" else None)
            await walid.connect()
            try:
                async with Client(tmp_path, model or model_of()) as c:
                    desk = Desk(c)
                    try:
                        if connect:
                            await desk("connect", handle="omar", relay=relay.url)
                        await scenario(desk, walid)
                    finally:
                        if c.srv.net:
                            await c.srv.net.close()
            finally:
                await hub.close()
                await relay.close()
        asyncio.run(asyncio.wait_for(main(), 40))
    return go


async def befriend(desk, walid):
    await desk("join", invite=f"/net join {walid.relay_url} {walid.identity.address}")
    req = await until(lambda: next(iter(walid.confirm.pending), None))
    walid.confirm.decide(req, {"accepted": True})
    await until(lambda: desk.state["friends"] and desk.state["friends"][0]["status"] == "online")
    return walid.identity.address


def test_nothing_connects_before_the_person_asks(net):
    async def scenario(desk, walid):
        caps = (await desk.c.call("initialize", {"protocolVersion": 1}))["result"]["agentCapabilities"]
        assert caps["_meta"]["swax"]["network"] == 1
        s = (await desk("state"))["state"]
        assert (s["status"], s["handle"], s["friends"]) == ("off", "", [])
        assert "not connected" in await desk("say", ok=False, to="@walid#1", text="hi")
        assert "Start a network" in await desk("connect", ok=False, handle="omar")
        assert "Handle must be" in await desk("connect", ok=False, handle="!", relay=walid.relay_url)
        assert not (await desk("state"))["state"]["handle"]
    net(scenario, connect=False)


def test_an_invitation_connects_and_makes_friends_and_messages_flow_both_ways(net):
    async def scenario(desk, walid):
        await desk("join", invite=f"/net join {walid.relay_url} {walid.identity.address} --as omar")
        req = await until(lambda: next(iter(walid.confirm.pending), None))
        walid.confirm.decide(req, {"accepted": True})
        await until(lambda: desk.state["friends"] and desk.state["friends"][0]["status"] == "online")
        assert prefs.load().handle == "omar" and not prefs.load().auto
        address = walid.identity.address

        await desk("say", to=address, text="my key is sk-or-v1-abcdefghijklmnopqrstuvwxyz0123")
        await until(lambda: desk.state["friends"][0]["log"][0]["sent"] == "yes")
        assert desk.state["friends"][0]["log"][0]["removed"] and "sk-or" not in walid.notes[0]

        await walid.send_offline_note("@omar", "hello <b>you</b>")
        friend = await until(lambda: next((f for f in desk.state["friends"] if f["unread"]), None))
        assert (friend["name"], friend["log"][-1]["text"], friend["log"][-1]["mine"]) == ("@walid", "hello <b>you</b>", False)
        assert (await desk("read", to=address))["state"]["friends"][0]["unread"] == 0

        await walid.disconnect()
        await desk("say", to=address, text="later")
        await until(lambda: desk.state["friends"][0]["log"][-1]["sent"] == "waiting")
        assert (await desk("refresh"))["state"]["friends"][0]["status"] == "offline"
        await walid.connect()
        friend = (await desk("refresh"))["state"]["friends"][0]
        assert (friend["status"], friend["log"][-1]["sent"]) == ("online", "yes"), "he has it now: nothing waits any more"
        assert "invitation" in await desk("join", ok=False, invite="hello")
    net(scenario, connect=False)


def test_a_question_from_a_friend_is_drafted_changed_and_approved_here(net, tmp_path):
    async def scenario(desk, walid):
        await desk.c.new()
        await befriend(desk, walid)
        asking = asyncio.create_task(walid.ask(from_session="x", to="@omar", question="Which port?", confirmed=True, timeout=15))
        r = await desk.request("inbound")
        assert (r["name"], r["question"], r["friend"]) == ("@walid", "Which port?", True)
        assert "Write an answer" in await desk("decide", ok=False, id=r["id"], choice="accept")
        await desk("decide", id=r["id"], choice="draft")
        r = await desk.request("reply")
        assert r["draft"] == "Port 80" and not desk.state["drafting"]
        assert not asking.done()                                    # nothing left before the person approved it
        await desk("decide", id=r["id"], choice="accept", text="Port 8080")
        assert "Port 8080" in await asking
        await until(lambda: any("answer was sent" in t for t in desk.notes()))
        assert "already closed" in await desk("decide", ok=False, id=r["id"], choice="accept", text="again")
    net(scenario, model=model_of(ModelResponse(parts=[TextPart("Port 80")])))


def test_a_failed_draft_is_said_and_does_not_hang(net):
    async def scenario(desk, walid):
        await desk.c.new()
        await befriend(desk, walid)
        asking = asyncio.create_task(walid.ask(from_session="x", to="@omar", question="Why?", confirmed=True, timeout=15))
        await desk("decide", id=(await desk.request("inbound"))["id"], choice="draft")
        await until(lambda: any("couldn't write" in t for t in desk.notes()) or desk.state["requests"])
        if desk.state["requests"]:                                  # the harness turned the error into a text
            await desk("decide", id=desk.state["requests"][0]["id"], choice="decline")
        await asking
        assert not desk.state["drafting"]
    net(scenario, model=model_of())


def test_asking_a_friends_agent_and_a_topic(net):
    async def scenario(desk, walid):
        address = await befriend(desk, walid)
        await desk("ask", to=address, text="Tabs or spaces?")
        req = await until(lambda: next(iter(walid.confirm.pending), None))
        walid.confirm.decide(req, {"action": "manual", "answer": "Spaces"})
        await until(lambda: len(desk.state["friends"][0]["log"]) == 2)
        q, a = desk.state["friends"][0]["log"]
        assert (q["sent"], a["text"], a["by"], a["answer"]) == ("yes", "Spaces", "friend", True)

        await walid.set_status(tags=["python"])
        assert "topic" in await desk("group", ok=False, text="Why the GIL?")
        await desk("group", topic="?python", text="Why the GIL?")
        r = await desk.request("outbound")
        assert (r["question"], r["tags"]) == ("Why the GIL?", ["python"]) and not walid.confirm.pending
        await desk("decide", id=r["id"], choice="accept")
        req = await until(lambda: next(iter(walid.confirm.pending), None))
        walid.confirm.decide(req, {"action": "manual", "answer": "Refcounts"})
        done = await until(lambda: next((g for g in desk.state["group"] if g["state"] != "open"), None))
        assert done["answers"] == [{"name": "@walid", "text": "Refcounts"}]

        await desk("group", council=True, text="No, thanks")
        await desk("decide", id=(await desk.request("outbound"))["id"], choice="decline")
        assert "cancelled" in (await until(lambda: next((g for g in desk.state["group"] if g["state"] == "failed"), None)))["error"]
    net(scenario)


def test_finding_people_requests_from_strangers_and_blocking(net):
    async def scenario(desk, walid):
        await desk("status", visibility="public", presence="dnd")
        assert prefs.load().visibility == "public"
        peers = (await desk("discover"))["peers"]
        assert [(p["name"], p["friend"]) for p in peers] == [("@walid", False)]
        greeting = asyncio.create_task(walid.greet(f"@omar#{(await desk('state'))['state']['address'].partition('#')[2]}", "Hi there"))
        r = await desk.request("greet")
        assert r["intro"] == "Hi there" and r["friend"] is False
        await desk("decide", id=r["id"], choice="block")
        assert not (await greeting).get("ok")
        assert (await desk("discover"))["peers"] == []
    net(scenario)


def test_hosting_needs_no_other_program_and_ends_with_the_connection(net, monkeypatch):
    import swarm.net.relay as relay_module
    made = []

    class Local(Relay):
        def __init__(self, host, port):
            assert host == "0.0.0.0"
            super().__init__("127.0.0.1", 0)                        # tests stay on this PC
            made.append(self)
    monkeypatch.setattr(relay_module, "Relay", Local)
    monkeypatch.setattr(relay_module, "lan_addresses", lambda: ["192.168.1.5"])

    async def scenario(desk, walid):
        s = (await desk("host", handle="omar"))["state"]
        assert s["status"] == "online" and s["hosting"] == made[0].port
        inv = await desk("invite")
        assert re.fullmatch(rf"/net join ws://192\.168\.1\.5:{made[0].port} @omar#[0-9a-f]+", inv["invite"]) and inv["local"]
        assert "own invitation" in await desk("join", ok=False, invite=f"{made[0].url} {s['address']}")
        s = (await desk("disconnect"))["state"]
        assert (s["status"], s["hosting"], s["handle"]) == ("off", 0, "omar")
    net(scenario, connect=False)


def test_another_swax_on_the_network_is_not_pushed_out_without_asking(net):
    async def scenario(desk, walid):
        other = prefs.WindowLock()
        assert other.acquire()
        r = await desk("connect", handle="omar", relay=walid.relay_url)
        assert r["elsewhere"] and r["state"]["status"] == "off"
        assert (await desk("connect", handle="omar", relay=walid.relay_url, force=True))["state"]["status"] == "online"
        other.release()
        await desk("refresh")
        assert not other.acquire()                                  # it is ours now
    net(scenario, connect=False)


# ------------------------------------------------------------- hard cases ---


def test_half_an_emoji_and_odd_text_arrive(net):
    async def scenario(desk, walid):
        address = await befriend(desk, walid)
        await desk("say", to=address, text="cut \ud83d here, whole \U0001f41d")
        await until(lambda: walid.notes)
        assert walid.notes == ["cut \ufffd here, whole \U0001f41d"]
    net(scenario)


def test_an_asker_who_gives_up_stops_the_draft(net):
    gate = asyncio.Event()

    async def scenario(desk, walid):
        await befriend(desk, walid)
        await desk.c.new()
        asking = asyncio.create_task(walid.ask(from_session="x", to="@omar", question="q", confirmed=True, timeout=1))
        req = await desk.request("inbound")
        await desk("decide", id=req["id"], choice="draft")
        await until(lambda: desk.state["drafting"])
        await asking
        await until(lambda: not desk.state["drafting"], 5)
        assert not desk.state["requests"]
        await until(lambda: not [n for n in desk.c.srv.hub.sessions if n.startswith("consultant")], 5)
    net(scenario, model=model_of(ModelResponse(parts=[TextPart("late")]), gate=gate))


def test_connecting_twice_at_once_leaves_one_connection(net):
    async def scenario(desk, walid):
        both = [desk("connect", handle="omar", relay=walid.relay_url) for _ in range(3)]
        await asyncio.gather(*both)
        assert desk.state["status"] == "online"
        await desk("disconnect")
        await asyncio.sleep(0.1)
        assert not [t for t in asyncio.all_tasks() if t.get_name() == "swax-net-omar"]
    net(scenario, connect=False)


def test_nonsense_gets_a_clear_answer(net):
    async def scenario(desk, walid):
        for params, says in [
            ({"action": "say"}, "`to` is missing"), ({"action": "say", "to": [1], "text": {}}, "`to` must be text"),
            ({"action": "status", "presence": 7}, "`presence` must be text"), ({"action": "nope"}, "unknown network action"),
            ({"action": "host", "port": 70000}, "from 1 to 65535"), ({"action": "connect", "relay": "ws://"}, "not a relay address"),
            ({"action": "connect", "relay": "ws://[::1"}, "not a relay address"), ({"action": "connect", "relay": "ws://a:99999"}, "not a relay address"),
        ]:
            assert says in await desk(ok=False, **params)
        await desk.c.srv.handle_message({"id": 777, "method": "_swax/net", "params": ["x"]})
        assert "object" in next(m for m in desk.c.wire.messages if m.get("id") == 777)["error"]["message"]
    net(scenario)


def test_a_removed_friend_no_longer_gets_through(net):
    async def scenario(desk, walid):
        address = await befriend(desk, walid)
        await desk("ask", to=address, text="q")
        req = await until(lambda: next(iter(walid.confirm.pending), None))
        await desk("unfriend", to=address)
        walid.confirm.decide(req, {"action": "manual", "answer": "too late"})
        await asyncio.sleep(0.4)
        desk_ = desk.c.srv.net
        assert not desk_.unread and not desk_.log.get(address)
    net(scenario)


def test_a_chat_is_sent_again_only_when_it_changed(net):
    async def scenario(desk, walid):
        address = await befriend(desk, walid)
        await walid.send_offline_note("@omar", "x" * 5000)
        await until(lambda: desk.state["friends"][0]["unread"])
        assert "log" not in (await desk("read", to=address))["state"]["friends"][0]
        assert desk.state["friends"][0]["log"][0]["text"] == "x" * 5000
        assert (await desk("state"))["state"]["friends"][0]["log"]
    net(scenario)


def test_a_damaged_identity_is_named_and_kept(tmp_path):
    path = tmp_path / "identity.json"
    for text in ("{}", "{bad", "[]", '{"handle": "omar", "ed25519_priv": "x", "x25519_priv": 3}'):
        path.write_text(text)
        with pytest.raises(ValueError, match="identity is damaged") as err:
            Identity.load_or_create("omar", path)
        assert str(path) in str(err.value) and path.read_text() == text


def test_a_lost_connection_reads_as_reconnecting_and_comes_back(net):
    """It must not look signed out: the page would drop the open chat and ask to connect again."""
    async def scenario(desk, walid):
        relay = await Relay("127.0.0.1", 0).start()
        port = relay.port
        await desk("connect", handle="omar", relay=relay.url)
        await until(lambda: desk.state["status"] == "online")
        before = len(desk.sent)
        await relay.close()
        said = lambda: [m["state"]["status"] for m in desk.sent[before:]]       # noqa: E731
        await until(lambda: "connecting" in said())
        assert "off" not in said() and set(said()[said().index("connecting"):]) == {"connecting"}
        again = await Relay("127.0.0.1", port).start()
        try:
            await until(lambda: desk.state["status"] == "online", 20)
        finally:
            await desk("disconnect")
            await again.close()
    net(scenario, connect=False)


def test_a_message_written_while_reconnecting_goes_out_by_itself(net):
    async def scenario(desk, walid):
        relay = await Relay("127.0.0.1", 0).start()
        port, hub = relay.port, Hub()
        sara = SwaxNode(hub, Identity.generate("sara"), relay_url=relay.url, confirm=QueueConfirmHandler(hub, timeout=20),
                        friends_path=walid.friends.path.with_name("sf.json"), audit_path=walid.friends.path.with_name("sa.jsonl"),
                        loans_path=walid.friends.path.with_name("sl.json"))
        got = []
        hub.events.subscribe(lambda e: got.append(e.data["text"]) if e.kind == "net_note" else None)
        hub.events.subscribe(lambda e: asyncio.get_running_loop().call_later(
            0.1, sara.confirm.decide, e.data["req_id"], {"accepted": True}) if e.kind == "net_confirm_greet" else None)
        await sara.connect()
        await desk("connect", handle="omar", relay=relay.url)
        await desk("greet", to=sara.identity.address)
        await until(lambda: desk.state["friends"])
        await relay.close()
        await until(lambda: desk.state["status"] == "connecting")
        for text in ("one", "two"):
            await desk("say", to=sara.identity.address, text=text)
        assert [m["sent"] for m in desk.state["friends"][0]["log"]] == ["held", "held"] and got == []
        again = await Relay("127.0.0.1", port).start()
        try:
            async with asyncio.timeout(25):         # if omar is back before sara, the relay keeps them for her
                while sorted(got) != ["one", "two"]:
                    await asyncio.sleep(0.1)
                    if sara.connected:
                        got += [i["body"]["text"] for i in await sara.fetch_inbox() if i["kind"] == "note"]
            await until(lambda: {m["sent"] for m in desk.state["friends"][0]["log"]} <= {"yes", "waiting"})
        finally:
            await desk("disconnect")
            await sara.disconnect()
            await hub.close()
            await again.close()
    net(scenario, connect=False)
