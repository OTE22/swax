"""Deep tests for ephemeral Subagents (`task` tool, `/subagent`, auto-trigger nudges, and safeguards)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.usage import RequestUsage, RunUsage

from swarm.cli.runner import Runner
from swarm.context.engineering import ContextEngineering
from swarm.harness import Harness
from swarm.hub import Hub
from swarm.security.permissions import PermissionPolicy
from swarm.tools.subagent import (
    EXPLORE_TOOL_NAMES,
    MAX_REPORT_CHARS,
    VERIFY_TOOL_NAMES,
    WITHHELD,
    build_subagent_toolbox,
    run_subagent,
    subagent_toolset,
)
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

PROJECT = Path(__file__).resolve().parents[1]


def scripted_model(responses: list[ModelResponse], *, capture_infos: list[AgentInfo] | None = None,
                   delay: float = 0.0, gate: asyncio.Event | None = None) -> FunctionModel:
    """Offline FunctionModel supporting both `.run()` and `.iter()` streaming."""
    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        if capture_infos is not None:
            capture_infos.append(info)
        resp = responses[min(idx, len(responses) - 1)]
        idx += 1
        return resp

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if gate is not None:
            await gate.wait()
        if delay > 0:
            await asyncio.sleep(delay)
        return _next(messages, info)

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        if gate is not None:
            await gate.wait()
        if delay > 0:
            await asyncio.sleep(delay)
        resp = _next(messages, info)
        for i, part in enumerate(resp.parts):
            if isinstance(part, TextPart) and part.content:
                yield part.content
            elif isinstance(part, ToolCallPart):
                args = part.args if isinstance(part.args, str) else json.dumps(part.args or {})
                yield {i: DeltaToolCall(name=part.tool_name, json_args=args, tool_call_id=part.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


# ------------------------------------------------------------------ Rule 1 & 2


def test_rule2_structural_withheld_explore_and_verify(tmp_path):
    """Rule 2: explore & verify toolsets structurally exclude WITHHELD (no task, write_todos, writes, swarm)."""
    async def run():
        explore_infos: list[AgentInfo] = []
        verify_infos: list[AgentInfo] = []

        parent_ws = Workspace(root=tmp_path, name="main")
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=parent_ws,
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )

        # Explore mode
        m_explore = scripted_model([ModelResponse(parts=[TextPart("explore done")])], capture_infos=explore_infos)
        res_e = await run_subagent(parent, "find auth", mode="explore", model=m_explore)
        assert res_e.report == "explore done"
        explore_tools = {t.name for t in explore_infos[0].function_tools}
        assert EXPLORE_TOOL_NAMES.issubset(explore_tools)
        assert {"search_skills", "read_skill"}.issubset(explore_tools)
        assert not (explore_tools & WITHHELD)
        assert "bash" not in explore_tools
        assert "powershell" not in explore_tools

        # Verify mode
        m_verify = scripted_model([ModelResponse(parts=[TextPart("verify done")])], capture_infos=verify_infos)
        res_v = await run_subagent(parent, "run pytest", mode="verify", model=m_verify)
        assert res_v.report == "verify done"
        verify_tools = {t.name for t in verify_infos[0].function_tools}
        assert VERIFY_TOOL_NAMES.issubset(verify_tools)
        assert {"bash", "powershell"}.issubset(verify_tools)
        assert not (verify_tools & WITHHELD)

    asyncio.run(run())


def test_rule1_empty_history_and_scratch_cleanup_via_task_tool(tmp_path):
    """Rule 1: Lead calls `task`; subagent greps + reads files; lead history gets ONLY concise final report."""
    (tmp_path / "auth.py").write_text("SECRET_TOKEN = 'alpha-42'\ndef verify(x):\n    return x == SECRET_TOKEN\n",
                                      encoding="utf-8")
    (tmp_path / "noise.txt").write_text("x" * 5000, encoding="utf-8")

    # Scripted lead + subagent sharing a single scripted_model queue is messy, so we let parent use a lead model
    # and set SWAX_SUBAGENT_MODEL? No — run_subagent accepts `model=`, or parent.model.
    # Use a stateful FunctionModel that detects whether `task` is in info.function_tools (lead vs subagent)!
    lead_turn = 0
    sub_turn = 0
    sub_messages_seen: list[list[ModelMessage]] = []

    async def dispatch_stream(messages: list[ModelMessage], info: AgentInfo):
        nonlocal lead_turn, sub_turn
        tool_names = {t.name for t in info.function_tools}
        if "task" in tool_names:
            # Lead agent
            if lead_turn == 0:
                lead_turn += 1
                yield {0: DeltaToolCall(
                    name="task",
                    json_args=json.dumps({"description": "Find where SECRET_TOKEN is defined in this repo."}),
                    tool_call_id="call_task_1",
                )}
            else:
                lead_turn += 1
                yield "Lead final: SECRET_TOKEN is in auth.py:1."
        else:
            # Subagent
            sub_messages_seen.append(list(messages))
            if sub_turn == 0:
                sub_turn += 1
                yield {0: DeltaToolCall(
                    name="grep",
                    json_args=json.dumps({"pattern": "SECRET_TOKEN"}),
                    tool_call_id="sub_grep_1",
                )}
            elif sub_turn == 1:
                sub_turn += 1
                yield {0: DeltaToolCall(
                    name="read_file",
                    json_args=json.dumps({"file_path": "auth.py"}),
                    tool_call_id="sub_read_1",
                )}
            else:
                sub_turn += 1
                yield "auth.py:1 defines SECRET_TOKEN = 'alpha-42', checked by verify() at auth.py:2."

    async def dispatch_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("unused")])

    async def run():
        events: list[tuple[str, dict]] = []
        ws = Workspace(root=tmp_path, name="main")
        tb = Toolbox(local=True, mcp_config=None, enable_mcp=False)
        holder: list[Harness] = []
        tb.add_toolset("subagent", subagent_toolset(lambda: holder[0]), ["task"])
        harness = Harness(
            FunctionModel(dispatch_fn, stream_function=dispatch_stream),
            workspace=ws,
            toolbox=tb,
            listener=lambda k, d: events.append((k, d)),
        )
        holder.append(harness)

        async with harness:
            # Add an earlier lead message so we prove subagent NEVER sees parent history
            out = await harness.turn("Where is SECRET_TOKEN?")

        assert out == "Lead final: SECRET_TOKEN is in auth.py:1."
        # Subagent started from empty history (only 1 initial user request message on turn 0)
        assert len(sub_messages_seen) == 3
        assert len(sub_messages_seen[0]) == 1

        # Lead history contains the `task` tool return, NOT the subagent's grep/read_file calls
        lead_tool_names = [
            p.tool_name for m in harness.history for p in m.parts if isinstance(p, (ToolCallPart, ToolReturnPart))
        ]
        assert "task" in lead_tool_names
        assert "grep" not in lead_tool_names
        assert "read_file" not in lead_tool_names

        # Subagent events were emitted
        kinds = [k for k, _ in events]
        assert "subagent_start" in kinds
        assert "subagent_tool" in kinds
        assert "subagent_done" in kinds
        done = next(d for k, d in events if k == "subagent_done")
        assert done["turn_usd"] == 0.0 and isinstance(done["priced"], bool)      # its own count, as the budget has it

        # Disposable scratch dir was cleaned up (no leftover sub-* dirs)
        scratch_root = tmp_path / ".agent" / "scratch"
        if scratch_root.is_dir():
            assert not any(p.name.startswith("sub-") for p in scratch_root.iterdir())

    asyncio.run(run())


def test_hub_sandboxed_session_never_gets_task_tool(tmp_path):
    """Sandboxed remote consultant sessions on Hub must NOT receive the `task` tool."""
    async def run():
        infos: list[AgentInfo] = []
        hub = Hub()
        try:
            sess = await hub.spawn(
                "consultant",
                scripted_model([ModelResponse(parts=[TextPart("hi")])], capture_infos=infos),
                root=tmp_path,
                sandboxed=True,
                toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            )
            await sess.harness.turn("hello")
            assert "task" not in {t.name for t in infos[0].function_tools}

            infos_normal: list[AgentInfo] = []
            normal = await hub.spawn(
                "lead",
                scripted_model([ModelResponse(parts=[TextPart("hi")])], capture_infos=infos_normal),
                root=tmp_path,
                sandboxed=False,
                toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            )
            await normal.harness.turn("hello")
            assert "task" in {t.name for t in infos_normal[0].function_tools}
        finally:
            await hub.close()

    asyncio.run(run())


# ------------------------------------------------------------------ Rule 3: Workspace & Permissions


def test_rule3_subagent_inherits_workspace_root_and_permission_policy(tmp_path):
    """Rule 3: subagent runs inside parent's workspace root and obeys parent's PermissionPolicy (no bypass)."""
    nested = tmp_path / "project_root"
    nested.mkdir()
    (nested / "marker.py").write_text("FOUND_IN_NESTED = True\n", encoding="utf-8")

    tool_returns: list[str] = []

    def capture_stream():
        turn = 0

        async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
            nonlocal turn
            for m in messages:
                for p in m.parts:
                    if isinstance(p, ToolReturnPart):
                        tool_returns.append(str(p.content))
            if turn == 0:
                turn += 1
                # Attempt a bash call while parent is in plan mode -> must be denied!
                yield {0: DeltaToolCall(
                    name="bash",
                    json_args=json.dumps({"command": "echo escaped"}),
                    tool_call_id="bash_1",
                )}
            elif turn == 1:
                turn += 1
                # Read file from parent's nested workspace root -> allowed!
                yield {0: DeltaToolCall(
                    name="read_file",
                    json_args=json.dumps({"file_path": "marker.py"}),
                    tool_call_id="read_1",
                )}
            else:
                yield "bash was blocked by plan mode; marker.py contains FOUND_IN_NESTED = True."

        async def fn(messages, info):
            return ModelResponse(parts=[TextPart("unused")])

        return FunctionModel(fn, stream_function=stream_fn)

    async def run():
        policy = PermissionPolicy(mode="plan", root=nested)
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=nested, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            permissions=policy,
        )
        res = await run_subagent(parent, "try bash and read marker.py", mode="verify", model=capture_stream())
        assert any("Permission denied" in r for r in tool_returns)
        assert any("FOUND_IN_NESTED" in r for r in tool_returns)
        assert "FOUND_IN_NESTED" in res.report

    asyncio.run(run())


# ------------------------------------------------------------------ Rule 4: Production Safeguards


def test_rule4_max_turns_partial_findings_fallback(tmp_path):
    """When hitting MAX_TURNS, return the last partial text instead of losing the exploration."""
    (tmp_path / "app.py").write_text("def login():\n    return True\n", encoding="utf-8")

    # Every step emits partial text + a tool call, so it exceeds max_turns=2
    model = scripted_model([
        ModelResponse(parts=[
            TextPart("Found login() in app.py:1; checking callers next."),
            ToolCallPart("read_file", {"file_path": "app.py"}, tool_call_id="c1"),
        ]),
        ModelResponse(parts=[
            TextPart("Confirmed app.py:1 defines login() returning True."),
            ToolCallPart("grep", {"pattern": "login"}, tool_call_id="c2"),
        ]),
        ModelResponse(parts=[
            TextPart("Should not reach step 3"),
            ToolCallPart("list_dir", {}, tool_call_id="c3"),
        ]),
    ])

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )
        res = await run_subagent(parent, "trace login", mode="explore", model=model, max_turns=2)
        assert res.partial is True
        assert res.timed_out is False
        assert res.cancelled is False
        assert "stopped after 2 turns" in res.report
        assert "app.py:1" in res.report

    asyncio.run(run())


def test_rule4_wall_clock_timeout(tmp_path):
    """A stalled subagent stops cleanly when hitting its wall-clock timeout."""
    slow_model = scripted_model([ModelResponse(parts=[TextPart("too late")])], delay=5.0)

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        res = await run_subagent(parent, "slow search", mode="explore", model=slow_model, timeout=0.15)
        assert res.timed_out is True
        assert res.partial is True
        assert "timed out" in res.report
        assert not parent._child_subagents

    asyncio.run(run())


@pytest.mark.parametrize("longest, done", [(30.0, True), (1.8, False)])
def test_a_slow_helper_that_gives_signs_of_life_is_not_cut_off(tmp_path, monkeypatch, longest, done):
    from swarm.tools import subagent
    monkeypatch.setattr(subagent, "LONGEST", longest)

    async def slowly(messages, info):
        for i in range(12):
            await asyncio.sleep(0.3)
            yield f"word{i} "

    async def run():
        parent = Harness(scripted_model([ModelResponse(parts=[TextPart("ok")])]), workspace=Workspace(root=tmp_path, name="main"),
                         toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
        res = await run_subagent(parent, "look", model=FunctionModel(stream_function=slowly), timeout=1.5)      # longer than a busy computer needs to start
        assert res.timed_out is not done and ("word11" in res.report) is done, res

    asyncio.run(run())


def test_rule4_report_length_cap(tmp_path):
    """Overly long subagent reports are hard-capped at MAX_REPORT_CHARS."""
    huge = "A" * (MAX_REPORT_CHARS + 5000)
    model = scripted_model([ModelResponse(parts=[TextPart(huge)])])

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        res = await run_subagent(parent, "dump everything", mode="explore", model=model)
        assert len(res.report) <= MAX_REPORT_CHARS + 80
        assert "subagent report capped" in res.report

    asyncio.run(run())


def test_rule4_parent_stop_propagates_to_active_subagent(tmp_path):
    """Calling parent.stop() cancels an in-flight child subagent and cleans up _child_subagents."""
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    step1_done = asyncio.Event()
    gate = asyncio.Event()

    turn = 0

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        nonlocal turn
        if turn == 0:
            turn += 1
            yield "Partial finding in a.txt."
            yield {0: DeltaToolCall(name="read_file", json_args=json.dumps({"file_path": "a.txt"}), tool_call_id="r1")}
        else:
            step1_done.set()
            await gate.wait()
            yield "never reached"

    async def fn(messages, info):
        return ModelResponse(parts=[TextPart("unused")])

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )
        task = asyncio.create_task(
            run_subagent(parent, "search", mode="explore", model=FunctionModel(fn, stream_function=stream_fn))
        )
        await asyncio.wait_for(step1_done.wait(), timeout=5.0)
        assert len(parent._child_subagents) == 1
        parent.stop()
        gate.set()  # unblock the model step so cancellation check triggers promptly
        res = await asyncio.wait_for(task, timeout=5.0)
        assert res.cancelled is True
        assert "Partial finding in a.txt." in res.report
        assert not parent._child_subagents

    asyncio.run(run())


def test_runner_usage_rollup_and_keep_flag(tmp_path, monkeypatch):
    """Runner rolls subagent RunUsage into session totals and supports /subagent --keep."""
    monkeypatch.chdir(tmp_path)
    runner = Runner(scripted_model([ModelResponse(parts=[TextPart("ok")])]))
    try:
        before_calls = runner.totals["calls"]
        runner._on_subagent_done({
            "id": "sub-abc123",
            "mode": "explore",
            "model": "test",
            "steps": 2,
            "seconds": 0.4,
            "usage": RunUsage(input_tokens=120, output_tokens=45, requests=2),
            "partial": False,
            "cancelled": False,
            "timed_out": False,
        })
        assert runner.totals["prompt"] == 120
        assert runner.totals["completion"] == 45
        assert runner.totals["calls"] == before_calls + 2

        # Run a real subagent with keep=True and verify lead history gets a valid Request/Response pair
        sub_model = scripted_model([ModelResponse(parts=[TextPart("Found X in foo.py:10")])])
        res = runner.run_subagent("Where is X?", mode="explore", model=sub_model, keep=True)
        assert "foo.py:10" in res.report
        assert len(runner.harness.history) == 2
        assert "Where is X?" in str(runner.harness.history[0])
        assert "foo.py:10" in str(runner.harness.history[0])
        assert "Noted the subagent report." in str(runner.harness.history[1])
    finally:
        runner.close()


# ------------------------------------------------------------------ Auto-trigger <live_context> nudges


def test_auto_subagent_live_context_nudges(tmp_path):
    """ContextEngineering emits automatic subagent nudges on >=3 search/read streak and >=45% pressure."""
    ce = ContextEngineering(budget=10_000, include_todos=True)

    # Initially no subagent hint
    ce._last_tokens = 0
    assert "subagent hint:" not in ce.live_block("0 / 10000")

    # 3 consecutive explore calls trigger streak nudge
    ce._last_tokens = 1_000
    ce._explore_streak = 3
    block = ce.live_block("1000 / 10000")
    assert "subagent hint:" in block
    assert "3 consecutive search/read steps" in block

    # Resetting streak clears the streak hint
    ce._explore_streak = 0
    assert "subagent hint:" not in ce.live_block("1000 / 10000")

    # Context pressure >= 45% triggers pressure nudge
    ce._last_tokens = 5_000
    block_high = ce.live_block("5000 / 10000")
    assert "subagent hint:" in block_high
    assert "context is at 50%" in block_high

    # Subagents themselves (include_todos=False) NEVER receive subagent hints
    ce_sub = ContextEngineering(budget=10_000, include_todos=False)
    ce_sub._explore_streak = 10
    ce_sub._last_tokens = 9_000
    assert "subagent hint:" not in ce_sub.live_block("9000 / 10000")


def test_auto_subagent_streak_tracks_live_tool_calls(tmp_path):
    """Running 3 consecutive read/grep/glob calls automatically injects the subagent hint into live_context."""
    (tmp_path / "f1.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "f2.py").write_text("b = 2\n", encoding="utf-8")
    seen_prompts: list[str] = []
    turn = 0

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        nonlocal turn
        seen_prompts.append(str(messages))
        if turn == 0:
            turn += 1
            yield {0: DeltaToolCall(name="glob", json_args=json.dumps({"pattern": "*.py"}), tool_call_id="g1")}
        elif turn == 1:
            turn += 1
            yield {0: DeltaToolCall(name="read_file", json_args=json.dumps({"file_path": "f1.py"}), tool_call_id="r1")}
        elif turn == 2:
            turn += 1
            yield {0: DeltaToolCall(name="read_file", json_args=json.dumps({"file_path": "f2.py"}), tool_call_id="r2")}
        elif turn == 3:
            turn += 1
            yield {0: DeltaToolCall(name="write_file", json_args=json.dumps({"file_path": "out.txt", "content": "ok"}), tool_call_id="w1")}
        else:
            yield "done"

    async def fn(messages, info):
        return ModelResponse(parts=[TextPart("unused")])

    async def run():
        h = Harness(
            FunctionModel(fn, stream_function=stream_fn),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            permissions=PermissionPolicy(mode="yolo", root=tmp_path),
        )
        async with h:
            out = await h.turn("inspect files then write out.txt")
        assert out == "done"
        # Before the 3rd search/read completes (steps 0..2), no subagent hint
        assert "subagent hint:" not in seen_prompts[0]
        assert "subagent hint:" not in seen_prompts[2]
        # On step 3 (right after 3 consecutive explore tools: glob, read_file, read_file), hint IS injected!
        assert "3 consecutive search/read steps" in seen_prompts[3]
        # After write_file on step 3, streak resets to 0
        assert h.ce._explore_streak == 0
        # Also verify PermissionPolicy classifies `task` as read (allowed in plan mode!)
        plan_policy = PermissionPolicy(mode="plan", root=tmp_path)
        allowed, _, assessment = await plan_policy.authorize("task", {"description": "find x"}, tmp_path)
        assert allowed is True and assessment.category == "read"

    asyncio.run(run())


# ------------------------------------------------------------------ Headless JSONL `subagent` op


def test_headless_subagent_op(tmp_path):
    """`swax --headless` supports the `subagent` JSONL op and returns structured report metadata."""
    env = {**os.environ, "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8", "INCLUDE_HOME_SKILLS": "0"}
    lines = [
        {"id": "s1", "kind": "subagent", "text": "survey this repo", "mode": "explore", "model": "test:found it"},
        {"id": "bye", "kind": "shutdown"},
    ]
    stdin = "\n".join(json.dumps(l) for l in lines) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "swarm", "--headless", "test:main"],
        input=stdin, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    out = [json.loads(line) for line in proc.stdout.splitlines()]
    replies = {m["id"]: m for m in out if m["type"] == "reply"}
    assert replies["s1"]["ok"] is True
    res = replies["s1"]["result"]
    assert res["mode"] == "explore"
    assert res["report"] == "found it"
    assert res["steps"] >= 1
    assert res["partial"] is False
    assert any(m["type"] == "event" and m["kind"] == "subagent_done" for m in out)
