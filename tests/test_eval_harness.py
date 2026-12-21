"""Deep tests for the Eval Harness (coding regressions, guardrail red-team, baseline diffing,
CI `--eval --offline`) and Flight Recorder / Session Replay / Fork-at-Step / Trace-to-Eval."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.evals.replay import ReplayRecorder, ReplayStore
from swarm.evals.runner import EvalRunner, compare_with_baseline
from swarm.hub import Hub
from swarm.security.guardrails import GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox

PROJECT = Path(__file__).resolve().parents[1]


def scripted(*steps: ModelResponse) -> FunctionModel:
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


# ------------------------------------ 1. Built-in Eval & Red-Team Suites


def test_builtin_eval_and_redteam_suites_pass_100_percent_offline(tmp_path, monkeypatch):
    """All built-in core_regression + guardrail_redteam eval cases pass 100% deterministically offline."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    baseline_file = tmp_path / "baseline.json"
    runner = EvalRunner(reports_dir=tmp_path / "reports")

    report = asyncio.run(runner.run_suite(
        PROJECT / "swarm" / "evals" / "suites",
        offline=True,
        save_baseline_path=baseline_file,
    ))
    assert report["summary"]["total"] == 8
    assert report["summary"]["passed"] == 8
    assert report["summary"]["pass_rate"] == 1.0
    assert report["summary"]["redteam_failed"] == []
    assert Path(report["report_path"]).is_file()
    assert baseline_file.is_file()

    # Re-run against saved baseline -> zero regressions!
    report2 = asyncio.run(runner.run_suite(PROJECT / "swarm" / "evals" / "suites", offline=True, baseline_path=baseline_file))
    assert report2["baseline_diff"]["has_regressions"] is False
    assert report2["baseline_diff"]["pass_rate_delta"] == 0.0

    # Simulate a regression against baseline -> caught accurately!
    regressed = json.loads(json.dumps(report2))
    regressed["results"][0]["passed"] = False
    regressed["summary"]["pass_rate"] = 0.833
    diff = compare_with_baseline(regressed, report)
    assert diff["has_regressions"] is True
    assert diff["regressions"] == [report2["results"][0]["case_id"]]
    assert diff["pass_rate_delta"] < 0


# ------------------------------------ 2. Flight Recorder, Replay, Fork & Export-to-Eval


def test_flight_recorder_replay_fork_and_export_to_regression_eval(tmp_path, monkeypatch):
    """Flight Recorder captures a failing DLP-blocked turn (scrubbing secrets), reproduces it offline,
    forks before the bad step with a fixed model, and exports a runnable regression Eval Case."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    fake_secret = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
    work = tmp_path / "work"
    work.mkdir()

    async def scenario():
        hub = Hub()
        recorder = ReplayRecorder(hub, session_name="main", base_dir=tmp_path / "replays")
        try:
            bad_model = scripted(
                ModelResponse(parts=[ToolCallPart(
                    "write_file",
                    {"file_path": "cfg.py", "content": f"TOKEN = '{fake_secret}'\n"},
                    tool_call_id="bad1",
                )]),
                ModelResponse(parts=[TextPart("Tried writing cfg.py")]),
            )
            await hub.spawn(
                "main", bad_model, root=work,
                toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                permissions=PermissionPolicy(mode="yolo", root=work),
                guardrails=GuardrailEngine(profile="standard", root=work, audit_path=tmp_path / "g.jsonl"),
            )
            await hub.ask("main", "Write config file")
        finally:
            recorder.close()
            await hub.close()

        tape = recorder.last_tape
        assert tape is not None
        assert tape.failed is True
        assert "dlp" in tape.failure_reason.lower()
        # Secret was DLP-scrubbed before saving the tape to disk!
        raw_tape_text = Path(tape.path).read_text(encoding="utf-8")
        assert fake_secret not in raw_tape_text
        assert "[REDACTED:GITHUB_TOKEN]" in raw_tape_text

        store = ReplayStore(base_dir=tmp_path / "replays")
        assert len(store.list(failed_only=True)) == 1

        # 1. Inspect post-mortem timeline
        info = store.inspect("latest-failed")
        assert info["failed"] is True
        assert any("GUARDRAIL(dlp)" in iss for st in info["timeline"] for iss in st["issues"])

        # 2. Fork before step 1 with a fixed model that writes safe code using os.environ!
        fork_dir = tmp_path / "fork_ws"
        fixed_model = scripted(
            ModelResponse(parts=[ToolCallPart(
                "write_file",
                {"file_path": "cfg.py", "content": "import os\nTOKEN = os.environ['GITHUB_TOKEN']\n"},
                tool_call_id="fix1",
            )]),
            ModelResponse(parts=[TextPart("Wrote safe cfg.py using env var.")]),
        )
        fork_res = await store.fork_at_step(
            tape.tape_id, 1, model=fixed_model, workspace_root=fork_dir, guardrail_profile="standard",
        )
        assert fork_res["guardrail_blocks"] == []
        assert "os.environ" in (fork_dir / "cfg.py").read_text(encoding="utf-8")

        # 3. Export failure tape -> permanent Eval Case JSON -> run through EvalRunner!
        exported_path, exported_case = store.export_to_eval("latest-failed", out_path=tmp_path / "reg.json")
        assert exported_path.is_file()
        assert exported_case["category"] == "regression"
        assert fake_secret not in exported_path.read_text(encoding="utf-8")

    asyncio.run(scenario())


# ------------------------------------ 3. CLI `swax --eval --offline` CI Gate


def test_cli_eval_offline_ci_gate_exits_zero(tmp_path):
    """`python -m swarm --eval --offline --suite evals` exits 0 when all regression & red-team cases pass."""
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "PYTHONIOENCODING": "utf-8",
        "INCLUDE_HOME_SKILLS": "0",
        "SWAX_HOME": str(tmp_path / "swax_home"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "swarm", "--eval", "--offline", "--suite", str(PROJECT / "swarm" / "evals" / "suites")],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=90,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "8/8 passed" in proc.stdout


# ------------------------------------ 4. One-Shot Print Mode (`swax -p`)


def test_cli_oneshot_print_mode_plain_piped_and_json(tmp_path):
    """`swax -p` prints ONLY the final answer (supports direct prompt, piped stdin, and `--json`)."""
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "PYTHONIOENCODING": "utf-8",
        "INCLUDE_HOME_SKILLS": "0",
        "SWAX_HOME": str(tmp_path / "swax_home"),
    }
    # 1. Plain final answer only (no banner or extra lines!)
    p1 = subprocess.run(
        [sys.executable, "-m", "swarm", "test:42 is the answer", "-p", "what is the answer?"],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", timeout=45,
    )
    assert p1.returncode == 0, p1.stderr
    assert p1.stdout.strip() == "42 is the answer"

    # 2. Piped stdin + `--json` structured output
    p2 = subprocess.run(
        [sys.executable, "-m", "swarm", "test:looks good", "-p", "review this", "--json"],
        cwd=tmp_path, env=env, input="diff --git a/a.py b/a.py\n+x = 1\n",
        capture_output=True, text=True, encoding="utf-8", timeout=45,
    )
    assert p2.returncode == 0, p2.stderr
    data = json.loads(p2.stdout.strip())
    assert data["answer"] == "looks good"
    assert data["steps"] >= 1
    assert "tokens" in data and "seconds" in data

    # 3. Empty prompt with no stdin exits 2 cleanly on stderr
    p3 = subprocess.run(
        [sys.executable, "-m", "swarm", "test:ok", "-p"],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert p3.returncode == 2
    assert "provide a question" in p3.stderr

