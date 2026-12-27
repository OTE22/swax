"""Deep tests for all 16 new shell, background process, filesystem, git, and HTTP tools."""

from __future__ import annotations

import asyncio
import http.server
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm import workspace
from swarm.context.engineering import ContextEngineering, OutsideChangesPart
from swarm.hub import Hub
from swarm.tools import git_http, local
from swarm.tools.toolbox import LOCAL_TOOLS, Toolbox

needs_powershell = pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="PowerShell is not installed")


def _wait_for(predicate, timeout=5.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


# ----------------------------------------- 1. background shell processes ---

def test_background_process_lifecycle_input_status_list_and_kill(tmp_path):
    ws = workspace.Workspace(tmp_path, "bgtest")
    # Small interactive Python script that echoes lines until killed
    script = (
        f'"{sys.executable}" -u -c '
        '"import sys; print(\'READY\', flush=True); '
        '[print(\'ECHO:\' + l.strip(), flush=True) for l in sys.stdin]"'
    )
    with workspace.use(ws):
        started = local.bash_background(script, name="echoer")
        assert started.startswith("Started background task bg-1-echoer")
        assert _wait_for(lambda: "READY" in local.bash_status("bg-1-echoer"))

        sent = local.bash_input("bg-1-echoer", "hello world\n")
        assert "Sent 12 char(s)" in sent
        assert _wait_for(lambda: "ECHO:hello world" in local.bash_status("bg-1-echoer"))

        listing = local.bash_list()
        assert "bg-1-echoer" in listing and "running" in listing

        killed = local.bash_kill("bg-1-echoer")
        assert "Killed background task bg-1-echoer" in killed
        assert "killed" in local.bash_status("bg-1-echoer")


def test_hub_close_auto_kills_session_background_processes(tmp_path):
    async def main():
        hub = Hub()
        sess = await hub.spawn("worker", "test:ok", root=tmp_path, toolbox=Toolbox(mcp_config=None))
        with workspace.use(sess.workspace):
            local.bash_background(f'"{sys.executable}" -c "import time; time.sleep(60)"', name="sleeper")
            task = sess.workspace.bg_tasks["bg-1-sleeper"]
            assert task.running
        await hub.close()
        assert _wait_for(lambda: not task.running, timeout=5.0)

    asyncio.run(main())


# ------------------------------------------- 2. powershell & env_check ---

@needs_powershell
def test_powershell_runs_utf8_and_env_check_lists_binaries(tmp_path):
    ws = workspace.Workspace(tmp_path, "pstest")
    with workspace.use(ws):
        ps_out = local.powershell("Write-Output ('sum=' + (20 + 22))")
        assert "sum=42" in ps_out

        env_out = local.env_check(["python", "git", "definitely_not_a_real_binary_xyz"])
        assert "Workspace root:" in env_out
        assert "- python:" in env_out
        assert "definitely_not_a_real_binary_xyz: (not found)" in env_out


@needs_powershell
def test_powershell_edits_are_absorbed_by_freshness(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("v1\n", encoding="utf-8")
    ce = ContextEngineering()
    steps = [
        ModelResponse(parts=[ToolCallPart("read_file", {"file_path": str(target)})]),
        ModelResponse(parts=[ToolCallPart("powershell", {"script": f"Set-Content -Path '{target}' -Value 'v2'"})]),
        ModelResponse(parts=[TextPart("done")]),
    ]
    idx = [0]

    def fake(messages, info):
        r = steps[min(idx[0], len(steps) - 1)]
        idx[0] += 1
        return r

    async def stream(messages, info):
        r = fake(messages, info)
        for p in r.parts:
            if isinstance(p, TextPart):
                yield p.content
        tcs = [p for p in r.parts if isinstance(p, ToolCallPart)]
        if tcs:
            yield {i: DeltaToolCall(name=p.tool_name, json_args=p.args_as_json_str(), tool_call_id=p.tool_call_id)
                   for i, p in enumerate(tcs)}

    ws = workspace.Workspace(tmp_path, "psfresh")
    with workspace.use(ws):
        result = Agent(FunctionModel(fake, stream_function=stream),
                       toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")
    assert "v2" in target.read_text(encoding="utf-8")
    notices = [p for m in result.all_messages() for p in m.parts if isinstance(p, OutsideChangesPart)]
    assert notices == []
    assert ce.freshness.stale() == []


# ------------------------------------------- 3. safe workspace filesystem ---

def test_list_dir_file_info_multi_edit_move_and_delete(tmp_path):
    ws = workspace.Workspace(tmp_path, "fstest")
    (tmp_path / "src").mkdir()
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "junk.pyc").write_bytes(b"\0\1\2")
    app = tmp_path / "src" / "app.py"
    app.write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")
    blob = tmp_path / "bin.dat"
    blob.write_bytes(b"PNG\0\0\x01\x02")
    outside = tmp_path.parent / f"outside_{tmp_path.name}.txt"
    outside.write_text("do not delete", encoding="utf-8")

    try:
        with workspace.use(ws):
            # list_dir skips __pycache__ and displays sizes
            tree = local.list_dir(".", depth=2)
            assert "src/" in tree and "app.py" in tree and "__pycache__" not in tree

            # file_info distinguishes text vs binary
            info_text = local.file_info("src/app.py")
            info_bin = local.file_info("bin.dat")
            assert "text" in info_text and "3 lines" in info_text
            assert "binary" in info_bin

            # multi_edit atomic rollback when one edit fails
            bad = local.multi_edit("src/app.py", [
                {"old": "alpha = 1", "new": "alpha = 10"},
                {"old": "nonexistent", "new": "nope"},
            ])
            assert bad.startswith("Error: no edits applied")
            assert app.read_text(encoding="utf-8") == "alpha = 1\nbeta = 2\ngamma = 3\n"

            # multi_edit atomic success
            ok = local.multi_edit("src/app.py", [
                {"old": "alpha = 1", "new": "alpha = 10"},
                {"old": "gamma = 3", "new": "gamma = 30"},
            ])
            assert "Applied 2 atomic edit(s)" in ok
            assert app.read_text(encoding="utf-8") == "alpha = 10\nbeta = 2\ngamma = 30\n"

            # move_path inside workspace + blocks outside workspace
            assert "Moved src/app.py -> pkg/core.py" in local.move_path("src/app.py", "pkg/core.py")
            assert not app.exists() and (tmp_path / "pkg" / "core.py").is_file()
            assert local.move_path("pkg/core.py", str(outside)).startswith("Error:")

            # delete_path safety guards + recursive folder deletion
            assert local.delete_path(".").startswith("Error: refusing")
            assert local.delete_path(str(outside)).startswith("Error: refusing")
            assert local.delete_path("pkg").startswith("Error: folder pkg is not empty")
            assert "Deleted folder pkg recursively" in local.delete_path("pkg", recursive=True)
            assert not (tmp_path / "pkg").exists()
            assert "Deleted file bin.dat" in local.delete_path("bin.dat")
            assert not blob.exists()
    finally:
        outside.unlink(missing_ok=True)


# ------------------------------------------- 4. structured git tools ---

def test_git_status_diff_and_log(tmp_path):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=dev@example.com", *args],
                       cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    f = tmp_path / "hello.py"
    f.write_text("x = 1\n", encoding="utf-8")
    git("add", "hello.py")
    git("commit", "-q", "-m", "initial commit")
    f.write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "untracked.txt").write_text("hi\n", encoding="utf-8")

    ws = workspace.Workspace(tmp_path, "gittest")
    with workspace.use(ws):
        st = git_http.git_status()
        assert "main" in st and "hello.py" in st and "untracked.txt" in st

        diff = git_http.git_diff("hello.py")
        assert "-x = 1" in diff and "+x = 2" in diff

        git("add", "hello.py")
        assert "+x = 2" in git_http.git_diff("hello.py", staged=True)

        log = git_http.git_log(limit=5)
        assert "initial commit" in log and "Dev" in log


# ------------------------------------------- 5. HTTP probing ---

def test_http_request_against_local_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/health":
                body = json.dumps({"ok": True, "service": "swax"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"not found")

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n).decode())
            body = json.dumps({"echo": payload}).encode()
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        r_get = git_http.http_request(f"http://127.0.0.1:{port}/health")
        assert "HTTP 200" in r_get and '"service": "swax"' in r_get

        r_post = git_http.http_request(f"http://127.0.0.1:{port}/echo", method="POST", body='{"ping": 1}')
        assert "HTTP 201" in r_post and '"ping": 1' in r_post

        r_404 = git_http.http_request(f"http://127.0.0.1:{port}/missing")
        assert "HTTP 404" in r_404 and "not found" in r_404

        assert git_http.http_request("file:///etc/passwd").startswith("Error: unsupported URL scheme")
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------- 6. Toolbox registration ---

def test_all_27_local_tools_are_registered_in_toolbox():
    expected = {
        "bash", "powershell", "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list", "env_check",
        "list_dir", "repo_map", "file_info", "read_file", "write_file", "str_replace", "multi_edit", "move_path", "delete_path",
        "grep", "glob", "git_status", "git_diff", "git_log", "http_request", "open_page", "web_search", "web_fetch", "run_tests",
    }
    tb = Toolbox(mcp_config=None)
    actual = set(tb.sources["local"].tool_names)
    assert actual == expected and len(LOCAL_TOOLS) == 27
