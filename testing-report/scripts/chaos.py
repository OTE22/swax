"""A model server that misbehaves, and the real `swax -p` against it. What counts: it ends, says what is wrong, gives a right exit code,
and never says that a half answer is a whole one.     python chaos.py <out.json> [case ...]"""
import concurrent.futures as cf, json, os, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.stdout.reconfigure(encoding="utf-8")
def chunk(delta, stop=None, **more): return "data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", "choices": [{"index": 0, "delta": delta, "finish_reason": stop}], **more}) + "\n\n"
def tool(name, args, i=0): return chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": f"t{time.time_ns()}", "type": "function", "function": {"name": name, "arguments": args}}]}) + chunk({}, "tool_calls") + "data: [DONE]\n\n"
def text(t): return chunk({"role": "assistant", "content": t}) + chunk({}, "stop") + "data: [DONE]\n\n"
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self): self.out(200, '{"data": [{"id": "m"}]}', "application/json")
    def out(self, code, body, kind="text/event-stream", **heads):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(b)))
        for k, v in heads.items(): self.send_header(k.replace("_", "-"), v)
        self.end_headers(); self.wfile.write(b)
    def cut(self, first):                           # promises more than it sends, then hangs up
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.send_header("Content-Length", "99999"); self.end_headers(); self.wfile.write(first.encode()); self.wfile.flush(); self.connection.close(); self.close_connection = True
    def do_POST(self):
        case = self.path.split("/")[1]; q = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); n = SEEN[case] = SEEN.get(case, 0) + 1; err = lambda m: json.dumps({"error": {"message": m, "code": 1}})
        done = any(m["role"] == "tool" for m in q["messages"])
        try: self.play(case, n, done, err, q)
        except (ConnectionError, OSError): pass
    def play(self, case, n, done, err, q):
        if case == "good": self.out(200, text("fine"))
        elif case == "429_then_good": self.out(429, err("slow down"), "application/json", Retry_After="1") if n == 1 else self.out(200, text("fine"))
        elif case == "429_always": self.out(429, err("slow down"), "application/json", Retry_After="1")
        elif case == "429_quota": self.out(429, json.dumps({"error": {"message": "You exceeded your current quota", "code": "insufficient_quota", "type": "insufficient_quota"}}), "application/json")
        elif case == "500_then_good": self.out(500, err("oops"), "application/json") if n == 1 else self.out(200, text("fine"))
        elif case == "500_always": self.out(500, err("oops"), "application/json")
        elif case == "401": self.out(401, err("bad key sk-THE-SECRET-KEY"), "application/json")
        elif case == "402": self.out(402, err("Insufficient credits"), "application/json")
        elif case == "html_200": self.out(200, "<html><body>Sign in to the wifi</body></html>", "text/html")
        elif case == "garbage_stream": self.out(200, "data: {not json\n\ndata: [DONE]\n\n")
        elif case == "empty": self.out(200, chunk({"role": "assistant", "content": ""}) + chunk({}, "stop") + "data: [DONE]\n\n")
        elif case == "no_body": self.out(200, "")
        elif case == "cut_text": self.cut(chunk({"role": "assistant", "content": "The answer is forty"}))
        elif case == "cut_tool": self.cut(chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "t1", "type": "function", "function": {"name": "write_file", "arguments": '{"file_path": "half.txt", "content": "ha'}}]}))
        elif case == "hang_up": self.connection.close(); self.close_connection = True
        elif case == "length": self.out(200, chunk({"role": "assistant", "content": "This was cut because of"}) + chunk({}, "length") + "data: [DONE]\n\n")
        elif case == "long": self.out(200, "".join(chunk({"role": "assistant", "content": "word " * 200}) for _ in range(1000)) + chunk({}, "stop") + "data: [DONE]\n\n")
        elif case == "bad_args": self.out(200, tool("read_file", '{"file_path": ') if n == 1 else text("fine"))
        elif case == "unknown_tool": self.out(200, tool("launch_rocket", "{}") if n == 1 else text("fine"))
        elif case == "bad_type": self.out(200, tool("read_file", '{"file_path": ["a", 1]}') if n == 1 else text("fine"))
        elif case == "same_call_forever": self.out(200, tool("read_file", '{"file_path": "a.txt"}'))
        elif case == "other_calls_forever": self.out(200, tool("list_dir", json.dumps({"path": ".", "depth": n % 3 + 1})))
        elif case == "error_in_stream": self.out(200, chunk({"role": "assistant", "content": "I will"}) + "data: " + json.dumps({"error": {"message": "Provider disconnected", "code": 502}, "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]}) + "\n\n")
        elif case == "bad_unicode": self.out(200, text("ok \ud83d\ude00 مرحبا \u0000 \u202e end"))
        else: self.out(404, err("no such case"), "application/json")
SEEN = {}
class Quiet(ThreadingHTTPServer):
    def handle_error(self, *a): pass                # the client hung up
# case: (exit code, status, part of the answer or None, part of what is said or "")
WANT = {"good": (0, "done", "fine", ""), "429_then_good": (0, "done", "fine", ""), "429_always": (1, "error", None, "429", 30), "429_quota": (1, "error", None, "quota"), "500_then_good": (0, "done", "fine", ""), "500_always": (1, "error", None, "500"),
        "401": (1, "error", None, "401"), "402": (1, "error", None, "402"), "html_200": (1, "error", None, " "), "garbage_stream": (1, "error", None, " "), "empty": (1, "error", None, " "), "no_body": (1, "error", None, " "),
        "cut_text": (1, "error", None, " "), "cut_tool": (1, "error", None, " "), "hang_up": (1, "error", None, " "), "length": (1, "cut", "This was cut", "not complete"), "long": (0, "done", "word word", ""), "bad_args": (0, "done", "fine", ""), "unknown_tool": (0, "done", "fine", ""), "bad_type": (0, "done", "fine", ""),
        "same_call_forever": (1, None, None, " "), "other_calls_forever": (1, None, None, " "), "error_in_stream": (1, "error", None, " "), "bad_unicode": (0, "done", "مرحبا", ""), "refused": (1, "error", None, " ")}
def run(case, base, port):
    w = tempfile.mkdtemp(prefix=case + "-", dir=base); open(w + "/a.txt", "w").write("hello"); h = tempfile.mkdtemp(prefix="home-", dir=base)
    env = {**{k: v for k, v in os.environ.items() if "API_KEY" not in k and not k.startswith("SWAX") and "BASE_URL" not in k}, "SWAX_HOME": h, "SWAX_USER_HOME": h, "INCLUDE_HOME_SKILLS": "0", "PYTHONUTF8": "1", "BASE_URL": f"http://127.0.0.1:{1 if case == 'refused' else port}/{case}/v1", "API_KEY": "sk-THE-SECRET-KEY-123456"}
    t = time.time()
    try: r = subprocess.run([*(os.environ.get("SWAX_CMD") or "swax").split("|"), "compat:m", "-p", "do it", "--json", "--max-steps", "12", "--permissions", "yolo"], cwd=w, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=280)
    except subprocess.TimeoutExpired: return {"case": case, "status": "FAIL", "why": ["still running after 280 s"], "requests": SEEN.get(case, 0)}
    try: j = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError): j = {}
    (code, status, answer, says), most = WANT[case][:4], (*WANT[case], 14)[4 if len(WANT[case]) > 4 else -1]; why = []; said = r.stderr + str(j.get("problem") or "")
    if code is not None and r.returncode != code: why.append(f"exit {r.returncode}, not {code}")
    if status and j.get("status") != status: why.append(f"status {j.get('status')}, not {status}")
    if answer and answer not in (j.get("answer") or ""): why.append("the answer is missing")
    if says and (says.strip() or "x") != "x" and says not in said: why.append(f"does not say {says}")
    if says == " " and not said.strip(): why.append("says nothing about the problem")
    if SEEN.get(case, 0) > most: why.append(f"{SEEN[case]} requests")
    if "Traceback" in r.stderr: why.append("traceback")
    if "THE-SECRET-KEY" in r.stdout + r.stderr: why.append("shows the key")
    if os.path.exists(w + "/half.txt"): why.append("wrote a file from half a tool call")
    return {"case": case, "status": "FAIL" if why else "PASS", "why": why, "exit": r.returncode, "seconds": round(time.time() - t, 1), "requests": SEEN.get(case, 0), "result": {k: str(j.get(k))[:160] for k in ("status", "problem", "answer", "steps")}, "stderr": r.stderr[-300:]}
if __name__ == "__main__":
    s = Quiet(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start(); base = tempfile.mkdtemp(prefix="chaos-")
    with cf.ThreadPoolExecutor(5) as pool: rows = list(pool.map(lambda c: run(c, base, s.server_port), sys.argv[2:] or WANT))
    json.dump(rows, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for r in rows: print(r["status"], r["case"], r.get("seconds"), "s", r["requests"], "requests", r["why"], (r.get("result"), r.get("stderr")) if r["why"] or r["case"] in ("length",) else "")
    print(sum(r["status"] == "PASS" for r in rows), "of", len(rows))
    sys.exit(any(r["status"] != "PASS" for r in rows))
