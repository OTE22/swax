"""Several agents at once against one real free model, up to the provider's limit of 20 requests a minute.   python real_parallel.py <model> <out.json>"""
import asyncio, json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")); sys.stdout.reconfigure(encoding="utf-8")
from swarm.harness import Harness
from swarm.workspace import Workspace
async def one(i):
    seen = {"first": None, "waits": 0, "error": ""}; t = time.time()
    def hear(k, d):
        if k in ("text_delta", "thinking_delta") and seen["first"] is None: seen["first"] = round(time.time() - t, 2)
        elif k == "model_wait": seen["waits"] += 1
        elif k == "error": seen["error"] = str(d["exc"])[:120]
    h = Harness(sys.argv[1], workspace=Workspace(tempfile.mkdtemp()), stand_ins=False, listener=hear)
    try: a = await asyncio.wait_for(h.turn(f"Reply with exactly this and nothing else: N{i * 7}"), 85)
    except asyncio.TimeoutError: a, seen["error"] = None, "no answer in 85 s"
    return {**seen, "right": f"N{i * 7}" in (a or ""), "seconds": round(time.time() - t, 1)}
async def main():
    rows = []
    for n in (1, 2, 5, 8):
        got = await asyncio.gather(*(one(i + 1) for i in range(n))); first = sorted(g["first"] for g in got if g["first"])
        rows.append({"at_once": n, "right": sum(g["right"] for g in got), "slowest": max(g["seconds"] for g in got), "first_token_median": first[len(first) // 2] if first else None, "waits": sum(g["waits"] for g in got), "errors": [g["error"] for g in got if g["error"]]}); print(rows[-1], flush=True)
    json.dump(rows, open(sys.argv[2], "w"), indent=1)
asyncio.run(main())
