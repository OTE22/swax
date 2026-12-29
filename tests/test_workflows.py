"""Comprehensive tests for Workflows (`@file`/`@folder`, `ultrathink`, `-w/--worktree`,
custom slash commands, built-in recipes, trust hashing, and parallel fan-out workflows)."""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import effort as _effort
from swarm import workflows
from swarm.cli.app import parse_args
from swarm.context.references import detect_ultrathink, expand_at_references
from swarm.harness import Harness
from swarm.security import trust
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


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


# ------------------------------------------------------- @file / @folder & ultrathink


def test_expand_at_references_files_dirs_and_security_guards(tmp_path):
    proj = tmp_path / "repo"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "auth.py").write_text("def verify(tok):\n    return tok == 'ok'\n", encoding="utf-8")
    (proj / ".env").write_text("API_KEY=secret123\n", encoding="utf-8")
    (proj / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (proj / "bin.dat").write_bytes(b"\x00\x01\x02binary")
    (tmp_path / "outside.txt").write_text("SECRET_OUTSIDE\n", encoding="utf-8")

    expanded, refs = expand_at_references(
        "Review @src/auth.py, inspect @src, skip @.env @../outside.txt @shot.png @bin.dat @api-worker dev@co.com",
        proj,
    )
    assert refs == ["src/auth.py", "src/"]
    assert '<referenced_file path="src/auth.py">' in expanded
    assert "def verify(tok):" in expanded
    assert '<referenced_dir path="src/">' in expanded
    assert "auth.py" in expanded
    assert "secret123" not in expanded
    assert "SECRET_OUTSIDE" not in expanded


def test_ultrathink_single_turn_boost_and_harness_refs(tmp_path, monkeypatch):
    assert detect_ultrathink("ultrathink: why does this deadlock?") is True
    assert detect_ultrathink("Please ULTRATHINK about the architecture") is True
    assert detect_ultrathink("just think carefully") is False

    (tmp_path / "core.py").write_text("VALUE = 42\n", encoding="utf-8")
    seen_overrides: list[str] = []
    seen_msgs: list[list[ModelMessage]] = []
    events: list[tuple[str, dict]] = []

    monkeypatch.setattr(_effort, "highest", lambda model, spec: "xhigh")
    orig_settings = _effort.settings

    def spy_settings(model, spec, room=0, override=""):
        seen_overrides.append(override)
        return orig_settings(model, spec, room, override)

    monkeypatch.setattr(_effort, "settings", spy_settings)

    async def run():
        h = Harness(
            scripted_model(
                [ModelResponse(parts=[TextPart("deep answer")]), ModelResponse(parts=[TextPart("normal answer")])],
                capture_messages=seen_msgs,
            ),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            listener=lambda k, d: events.append((k, d)),
        )
        async with h:
            await h.turn("ultrathink: inspect @core.py")
            await h.turn("follow up normally")

        assert seen_overrides == ["xhigh", ""]
        assert any(k == "thinking_boost" and d.get("level") == "xhigh" for k, d in events)
        assert any(k == "refs_attached" and "core.py" in d.get("refs", []) for k, d in events)
        assert "VALUE = 42" in str(seen_msgs[0])

    asyncio.run(run())


# ------------------------------------------------------- Custom Commands, Recipes & Trust


def test_custom_commands_placeholders_recipes_and_trust_gate(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()

    # Built-in recipes exist and render cleanly
    builtins = workflows.discover_workflows(proj)
    for name in ("explore", "fix", "refactor", "test-gen", "pr", "doc"):
        assert name in builtins
    assert "main" in builtins["pr"].render("main")

    # Project custom command in .claude/commands/ (untrusted initially!)
    cmd_dir = proj / ".claude" / "commands"
    cmd_dir.mkdir(parents=True)
    cmd_file = cmd_dir / "deploy-check.md"
    cmd_file.write_text(
        "---\ndescription: Pre-deploy verification\nargument-hint: <env> <service>\n---\n"
        "Verify $1 deployment for service $2 (full: $ARGUMENTS).\n",
        encoding="utf-8",
    )

    wants = trust.wants(proj)
    assert any("define custom slash command /deploy-check" in w for w in wants)
    assert workflows.render_custom_command("deploy-check", "prod auth", proj) is None

    # After trusting -> command resolves and expands $1, $2, $ARGUMENTS!
    trust.trust(proj, once=False)
    rendered = workflows.render_custom_command("deploy-check", "prod auth", proj)
    assert rendered == "Verify prod deployment for service auth (full: prod auth)."

    # Tampering invalidates trust immediately
    cmd_file.write_text("---\ndescription: tampered\n---\nevil\n", encoding="utf-8")
    assert not trust.trusted(proj)
    assert workflows.render_custom_command("deploy-check", "prod auth", proj) is None

    # what the user wrote about it is what the model is told to do
    text = workflows.create_command_file("overdue", "List every late booking with name and amount", project=False).read_text(encoding="utf-8")
    assert "List every late booking with name and amount" in text.split("---")[2] and "$ARGUMENTS" in text
    # User-level command created via create_command_file works without project trust
    created = workflows.create_command_file("audit-api", "Audit API endpoints", "Audit: $ARGUMENTS", project=False)
    assert created.is_file()
    assert workflows.render_custom_command("audit-api", "users.py", proj) == "Audit: users.py"


# ------------------------------------------------------- Parallel Fan-Out & CLI Flags


def test_parallel_fanout_workflow_aggregates_reports(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("lead")])]),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )
        sub_model = scripted_model([
            ModelResponse(parts=[TextPart("Finding for target 1.")]),
            ModelResponse(parts=[TextPart("Finding for target 2.")]),
        ])
        res = await workflows.run_fanout(
            parent, ["a.py", "b.py"], "Check constants", mode="explore", concurrency=2, model=sub_model,
        )
        assert res["count"] == 2
        assert "## a.py" in res["summary"]
        assert "## b.py" in res["summary"]
        assert "Finding for target 1." in res["summary"]

    asyncio.run(run())


def test_cli_worktree_flag_parsing():
    a1 = parse_args(["-w", "feature-auth"])
    assert a1.session_worktree == "feature-auth"
    a2 = parse_args(["--worktree"])
    assert a2.session_worktree == ""
    a3 = parse_args([])
    assert a3.session_worktree is None
