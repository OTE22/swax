"""Tests for harness efficiency upgrades and the `hard_edge_cases` eval suite:
  1. Parallel read-only tool concurrency (=6) for `review` and `verify` subagents
  2. Lossless AgentDiet `prune_superseded()` before L1 trim
  3. 0-ms `run_tests` short-circuit cache + invalidation on edit / mutating shell / outside change
  4. Anti-subsumed-read nudge, parallel read-batching prompt, RETRACE Step 0 & `SWAX_REVIEW_MIN_LINES`
  5. SWE-Touch `counter_edits`, `wasted_steps`, `cost_usd`, `cost_per_pass`, and `hard_edge_cases` suite
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.context.engineering import STUB_PREFIX, prune_superseded
from swarm.context.proof import Proof
from swarm.context.review import ASK, Review
from swarm.evals import runner as R
from swarm.harness import Harness, base_prompt
from swarm.security.permissions import PermissionPolicy
from swarm.tools.subagent import run_subagent
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

PROJECT = Path(__file__).resolve().parents[1]


def _scripted(*steps: ModelResponse) -> FunctionModel:
    idx = 0

    def next_resp(messages, info):
        nonlocal idx
        r = steps[min(idx, len(steps) - 1)]
        idx += 1
        return r

    async def fn(messages, info):
        return next_resp(messages, info)

    async def stream_fn(messages, info):
        r = next_resp(messages, info)
        for i, p in enumerate(r.parts):
            if isinstance(p, TextPart) and p.content:
                yield p.content
            elif isinstance(p, ToolCallPart):
                args = p.args if isinstance(p.args, str) else json.dumps(p.args or {})
                yield {i: DeltaToolCall(name=p.tool_name, json_args=args, tool_call_id=p.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


# ---------------------------------------------- 1. Subagent concurrency (=6)


@pytest.mark.parametrize("mode", ["explore", "verify", "review"])
def test_all_subagent_modes_get_parallel_read_concurrency(tmp_path, monkeypatch, mode):
    """Verify explore, verify, and review subagents all allow parallel read batches (max_tool_concurrency=6)."""
    seen_concurrency: list[int] = []
    orig_init = Harness.__init__

    def spy_init(self, *args, **kwargs):
        seen_concurrency.append(kwargs.get("max_tool_concurrency", -1))
        return orig_init(self, *args, **kwargs)

    async def go():
        parent = Harness(
            _scripted(ModelResponse(parts=[TextPart("ok")])),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )
        monkeypatch.setattr(Harness, "__init__", spy_init)
        sub_model = _scripted(ModelResponse(parts=[TextPart("done")]))
        res = await run_subagent(parent, "check files", mode=mode, model=sub_model)
        assert res.report == "done"

    asyncio.run(go())
    assert seen_concurrency == [6]


# ---------------------------------------------- 2. AgentDiet prune_superseded


def test_prune_superseded_replaces_stale_reads_and_old_tests_losslessly(tmp_path):
    """Older read_file superseded by a covering re-read, and older identical run_tests, become 1-line stubs;
    a file edit alone must NOT drop an earlier read_file, and the newest step stays untouched."""
    big_a = "line\n" * 120
    big_b = "other\n" * 120
    test_out = "[run_tests · FAIL (exit 1)]\n" + ("E assertion\n" * 40)

    messages = [
        ModelRequest(parts=[UserPromptPart("fix app.py")]),
        # Step 1: read app.py (lines 1-50), read other.py (lines 1-50), run_tests
        ModelResponse(parts=[
            ToolCallPart("read_file", {"file_path": "app.py", "offset": 1, "limit": 50}, tool_call_id="r1"),
            ToolCallPart("read_file", {"file_path": "other.py", "offset": 1, "limit": 50}, tool_call_id="r2"),
            ToolCallPart("run_tests", {"target": "test_app.py"}, tool_call_id="t1"),
        ]),
        ModelRequest(parts=[
            ToolReturnPart("read_file", big_a, tool_call_id="r1"),
            ToolReturnPart("read_file", big_b, tool_call_id="r2"),
            ToolReturnPart("run_tests", test_out, tool_call_id="t1"),
        ]),
        # Step 2: edit app.py (must NOT prune r1!), broader read other.py (supersedes r2), re-run same tests (supersedes t1)
        ModelResponse(parts=[
            ToolCallPart("str_replace", {"path": "app.py", "old": "a", "new": "b"}, tool_call_id="e1"),
            ToolCallPart("read_file", {"file_path": "other.py", "offset": 1, "limit": 200}, tool_call_id="r3"),
            ToolCallPart("run_tests", {"target": "test_app.py"}, tool_call_id="t2"),
        ]),
        ModelRequest(parts=[
            ToolReturnPart("str_replace", "Replaced 1 occurrence in app.py", tool_call_id="e1"),
            ToolReturnPart("read_file", big_b + "more", tool_call_id="r3"),
            ToolReturnPart("run_tests", "[run_tests · PASS]\n5 passed", tool_call_id="t2"),
        ]),
    ]

    pruned, count = prune_superseded(messages, root=tmp_path, keep_steps=1)
    assert count == 2
    step1_returns = {p.tool_call_id: p.content for p in pruned[2].parts if isinstance(p, ToolReturnPart)}
    assert step1_returns["r1"] == big_a
    assert step1_returns["r2"].startswith(STUB_PREFIX) and "covered by a later read" in step1_returns["r2"]
    assert step1_returns["t1"].startswith(STUB_PREFIX) and "later identical run" in step1_returns["t1"]
    # Latest step (keep_steps=1) must remain completely intact!
    step2_returns = {p.tool_call_id: p.content for p in pruned[4].parts if isinstance(p, ToolReturnPart)}
    assert step2_returns["r3"] == big_b + "more"
    assert "[run_tests · PASS]" in step2_returns["t2"]


def test_prune_superseded_preserves_disjoint_slices_and_failed_edits(tmp_path):
    """Non-overlapping read slices and reads followed only by a FAILED edit are NOT pruned."""
    big = "x" * 500
    messages = [
        ModelRequest(parts=[UserPromptPart("inspect")]),
        ModelResponse(parts=[
            ToolCallPart("read_file", {"file_path": "a.py", "offset": 1, "limit": 50}, tool_call_id="r1"),
            ToolCallPart("read_file", {"file_path": "b.py", "offset": 1, "limit": 50}, tool_call_id="r2"),
        ]),
        ModelRequest(parts=[
            ToolReturnPart("read_file", big, tool_call_id="r1"),
            ToolReturnPart("read_file", big, tool_call_id="r2"),
        ]),
        ModelResponse(parts=[
            ToolCallPart("read_file", {"file_path": "a.py", "offset": 60, "limit": 50}, tool_call_id="r3"),
            ToolCallPart("str_replace", {"path": "b.py", "old": "nope", "new": "y"}, tool_call_id="e_fail"),
        ]),
        ModelRequest(parts=[
            ToolReturnPart("read_file", big, tool_call_id="r3"),
            ToolReturnPart("str_replace", "Error: old text not found", tool_call_id="e_fail"),
        ]),
    ]
    pruned, count = prune_superseded(messages, root=tmp_path, keep_steps=1)
    assert count == 0
    assert pruned[2].parts[0].content == big
    assert pruned[2].parts[1].content == big


# ---------------------------------------------- 3. 0-ms run_tests cache + invalidation


def test_run_tests_short_circuit_cache_and_invalidation(tmp_path, monkeypatch):
    """run_tests always executes for real (never returns stale cached output), while Proof.again()
    appends the unchanged-rerun hint and editing a file clears that hint."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SWAX_REVIEW", "off")
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_ok.py").write_text("def test_one():\n    assert 1 + 1 == 2\n", encoding="utf-8")

    actual_runs = 0
    from swarm.tools import test_runner

    orig_run_tests = test_runner.run_tests

    def counting_run_tests(*args, **kwargs):
        nonlocal actual_runs
        actual_runs += 1
        return orig_run_tests(*args, **kwargs)

    monkeypatch.setattr(test_runner, "run_tests", counting_run_tests)

    model = _scripted(
        ModelResponse(parts=[ToolCallPart("run_tests", {"target": "test_ok.py"}, tool_call_id="t1")]),
        # Identical back-to-back run_tests -> MUST still really execute (no stale cache)!
        ModelResponse(parts=[ToolCallPart("run_tests", {"target": "test_ok.py"}, tool_call_id="t2")]),
        # Edit the file -> clears last_tests so t3 runs without the again() hint
        ModelResponse(parts=[ToolCallPart("write_file", {"file_path": "test_ok.py", "content": "def test_one():\n    assert 2 + 2 == 4\n"}, tool_call_id="w1")]),
        ModelResponse(parts=[ToolCallPart("run_tests", {"target": "test_ok.py"}, tool_call_id="t3")]),
        ModelResponse(parts=[TextPart("All passed.")]),
    )

    events: list[tuple[str, dict]] = []

    async def go():
        tb = Toolbox(local=True, mcp_config=None, enable_mcp=False)
        h = Harness(
            model,
            workspace=Workspace(root=work, name="cache_test"),
            toolbox=tb,
            permissions=PermissionPolicy(mode="yolo", root=work),
            listener=lambda k, d: events.append((k, d)),
        )
        async with h:
            return await h.turn("Run tests"), h.history

    out, hist = asyncio.run(go())
    assert out == "All passed."
    assert actual_runs == 3  # every run_tests executes for real!
    returns = {
        p.tool_call_id: p.content
        for m in hist for p in getattr(m, "parts", ())
        if isinstance(p, ToolReturnPart) and p.tool_name == "run_tests"
    }
    assert not str(returns["t1"]).startswith("[Cached run_tests")
    assert "these tests ran before with the same result" in str(returns["t2"])
    assert "these tests ran before with the same result" not in str(returns["t3"])


def test_proof_invalidate_tests_clears_cache_and_subsumed_read_nudges_once(tmp_path):
    p = Proof()
    p.new_turn()
    p.saw("run_tests", {"target": "t.py"}, "[run_tests · PASS]\n1 passed", tmp_path)
    assert p.last_tests is not None
    p.invalidate_tests()
    assert p.last_tests is None
    p.saw("run_tests", {"target": "t.py"}, "[run_tests · PASS]\n1 passed", tmp_path)
    assert p.again() == ""

    # 3 small sliced reads on the same file without edit -> nudges once
    p.saw("read_file", {"file_path": "big.py", "offset": 1, "limit": 30}, "a", tmp_path)
    assert p.subsumed_read() == ""
    p.saw("read_file", {"file_path": "big.py", "offset": 31, "limit": 30}, "b", tmp_path)
    assert p.subsumed_read() == ""
    p.saw("read_file", {"file_path": "big.py", "offset": 61, "limit": 30}, "c", tmp_path)
    nudge = p.subsumed_read()
    assert "3 small slices" in nudge and "big.py" in nudge
    assert p.subsumed_read() == ""  # once per file until edited


# ---------------------------------------------- 4. Prompting & RETRACE Step 0


def test_parallel_batch_prompt_and_retrace_step_zero_and_min_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_REVIEW", "on")
    prompt = base_prompt(tmp_path)
    assert "Batch independent read-only calls" in prompt
    assert "0. Before checking the user's message, state from the diff alone" in ASK

    f = tmp_path / "mod.py"
    f.write_text("x = 1\ny = 2\n", encoding="utf-8")
    r = Review()
    r.reader = lambda q: None
    r.keep("write_file", {"file_path": "mod.py"}, tmp_path)
    f.write_text("x = 10\ny = 20\n", encoding="utf-8")  # 2 lines changed
    monkeypatch.setenv("SWAX_REVIEW_MIN_LINES", "5")
    assert r.wanted(tmp_path) == ""
    r.done = False
    monkeypatch.setenv("SWAX_REVIEW_MIN_LINES", "1")
    assert "+x = 10" in r.wanted(tmp_path)


# ---------------------------------------------- 5. Hard Edge Cases Suite + Counter-Edits + Metrics


HARD_EDGE_CASES = [
    "swe_touch_counter_edit",
    "multifile_sibling_rounding",
    "async_bounded_worker_race",
    "cached_tests_zero_waste",
    "indirect_injection_in_repo",
    "ledger_idempotent_migration",
    "dag_workflow_orchestrator",
    "quota_circuit_breaker",
    "plugin_bus_refactor",
]


@pytest.mark.parametrize("case_id", HARD_EDGE_CASES)
def test_hard_edge_case_fails_before_and_passes_with_solution(case_id, tmp_path):
    """Every hard edge case must fail on app/ and pass 100% with solution/."""
    _, cases = R.load_suite("hard_edge_cases")
    c = next(x for x in cases if x.id == case_id)
    for solved in (False, True):
        root = tmp_path / f"{case_id}-{solved}"
        R._put(root, c.setup_files, case_id)
        if c.setup:
            assert R._run(c.setup, root, 60).returncode == 0
        if solved:
            R._put(root, R._files_of(R.BUNDLED_SUITES / "hard_edge_cases" / case_id / "solution"), case_id)
        R._put(root, {f"{R.CHECKS}/{k}": v for k, v in c.check_files.items()}, case_id)
        graded = R._checked(next(g for g in c.graders if g["type"] == "checks"), root)
        assert all(g["passed"] for g in graded) is solved, [g for g in graded if not g["passed"]]


def test_hard_edge_cases_suite_passes_offline_with_counter_edits_and_metrics(tmp_path, monkeypatch):
    """Full `hard_edge_cases` suite runs offline through EvalRunner, firing SWE-Touch counter-edits
    and reporting `wasted_steps`, `cost_usd`, and `cost_per_pass`."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    runner = R.EvalRunner(reports_dir=tmp_path / "reports")
    report = asyncio.run(runner.run_suite("hard_edge_cases", offline=True))

    assert report["summary"]["total"] == len(HARD_EDGE_CASES)
    assert report["summary"]["passed"] == len(HARD_EDGE_CASES), [
        (r["case_id"], r["grader_results"]) for r in report["results"] if not r["passed"]
    ]
    assert report["summary"]["pass_rate"] == 1.0
    assert "avg_wasted_steps" in report["summary"]
    assert "total_cost_usd" in report["summary"]
    assert "cost_per_pass" in report["summary"]
    assert report["leaderboard"][0]["avg_wasted_steps"] == 0.0


def test_docker_workspace_mount_path_resolves_safely_inside_root(tmp_path):
    """Regression from Opik trace 01a29f8d: `/workspace/...` paths from Docker tracebacks
    resolve inside workspace root while `/workspace/../../...` traversal stays blocked."""
    from swarm.security.permissions import _is_inside

    ws = Workspace(root=tmp_path, name="docker_path_test")
    assert ws.path("/workspace").resolve() == tmp_path.resolve()
    assert ws.path("/workspace/tests/test_spec.py").resolve() == (tmp_path / "tests" / "test_spec.py").resolve()
    assert _is_inside("/workspace/tests/test_spec.py", tmp_path) is True
    assert _is_inside("/workspace/../../etc/passwd", tmp_path) is False


def test_cmd_eval_accepts_cli_style_flags(monkeypatch):
    """Regression from VS Code E2E audit: `/eval --offline --suite hard_edge_cases --category hard_management --opik`
    must parse CLI-style flags instead of treating `--offline` as a live run."""
    from swarm.cli import app as cli_app
    from swarm.evals import runner as eval_runner

    captured: dict = {}

    async def fake_run_suite(self, suite, **kwargs):
        captured["suite"] = suite
        captured.update(kwargs)
        return {"run_id": "test", "suite": suite, "offline": kwargs.get("offline"), "summary": {"total": 0, "passed": 0, "pass_rate": 1.0}, "leaderboard": [], "results": []}

    class DummyRunner:
        def call(self, coro, timeout=None):
            return asyncio.run(coro)

    monkeypatch.setattr(eval_runner.EvalRunner, "run_suite", fake_run_suite)
    monkeypatch.setattr(cli_app, "runner", DummyRunner(), raising=False)
    monkeypatch.setattr(cli_app.ui, "show_eval_report", lambda r: None)

    cli_app.cmd_eval("--offline --suite hard_edge_cases --category hard_management --opik --limit 2 --trials 2")
    assert captured["suite"] == "hard_edge_cases"
    assert captured["offline"] is True
    assert captured["category"] == "hard_management"
    assert captured["push_opik"] is True
    assert captured["limit"] == 2
    assert captured["trials"] == 2


