"""Deep tests for swarm/tools/mcp_client.py (MCPManager & ManagedMCPClient):
fault isolation on startup, real tool discovery, hot add/remove/reload without restarting Agent,
per-call timeouts, one-shot auto-reconnect, output normalization, permissions, and headless MCP ops.
"""

from __future__ import annotations

import pytest
import asyncio
import io
import json
import sys
from pathlib import Path
from typing import Any

from pydantic_ai import Agent, RunContext
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool

from swarm.cli.headless import Headless
from swarm.context.engineering import ContextEngineering
from swarm.security.permissions import PermissionPolicy
from swarm.tools.mcp_client import MCPManager, MCPServerSpec, normalize_mcp_result
from swarm.tools.toolbox import Toolbox

ECHO_SERVER = Path(__file__).with_name("mcp_echo_server.py")


def _fm(*steps):
    idx = [0]
    infos = []

    def answer(messages, info):
        infos.append(info)
        r = steps[min(idx[0], len(steps) - 1)]
        idx[0] += 1
        return r

    async def stream(messages, info):
        r = answer(messages, info)
        for p in r.parts:
            if isinstance(p, TextPart):
                yield p.content
        tcs = [p for p in r.parts if isinstance(p, ToolCallPart)]
        if tcs:
            yield {i: DeltaToolCall(name=p.tool_name, json_args=p.args_as_json_str(), tool_call_id=p.tool_call_id)
                   for i, p in enumerate(tcs)}

    m = FunctionModel(answer, stream_function=stream)
    m.infos = infos
    return m


# ----------------------------------------- 1. Fault isolation on startup ---

def test_mcp_fault_isolation_broken_server_never_blocks_healthy_server():
    async def main():
        tb = Toolbox(local=False, mcp_config=None)
        tb.add_stdio("broken", "definitely_missing_mcp_binary_xyz_999", [], connect_timeout=3.0)
        tb.add_stdio("echo", sys.executable, [str(ECHO_SERVER)], connect_timeout=15.0)
        ce = ContextEngineering()
        m = _fm(
            ModelResponse(parts=[ToolCallPart("echo_shout", {"text": "resilient"})]),
            ModelResponse(parts=[TextPart("ok")]),
        )
        agent = Agent(m, toolsets=tb.toolsets(), capabilities=[ce])
        async with agent:
            res = await agent.run("use echo")
            desc = {s["name"]: s for s in tb.mcp.describe()}
        rets = {p.tool_name: p.content for m_ in res.all_messages() for p in m_.parts if isinstance(p, ToolReturnPart)}
        assert desc["broken"]["status"] == "offline" and desc["broken"]["error"]
        assert desc["echo"]["status"] == "connected" and "echo_shout" in desc["echo"]["tools"]
        assert desc["echo"]["calls"] == 1 and desc["echo"]["errors"] == 0
        assert rets["echo_shout"] == "RESILIENT"

    asyncio.run(main())


# ----------------------------------------- 2. Live hot-add, remove & reload ---

def test_mcp_hot_add_remove_and_reload_without_restarting_agent(tmp_path):
    async def main():
        tb = Toolbox(local=False, mcp_config=None)
        ce = ContextEngineering()
        m1 = _fm(ModelResponse(parts=[TextPart("no mcp yet")]))
        agent = Agent(m1, toolsets=tb.toolsets(), capabilities=[ce])
        async with agent:
            # Start with 0 MCP tools
            await agent.run("turn 1")
            assert not any(t.name.startswith("echo_") for t in m1.infos[0].function_tools)

            # Hot-add echo server live without exiting `async with agent:`
            info = await tb.mcp.add_live(MCPServerSpec(
                name="echo", kind="stdio", target="echo",
                command=sys.executable, args=[str(ECHO_SERVER)],
            ))
            assert info["status"] == "connected"

            m2 = _fm(
                ModelResponse(parts=[ToolCallPart("echo_shout", {"text": "hot"})]),
                ModelResponse(parts=[TextPart("done")]),
            )
            res2 = await agent.run("turn 2", model=m2)
            rets = {p.tool_name: p.content for msg in res2.all_messages() for p in msg.parts if isinstance(p, ToolReturnPart)}
            assert rets["echo_shout"] == "HOT"

            # Hot-remove echo server live
            assert await tb.mcp.remove("echo") is True
            m3 = _fm(ModelResponse(parts=[TextPart("removed")]))
            await agent.run("turn 3", model=m3)
            assert not any(t.name.startswith("echo_") for t in m3.infos[0].function_tools)

            # Hot-reload from .agent/mcp.json
            cfg = tmp_path / "mcp.json"
            cfg.write_text(json.dumps({
                "mcpServers": {"echo": {"command": sys.executable, "args": [str(ECHO_SERVER)]}}
            }), encoding="utf-8")
            reloaded = await tb.mcp.reload_config(cfg)
            assert len(reloaded) == 1 and reloaded[0]["status"] == "connected"

    asyncio.run(main())


# ------------------------------ 3. Auto-reconnect, timeout & safe errors ---

class _FlakyToolset(AbstractToolset[Any]):
    """Mock MCP server that fails once with ConnectionError, hangs on 'slow', and raises on 'boom'."""

    def __init__(self, state: dict):
        self._state = state

    @property
    def id(self) -> str | None:
        return "flaky_inner"

    async def __aenter__(self):
        self._state["connects"] += 1
        return self

    async def __aexit__(self, *args):
        return None

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        from pydantic_ai._json_schema import InlineDefsJsonSchemaTransformer
        from pydantic_ai.toolsets.abstract import ToolsetTool as TT
        from pydantic import TypeAdapter

        validator = TypeAdapter(dict[str, Any]).validator
        tools = {}
        for name in ("ping", "slow", "boom"):
            td = ToolDefinition(name=name, description=f"flaky {name}", parameters_json_schema={"type": "object", "properties": {}})
            tools[name] = TT(toolset=self, tool_def=td, max_retries=1, args_validator=validator)
        return tools

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]) -> Any:
        if name == "ping":
            self._state["ping_calls"] += 1
            if self._state["ping_calls"] == 1:
                raise ConnectionError("broken pipe")
            return [{"type": "text", "text": "pong after reconnect"}]
        if name == "slow":
            await asyncio.sleep(2.0)
            return "too late"
        raise ValueError("bad argument")


def test_mcp_auto_reconnect_timeout_and_safe_error_return():
    async def main():
        state = {"connects": 0, "ping_calls": 0}
        mgr = MCPManager()
        mgr.register(
            MCPServerSpec(name="flaky", kind="stdio", target="mock", call_timeout=0.15),
            toolset_factory=lambda: _FlakyToolset(state),
        )
        m = _fm(
            ModelResponse(parts=[
                ToolCallPart("flaky_ping", {}),
                ToolCallPart("flaky_slow", {}),
                ToolCallPart("flaky_boom", {}),
            ]),
            ModelResponse(parts=[TextPart("recovered")]),
        )
        agent = Agent(m, toolsets=[mgr], capabilities=[ContextEngineering()], max_tool_concurrency=1)
        async with agent:
            res = await agent.run("test resilience")
        rets = {p.tool_name: p.content for msg in res.all_messages() for p in msg.parts if isinstance(p, ToolReturnPart)}
        assert rets["flaky_ping"] == "pong after reconnect"
        assert state["connects"] == 2                       # initial connect + 1 auto-reconnect
        assert rets["flaky_slow"].startswith("Error: MCP server 'flaky'") and "timed out" in rets["flaky_slow"]
        assert rets["flaky_boom"].startswith("Error: MCP server 'flaky' tool 'boom': ValueError: bad argument")

    asyncio.run(main())


# ----------------------------------------- 4. Output normalization ---

def test_normalize_mcp_result_handles_content_blocks_and_json():
    assert normalize_mcp_result([
        {"type": "text", "text": "line 1"},
        {"type": "image", "mimeType": "image/png", "data": "AAAA"},
        {"type": "resource", "resource": {"uri": "doc://a", "text": "doc body"}},
    ]) == "line 1\n[MCP image (image/png, 4 base64 chars)]\ndoc body"
    assert '"ok": true' in normalize_mcp_result({"ok": True, "count": 3})


# ------------------------------- 5. Permissions & Headless JSONL MCP ops ---

def test_mcp_permissions_and_headless_mcp_ops(tmp_path):
    async def main():
        # Verify PermissionPolicy governs MCP tools by prefix rules
        pol = PermissionPolicy(mode="default", root=tmp_path)
        pol.add_allow("echo_shout")
        pol.add_deny("echo_big")
        assert pol.evaluate("echo_shout", {"text": "hi"}, tmp_path)[0] == "allow"
        assert pol.evaluate("echo_big", {"lines": 10}, tmp_path)[0] == "deny"
        assert pol.evaluate("other_tool", {}, tmp_path)[0] == "ask"

        # Verify Headless JSONL mcp_add, mcp_status, mcp_remove
        out_buf = io.StringIO()
        hl = Headless(io.StringIO(""), out_buf, sandbox_mode="workspace", permission_mode="yolo")
        await hl.hub.spawn("main", _fm(ModelResponse(parts=[TextPart("ok")])), root=tmp_path,
                           toolbox=Toolbox(local=False, mcp_config=None))
        await hl.handle(json.dumps({
            "id": "m1", "kind": "mcp_add", "name": "echo",
            "command": sys.executable, "args": [str(ECHO_SERVER)],
        }))
        await hl.handle(json.dumps({"id": "m2", "kind": "mcp_status"}))
        await hl.handle(json.dumps({"id": "m3", "kind": "mcp_remove", "name": "echo"}))
        await hl.hub.close()

        replies = {m["id"]: m for m in (json.loads(l) for l in out_buf.getvalue().splitlines()) if m.get("type") == "reply"}
        assert replies["m1"]["ok"] and replies["m1"]["result"]["status"] == "connected"
        assert replies["m2"]["ok"] and len(replies["m2"]["result"]) == 1
        assert replies["m3"]["ok"] and replies["m3"]["result"] is True

    asyncio.run(main())


def test_a_slow_server_gets_its_tools_later_and_leaves_nothing_behind():
    """Too slow for the first wait (npx downloading it, a busy PC): it goes on starting in the background."""
    async def go():
        tb = Toolbox(local=False, mcp_config=None)
        # longer than the 5 seconds after which the MCP library gives up when it is not told otherwise
        slow = f"import runpy, time; time.sleep(6); runpy.run_path({str(ECHO_SERVER)!r}, run_name='__main__')"
        tb.add_stdio("echo", sys.executable, ["-c", slow], connect_timeout=0.05)
        client = tb.mcp.clients["echo"]
        async with tb.mcp:
            assert not client.connected and "still starting" in client.last_error
            async with asyncio.timeout(60):
                while not client.connected:
                    await asyncio.sleep(0.05)
        assert not client.connected and not tb.mcp._late
        async with tb.mcp:                          # closed while it is still starting
            assert tb.mcp._late
        assert not tb.mcp._late and not client.connected
    asyncio.run(go())


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"mcpServers": []}'])
def test_a_damaged_list_of_servers_does_not_stop_swax(tmp_path, capsys, text):
    from swarm.tools.toolbox import Toolbox
    (tmp_path / "mcp.json").write_text(text, encoding="utf-8")
    box = Toolbox(mcp_config=tmp_path / "mcp.json", load_global_mcp=False)
    assert box.mcp.clients == {} and str(tmp_path / "mcp.json") in capsys.readouterr().err
    with pytest.raises(ValueError, match="mcp.json"):
        box.mcp.load_config(tmp_path / "mcp.json")


def test_a_server_that_does_not_start_says_why():
    async def scenario():
        async with MCPManager() as mcp:
            crashed = await mcp.add_live(MCPServerSpec(name="crashed", kind="stdio", target="x", command=sys.executable, args=["-c", "import nothing_here"]))
            silent = await mcp.add_live(MCPServerSpec(name="silent", kind="stdio", target="x", command=sys.executable,
                                                      args=["-c", "import time; time.sleep(30)"], connect_timeout=1.0))
            return crashed, silent

    crashed, silent = asyncio.run(scenario())
    assert crashed["status"] == silent["status"] == "offline"
    assert "No module named 'nothing_here'" in crashed["error"]
    assert "no answer within 1 s" in silent["error"]
