"""Smart `run_tests` tool with automatic virtualenv/runner detection and structured pytest failure parsing.

Solves the two biggest failure modes of coding agents running tests:
  1. Running the wrong Python/pytest (e.g. conda base instead of the project's `.venv`).
  2. Losing the actual `file:line` and `E   AssertionError` details inside huge test logs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from swarm import workspace
from swarm.tools import local as _local

_PYTEST_HEADER_RE = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}$")
_PYTEST_LOC_RE = re.compile(r"^([^\s:]+\.py):(\d+):(?:\s+in\s+(\S+))?")
_PYTEST_SUMMARY_RE = re.compile(r"={3,}\s+(.+?in\s+[\d.]+s.*?)\s+={3,}")


def detect_test_runner(root: Path, *, which_fn=shutil.which) -> tuple[str, list[str]]:
    """Detect the best test runner for `root`. Returns `(kind, base_cmd)`."""
    root = Path(root).resolve()

    # 1. Python project virtualenv pytest (highest priority — avoids conda/system Python mismatch!)
    venv_candidates = [
        root / ".venv" / "Scripts" / "pytest.exe",
        root / ".venv" / "bin" / "pytest",
        root / "venv" / "Scripts" / "pytest.exe",
        root / "venv" / "bin" / "pytest",
    ]
    for cand in venv_candidates:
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

    # Default fallback to pytest
    if which_fn("pytest"):
        return "pytest", ["pytest"]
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
        if "=== short test summary info ===" in line:
            if current is not None:
                failures.append(current)
                current = None
            section = "summary"
            continue
        m_sum = _PYTEST_SUMMARY_RE.search(line)
        if m_sum:
            summary = m_sum.group(1).strip()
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
        cmd.append(target.strip())

    cmd_str = " ".join(cmd)
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    # No .pyc: an edit made within the same second that keeps the file size would otherwise
    # be hidden behind the bytecode cached by the previous run.
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if ws.sandbox is not None:
        from swarm.security.sandbox import scrub_env
        env = scrub_env(env)

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ws.root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(5, int(timeout)),
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return f"[run_tests · TIMEOUT after {timeout}s] cmd: {cmd_str}\nNarrow with `target='tests/test_x.py'` or `fail_fast=True`."
    except FileNotFoundError as exc:
        return f"Error: test runner not found ({exc}). Command was: {cmd_str}"
    except Exception as exc:
        return f"Error running tests ({type(exc).__name__}: {exc})"

    combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    if kind == "pytest":
        return format_pytest_digest(combined, runner_cmd=cmd_str, exit_code=proc.returncode)

    status = "PASS" if proc.returncode == 0 else f"FAIL (exit {proc.returncode})"
    tail = "\n".join(combined.splitlines()[-60:])
    return f"[run_tests · {status}] cmd: {cmd_str}\n{tail}".strip()
