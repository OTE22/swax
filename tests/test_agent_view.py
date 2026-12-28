"""Comprehensive tests for Agent View (`swax agents`, `/view`, `/bg`, `swax --bg`)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import bg_agents
from swarm.cli import agent_view
from swarm.cli.app import parse_args
from swarm.cli.runner import Runner

PROJECT = Path(__file__).resolve().parents[1]


def scripted_model(responses: list[ModelResponse], *, gate: asyncio.Event | None = None) -> FunctionModel:
    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        resp = responses[min(idx, len(responses) - 1)]
        idx += 1
        return resp

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if gate is not None:
            await gate.wait()
        return _next(messages, info)

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        if gate is not None:
            await gate.wait()
        resp = _next(messages, info)
        for i, part in enumerate(resp.parts):
            if isinstance(part, TextPart) and part.content:
                yield part.content
            elif isinstance(part, ToolCallPart):
                args = part.args if isinstance(part.args, str) else json.dumps(part.args or {})
                yield {i: DeltaToolCall(name=part.tool_name, json_args=args, tool_call_id=part.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


@pytest.fixture(autouse=True)
def _isolate_swax_home(tmp_path, monkeypatch):
    home = tmp_path / "_swax_home"
    home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    yield


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@swax.dev"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Swax Test"], cwd=root, check=True)
    (root / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)


# ------------------------------------------------ Background Agent Registry & Worker


def test_bg_agent_execute_reconcile_and_prune(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()

    # Create a record and execute it offline via execute_worker
    rec = bg_agents.BgAgentRecord(
        agent_id="bg-test01",
        prompt="Summarize project",
        root=str(proj),
        model="test",
        status="working",
        started_at=time.time(),
    )
    bg_agents.save_record(rec)

    done = asyncio.run(bg_agents.execute_worker(
        "bg-test01",
        model_override=scripted_model([ModelResponse(parts=[TextPart("Project summary ready.")])]),
    ))
    assert done.status == "done"
    assert done.answer == "Project summary ready."
    assert done.finished_at > 0
    assert "Project summary ready." in bg_agents.read_log("bg-test01")

    # Dead-PID reconciliation: a stale 'working' record with dead PID transitions to 'stopped'
    stale = bg_agents.BgAgentRecord(
        agent_id="bg-dead02",
        prompt="Interrupted work",
        root=str(proj),
        status="working",
        pid=99999999,
        started_at=time.time() - 60,
    )
    bg_agents.save_record(stale)
    reconciled = bg_agents.load_record("bg-dead02", reconcile=True)
    assert reconciled is not None and reconciled.status == "stopped"

    # Prune cleans up both finished/stopped records
    pruned = bg_agents.prune_records()
    assert pruned == 2
    assert bg_agents.list_records() == []


def test_bg_agent_auto_worktree_in_git_repo(tmp_path, monkeypatch):
    proj = tmp_path / "repo"
    proj.mkdir()
    _init_git_repo(proj)

    # Intercept only the detached worker Popen while letting `git worktree add` run for real
    launched_cmds: list[list[str]] = []
    real_popen = subprocess.Popen

    class FakeWorkerPopen:
        pid = os.getpid()

        def __init__(self, cmd, **kwargs):
            launched_cmds.append(cmd)

    def selective_popen(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "swarm.bg_agents" in cmd:
            return FakeWorkerPopen(cmd, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", selective_popen)

    rec = bg_agents.launch_detached("Fix flaky auth test", root=proj, model="test", worktree="auto")
    assert rec.worktree is True
    assert rec.branch == f"swax/{rec.agent_id}"
    assert Path(rec.root).is_dir()
    assert ".agent" in Path(rec.root).parts and "worktrees" in Path(rec.root).parts
    assert launched_cmds and "--run" in launched_cmds[0] and rec.agent_id in launched_cmds[0]

    # With worktree=False, runs directly in proj
    rec_plain = bg_agents.launch_detached("Read only", root=proj, model="test", worktree=False)
    assert rec_plain.worktree is False
    assert rec_plain.branch == ""
    assert Path(rec_plain.root) == proj.resolve()


# ------------------------------------------------ Agent View Grouping, Snapshot & Interactive TUI


def test_agent_view_priority_grouping_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = Runner(scripted_model([ModelResponse(parts=[TextPart("ok")])]))
    try:
        # Add a finished detached background record
        bg_agents.save_record(bg_agents.BgAgentRecord(
            agent_id="bg-done99",
            prompt="Audit routes",
            root=str(tmp_path),
            worktree=True,
            branch="swax/bg-done99",
            model="super-vl",
            status="done",
            answer="Found 12 routes, all guarded.",
            steps=3,
        ))

        # Inject a pending permission on main so main floats to Needs Input!
        fut = runner.loop.create_future()
        fake_req = SimpleNamespace(
            req_id="req123",
            tool="bash",
            assessment=SimpleNamespace(target="pytest -q", category="exec", suggested_rule="bash:pytest*"),
            reason="exec tool requires approval",
        )
        runner.permissions.prompter.pending["req123"] = (fake_req, fut)

        # Spawn an idle helper too
        runner.spawn("worker1", scripted_model([ModelResponse(parts=[TextPart("hi")])]), worktree=False)

        items = agent_view.collect_items(runner)
        counts = agent_view.counts_by_bucket(items)
        assert counts["needs_input"] == 1
        assert items[0].id == "main"
        assert items[0].bucket == "needs_input"
        assert items[0].pending_req_id == "req123"
        assert any(it.id == "bg-done99" and it.bucket == "completed" and it.branch == "swax/bg-done99" for it in items)
        assert any(it.id == "worker1" and it.source == "hub" for it in items)

        snap = agent_view.render_snapshot(items)
        assert "1 needs input" in snap
        assert "Needs Input (1)" in snap
        assert "bg-done99" in snap
        assert "Found 12 routes" in snap
    finally:
        runner.close()


def test_interactive_agent_view_approve_dispatch_and_attach(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    runner = Runner(scripted_model([ModelResponse(parts=[TextPart("ok")])]))
    try:
        fut = runner.loop.create_future()
        fake_req = SimpleNamespace(
            req_id="req-ok",
            tool="bash",
            assessment=SimpleNamespace(target="pytest", category="exec", suggested_rule="bash:pytest*"),
            reason="needs approval",
        )
        runner.permissions.prompter.pending["req-ok"] = (fake_req, fut)

        dispatched: list[str] = []

        def fake_dispatch(text: str) -> str:
            dispatched.append(text)
            return f"Dispatched: {text}"

        # Drive Agent View: press 'y' (approve pending), 'd' + "check logs" + Enter (dispatch), then Enter (attach)!
        with create_pipe_input() as pipe:
            pipe.send_text("ydcheck logs\r\r")
            res = agent_view.open_agent_view(runner, dispatch_cb=fake_dispatch, input=pipe, output=DummyOutput())

        assert fut.done() and fut.result().action == "allow_once"
        assert dispatched == ["check logs"]
        assert res is not None and res["action"] == "attach"
        assert res["item"].id == "main"

        # Pressing 'q' detaches cleanly (returns None)
        with create_pipe_input() as pipe:
            pipe.send_text("q")
            res_detach = agent_view.open_agent_view(runner, input=pipe, output=DummyOutput())
        assert res_detach is None
    finally:
        runner.close()


# ------------------------------------------------ CLI Flags & Standalone `swax agents`


def test_cli_flags_and_standalone_swax_agents_snapshot(tmp_path):
    args_bg = parse_args(["--bg", "Fix flaky test", "--no-worktree", "--agent", "explore"])
    assert args_bg.bg_prompt == "Fix flaky test"
    assert args_bg.no_worktree is True
    assert args_bg.agent == "explore"

    args_view = parse_args(["agents"])
    assert args_view.model == "agents"

    bg_agents.save_record(bg_agents.BgAgentRecord(
        agent_id="bg-cli01",
        prompt="Run audit",
        root=str(tmp_path),
        status="done",
        answer="All clear.",
    ))
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "PYTHONIOENCODING": "utf-8",
        "INCLUDE_HOME_SKILLS": "0",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "swarm", "agents"],
        cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "swax Agent View" in proc.stdout
    assert "bg-cli01" in proc.stdout
    assert "All clear." in proc.stdout
