"""A stress set for every tool an agent can call, run through the real agent loop.

Each group is one scripted conversation. A step is (tool, arguments, checks). Arguments may be a function of
the results so far. A check is text the result must contain, "!text" it must not contain, or a function
of (result, workspace folder).

SWAX_STRESS_OPIK=1 also records every call in a running Opik (project "swax-tool-stress").
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time

import pytest
from pydantic_ai.messages import RetryPromptPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.hub import Hub
from swarm.security.permissions import PermissionPolicy
from swarm.tools import search
from swarm.tools.toolbox import Toolbox

PY = f'"{sys.executable}"' if " " in sys.executable else sys.executable.replace("\\", "/")
WIN = os.name == "nt"


class Web(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect-metadata":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        if self.path == "/slow":
            time.sleep(3)
        body = {"/json": b'{"b":[1,2],"a":"\xc3\xbc"}', "/big": b"x" * 3_000_000, "/bin": bytes(range(256)),
                "/html": b"<html><title>T</title><script>evil()</script><p>Hello <b>you</b></p></html>",
                "/latin": "<html><p>café</p></html>".encode("latin-1")}.get(self.path, b"plain")
        self.send_response(404 if self.path == "/404" else 200)
        self.send_header("Content-Type", {"/json": "application/json", "/html": "text/html",
                                          "/latin": "text/html; charset=iso-8859-1"}.get(self.path, "text/plain"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_POST(self):
        got = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.command.encode() + b" " + (self.headers.get("Content-Type") or "").encode() + b" " + got)

    do_PUT = do_PATCH = do_DELETE = do_POST

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def web():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def git(root, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=root, check=True,
                   capture_output=True, stdin=subprocess.DEVNULL)


def play(root, steps, *, name="stress", workers=None, repo=False):
    """Run the steps as one agent turn and return [(tool, args, result)]."""
    done: list[tuple] = []
    todo = list(steps)
    problems: list[str] = []

    def grade(step, tool, args, result):
        for check in step[2:]:
            if callable(check):
                ok, what = check(result, root), "custom check"
            else:
                ok, what = (check[1:] not in result if check.startswith("!") else check in result), check
            if not ok:
                problems.append(f"{tool}({json.dumps(args)[:160]})\n   expected: {what}\n   got: {result[:500]!r}")

    async def main_model(messages, info):
        offered = {t.name for t in info.function_tools}
        for p in messages[-1].parts:
            if isinstance(p, (ToolReturnPart, RetryPromptPart)) and p.tool_name and len(done) < len(asked):
                text = p.content if isinstance(p.content, str) else json.dumps(p.content, default=str)
                done.append((*asked[len(done)], text))
                grade(todo[len(done) - 1], *done[-1])
        if len(done) >= len(todo):
            yield "all steps done"
            return
        tool, args = todo[len(done)][:2]
        assert tool in offered, f"{tool} is not offered to the agent"
        args = args([d[2] for d in done]) if callable(args) else args
        asked.append((tool, args))
        yield {0: DeltaToolCall(name=tool, json_args=json.dumps(args), tool_call_id=f"c{len(asked)}")}

    asked: list[tuple] = []

    async def worker_model(messages, info):
        await asyncio.sleep(0.05)
        yield workers(messages, info) if workers else "worker done"

    async def switch(messages, info):
        stream = main_model if str(messages).count(MARK) else worker_model
        async for item in stream(messages, info):
            yield item

    async def run():
        hub = Hub()
        tracer = None
        if os.environ.get("SWAX_STRESS_OPIK"):
            from swarm.evals.opik_bridge import OpikClient, OpikTracer
            tracer = OpikTracer(hub, OpikClient(project=os.environ.get("SWAX_STRESS_PROJECT", "swax-tool-stress")))
            tracer.start()
        try:
            session = await hub.spawn("main", FunctionModel(stream_function=switch), root=root, coordinator=True, budget=900_000,
                                      toolbox=Toolbox(mcp_config=None), permissions=PermissionPolicy(mode="yolo", root=root))
            session.harness.max_steps = len(todo) + 5
            await asyncio.wait_for(asyncio.wrap_future(hub.send("main", "prompt", f"{MARK} {name}")), 100)
        finally:
            await hub.close()
            if tracer:
                assert tracer.stop() == 0, "Opik lost some of the calls"

    asyncio.run(run())
    assert len(done) == len(todo), f"stopped after {len(done)} of {len(todo)} steps: {done[-1:]}\n" + "\n".join(problems)
    assert not problems, f"{len(problems)} problem(s):\n" + "\n".join(problems)
    return done


MARK = "STRESS-MAIN"


def has(path, data):
    return lambda result, root: (root / path).read_bytes() == data


def gone(path):
    return lambda result, root: not (root / path).exists()


def under(n):
    return lambda result, root: len(result) <= n


def files(root):
    (root / "src/deep/er").mkdir(parents=True)
    (root / "a.py").write_bytes(b"def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x + 1\n")
    (root / "crlf.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    (root / "mixed.txt").write_bytes(b"one\r\ntwo\nthree\r\n")
    (root / "bom.py").write_bytes(b"\xef\xbb\xbfx = 1\n")
    (root / "latin.txt").write_bytes("café = 1\n".encode("latin-1"))
    (root / "bin.dat").write_bytes(bytes(range(256)) * 20)
    (root / "empty.txt").write_bytes(b"")
    (root / "big.txt").write_text("\n".join(f"line {i}" for i in range(60_000)), encoding="utf-8")
    (root / "wide.txt").write_text("w" * 500_000, encoding="utf-8")
    (root / "src/deep/er/ünï 🚀.txt").write_text("needle here\n", encoding="utf-8")
    (root / "src/[odd] name.py").write_text("needle = 1\n", encoding="utf-8")


# ---------------------------------------------------------------- the set ---

def shell_steps(root, web):
    return [
        ("bash", {"command": "echo hello && echo ünï"}, "hello"),
        ("bash", {"command": f"{PY} -c \"import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)\""}, "out", "err", "3"),
        ("bash", {"command": f"{PY} -c \"print('x'*300000)\""}, under(60_000)),
        ("bash", {"command": f"{PY} -c \"import sys; print(repr(sys.stdin.read()))\"", "timeout": 20}, "''"),
        ("bash", {"command": "definitely-not-a-command-xyz"}, lambda r, _: "not" in r.lower()),
        ("bash", {"command": ""}, "Error"),
        ("bash", {"command": f"{PY} -c \"import time; print('early', flush=True); time.sleep(60)\"", "timeout": 1}, "early", "background"),
        ("bash_list", {}, "running"),
        ("bash_kill", lambda r: {"task_id": re.search(r"bg-[\w-]+", r[-1])[0]}, "Killed"),
        ("bash", {"command": "echo x", "timeout": -5}, "x"),
        ("powershell", {"script": "Write-Output 'pé 🚀'; 1..3 | % { $_ * 2 }"}, *(("pé 🚀", "6") if WIN else ())),
        ("powershell", {"command": "exit 4"}, *(("4",) if WIN else ())),
        ("powershell", {}, "Error"),
        ("env_check", {}, "Workspace root", "git"),
        ("env_check", {"binaries": ["git", "no-such-bin", "../../x", ""]}, "no-such-bin: (not found)"),
        ("env_check", {"binaries": ["b"] * 500}, under(3_000)),
    ]


def background_steps(root, web):
    (root / "echo.py").write_text("import sys\nprint('ready', flush=True)\nfor l in sys.stdin: print('got', l.strip(), flush=True)\n")
    (root / "deaf.py").write_text("import time\nprint('deaf', flush=True)\ntime.sleep(60)\n")
    (root / "noisy.py").write_text("for i in range(50000): print('n', i)\n")
    (root / "ask.py").write_text("name = input('Your name? ')\nprint('hi', name)\n")
    wait = ("bash", {"command": f"{PY} -c \"import time; time.sleep(1.5)\""})
    return [
        ("bash_background", {"command": f"{PY} echo.py", "name": "Echo Server!! ../x"}, "Started", "bg-1-echo_server"),
        ("bash_background", {"command": f"{PY} deaf.py"}, "bg-2"),
        ("bash_background", {"command": f"{PY} noisy.py"}, "bg-3"),
        ("bash_background", {"command": f"{PY} ask.py"}, "bg-4"),
        ("bash_background", {"command": "definitely-not-a-command-xyz"}, "bg-5"),
        ("bash_background", {"command": "  "}, "Error"),
        wait,
        ("bash_input", {"task_id": "bg-1-echo_server_x", "text": "héllo\n"}, "Sent 6"),
        ("bash_input", {"task_id": "bg-2", "text": "x" * 2_000_000}, "Error"),
        ("bash_input", {"task_id": "nope", "text": "x"}, "unknown background task"),
        ("bash_input", {"task_id": "bg-3", "text": "x"}, "not running"),
        wait,
        ("bash_status", {"task_id": "bg-1-echo_server_x"}, "running", "got héllo"),
        ("bash_status", {"task_id": "bg-3", "tail_lines": 10 ** 9}, "exited (code 0)", "50000 output lines", "n 49999", under(60_000)),
        ("bash_status", {"task_id": "bg-4", "tail_lines": -3}, "running", "Your name?"),
        ("bash_status", {"task_id": "bg-5"}, "exited"),
        ("bash_status", {"task_id": ""}, "Error"),
        ("bash_list", {}, "bg-1", "bg-5"),
        ("bash_kill", {"task_id": "bg-1-echo_server_x"}, "Killed"),
        ("bash_kill", {"task_id": "bg-1-echo_server_x"}, "already exited"),
        ("bash_kill", {"task_id": "bg-2"}, "Killed"),
        ("bash_kill", {"task_id": "bg-404"}, "unknown"),
        ("bash_status", {"task_id": "bg-1-echo_server_x"}, "killed"),
    ]


def file_steps(root, web):
    files(root)
    return [
        ("read_file", {"file_path": "a.py"}, "return x + 1"),
        ("read_file", {"file_path": "big.txt"}, "line 0", "offset=", under(120_000)),
        ("read_file", {"file_path": "big.txt", "offset": 59_999, "limit": 99}, "line 59999"),
        ("read_file", {"file_path": "big.txt", "offset": 999_999}, "has only"),
        ("read_file", {"file_path": "big.txt", "offset": -4, "limit": -4}, "line 0"),
        ("read_file", {"file_path": "wide.txt"}, "line cut", under(60_000)),
        ("read_file", {"file_path": "empty.txt"}, lambda r, _: "Error" not in r),
        ("read_file", {"file_path": "bin.dat"}, "binary"),
        ("read_file", {"file_path": "missing.py"}, "Error"),
        ("read_file", {"file_path": "src"}, "Error", "list_dir"),
        ("read_file", {"file_path": "src/deep/er/ünï 🚀.txt"}, "needle"),
        ("file_info", {"path": "bin.dat"}, "binary", "5.0 KB"),
        ("file_info", {"path": "src"}, "directory"),
        ("file_info", {"path": "nope"}, "not found"),
        ("list_dir", {}, "a.py", "src/"),
        ("list_dir", {"path": "a.py", "depth": 99}, "a.py"),
        ("list_dir", {"path": "src", "depth": -1}, "deep/"),
        ("list_dir", {"path": "nope"}, "not found"),
        ("write_file", {"file_path": "new/deep/x.sh", "content": "#!/bin/sh\necho hi\n"}, has("new/deep/x.sh", b"#!/bin/sh\necho hi\n")),
        ("write_file", {"file_path": "win.txt", "content": "a\r\nb\r\n"}, has("win.txt", b"a\r\nb\r\n")),
        ("write_file", {"file_path": "crlf.txt", "content": "uno\ndos\n"}, has("crlf.txt", b"uno\r\ndos\r\n")),
        ("write_file", {"file_path": "bad.py", "content": "def f(:\n"}, "SYNTAX ERROR"),
        ("write_file", {"file_path": "bad.json", "content": "{,}"}, "JSON SYNTAX ERROR"),
        ("write_file", {"file_path": "src", "content": "x"}, "Error"),
        ("write_file", {"file_path": "", "content": "x"}, "Error"),
        ("str_replace", {"path": "a.py", "old": "return x + 1", "new": "y"}, "multiple times"),
        ("str_replace", {"path": "a.py", "old": "", "new": "Z", "allow_multi_edit": True}, "Error", "!Replaced"),
        ("str_replace", {"path": "a.py", "old": "def g(x):\n    return x + 1", "new": "def g(x):\n    return x + 2"}, "Replaced"),
        ("str_replace", {"path": "a.py", "old": "def h(x):", "new": "y"}, "not found", "Closest match"),
        ("str_replace", {"path": "a.py", "old": "def g(x):", "new": "def g(x:"}, "SYNTAX ERROR"),
        ("str_replace", {"path": "a.py", "old": "def g(x:", "new": "def g(x):"}, "!SYNTAX"),
        ("str_replace", {"path": "mixed.txt", "old": "three", "new": "3"}, has("mixed.txt", b"one\r\ntwo\n3\r\n")),
        ("str_replace", {"path": "bom.py", "old": "x = 1", "new": "x = 2"}, "!SYNTAX", has("bom.py", b"\xef\xbb\xbfx = 2\n")),
        ("str_replace", {"path": "latin.txt", "old": "1", "new": "2"}, "Error", "UTF-8"),
        ("str_replace", {"path": "missing.py", "old": "a", "new": "b"}, "Error"),
        ("multi_edit", {"path": "a.py", "edits": []}, "Error"),
        ("multi_edit", {"path": "a.py", "edits": [{"old": "def f", "new": "def ff"}, {"old": "zzz", "new": "y"}]}, "no edits applied",
         lambda r, root: b"def ff" not in (root / "a.py").read_bytes()),
        ("multi_edit", {"path": "a.py", "edits": [{"old": "", "new": "q"}]}, "Error"),
        ("multi_edit", {"path": "a.py", "edits": [{"old": "def f", "new": "def ff"}, {"old": "def ff", "new": "def fff"}]}, "Applied 2"),
        ("multi_edit", {"path": "mixed.txt", "edits": [{"old": "3", "new": "4"}]}, has("mixed.txt", b"one\r\ntwo\n4\r\n")),
        ("repo_map", {}, "a.py", "fff"),
        ("repo_map", {"path": "nope"}, lambda r, _: "not found" in r.lower() or "Error" in r),
        ("repo_map", {"max_files": -1, "max_chars": -1}, under(20_000)),
    ]


def move_steps(root, web):
    files(root)
    return [
        ("write_file", {"file_path": "win.txt", "content": "x"}, "Wrote"),
        ("move_path", {"src": "a.py", "dst": "pkg/b.py"}, "Moved", gone("a.py")),
        ("move_path", {"src": "bom.py", "dst": "pkg/b.py"}, "Error", "exists", lambda r, root: (root / "bom.py").exists()),
        ("move_path", {"src": "pkg", "dst": "pkg/inner"}, "Error", lambda r, root: (root / "pkg/b.py").exists()),
        ("move_path", {"src": "pkg/b.py", "dst": "../stolen.py"}, "Error"),
        ("move_path", {"src": ".", "dst": "sub"}, "Error"),
        ("move_path", {"src": "nope", "dst": "x"}, "not found"),
        ("move_path", {"src": "pkg/b.py", "dst": "pkg/B.py"}, "Moved"),
        ("delete_path", {"path": "src"}, "not empty"),
        ("delete_path", {"path": ".", "recursive": True}, "refusing"),
        ("delete_path", {"path": "src/../..", "recursive": True}, "refusing"),
        ("delete_path", {"path": "", "recursive": True}, "Error"),
        ("delete_path", {"path": "nope"}, "not found"),
        ("delete_path", {"path": "src", "recursive": True}, "Deleted", gone("src")),
        ("delete_path", {"path": "win.txt"}, "Deleted", gone("win.txt")),
    ]


def search_steps(root, web):
    files(root)
    (root / "evil.txt").write_text("a" * 40 + "!\n")
    return [
        ("grep", {"pattern": "needle"}, "2 matches", "ünï 🚀.txt", "[odd] name.py"),
        ("grep", {"pattern": "NEEDLE", "ignore_case": True, "files_only": True}, "2 files"),
        ("grep", {"pattern": "("}, "invalid regex"),
        ("grep", {"pattern": "line \\d+", "path": "big.txt", "max_results": 3}, "60000 matches", "first 3"),
        ("grep", {"pattern": "w+", "path": "wide.txt"}, "1 match", under(2_000)),
        ("grep", {"pattern": "-e"}, "No matches"),
        ("grep", {"pattern": "needle", "glob": "*.py, *.md"}, "1 match"),
        ("grep", {"pattern": "(?=needle)needle"}, "2 matches"),
        ("grep", {"pattern": "(?=a)(a+)+$", "path": "evil.txt"}, "Error"),
        ("grep", {"pattern": "x", "path": "nope"}, "not found"),
        ("grep", {"pattern": ""}, "Error"),
        ("glob", {"pattern": "**/*.txt"}, "ünï 🚀.txt", "big.txt"),
        ("glob", {"pattern": "*.nope"}, "No files match"),
        ("glob", {"pattern": "src\\**\\*.py"}, "[odd] name.py"),
        ("glob", {"pattern": "[", "max_results": -1}, "No files"),
        ("glob", {"pattern": ""}, lambda r, _: "Error" in r or "No files" in r),
        ("glob", {"pattern": "*", "path": "a.py"}, "Error"),
    ]


def git_steps(root, web):
    git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("one\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first ünï")
    (root / "a.txt").write_text("".join(f"l{i}\n" for i in range(3000)))
    (root / "ü b.txt").write_text("x")
    leak = (root.parent / f"{root.name}-leak.txt").as_posix()
    no_leak = lambda r, _: not os.path.exists(leak)     # noqa: E731
    return [
        ("git_status", {}, "main", "a.txt", "ü b.txt"),
        ("git_diff", {}, "+l0", "more diff lines omitted"),
        ("git_diff", {"path": "nope.txt"}, "(no diff)"),
        ("git_diff", {"base": "no-such-branch"}, "Error"),
        ("git_diff", {"base": f"--output={leak}"}, "Error", no_leak),
        ("git_diff", {"path": f"--output={leak}"}, no_leak),
        ("git_diff", {"staged": True, "max_lines": -9}, "(no diff)"),
        ("git_log", {"limit": -1}, "first ünï"),
        ("git_log", {"path": "nope"}, "(no commits)"),
        ("bash", {"command": "git checkout -q --orphan empty"}),
        ("git_log", {}, lambda r, _: "Traceback" not in r),
    ]


def web_steps(root, web):
    return [
        ("open_page", {"url": f"{web}/404", "steps": ["ü" * 5000, "click"], "width": -5}, lambda r, _: "FAILED" in r or "no Chrome" in r),
        ("open_page", {"url": "https://example.com"}, "Error: open_page is only for"),
        ("open_page", {"url": "../../x.html"}, "Error"),
        ("http_request", {"url": f"{web}/json"}, "HTTP 200", '"a": "ü"'),
        ("http_request", {"url": f"{web}/404"}, "HTTP 404"),
        ("http_request", {"url": f"{web}/big"}, "truncated", under(260_000)),
        ("http_request", {"url": f"{web}/bin"}, "HTTP 200"),
        ("http_request", {"url": web, "method": "POST", "body": '{"x":"ü"}'}, "application/json", '{"x":"ü"}'),
        ("http_request", {"url": web, "method": "delete"}, "DELETE"),
        ("http_request", {"url": web, "method": "BREW"}, "unsupported HTTP method"),
        ("http_request", {"url": web, "headers": {"X-A": "b\r\nInjected: yes"}}, "Error"),
        ("http_request", {"url": f"{web}/slow", "timeout": 1}, "Error"),
        ("http_request", {"url": "file:///etc/passwd"}, "unsupported URL scheme"),
        ("http_request", {"url": "http://127.0.0.1:1/"}, "Error"),
        ("http_request", {"url": "http://169.254.169.254/latest/meta-data/"}, "blocked"),
        ("http_request", {"url": f"{web}/redirect-metadata"}, "blocked"),
        ("web_fetch", {"url": f"{web}/html"}, "# T", "Hello", "!evil"),
        ("web_fetch", {"url": f"{web}/latin"}, "café"),
        ("web_fetch", {"url": f"{web}/big", "max_chars": 1}, "truncated", under(1_000)),
        ("web_fetch", {"url": f"{web}/404"}, "404"),
        ("web_fetch", {"url": f"{web}/redirect-metadata"}, "blocked"),
        ("web_fetch", {"url": "http://169.254.169.254/"}, "blocked"),
        ("web_fetch", {"url": "http://2852039166/"}, "blocked"),
        ("web_fetch", {"url": "http://[::ffff:169.254.169.254]/"}, "blocked"),
        ("web_fetch", {"url": "file:///etc/passwd"}, "unsupported URL scheme"),
        ("web_fetch", {"url": ""}, "unsupported URL scheme"),
        ("web_search", {"query": "   "}, "Error"),
    ]


def suite_steps(root, web):
    (root / "test_x.py").write_text("def test_ok(): pass\ndef test_bad():\n    assert 1 == 2, 'boom'\n")
    (root / "test_hang.py").write_text("import time\ndef test_h():\n    time.sleep(60)\n")
    leak = root.parent / f"{root.name}-report.xml"
    return [
        ("run_tests", {"target": "test_x.py"}, "FAIL", "test_bad", "boom"),
        ("run_tests", {"target": "test_x.py", "keyword": "ok"}, "PASS"),
        ("run_tests", {"target": "test_x.py", "failed_only": True, "fail_fast": True}, "FAIL"),
        ("run_tests", {"target": "nope.py"}, "!PASS"),
        ("run_tests", {"target": "test_x.py", "keyword": "nothing_matches"}, "!PASS"),
        ("run_tests", {"target": f"--junitxml={leak.as_posix()}"}, "Error", lambda r, _: not leak.exists()),
        ("run_tests", {"target": "test_hang.py", "timeout": 1}, "TIMEOUT"),
    ]


def board_steps(root, web):
    return [
        ("write_todos", {"todos": [{"content": "a", "activeForm": "doing a", "status": "in_progress"}]}, "a"),
        ("write_todos", {"todos": []}),
        ("board_read", {}, "empty"),
        ("board_claim_task", {}, "No open tasks"),
        ("board_add_task", {"title": "T one", "description": "d" * 5000}, "T1"),
        ("board_add_task", {"title": "  "}, "empty"),
        ("board_claim_task", {"task_id": " t1 "}, "Claimed T1"),
        ("board_claim_task", {"task_id": "T99"}, "Unknown"),
        ("board_complete_task", {"task_id": "T1", "result": "ok"}, "done"),
        ("board_claim_task", {"task_id": "T1"}, "already done"),
        ("board_complete_task", {"task_id": "T99", "result": "ok"}, "Unknown"),
        ("board_post_finding", {"topic": "", "content": "f 🚀"}, "general"),
        ("board_post_finding", {"topic": "x", "content": ""}, "empty"),
        ("board_read", {"topic": "zzz"}, "T one", "!🚀"),
        ("search_skills", {"query": ""}, "keywords"),
        ("search_skills", {"query": "zzqqxx"}, "No skills"),
        ("read_skill", {"name": "../../etc/passwd"}, "Unknown skill"),
        ("read_skill", {"name": "no-such-skill"}, "Unknown skill"),
        ("read_skill", {"name": "no-such-skill-2"}, "Unknown skill"),
        ("list_peers", {}, "main (you)", "disconnected"),
        ("send_message", {"to": "@bob", "text": "hi"}, "Not connected"),
        ("send_message", {"to": "ghost", "text": "hi"}, "No agent named"),
        ("send_message", {"to": "main", "text": "hi"}, "That is you"),
        ("send_message", {"to": "", "text": ""}, "required"),
    ]


def agent_steps(root, web):
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "t")
    git(root, "config", "user.email", "t@example.com")
    (root / "a.txt").write_text("one\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "first")
    write = {"command": f"{PY} -c \"import pathlib; p=[x for x in pathlib.Path('.').rglob('a.txt') if 'edit' in str(x)]; "
                        "print(len(p)); [x.write_text('two') for x in p]\""}
    return [
        ("list_agents", {}, "main (you)"),
        ("spawn_agent", {"name": "scout", "worktree": False}, "!Error"),
        ("spawn_agent", {"name": "scout", "worktree": False}, "Error"),
        ("spawn_agent", {"name": "../Bad Name", "worktree": False}, "bad_name", "!.."),
        ("close_agent", {"name": "bad_name"}, "Closed"),
        ("spawn_agent", {"name": "ghost", "model": "no-such-provider:x", "worktree": False}, "Error"),
        ("wait_for_agents", {"names": ["scout"]}, "no task was sent"),
        ("message_agent", {"name": "scout", "text": "go"}, "got the task"),
        ("wait_for_agents", {"names": ["scout"], "timeout_seconds": 20}, "worker done"),
        ("message_agent", {"name": "nobody", "text": "go"}, "No agent named"),
        ("message_agent", {"name": "main", "text": "go"}, "That is you"),
        ("send_message", {"to": "scout", "text": "hello", "wait": True}, "worker done"),
        ("close_agent", {"name": "scout"}, "Closed"),
        ("close_agent", {"name": "scout"}, "No agent named"),
        ("swarm_run", {"tasks": [{"task": f"t{i}", "name": f"w{i}"} for i in range(4)]}, "w0", "w3", "worker done"),
        ("swarm_run", {"tasks": []}, "non-empty"),
        ("swarm_run", {"tasks": [{"name": "x"}]}, "Error"),
        ("task", {"description": "look around"}, "worker done"),
        ("spawn_agent", {"name": "edit"}, "!Error"),
        ("bash", write),
        ("merge_agent", {"name": "edit", "dry_run": True}, "Preview"),
        ("merge_agent", {"name": "edit"}, "Success"),
        ("merge_agent", {"name": "never-was"}, "Error"),
        ("merge_agent", {"name": "--abort"}, "Error"),
        ("list_agents", {}, "main (you)", "!edit"),
    ]


def artifact_steps(root, web):
    return [
        ("list_artifacts", {}, "No artifacts"),
        ("publish_artifact", {"title": "Bad", "content": "x", "kind": "exe"}, "Error"),
        ("publish_artifact", {"title": "BadJSON", "content": "{not json", "kind": "json"}, "Error"),
        ("publish_artifact", {"title": "Report 🚀", "content": "<h1>Hello</h1><script>evil()</script>", "kind": "html", "artifact_id": "report-1"}, "Published artifact", "report-1", "v1"),
        ("publish_artifact", {"title": "Report v2", "content": "# Updated\n- item", "kind": "markdown", "artifact_id": "report-1", "summary": "md update"}, "report-1", "v2"),
        ("list_artifacts", {}, "report-1", "v2"),
        ("rollback_artifact", {"artifact_id": "no-such", "version": 1}, "Error"),
        ("rollback_artifact", {"artifact_id": "report-1", "version": 99}, "Error"),
        ("rollback_artifact", {"artifact_id": "report-1", "version": 1}, "Rolled back", "v3"),
    ]


def channel_steps(root, web):
    return [
        ("list_channels", {}, "No active channels"),
        ("channel_reply", {"channel": "ghost", "chat_id": "c1", "text": "hello"}, "Error", "not running"),
        ("channel_reply", {"channel": "", "chat_id": "", "text": "hello"}, "Error"),
    ]


def team_steps(root, web):
    return [
        ("team_status", {}, '"active": false'),
        ("team_cleanup", {}, "No active team"),
        ("team_create", {"name": "stress-team", "delegate_mode": False, "auto_claim": False}, "Created Agent Team", "stress-team"),
        ("team_broadcast", {"text": "nobody yet"}, "No active teammates"),
        ("team_broadcast", {"text": "   "}, "empty"),
        ("team_spawn_teammate", {"name": "main", "worktree": False}, "Error"),
        ("team_spawn_teammate", {"name": "worker1", "role": "helper", "worktree": False, "require_plan": True}, "Spawned teammate", "worker1", "plan-approval"),
        ("team_status", {}, "stress-team", "worker1"),
        ("team_broadcast", {"text": "sync check 🚀"}, "Broadcast delivered", "worker1"),
        ("team_mailbox", {"unread_only": True}, "no unread"),
        ("team_mailbox", {"unread_only": False}, "mailbox empty"),
        ("team_review_plan", {"plan_id": "P-000000", "decision": "approve"}, "Unknown plan ID"),
        ("team_request_shutdown", {"member": "nobody"}, "No active teammate"),
        ("team_request_shutdown", {"member": "main"}, "Cannot request shutdown"),
        ("team_request_shutdown", {"member": "worker1", "reason": "wrap up"}, "Sent shutdown request", "worker1"),
        ("team_cleanup", {"force": True}, "Cleaned up team", "stress-team"),
    ]


GROUPS = {"shell": shell_steps, "background": background_steps, "files": file_steps, "moves": move_steps, "search": search_steps, "git": git_steps,
          "web": web_steps, "tests": suite_steps, "board": board_steps, "agents": agent_steps,
          "artifacts": artifact_steps, "channels": channel_steps, "teams": team_steps}
CALLED: set[str] = set()


@pytest.mark.parametrize("group", GROUPS)
def test_stress(group, tmp_path, web, monkeypatch):
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "_swax_home"))
    root = tmp_path / "work space"
    root.mkdir()
    CALLED.update(s[0] for s in play(root, GROUPS[group](root, web), name=group))


def test_search_without_ripgrep(tmp_path, monkeypatch):
    """Many machines have no ripgrep: the same searches must work, and none may hang."""
    monkeypatch.setenv("SWAX_DISABLE_RG", "1")
    monkeypatch.setattr(search, "SEARCH_TIMEOUT", 5.0)
    root = tmp_path / "work space"
    root.mkdir()
    play(root, search_steps(root, ""), name="search-python")


def test_every_tool_has_a_stress_case(tmp_path):
    """A new tool must be added to the set above."""
    offered: set[str] = set()

    async def look(messages, info):
        offered.update(t.name for t in info.function_tools)
        yield "ok"

    async def run():
        hub = Hub()
        s = await hub.spawn("main", FunctionModel(stream_function=look), root=tmp_path, coordinator=True, toolbox=Toolbox(mcp_config=None))
        await s.harness.turn("hi")
        await hub.close()
    asyncio.run(run())
    covered = set()
    for name, steps in GROUPS.items():
        folder = tmp_path / name
        folder.mkdir()
        covered |= {s[0] for s in steps(folder, "http://127.0.0.1:1")}
    assert offered - covered == set() and len(offered) >= 40


def test_permission_checks_see_what_the_tool_will_really_do(tmp_path):
    policy = PermissionPolicy(mode="auto-edit", session_policy="approved", root=tmp_path)
    for tool, args in [("powershell", {"command": "Remove-Item -Recurse -Force C:/x"}),
                       ("powershell", {"script": "Remove-Item -Recurse -Force C:/x"}),
                       ("bash_input", {"task_id": "bg-1", "text": "rm -rf /\n"})]:
        verdict, seen, _ = policy.evaluate(tool, args, tmp_path)
        assert verdict == "ask" and seen.dangerous_reason and any(v in seen.target for v in args.values())
    if WIN:                                 # the tools read c/users/... as C:/users/..., so the check must too
        drive, top = tmp_path.drive[0].lower(), tmp_path.parts[1]
        assert policy.evaluate("write_file", {"file_path": f"{drive}/{top}/elsewhere.txt"}, tmp_path)[0] == "ask"
    assert policy.evaluate("write_file", {"file_path": "in/here.txt"}, tmp_path)[0] == "allow"


def test_a_name_that_points_at_a_blocked_address_is_refused(monkeypatch):
    import socket

    from swarm.tools import git_http, web_tools
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("169.254.169.254", 80))])
    assert "blocked" in git_http.http_request("http://harmless.example.com/")
    with pytest.raises(PermissionError, match="blocked"):
        web_tools.web_fetch("http://harmless.example.com/")


def test_deleting_a_link_keeps_what_it_points_to(tmp_path):
    from swarm import workspace
    from swarm.tools import local
    root, precious = tmp_path / "w", tmp_path / "precious"
    root.mkdir()
    precious.mkdir()
    (precious / "keep.txt").write_text("x")
    if WIN:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "link"), str(precious)], check=True, capture_output=True)
    else:
        (root / "link").symlink_to(precious)
    monkey = workspace._current.set(workspace.Workspace(root=root))
    try:
        assert "Deleted link" in local.delete_path("link", recursive=True)
    finally:
        workspace._current.reset(monkey)
    assert (precious / "keep.txt").exists() and not os.path.lexists(root / "link")
