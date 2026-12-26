"""The real `swax.exe` in a real console: what swax asks is answered by typing, and no window opens.

    python pty_ask.py <out-dir>       needs pywinpty. The model is a small server in this script that asks for one command after the other.
"""
import http.server, json, os, re, shutil, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); sys.stdout.reconfigure(encoding="utf-8")
from pty_cli import ANSI, Console, environment, project

STEPS = [("bash", {"command": "echo first > one.txt"}), ("bash", {"command": "echo second > two.txt"}), ("ask_user", {"question": "Which colour?", "options": ["Red", "Blue"]}), None,
         ("bash", {"command": "echo third > three.txt"}), None, ("bash", {"command": "rm -rf old && echo fourth > four.txt"}), None]
heard, at = [], [0]


class Model(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(404); self.end_headers()
    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); heard.append(json.dumps(asked["messages"], ensure_ascii=False))
        step = STEPS[min(at[0], len(STEPS) - 1)]; at[0] += 1
        delta = {"role": "assistant", "content": "All done."} if step is None else {"role": "assistant", "tool_calls": [{"index": 0, "id": f"c{at[0]}", "type": "function", "function": {"name": step[0], "arguments": json.dumps(step[1])}}]}
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        for d, end in ((delta, None), ({}, "stop" if step is None else "tool_calls")):
            self.wfile.write(f"data: {json.dumps({'id': 'x', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'm', 'choices': [{'index': 0, 'delta': d, 'finish_reason': end}]})}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model); threading.Thread(target=server.serve_forever, daemon=True).start()
base = tempfile.mkdtemp(prefix="ask-", dir=sys.argv[1]); work = f"{base}/work"; project(work); os.makedirs(f"{base}/home")
open(f"{base}/home/config.json", "w").write(json.dumps({"search_offered": True}))
env = {**environment(f"{base}/home"), "BASE_URL": f"http://127.0.0.1:{server.server_port}/v1", "API_KEY": "none"}
c = Console([shutil.which("swax"), "compat:m", "--sandbox", "off"], work, env); c.ready(); rows = []
def text(mark): return ANSI.sub("", c.raw[mark:])
def step(name, line, want, check=lambda: True):
    mark = len(c.raw); c.p.write(line); time.sleep(.3); c.p.write("\r"); t = time.time()
    while time.time() - t < 25 and not (re.search(want, text(mark)) and check()): time.sleep(.1)
    ok = bool(re.search(want, text(mark)) and check()); time.sleep(1.2); rows.append(ok); print("PASS" if ok else "FAIL", name, "" if ok else text(mark)[-900:], flush=True)
here = lambda f: os.path.exists(f"{work}/{f}")
step("a command is asked for in the terminal", "do it", r"swax wants to run this.*[\s\S]*y allow once", lambda: not here("one.txt"))
print("\n".join(l for l in text(0).replace("\r", "\n").split("\n") if re.search(r"swax wants|echo first|Why it|a and s|allow once|allow\? ❯", l))[-700:])
step("other text is refused while it waits", "hello", "swax waits for your answer", lambda: not here("one.txt"))
c.p.write("\x15"); time.sleep(.3)
step("y runs it, and the next one is asked", "y", r"echo second", lambda: here("one.txt") and not here("two.txt"))
step("n does not run it, and the model's question comes", "n", r"Which colour\?[\s\S]*2\. Blue", lambda: not here("two.txt"))
step("a number answers the model", "2", "All done", lambda: any("The user answered: Blue" in h for h in heard))
step("full access", "/permissions yolo", "mode set to yolo")
step("full access runs without a question", "go on", "All done", lambda: here("three.txt"))
step("also what is dangerous", "and this", "All done", lambda: here("four.txt"))
step("nothing was asked after full access", "/status", "Session Status", lambda: text(0).count("y allow once") >= 2 and "echo third > three.txt\r\n  Why" not in text(0))
c.p.write("/exit\r"); time.sleep(3)
if c.p.isalive(): c.p.terminate(force=True)
server.shutdown(); print(sum(rows), "of", len(rows))
