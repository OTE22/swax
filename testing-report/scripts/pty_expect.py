"""The real `swax.exe` in a real console: every command must show the text that it should. PASS only when the text came.

    python pty_expect.py <group> <out-dir>
"""
import json, os, re, shutil, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.stdout.reconfigure(encoding="utf-8")
from pty_cli import ANSI, Console, environment, project
L = "x" * 5000
GROUPS = {
    "chat": [("/export", "Nothing in conversation"), ("hello there", r"\bok\b"), ("/export notes.md", r"notes\.md"), ("/export --json out.json", r"out\.json"), ("/export", r"\.md"), ("/export ../outside.md", "only writes inside"),
             ("/sessions", "hello there"), ("/sessions save my chat", "Saved session"), ("/sessions --all", "my chat"), ("/cost", r"1 calls"), ("/status", "swax Session Status"), ("/compact", r"(?i)compact|short|summar|nothing"),
             ("/rewind list", r"cp-\d+"), ("/clear", "ready|███"), ("/resume latest", r"(?i)resumed|my chat"), ("/sessions delete my chat", r"(?i)deleted|removed"), ("/pending", "Nothing queued"), ("/help /model", r"(?i)usage"), ("/help nothing-here", "no command /nothing-here"), ("/help diff", "--staged")],
    "long": [("/model " + L, r"(?i)no provider|not|unknown|no model"), ("/status", "Session Status"), (L, r"\bok\b"), ("مرحبا كيف الحال", r"\bok\b"), ("/model test:second", "Model changed"), ("again", "second"), ("/model nosuch:thing", "no provider 'nosuch'"),
             ("/tools", r"(?i)local|bash"), ("/board", r"(?i)board"), ("/board add Task one", "T1"), ("/board post topic a note", r"(?i)topic|post"), ("/board bogus", "(?i)usage"), ("/board clear", r"(?i)clear"), ("/agents", "main"), ("/todos", "(?i)todo"),
             ("/opik status", "(?i)opik"), ("/opik bogus", "(?i)usage|opik"), ("/resume nosuch", "(?i)no saved session|nosuch"), ("/effort", "no effort"), ("/memory", "(?i)memor")],
    "net": [("/net", "(?i)net"), ("/net peers", "(?i)net|join|offline"), ("/net bogus", "(?i)usage|unknown|bogus"), ("/net off", "(?i)off|not"), ("/net host 8799", "(?i)8799"), ("/net on tester", "(?i)tester"), ("/net invite", r"(?i)/net join"),
            ("/net host off", "(?i)stopp|off"), ("/chat", "(?i)friend"), ("/borrow", "own model"), ("/provider usage", "No provider is connected"), ("/provider list", "OpenRouter"), ("/provider test openrouter", "(?i)key|not"), ("/list bogusprovider", "(?i)no provider|no model|bogus"),
            ("/skills", "(?i)skill"), ("/hooks", "(?i)hook")],
    "box": [("/docker", "(?i)docker"), ("/sandbox", "(?i)Execution Sandbox"), ("/sandbox workspace", "(?i)workspace"), ("/sandbox bogus", "must be one of"), ("/sandbox os", "(?i)os|win-job"), ("/sandbox auto", "(?i)auto"), ("/update --method bogus", "(?i)bogus|method"),
            ("/scratch", "(?i)scratch|plan|nothing"), ("/scratch clear-plan", "(?i)plan"), ("/context", "free space"), ("/diff --bogus", "does not know --bogus"), ("/diff no/such/file.py", "(?i)no/such/file"), ("/permissions allow bsh:x*", "(?i)no tool named"), ("/permissions allow bash:pytest*", "(?i)saved|pytest"),
            ("/permissions", r"pytest\*"), ("/doctor", "(?i)swax doctor"), ("/mcp add echo {py} {echo}", "(?i)echo"), ("/mcp", "(?i)shout|2 tools|connected"), ("/mcp remove echo", "(?i)removed"), ("/spawn w test", "w is ready"), ("/to w hi", "w ✓"), ("/close w", "closed"), ("/init", "Created SWAX.md")],
}
group, out = sys.argv[1], sys.argv[2]
base = tempfile.mkdtemp(prefix=f"expect-{group}-", dir=out); project(f"{base}/work"); os.makedirs(f"{base}/home")
open(f"{base}/home/config.json", "w").write(json.dumps({"search_offered": True}))
root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")).replace("\\", "/")
fill = {"{py}": root + "/.venv/Scripts/python.exe", "{echo}": root + "/tests/mcp_echo_server.py"}
c = Console([shutil.which("swax"), "test"], f"{base}/work", environment(f"{base}/home")); t = time.time(); c.ready(); start = round(time.time() - t, 1)
rows = [{"cmd": "(start)", "status": "PASS" if c.p.isalive() else "FAIL", "seconds": start}]
for line, want in GROUPS[group]:
    for k, v in fill.items(): line = line.replace(k, v)
    begin, t, ok = len(c.raw), time.time(), False
    if not c.p.isalive(): rows.append({"cmd": line[:60], "status": "FAIL", "seen": "swax is gone"}); continue
    for i in range(0, len(line), 400): c.p.write(line[i:i + 400]); time.sleep(.03)
    time.sleep(.3 if len(line) < 500 else 1.5); mark = len(c.raw); c.p.write("\r")
    while time.time() - t < 40 and not ok:
        time.sleep(.1); seen = ANSI.sub("", c.raw[mark:]); shown = "\n".join(l for l in seen.replace("\r", "\n").split("\n") if "❯" not in l); ok = re.search(want, shown) is not None
    c.wait(1.2, 15); shown = ANSI.sub("", c.raw[mark:])
    bad = re.search(r"Traceback|Unhandled exception", shown)
    rows.append({"cmd": line[:60], "want": want, "status": "PASS" if ok and not bad else "FAIL", "seconds": round(time.time() - t, 1), "seen": "" if ok and not bad else " ".join(shown.split())[-500:]})
    if re.search(r"type to search|enter choose", shown): c.p.write("\x1b"); time.sleep(1.5)
    print(rows[-1]["status"], line[:50], rows[-1]["seconds"], rows[-1]["seen"][:330], flush=True)
c.p.write("/exit\r"); time.sleep(4); rows.append({"cmd": "/exit", "status": "FAIL" if c.p.isalive() else "PASS"})
json.dump(rows, open(f"{out}/expect-{group}.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1); print(group, sum(r["status"] == "PASS" for r in rows), "of", len(rows), "start", start)
