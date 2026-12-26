"""Makes test-results.json and the result tables from the recorded results. Nothing here decides a PASS: it copies what the scripts measured.

    python build_report.py <folder with the results>        see SOURCES for the names"""
import datetime, glob, json, os, re, sys
S, OUT = sys.argv[1], os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.stdout.reconfigure(encoding="utf-8")
def load(name):
    try: return json.load(open(f"{S}/{name}", encoding="utf-8"))
    except OSError: print("no", name); return []
clean = lambda t: re.sub(r"(?i)C:[\\/]+Users[\\/]+\w+", "C:/Users/<user>", re.sub(r"sk-[\w-]{8,}", "sk-<redacted>", " ".join(str(t).split())))[:400]
rows = []
def add(area, feature, status, how, seconds=None, actual="", model="", bug=""):
    rows.append({"id": f"{area[:3].upper()}-{sum(r['component'] == area for r in rows) + 1:03}", "component": area, "test": feature, "status": status, "procedure": how, "seconds": seconds, "actual": clean(actual), "model": model, "bug": bug})
for g in ("chat", "long", "net", "box"):
    for r in load(f"expect-{g}.json"): add("CLI", r["cmd"][:60], r["status"], f"pty_expect.py {g}: the screen shows /{r.get('want', 'starts or ends')}/", r.get("seconds"), r.get("seen", ""))
for line in open(f"{S}/trust.log", encoding="utf-8") if os.path.exists(f"{S}/trust.log") else []:
    if "|" in line: a = [x.strip() for x in line.split("|")]; add("CLI", "folder question: " + a[1], a[0], "pty_trust.py", None, " ".join(a[2:]), bug="B-006")
for r in load("workflow.json"): add("Workflow", r["step"], r["status"], "workflow.py in a real console, judged by the files", r.get("seconds"), r.get("why", ""), "nvidia/nemotron-3.5-super-vl:free")
for f in sorted(glob.glob(f"{S}/real_*.json")):
    for r in json.load(open(f, encoding="utf-8")): add("Real models", r["case"], r["status"], "real_openrouter.py", r["seconds"], f"first token {r['first_token']} s, tokens {r['tokens']}, tools {len(r['tools'])}. " + " ".join(r["errors"])[:200], r["model"])
for r in load("par.json"): add("Real models", f"{r['at_once']} requests at once", "PASS" if r["right"] == r["at_once"] else "FAIL", "real_parallel.py", r["slowest"], f"right {r['right']}, median first token {r['first_token_median']} s, waits {r['waits']}", "nvidia/nemotron-3.5-super-vl:free")
for r in load("life.json"): add("Providers", "OpenRouter: " + r["case"], r["status"], "providers.py lifecycle", r.get("seconds"), r.get("said") or r.get("answer") or "")
for r in load("wrong.json"): add("Providers", r["case"] + (": a made-up key is refused and said" if "no server" not in r["case"] else ": says so"), r["status"], "providers.py wrong-keys", r.get("seconds"), r.get("said", ""))
for p in ("openai", "anthropic", "google", "groq", "mistral", "deepseek", "zai", "opencode", "opencode-go", "nvidia", "cerebras", "together", "fireworks", "siliconflow"): add("Providers", p + ": a real answer", "BLOCKED", "needs an API key of this provider", actual="No key on this computer. NOT VERIFIED")
for p in ("ollama", "lmstudio", "vllm", "compat (llama.cpp and others)"): add("Providers", p + ": a real answer", "BLOCKED", "needs a running local server", actual="No server on this computer. NOT VERIFIED")
for r in load("chaos.json"): add("Failures", r["case"], r["status"], "chaos.py", r.get("seconds"), f"exit {r.get('exit')}, {r['requests']} requests, " + str(r.get("result", {}).get("problem", "")))
for r in load("rec.json"): add("Failures", r["case"], r["status"], "recovery.py", None, r.get("said") or r.get("told") or "")
for r in load("stress1.json"): add("Stress", r["case"], r["status"], "stress.py", r.get("seconds"), {k: v for k, v in r.items() if k not in ("case", "status", "seconds")})
for name, bug in (("hostile_repo", "B-006, B-007"), ("permission_attacks", "B-008 to B-012")):
    for line in open(f"{S}/{name}.txt", encoding="utf-8"):
        a = [x.strip() for x in line.split("|")]
        if name == "hostile_repo" and len(a) > 1: add("Security", a[1], "PASS" if a[0] in ("safe", "works") else "FAIL", name + ".py", bug=bug)
        elif line.startswith("wrong:"): n = [int(x) for x in re.findall(r"\d+", line)]; add("Security", f"{n[1]} tool calls that try to slip past the permission rules", "PASS" if n[0] == 0 else "FAIL", name + ".py", actual=line, bug=bug)
for r in load("vscode.json"): add("VS Code", r["test"], r["status"], r["how"], actual=r.get("actual", ""), bug=r.get("bug", ""))
for r in load("other.json"): add(r["area"], r["test"], r["status"], r["how"], actual=r.get("actual", ""), bug=r.get("bug", ""))
count = {}
for r in rows: count.setdefault(r["component"], {}).setdefault(r["status"], 0); count[r["component"]][r["status"]] += 1
json.dump({"made": datetime.datetime.now().isoformat(timespec="minutes"), "environment": {"system": "Windows 11", "swax": "0.3.0", "extension": "0.1.12"}, "counts": count, "results": rows}, open(OUT + "/test-results.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
def table(*areas): return "| ID | Test | Status | Seconds | Seen |\n|---|---|---|---|---|\n" + "\n".join(f"| {r['id']} | {(r['model'].split('/')[-1] + ': ' if r['model'] else '') + r['test'].replace('|', chr(92) + '|')} | {r['status']} | {r['seconds'] if r['seconds'] is not None else ''} | {r['actual'][:150].replace('|', chr(92) + '|')} |" for r in rows if r["component"] in areas) + "\n"
for name, areas in {"CLI_TEST_RESULTS": ("CLI", "Command line"), "PROVIDER_TEST_RESULTS": ("Providers",), "REAL_MODEL_TEST_RESULTS": ("Real models", "Workflow"), "VSCODE_TEST_RESULTS": ("VS Code",), "STRESS_TEST_RESULTS": ("Stress",), "AGENTIC_ENGINE_TEST_RESULTS": ("Workflow", "Failures"), "SECURITY_AUDIT": ("Security",)}.items():
    p = f"{OUT}/{name}.md"; s = open(p, encoding="utf-8").read(); s = s[:s.index("<!-- table -->")] + "<!-- table -->\n\n" + table(*areas); open(p, "w", encoding="utf-8", newline="\n").write(s)
print(json.dumps(count, indent=1))
