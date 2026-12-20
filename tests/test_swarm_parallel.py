"""Deep tests for Parallel Swarm Fan-Out (`swarm_run`), Worktree Diff/Merge (`merge_agent`),
and Shared Swarm Blackboard (`SwarmBoard` + board tools)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm.hub import Hub, diff_worktree, merge_worktree
from swarm.security.permissions import PermissionPolicy
from swarm.tools.swarm_board import SwarmBoard
from swarm.tools.toolbox import Toolbox

PROJECT = Path(__file__).resolve().parents[1]


def scripted(*steps: ModelResponse, capture_infos: list[AgentInfo] | None = None) -> FunctionModel:
    idx = 0

    def next_resp(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        if capture_infos is not None:
            capture_infos.append(info)
        resp = steps[min(idx, len(steps) - 1)]
        idx += 1
        return resp

    async def fn(messages, info):
        return next_resp(messages, info)

    async def stream_fn(messages, info):
        resp = next_resp(messages, info)
        for i, p in enumerate(resp.parts):
            if isinstance(p, TextPart) and p.content:
                yield p.content
            elif isinstance(p, ToolCallPart):
                args = p.args if isinstance(p.args, str) else json.dumps(p.args or {})
                yield {i: DeltaToolCall(name=p.tool_name, json_args=args, tool_call_id=p.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


def init_git_repo(root: Path) -> None:
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
            cwd=root, check=True, capture_output=True, text=True,
        )

    git("init", "-q", "-b", "main")
    (root / "base.py").write_text("VERSION = 1\n", encoding="utf-8")
    (root / ".gitignore").write_text(".agent/\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "initial commit")


# ------------------------------------ 1. Shared Swarm Blackboard


def test_swarm_board_atomic_claiming_and_sibling_coordination(tmp_path):
    """Parallel agents coordinate via shared SwarmBoard: atomic claims prevent duplicate work & findings propagate."""
    board = SwarmBoard()
    t1 = board.add_task("Audit auth", "check JWT verification")
    t2 = board.add_task("Audit db", "check SQL parameterization")

    # Worker A claims next open -> T1; Worker B claims next open -> T2; Worker C gets None
    c1 = board.claim_task("worker_a")
    c2 = board.claim_task("worker_b")
    c3 = board.claim_task("worker_c")
    assert c1 is not None and c1.task_id == t1.task_id
    assert c2 is not None and c2.task_id == t2.task_id
    assert c3 is None

    # Worker B cannot steal T1 from Worker A
    with pytest.raises(RuntimeError, match="already claimed"):
        board.claim_task("worker_b", t1.task_id)

    board.post_finding("auth", "JWT secret loaded at auth.py:14", author="worker_a")
    board.complete_task(t1.task_id, "No issues found", owner="worker_a")

    summary = board.live_summary()
    assert "2 task(s)" in summary and "1 done" in summary and "1 claimed" in summary
    assert "1 finding(s)" in summary

    md = board.render_markdown()
    assert "JWT secret loaded at auth.py:14" in md
    assert "[x] **T1**" in md

    # Now verify sibling agents in a live Hub share Hub.board via tools + <live_context>
    async def run():
        hub = Hub()
        try:
            a_model = scripted(
                ModelResponse(parts=[ToolCallPart(
                    "board_post_finding", {"topic": "schema", "content": "users table has uuid pk"},
                    tool_call_id="f1",
                )]),
                ModelResponse(parts=[TextPart("posted schema")]),
            )
            b_seen: list[str] = []

            async def b_stream(messages, info):
                b_seen.append(str(messages))
                if len(b_seen) == 1:
                    yield {0: DeltaToolCall(name="board_read", json_args="{}", tool_call_id="r1")}
                else:
                    yield "saw finding"

            b_model = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("x")]), stream_function=b_stream)
            await hub.spawn("a", a_model, root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
            await hub.spawn("b", b_model, root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))

            await hub.ask("a", "post schema")
            out_b = await hub.ask("b", "check board")
            assert out_b == "saw finding"
            # Live context of agent B included the swarm board summary!
            assert "swarm board:" in b_seen[0]
            assert "users table has uuid pk" in b_seen[1]

            # Sandboxed consultant sessions must NOT get board tools
            sandbox_infos: list[AgentInfo] = []
            sb = await hub.spawn(
                "consultant",
                scripted(ModelResponse(parts=[TextPart("hi")]), capture_infos=sandbox_infos),
                root=tmp_path, sandboxed=True,
                toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            )
            await sb.harness.turn("hello")
            assert not any(t.name.startswith("board_") for t in sandbox_infos[0].function_tools)
        finally:
            await hub.close()

    asyncio.run(run())


# ------------------------------------ 2. One-Shot Parallel Fan-Out (`swarm_run`)


def test_swarm_run_executes_workers_truly_in_parallel_and_reports_results(tmp_path):
    """`swarm_run` launches N workers concurrently (verified with an async barrier) in one single coordinator call."""
    async def run():
        hub = Hub()
        started: dict[str, asyncio.Event] = {n: asyncio.Event() for n in ("alpha", "beta", "gamma")}

        def barrier_model(name: str) -> FunctionModel:
            async def stream_fn(messages, info):
                started[name].set()
                # Would deadlock if workers did NOT run concurrently!
                await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started.values())), timeout=5.0)
                yield f"{name} finished concurrently"

            return FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("x")]), stream_function=stream_fn)

        coord_model = scripted(
            ModelResponse(parts=[ToolCallPart(
                "swarm_run",
                {
                    "tasks": [
                        {"name": "alpha", "task": "analyze module A"},
                        {"name": "beta", "task": "analyze module B"},
                        {"name": "gamma", "task": "analyze module C"},
                    ],
                    "worktree": False,
                    "auto_close": True,
                },
                tool_call_id="sw1",
            )]),
            ModelResponse(parts=[TextPart("all 3 parallel workers done")]),
        )

        try:
            await hub.spawn("main", coord_model, root=tmp_path, coordinator=True,
                            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))

            real_spawn = hub.spawn

            async def fake_spawn(name, model_spec, **kw):
                return await real_spawn(
                    name, barrier_model(name),
                    toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False), **kw,
                )

            hub.spawn = fake_spawn  # type: ignore[method-assign]
            answer = await hub.ask("main", "run 3 audits in parallel")
            assert answer == "all 3 parallel workers done"

            # Verify coordinator received all 3 parallel results in its tool return
            tool_rets = [
                p.content for m in hub.sessions["main"].harness.history
                for p in m.parts if isinstance(p, ToolReturnPart) and p.tool_name == "swarm_run"
            ]
            assert len(tool_rets) == 1
            for w in ("alpha", "beta", "gamma"):
                assert f"## {w}" in tool_rets[0]
                assert f"{w} finished concurrently" in tool_rets[0]

            # Ephemeral workers were auto-closed, leaving only main
            assert list(hub.sessions.keys()) == ["main"]
            # Board recorded all 3 completed tasks
            snap = hub.board.snapshot()
            assert len(snap["tasks"]) == 3
            assert all(t["status"] == "done" for t in snap["tasks"])
        finally:
            await hub.close()

    asyncio.run(run())


# ------------------------------------ 3. Parallel Worktree Coding + Diff & Safe Merge


def test_parallel_worktree_coding_diff_merge_and_conflict_abort(tmp_path):
    """Two parallel worktree coders edit disjoint files, merge cleanly (normal + squash), and conflicts abort safely."""
    init_git_repo(tmp_path)

    async def run():
        hub = Hub()
        try:
            api_model = scripted(
                ModelResponse(parts=[ToolCallPart(
                    "write_file", {"file_path": "api.py", "content": "def health(): return 'ok'\n"},
                    tool_call_id="w_api",
                )]),
                ModelResponse(parts=[TextPart("wrote api.py")]),
            )
            test_model = scripted(
                ModelResponse(parts=[ToolCallPart(
                    "write_file", {"file_path": "test_api.py", "content": "assert True\n"},
                    tool_call_id="w_test",
                )]),
                ModelResponse(parts=[TextPart("wrote test_api.py")]),
            )
            perms = PermissionPolicy(mode="yolo", root=tmp_path)
            await hub.spawn("api", api_model, root=tmp_path, worktree=True,
                            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False), permissions=perms)
            await hub.spawn("tests", test_model, root=tmp_path, worktree=True,
                            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False), permissions=perms)

            # Both coders write in parallel in their isolated git worktrees
            await asyncio.gather(hub.ask("api", "create api.py"), hub.ask("tests", "create test_api.py"))

            # Main checkout still has neither file until merged
            assert not (tmp_path / "api.py").exists()
            assert not (tmp_path / "test_api.py").exists()

            # Preview dirty worktree before merging
            preview = diff_worktree(tmp_path, "api")
            assert preview["branch"] == "swax/api"
            assert any("api.py" in d for d in preview["dirty"])

            await hub.close("api")
            await hub.close("tests")

            # Merge `api` (normal merge) and `tests` (squash merge)
            r_api = merge_worktree(tmp_path, "api", squash=False, cleanup=True)
            assert r_api["merged"] is True and r_api["auto_committed"] is True and r_api["cleaned"] is True
            r_tests = merge_worktree(tmp_path, "tests", squash=True, cleanup=True)
            assert r_tests["merged"] is True and r_tests["squash"] is True and r_tests["cleaned"] is True

            assert (tmp_path / "api.py").read_text(encoding="utf-8") == "def health(): return 'ok'\n"
            assert (tmp_path / "test_api.py").read_text(encoding="utf-8") == "assert True\n"

            # Conflict test: two workers modify the SAME line in base.py
            c1_model = scripted(
                ModelResponse(parts=[ToolCallPart(
                    "write_file", {"file_path": "base.py", "content": "VERSION = 100\n"}, tool_call_id="c1",
                )]),
                ModelResponse(parts=[TextPart("v100")]),
            )
            c2_model = scripted(
                ModelResponse(parts=[ToolCallPart(
                    "write_file", {"file_path": "base.py", "content": "VERSION = 200\n"}, tool_call_id="c2",
                )]),
                ModelResponse(parts=[TextPart("v200")]),
            )
            await hub.spawn("c1", c1_model, root=tmp_path, worktree=True,
                            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False), permissions=perms)
            await hub.spawn("c2", c2_model, root=tmp_path, worktree=True,
                            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False), permissions=perms)
            await asyncio.gather(hub.ask("c1", "bump"), hub.ask("c2", "bump"))
            await hub.close()

            assert merge_worktree(tmp_path, "c1")["merged"] is True
            with pytest.raises(RuntimeError, match="Merge conflict"):
                merge_worktree(tmp_path, "c2")
            # Main checkout was aborted cleanly and still has VERSION = 100
            assert (tmp_path / "base.py").read_text(encoding="utf-8") == "VERSION = 100\n"
            st = subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True).stdout
            assert st.strip() == ""
        finally:
            await hub.close()

    asyncio.run(run())


# ------------------------------------ 4. Headless JSONL `swarm_run` & `board_*` ops


def test_headless_swarm_run_and_board_ops(tmp_path):
    """`swax --headless` executes parallel `swarm_run` and shared `board_*` ops over JSONL."""
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "PYTHONIOENCODING": "utf-8",
        "INCLUDE_HOME_SKILLS": "0",
        "SWAX_HOME": str(tmp_path / "swax_home"),
    }
    lines = [
        {"id": "b1", "kind": "board_add_task", "title": "Check endpoints"},
        {"id": "b2", "kind": "board_post_finding", "topic": "api", "content": "uses FastAPI"},
        {"id": "sw", "kind": "swarm_run", "model": "test:worker ok", "tasks": [
            {"name": "w1", "task": "check part 1"},
            {"name": "w2", "task": "check part 2"},
        ]},
        {"id": "br", "kind": "board_read"},
        {"id": "bc", "kind": "board_clear"},
        {"id": "bye", "kind": "shutdown"},
    ]
    stdin = "\n".join(json.dumps(l) for l in lines) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "swarm", "--headless", "test:main"],
        input=stdin, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    out = [json.loads(line) for line in proc.stdout.splitlines()]
    rep = {m["id"]: m for m in out if m["type"] == "reply"}
    assert rep["b1"]["ok"] and rep["b1"]["result"]["task_id"] == "T1"
    assert rep["b2"]["ok"] and rep["b2"]["result"]["finding_id"] == "F1"
    assert rep["sw"]["ok"] and len(rep["sw"]["result"]) == 2
    assert {r["name"] for r in rep["sw"]["result"]} == {"w1", "w2"}
    assert all(r["answer"] == "worker ok" for r in rep["sw"]["result"])
    # Board contains original task + 2 swarm tasks + 1 finding
    assert len(rep["br"]["result"]["tasks"]) == 3
    assert len(rep["br"]["result"]["findings"]) == 1
    assert rep["bc"]["ok"] is True
