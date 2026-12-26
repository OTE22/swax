"""Drives the real `swax.exe` in a real Windows console (ConPTY) and types every /command.

    python pty_cli.py <part> <parts> <out-dir>       needs pywinpty and git on the PATH

Each part has its own throwaway project and SWAX_HOME, and the offline model `test`. The raw screen goes to <out-dir>/cli-<part>.json.
"""
import json, os, re, shutil, subprocess, sys, tempfile, threading, time

import winpty

ANSI = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-B]|\x1b[=>78MDEH]|[\x00\x08\x0f]")
LONG, ARABIC = "x" * 5000, "مرحبا كيف الحال"
CASES = {
    "/help": ["", "/model", "nothing-here"], "/init": ["", "", "--force"], "/doctor": [""], "/status": ["", "extra words"],
    "/diff": ["", "--staged", "--stat", "app.py", "no/such/file.py", "--bogus"], "/review": ["", "--staged", "no-such-base"],
    "/plan": ["", "", ARABIC], "/cost": [""], "/export": ["", "--json out.json", "notes.md", "../outside.md"],
    "/steer": ["", "hello"], "/btw": ["", "note"], "/followup": ["", "next"], "/pending": [""], "/stop": [""],
    "/model": ["", "test:hello", "nosuch:thing", LONG, "test"], "/effort": ["", "high", "bogus", "default"],
    "/list": ["connected", "bogusprovider"], "/provider": ["list", "test nosuch", "disconnect nosuch", "bogus", "usage"],
    "/find": ["", "hello", "off"], "/skills": ["", "pdf", ARABIC], "/tools": [""], "/compact": ["", "keep names"], "/context": [""],
    "/autopilot": [""], "/swarm": ["", "say a | say b"], "/merge": ["", "nobody"], "/board": ["", "add Task one", "post topic a note", "bogus", "clear"],
    "/rewind": ["list", "save mine", "diff nosuch", "nosuch"], "/memory": ["", "add Always test", "list", f"add {ARABIC}", "forget 1", "forget 99", "path", "bogus"],
    "/hooks": ["", "reload", "bogus"], "/web": ["status", "start 8791", "status", "stop", "start notaport", "start 99999"],
    "/spawn": ["", "scout test", "scout test", "bad/../name test"], "/agents": [""], "/subagent": ["", "what is here"], "/to": ["", "nobody hi", "scout hello"],
    "/close": ["", "nobody", "scout"], "/borrow": ["", "status", "bogus"], "/chat": ["", "off"], "/net": ["", "peers", "bogus", "off"],
    "/sandbox": ["", "workspace", "bogus", "os"], "/docker": [""], "/permissions": ["", "plan", "bogus", "default"],
    "/guardrails": ["", "strict", "audit", "test", "bogus", "standard"], "/eval": ["bogus"], "/opik": ["status", "bogus"], "/bench": [""],
    "/update": ["--method bogus"], "/replay": ["", "list", "inspect nosuch", "run nosuch"], "/mcp": ["", "status", "add", "add x", "remove nosuch", "reconnect nosuch", "reload"],
    "/sessions": ["", "--all", "save my chat", "delete nosuch", "paths"], "/resume": ["nosuch", "latest"], "/todos": [""], "/scratch": ["", "clear-plan"],
    "/verbose": ["", ""], "/clear": [""], "/nosuchcommand": ["", "x"], "/": [""],
}


class Console:
    def __init__(self, args, cwd, env, rows=50, cols=140):
        self.raw, self.at, self.asked = "", time.time(), False
        self.p = winpty.PtyProcess.spawn(args, cwd=cwd, env=env, dimensions=(rows, cols))
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while True:
            try:
                got = self.p.read(65536)
            except (EOFError, OSError):
                return
            self.raw += got
            if ANSI.sub('', got).strip():               # an idle prompt still redraws the cursor
                self.at = time.time()
            if "\x1b[6n" in got and not self.asked:  # the console asks once where the cursor is
                self.asked = True
                self.p.write("\x1b[1;1R")

    def wait(self, quiet=0.9, most=25.0):
        t = time.time()
        while time.time() - t < most and (time.time() - self.at < quiet or time.time() - t < quiet):
            time.sleep(0.05)
        return time.time() - t < most

    def ready(self):
        t = time.time()
        while "ready" not in ANSI.sub("", self.raw) and time.time() - t < 60 and self.p.isalive():
            time.sleep(0.1)
        self.wait(1.5, 20)

    def say(self, line, quiet=0.9, most=25.0):
        begin, t = len(self.raw), time.time()
        self.p.write(line)
        time.sleep(0.15 if len(line) < 500 else 1)
        self.p.write("\r")
        calm = self.wait(quiet, most)
        return ANSI.sub("", self.raw[begin:]).replace("\r", ""), time.time() - t, calm


def project(root):
    os.makedirs(root)
    open(f"{root}/app.py", "w").write("def add(a, b):\n    return a + b\n")
    for c in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "one"]):
        subprocess.run(["git", *c], cwd=root, check=True, capture_output=True)
    open(f"{root}/app.py", "a").write("\n\ndef sub(a, b):\n    return a - b\n")


def environment(home, **more):
    env = {k: v for k, v in os.environ.items() if not re.search(r"API_KEY|_TOKEN|BASE_URL|CLAUDE|SWAX", k)}
    return {**env, "SWAX_HOME": home, "SWAX_USER_HOME": home, "INCLUDE_HOME_SKILLS": "0", "PYTHONUTF8": "1", **more}


if __name__ == "__main__":
    part, parts, out = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    base = tempfile.mkdtemp(prefix=f"swaxcli{part}-", dir=out)
    project(f"{base}/work")
    os.makedirs(f"{base}/home"); open(f"{base}/home/config.json", "w").write(json.dumps({"search_offered": True}))     # the question of the first start
    exe = shutil.which("swax")
    c = Console([exe, "test"], f"{base}/work", environment(f"{base}/home"))
    c.ready()
    results = [{"cmd": "(start)", "out": ANSI.sub("", c.raw)[-3000:], "s": 0, "calm": True, "alive": c.p.isalive()}]
    names = list(CASES)
    groups = [n for i, n in enumerate(names) if i % parts == part]
    if part == [i for i, n in enumerate(names) if n == "/spawn"][0] % parts:       # these belong together
        groups = [n for n in groups if n not in ("/to", "/close")] + ["/to", "/close"]
    else:
        groups = [n for n in groups if n not in ("/to", "/close")]
    for name in groups:
        for arg in CASES[name]:
            text, s, calm = c.say(f"{name} {arg}".rstrip())
            results.append({"cmd": f"{name} {arg[:60]}".rstrip(), "out": text[-6000:], "s": round(s, 1), "calm": calm, "alive": c.p.isalive()})
            open(f"{out}/live-{part}.txt", "a", encoding="utf-8").write(f"{name} {arg[:40]} {s:.1f}s calm={calm} alive={c.p.isalive()}\n")
            if not c.p.isalive():
                c = Console([exe, "test"], f"{base}/work", environment(f"{base}/home")); c.ready()
            else:
                if re.search(r"type to search|enter choose|Esc |esc ", text):        # a picker is open. Esc right before "/" would be Alt+/
                    c.p.write("\x1b"); time.sleep(1.5)
    text, s, calm = c.say("/exit", 1.5, 12)
    results.append({"cmd": "/exit", "out": text[-800:], "s": round(s, 1), "calm": calm, "alive": c.p.isalive()})
    json.dump(results, open(f"{out}/cli-{part}.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(part, len(results), "commands typed; died:", [r["cmd"] for r in results[:-1] if not r["alive"]])
