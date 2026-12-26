"""What an outside audit found on 26 December 2026: each attack, tried."""

from __future__ import annotations

import asyncio
import http.server
import json
import math
import os
import socket
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest

import swarm.net.relay as relay_module
import swarm.net.ws as ws_module
from swarm import auth, paths
from swarm.cli.web import WebCockpit
from swarm.hub import Hub
from swarm.net import iroh_line
from swarm.net.borrow import Loan
from swarm.net.identity import Identity, hello_bytes
from swarm.net.node import GreetDecision, SwaxNode
from swarm.net.relay import Relay
from swarm.net.ws import WebSocketClosed, ws_connect
from swarm.security import guardrails
from swarm.security.guardrails import GuardrailEngine
from swarm.tools.mcp_client import MCPServerSpec
from swarm.tools.web_tools import web_fetch


def run(work, seconds=40):
    asyncio.run(asyncio.wait_for(work, seconds))


# ------------------------------------------------------------ swax --web ---

async def call(port, head: str, body: bytes = b"", wait: float = 5.0) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(head.replace("\n", "\r\n").encode() + b"\r\n\r\n" + body)
    try:
        return (await asyncio.wait_for(reader.read(), wait)).decode()
    finally:
        writer.close()


def cockpit(test):
    async def main():
        hub, got = Hub(), []
        hub.send = lambda *a, **k: got.append(a)
        c = await WebCockpit(hub, port=0).start()
        try:
            await test(c, got)
        finally:
            await c.close()
            await hub.close()
    run(main())


BODY = b'{"text": "hello"}'
GOOD = {"Host": "127.0.0.1", "Content-Type": "application/json", "Content-Length": str(len(BODY))}


@pytest.mark.parametrize("change, status", [
    ({}, 200),
    ({"Origin": "http://127.0.0.1"}, 200),
    ({"Host": "localhost:9000", "Origin": "http://localhost:9000"}, 200),         # through an ssh tunnel
    ({"Content-Type": "application/json; charset=utf-8"}, 200),
    ({"X-Swax-Key": None}, 401),
    ({"X-Swax-Key": "wrong"}, 401),
    ({"Origin": "https://evil.example"}, 403),
    ({"Origin": "null"}, 403),
    ({"Origin": "http://127.0.0.1:1"}, 403),                                    # another program of this PC
    ({"Host": "evil.example"}, 403),                                            # DNS rebinding
    ({"Host": "evil.example", "Origin": "http://evil.example"}, 403),
    ({"Host": "127.0.0.1.evil.example"}, 403),
    ({"Host": None}, 403),
    ({"Content-Type": "text/plain"}, 415),
    ({"Content-Type": None}, 415),
    ({"Content-Length": "-5"}, 400),
    ({"Content-Length": "abc"}, 400),
    ({"Content-Length": "99999999"}, 413),
    ({"Transfer-Encoding": "chunked"}, 400),
])
def test_only_its_own_page_may_give_the_agent_work(change, status):
    async def test(c, got):
        headers = {k: v for k, v in {**GOOD, "X-Swax-Key": c._key, **change}.items() if v is not None}
        said = await call(c.port, "\n".join(["POST /api/prompt HTTP/1.1", *(f"{k}: {v}" for k, v in headers.items())]), BODY)
        assert said.split()[1] == str(status)
        assert bool(got) == (status == 200)
        assert "Error" not in said.partition("\r\n\r\n")[2]             # nothing about the inside of swax
    cockpit(test)


def test_the_link_opens_the_page_and_nothing_else_does():
    async def test(c, got):
        assert c.link.startswith(c.url + "/?key=")
        for path in ("/", "/api/state", "/api/events", "/?key=wrong"):
            said = await call(c.port, f"GET {path} HTTP/1.1\nHost: 127.0.0.1")
            assert said.split()[1] == "401" and c._key not in said
        said = await call(c.port, f"GET {c.link.removeprefix(c.url)} HTTP/1.1\nHost: 127.0.0.1")
        cookie = said.split("Set-Cookie: ")[1].split(";")[0]
        assert said.split()[1] == "303" and "HttpOnly; SameSite=Strict" in said
        page = await call(c.port, f"GET / HTTP/1.1\nHost: 127.0.0.1\nCookie: other=1; {cookie}")
        head, _, html = page.partition("\r\n\r\n")
        assert "SWAX MISSION CONTROL" in html and "@NONCE@" not in html
        for rule in ("frame-ancestors 'none'", "X-Frame-Options: DENY", "nosniff", "default-src 'none'"):
            assert rule in head
        assert "onclick=" not in html and "onsubmit=" not in html       # the page's rules would stop them
        other = WebCockpit(c.hub, port=0)
        assert other._key != c._key
    cockpit(test)


def test_a_slow_or_huge_request_does_not_stay(monkeypatch):
    monkeypatch.setattr("swarm.cli.web.REQUEST_SECONDS", 0.5)

    async def test(c, got):
        began = time.monotonic()
        assert await call(c.port, "POST /api/prompt HTTP/1.1\nContent-Length: 50", b"x") == ""
        assert time.monotonic() - began < 4
        many = "\n".join(f"X-{i}: 1" for i in range(200))
        assert (await call(c.port, f"GET / HTTP/1.1\n{many}")).split()[1] == "413"
        for bad in (b"[1]", b"{", b"\xff\xfe"):
            said = await call(c.port, f"POST /api/perm HTTP/1.1\nHost: localhost\nX-Swax-Key: {c._key}\n"
                                      f"Content-Type: application/json\nContent-Length: {len(bad)}", bad)
            assert said.split()[1] == "400"
        assert c._clients == 0
    cockpit(test)


def test_a_page_that_does_not_keep_up_loses_the_oldest_events():
    async def main():
        q = asyncio.Queue(maxsize=2)
        for i in "abc":
            WebCockpit._offer(q, i)
        assert [q.get_nowait(), q.get_nowait()] == ["b", "c"]
    run(main())


# ----------------------------------------------------------------- relay ---

async def line(relay, who, friends=(), visibility="private"):
    ws = await ws_connect(relay.url)
    nonce = (await ws.recv_json())["nonce"]
    await ws.send_json({"type": "hello", "handle": who.handle, "ed25519_pub": who.ed25519_pub_b64, "x25519_pub": who.x25519_pub_b64,
                        "x25519_sig": who.x25519_sig_b64, "sig": who.sign_bytes(hello_bytes(nonce)), "visibility": visibility, "friends": list(friends)})
    assert (await ws.recv_json())["type"] == "welcome"
    return ws


async def say(ws, **msg):
    await ws.send_json({"req_id": "r", **msg})
    return await ws.recv_json()


def relay_with(test, **options):
    async def main():
        relay = await Relay("127.0.0.1", 0, **options).start()
        try:
            await test(relay, *(Identity.generate(n) for n in ("mona", "carl", "dina")))
        finally:
            await relay.close()
    run(main())


def test_a_claimed_common_friend_must_be_there_to_confirm_it():
    async def test(relay, mona, carl, dina):
        shy = await line(relay, carl, [dina.address], "friends-of-friends")
        stranger = await line(relay, mona, [dina.address])
        assert (await say(stranger, type="lookup_peer", to=carl.address))["peer"] is None
        common = await line(relay, dina, [carl.address])
        assert (await say(stranger, type="lookup_peer", to=carl.address))["peer"] is None       # dina doesn't know mona
        await say(common, type="status", friends=[carl.address, mona.address])
        assert (await say(stranger, type="lookup_peer", to=carl.address))["peer"]["address"] == carl.address
        shy.abort()
    relay_with(test)


def test_notes_are_kept_only_within_limits(monkeypatch):
    async def test(relay, mona, carl, dina):
        ws = await line(relay, mona)

        async def note(to, size=10):
            res = await say(ws, type="offline_send", to=to, envelope="a" * size)
            assert bool(res["reason"]) != (res["queued"] or res["delivered"])
            return res["queued"]
        assert not await note("nobody") and not await note("@x#1") and not relay.offline_inbox
        assert not await note(carl.address, relay_module.MAX_NOTE_BYTES)
        assert await note(carl.address, 60_000)                                 # a friend who is away
        here = await line(relay, dina)
        assert not await note(dina.address)                                     # is here, and doesn't know mona
        monkeypatch.setattr(relay_module, "MAX_WAITING_PER_SENDER", 100_000)
        assert not await note(dina.address.replace("dina", "dino"), 60_000)
        monkeypatch.setattr(relay_module, "MAX_WAITING_PER_SENDER", 10**9)
        monkeypatch.setattr(relay_module, "MAX_WAITING_BYTES", 100_000)
        assert not await note(dina.address.replace("dina", "dino"), 60_000)
        for item in relay.offline_inbox[carl.address]:                          # a day later there is room again
            item["queued_at"] -= relay_module.INBOX_TTL_SECONDS + 1
        relay._swept = -100.0
        assert await note(dina.address.replace("dina", "dino"), 60_000)
        assert carl.address not in relay.offline_inbox
        here.abort()
    relay_with(test)


def test_the_size_of_what_waits_is_counted_right():
    relay = Relay()
    for i in range(3):
        relay._enqueue_offline("@bob#1", {"from": "@a#2", "n": i})
        relay._enqueue_offline("@eve#1", {"from": "@b#2", "n": i})
    waiting = [it["size"] for box in relay.offline_inbox.values() for it in box]
    assert relay._waiting_bytes.total() == sum(waiting) > 0
    for who in ("@bob#1", "@eve#1"):
        relay._set_inbox(who, [])
    assert not relay._waiting_bytes and not relay.offline_inbox


def test_checks_end_when_somebody_leaves_and_ids_are_not_taken_over():
    async def test(relay, mona, carl, dina):
        asker, other, checker = await line(relay, mona), await line(relay, carl), await line(relay, dina, visibility="public")
        await asker.send_json({"type": "verify_req", "req_id": "v1", "to": dina.address})
        assert (await checker.recv_json())["from"] == mona.address
        taken = await say(other, type="verify_req", req_id="v1", to=dina.address)
        assert not taken["ok"] and relay.pending_verifies["v1"][0] == mona.address
        checker.abort()
        assert (await asker.recv_json())["status"] == "unavailable" and not relay.pending_verifies
        checker = await line(relay, dina, visibility="public")
        await asker.send_json({"type": "verify_req", "req_id": "v2", "to": dina.address})
        await checker.recv_json()
        asker.abort()
        while relay.pending_verifies:
            await asyncio.sleep(0.02)
    relay_with(test)


def test_a_flood_is_hung_up_on_and_friend_lists_have_an_end(monkeypatch):
    monkeypatch.setattr(relay_module, "MAX_FRIENDS", 3)

    async def test(relay, mona, carl, dina):
        ws = await line(relay, mona, [f"@f{i}#1" for i in range(9)])
        assert len(relay.peers[mona.address].friends) == 3
        await say(ws, type="status", friends=[7, None, "@a#1", "@b#1"])
        assert relay.peers[mona.address].friends == {"@a#1"}
        with pytest.raises(WebSocketClosed):
            for _ in range(200):
                await say(ws, type="ping")
        other = await line(relay, carl)
        assert (await say(other, type="ping"))["type"] == "pong"
    relay_with(test, rate_limit=5)


def test_the_relay_takes_programs_not_web_pages_and_not_without_end(monkeypatch):
    monkeypatch.setattr(ws_module, "MAX_LINES", 2)

    async def test(relay, mona, carl, dina):
        shake = "GET / HTTP/1.1\nHost: x\nUpgrade: websocket\nSec-WebSocket-Key: AAAAAAAAAAAAAAAAAAAAAA=="
        assert "403" in await call(relay.port, shake + "\nOrigin: https://evil.example")
        first = await line(relay, mona)
        second = await line(relay, carl)
        with pytest.raises((ConnectionError, asyncio.IncompleteReadError)):
            await line(relay, dina)
        first.abort()
        while mona.address in relay.peers:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        third = await line(relay, dina)
        second.abort()
        third.abort()
    relay_with(test)


# ------------------------------------------------------------------ node ---

def test_a_relay_cannot_show_the_same_question_or_note_twice(tmp_path):
    async def main():
        relay = await Relay("127.0.0.1", 0).start()
        asked, hubs = [], [Hub(), Hub()]

        class Human:
            async def confirm_greet(self, offer):
                return GreetDecision(accepted=True)

            async def confirm_inbound(self, offer):
                asked.append(offer.question)
                return SimpleNamespace(action="manual", manual_answer="Yes.", save_skill=False, files=False)

        def node(name, hub, **more):
            who = Identity.load_or_create(name, path=tmp_path / f"{name}.json")
            return SwaxNode(hub, who, relay_url=relay.url, visibility="public", friends_path=tmp_path / f"{name}-friends.json",
                            audit_path=tmp_path / f"{name}-audit", loans_path=tmp_path / f"{name}-loans", **more)
        ann, ben = node("ann", hubs[0]), node("ben", hubs[1], confirm=Human())
        try:
            await ann.connect()
            await ben.connect()
            kept = []
            real = ben._handle_incoming_ask

            async def spy(msg):
                kept.append(msg)
                await real(msg)
            ben._handle_incoming_ask = spy
            assert "Yes." in await ann.ask(from_session="x", to=ben.identity.address, question="Is it so?", confirmed=True)
            await real(kept[0])                                         # the relay sends it again
            assert len(asked) == 1

            env = ann.identity.seal_for(ben.identity.x25519_pub_b64, {"question": "Old?", "ts": time.time() - 90_000},
                                        aad=f"ask:old1:{ann.identity.address}:{ben.identity.address}")
            await real({**kept[0], "req_id": "old1", "envelope": env, "sig": ann.identity.sign_obj(
                {"req_id": "old1", "to": ben.identity.address, "envelope": env})})
            assert len(asked) == 1
            env = ann.identity.seal_for(ben.identity.x25519_pub_b64, {"question": "From an older swax?"},
                                        aad=f"ask:new1:{ann.identity.address}:{ben.identity.address}")
            await real({**kept[0], "req_id": "new1", "envelope": env, "sig": ann.identity.sign_obj(
                {"req_id": "new1", "to": ben.identity.address, "envelope": env})})
            assert asked == ["Is it so?", "From an older swax?"]

            assert (await ann.greet(ben.identity.address, "hi"))["ok"]
            env = ann.identity.seal_for(ben.identity.x25519_pub_b64, {"text": "Lunch?", "ts": time.time()},
                                        aad=f"offline:{ann.identity.address}:{ben.identity.address}")
            note = {"from": ann.identity.address, "envelope": env,
                    "sig": ann.identity.sign_obj({"to": ben.identity.address, "envelope": env})}
            assert ben._open_note(note)["body"]["text"] == "Lunch?"
            assert ben._open_note(note) is None
            assert node("ben", hubs[1])._open_note(note) is None        # after a restart too
        finally:
            for hub in hubs:
                await hub.close()
            await relay.close()
    run(main())


def test_a_prepared_request_id_is_not_taken():
    from swarm.net.node import REQUEST_ID
    assert REQUEST_ID.fullmatch("3f2a9c0011aa")
    for bad in ("", "x' onclick='", 'x"', "<b>", "a b", "é", "a" * 65):
        assert not REQUEST_ID.fullmatch(bad)


# ----------------------------------------------------------------- loans ---

def book(tmp_path):
    from swarm.net.borrow import LoanBook
    said = []
    node = SimpleNamespace(hub=SimpleNamespace(events=SimpleNamespace(publish=lambda who, kind, data: said.append((kind, data)))))
    return LoanBook(node, tmp_path / "loans.json"), said


def test_only_the_lender_can_answer(tmp_path):
    async def main():
        b, _ = book(tmp_path)
        now = time.time()
        b.loans["l1"] = Loan("l1", "@lender#1", "borrowed", 1000, 5, now + 60, now)
        fut = asyncio.get_running_loop().create_future()
        b._waiting["c1"] = ("l1", fut)
        await b.on_message("@other#2", {"op": "call_result", "call_id": "c1", "response": {}})
        assert not fut.done()
        await b.on_message("@lender#1", {"op": "call_result", "call_id": "c1", "response": {}})
        assert fut.done()
    run(main())


@pytest.mark.parametrize("change", [{"tokens": -5}, {"tokens": "9"}, {"tokens": None}, {"tokens": True}, {"tokens": 10**12}, {"calls": 0},
                                    {"seconds": math.nan}, {"seconds": -1}, {"seconds": "1"}, {}])
def test_a_loan_with_impossible_numbers_is_refused_and_told(tmp_path, change):
    async def main():
        b, said = book(tmp_path)
        b._asked["l1"] = "@lender#1"
        await b.on_message("@lender#1", {"op": "loan_answer", "loan_id": "l1", "ok": True, "tokens": 5000, "calls": 3,
                                         "seconds": 60, "model": "m", **change})
        assert ("l1" in b.loans) == (not change)
        assert [d["ok"] for k, d in said if k == "net_loan_answer"] == [not change]
    run(main())


# ------------------------------------------------------------- iroh door ---

def test_callers_without_the_code_make_room(monkeypatch):
    monkeypatch.setattr(iroh_line, "MAX_CALLERS", 3)

    async def main():
        door, calls, gone = iroh_line.Door(1), asyncio.Queue(), []

        class Silent:
            def __init__(self, n):
                self.n = n

            async def accept(self):
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    gone.append(self.n)
                    raise

            async def refuse(self):
                gone.append(f"refused {self.n}")
        door._endpoint = SimpleNamespace(accept_next=calls.get, close=lambda: asyncio.sleep(0))
        door._spawn(door._listen())
        for n in range(6):
            calls.put_nowait(Silent(n))
            await asyncio.sleep(0.02)
        assert gone == [0, 1, 2] and len(door._strangers) == 3
        await door.close()
    run(main())


# ------------------------------------------------------------ web access ---

@pytest.fixture
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302 if self.path == "/go" else 200)
            if self.path == "/go":
                self.send_header("Location", f"http://localhost:{self.server.server_port}/")
            self.end_headers()
            if self.path != "/go":
                self.wfile.write(b"INSIDE")

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


def fetch(tmp_path, url, **rules):
    engine = GuardrailEngine(root=tmp_path)
    for k, v in rules.items():
        setattr(engine.config, k, v)

    async def main():                   # a context of its own, like a tool call
        decision = engine.check_pre_tool("web_fetch", {"url": url})
        return web_fetch(url) if decision.allowed else decision.reason
    return asyncio.run(main())


def test_the_rules_count_for_redirects_and_names(tmp_path, site, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    go = f"http://127.0.0.1:{site}/go"
    assert "INSIDE" in fetch(tmp_path, go)                              # your own PC stays reachable
    with pytest.raises(PermissionError, match="not in allow_domains"):
        fetch(tmp_path, go, allow_domains=["127.0.0.1"])
    with pytest.raises(PermissionError, match="deny_domains"):
        fetch(tmp_path, go, deny_domains=["localhost"])
    with pytest.raises(PermissionError, match="private/loopback"):
        fetch(tmp_path, f"http://localhost:{site}/", ssrf_block_private_ips=True)
    assert "private/loopback" in fetch(tmp_path, go, ssrf_block_private_ips=True, ssrf_block_metadata=False)


def test_a_name_that_changes_its_address_after_the_check_is_caught(tmp_path, site, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    real, asked = socket.getaddrinfo, []

    def lookup(host, *a, **k):
        if host != "rebind.example":
            return real(host, *a, **k)
        asked.append(host)
        return real("93.184.216.34" if len(asked) == 1 else "127.0.0.1", *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    with pytest.raises(OSError, match="private/loopback"):
        fetch(tmp_path, f"http://rebind.example:{site}/", ssrf_block_private_ips=True)
    assert len(asked) == 2


def test_through_a_proxy_the_proxy_is_not_the_target(tmp_path, site, monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": f"http://127.0.0.1:{site}"})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(guardrails.socket, "getaddrinfo", lambda h, *a, **k: [(0, 0, 0, "", ("93.184.216.34" if h == "site.example" else h, a[0] or 0))]
                        if h == "site.example" else REAL(h, *a, **k))
    assert "INSIDE" in fetch(tmp_path, "http://site.example/", ssrf_block_private_ips=True)


REAL = socket.getaddrinfo


# -------------------------------------------------------- keys on the disk ---

def test_a_key_file_is_never_open_to_others_and_never_half(tmp_path, monkeypatch):
    modes, real = [], os.replace

    def replace(a, b):
        modes.append(os.stat(a).st_mode & 0o777)
        real(a, b)
    monkeypatch.setattr(paths.os, "replace", replace)
    old = os.umask(0)
    try:
        Identity.generate("ann").save(tmp_path / "identity.json")
        auth._write_json_secure(tmp_path / "auth.json", {"x": "é"}, secret=True)
    finally:
        os.umask(old)
    assert len(modes) == 2 and (os.name == "nt" or modes == [0o600, 0o600])
    assert json.loads((tmp_path / "auth.json").read_text(encoding="utf-8")) == {"x": "é"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["auth.json", "identity.json"]
    monkeypatch.setattr(paths.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        auth._write_json_secure(tmp_path / "auth.json", {}, secret=True)
    assert json.loads((tmp_path / "auth.json").read_text(encoding="utf-8")) == {"x": "é"}
    assert len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("url, warned", [("http://tools.example/mcp", True), ("https://tools.example/mcp", False),
                                         ("http://localhost:3000/mcp", False), ("http://127.0.0.1/mcp", False)])
def test_a_tool_server_key_without_encryption_is_told(url, warned):
    spec = MCPServerSpec("x", "http", url, url=url, headers={"Authorization": "Bearer t"})
    assert bool(spec.open_secret()) == warned
    spec.headers = None
    assert not spec.open_secret()
