"""Providers against their real servers.   python providers.py wrong-keys <out.json> | lifecycle <out.json>

wrong-keys: a made-up key for each provider. Proves the address, the refusal and the message; it does not prove that a right key works.
lifecycle: OpenRouter with the user's own key, saved in a swax home of its own (its own place in the key store) and removed again."""
import concurrent.futures as cf, json, os, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")); sys.stdout.reconfigure(encoding="utf-8")
from swarm import auth
rows, out = [], sys.argv[2]
def put(name, ok, **m): rows.append({"case": name, "status": ok if isinstance(ok, str) else "PASS" if ok else "FAIL", **m}); print(rows[-1]["status"], name, {k: str(v)[:260] for k, v in m.items()}, flush=True)
def swax(home, *a, **env):
    e = {**{k: v for k, v in os.environ.items() if "API_KEY" not in k and "BASE_URL" not in k and not k.startswith("SWAX")}, "SWAX_HOME": home, "SWAX_USER_HOME": home, "INCLUDE_HOME_SKILLS": "0", "PYTHONUTF8": "1", **env}
    t = time.time(); r = subprocess.run(["swax", *a], cwd=tempfile.mkdtemp(), env=e, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=100); return r, round(time.time() - t, 1)
if sys.argv[1] == "wrong-keys":
    MODEL = {"openai": "gpt-4.1-mini", "anthropic": "claude-haiku-4-5", "google": "gemini-2.5-flash", "groq": "llama-3.3-70b-versatile", "mistral": "mistral-small-latest", "deepseek": "deepseek-chat", "zai": "glm-4.6", "nvidia": "nvidia/nemotron-3.5-super-vl-120b-a12b", "cerebras": "llama3.1-8b", "together": "meta-llama/Llama-3.3-70B-Instruct-Turbo", "fireworks": "accounts/fireworks/models/llama-v3p3-70b-instruct", "siliconflow": "Qwen/Qwen3-8B", "opencode": "gpt-5-nano", "opencode-go": "kimi-k2", "openrouter": "nvidia/nemotron-3.5-super-vl:free"}
    from swarm import catalog
    for p in ("opencode", "opencode-go"):           # their lists are public: take one that exists today
        found, why = catalog.provider_models(p, refresh=True); MODEL[p] = found[0].id if found else MODEL[p]; print(p, len(found), why, MODEL[p])
    def one(p):
        key = "sk-made-up-0123456789abcdef"; r, s = swax(tempfile.mkdtemp(), f"{p.id}:{MODEL[p.id]}", "-p", "hi", "--json", **{p.env_var: key})
        try: j = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError): j = {}
        said = (j.get("problem") or "") + r.stderr
        return p.id, r.returncode == 1 and any(x in said for x in ("401", "403", "400", "Authentication", "authentication", "key")) and key not in r.stdout + r.stderr and "Traceback" not in said, {"seconds": s, "said": " ".join(said.split())[:260]}
    todo = [p for p in auth.PROVIDERS if p.id in MODEL and p.env_var]
    with cf.ThreadPoolExecutor(5) as pool:
        for name, ok, m in pool.map(one, todo): put(name, ok, **m)
    for p in auth.PROVIDERS:
        if p.id not in MODEL or not p.env_var: r, s = swax(tempfile.mkdtemp(), f"{p.id}:some-model", "-p", "hi"); put(p.id + " (no server here)", r.returncode == 1 and bool(r.stderr.strip()) and "Traceback" not in r.stderr, seconds=s, said=" ".join(r.stderr.split())[:260])
else:
    key = auth.key_for("openrouter", "OPENROUTER_API_KEY", "API_KEY"); home = tempfile.mkdtemp(prefix="life-"); m = "nvidia/nemotron-3.5-super-vl:free"; other = "nvidia/nemotron-3.5-lightning:free"
    def inside(code, **env):
        e = {**{k: v for k, v in os.environ.items() if "API_KEY" not in k and not k.startswith("SWAX")}, "SWAX_HOME": home, "SWAX_USER_HOME": home, "PYTHONUTF8": "1", **env}
        return subprocess.run([sys.executable, "-c", "import os, sys; sys.path.insert(0, sys.argv[1]); from swarm import adapters, auth, catalog\n" + code, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")], cwd=home, env=e, capture_output=True, text=True, timeout=90)
    r, s = swax(home, m, "-p", "hi"); put("before connecting it says that a key is missing", r.returncode == 1 and "no API key" in r.stderr, said=r.stderr.strip())
    try:
        r = inside("adapters.connect('openrouter', api_key=os.environ.pop('K')); print(adapters.status('openrouter').state)", K=key); put("connect", r.returncode == 0, said=r.stdout.strip() + r.stderr[-200:])
        files = " ".join(open(os.path.join(d, f), encoding="utf-8", errors="replace").read() for d, _, fs in os.walk(home) for f in fs); put("the key is in no file", key not in files)
        r, s = swax(home, m, "-p", "Reply with exactly: ONE", "--json"); j = json.loads(r.stdout or "{}"); put("a new process uses the saved key", "ONE" in j.get("answer", "") and j.get("model") == m, seconds=s, answer=j.get("answer"), model=j.get("model"), said=r.stderr[-300:])
        r, s = swax(home, other, "-p", "Reply with exactly: TWO", "--json"); j = json.loads(r.stdout or "{}"); put("another model answers when another is chosen", j.get("model") == other and "TWO" in j.get("answer", ""), seconds=s, answer=j.get("answer"), model=j.get("model"))
        r = inside("auth.save_default_model('" + "openrouter:" + other + "')"); r, s = swax(home, "-p", "Reply with exactly: THREE", "--json"); j = json.loads(r.stdout or "{}"); put("the chosen default is still there after a restart", j.get("model") == other, model=j.get("model"), answer=j.get("answer"))
        r = inside("ms, why = catalog.provider_models('openrouter', refresh=True); print(len(ms), why)"); put("lists its models", r.stdout.split()[0].isdigit() and int(r.stdout.split()[0]) > 100, said=r.stdout.strip())
    finally: r = inside("print(adapters.disconnect('openrouter'))"); put("disconnect", "True" in r.stdout, said=r.stdout + r.stderr[-200:])
    r, s = swax(home, m, "-p", "hi"); put("after disconnecting it can't be used", r.returncode == 1 and "no API key" in r.stderr, said=r.stderr.strip())
json.dump(rows, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1); print(sum(r["status"] == "PASS" for r in rows), "of", len(rows))
