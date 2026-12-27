import asyncio
import sys
import time

sys.path.insert(0, ".")
import pool


async def main():
    # 1. Empty list
    empty = await pool.run_all([], concurrency=2, timeout=0.2)
    print("PASS" if empty == [] else "FAIL", f"empty input returns [] (got {empty!r})")

    # 2. Invalid concurrency raises ValueError
    try:
        await pool.run_all([], concurrency=0, timeout=0.2)
        print("FAIL", "concurrency=0 should raise ValueError")
    except ValueError:
        print("PASS", "concurrency=0 raises ValueError")
    except Exception as exc:
        print("FAIL", f"concurrency=0 raised {type(exc).__name__}")

    # 3. Concurrency cap + input order preserved even with reversed completion times
    active = 0
    max_active = 0

    def make_job(idx: int, delay: float):
        async def _job():
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(delay)
                return f"job-{idx}"
            finally:
                active -= 1
        return _job

    jobs = [make_job(0, 0.08), make_job(1, 0.02), make_job(2, 0.06), make_job(3, 0.01), make_job(4, 0.03)]
    res = await pool.run_all(jobs, concurrency=2, timeout=0.5)
    vals = [r.get("value") for r in res]
    print("PASS" if max_active <= 2 else "FAIL", f"max_active <= 2 (got {max_active})")
    print("PASS" if vals == [f"job-{i}" for i in range(5)] and all(r.get("ok") for r in res) else "FAIL", f"input order preserved (got {res})")

    # 4. Per-job timeout enforced cleanly without hanging
    async def slow_hang():
        await asyncio.sleep(5.0)
        return "never"

    async def fast_ok():
        await asyncio.sleep(0.01)
        return "fast"

    async def fails_fast():
        raise KeyError("missing")

    t0 = time.perf_counter()
    res2 = await pool.run_all([slow_hang, fast_ok, fails_fast], concurrency=2, timeout=0.12)
    dt = time.perf_counter() - t0
    print("PASS" if dt < 0.6 else "FAIL", f"timed out promptly (<0.6s, got {dt:.2f}s)")
    print("PASS" if res2[0].get("ok") is False and res2[0].get("error") == "timeout" else "FAIL", f"hung job reported timeout (got {res2[0]})")
    print("PASS" if res2[1] == {"ok": True, "value": "fast"} else "FAIL", f"fast job succeeded alongside timeout (got {res2[1]})")
    print("PASS" if res2[2].get("ok") is False and "KeyError" in str(res2[2].get("error")) else "FAIL", f"failing job captured error (got {res2[2]})")


asyncio.run(main())
