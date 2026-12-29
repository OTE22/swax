"""Comprehensive tests for Agent Teams (shared task dependencies, mailboxes, broadcast,
plan approval gate, Lead Delegate Mode, negotiated graceful shutdown, and TeammateIdle/TaskCompleted hooks)."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import paths as _paths
from swarm.cli.app import parse_args
from swarm.hub import Hub
from swarm.security import trust
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox


def scripted_model(
    responses: list[ModelResponse],
    *,
    capture_messages: list[list[ModelMessage]] | None = None,
) -> FunctionModel:
    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        if capture_messages is not None:
            capture_messages.append(list(messages))
        resp = responses[min(idx, len(responses) - 1)]
        idx += 1
        return resp

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return _next(messages, info)

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        resp = _next(messages, info)
        for i, part in enumerate(resp.parts):
            if isinstance(part, TextPart) and part.content:
                yield part.content
            elif isinstance(part, ToolCallPart):
                args = part.args if isinstance(part.args, str) else json.dumps(part.args or {})
                yield {i: DeltaToolCall(name=part.tool_name, json_args=args, tool_call_id=part.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    home = tmp_path / "_swax_home"
    home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    trust._this_run.clear()
    yield
    trust._this_run.clear()


def _py() -> str:
    return sys.executable.replace("\\", "/")


# ------------------------------------------------------- Shared Task Dependencies


def test_board_task_dependencies_block_and_auto_unblock():
    hub = Hub()
    events: list[tuple[str, dict]] = []
    hub.events.subscribe(lambda ev: events.append((ev.kind, ev.data)))

    t1 = hub.board.add_task("Design schema")
    t2 = hub.board.add_task("Implement API", depends_on=[t1.task_id])
    hub.board.add_task("Write e2e tests", depends_on=[t1.task_id, t2.task_id])

    # Unknown dependency raises ValueError
    with pytest.raises(ValueError, match="Unknown dependency"):
        hub.board.add_task("Bad dep", depends_on=["T999"])

    # Cannot explicitly claim T2 while T1 is unfinished
    with pytest.raises(RuntimeError, match="unfinished dependencies"):
        hub.board.claim_task("backend", t2.task_id)

    # Auto-claim picks T1 (only unblocked task), then returns None while T1 is claimed
    c1 = hub.board.claim_task("architect")
    assert c1 is not None and c1.task_id == "T1"
    assert hub.board.claim_task("backend") is None
    assert "waiting on: T1" in hub.board.render_markdown()

    # Completing T1 automatically unblocks T2 (but NOT T3 yet!)
    hub.board.complete_task("T1", "schema done", owner="architect")
    assert any(d.get("action") == "tasks_unblocked" and "T2" in d.get("unblocked", []) for _, d in events)

    c2 = hub.board.claim_task("backend")
    assert c2 is not None and c2.task_id == "T2"
    assert hub.board.claim_task("qa") is None  # T3 still waiting on T2

    # Completing T2 unblocks T3!
    hub.board.complete_task("T2", "api done", owner="backend")
    c3 = hub.board.claim_task("qa")
    assert c3 is not None and c3.task_id == "T3"


# ------------------------------------------------------- Delegate Mode, Plan Approval & Mailboxes


def test_team_delegate_mode_plan_approval_mailbox_and_cleanup(tmp_path):
    async def run():
        hub = Hub()
        try:
            lead_perms = PermissionPolicy(mode="auto-edit", root=tmp_path)
            lead = await hub.spawn(
                "main",
                scripted_model([ModelResponse(parts=[TextPart("lead ok")])]),
                root=tmp_path,
                coordinator=True,
                permissions=lead_perms,
                toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            )

            # Create team in Delegate Mode: main is restricted to plan mode (coordination-only)
            hub.team.create("auth-team", lead="main", delegate_mode=True)
            team_dir = _paths.swax_home() / "teams" / "auth-team"
            assert (team_dir / "config.json").is_file()
            assert (team_dir / "tasks.json").is_file()
            assert lead.harness.ce.permissions.mode == "plan"
            # Main cannot write files directly, but CAN call team & board coordination tools!
            assert lead.harness.ce.permissions.evaluate("write_file", {"file_path": "a.py", "content": "x"}, tmp_path)[0] == "deny"
            assert lead.harness.ce.permissions.evaluate("team_spawn_teammate", {"name": "b"}, tmp_path)[0] == "allow"

            # Spawn teammate with require_plan=True -> starts in read-only plan mode
            m = await hub.team.spawn_teammate(
                "backend",
                role="Own auth API",
                model=scripted_model([ModelResponse(parts=[TextPart("planned")])]),
                worktree=False,
                require_plan=True,
            )
            assert m.require_plan is True and m.plan_approved is False
            be_sess = hub.sessions["backend"]
            assert be_sess.harness.ce.permissions.mode == "plan"
            assert be_sess.harness.ce.permissions.evaluate("write_file", {"file_path": "api.py", "content": "x"}, tmp_path)[0] == "deny"

            # Teammate submits plan -> arrives in lead mailbox
            sub = hub.team.submit_plan("backend", "1. Add JWT verifier\n2. Add pytest tests", task_id="T1")
            lead_mail = hub.team.read_mailbox("main", unread_only=True)
            assert any(msg.kind == "plan_submission" and sub.plan_id in msg.text for msg in lead_mail)
            assert (team_dir / "mailboxes" / "main.jsonl").is_file()

            # Lead rejects first -> backend stays in plan mode and gets feedback
            hub.team.review_plan(sub.plan_id, "reject", feedback="Include refresh tokens", wake=False)
            assert be_sess.harness.ce.permissions.mode == "plan"
            be_mail = hub.team.read_mailbox("backend", unread_only=True)
            assert any("REJECTED" in msg.text and "refresh tokens" in msg.text for msg in be_mail)

            # Lead approves -> backend unlocks back to base working permissions (`auto-edit`)!
            hub.team.review_plan(sub.plan_id, "approve", feedback="LGTM", wake=False)
            assert hub.team.members["backend"].plan_approved is True
            assert be_sess.harness.ce.permissions.mode == "auto-edit"
            assert be_sess.harness.ce.permissions.evaluate("write_file", {"file_path": "api.py", "content": "x"}, tmp_path)[0] == "allow"

            # Broadcast delivers to all teammates
            targets = hub.team.broadcast("main", "API freeze at 5pm", wake=False)
            assert targets == ["backend"]
            be_mail2 = hub.team.read_mailbox("backend", unread_only=True)
            assert any(msg.kind == "broadcast" and "API freeze" in msg.text for msg in be_mail2)

            # Cleanup closes teammates, restores lead's original permissions, and removes team dir
            res = await hub.team.cleanup()
            assert res["cleaned"] is True
            assert "backend" in res["closed"]
            assert "backend" not in hub.sessions
            assert lead.harness.ce.permissions.mode == "auto-edit"
            assert not team_dir.exists()
        finally:
            await hub.close()

    asyncio.run(run())


# ------------------------------------------------------- Negotiated Graceful Shutdown


def test_negotiated_graceful_shutdown_reject_then_accept(tmp_path):
    async def run():
        hub = Hub()
        try:
            await hub.spawn(
                "main",
                scripted_model([ModelResponse(parts=[TextPart("lead")])]),
                root=tmp_path,
                coordinator=True,
                toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            )
            hub.team.create("sd-team", lead="main")
            await hub.team.spawn_teammate(
                "worker",
                model=scripted_model([ModelResponse(parts=[TextPart("ok")])]),
                worktree=False,
            )

            # Request 1 -> worker rejects (mid-commit) -> stays alive!
            req1 = hub.team.request_shutdown("worker", reason="wrap up", wake=False)
            resp1 = await hub.team.respond_shutdown(req1.req_id, member="worker", accept=False, reason="finishing git commit")
            assert resp1.status == "rejected"
            assert "worker" in hub.sessions
            lead_mail = hub.team.read_mailbox("main", unread_only=True)
            assert any("REJECTED" in m.text and "finishing git commit" in m.text for m in lead_mail)

            # Request 2 -> worker accepts -> closes cleanly!
            req2 = hub.team.request_shutdown("worker", reason="ready now?", wake=False)
            resp2 = await hub.team.respond_shutdown(req2.req_id, member="worker", accept=True, reason="clean exit")
            assert resp2.status == "accepted"
            await asyncio.sleep(0.15)
            assert "worker" not in hub.sessions
        finally:
            await hub.close()

    asyncio.run(run())


# ------------------------------------------------------- Quality-Gate Hooks: TaskCompleted & TeammateIdle


def test_task_completed_and_teammate_idle_quality_gate_hooks(tmp_path):
    proj = tmp_path / "repo"
    (proj / ".agent").mkdir(parents=True)
    py = _py()

    # Hook 1: TaskCompleted blocks unless result mentions "tests passed" (exit 2)
    tc_script = proj / "check_task.py"
    tc_script.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        "if 'tests passed' not in d.get('result', ''):\n"
        "    sys.stderr.write('run pytest before completing task')\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    # Hook 2: TeammateIdle blocks on first idle (idle_hook_active=False), allows on second (True)
    idle_script = proj / "check_idle.py"
    idle_script.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        "if not d.get('idle_hook_active'):\n"
        "    sys.stderr.write('check edge cases before going idle')\n"
        "    sys.exit(2)\n",
        encoding="utf-8",
    )
    (proj / ".agent" / "hooks.json").write_text(json.dumps({
        "hooks": {
            "TaskCompleted": [{"command": f'"{py}" "{tc_script}"'}],
            "TeammateIdle": [{"command": f'"{py}" "{idle_script}"'}],
        }
    }), encoding="utf-8")
    trust.trust(proj, once=False)

    async def run():
        hub = Hub()
        try:
            await hub.spawn(
                "main",
                scripted_model([ModelResponse(parts=[TextPart("lead")])]),
                root=proj,
                coordinator=True,
                toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            )
            hub.team.create("qa-team", lead="main")
            hub.board.add_task("Fix bug")

            calls: list[list[ModelMessage]] = []
            teammate_model = scripted_model([
                # First try completing T1 without tests -> blocked by TaskCompleted hook!
                ModelResponse(parts=[ToolCallPart("board_complete_task", {"task_id": "T1", "result": "fixed"}, tool_call_id="c1")]),
                # Retry with tests passed -> succeeds!
                ModelResponse(parts=[ToolCallPart("board_complete_task", {"task_id": "T1", "result": "fixed, tests passed"}, tool_call_id="c2")]),
                # First finish -> TeammateIdle hook keeps it working!
                ModelResponse(parts=[TextPart("first wrap up")]),
                # Second finish -> TeammateIdle sees idle_hook_active=True and lets it go idle!
                ModelResponse(parts=[TextPart("edge cases checked, truly done")]),
            ], capture_messages=calls)

            await hub.team.spawn_teammate("coder", model=teammate_model, worktree=False)
            out = await hub.ask("coder", "complete T1")
            assert out == "edge cases checked, truly done"
            # TaskCompleted blocked first attempt, allowed second
            rets = [str(p.content) for m in hub.sessions["coder"].harness.history for p in m.parts if isinstance(p, ToolReturnPart)]
            assert any("Blocked by TaskCompleted hook" in r and "run pytest" in r for r in rets)
            assert hub.board.snapshot()["tasks"][0]["status"] == "done"
            # TeammateIdle triggered continuation turn with its feedback!
            assert any("check edge cases before going idle" in str(c) for c in calls)
        finally:
            await hub.close()

    asyncio.run(run())


def test_with_auto_claim_a_new_teammate_begins_with_the_first_ready_task(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))

    async def run():
        hub, calls = Hub(), []
        box = lambda: Toolbox(local=False, mcp_config=None, enable_mcp=False)
        try:
            await hub.spawn("main", scripted_model([ModelResponse(parts=[TextPart("lead")])]), root=tmp_path, toolbox=box())
            hub.team.create("night", lead="main", auto_claim=True)
            hub.board.add_task("Write the guide")
            hub.board.add_task("Link the guide", depends_on=["T1"])
            await hub.team.spawn_teammate("writer", worktree=False, model=scripted_model([
                ModelResponse(parts=[ToolCallPart("board_complete_task", {"task_id": "T1", "result": "written"}, tool_call_id="c1")]),
                ModelResponse(parts=[TextPart("done")])], capture_messages=calls))
            for _ in range(200):
                if hub.board.snapshot()["tasks"][1]["owner"] == "writer":
                    break
                await asyncio.sleep(0.05)
            assert [t["owner"] for t in hub.board.snapshot()["tasks"]] == ["writer", "writer"]      # nobody told it to begin
            assert "Write the guide" in str(calls[0])
        finally:
            await hub.close()

    asyncio.run(run())


def test_a_plan_written_as_an_answer_and_a_silent_end_reach_the_lead(tmp_path, monkeypatch):
    """Weaker models forget the tools: then the lead would wait for ever for the plan and for the end."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))

    async def run():
        hub = Hub()
        box = lambda: Toolbox(local=False, mcp_config=None, enable_mcp=False)
        say = lambda *texts: scripted_model([ModelResponse(parts=[TextPart(t)]) for t in texts])
        try:
            await hub.spawn("main", say("lead"), root=tmp_path, toolbox=box())
            hub.team.create("docs", lead="main")
            await hub.team.spawn_teammate("writer", worktree=False, require_plan=True, model=say("My plan: 1. write the guide", "Better: 2. link it", "Written."))
            await hub.ask("writer", "plan the guide")
            [plan] = hub.team.status_summary()["pending_plans"]
            assert plan["author"] == "writer" and "write the guide" in plan["plan"]
            assert "write the guide" in hub.team.read_mailbox("main")[-1].text
            hub.team.review_plan(plan["plan_id"], "reject", feedback="link it too", wake=False)
            await hub.ask("writer", "again")
            [plan] = hub.team.status_summary()["pending_plans"]
            assert "link it" in plan["plan"]
            hub.team.review_plan(plan["plan_id"], "approve", wake=False)
            await hub.ask("writer", "go")
            assert not hub.team.status_summary()["pending_plans"]                    # approved: an answer is no plan any more
            req = hub.team.request_shutdown("writer", reason="all done", wake=False)
            await hub.ask("writer", "bye")                                           # it is reminded once, and still says nothing about it
            for _ in range(100):
                if "writer" not in hub.sessions:
                    break
                await asyncio.sleep(0.05)
            assert req.status == "accepted" and "writer" not in hub.sessions
        finally:
            await hub.close()

    asyncio.run(run())


def test_cli_team_and_delegate_flags():
    args = parse_args(["--team", "core-refactor", "--delegate"])
    assert args.team == "core-refactor"
    assert args.delegate is True


def test_delegate_mode_and_the_commands_speak_of_the_same_permissions(tmp_path, monkeypatch, capsys):
    """`/permissions deny` was shown as saved and did not hold for the lead, and "always allow" of the lead wiped the saved file."""
    from pydantic_ai.models.test import TestModel

    from swarm.cli import app
    from swarm.cli.runner import Runner
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.chdir(project)
    r = Runner(TestModel(), permission_mode="yolo")
    try:
        monkeypatch.setattr(app, "runner", r)
        started = []
        monkeypatch.setattr(app, "start_task", started.append)
        lead, team = (lambda tool, **args: r.harness.ce.permissions.evaluate(tool, args, project)[0]), r.hub.team.base_working_permissions
        app.handle_command("/team create t --delegate")
        assert lead("write_file", file_path="a.py", content="x") == "deny" and team().mode == "yolo"
        app.handle_command("/permissions deny web_fetch")
        app.handle_command("/permissions session always-ask")
        assert lead("web_fetch", url="https://example.com") == "deny" and r.harness.ce.permissions.session_policy == "always-ask"
        app.handle_command("/permissions session reset")
        capsys.readouterr()
        for line in ("/permissions", "/status", "/plan on", "/plan off", "/plan"):
            app.handle_command(line)
            said = " ".join(capsys.readouterr().out.split())
            assert "the lead only reads" in said, line
            assert team().mode == "yolo", f"{line} is no order to the teammates"
        assert app.hud_info()["perm"] == "plan"
        app.handle_command("/plan a new login")
        assert len(started) == 1 and team().mode == "yolo"

        r.harness.ce.permissions.add_allow("bash:npm test", persist=True)          # the lead's question, answered with "always"
        saved = json.loads((project / ".agent" / "permissions.json").read_text(encoding="utf-8"))
        assert saved == {"mode": "yolo", "allow": ["bash:npm test"], "deny": ["web_fetch"], "ask": []}
        app.handle_command("/permissions auto-edit")
        assert team().mode == "auto-edit" and r.harness.ce.permissions.mode == "plan"
        app.handle_command("/team delegate off")
        assert r.harness.ce.permissions is r.permissions and lead("write_file", file_path="a.py", content="x") == "allow"
        assert lead("web_fetch", url="https://example.com") == "deny"
    finally:
        r.close() if hasattr(r, "close") else None
