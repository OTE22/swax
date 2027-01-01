"""Smart `run_tests` tool with automatic virtualenv/runner detection and structured pytest failure parsing.

Solves the two biggest failure modes of coding agents running tests:
  1. Running the wrong Python/pytest (e.g. conda base instead of the project's `.venv`).
  2. Losing the actual `file:line` and `E   AssertionError` details inside huge test logs.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from swarm import workspace
from swarm.security.sandbox import SandboxUnavailable, scrub_env
from swarm.tools import local as _local, processes

_PYTEST_HEADER_RE = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}$")
_PYTEST_LOC_RE = re.compile(r"^((?:[A-Za-z]:[\\/])?[^\n:]+\.py):(\d+):(?:\s+in\s+(\S+))?")
_PYTEST_SUMMARY_RE = re.compile(r"={3,}\s+(.+?in\s+[\d.]+s.*?)\s+={3,}"
                                r"|^(\d+ (?:failed|passed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b[^=\n]{0,200} in [\d.]+s\b.{0,20})$")      # with -q there is no frame around it


def detect_test_runner(root: Path, *, which_fn=shutil.which, use_venv: bool = True) -> tuple[str, list[str]]:
    """Detect the best test runner for `root`. Returns `(kind, base_cmd)`."""
    root = Path(root).resolve()

    # 1. Python project virtualenv pytest (highest priority — avoids conda/system Python mismatch!)
    venv_candidates = [
        root / ".venv" / "Scripts" / "pytest.exe",
        root / ".venv" / "bin" / "pytest",
        root / "venv" / "Scripts" / "pytest.exe",
        root / "venv" / "bin" / "pytest",
    ]
    for cand in venv_candidates if use_venv else ():
        if cand.is_file():
            return "pytest", [str(cand)]

    # 2. Python project with uv + pyproject.toml
    is_python = (
        (root / "pyproject.toml").is_file()
        or (root / "pytest.ini").is_file()
        or (root / "setup.py").is_file()
        or (root / "tests").is_dir()
    )
    if is_python:
        if (root / "pyproject.toml").is_file() and which_fn("uv"):
            return "pytest", ["uv", "run", "pytest"]
        if which_fn("pytest"):
            return "pytest", ["pytest"]
        py = which_fn("python") or which_fn("python3")
        if py:
            return "pytest", [py, "-m", "pytest"]
        if use_venv and which_fn is shutil.which:
            sibling = Path(sys.executable).with_name("pytest.exe" if os.name == "nt" else "pytest")
            if sibling.is_file():
                return "pytest", [str(sibling)]

    # 3. Node.js / TypeScript
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            if "test" in (data.get("scripts") or {}):
                if which_fn("npm"):
                    return "npm", ["npm", "test", "--"]
        except Exception:
            pass

    # 4. Rust
    if (root / "Cargo.toml").is_file() and which_fn("cargo"):
        return "cargo", ["cargo", "test"]

    # 5. Go
    if (root / "go.mod").is_file() and which_fn("go"):
        return "go", ["go", "test", "./..."]

    # Default fallback to pytest (PATH first; swax's own sibling pytest only as very last resort)
    if which_fn("pytest"):
        return "pytest", ["pytest"]
    py = which_fn("python") or which_fn("python3")
    if py:
        return "pytest", ["python3" if which_fn("python3") and not which_fn("python") else "python", "-m", "pytest"]
    if use_venv and which_fn is shutil.which:
        sibling = Path(sys.executable).with_name("pytest.exe" if os.name == "nt" else "pytest")
        if sibling.is_file():
            return "pytest", [str(sibling)]
    return "pytest", ["python", "-m", "pytest"]


def parse_pytest_failures(output: str, *, max_failures: int = 10) -> dict[str, Any]:
    """Parse raw pytest output into a structured summary + per-failure file:line & assertion diffs."""
    lines = (output or "").splitlines()
    summary = ""
    short_summary: list[str] = []
    failures: list[dict[str, Any]] = []

    section = "none"  # none | failures | summary
    current: dict[str, Any] | None = None

    for line in lines:
        if "=== FAILURES ===" in line or "=== ERRORS ===" in line:
            section = "failures"
            continue
        if "=== warnings summary ===" in line:
            if current is not None:
                failures.append(current)
                current = None
            section = "none"
            continue
        if "=== short test summary info ===" in line:
            if current is not None:
                failures.append(current)
                current = None
            section = "summary"
            continue
        m_sum = _PYTEST_SUMMARY_RE.search(line)
        if m_sum:
            summary = (m_sum.group(1) or m_sum.group(2)).strip()
            if current is not None:
                failures.append(current)
                current = None
            section = "none"
            continue

        if section == "failures":
            m_hdr = _PYTEST_HEADER_RE.match(line.strip())
            if m_hdr:
                if current is not None:
                    failures.append(current)
                current = {"test": m_hdr.group(1).strip(), "locations": [], "errors": [], "code": []}
                continue
            if current is not None:
                s = line.strip()
                if s.startswith("E "):
                    if len(current["errors"]) < 12:
                        current["errors"].append(s[2:].strip())
                elif s.startswith("> "):
                    if len(current["code"]) < 6:
                        current["code"].append(s)
                else:
                    m_loc = _PYTEST_LOC_RE.match(s)
                    if m_loc and len(current["locations"]) < 5:
                        current["locations"].append(f"{m_loc.group(1)}:{m_loc.group(2)}")
        elif section == "summary":
            s = line.strip()
            if s.startswith(("FAILED ", "ERROR ")):
                short_summary.append(s)

    if current is not None:
        failures.append(current)

    return {
        "summary": summary,
        "short_summary": short_summary[:max_failures],
        "failures": failures[:max_failures],
        "total_failures": max(len(failures), len(short_summary)),
    }


def format_pytest_digest(output: str, *, runner_cmd: str, exit_code: int) -> str:
    """Format a compact, high-signal report so the LLM immediately sees every failing file:line & diff."""
    parsed = parse_pytest_failures(output)
    status = "PASS" if exit_code == 0 else f"FAIL (exit {exit_code})"
    header = f"[run_tests · {status}] cmd: {runner_cmd}"
    if parsed["summary"]:
        header += f"\nSummary: {parsed['summary']}"

    if exit_code == 0 and not parsed["failures"]:
        tail = "\n".join((output or "").splitlines()[-10:]).strip()
        return f"{header}\n{tail}".strip()

    parts = [header]
    if parsed["failures"]:
        parts.append("\nActionable Failures:")
        for idx, f in enumerate(parsed["failures"], 1):
            loc = f["locations"][-1] if f["locations"] else "(location in traceback)"
            parts.append(f"\n{idx}. {f['test']}  [{loc}]")
            for c in f["code"]:
                parts.append(f"   {c}")
            for e in f["errors"]:
                parts.append(f"   E {e}")
        if parsed["total_failures"] > len(parsed["failures"]):
            parts.append(f"\n… (+{parsed['total_failures'] - len(parsed['failures'])} more failure(s))")
    elif parsed["short_summary"]:
        parts.append("\nFailed tests:")
        parts.extend(f"  - {s}" for s in parsed["short_summary"])
    else:
        # Collection / syntax / import error before test execution
        tail = "\n".join((output or "").splitlines()[-40:]).strip()
        parts.append(f"\nOutput:\n{tail}")

    return "\n".join(parts).strip()


def _where(sandbox) -> tuple[bool, bool]:
    """(run inside the sandbox?, does it have other programs than this PC?)

    A sandbox chosen by name, or a container, holds for tests as it does for the shell tools. The one `auto` picks
    from the system stays out of the way here: test runners need their caches and often a local port.
    """
    if sandbox is None:
        return False, False
    sandbox._ensure_docker_probed()
    elsewhere = sandbox.in_container or sandbox.mode in ("docker", "gvisor", "microvm")
    return elsewhere or sandbox.mode in ("bubblewrap", "seatbelt", "mxc"), elsewhere


def run_tests(
    target: str = "",
    *,
    failed_only: bool = False,
    fail_fast: bool = False,
    keyword: str = "",
    timeout: int = 180,
) -> str:
    """Run the project's test suite with auto-detected .venv/runner and structured failure tracebacks."""
    ws = workspace.current()
    if target.strip().startswith("-"):
        return "Error: `target` is a test file, folder or test id, not an option. Use bash for other options."
    boxed, elsewhere = _where(ws.sandbox)
    if elsewhere:       # this PC's .venv does not work there, and uv would want to download one
        kind, base_cmd = detect_test_runner(ws.root, use_venv=False, which_fn=lambda n: None if n in ("uv", "pytest") else n)
    else:
        kind, base_cmd = detect_test_runner(ws.root)
    cmd = list(base_cmd)

    if kind == "pytest":
        cmd.extend(["--tb=short", "--no-header", "-q"])
        if failed_only:
            cmd.append("--lf")
        if fail_fast:
            cmd.append("-x")
        if keyword.strip():
            cmd.extend(["-k", keyword.strip()])
        if target.strip():
            cmd.append(target.strip())
    elif target.strip():
        if kind == "go" and "./..." in cmd:
            cmd = [target.strip() if x == "./..." else x for x in cmd]
        else:
            cmd.append(target.strip())

    cmd_str = " ".join(cmd)
    # No .pyc: an edit made within the same second that keeps the file size would otherwise
    # be hidden behind the bytecode cached by the previous run.
    extra = {"PYTHONUTF8": os.environ.get("PYTHONUTF8", "1"), "PYTHONDONTWRITEBYTECODE": "1"}
    if kind == "pytest" and not elsewhere:      # as `python -m pytest` does it: the tests find the project's own packages
        extra["PYTHONPATH"] = os.pathsep.join(filter(None, [".", os.environ.get("PYTHONPATH")]))
    args: Any = cmd
    windows_box = boxed and ws.sandbox.mode == "mxc"
    if windows_box and kind == "pytest" and cmd[0] == "pytest" and (found := shutil.which("pytest")) and (
            python := Path(found).parent.parent / "python.exe").is_file():     # Anaconda's pytest.exe is of a kind that Windows starts in no sandbox
        args = cmd = [str(python), "-m", *cmd]
        cmd_str = " ".join(cmd)
    if os.name == "nt" and (windows_box or not boxed) and (found := shutil.which(cmd[0])) and found.lower().endswith((".cmd", ".bat")):      # npm is npm.cmd, which only its full name starts
        if any(c in arg for arg in cmd[1:] for c in '&|<>^%!"\r\n'):
            return "Error: this target has a character that cmd.exe reads as a command. Use bash for it."
        args = [found, *cmd[1:]]
    env = dict(os.environ) | extra
    if boxed:
        try:
            prep = ws.sandbox.prepare("", ws.root, argv=args, extra_env=extra) if windows_box else ws.sandbox.prepare(shlex.join(["env", *(f"{k}={v}" for k, v in extra.items()), *cmd]), ws.root)
        except SandboxUnavailable as exc:
            return f"Error: {exc}"
        args, env = prep.args, prep.env
    elif ws.sandbox is not None:
        env = scrub_env(env)
    note = ""
    if not elsewhere and not windows_box:       # that one has a temp folder of its own
        env, note = _local._with_pytest_room(env)

    ws.killed = False
    try:
        proc, job = processes.start(args, cwd=str(ws.root), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError as exc:
        return f"Error: test runner not found ({exc}). Command was: {cmd_str}"
    except Exception as exc:
        return f"Error running tests ({type(exc).__name__}: {exc})"
    ws.proc = proc                              # so /stop can end it
    try:
        out, err = proc.communicate(timeout=max(5, int(timeout)))
    except subprocess.TimeoutExpired:
        _local._kill_tree(proc, job=job)        # the tests too, not only the `uv` or `npm` that started them
        job = None
        return f"[run_tests · TIMEOUT after {timeout}s] cmd: {cmd_str}\nNarrow with `target='tests/test_x.py'` or `fail_fast=True`."
    finally:
        ws.proc = None
        if job:
            processes.release(proc, job)

    combined = ((out or "") + ("\n" + err if err else "")).strip()
    if ws.killed:
        return f"[run_tests · STOPPED by the user] cmd: {cmd_str}\n" + "\n".join(combined.splitlines()[-20:])
    if elsewhere and proc.returncode and ("No module named pytest" in combined or proc.returncode in (126, 127)):
        return (f"Error: the tests did not run. The {ws.sandbox.active_backend} sandbox"
                + (f" uses the image {ws.sandbox.docker_image}, which" if ws.sandbox.in_container else "")
                + f" has no test runner for this project ({cmd_str}). Don't try to install it there: ask the user to run "
                  "/sandbox os to test on this PC, or /sandbox image <an image with the project's packages>.\n"
                + "\n".join(combined.splitlines()[-5:]))
    if kind == "pytest":
        digest = format_pytest_digest(combined, runner_cmd=cmd_str, exit_code=proc.returncode)
        if proc.returncode != 0 and "ModuleNotFoundError:" in combined:
            digest += (
                f"\n[swax env hint: run_tests ran `{cmd[0]}`. If you ran `pip install` in another Python, "
                f"install into this interpreter (`\"{sys.executable}\" -m pip install ...`), create a project `.venv`, "
                "or use already-installed / stdlib modules.]"
            )
        return f"{digest}\n[{note}]" if note else digest

    status = "PASS" if proc.returncode == 0 else f"FAIL (exit {proc.returncode})"
    tail = "\n".join(combined.splitlines()[-60:])
    return f"[run_tests · {status}] cmd: {cmd_str}\n{tail}".strip()
