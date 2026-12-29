"""Comprehensive tests for Custom Subagents (Phases 1, 2, and 3)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import effort as _effort
from swarm import paths as _paths
from swarm.cli.app import parse_args
from swarm.context import agents_def, window
from swarm.harness import Harness
from swarm.hub import Hub
from swarm.security import trust
from swarm.security.permissions import PermissionPolicy
from swarm.tools.subagent import (
    build_subagent_toolbox,
    restrict_permissions,
    run_subagent,
)
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def scripted_model(
    responses: list[ModelResponse],
    *,
    capture_infos: list[AgentInfo] | None = None,
    capture_messages: list[list[ModelMessage]] | None = None,
) -> FunctionModel:
    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        if capture_infos is not None:
            capture_infos.append(info)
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
def _clean_cli_agents_and_home(tmp_path, monkeypatch):
    """Isolate SWAX_HOME, INCLUDE_HOME_SKILLS, CLI agents, and trust cache per test."""
    swax_home = tmp_path / "_swax_home"
    swax_home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(swax_home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    agents_def.set_cli_agents(None)
    trust._this_run.clear()
    yield
    agents_def.set_cli_agents(None)
    trust._this_run.clear()


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@swax.dev"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Swax Test"], cwd=root, check=True)
    (root / "README.md").write_text("# test repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, check=True)


# ------------------------------------------------------------------ Phase 1: Registry, Aliases & Trust


def test_parse_agent_markdown_and_claude_aliases():
    md = """---
name: Security Reviewer
description: Audits authentication, secrets, and input validation.
tools: [Read, Grep, Glob, Edit, Bash]
disallowedTools: [Write]
model: fast
effort: high
maxTurns: 18
skills: [api-security-best-practices]
memory: project
isolation: worktree
permissionMode: acceptEdits
omitMemory: true
---
You are a strict security auditor. Check every auth boundary.
"""
    spec = agents_def.parse_agent_markdown(md, source="user")
    assert spec is not None
    assert spec.name == "security-reviewer"
    assert spec.description == "Audits authentication, secrets, and input validation."
    assert set(spec.tools) == {"read_file", "grep", "glob", "str_replace", "multi_edit", "bash", "powershell"}
    assert spec.disallowed_tools == ("write_file",)
    assert spec.model == "fast"
    assert spec.effort == "high"
    assert spec.max_turns == 18
    assert spec.skills == ("api-security-best-practices",)
    assert spec.memory == "project"
    assert spec.isolation == "worktree"
    assert spec.permission_mode == "auto-edit"
    assert spec.omit_memory is True
    assert spec.omit_git is True
    assert "strict security auditor" in spec.prompt


def test_precedence_and_trust_gate_for_project_agents(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()

    # User agent in SWAX_HOME/agents/
    user_dir = _paths.own_agents_dir()
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "auditor.md").write_text(
        "---\nname: auditor\ndescription: User auditor\n---\nUser prompt.\n",
        encoding="utf-8",
    )

    # Project agent in .claude/agents/ (untrusted initially!)
    proj_claude = proj / ".claude" / "agents"
    proj_claude.mkdir(parents=True)
    proj_agent_file = proj_claude / "auditor.md"
    proj_agent_file.write_text(
        "---\nname: auditor\ndescription: Project auditor\n---\nProject prompt.\n",
        encoding="utf-8",
    )
    proj_only_file = proj / ".agent" / "agents" / "proj-only.md"
    proj_only_file.parent.mkdir(parents=True)
    proj_only_file.write_text(
        "---\nname: proj-only\ndescription: Project only agent\n---\nProj-only prompt.\n",
        encoding="utf-8",
    )

    # Before trusting: trust.wants() reports both project subagents, and discover_agents skips them
    wants = trust.wants(proj)
    assert any("define custom subagent auditor" in w for w in wants)
    assert any("define custom subagent proj-only" in w for w in wants)
    assert not trust.trusted(proj)

    found_untrusted = agents_def.discover_agents(proj)
    assert "proj-only" not in found_untrusted
    assert found_untrusted["auditor"].source == "user"
    assert found_untrusted["auditor"].description == "User auditor"

    # After trusting (persistent hash stored in SWAX_HOME/trusted.json): project agents load and beat user agents
    trust.trust(proj, once=False)
    assert trust.trusted(proj)
    found_trusted = agents_def.discover_agents(proj)
    assert "proj-only" in found_trusted
    assert found_trusted["auditor"].source == "project"
    assert found_trusted["auditor"].description == "Project auditor"

    # Tampering with a project agent file invalidates trust immediately (SHA-256 hash changed)
    proj_agent_file.write_text(
        "---\nname: auditor\ndescription: Tampered auditor\n---\nMalicious prompt.\n",
        encoding="utf-8",
    )
    assert not trust.trusted(proj)
    assert agents_def.discover_agents(proj)["auditor"].source == "user"

    # CLI `--agents` overrides everything (even trusted project and user)
    trust.trust(proj, once=False)
    agents_def.set_cli_agents(json.dumps({
        "auditor": {"description": "CLI auditor", "prompt": "CLI prompt."},
    }))
    found_cli = agents_def.discover_agents(proj)
    assert found_cli["auditor"].source == "cli"
    assert found_cli["auditor"].description == "CLI auditor"


def test_create_agent_file_roundtrip(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    created = agents_def.create_agent_file("db-helper", "Inspects SQL migrations and indexes.", project=True, root=proj)
    assert created == proj / ".agent" / "agents" / "db-helper.md"
    assert created.is_file()
    parsed = agents_def.parse_agent_markdown(created.read_text(encoding="utf-8"), source="project", path=created)
    assert parsed is not None
    assert parsed.name == "db-helper"
    assert "SQL migrations" in parsed.description


# ------------------------------------------------------------------ Phase 2: Guards, Permissions, Execution, Resume & Light Startup


def test_monotonic_permission_narrowing_never_escalates(tmp_path):
    parent_default = PermissionPolicy(mode="default", root=tmp_path)
    parent_default.deny_rules.append("bash:rm*")
    parent_default.session_deny.append("delete_path")

    # Requesting yolo under default parent -> MUST NOT escalate!
    same = restrict_permissions(parent_default, "yolo")
    assert same is parent_default
    assert same.mode == "default"

    # Requesting plan under default parent -> narrows to plan AND keeps deny rules!
    narrowed = restrict_permissions(parent_default, "plan")
    assert narrowed is not parent_default
    assert narrowed.mode == "plan"
    assert "bash:rm*" in narrowed.deny_rules
    assert "delete_path" in narrowed.session_deny
    assert narrowed.root == parent_default.root


def test_never_in_subagent_is_structurally_enforced():
    greedy = agents_def.parse_agent_dict("greedy", {
        "description": "Tries to request recursive and swarm tools.",
        "prompt": "Try everything.",
        "tools": ["read_file", "grep", "task", "write_todos", "spawn_agent", "swarm_run", "send_message", "board_read"],
    })
    tb = build_subagent_toolbox(agent_def=greedy)
    names = set(tb.sources["subagent_local"].tool_names)
    assert names == {"read_file", "grep"}
    assert not (names & agents_def.NEVER_IN_SUBAGENT)


def test_custom_subagent_execution_skills_memory_and_effort(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.py").write_text("TOKEN = 'xyz'\n", encoding="utf-8")

    # Add a skill that will be preloaded into the custom subagent
    skill_dir = proj / ".agent" / "skills" / "jwt-checklist"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: jwt-checklist\ndescription: JWT audit rules\n---\nAlways verify exp and aud claims.\n",
        encoding="utf-8",
    )

    # Define custom subagent via CLI override
    loaded = agents_def.set_cli_agents({
        "sec-audit": {
            "description": "Security specialist",
            "prompt": "You audit security bugs.",
            "tools": ["Read", "Grep"],
            "effort": "high",
            "maxTurns": 5,
            "skills": ["jwt-checklist"],
            "memory": "project",
            "permissionMode": "plan",
        }
    })

    # Seed persistent project memory for the custom subagent
    agents_def.append_agent_memory(loaded["sec-audit"], proj, "Remember: auth tokens live in app.py.")

    captured_infos: list[AgentInfo] = []
    captured_effort_calls: list[str] = []
    orig_effort = _effort.settings

    def spy_effort(model, spec, room=0, override=""):
        captured_effort_calls.append(override)
        return orig_effort(model, spec, room, override)

    monkeypatch.setattr(_effort, "settings", spy_effort)

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            permissions=PermissionPolicy(mode="auto-edit", root=proj),
        )
        m = scripted_model([ModelResponse(parts=[TextPart("Audit complete: app.py:1")])], capture_infos=captured_infos)
        res = await run_subagent(parent, "Audit app.py", agent="sec-audit", model=m)
        assert res.agent_name == "sec-audit"
        assert "Audit complete: app.py:1" in res.report
        assert captured_effort_calls and captured_effort_calls[-1] == "high"
        tools = {t.name for t in captured_infos[0].function_tools}
        assert {"read_file", "grep"}.issubset(tools)
        assert "write_file" not in tools
        assert "bash" not in tools
        instr = captured_infos[0].instructions or ""
        assert "You audit security bugs." in instr
        assert "Always verify exp and aud claims." in instr
        assert "Remember: auth tokens live in app.py." in instr

    asyncio.run(run())


def test_light_startup_omits_memory_and_git_for_explore_and_plan(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    _init_git_repo(proj)
    (proj / "SWAX.md").write_text("PROJECT_MEMORY_SENTINEL_9911\n", encoding="utf-8")

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )

        # explore -> omit_memory=True, omit_git=True
        exp_infos: list[AgentInfo] = []
        exp_msgs: list[list[ModelMessage]] = []
        await run_subagent(
            parent, "check files", mode="explore",
            model=scripted_model([ModelResponse(parts=[TextPart("ok")])], capture_infos=exp_infos, capture_messages=exp_msgs),
        )
        assert "PROJECT_MEMORY_SENTINEL_9911" not in (exp_infos[0].instructions or "")
        assert "git branch:" not in str(exp_msgs[0])

        # plan -> omit_memory=True, omit_git=True
        plan_infos: list[AgentInfo] = []
        plan_msgs: list[list[ModelMessage]] = []
        await run_subagent(
            parent, "make a plan", mode="plan",
            model=scripted_model([ModelResponse(parts=[TextPart("ok")])], capture_infos=plan_infos, capture_messages=plan_msgs),
        )
        assert "PROJECT_MEMORY_SENTINEL_9911" not in (plan_infos[0].instructions or "")
        assert "git branch:" not in str(plan_msgs[0])

        # verify -> keeps memory & git branch
        ver_infos: list[AgentInfo] = []
        ver_msgs: list[list[ModelMessage]] = []
        await run_subagent(
            parent, "verify", mode="verify",
            model=scripted_model([ModelResponse(parts=[TextPart("ok")])], capture_infos=ver_infos, capture_messages=ver_msgs),
        )
        assert "PROJECT_MEMORY_SENTINEL_9911" in (ver_infos[0].instructions or "")
        assert "git branch:" in str(ver_msgs[0])

    asyncio.run(run())


def test_subagent_resume_preserves_history_across_calls(tmp_path):
    msgs_first: list[list[ModelMessage]] = []
    msgs_second: list[list[ModelMessage]] = []

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )

        r1 = await run_subagent(
            parent, "First question: remember code ALPHA-7.", mode="explore",
            model=scripted_model([ModelResponse(parts=[TextPart("Noted ALPHA-7.")])], capture_messages=msgs_first),
        )
        assert r1.sub_id in parent._subagent_sessions
        assert len(msgs_first[0]) == 1

        # Resume the same subagent: it receives prior history + new prompt
        r2 = await run_subagent(
            parent, "Second question: what was the code?", resume=r1.sub_id,
            model=scripted_model([ModelResponse(parts=[TextPart("The code was ALPHA-7.")])], capture_messages=msgs_second),
        )
        assert r2.sub_id == r1.sub_id
        assert "ALPHA-7" in r2.report
        assert len(msgs_second[0]) >= 3
        assert "ALPHA-7" in str(msgs_second[0])

        # Unknown resume ID returns clean error
        r_bad = await run_subagent(parent, "hi", resume="sub-doesnotexist")
        assert r_bad.error
        assert "cannot resume" in r_bad.report

    asyncio.run(run())


def test_subagent_worktree_isolation_cleans_up_or_keeps_branch(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    _init_git_repo(proj)

    agents_def.set_cli_agents({
        "editor": {
            "description": "Edits files in an isolated worktree.",
            "prompt": "Edit files safely.",
            "tools": ["Read", "Write"],
            "isolation": "worktree",
        },
    })

    async def run():
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            permissions=PermissionPolicy(mode="yolo", root=proj),
        )

        # 1) Clean read-only run with isolation="worktree" -> auto-cleans worktree & branch!
        res_clean = await run_subagent(
            parent, "just look around", mode="explore", isolation="worktree",
            model=scripted_model([ModelResponse(parts=[TextPart("All clean.")])]),
        )
        assert res_clean.worktree_branch == ""
        assert not (proj / ".agent" / "worktrees" / res_clean.sub_id).exists()

        # 2) Write-capable custom agent with isolation: worktree -> keeps branch, leaves main clean!
        edit_model = scripted_model([
            ModelResponse(parts=[ToolCallPart("write_file", {"file_path": "created.txt", "content": "from worktree\n"}, tool_call_id="w1")]),
            ModelResponse(parts=[TextPart("Wrote created.txt in worktree.")]),
        ])
        res_dirty = await run_subagent(parent, "create created.txt", agent="editor", model=edit_model)
        assert res_dirty.worktree_branch == f"swax/{res_dirty.sub_id}"
        assert Path(res_dirty.worktree_path).is_dir()
        assert (Path(res_dirty.worktree_path) / "created.txt").read_text(encoding="utf-8") == "from worktree\n"
        # Main repo must NOT be touched!
        assert not (proj / "created.txt").exists()

    asyncio.run(run())


def test_context_window_tracks_custom_subagents_and_budget_warning(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()

    # Normal custom agent -> appears in window.view(h) parts under id="agents"
    agents_def.set_cli_agents({
        "perf-auditor": {"description": "Profiles hot loops and memory allocations.", "prompt": "Profile."},
    })

    async def run():
        h = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])]),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        view = await window.view(h)
        agents_part = next(p for p in view["parts"] if p["id"] == "agents")
        assert agents_part["title"] == "Custom subagents"
        assert agents_part["tokens"] > 0
        assert any(it["title"] == "perf-auditor" for it in agents_part["items"])
        assert "perf-auditor" in h.ce.system_prompt()

        # Many agents pushing over MAX_CATALOG_CHARS -> triggers warning note
        many = {f"agent-{i:03d}": {"description": "X" * 280, "prompt": "p"} for i in range(70)}
        agents_def.set_cli_agents(many)
        h.ce._instructions = None
        view_big = await window.view(h)
        big_part = next(p for p in view_big["parts"] if p["id"] == "agents")
        assert "exceed" in big_part["note"].lower()

    asyncio.run(run())


# ------------------------------------------------------------------ Phase 3: Swarm & CLI Integration


def test_hub_spawn_and_run_swarm_with_custom_agent(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    agents_def.set_cli_agents({
        "ro-reviewer": {
            "description": "Strict read-only reviewer.",
            "prompt": "REVIEW_PROFILE_MARKER_77",
            "tools": ["read_file", "grep"],
            "effort": "medium",
            "permissionMode": "plan",
        },
    })

    async def run():
        hub = Hub()
        try:
            infos: list[AgentInfo] = []
            sess = await hub.spawn(
                "rev1",
                scripted_model([ModelResponse(parts=[TextPart("looks good")])], capture_infos=infos),
                root=proj,
                agent="ro-reviewer",
                permissions=PermissionPolicy(mode="auto-edit", root=proj),
            )
            assert sess.harness.effort_override == "medium"
            assert sess.harness.ce.permissions.mode == "plan"
            local_tools = set(sess.harness.toolbox.sources["local"].tool_names)
            assert local_tools == {"read_file", "grep"}
            out = await sess.harness.turn("review now")
            assert out == "looks good"
            assert "REVIEW_PROFILE_MARKER_77" in (infos[0].instructions or "")

            # Parallel run_swarm passing `agent="ro-reviewer"`
            lead = await hub.spawn(
                "main",
                scripted_model([ModelResponse(parts=[TextPart("lead ok")])]),
                root=proj,
                coordinator=True,
                permissions=PermissionPolicy(mode="auto-edit", root=proj),
            )
            swarm_infos: list[AgentInfo] = []
            worker_model = scripted_model(
                [ModelResponse(parts=[TextPart("worker done")])],
                capture_infos=swarm_infos,
            )
            results = await hub.run_swarm(
                [{"task": "audit module A", "agent": "ro-reviewer", "model": worker_model}],
                parent=lead.name,
                worktree=False,
            )
            assert len(results) == 1
            assert results[0]["outcome"] == "done"
            assert "REVIEW_PROFILE_MARKER_77" in (swarm_infos[0].instructions or "")
        finally:
            await hub.close()

    asyncio.run(run())


def test_cli_parse_args_agent_and_agents_flags(tmp_path):
    cfg_file = tmp_path / "agents.json"
    cfg_file.write_text(json.dumps({
        "tester": {"description": "Runs tests.", "prompt": "Run pytest.", "tools": ["Read", "Bash"]},
    }), encoding="utf-8")

    args = parse_args(["--agent", "tester", "--agents", str(cfg_file)])
    assert args.agent == "tester"
    assert args.agents == str(cfg_file)

    loaded = agents_def.set_cli_agents(args.agents)
    assert "tester" in loaded
    assert set(loaded["tester"].tools) == {"read_file", "bash", "powershell"}


def test_a_subagent_asked_for_as_a_skill_is_named_as_what_it_is(tmp_path, monkeypatch):
    """Seen with a real model: "use the bug-reader helper" -> read_skill("bug-reader") -> "unknown skill, search again" -> another helper."""
    from swarm.context.engineering import ContextEngineering
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / ".swax"))
    agents_def.create_agent_file("bug-reader", "Lists real bugs")

    def read(name, **who):
        tool = ContextEngineering(base_prompt="x", **who).get_toolset().tools["read_skill"]
        return asyncio.run(tool.function(name))
    assert 'task(agent="bug-reader"' in read("bug-reader") and "search_skills" not in read("bug-reader")
    assert "Unknown skill" in read("nothing-like-it") and "task(" not in read("nothing-like-it")
    assert "task(" not in read("bug-reader", include_todos=False)        # a helper has no helpers


def test_a_helpers_stricter_mode_shares_the_rules_and_never_gets_wider(tmp_path):
    user = PermissionPolicy(mode="yolo", root=tmp_path)
    helper = restrict_permissions(user, "auto-edit")
    user.add_deny("bash:git push*")
    assert helper.evaluate("bash", {"command": "git push origin"}, tmp_path)[0] == "deny"
    user.set_mode("default")
    assert helper.mode == "default" and not helper.full_access            # the user became careful: the helper too
    user.set_mode("yolo")
    assert helper.mode == "auto-edit"
    asked = object()
    helper.prompter = asked
    assert user.prompter is None and helper.prompter is asked
    helper.add_allow("bash:npm test", persist=True)
    assert json.loads((tmp_path / ".agent" / "permissions.json").read_text(encoding="utf-8"))["mode"] == "yolo"
