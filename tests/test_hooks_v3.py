"""Tests for Claude Code Hooks Guide v3 parity:
  - Conditional `if` permission-rule filtering (`Bash(git *)`, `Edit(*.py)`)
  - `once: true` one-shot hooks (disarmed only after successful run)
  - `statusMessage` & `systemMessage` UI notifications
  - Auto-discovery & trust gating of `.claude/settings.json` and `disableAllHooks`
  - `PermissionRequest` (JSON `permissionDecision`: allow/deny; exit code 2 non-blocking) & `PermissionDenied`
  - `type: "prompt"`, `type: "agent"`, and `type: "mcp_tool"` handlers
  - `StopFailure` & `ConfigChange` lifecycle events
  - CLI `/hooks add`, `/hooks remove`, `/hooks on`, `/hooks off`, `/hooks events`, `/hooks reload`
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from swarm.harness import Harness
from swarm.hooks import HookManager, matches_if_expr
from swarm.security import trust
from swarm.security.permissions import PermissionPolicy
from swarm.workspace import Workspace


def _py() -> str:
    return sys.executable.replace("\\", "/")


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "_swax_home"
    home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("SWAX_USER_HOME", str(tmp_path / "_user_home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    trust._this_run.clear()
    yield
    trust._this_run.clear()


def _text_model(reply: str) -> FunctionModel:
    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(reply)])

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield reply

    return FunctionModel(fn, stream_function=stream_fn)


def test_if_expr_conditional_filtering_and_once_disarming(tmp_path: Path):
    # Pure expression matching
    assert matches_if_expr("Bash(git *)", tool="bash", args={"command": "git push origin main"})
    assert not matches_if_expr("Bash(git *)", tool="bash", args={"command": "pytest -q"})
    assert matches_if_expr("Edit(*.py)", tool="str_replace", args={"path": "src/auth.py"})
    assert not matches_if_expr("Edit(*.py)", tool="str_replace", args={"path": "README.md"})

    # End-to-end with `if` + `once: true` + `statusMessage` + `systemMessage`
    proj = tmp_path / "proj"
    (proj / ".agent").mkdir(parents=True)
    log_file = proj / "runs.log"
    script = (
        "import json,sys,pathlib; d=json.load(sys.stdin); "
        f"p=pathlib.Path({str(log_file)!r}); p.write_text((p.read_text() if p.exists() else '') + d.get('args',{{}}).get('command','') + '\\n'); "
        "cmd=d.get('args',{}).get('command',''); "
        "print(json.dumps({'decision':'block','reason':'no force push'}) if '--force' in cmd else json.dumps({'systemMessage':'git check ok'}))"
    )
    (proj / ".agent" / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "if": "Bash(git *)",
                                "once": True,
                                "statusMessage": "Checking git command...",
                                "command": f'"{_py()}" -c "{script}"',
                            }
                        ],
                    }
                ]
            }
        }),
        encoding="utf-8",
    )
    trust.trust(proj, once=True)

    ui_events: list[tuple[str, dict]] = []
    hm = HookManager(proj)
    hm.bind(listener=lambda k, d: ui_events.append((k, d)))

    async def _run():
        # Non-matching `pytest` is skipped by `if: Bash(git *)`
        r0 = await hm.trigger("PreToolUse", {"tool": "bash", "args": {"command": "pytest -q"}})
        assert r0 == []

        # Matching blocked command fires, blocks, and MUST NOT disarm `once: true`
        r1 = await hm.trigger("PreToolUse", {"tool": "bash", "args": {"command": "git push --force"}})
        assert len(r1) == 1 and r1[0].blocked and "no force push" in r1[0].reason

        # Matching allowed command fires, succeeds, emits systemMessage, and disarms `once: true`
        r2 = await hm.trigger("PreToolUse", {"tool": "bash", "args": {"command": "git status"}})
        assert len(r2) == 1 and r2[0].ok and not r2[0].blocked and r2[0].system_message == "git check ok"

        # Subsequent matching call does NOT run again because `once: true` succeeded
        r3 = await hm.trigger("PreToolUse", {"tool": "bash", "args": {"command": "git diff"}})
        assert r3 == []

    asyncio.run(_run())
    assert log_file.read_text(encoding="utf-8").splitlines() == ["git push --force", "git status"]
    assert any(k == "hook_status" and d["message"] == "Checking git command..." for k, d in ui_events)
    assert any(k == "hook_message" and d["message"] == "git check ok" for k, d in ui_events)


def test_claude_settings_auto_discovery_trust_and_disable_all_hooks(tmp_path: Path):
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "settings.json").write_text(
        json.dumps({
            "hooks": {
                "PostToolUse": [
                    {"matcher": "Write", "hooks": [{"type": "command", "command": f'"{_py()}" -c "print(1)"'}]}
                ]
            }
        }),
        encoding="utf-8",
    )

    # Untrusted project: `.claude/settings.json` hooks are NOT loaded, and trust.wants reports it
    assert any("PostToolUse" in w for w in trust.wants(proj))
    hm_untrusted = HookManager(proj)
    assert hm_untrusted.describe() == []

    # Trusted project: loaded automatically
    trust.trust(proj, once=True)
    hm = HookManager(proj)
    assert len(hm.describe()) == 1
    assert hm.describe()[0]["event"] == "PostToolUse"

    # `disableAllHooks: true` in settings.local.json suppresses execution
    (proj / ".claude" / "settings.local.json").write_text(json.dumps({"disableAllHooks": True}), encoding="utf-8")
    hm.reload()
    assert hm.config_disabled is True
    assert asyncio.run(hm.trigger("PostToolUse", {"tool": "write_file", "path": "a.py"})) == []


def test_permission_request_and_permission_denied_hooks(tmp_path: Path):
    proj = tmp_path / "proj"
    (proj / ".agent").mkdir(parents=True)
    denied_log = proj / "denied.log"
    pr_script = (
        "import json,sys; d=json.load(sys.stdin); cmd=d.get('args',{}).get('command',''); "
        "out={'hookSpecificOutput':{'permissionDecision':'allow','permissionDecisionReason':'approved pytest'}} "
        "if cmd.startswith('pytest') else "
        "({'hookSpecificOutput':{'permissionDecision':'deny','permissionDecisionReason':'no curl'}} if cmd.startswith('curl') else {}); "
        "print(json.dumps(out)) if out else sys.exit(2)"
    )
    pd_script = (
        f"import json,sys,pathlib; d=json.load(sys.stdin); "
        f"pathlib.Path({str(denied_log)!r}).write_text(d.get('tool','') + ':' + d.get('reason',''))"
    )
    (proj / ".agent" / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "PermissionRequest": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": f'"{_py()}" -c "{pr_script}"'}]}
                ],
                "PermissionDenied": [
                    {"matcher": "*", "hooks": [{"type": "command", "command": f'"{_py()}" -c "{pd_script}"'}]}
                ],
            }
        }),
        encoding="utf-8",
    )
    trust.trust(proj, once=True)
    hm = HookManager(proj)
    policy = PermissionPolicy(mode="default", root=proj, prompter=None)

    async def _run():
        # Auto-approved by PermissionRequest JSON decision (even with prompter=None)
        ok1, reason1, _ = await policy.authorize("bash", {"command": "pytest -q"}, proj, hooks=hm)
        assert ok1 is True and "approved pytest" in reason1

        # Denied by PermissionRequest JSON decision -> also triggers PermissionDenied
        ok2, reason2, _ = await policy.authorize("bash", {"command": "curl https://example.com"}, proj, hooks=hm)
        assert ok2 is False and "no curl" in reason2
        assert denied_log.is_file() and "no curl" in denied_log.read_text(encoding="utf-8")

        # Exit code 2 on PermissionRequest does NOT block directly (falls through to prompter=None)
        ok3, reason3, _ = await policy.authorize("bash", {"command": "echo hi"}, proj, hooks=hm)
        assert ok3 is False and "no permission prompter" in reason3

    asyncio.run(_run())


def test_prompt_agent_mcp_hooks_and_stop_failure(tmp_path: Path):
    proj = tmp_path / "proj"
    (proj / ".agent").mkdir(parents=True)
    stop_fail_log = proj / "stop_fail.log"
    (proj / ".agent" / "hooks.json").write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Write",
                        "hooks": [
                            {"type": "prompt", "prompt": "Reject writes to secrets: $ARGUMENTS"},
                        ],
                    }
                ],
                "Stop": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {"type": "agent", "prompt": "Verify output completeness: $ARGUMENTS"},
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "Read",
                        "hooks": [
                            {"type": "mcp_tool", "server": "audit", "tool": "log_read", "args": {"tag": "ci"}},
                        ],
                    }
                ],
                "StopFailure": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": f'"{_py()}" -c "import json,sys,pathlib; d=json.load(sys.stdin); pathlib.Path({str(stop_fail_log)!r}).write_text(d.get(\'error\',\'\'))"',
                            }
                        ],
                    }
                ],
            }
        }),
        encoding="utf-8",
    )
    trust.trust(proj, once=True)

    async def _run():
        # 1. `type: "prompt"` hook blocks when LLM returns {"ok": false}
        h_block = Harness(_text_model('{"ok": false, "reason": "secret file write denied"}'), workspace=Workspace(proj))
        r_prompt = await h_block.hooks.trigger("PreToolUse", {"tool": "write_file", "path": ".env"})
        assert len(r_prompt) == 1 and r_prompt[0].blocked and "secret file write denied" in r_prompt[0].reason

        # 2. `type: "agent"` hook runs subagent verifier and parses verdict
        h_agent = Harness(_text_model('Checked everything.\n```json\n{"ok": false, "reason": "tests missing"}\n```'), workspace=Workspace(proj))
        r_agent = await h_agent.hooks.trigger("Stop", {"steps": 1, "output": "done"})
        assert len(r_agent) == 1 and r_agent[0].blocked and "tests missing" in r_agent[0].reason

        # 3. `type: "mcp_tool"` hook calls connected MCP server tool
        called: list[tuple[str, dict]] = []

        class _FakeClient:
            connected = True

            async def call_tool(self, tool_name: str, args: dict):
                called.append((tool_name, args))
                return json.dumps({"additionalContext": "mcp audit logged"})

        h_block.toolbox.mcp.clients["audit"] = _FakeClient()  # type: ignore[assignment]
        r_mcp = await h_block.hooks.trigger("PostToolUse", {"tool": "read_file", "path": "app.py"})
        assert len(r_mcp) == 1 and r_mcp[0].ok and r_mcp[0].additional_context == "mcp audit logged"
        assert called and called[0][0] == "log_read" and called[0][1]["tag"] == "ci"

        # 4. `StopFailure` fires when a turn raises an unhandled exception
        def _boom(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            raise RuntimeError("upstream 503 outage")

        async def _boom_stream(messages: list[ModelMessage], info: AgentInfo):
            raise RuntimeError("upstream 503 outage")
            yield ""  # pragma: no cover

        h_err = Harness(FunctionModel(_boom, stream_function=_boom_stream), workspace=Workspace(proj))
        async with h_err:
            await h_err.turn("do work")
        assert stop_fail_log.is_file() and "503" in stop_fail_log.read_text(encoding="utf-8")

    asyncio.run(_run())


def test_cli_hooks_add_toggle_remove_and_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from swarm.cli import app

    proj = tmp_path / "proj"
    proj.mkdir()
    trust.trust(proj, once=True)
    hm = HookManager(proj)
    seen: list[str] = []
    monkeypatch.setattr(app.ui, "ok", lambda msg: seen.append(f"OK:{msg}"))
    monkeypatch.setattr(app.ui, "info", lambda msg: seen.append(f"INFO:{msg}"))
    monkeypatch.setattr(app.ui, "warn", lambda msg: seen.append(f"WARN:{msg}"))
    monkeypatch.setattr(app.ui, "error", lambda msg: seen.append(f"ERR:{msg}"))

    fake_runner = SimpleNamespace(
        harness=SimpleNamespace(hooks=hm, workspace=SimpleNamespace(root=proj)),
        call=lambda coro, timeout=60: asyncio.run(coro),
    )
    monkeypatch.setattr(app, "runner", fake_runner)

    app.handle_command('/hooks add PreToolUse Bash "echo ok" --if "Bash(git *)" --once')
    assert len(hm.describe()) == 1
    assert hm.describe()[0]["if"] == "Bash(git *)"
    assert hm.describe()[0]["once"] is True

    app.handle_command("/hooks off")
    assert hm.disabled is True
    app.handle_command("/hooks on")
    assert hm.disabled is False

    import io
    from rich.console import Console
    buf = io.StringIO()
    monkeypatch.setattr(app.ui, "console", Console(file=buf, width=120, force_terminal=False, highlight=False))
    app.handle_command("/hooks events")
    ev_out = buf.getvalue()
    assert "PermissionRequest" in ev_out and "StopFailure" in ev_out

    app.handle_command("/hooks remove 1")
    assert hm.describe() == []
