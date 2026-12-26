"""How many people can one relay serve? Runs a relay as its own program and connects many real swax nodes, all on this PC.

    uv run --with psutil python trials/relay_load.py chat 300        300 people, in pairs, all writing for 15 seconds
    uv run --with psutil python trials/relay_load.py trouble         a friend who stops reading, big messages, silent callers, a long list

Nothing leaves the PC. All people are invented, their files are in a temporary folder.
"""
import asyncio
import json
import multiprocessing as mp
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
WORKERS, SECONDS, EVERY = 4, 15.0, 3.0


def relay_program(port):
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from swarm.net.relay import main; main('127.0.0.1', {port})"
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert "listening" in p.stdout.readline()
    return p


def meter(p):
    import psutil
    me = psutil.Process(p.pid)                      # a venv's python.exe on Windows starts the real one
    real = max([me, *me.children(recursive=True)], key=lambda x: x.memory_info().rss)
    return real, sum(real.cpu_times()[:2]), real.memory_info().rss / 2**20


def make(folder, name, url, visibility="private"):
    from swarm.hub import Hub
    from swarm.net.identity import Identity
    from swarm.net.node import QueueConfirmHandler, SwaxNode
    hub = Hub()
    node = SwaxNode(hub, Identity.generate(name), relay_url=url, visibility=visibility, confirm=QueueConfirmHandler(hub, timeout=20),
                    friends_path=folder / f"{name}-f.json", audit_path=folder / f"{name}-a.jsonl", loans_path=folder / f"{name}-l.json")
    node.got = []
    hub.events.subscribe(lambda e: node.got.append((e.data["text"], time.perf_counter())) if e.kind == "net_note" else None)
    return node


def befriend(a, b):
    for x, y in ((a, b), (b, a)):
        i = y.identity
        x.friends.add_friend(address=i.address, handle=i.handle, ed25519_pub=i.ed25519_pub_b64, x25519_pub=i.x25519_pub_b64)


def q(values, share):
    return sorted(values)[min(len(values) - 1, int(len(values) * share))] if values else float("nan")


def crowd(n, w, url, ready, start, out):
    async def main():
        folder = Path(tempfile.mkdtemp(prefix="swax-load-"))
        people = [make(folder, f"p{w}-{i}", url) for i in range(n)]
        for a, b in zip(people[::2], people[1::2]):
            befriend(a, b)
        ready.wait()
        t = time.perf_counter()
        tries = await asyncio.gather(*[p.connect() for p in people], return_exceptions=True)
        took, failed = time.perf_counter() - t, [repr(x) for x in tries if isinstance(x, BaseException)]
        ready.wait()
        await asyncio.sleep(0.1)
        sent, acks, errors = {}, [], []

        async def talk(k):
            me, to = people[k], people[k ^ 1].identity.address
            await asyncio.sleep(EVERY * k / n)
            end, i = time.perf_counter() + SECONDS, 0
            while time.perf_counter() < end:
                key, t0 = f"{k}/{i}", time.perf_counter()
                sent[key] = t0
                try:
                    r = await me.send_offline_note(to, f"{key} hello, مرحبا, did the tests pass?")
                    acks.append(time.perf_counter() - t0)
                    if not r.get("delivered"):
                        errors.append(f"not delivered: {r}")
                    if i % 5 == 0:
                        await me.list_peers()
                except Exception as exc:
                    errors.append(repr(exc))
                i += 1
                await asyncio.sleep(max(0, EVERY - (time.perf_counter() - t0)))
        await asyncio.gather(*[talk(k) for k in range(n)])
        await asyncio.sleep(1)
        ways, wrong, seen = [], 0, 0
        for k, p in enumerate(people):
            order = [text.split()[0] for text, _ in p.got]
            seen += len(order)
            wrong += order != [f"{k ^ 1}/{i}" for i in range(len(order))]
            ways += [at - sent[text.split()[0]] for text, at in p.got]
        ready.wait()
        out.put({"took": took, "failed": failed, "sent": len(sent), "seen": seen, "wrong": wrong, "ways": ways, "acks": acks, "errors": errors})
        for p in people:
            if p._ws:
                p._ws.abort()
    try:
        asyncio.run(asyncio.wait_for(main(), 100))
    except BaseException as exc:
        out.put({"dead": repr(exc)})
        ready.abort()


def chat(total, port):
    p = relay_program(port)
    try:
        real, c0, m0 = meter(p)
        n = total // WORKERS // 2 * 2
        gate, out = mp.Barrier(WORKERS + 1), mp.Queue()
        jobs = [mp.Process(target=crowd, args=(n, w, f"ws://127.0.0.1:{port}", gate, None, out)) for w in range(WORKERS)]
        for j in jobs:
            j.start()
        try:
            gate.wait(90)
            gate.wait(60)
            _, c1, m1 = meter(p)
            t1 = time.perf_counter()
            gate.wait(90)
            _, c2, m2 = meter(p)
            busy = (c2 - c1) / (time.perf_counter() - t1)
        except Exception:
            busy = m1 = m2 = c1 = float("nan")
        rs = [out.get(timeout=30) for _ in jobs]
        for j in jobs:
            j.join(20)
        if dead := [r["dead"] for r in rs if "dead" in r]:
            print(f"{total}: STOPPED {dead}")
            return
        flat = lambda k: [x for r in rs for x in r[k]]                                           # noqa: E731
        ways, acks, errors, failed = flat("ways"), flat("acks"), flat("errors"), flat("failed")
        print(json.dumps({"people": n * WORKERS, "all connected in s": round(max(r["took"] for r in rs), 2), "could not connect": len(failed),
              "messages": sum(r["sent"] for r in rs), "lost": sum(r["sent"] - r["seen"] for r in rs), "chats out of order": sum(r["wrong"] for r in rs),
              "arrives ms (half/95%/worst)": [round(1000 * x) for x in (q(ways, .5), q(ways, .95), max(ways, default=0))],
              "confirmed ms (half/95%/worst)": [round(1000 * x) for x in (q(acks, .5), q(acks, .95), max(acks, default=0))],
              "relay cpu %": round(100 * busy), "cpu to connect s": round(c1 - c0, 1), "relay MB (empty/connected/after)": [round(x) for x in (m0, m1, m2)], "errors": len(errors)}), flush=True)
        for e in {x[:160] for x in errors + failed}:
            print("   ", e)
    finally:
        p.kill()


async def raw(node):
    """A signed-in line without a node behind it, so that nobody reads."""
    from swarm.net.identity import hello_bytes
    from swarm.net.ws import ws_connect
    ws = await ws_connect(node.relay_url)
    nonce, i = (await ws.recv_json())["nonce"], node.identity
    await ws.send_json({"type": "hello", "handle": i.handle, "ed25519_pub": i.ed25519_pub_b64, "x25519_pub": i.x25519_pub_b64, "x25519_sig": i.x25519_sig_b64,
                        "sig": i.sign_bytes(hello_bytes(nonce)), "visibility": node.visibility, "friends": node.friends.friend_addresses()})
    assert (await ws.recv_json())["type"] == "welcome"
    return ws


async def ping_ms(node, times=20):
    """How long the relay takes to answer somebody else."""
    worst = []
    for _ in range(times):
        t = time.perf_counter()
        await node.lookup_peer(node.identity.address)
        worst.append(1000 * (time.perf_counter() - t))
        await asyncio.sleep(0.05)
    return round(statistics.median(worst), 1), round(max(worst), 1)


async def trouble(port):
    p = relay_program(port)
    url, folder = f"ws://127.0.0.1:{port}", Path(tempfile.mkdtemp(prefix="swax-load-"))
    try:
        good, sender, stuck, friend = (make(folder, x, url) for x in ("good", "sender", "stuck", "friend"))
        befriend(sender, stuck)
        befriend(sender, friend)
        for x in (good, sender, friend):
            await x.connect()
        print("quiet relay answers in ms (half/worst):", await ping_ms(good), flush=True)

        big = {"type": "status", "req_id": "x", "junk": "a" * 1_900_000}
        ws = await raw(make(folder, "shouter", url))
        job = asyncio.create_task(ping_ms(good, 30))
        for _ in range(5):
            await ws.send_json(big)
        print("while somebody sends 5 messages of 1.9 MB:", await job, flush=True)
        ws.abort()

        line = await raw(stuck)
        line._writer.transport.pause_reading()
        m0 = meter(p)[2]
        t = time.perf_counter()
        oks = [(await sender._rpc({"type": "direct", "to": stuck.identity.address, "envelope": "a" * 1_900_000}, timeout=40))["ok"] for _ in range(8)]
        print(f"a friend stops reading: 8 big messages to them took {time.perf_counter() - t:.1f} s, taken: {sum(oks)}", flush=True)
        t = time.perf_counter()
        try:
            r = await sender.send_offline_note(friend.identity.address, "to the other friend")
        except Exception as exc:
            r = repr(exc)
        print(f"   then a message to ANOTHER friend took {time.perf_counter() - t:.1f} s: {r}", flush=True)
        print("   the others meanwhile:", await ping_ms(good), f"relay grew by {meter(p)[2] - m0:.0f} MB", flush=True)
        line.abort()

        lines = [asyncio.open_connection("127.0.0.1", port) for _ in range(1000)]
        opened = [x for x in await asyncio.gather(*lines, return_exceptions=True) if not isinstance(x, BaseException)]
        print(f"{len(opened)} callers who say nothing:", await ping_ms(good), flush=True)
        await asyncio.sleep(11)
        gone = sum(r.at_eof() for r, _ in opened)
        print(f"   shown out after 11 s: {gone}", flush=True)
        for _, w in opened:
            w.close()
    finally:
        p.kill()


async def crowdlist(port, n):
    p = relay_program(port)
    url, folder = f"ws://127.0.0.1:{port}", Path(tempfile.mkdtemp(prefix="swax-load-"))
    try:
        lines = []
        for i in range(0, n, 100):
            lines += await asyncio.gather(*[raw(make(folder, f"q{k}", url, "public")) for k in range(i, min(i + 100, n))])
        me = make(folder, "me", url)
        await me.connect()
        t = time.perf_counter()
        try:
            got = len(await me.list_peers())
        except Exception as exc:
            got = repr(exc)
        print(f"list of {n} public people: {got}, {1000 * (time.perf_counter() - t):.0f} ms, still connected: {me.connected}", flush=True)
    finally:
        p.kill()


if __name__ == "__main__":
    os.environ["SWAX_HOME"] = tempfile.mkdtemp(prefix="swax-load-home-")
    what, port = sys.argv[1], int(os.environ.get("PORT", "18970"))
    if what == "chat":
        for n in sys.argv[2:]:
            chat(int(n), port)
    elif what == "trouble":
        asyncio.run(trouble(port))
    else:
        asyncio.run(crowdlist(port, int(sys.argv[2])))
