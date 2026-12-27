import asyncio
import sys
import time

sys.path.insert(0, ".")
from cache import ResultCache
from executor import run_dag
from graph import CycleError, Node, topo_order


async def main():
    # 1. Diamond DAG: shared root A must appear ONCE in topo_order and execute ONCE
    diamond = {
        "A": Node("A"),
        "B": Node("B", deps=["A"]),
        "C": Node("C", deps=["A"]),
        "D": Node("D", deps=["B", "C"]),
    }
    order = topo_order(diamond)
    print("PASS" if len(order) == 4 and set(order) == {"A", "B", "C", "D"} and order[0] == "A" and order[-1] == "D" else "FAIL", f"diamond topo_order valid ({order})")

    # 2. Cycle detection (3-node cycle & self-loop) raises CycleError
    cyclic = {"X": Node("X", deps=["Z"]), "Y": Node("Y", deps=["X"]), "Z": Node("Z", deps=["Y"])}
    try:
        topo_order(cyclic)
        print("FAIL", "3-node cycle must raise CycleError")
    except CycleError:
        print("PASS", "3-node cycle raises CycleError")
    except Exception as exc:
        print("FAIL", f"3-node cycle raised {type(exc).__name__} instead of CycleError")

    try:
        topo_order({"S": Node("S", deps=["S"])})
        print("FAIL", "self-loop must raise CycleError")
    except CycleError:
        print("PASS", "self-loop raises CycleError")
    except Exception as exc:
        print("FAIL", f"self-loop raised {type(exc).__name__}")

    # 3. Missing dependency raises ValueError
    try:
        topo_order({"A": Node("A", deps=["MISSING"])})
        print("FAIL", "missing dep must raise ValueError")
    except ValueError:
        print("PASS", "missing dep raises ValueError")
    except Exception as exc:
        print("FAIL", f"missing dep raised {type(exc).__name__}")

    # 4. Canonical cache key independent of dict insertion order
    c = ResultCache()
    k1 = c.make_key("N", {"b": [1, 2], "a": {"y": 2, "x": 1}})
    k2 = c.make_key("N", {"a": {"x": 1, "y": 2}, "b": [1, 2]})
    print("PASS" if k1 == k2 and len(k1) > 20 else "FAIL", f"canonical cache key order-independent ({k1} == {k2})")

    # 5. Diamond execution runs A once, B & C concurrently (up to max_workers), caches on second run
    calls = {"A": 0, "B": 0, "C": 0, "D": 0}
    active = 0
    max_active = 0

    async def h_a(inp):
        calls["A"] += 1
        await asyncio.sleep(0.02)
        return 10

    async def h_bc(name):
        async def _fn(inp):
            nonlocal active, max_active
            calls[name] += 1
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.06)
                return inp["A"] + (1 if name == "B" else 2)
            finally:
                active -= 1
        return _fn

    async def h_d(inp):
        calls["D"] += 1
        return inp["B"] + inp["C"]

    handlers = {"A": h_a, "B": await h_bc("B"), "C": await h_bc("C"), "D": h_d}
    res = await run_dag(diamond, handlers, max_workers=2, cache=c)
    print("PASS" if calls["A"] == 1 and res["D"]["value"] == 23 else "FAIL", f"diamond ran A once and D==23 (calls={calls}, D={res.get('D')})")
    print("PASS" if max_active == 2 else "FAIL", f"independent branches B&C ran concurrently (max_active={max_active})")

    # Re-run with same cache -> zero additional handler invocations!
    prev_total = sum(calls.values())
    res_cached = await run_dag(diamond, handlers, max_workers=2, cache=c)
    print("PASS" if sum(calls.values()) == prev_total and res_cached["D"]["value"] == 23 else "FAIL", f"cache prevented recomputation ({sum(calls.values())} vs {prev_total})")

    # 6. Failure propagation skips downstream dependents while unrelated branch succeeds; retries work; timeout fails cleanly
    flaky_tries = 0
    downstream_ran = False
    nodes2 = {
        "bad": Node("bad"),
        "down": Node("down", deps=["bad"]),
        "flaky": Node("flaky", retries=2),
        "hang": Node("hang", timeout=0.08),
    }

    async def f_bad(inp):
        raise RuntimeError("boom")

    async def f_down(inp):
        nonlocal downstream_ran
        downstream_ran = True
        return "should not run"

    async def f_flaky(inp):
        nonlocal flaky_tries
        flaky_tries += 1
        if flaky_tries < 3:
            raise ValueError("try again")
        return "recovered"

    async def f_hang(inp):
        await asyncio.sleep(3.0)
        return "never"

    t0 = time.perf_counter()
    res2 = await run_dag(nodes2, {"bad": f_bad, "down": f_down, "flaky": f_flaky, "hang": f_hang}, max_workers=3)
    dt = time.perf_counter() - t0
    print("PASS" if res2["bad"]["status"] == "failed" else "FAIL", f"bad failed ({res2['bad']})")
    print("PASS" if res2["down"]["status"] == "skipped" and not downstream_ran else "FAIL", f"downstream skipped without running ({res2['down']}, ran={downstream_ran})")
    print("PASS" if res2["flaky"]["status"] == "ok" and res2["flaky"]["value"] == "recovered" and flaky_tries == 3 else "FAIL", f"flaky succeeded on retry ({res2['flaky']}, tries={flaky_tries})")
    print("PASS" if res2["hang"]["status"] == "failed" and dt < 0.8 else "FAIL", f"hung node timed out cleanly ({res2['hang']}, dt={dt:.2f}s)")


asyncio.run(main())
