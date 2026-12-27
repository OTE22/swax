"""Tests for pytest intelligence:
1. Traceback-aware `scratch.offload()` preserves pytest FAILURES, file:line, and `E   assert` lines
   even when output exceeds 4 KB.
2. `run_tests` auto-detects project `.venv` pytest / `npm` / `cargo` / `go`.
3. `parse_pytest_failures()` & `format_pytest_digest()` extract exact test name, file:line, and assertion diff.
4. End-to-end `run_tests` on a real temporary pytest suite with a failing test -> fix -> passing re-run (`--lf`).
"""

from __future__ import annotations

import os
import sys

import pytest

from swarm import workspace
from swarm.context import scratch
from swarm.tools import test_runner as tr


def test_scratch_offload_preserves_pytest_failures_in_middle(tmp_path):
    """Large pytest output (>4 KB) keeps FAILED / file:line / E assert lines in the preview."""
    ws = workspace.Workspace(root=tmp_path, name="scratch-pytest")
    noise_top = "\n".join(f"collecting item {i} {'x' * 30} ..." for i in range(100))
    failure_block = "\n".join([
        "================================== FAILURES ===================================",
        "_________________________________ test_divide _________________________________",
        "tests/test_math.py:12: in test_divide",
        "    > assert divide(10, 2) == 5",
        "E   AssertionError: assert 4 == 5",
        "=========================== short test summary info ===========================",
        "FAILED tests/test_math.py::test_divide - AssertionError: assert 4 == 5",
    ])
    noise_bottom = "\n".join(f"cleanup log line {i} {'y' * 30} ..." for i in range(100))
    big_output = f"{noise_top}\n{failure_block}\n{noise_bottom}\n1 failed, 20 passed in 0.42s"
    assert len(big_output.encode("utf-8")) > scratch.OFFLOAD_BYTES

    with workspace.use(ws):
        preview, info = scratch.offload("bash", big_output)
    assert info is not None
    assert "tests/test_math.py:12" in preview
    assert "AssertionError: assert 4 == 5" in preview
    assert "FAILED tests/test_math.py::test_divide" in preview


def test_detect_test_runner_prefers_project_venv_and_ecosystems(tmp_path):
    # 1. Project .venv pytest takes priority over everything
    venv_bin = tmp_path / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    venv_bin.mkdir(parents=True)
    fake_pytest = venv_bin / ("pytest.exe" if sys.platform == "win32" else "pytest")
    fake_pytest.write_text("", encoding="utf-8")
    kind, cmd = tr.detect_test_runner(tmp_path)
    assert kind == "pytest" and cmd == [str(fake_pytest)]

    # 2. Node package.json with test script
    node_dir = tmp_path / "node_app"
    node_dir.mkdir()
    (node_dir / "package.json").write_text('{"scripts": {"test": "vitest"}}', encoding="utf-8")
    kind_n, cmd_n = tr.detect_test_runner(node_dir, which_fn=lambda n: "/usr/bin/npm" if n == "npm" else None)
    assert kind_n == "npm" and cmd_n == ["npm", "test", "--"]

    # 3. Cargo.toml
    rust_dir = tmp_path / "rust_app"
    rust_dir.mkdir()
    (rust_dir / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    kind_r, cmd_r = tr.detect_test_runner(rust_dir, which_fn=lambda n: "/usr/bin/cargo" if n == "cargo" else None)
    assert kind_r == "cargo" and cmd_r == ["cargo", "test"]


def test_parse_and_format_pytest_failures():
    sample = """
================================== FAILURES ===================================
_______________________________ test_discount _________________________________
src/pricing.py:42: in apply_discount
    > return price - pct
E   AssertionError: assert 90 == 80
=========================== short test summary info ===========================
FAILED tests/test_pricing.py::test_discount - AssertionError: assert 90 == 80
========================= 1 failed, 4 passed in 0.12s =========================
"""
    parsed = tr.parse_pytest_failures(sample)
    assert parsed["total_failures"] == 1
    assert parsed["failures"][0]["test"] == "test_discount"
    assert "src/pricing.py:42" in parsed["failures"][0]["locations"]
    assert any("assert 90 == 80" in e for e in parsed["failures"][0]["errors"])

    digest = tr.format_pytest_digest(sample, runner_cmd="pytest -q", exit_code=1)
    assert "[run_tests · FAIL (exit 1)]" in digest
    assert "src/pricing.py:42" in digest
    assert "assert 90 == 80" in digest


def test_run_tests_end_to_end_fail_then_fix_then_pass(tmp_path, monkeypatch):
    """Real pytest run: detects failure with exact file:line, then passes after code fix."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    # Point detect_test_runner directly to current python -m pytest so it works cleanly in any temp folder
    monkeypatch.setattr(tr, "detect_test_runner", lambda root, **kw: ("pytest", [sys.executable, "-m", "pytest"]))
    ws = workspace.Workspace(root=tmp_path, name="e2e-pytest")

    with workspace.use(ws):
        out_fail = tr.run_tests("test_calc.py")
        assert "[run_tests · FAIL" in out_fail
        assert "test_add" in out_fail
        assert "assert -1 == 5" in out_fail

        # Fix the bug and re-run with failed_only=True (--lf)
        (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        out_pass = tr.run_tests(failed_only=True)
        assert "[run_tests · PASS]" in out_pass


@pytest.mark.skipif(os.name != "nt", reason="npm is npm.cmd only on Windows")
def test_npm_is_started_on_windows_and_no_target_becomes_a_command(tmp_path, monkeypatch):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "npm.cmd").write_text("@echo npm ran with %*\n")
    (tmp_path / "package.json").write_text('{"scripts": {"test": "node --test"}}')
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
    with workspace.use(workspace.Workspace(root=tmp_path)):
        assert "npm ran with test -- a.test.js" in tr.run_tests("a.test.js")
        assert "Use bash" in tr.run_tests("a.js&echo gone>x.txt") and not (tmp_path / "x.txt").exists()
