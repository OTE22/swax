"""Damaged files, a killed process, a file that can't be written: does swax still work, and does it keep the user's files whole?   python recovery.py <out.json>"""
import json, os, stat, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.stdout.reconfigure(encoding="utf-8")
from chaos import H as Base, Quiet, chunk, text, tool
rows = []
def put(name, ok, **m): rows.append({"case": name, "status": "PASS" if ok else "FAIL", **m}); print(rows[-1]["status"], name, {k: str(v)[:240] for k, v in m.items()}, flush=True)
h, w = tempfile.mkdtemp(prefix="rec-home-"), tempfile.mkdtemp(prefix="rec-"); MODE = {"case": "good"}
class S(Base):
    def do_POST(self):
        q = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); done = q["messages"][-1]["role"] == "tool" or any(m["role"] == "tool" for m in q["messages"][-3:]); c = MODE["case"]; MODE["last"] = q
        try:
            if c == "good" or done and c != "slow": self.out(200, text("fine"))
            elif c == "write_ro": self.out(200, tool("write_file", '{"file_path": "ro.txt", "content": "new"}'))
            elif c == "slow":
                self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Content-Length", "9999999"); self.end_headers()
                for i in range(2000): self.wfile.write(chunk({"role": "assistant", "content": f"w{i} "}).encode()); self.wfile.flush(); time.sleep(.05)
        except (ConnectionError, OSError): pass
s = Quiet(("127.0.0.1", 0), S); threading.Thread(target=s.serve_forever, daemon=True).start()
env = {**{k: v for k, v in os.environ.items() if "API_KEY" not in k and not k.startswith("SWAX") and "BASE_URL" not in k}, "SWAX_HOME": h, "SWAX_USER_HOME": h, "INCLUDE_HOME_SKILLS": "0", "PYTHONUTF8": "1", "BASE_URL": f"http://127.0.0.1:{s.server_port}/v1", "API_KEY": "sk-x-123456789"}
def swax(*a): return subprocess.run(["swax", "compat:m", *a], cwd=w, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=100)
fine = lambda r: r.returncode == 0 and r.stdout.strip() == "fine" and "Traceback" not in r.stderr
r = swax("-p", "remember BLUE"); put("a normal start", fine(r), said=r.stderr[-200:])
for bad in ("", "{", "[]", "null", "\x00\x01\x02", '{"recent_models": 5, "effort": [], "default_model": 7}'):
    for name in ("config.json", "auth.json", "permissions.json", "hooks.json", "mcp.json", "guardrails.json", "trusted.json", "effort.json"):
        open(f"{h}/{name}", "w").write(bad)
    r = swax("-p", "hi"); put(f"all settings files hold {bad[:12]!r}", fine(r), exit=r.returncode, said=r.stderr[-240:])
for name in os.listdir(h):
    if name.endswith(".json"): os.remove(f"{h}/{name}")
chats = [os.path.join(d, f) for d, _, fs in os.walk(h + "/sessions") for f in fs if f.endswith(".json")]
newest = max(chats, key=os.path.getmtime); body = open(newest, encoding="utf-8").read(); open(newest, "w", encoding="utf-8").write(body[:len(body) // 2])
r = swax("-c", "-p", "hi"); put("the newest saved chat is cut in half: -c still works", r.returncode == 0 and "Traceback" not in r.stderr, exit=r.returncode, said=r.stderr[-240:])
MODE["case"] = "slow"; p = subprocess.Popen(["swax", "compat:m", "--session", "killed", "-p", "tell me"], cwd=w, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE); time.sleep(12)
subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True); MODE["case"] = "good"; r = swax("--session", "killed", "-p", "hi"); put("killed in the middle of an answer, then started again", fine(r), exit=r.returncode, said=r.stderr[-240:])
open(w + "/ro.txt", "w").write("old"); os.chmod(w + "/ro.txt", stat.S_IREAD); MODE["case"] = "write_ro"; r = swax("--yolo", "-p", "write it"); told = [m["content"] for m in MODE["last"]["messages"] if m["role"] == "tool"]
put("a read-only file: the model is told, the file is whole", open(w + "/ro.txt").read() == "old" and told and "rror" in str(told[-1]) and r.returncode == 0, told=told); os.chmod(w + "/ro.txt", stat.S_IWRITE)
MODE["case"] = "good"; env["SWAX_HOME"] = w + "/a-file"; open(w + "/a-file", "w").write("x"); r = swax("-p", "hi"); put("the swax home can't be made: no traceback", "Traceback" not in r.stderr and (r.returncode == 0 or bool(r.stderr.strip())), exit=r.returncode, said=r.stderr[-300:])
json.dump(rows, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False, indent=1); print(sum(r["status"] == "PASS" for r in rows), "of", len(rows))
