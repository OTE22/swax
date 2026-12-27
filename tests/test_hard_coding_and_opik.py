"""Hard coding, editing accuracy, and Opik evaluation benchmark tests."""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarm import workspace
from swarm.evals.runner import EvalRunner
from swarm.tools import local as _local


def test_str_replace_handles_crlf_trailing_whitespace_and_nearest_hint(tmp_path):
    ws = workspace.Workspace(root=tmp_path, name="edit-hard")
    # Write a Windows CRLF file with trailing whitespace on one line
    f = tmp_path / "service.py"
    f.write_bytes(b"def compute(x: int) -> int:   \r\n    return x + 1\r\n")

    with workspace.use(ws):
        # 1. LLM sends LF without trailing spaces -> succeeds AND preserves CRLF!
        res = _local.str_replace(
            "service.py",
            "def compute(x: int) -> int:\n    return x + 1",
            "def compute(x: int) -> int:\n    return x * 2",
        )
        assert "Replaced" in res and "SYNTAX ERROR" not in res
        raw = f.read_bytes()
        assert b"\r\n" in raw and b"return x * 2\r\n" in raw

        # 2. Near-miss returns closest line hint so LLM self-corrects on next turn
        miss = _local.str_replace("service.py", "def compute(x: float) -> float:", "def compute(x: int) -> int:")
        assert miss.startswith("Error:") and "Closest match around line 1" in miss


def test_post_edit_syntax_check_catches_python_and_json_errors_immediately(tmp_path):
    ws = workspace.Workspace(root=tmp_path, name="syntax-check")
    with workspace.use(ws):
        py_res = _local.write_file("broken.py", "def bad(:\n    pass\n")
        assert "SYNTAX ERROR in broken.py" in py_res

        json_res = _local.write_file("broken.json", '{"a": 1, }')
        assert "JSON SYNTAX ERROR in broken.json" in json_res

        # Valid fix clears the warning
        ok_res = _local.str_replace("broken.py", "def bad(:", "def good():")
        assert "SYNTAX ERROR" not in ok_res


def test_hard_coding_benchmark_suite_passes_and_syncs_to_opik(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")

    received = {"traces": 0, "datasets": 0, "experiments": 0, "scores": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _ok(self, code=200, body=None):
            raw = json.dumps(body or {}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._ok(200, {"status": "ok"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            if n:
                self.rfile.read(n)
            if self.path.endswith("/traces"):
                received["traces"] += 1
            elif self.path.endswith("/datasets"):
                received["datasets"] += 1
            elif self.path.endswith("/experiments"):
                received["experiments"] += 1
            self._ok(201, {"ok": True})

        def do_PUT(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            received["scores"] += len(body.get("scores") or [])
            self._ok(204, {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        ev = EvalRunner()
        report = asyncio.run(ev.run_suite(
            "evals/hard_coding_benchmark.json",
            offline=True,
            push_opik=True,
            opik_url=f"http://127.0.0.1:{port}/api",
        ))
        assert report["summary"]["passed"] == 2 and report["summary"]["total"] == 2
        assert report["opik"]["ok"] is True
        assert received["datasets"] == 1
        assert received["experiments"] == 1
        assert received["traces"] == 2
        assert received["scores"] >= 6
    finally:
        server.shutdown()
        server.server_close()


def test_windows_posix_bash_and_powershell_command_alias(tmp_path):
    """bash() handles POSIX commands via Git Bash on Windows and powershell() accepts `command=` alias."""
    ws = workspace.Workspace(root=tmp_path, name="win-shell")
    with workspace.use(ws):
        out_pwd = _local.bash("pwd")
        assert "is not recognized" not in out_pwd
        assert tmp_path.name.lower() in out_pwd.lower()

        if shutil.which("pwsh") or shutil.which("powershell"):
            out_ps = _local.powershell(command="Write-Output 'alias_ok'")
            assert "alias_ok" in out_ps


def test_workspace_normalizes_msys2_posix_paths_on_windows(tmp_path):
    """Workspace.path() converts Git Bash `/e/...` and `e/<top>/...` paths cleanly on Windows."""
    import os
    ws = workspace.Workspace(root=tmp_path, name="msys")
    if os.name == "nt":
        drv = tmp_path.drive.rstrip(":").lower()
        rel_drive = tmp_path.as_posix().split(":/", 1)[1]
        assert ws.path(f"/{drv}/{rel_drive}/dag.py").resolve() == (tmp_path / "dag.py").resolve()
        assert ws.path(f"{drv}/{rel_drive}/dag.py").resolve() == (tmp_path / "dag.py").resolve()


def test_a_refused_edit_says_what_is_different(tmp_path):
    """Seen in a real job: the first line fitted, 11 lines further down a closing quote did not, and swax said "100%"."""
    from swarm.tools.local import _nearest_match_hint

    def body(n):
        return f'def f{n}(a):\n    """Says\n    something.\n    """\n    x = {n}\n    return a\n'
    code = "\n".join(["    rows = go(\n        1)\n", body(1), "    rows = go(\n        2)\n    more = 3\n    last = 4\n", body(2)])
    told = _nearest_match_hint(code, body(2).replace('something.\n    """', 'something."""'))
    assert "5 of 6" not in told and "4 of 5 lines fit" in told
    assert "file: '    something.'" in told and "file: '    \"\"\"'" in told and "you:  '    something.\"\"\"'" in told
    told = _nearest_match_hint(code, "    rows = go(\n        2)\n    more = 5\n    last = 4\n")         # not the first of the two places
    assert "file: '    more = 3'" in told and "you:  '    more = 5'" in told and "3 of 4" in told
    told = _nearest_match_hint(code, body(2).replace("    x = 2\n", ""))
    assert "you:  (left out)" in told and "file: '    x = 2'" in told
    assert "Closest match" in _nearest_match_hint(code, "def f1(a):\n    quite\n    another\n    thing\n")
    assert _nearest_match_hint(code, "\n\n") == "" and _nearest_match_hint("", "x\ny") == ""


def test_failed_tests_behind_a_tail_point_to_run_tests(tmp_path, monkeypatch):
    """Seen in a real job: `pytest | tail -20` cut off the reasons, and the model ran the same tests five times."""
    from swarm.tools import local

    monkeypatch.setattr(local, "_run_and_wait", lambda *a, **k: said[0])
    monkeypatch.setattr(local, "_with_pytest_room", lambda env: (env, ""))
    said = ["FAILED a.py::x\n6 failed, 10 passed in 3s"]
    run = lambda command: local._run_foreground(command, shell=True, timeout=5, label=command)      # noqa: E731
    assert "run_tests(failed_only=True)" in run("cd a && uv run pytest -q 2>&1 | tail -20")
    assert run("uv run pytest -q") == said[0] == run("cat log.txt | tail -5")
    said[0] = "16 passed in 3s"
    assert run("uv run pytest -q | tail -20") == said[0]
