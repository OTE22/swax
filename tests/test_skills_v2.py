"""Comprehensive tests for Claude-compatible Skills v2 (`context: fork`, `allowed-tools`,
`paths:` auto-activation, `$ARGUMENTS`/`$1`/`${CLAUDE_SKILL_DIR}`, trust-gated `` !`command` ``,
and `create_skill_file`)."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import effort as _effort
from swarm import paths as _paths
from swarm import workspace
from swarm.context import skills
from swarm.context.engineering import ContextEngineering
from swarm.harness import Harness
from swarm.security import trust
from swarm.tools.subagent import run_skill_fork
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def scripted_model(
    responses: list[ModelResponse],
    *,
    capture_infos: list[AgentInfo] | None = None,
) -> FunctionModel:
    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        if capture_infos is not None:
            capture_infos.append(info)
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
    skills.reset_cache()
    trust._this_run.clear()
    yield
    skills.reset_cache()
    trust._this_run.clear()


def _py() -> str:
    return sys.executable.replace("\\", "/")


# ------------------------------------------------------- Frontmatter, Substitutions & Dynamic Commands


def test_skill_frontmatter_meta_vars_and_dynamic_command_trust_gate(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()

    # 1. Ordinary static project skill should NOT trigger trust warning
    static_dir = proj / ".claude" / "skills" / "static-guide"
    static_dir.mkdir(parents=True)
    (static_dir / "SKILL.md").write_text(
        "---\nname: static-guide\ndescription: Static rules\n---\nAlways write docstrings.\n"
        "```bash\n!`echo not-executed-in-fence`\n```\n",
        encoding="utf-8",
    )
    assert not any("static-guide" in w for w in trust.wants(proj))

    # 2. Project skill with dynamic `` !`command` `` triggers trust warning and does NOT run until trusted!
    dyn_dir = proj / ".agent" / "skills" / "live-diff"
    dyn_dir.mkdir(parents=True)
    py = _py()
    (dyn_dir / "SKILL.md").write_text(
        "---\n"
        "name: live-diff\n"
        "description: Inspect live environment\n"
        "argument-hint: <target> <mode>\n"
        "allowed-tools: [Read, Grep, Bash]\n"
        "context: fork\n"
        "effort: high\n"
        "---\n"
        "Dir: ${CLAUDE_SKILL_DIR}\n"
        "Args: $1 / $2 / $ARGUMENTS\n"
        f"Live: !`\"{py}\" -c \"print('DYN' + '_OK_99')\"`\n"
        "```md\n"
        "Fenced example: !`echo never-run`\n"
        "```\n",
        encoding="utf-8",
    )

    wants = trust.wants(proj)
    assert any("run a command inside skill live-diff" in w for w in wants)

    with workspace.use(Workspace(root=proj)):
        sm = skills.meta("live-diff", proj)
        assert sm is not None
        assert sm.context == "fork"
        assert sm.effort == "high"
        assert sm.argument_hint == "<target> <mode>"
        assert set(sm.allowed_tools) == {"read_file", "grep", "bash", "powershell"}
        assert any(name == "live-diff" and "[<target> <mode>]" in desc for name, desc in skills.offered(proj))

        # Untrusted: dynamic command is skipped safely, while dir & arg substitutions still work
        untrusted_body = skills.read_skill("live-diff", arguments="auth strict")
        assert dyn_dir.as_posix() in untrusted_body
        assert "Args: auth / strict / auth strict" in untrusted_body
        assert "DYN_OK_99" not in untrusted_body
        assert "dynamic command skipped: untrusted skill source" in untrusted_body
        # Fenced code block was NOT touched
        assert "Fenced example: !`echo never-run`" in untrusted_body

        # Trusted: dynamic command runs and injects stdout (fenced block still untouched!)
        trust.trust(proj, once=False)
        trusted_body = skills.read_skill("live-diff", arguments="auth strict")
        assert "Live: DYN_OK_99" in trusted_body
        assert "Fenced example: !`echo never-run`" in trusted_body

    # 3. User's own skill in ~/.swax/skills runs dynamic commands without project trust
    own_dir = _paths.own_skills_dir() / "my-helper"
    own_dir.mkdir(parents=True)
    (own_dir / "SKILL.md").write_text(
        f"---\nname: my-helper\ndescription: Mine\n---\nOut: !`\"{py}\" -c \"print('OWN_OK')\"`\n",
        encoding="utf-8",
    )
    skills.reset_cache()
    with workspace.use(Workspace(root=proj)):
        assert "Out: OWN_OK" in skills.read_skill("my-helper")


# ------------------------------------------------------- context: fork Execution


def test_context_fork_skill_runs_in_isolated_subagent(tmp_path, monkeypatch):
    proj = tmp_path / "repo"
    proj.mkdir()
    skill_dir = _paths.own_skills_dir() / "audit-fork"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: audit-fork\n"
        "description: Audits a target in a forked subagent\n"
        "context: fork\n"
        "allowed-tools: [Read, Grep]\n"
        "effort: high\n"
        "---\n"
        "FORK_SKILL_MARKER: audit $ARGUMENTS inside ${SWAX_SKILL_DIR}.\n",
        encoding="utf-8",
    )

    seen_efforts: list[str] = []
    orig_effort = _effort.settings

    def spy_effort(model, spec, room=0, override=""):
        seen_efforts.append(override)
        return orig_effort(model, spec, room, override)

    monkeypatch.setattr(_effort, "settings", spy_effort)

    async def run():
        infos: list[AgentInfo] = []
        parent = Harness(
            scripted_model([ModelResponse(parts=[TextPart("parent")])]),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
        )
        res = await run_skill_fork(
            parent, "audit-fork", "auth.py",
            model=scripted_model([ModelResponse(parts=[TextPart("Fork report: clean.")])], capture_infos=infos),
        )
        assert res.report == "Fork report: clean."
        assert len(parent.history) == 0  # main context stayed untouched!
        assert seen_efforts and seen_efforts[-1] == "high"
        tools = {t.name for t in infos[0].function_tools}
        assert {"read_file", "grep"}.issubset(tools)
        assert "write_file" not in tools
        assert "bash" not in tools
        assert "FORK_SKILL_MARKER: audit auth.py" in (infos[0].instructions or "")

    asyncio.run(run())


# ------------------------------------------------------- Path-Scoped Activation & Scaffolding


def test_path_scoped_skills_and_create_skill_file(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    created = skills.create_skill_file(
        "sql-migrations",
        "Safe SQL migration checklist",
        project=True,
        fork=True,
        paths=["migrations/*.sql", "**/*.sql"],
        root=proj,
    )
    assert created == proj / ".agent" / "skills" / "sql-migrations" / "SKILL.md"
    assert created.is_file()

    with workspace.use(Workspace(root=proj)):
        # Path-scoped skill does NOT bloat static system prompt
        assert "- sql-migrations:" not in skills.skills_prompt()
        # Matches .sql files, not .py files
        assert skills.for_paths(["src/app.py"]) == []
        assert skills.for_paths(["migrations/001_init.sql"]) == ["sql-migrations"]

        # ContextEngineering live_block surfaces it once a matching file is seen!
        ce = ContextEngineering(include_skills_tool=True)
        assert "sql-migrations" not in ce.live_block()
        ce.freshness.seen["migrations/001_init.sql"] = 1
        assert "sql-migrations" in ce.live_block()
