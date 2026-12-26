"""Load on one swax process, with its own offline model: many agents at once, long chats, start and stop, and what is left behind.

    python stress.py <out.json>        uses this project's Python"""
import asyncio, gc, json, os, sys, tempfile, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")); sys.stdout.reconfigure(encoding="utf-8")
h = tempfile.mkdtemp(prefix="stress-"); os.environ.update(SWAX_HOME=h, SWAX_USER_HOME=h, INCLUDE_HOME_SKILLS="0")
import ctypes, ctypes.wintypes as wt
class PMC(ctypes.Structure): _fields_ = [("cb", wt.DWORD), ("faults", wt.DWORD)] + [(n, ctypes.c_size_t) for n in ("peak", "rss", "a", "b", "c", "d", "page", "ppage")]
def usage():
    k = ctypes.windll.kernel32; k.GetCurrentProcess.restype = wt.HANDLE; p = PMC(); p.cb = ctypes.sizeof(p); ctypes.windll.psapi.GetProcessMemoryInfo(wt.HANDLE(k.GetCurrentProcess()), ctypes.byref(p), p.cb); n = wt.DWORD(); k.GetProcessHandleCount(wt.HANDLE(k.GetCurrentProcess()), ctypes.byref(n)); return round(p.rss / 1e6, 1), n.value
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from swarm.harness import Harness
from swarm.security import masking
from swarm.security.permissions import PermissionPolicy
from swarm.workspace import Workspace
rows = []
def put(name, ok, **m): rows.append({"case": name, "status": "PASS" if ok else "FAIL", **m}); print(rows[-1], flush=True)
async def model(messages, info):                    # reads a file, then writes one, then answers in 40 pieces
    did = [p.tool_name for p in messages[-1].parts if p.part_kind == "tool-return"]
    if not did: yield {0: DeltaToolCall("read_file", '{"file_path": "a.txt"}', tool_call_id=f"r{time.time_ns()}")}; return
    if did[-1] == "read_file": yield {0: DeltaToolCall("write_file", json.dumps({"file_path": "b.txt", "content": "x" * 500}), tool_call_id=f"w{time.time_ns()}")}; return
    for _ in range(40): yield "word "; await asyncio.sleep(0)
def make(): d = tempfile.mkdtemp(dir=h); open(d + "/a.txt", "w").write("hello " * 200); return Harness(FunctionModel(stream_function=model), workspace=Workspace(d), stand_ins=False, permissions=PermissionPolicy(mode="yolo", root=None))
async def main():
    x = make(); await x.turn("warm up")
    for n in (1, 2, 5, 10, 20, 40):
        hs = [make() for _ in range(n)]; t, c = time.time(), time.process_time(); out = await asyncio.gather(*(x.turn(f"job {i}") for i, x in enumerate(hs)), return_exceptions=True)
        s = time.time() - t; ok = all(isinstance(o, str) and o.startswith("word") for o in out) and all(os.path.getsize(x.workspace.root / "b.txt") == 500 for x in hs)
        put(f"{n} agents at once, each 3 model calls and 2 tools", ok, seconds=round(s, 2), turns_per_second=round(n / s, 1), cpu_seconds=round(time.process_time() - c, 2), rss_mb=usage()[0], handles=usage()[1])
    x = make(); times = []; gc.collect(); before = usage()
    for i in range(150): t = time.time(); out = await x.turn(f"message {i} " + "blah " * 60); times.append(time.time() - t)
    gc.collect(); after = usage(); put("150 turns in one chat", out.startswith("word") and sum(times[-20:]) < 6 * sum(times[5:25]), first_ms=round(1000 * sum(times[5:25]) / 20), last_ms=round(1000 * sum(times[-20:]) / 20), messages=len(x.history), context=x.ce.tokens(x.history), rss_mb=[before[0], after[0]], handles=[before[1], after[1]])
    marks = []
    for r in range(4):
        for _ in range(25): await make().turn("x")
        gc.collect(); marks.append((*usage(), threading.active_count()))
    put("100 agents made and dropped", marks[-1][0] - marks[1][0] < 25 and marks[-1][1] - marks[1][1] < 60, rss_handles_threads=marks)
    async def slow(messages, info):
        for i in range(10000): yield "tick "; await asyncio.sleep(0.005)
    stopped = 0; t = time.time(); y = make(); y.model = FunctionModel(stream_function=slow)
    for i in range(25): asyncio.get_running_loop().call_later(0.05 + i % 5 * .03, y.stop); await y.turn("go"); stopped += y.last_cancelled
    y.model = FunctionModel(stream_function=model); out = await y.turn("and now"); put("stopped 25 times quickly, then goes on", stopped == 25 and (out or "").startswith("word"), stopped=stopped, seconds=round(time.time() - t, 1))
    big = make(); open(big.workspace.root / "a.txt", "w").write(("line of text %d\n" * 1) % 1 * 400000); t = time.time(); out = await big.turn("read it"); put("reads a 6 MB file without flooding the context", big.ce.tokens(big.history) < 40000, seconds=round(time.time() - t, 2), context=big.ce.tokens(big.history))
    masking.configure(True); m = make(); t = time.time(); out = await m.turn("my name is karim haddad, phone 70 123 456. " + "The report is long. " * 5000); put("a 100 KB message with masking on", out.startswith("word"), seconds=round(time.time() - t, 2)); masking.configure(False)
asyncio.run(main()); json.dump(rows, open(sys.argv[1], "w"), indent=1); print(sum(r["status"] == "PASS" for r in rows), "of", len(rows))
