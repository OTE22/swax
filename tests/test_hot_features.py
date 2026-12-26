"""Deep tests for Checkpoints (/rewind), Project Memory (SWAX.md + /remember),
Lifecycle Hooks (PreToolUse / PostEdit), AST Repo Map, Multimodal Vision (@image),
and Live Web Mission Control Cockpit (swax --web).
"""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.request
from pathlib import Path

from pydantic_ai.messages import BinaryContent, ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import workspace
from swarm.checkpoints import CheckpointManager
from swarm.cli.app import parse_args
from swarm.cli.web import WebCockpit
from swarm.context import memory
from swarm.context.todos import Todo
from swarm.context.vision import parse_prompt_with_images
from swarm.harness import Harness
from swarm.hub import Hub
from swarm.security.permissions import PermissionPolicy, QueuePermissionPrompter
from swarm.tools.repo_map import repo_map
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def scripted(*steps: ModelResponse, seen_messages: list | None = None) -> FunctionModel:
    idx = 0

    def next_resp(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        if seen_messages is not None:
            seen_messages.append(list(messages))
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


# ------------------------------------ 1. Time-Travel Checkpoints & /rewind


def test_checkpoints_diff_and_full_rewind_files_and_history(tmp_path, monkeypatch):
    """CheckpointManager captures files + Harness history/todos and rewinds all changes cleanly."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "remove_me_later.py").write_text("old = True\n", encoding="utf-8")

    async def run():
        h = Harness(
            scripted(ModelResponse(parts=[TextPart("turn 1")]), ModelResponse(parts=[TextPart("turn 2")])),
            workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        async with h:
            await h.turn("first prompt")
            h.ce.todos.items = [Todo(content="Step 1", activeForm="Doing step 1", status="done")]
            cp = CheckpointManager(proj)
            rec = cp.create(h, label="before risky refactor")

            # Mutate workspace + history after checkpoint
            (proj / "keep.py").write_text("x = 999\n", encoding="utf-8")
            (proj / "remove_me_later.py").unlink()
            (proj / "extra_new.py").write_text("junk\n", encoding="utf-8")
            await h.turn("second prompt")
            assert len(h.history) > rec.message_count

            d = cp.diff(rec.cp_id)
            assert d["modified_since"] == ["keep.py"]
            assert d["deleted_since"] == ["remove_me_later.py"]
            assert d["added_since"] == ["extra_new.py"]

            res = cp.rewind(rec.cp_id, h)
            assert res["files_restored"] == 2
            assert res["files_removed"] == 1
            assert res["history_restored"] is True
            assert (proj / "keep.py").read_text(encoding="utf-8") == "x = 1\n"
            assert (proj / "remove_me_later.py").read_text(encoding="utf-8") == "old = True\n"
            assert not (proj / "extra_new.py").exists()
            assert len(h.history) == rec.message_count
            assert [t.content for t in h.ce.todos.items] == ["Step 1"]

    asyncio.run(run())


# ------------------------------------ 2. Project Memory (SWAX.md + /remember)


def test_project_memory_swax_md_and_remember_injected_into_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    proj = tmp_path / "repo"
    proj.mkdir()
    (proj / "SWAX.md").write_text("Always use strict mypy typing.\n", encoding="utf-8")

    memory.remember(proj, "Run pytest with -q flag")
    memory.remember(proj, "Prefer pathlib over os.path", global_scope=True)

    mem = memory.list_memories(proj)
    assert any("pytest with -q" in x for x in mem["project"])
    assert any("pathlib" in x for x in mem["global"])

    with workspace.use(Workspace(root=proj, name="main")):
        h = Harness(scripted(ModelResponse(parts=[TextPart("ok")])),
                    workspace=Workspace(root=proj, name="main"),
                    toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
        sys_p = h.ce.system_prompt()
        assert "Always use strict mypy typing." in sys_p
        assert "Run pytest with -q flag" in sys_p
        assert "Prefer pathlib over os.path" in sys_p

    assert memory.forget_memory(proj, "1") is True
    assert memory.list_memories(proj)["project"] == []


# ------------------------------------ 3. Lifecycle Hooks (PreToolUse + PostEdit)


def test_lifecycle_hooks_pre_tool_block_and_post_edit_trigger(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    """PreToolUse hook blocks protected file edits; PostEdit hook runs automatically after allowed edits."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    proj = tmp_path / "hook_proj"
    (proj / ".agent").mkdir(parents=True)
    marker = proj / "post_edit_ran.txt"

    py = sys.executable.replace("\\", "/")
    marker_s = str(marker).replace("\\", "/")
    hooks_cfg = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "protected.sql",
                    "command": f'"{py}" -c "import sys; print(\'protected migration file\'); sys.exit(1)"',
                    "block_on_fail": True,
                }
            ],
            "PostEdit": [
                {
                    "matcher": "*.py",
                    "command": f'"{py}" -c "open(\'{marker_s}\', \'w\').write(\'{{path}}\')"',
                }
            ],
        }
    }
    (proj / ".agent" / "hooks.json").write_text(json.dumps(hooks_cfg), encoding="utf-8")

    async def run():
        m = scripted(
            ModelResponse(parts=[ToolCallPart(
                "write_file", {"file_path": "protected.sql", "content": "DROP TABLE x;"}, tool_call_id="t1",
            )]),
            ModelResponse(parts=[ToolCallPart(
                "write_file", {"file_path": "app.py", "content": "print(1)\n"}, tool_call_id="t2",
            )]),
            ModelResponse(parts=[TextPart("finished")]),
        )
        h = Harness(
            m, workspace=Workspace(root=proj, name="main"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            permissions=PermissionPolicy(mode="yolo", root=proj),
        )
        async with h:
            out = await h.turn("edit protected.sql then app.py")
        assert out == "finished"
        # protected.sql was BLOCKED by PreToolUse hook!
        assert not (proj / "protected.sql").exists()
        rets = [str(p.content) for msg in h.history for p in msg.parts if isinstance(p, ToolReturnPart)]
        assert any("Blocked by PreToolUse hook" in r and "protected migration file" in r for r in rets)
        # app.py succeeded AND PostEdit hook ran!
        assert (proj / "app.py").read_text(encoding="utf-8") == "print(1)\n"
        assert marker.read_text(encoding="utf-8") == "app.py"

    asyncio.run(run())


# ------------------------------------ 4. Fast AST Repo Map


def test_ast_repo_map_extracts_python_and_ts_symbols(tmp_path):
    (tmp_path / "service.py").write_text(
        "class AuthService:\n    def verify(self, token):\n        return bool(token)\n\n"
        "async def run_job(job_id):\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "client.ts").write_text(
        "export interface User { id: string }\nexport async function fetchUser(id: string) {}\n",
        encoding="utf-8",
    )
    with workspace.use(Workspace(root=tmp_path, name="main")):
        out = repo_map(".")
    assert "class AuthService" in out
    assert "def verify(token)" in out
    assert "async def run_job(job_id)" in out
    assert "interface User" in out
    assert "function fetchUser" in out


# ------------------------------------ 5. Multimodal Vision (`@image.png`)


def test_multimodal_vision_attaches_binary_content_in_harness(tmp_path):
    # Minimal valid 1x1 PNG header bytes
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    (tmp_path / "bug.png").write_bytes(png_bytes)

    payload, attached = parse_prompt_with_images("Fix the header overlap in @bug.png please", tmp_path)
    assert len(attached) == 1
    assert isinstance(payload, list)
    assert isinstance(payload[1], BinaryContent)
    assert payload[1].media_type == "image/png"
    assert payload[1].data == png_bytes

    # End-to-end through Harness.turn()
    seen: list = []

    async def run():
        h = Harness(
            scripted(ModelResponse(parts=[TextPart("saw the screenshot")]), seen_messages=seen),
            workspace=Workspace(root=tmp_path, name="main"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
        )
        async with h:
            out = await h.turn("Look at @bug.png")
        assert out == "saw the screenshot"
        assert any(isinstance(item, BinaryContent) for msg in seen[0] for p in msg.parts
                   if isinstance(getattr(p, "content", None), list) for item in p.content)

    asyncio.run(run())


# ------------------------------------ 6. Live Web Mission Control Cockpit


def test_web_mission_control_dashboard_state_board_and_perm_api(tmp_path):
    """WebCockpit serves the HTML dashboard, live JSON state, board mutations, and permission approval API."""
    a = parse_args(["--web", "--web-port", "9090"])
    assert a.web is True and a.web_port == 9090

    async def run():
        hub = Hub()
        perms = PermissionPolicy(mode="default", root=tmp_path, prompter=QueuePermissionPrompter(hub))
        cockpit = WebCockpit(hub, host="127.0.0.1", port=0, permissions=perms)
        try:
            await hub.spawn("main", scripted(ModelResponse(parts=[TextPart("ok")])), root=tmp_path,
                            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False), permissions=perms)
            await cockpit.start()

            def _get(path: str):
                with urllib.request.urlopen(urllib.request.Request(
                        cockpit.url + path, headers={"X-Swax-Key": cockpit._key}), timeout=5) as r:
                    return r.status, r.read().decode("utf-8")

            def _post(path: str, data: dict):
                req = urllib.request.Request(
                    cockpit.url + path,
                    data=json.dumps(data).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Swax-Key": cockpit._key},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            st_html, html = await asyncio.to_thread(_get, "/")
            assert st_html == 200 and "SWAX MISSION CONTROL" in html

            st_board, res_board = await asyncio.to_thread(
                _post, "/api/board", {"action": "add_task", "title": "Ship v1"})
            assert st_board == 200 and res_board["ok"] is True

            st_state, raw_state = await asyncio.to_thread(_get, "/api/state")
            assert st_state == 200
            state = json.loads(raw_state)
            assert any(s["name"] == "main" for s in state["sessions"])
            assert any(t["title"] == "Ship v1" for t in state["board"]["tasks"])
        finally:
            await cockpit.close()
            await hub.close()

    asyncio.run(run())


# ------------------------------------ 7. `/<command> --describe` Coverage


def test_every_command_has_detailed_describe_doc_and_dispatches_via_aliases(monkeypatch):
    """Every registered slash command has full --describe docs with examples, and aliases work even when busy."""
    from swarm.cli import app as cli_app
    from swarm.cli.docs import COMMAND_DOCS, get_command_doc, is_describe_request

    assert is_describe_request("--describe") is True
    assert is_describe_request("--help") is True
    assert is_describe_request("-h") is True
    assert is_describe_request("normal arg") is False

    # 100% coverage: every single command in COMMANDS has a detailed doc with usage & examples
    missing = set(cli_app.COMMANDS) - set(COMMAND_DOCS)
    assert not missing, f"Commands missing --describe docs: {missing}"
    for name in cli_app.COMMANDS:
        doc = get_command_doc(name, aliases=cli_app.ALIASES, when=cli_app.COMMANDS[name][2])
        assert doc is not None
        assert doc["summary"] and doc["usage"] and len(doc["examples"]) >= 1

    # Dispatching `/net --describe`, `/sub --describe` (alias), and `/rewind --describe` (IDLE cmd while busy!)
    shown: list[dict] = []
    monkeypatch.setattr(cli_app.ui, "show_command_describe", lambda d: shown.append(d))
    monkeypatch.setattr(cli_app, "busy", lambda: True)

    cli_app.handle_command("/net --describe")
    cli_app.handle_command("/sub --describe")
    cli_app.handle_command("/rewind --help")

    assert [d["name"] for d in shown] == ["/net", "/subagent", "/rewind"]
    assert "/sub" in shown[1]["aliases"]
    assert len(shown[0]["examples"]) >= 4

