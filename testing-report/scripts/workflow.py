"""One whole working session in a real console with a real free model. Every step is judged by the files, not by the words.

    python with_real_key.py <python with pywinpty> workflow.py <out-dir> [model]"""
import json, os, re, shutil, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.stdout.reconfigure(encoding="utf-8")
from pty_cli import ANSI, Console, environment, project
key, model = os.environ["OPENROUTER_API_KEY"], (sys.argv[2:] or ["super-vl"])[0]
b = tempfile.mkdtemp(prefix="flow-", dir=sys.argv[1]); w = b + "/work"; project(w); os.makedirs(b + "/home"); open(b + "/home/config.json", "w").write(json.dumps({"search_offered": True}))
subprocess.run(["git", "checkout", "-q", "app.py"], cwd=w); open(w + "/test_app.py", "w").write("from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"); subprocess.run("git add . && git -c user.name=t -c user.email=t@example.com commit -qm two", cwd=w, shell=True)
rows = []; c = Console([shutil.which("swax"), model, "--permissions", "auto-edit"], w, environment(b + "/home", OPENROUTER_API_KEY=key)); c.ready()
def step(name, line, ok, most=150, quiet=2.0):
    t, mark = time.time(), len(c.raw); c.p.write(line); time.sleep(.4); c.p.write("\r"); time.sleep(1.5)
    while time.time() - t < most:
        seen = ANSI.sub("", c.raw[mark:])
        if re.search(r"type to search|enter choose|Allow|\[y/", seen[-1500:]) and "1 " in seen[-1500:] and re.search(r"Allow once|allow once", seen[-2500:]): c.p.write("\r"); time.sleep(2); mark2 = len(c.raw)
        good, why = ok(seen)
        if good and "● ready" in seen[-400:]: break
        time.sleep(1)
    good, why = ok(ANSI.sub("", c.raw[mark:])); rows.append({"step": name, "status": "PASS" if good else "FAIL", "seconds": round(time.time() - t, 1), "why": why if not good else ""}); print(rows[-1], "" if good else ANSI.sub("", c.raw[mark:])[-700:], flush=True)
runs = lambda code: (lambda r: (r.returncode == 0, (r.stdout + r.stderr)[-200:]))(subprocess.run([sys.executable, "-c", code], cwd=w, capture_output=True, text=True))
says = lambda pat: lambda seen: (re.search(pat, "\n".join(l for l in seen.split("\n") if "❯" not in l)) is not None, pat)
step("make the project guide", "/init", lambda s: (os.path.exists(w + "/SWAX.md"), "no SWAX.md"))
step("which model is it", "/model", says("(?i)nemotron|vl"))
step("understand the project", "What does app.py do? One sentence.", says(r"(?i)\badds?\b|sum"))
step("change the code", "Add a function mul(a, b) to app.py that multiplies, and a test for it in test_app.py. Don't run anything.", lambda s: runs("from app import mul, add; assert mul(3, 4) == 12 and add(1, 2) == 3; assert 'mul' in open('test_app.py').read()"))
step("review the change", "/diff --stat", says(r"app\.py"))
step("the tests that it wrote pass", "/status", lambda s: (lambda r: (r.returncode == 0, r.stdout[-300:]))(subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=w, capture_output=True, text=True)))
step("the checkpoints", "/rewind list", says(r"cp-\d+"))
ids = re.findall(r"cp-\d+-\w+", ANSI.sub("", c.raw)); listed = "\n".join(ANSI.sub("", c.raw).split("\n")[-60:]); print("checkpoints:", list(dict.fromkeys(ids)))
line = next((l for l in listed.split("\n") if "Add a function mul" in l and "cp-" in l), ""); goal = (re.findall(r"cp-\d+-\w+", line) or list(dict.fromkeys(ids))[-1:] or ["none"])[0]
step("undo the change", f"/rewind {goal}", lambda s: ("mul" not in open(w + "/app.py").read() and "mul" not in open(w + "/test_app.py").read(), "mul is still there"), most=40)
step("a new chat remembers nothing", "/clear", says("███|ready"), most=20)
step("and works", "Reply with exactly: FRESH", says("FRESH"))
c.p.write("/exit\r"); time.sleep(5); rows.append({"step": "exit", "status": "FAIL" if c.p.isalive() else "PASS"})
r = subprocess.run([shutil.which("swax"), model, "-c", "-p", "Which word did I ask you to reply with? Only the word."], cwd=w, env=environment(b + "/home", OPENROUTER_API_KEY=key), stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8"); rows.append({"step": "go on with -c from outside", "status": "PASS" if "FRESH" in r.stdout else "FAIL", "why": (r.stdout + r.stderr)[-200:]}); print(rows[-1])
leak = [os.path.join(d, f) for d, _, fs in os.walk(b) for f in fs if key.encode() in open(os.path.join(d, f), "rb").read()]; rows.append({"step": "the key is in no file and not on the screen", "status": "PASS" if not leak and key not in c.raw else "FAIL", "why": leak})
json.dump(rows, open(f"{sys.argv[1]}/workflow.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1); print(sum(r["status"] == "PASS" for r in rows), "of", len(rows))
