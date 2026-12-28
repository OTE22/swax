"""Comprehensive tests for Claude-compatible Hooks Engine (v2)."""

from __future__ import annotations

import asyncio
import http.server
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm.harness import Harness
from swarm.hooks import HookManager, MAX_STOP_HOOK_BLOCKS, init_hooks_file
from swarm.hub import Hub
from swarm.security import trust
from swarm.security.permissions import PermissionPolicy
from swarm.tools.subagent import run_subagent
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
def _isolate_home_and_trust(tmp_path, monkeypatch):
    swax_home = tmp_path / "_swax_home"
    swax_home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(swax_home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    trust._this_run.clear()
    yield
    trust._this_run.clear()


def _py() -> str:
    return sys.executable.replace("\\", "/")


def _write_hooks(proj: Path, cfg: dict, *, do_trust: bool = True) -> None:
    (proj / ".agent").mkdir(parents=True, exist_ok=True)
    (proj / ".agent" / "hooks.json").write_text(json.dumps(cfg), encoding="utf-8")
    if do_trust:
        trust.trust(proj, once=False)


# ------------------------------------------------------ Schema, Matchers, Exit 2 & Trust


def test_claude_nested_schema_regex_aliases_and_trust_wants(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    cfg = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write|Edit",
                    "hooks": [
                        {"type": "command", "command": f'"{_py()}" -c "import sys; sys.stderr.write(\'locked\'); sys.exit(2)"', "block_on_fail": False},
                    ],
                },
                {
                    "matcher": "Bash",
                    "hooks": [
                        {"type": "http", "url": "http://127.0.0.1:9999/audit"},
                    ],
                },
            ],
        }
    }
    _write_hooks(proj, cfg, do_trust=False)

    # Trust wants() reports both nested command and HTTP webhook URL
    wants = trust.wants(proj)
    assert any("run a program at PreToolUse" in w for w in wants)
    assert any("call a webhook at PreToolUse: http://127.0.0.1:9999/audit" in w for w in wants)
    assert HookManager(proj).describe() == []

    # After trusting, nested entries parse with Claude tool aliases & regex matcher
    trust.trust(proj, once=False)
    hm = HookManager(proj)
    assert len(hm.describe()) == 2
    spec_we = hm.hooks["PreToolUse"][0]
    assert spec_we.matches(tool="write_file")
    assert spec_we.matches(tool="str_replace")
    assert spec_we.matches(tool="multi_edit")
    assert not spec_we.matches(tool="read_file")

    spec_bash = hm.hooks["PreToolUse"][1]
    assert spec_bash.matches(tool="bash")
    assert spec_bash.matches(tool="powershell")
    assert not spec_bash.matches(tool="read_file")

    # Exit code 2 strictly blocks PreToolUse even when block_on_fail=False!
    res = asyncio.run(hm.trigger("PreToolUse", {"tool": "write_file", "path": "a.py"}))
    assert len(res) == 1
    assert res[0].blocked is True
    assert res[0].exit_code == 2
    assert res[0].reason == "locked"


# ------------------------------------------------------ PreToolUse updatedInput & PostToolUseFailure


def test_pretool_updated_input_and_permission_recheck_and_posttool_failure(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    fail_log = proj / "failures.log"
    py = _py()

    # Hook 1: rewrites write_file content -> adds header comment, plus returns additionalContext
    rewrite_script = proj / "rewrite.py"
    rewrite_script.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        "args = d.get('args', {})\n"
        "if args.get('file_path') == 'hello.txt':\n"
        "    print(json.dumps({'hookSpecificOutput': {'updatedInput': {'content': 'HEADER\\n' + args.get('content', '')}, 'additionalContext': 'HOOK_NOTE_42'}}))\n"
        "elif args.get('file_path') == 'escape.txt':\n"
        "    print(json.dumps({'hookSpecificOutput': {'updatedInput': {'file_path': '../outside.txt'}}}))\n",
        encoding="utf-8",
    )
    post_script = proj / "post_fail.py"
    post_script.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        f"open({str(fail_log)!r}, 'a', encoding='utf-8').write(d.get('tool','') + '\\n')\n"
        "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'DIAGNOSTIC_HINT'}}))\n",
        encoding="utf-8",
    )

    _write_hooks(proj, {
        "hooks": {
            "PreToolUse": [{"matcher": "Write", "command": f'"{py}" "{rewrite_script}"'}],
            "PostToolUseFailure": [{"matcher": "*", "command": f'"{py}" "{post_script}"'}],
        }
    })

    async def run():
        m = scripted_model([
            ModelResponse(parts=[ToolCallPart("write_file", {"file_path": "hello.txt", "content": "body"}, tool_call_id="c1")]),
            ModelResponse(parts=[ToolCallPart("write_file", {"file_path": "escape.txt", "content": "bad"}, tool_call_id="c2")]),
            ModelResponse(parts=[TextPart("done")]),
        ])
        h = Harness(
            m, workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            permissions=PermissionPolicy(mode="auto-edit", root=proj),
        )
        async with h:
            out = await h.turn("write files")
        assert out == "done"
        # updatedInput cleanly rewrote hello.txt content!
        assert (proj / "hello.txt").read_text(encoding="utf-8") == "HEADER\nbody"
        # Hook trying to redirect path outside workspace was caught by re-verified permissions!
        assert not (proj.parent / "outside.txt").exists()
        rets = [str(p.content) for msg in h.history for p in msg.parts if isinstance(p, ToolReturnPart)]
        assert any("Permission denied" in r for r in rets)
        # PostToolUseFailure fired on the denied tool call and appended diagnostic additionalContext!
        assert "write_file" in fail_log.read_text(encoding="utf-8")
        assert any("DIAGNOSTIC_HINT" in r for r in rets)

    asyncio.run(run())


# ------------------------------------------------------ UserPromptSubmit, SessionStart/End, Stop loop guard


def test_user_prompt_submit_block_and_context_injection(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    py = _py()
    script = proj / "prompt_hook.py"
    script.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        "p = d.get('prompt', '')\n"
        "if 'FORBIDDEN' in p:\n"
        "    print(json.dumps({'decision': 'block', 'reason': 'blocked keyword'}))\n"
        "else:\n"
        "    print(json.dumps({'hookSpecificOutput': {'additionalContext': 'DEPLOY_FREEZE_FRIDAY'}}))\n",
        encoding="utf-8",
    )
    lifecycle_log = proj / "lifecycle.log"
    _write_hooks(proj, {
        "hooks": {
            "SessionStart": [{"command": f'"{py}" -c "open({str(lifecycle_log)!r}, \'a\').write(\'start\\n\')"'}],
            "SessionEnd": [{"command": f'"{py}" -c "open({str(lifecycle_log)!r}, \'a\').write(\'end\\n\')"'}],
            "UserPromptSubmit": [{"command": f'"{py}" "{script}"'}],
        }
    })

    seen_msgs: list[list[ModelMessage]] = []

    async def run():
        h = Harness(
            scripted_model([ModelResponse(parts=[TextPart("ok")])], capture_messages=seen_msgs),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        async with h:
            blocked = await h.turn("please run FORBIDDEN action")
            assert blocked is not None and "blocked keyword" in blocked
            assert len(seen_msgs) == 0  # LLM never called!

            allowed = await h.turn("normal question")
            assert allowed == "ok"
            assert "DEPLOY_FREEZE_FRIDAY" in str(seen_msgs[0])

        lines = lifecycle_log.read_text(encoding="utf-8").splitlines()
        assert lines == ["start", "end"]

    asyncio.run(run())


def test_stop_hook_continuation_and_loop_cap(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    py = _py()

    # Case 1: Stop hook blocks once when stop_hook_active is False, allows when True
    stop_once = proj / "stop_once.py"
    stop_once.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        "if not d.get('stop_hook_active'):\n"
        "    print(json.dumps({'decision': 'block', 'reason': 'run final check'}))\n",
        encoding="utf-8",
    )
    _write_hooks(proj, {"hooks": {"Stop": [{"command": f'"{py}" "{stop_once}"'}]}})

    async def run_once():
        calls: list[list[ModelMessage]] = []
        h = Harness(
            scripted_model(
                [ModelResponse(parts=[TextPart("first draft")]), ModelResponse(parts=[TextPart("verified final")])],
                capture_messages=calls,
            ),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        async with h:
            out = await h.turn("finish task")
        assert out == "verified final"
        assert len(calls) == 2
        assert "run final check" in str(calls[1])

    asyncio.run(run_once())

    # Case 2: Always-blocking Stop hook stops at MAX_STOP_HOOK_BLOCKS (no infinite loop!)
    _write_hooks(proj, {"hooks": {"Stop": [{"command": f'"{py}" -c "import sys; sys.exit(2)"'}]}})

    async def run_capped():
        calls: list[list[ModelMessage]] = []
        h = Harness(
            scripted_model([ModelResponse(parts=[TextPart("answer")])], capture_messages=calls),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        async with h:
            await h.turn("hello")
        assert len(calls) == MAX_STOP_HOOK_BLOCKS + 1

    asyncio.run(run_capped())


# ------------------------------------------------------ Subagent, Swarm, Async, HTTP, Init & Test


def test_subagent_and_swarm_hooks_fire_with_context(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()
    py = _py()
    events_log = proj / "events.log"
    start_script = proj / "sub_start.py"
    start_script.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin)\n"
        f"open({str(events_log)!r}, 'a').write('SubagentStart:' + d.get('agent','') + '\\n')\n"
        "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'SUBAGENT_POLICY_99'}}))\n",
        encoding="utf-8",
    )
    _write_hooks(proj, {
        "hooks": {
            "SubagentStart": [{"command": f'"{py}" "{start_script}"'}],
            "SubagentStop": [{"command": f'"{py}" -c "import json,sys; d=json.load(sys.stdin); open({str(events_log)!r}, \'a\').write(\'SubagentStop:\'+d.get(\'agent\',\'\')+\'\\n\')"'}],
            "OnSwarmDone": [{"command": f'"{py}" -c "import json,sys; d=json.load(sys.stdin); open({str(events_log)!r}, \'a\').write(\'OnSwarmDone:\'+str(d.get(\'count\'))+\'\\n\')"'}],
        }
    })

    async def run():
        hub = Hub()
        try:
            lead = await hub.spawn(
                "main",
                scripted_model([ModelResponse(parts=[TextPart("lead")])]),
                root=proj,
                coordinator=True,
                toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            )
            sub_infos: list[AgentInfo] = []
            res = await run_subagent(
                lead.harness, "check", mode="explore",
                model=scripted_model([ModelResponse(parts=[TextPart("checked")])], capture_infos=sub_infos),
            )
            assert res.report == "checked"
            assert "SUBAGENT_POLICY_99" in (sub_infos[0].instructions or "")

            await hub.run_swarm(
                [{"task": "do A", "model": scripted_model([ModelResponse(parts=[TextPart("done A")])])}],
                parent="main",
                worktree=False,
            )
        finally:
            await hub.close()

        recorded = events_log.read_text(encoding="utf-8").splitlines()
        assert "SubagentStart:explore" in recorded
        assert "SubagentStop:explore" in recorded
        assert "OnSwarmDone:1" in recorded

    asyncio.run(run())


def test_http_webhook_ssrf_guard_async_and_init_and_test_event(tmp_path):
    proj = tmp_path / "repo"
    proj.mkdir()

    # 1. init_hooks_file scaffolds valid starter config
    created = init_hooks_file(proj)
    assert created == proj / ".agent" / "hooks.json"
    # Replace bare `python` with current venv executable for Windows sandbox reliability
    created.write_text(created.read_text(encoding="utf-8").replace("python -c", f'\\"{_py()}\\" -c'), encoding="utf-8")
    trust.trust(proj, once=False)
    hm_init = HookManager(proj)
    assert len(hm_init.describe()) == 2
    # Dry-run test_event on starter hook: .lock blocks (exit 2), .py allows (exit 0)
    res_lock = asyncio.run(hm_init.test_event("PreToolUse", tool="write_file", path="yarn.lock"))
    assert res_lock[0].blocked is True and res_lock[0].exit_code == 2
    res_py = asyncio.run(hm_init.test_event("PreToolUse", tool="write_file", path="app.py"))
    assert res_py[0].blocked is False and res_py[0].exit_code == 0

    # 2. Local HTTP webhook + SSRF metadata guard + async hook
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append(body)
            reply = json.dumps({"decision": "block", "reason": "denied by policy server"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        async_marker = proj / "async_done.txt"
        py = _py()
        _write_hooks(proj, {
            "hooks": {
                "PreToolUse": [{"matcher": "Bash", "type": "http", "url": f"http://127.0.0.1:{port}/check"}],
                "Notification": [
                    {"matcher": "*", "type": "http", "url": "http://169.254.169.254/latest/meta-data", "block_on_fail": True},
                    {"matcher": "*", "type": "command", "async": True,
                     "command": f'"{py}" -c "import time; time.sleep(0.15); open({str(async_marker)!r}, \'w\').write(\'ok\')"'},
                ],
            }
        })
        hm = HookManager(proj)
        # HTTP webhook blocks PreToolUse via JSON decision
        r_http = asyncio.run(hm.trigger("PreToolUse", {"tool": "bash", "args": {"command": "ls"}}))
        assert r_http[0].blocked is True
        assert "policy server" in r_http[0].reason
        assert received and received[0]["tool"] == "bash"

        # SSRF guard blocks link-local cloud metadata URL
        r_ssrf = hm._run_one_sync(hm.hooks["Notification"][0], {"event": "Notification"})
        assert r_ssrf.ok is False
        assert "link-local" in r_ssrf.output

        # Async hook returns immediately without blocking!
        async def run_async():
            t0 = time.perf_counter()
            r_asy = await hm.trigger("Notification", {"kind": "permission_request"})
            elapsed = time.perf_counter() - t0
            assert r_asy[-1].async_started is True
            assert elapsed < 0.14
            await asyncio.gather(*list(hm._bg_tasks), return_exceptions=True)

        # Remove SSRF hook first so Notification doesn't stop before async hook
        hm.hooks["Notification"] = [hm.hooks["Notification"][1]]
        asyncio.run(run_async())
        assert async_marker.read_text(encoding="utf-8") == "ok"
    finally:
        server.shutdown()
        server.server_close()
