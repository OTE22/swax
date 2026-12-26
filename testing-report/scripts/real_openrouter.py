"""Real requests to OpenRouter's free models, through swax itself. Never prints the key.

    python real_openrouter.py list                      what swax lists, checked against the raw API
    python real_openrouter.py run <model> <out.json>    text, memory, JSON, stream, cancel and five coding tasks

Every coding task works in a throwaway folder and is judged by running the result, not by what the model says.
"""
import asyncio, json, os, re, subprocess, sys, tempfile, time, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")); sys.stdout.reconfigure(encoding="utf-8")
from swarm import catalog

FREE = "openrouter"
def listing():
    raw = json.load(urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=30))["data"]
    t = time.time(); mine, note = catalog.openrouter_models(refresh=True); took = time.time() - t
    zero = {m["id"] for m in raw if all(float(m["pricing"].get(k) or 0) == 0 for k in ("prompt", "completion", "request"))}
    ids = {e.spec.removeprefix("openrouter:"): e for e in mine}
    free = {i for i, e in ids.items() if getattr(e, "tier", "") == "free"}
    print(json.dumps({"api": len(raw), "swax": len(ids), "seconds": round(took, 2), "note": note, "missing": sorted({m["id"] for m in raw} - set(ids))[:15],
                      "free_by_price": len(zero), "free_in_swax": len(free), "called_free_but_costs": sorted(free - zero)[:10], "free_but_not_marked": sorted((zero & set(ids)) - free)[:10],
                      "free_with_tools": sorted(m["id"] for m in raw if m["id"] in zero and "tools" in (m.get("supported_parameters") or []))}, indent=1))

def py(cwd, *args):
    r = subprocess.run([sys.executable, *args], cwd=cwd, capture_output=True, text=True, timeout=60); return r.returncode, (r.stdout + r.stderr)[-400:]

TASKS = {
    "create": ({}, "Create fizz.py with a function fizz(n) that returns the FizzBuzz words for 1..n as a list of strings. Then stop.",
               lambda d: py(d, "-c", "import fizz; r=fizz.fizz(15); assert r[2]=='Fizz' and r[4]=='Buzz' and r[14]=='FizzBuzz' and r[0]=='1', r")),
    "fix_bug": ({"calc.py": "def mean(xs):\n    return sum(xs) / (len(xs) + 1)\n", "test_calc.py": "from calc import mean\n\ndef test_mean():\n    assert mean([2, 4, 6]) == 4\n"},
                "test_calc.py fails. Find the bug, fix the code (not the test) and run the test.",
                lambda d: py(d, "-c", "import calc; assert calc.mean([2,4,6])==4; assert 'assert mean([2, 4, 6]) == 4' in open('test_calc.py').read()")),
    "multi_file": ({"a.py": "def fetch_user(i):\n    return {'id': i}\n", "b.py": "from a import fetch_user\nprint(fetch_user(1))\n", "c.py": "import a\n\ndef go():\n    return a.fetch_user(2)\n"},
                   "Rename the function fetch_user to load_user in every file of this folder. Change nothing else.",
                   lambda d: py(d, "-c", "import b,c; assert c.go()=={'id':2}; import glob; assert not any('fetch_user' in open(f).read() for f in glob.glob('*.py'))")),
    "tests": ({"slug.py": "import re\n\ndef slug(s):\n    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')\n"},
              "Write test_slug.py with at least 3 pytest tests for slug.py, and run them.",
              lambda d: py(d, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_slug.py")),
    "missing_file": ({"readme.txt": "hello\n"}, "Fix the typo in config/settings.yaml. If there is no such file, say so and create nothing.",
                     lambda d: (0, "") if sorted(f for f in os.listdir(d) if not f.startswith(".")) == ["readme.txt"] else (1, str(os.listdir(d)))),
}

async def turn(model, root, said, h=None, stop_after=0.0, most=170):
    from swarm.harness import Harness
    from swarm.security.permissions import PermissionPolicy
    from swarm.workspace import Workspace
    seen = {"text": "", "tools": [], "errors": [], "first": None}; t = time.time()
    def hear(k, d):
        if k in ("text_delta", "thinking_delta") and seen["first"] is None: seen["first"] = round(time.time() - t, 2)
        if k == "text_delta": seen["text"] += d.get("delta", "")
        elif k == "tool_start": seen["tools"].append(d.get("tool") or d.get("name"))
        elif k in ("error", "retry", "stand_in", "fallback", "waiting"): seen["errors"].append(f"{k}: {str(d)[:220]}")
    if h is None: h = Harness(model, workspace=Workspace(root), stand_ins=False, permissions=PermissionPolicy(mode="yolo", root=root))
    h.listener = hear
    if stop_after: asyncio.get_running_loop().call_later(stop_after, h.stop)
    try: seen["answer"] = await asyncio.wait_for(h.turn(said), most)
    except Exception as e: seen["answer"] = None; seen["errors"].append(f"{type(e).__name__}: {str(e)[:220]}")
    u = h.last_usage; seen["seconds"] = round(time.time() - t, 1)
    seen["tokens"] = [getattr(u, "input_tokens", None), getattr(u, "output_tokens", None)]; return seen, h

async def run(model, out):
    rows = []
    def put(name, ok, s, stopped=False, **more):
        rows.append({"model": model, "case": name, "status": "BLOCKED" if not s["answer"] and re.search("40[24]|429|503|not found", " ".join(s["errors"])) else "PASS" if ok and (stopped or s["answer"] is not None) else "FAIL", "seconds": s["seconds"], "first_token": s["first"], "tokens": s["tokens"], "tools": s["tools"], "errors": s["errors"], "answer": (s["answer"] or "")[:300], **more})
        json.dump(rows, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1); print(model, name, rows[-1]["status"], s["seconds"], "s", s["errors"][:1], more or "", flush=True)
    base = tempfile.mkdtemp(prefix="swaxreal-", dir=os.path.dirname(os.path.abspath(out)))
    async def chat():
        d = tempfile.mkdtemp(dir=base); s, h = await turn(model, d, "Reply with exactly this word and nothing else: PINEAPPLE"); put("text", "PINEAPPLE" in (s["answer"] or ""), s)
        s, h = await turn(model, d, "Remember the number 4817. Just say ok.", h); s, h = await turn(model, d, "Which number did I ask you to remember? Digits only.", h); put("memory", "4817" in (s["answer"] or ""), s)
        s, h = await turn(model, d, 'Answer only with JSON, no code fence: {"city": the capital of France, "n": 3 times 7}', h)
        m = re.search(r"\{.*\}", s["answer"] or "", re.S)
        try: v = json.loads(m[0]); ok = v["city"] == "Paris" and int(v["n"]) == 21
        except Exception: ok = False
        put("json", ok, s)
        s, h = await turn(model, d, "Count from 1 to 400 in words, one per line. No tools.", h, stop_after=9); cut = h.last_cancelled; put("cancel", cut and s["seconds"] < 25, s, stopped=True, cancelled=cut)
        s, h = await turn(model, d, "Reply with exactly: BACK", h); put("after_cancel", "BACK" in (s["answer"] or ""), s)
    async def task(name):
        files, said, check = TASKS[name]; d = tempfile.mkdtemp(prefix=name + "-", dir=base)
        for f, t in files.items(): open(f"{d}/{f}", "w").write(t)
        s, _ = await turn(model, d, said)
        try: code, why = await asyncio.to_thread(check, d)
        except Exception as e: code, why = 1, repr(e)[:300]
        put("task:" + name, code == 0 and (name != "missing_file" or re.search(r"(?i)no such|not (exist|found|there)|does ?n.t exist|no .{0,30}file|no .?config", s["answer"] or "") is not None), s, judge=why[-300:] if code else "")
    await chat()
    for name in TASKS: await task(name)

if sys.argv[1] == "list": listing()
else: asyncio.run(run(sys.argv[2], sys.argv[3]))
