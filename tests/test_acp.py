"""Deep tests for Agent Client Protocol v1 (`swax --acp`):
JSON-RPC 2.0 handshake, bidirectional `session/request_permission`, streaming `session/update`
(text, tool calls, plan, usage), `session/load` replay, `session/cancel`, and real subprocess FD isolation.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm.cli.acp import (
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    ACPServer,
    parse_acp_mcp_servers,
    prompt_text,
)

PROJECT = Path(__file__).resolve().parents[1]


def scripted(*steps: ModelResponse, gate: asyncio.Event | None = None,
             started: asyncio.Event | None = None) -> FunctionModel:
    idx = 0

    def next_resp(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        r = steps[min(idx, len(steps) - 1)]
        idx += 1
        return r

    async def fn(messages, info):
        if started is not None:
            started.set()
        if gate is not None:
            await gate.wait()
        return next_resp(messages, info)

    async def stream_fn(messages, info):
        if started is not None:
            started.set()
        if gate is not None:
            await gate.wait()
        r = next_resp(messages, info)
        for i, p in enumerate(r.parts):
            if isinstance(p, TextPart) and p.content:
                yield p.content
            elif isinstance(p, ToolCallPart):
                args = p.args if isinstance(p.args, str) else json.dumps(p.args or {})
                yield {i: DeltaToolCall(name=p.tool_name, json_args=args, tool_call_id=p.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


class LiveWire:
    """In-memory bidirectional JSON-RPC sink that notifies an asyncio.Queue on every line written by ACPServer."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self.messages: list[dict] = []

    def write(self, data: str) -> int:
        for line in data.splitlines():
            if line.strip():
                obj = json.loads(line)
                self.messages.append(obj)
                self.loop.call_soon_threadsafe(self.queue.put_nowait, obj)
        return len(data)

    def flush(self) -> None:
        pass

    async def recv_until(self, pred, timeout: float = 10.0) -> dict:
        async def _wait():
            while True:
                msg = await self.queue.get()
                if pred(msg):
                    return msg
        return await asyncio.wait_for(_wait(), timeout=timeout)


# ------------------------------------ 1. Helpers & Protocol Error Handling


def test_acp_content_blocks_and_mcp_translation():
    txt = prompt_text([
        {"type": "text", "text": "Fix this"},
        {"type": "resource_link", "uri": "file:///app.py"},
        {"type": "resource", "resource": {"uri": "file:///x.py", "text": "a = 1"}},
    ])
    assert "Fix this" in txt
    assert "[file: file:///app.py]" in txt
    assert '<file uri="file:///x.py">\na = 1\n</file>' in txt

    specs = parse_acp_mcp_servers([
        {"name": "fs", "command": "npx", "args": ["-y", "fs-mcp"], "env": [{"name": "FOO", "value": "bar"}]},
        {"name": "docs", "type": "http", "url": "https://docs.example/mcp",
         "headers": [{"name": "Authorization", "value": "Bearer tok"}]},
    ])
    assert specs[0].name == "fs" and specs[0].kind == "stdio" and specs[0].env == {"FOO": "bar"}
    assert specs[1].name == "docs" and specs[1].kind == "http" and specs[1].headers == {"Authorization": "Bearer tok"}


def test_acp_initialize_authenticate_and_jsonrpc_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))

    async def run():
        wire = LiveWire(asyncio.get_running_loop())
        srv = ACPServer(io.StringIO(""), wire, model=scripted(ModelResponse(parts=[TextPart("ok")])))
        try:
            await srv.handle_message({"id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            r1 = await wire.recv_until(lambda m: m.get("id") == 1)
            assert r1["result"]["protocolVersion"] == PROTOCOL_VERSION
            assert r1["result"]["agentInfo"]["name"] == "swax"
            assert r1["result"]["agentCapabilities"]["loadSession"] is True

            await srv.handle_message({"id": 2, "method": "authenticate", "params": {}})
            r2 = await wire.recv_until(lambda m: m.get("id") == 2)
            assert r2["result"] == {}

            await srv.handle_message({"id": 3, "method": "does/not_exist", "params": {}})
            r3 = await wire.recv_until(lambda m: m.get("id") == 3)
            assert r3["error"]["code"] == METHOD_NOT_FOUND

            await srv.handle_message({"id": 4, "method": "session/new", "params": {
                "cwd": str(tmp_path), "systemPrompt": {"mode": "replace", "content": []}
            }})
            r4 = await wire.recv_until(lambda m: m.get("id") == 4)
            assert r4["error"]["code"] == INVALID_PARAMS
        finally:
            await srv.hub.close()

    asyncio.run(run())


# ------------------------------------ 2. Bidirectional `session/request_permission`


def test_acp_bidirectional_permission_allow_reject_and_allow_always(tmp_path, monkeypatch):
    """ACP permission prompts round-trip cleanly: allow_once, reject_once, and allow_always (cached)."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))

    async def run():
        wire = LiveWire(asyncio.get_running_loop())
        model = scripted(
            # Turn 1: write_file a.txt (client selects allow_once)
            ModelResponse(parts=[ToolCallPart(
                "write_file", {"file_path": "a.txt", "content": "one"}, tool_call_id="tc1",
            )]),
            ModelResponse(parts=[TextPart("wrote a.txt")]),
            # Turn 2: write_file b.txt (client selects reject_once)
            ModelResponse(parts=[ToolCallPart(
                "write_file", {"file_path": "b.txt", "content": "two"}, tool_call_id="tc2",
            )]),
            ModelResponse(parts=[TextPart("could not write b.txt")]),
            # Turn 3: write_file c.txt (client selects allow_always) + write_file d.txt (NO second prompt!)
            ModelResponse(parts=[ToolCallPart(
                "write_file", {"file_path": "c.txt", "content": "three"}, tool_call_id="tc3",
            )]),
            ModelResponse(parts=[ToolCallPart(
                "write_file", {"file_path": "d.txt", "content": "four"}, tool_call_id="tc4",
            )]),
            ModelResponse(parts=[TextPart("wrote c and d")]),
        )
        srv = ACPServer(io.StringIO(""), wire, model=model, permission_mode="default")
        try:
            await srv.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await wire.recv_until(lambda m: m.get("id") == 1))["result"]["sessionId"]

            # Turn 1 -> allow_once
            await srv.handle_message({"id": 10, "method": "session/prompt", "params": {
                "sessionId": sid, "prompt": [{"type": "text", "text": "write a"}],
            }})
            perm1 = await wire.recv_until(lambda m: m.get("method") == "session/request_permission")
            assert perm1["params"]["toolCall"]["kind"] == "edit"
            await srv.handle_message({"id": perm1["id"], "result": {
                "outcome": {"outcome": "selected", "optionId": "allow_once"},
            }})
            rep1 = await wire.recv_until(lambda m: m.get("id") == 10)
            assert rep1["result"]["stopReason"] == "end_turn"
            assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "one"

            # Turn 2 -> reject_once
            await srv.handle_message({"id": 11, "method": "session/prompt", "params": {
                "sessionId": sid, "prompt": [{"type": "text", "text": "write b"}],
            }})
            perm2 = await wire.recv_until(lambda m: m.get("method") == "session/request_permission")
            await srv.handle_message({"id": perm2["id"], "result": {
                "outcome": {"outcome": "selected", "optionId": "reject_once"},
            }})
            rep2 = await wire.recv_until(lambda m: m.get("id") == 11)
            assert rep2["result"]["stopReason"] == "end_turn"
            assert not (tmp_path / "b.txt").exists()

            # Turn 3 -> allow_always on c.txt; d.txt MUST proceed without prompting again!
            await srv.handle_message({"id": 12, "method": "session/prompt", "params": {
                "sessionId": sid, "prompt": [{"type": "text", "text": "write c and d"}],
            }})
            perm3 = await wire.recv_until(lambda m: m.get("method") == "session/request_permission")
            await srv.handle_message({"id": perm3["id"], "result": {
                "outcome": {"outcome": "selected", "optionId": "allow_always"},
            }})
            rep3 = await wire.recv_until(lambda m: m.get("id") == 12)
            assert rep3["result"]["stopReason"] == "end_turn"
            assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "three"
            assert (tmp_path / "d.txt").read_text(encoding="utf-8") == "four"
            perm_count = sum(1 for m in wire.messages if m.get("method") == "session/request_permission")
            assert perm_count == 3
        finally:
            await srv.hub.close()

    asyncio.run(run())


# ------------------------------------ 3. Plan Updates & `session/load` Replay


def test_acp_plan_updates_and_session_load_replay(tmp_path, monkeypatch):
    """`write_todos` emits ACP `plan` updates, auto-saves to ~/.swax, and `session/load` replays history."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    (tmp_path / "info.txt").write_text("hello world", encoding="utf-8")

    async def run():
        wire1 = LiveWire(asyncio.get_running_loop())
        model1 = scripted(
            ModelResponse(parts=[ToolCallPart(
                "write_todos",
                {"todos": [
                    {"content": "Read info.txt", "activeForm": "Reading info.txt", "status": "done"},
                    {"content": "Summarize", "activeForm": "Summarizing", "status": "in_progress"},
                ]},
                tool_call_id="todo1",
            )]),
            ModelResponse(parts=[ToolCallPart("read_file", {"file_path": "info.txt"}, tool_call_id="rf1")]),
            ModelResponse(parts=[TextPart("Summary: hello world")]),
        )
        srv1 = ACPServer(io.StringIO(""), wire1, model=model1, permission_mode="yolo")
        try:
            await srv1.handle_message({"id": 1, "method": "session/new", "params": {
                "cwd": str(tmp_path),
                "systemPrompt": {"mode": "append", "content": [{"type": "text", "text": "Be concise."}]},
            }})
            sid = (await wire1.recv_until(lambda m: m.get("id") == 1))["result"]["sessionId"]
            assert "Be concise." in srv1.chats[sid].session.harness.ce.base_prompt

            await srv1.handle_message({"id": 2, "method": "session/prompt", "params": {
                "sessionId": sid, "prompt": [{"type": "text", "text": "Inspect info.txt"}],
            }})
            rep = await wire1.recv_until(lambda m: m.get("id") == 2)
            assert rep["result"]["stopReason"] == "end_turn"
            plans = [m["params"]["update"] for m in wire1.messages
                     if m.get("method") == "session/update" and m["params"]["update"]["sessionUpdate"] == "plan"]
            assert plans and plans[-1]["entries"][0]["status"] == "completed"
        finally:
            await srv1.hub.close()

        # Fresh ACPServer loads the saved session and replays user/tool/agent/plan updates
        wire2 = LiveWire(asyncio.get_running_loop())
        srv2 = ACPServer(io.StringIO(""), wire2, model=scripted(ModelResponse(parts=[TextPart("ok")])))
        try:
            await srv2.handle_message({"id": 10, "method": "session/load", "params": {
                "sessionId": sid, "cwd": str(tmp_path),
            }})
            await wire2.recv_until(lambda m: m.get("id") == 10)
            replayed = [m["params"]["update"]["sessionUpdate"] for m in wire2.messages
                        if m.get("method") == "session/update"]
            assert "user_message_chunk" in replayed
            assert "tool_call" in replayed
            assert "agent_message_chunk" in replayed
            assert "plan" in replayed
        finally:
            await srv2.hub.close()

    asyncio.run(run())


# ------------------------------------ 4. Live `session/cancel`


def test_acp_session_cancel_stops_in_flight_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))

    async def run():
        started = asyncio.Event()
        gate = asyncio.Event()
        wire = LiveWire(asyncio.get_running_loop())
        model = scripted(
            ModelResponse(parts=[ToolCallPart("list_dir", {}, tool_call_id="ld1")]),
            ModelResponse(parts=[TextPart("never reached")]),
            gate=gate, started=started,
        )
        srv = ACPServer(io.StringIO(""), wire, model=model, permission_mode="yolo")
        try:
            await srv.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await wire.recv_until(lambda m: m.get("id") == 1))["result"]["sessionId"]

            await srv.handle_message({"id": 2, "method": "session/prompt", "params": {
                "sessionId": sid, "prompt": [{"type": "text", "text": "take a while"}],
            }})
            await asyncio.wait_for(started.wait(), timeout=5.0)
            await srv.handle_message({"method": "session/cancel", "params": {"sessionId": sid}})
            gate.set()
            rep = await wire.recv_until(lambda m: m.get("id") == 2)
            assert rep["result"]["stopReason"] == "cancelled"
        finally:
            await srv.hub.close()

    asyncio.run(run())


# ------------------------------------ 5. Real Subprocess `swax --acp` Wire Test


def test_acp_real_subprocess_jsonrpc_and_fd_isolation(tmp_path):
    """`python -m swarm --acp` speaks clean JSON-RPC 2.0 on stdout with full FD isolation."""
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "PYTHONIOENCODING": "utf-8",
        "INCLUDE_HOME_SKILLS": "0",
        "SWAX_HOME": str(tmp_path / "swax_home"),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "swarm", "--acp", "test:hello from acp"],
        cwd=tmp_path, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    assert proc.stdin and proc.stdout

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def recv_until_id(target_id):
        seen = []
        while True:
            line = proc.stdout.readline()
            assert line, f"EOF before id={target_id}; stderr={proc.stderr.read() if proc.stderr else ''}"
            msg = json.loads(line)  # fails if any stray non-JSON text leaked to stdout!
            seen.append(msg)
            if msg.get("id") == target_id:
                return msg, seen

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        r1, _ = recv_until_id(1)
        assert r1["result"]["protocolVersion"] == 1
        assert r1["result"]["agentInfo"]["name"] == "swax"

        # Invalid JSON returns PARSE_ERROR without crashing the server
        proc.stdin.write("{broken json\n")
        proc.stdin.flush()
        parse_err = json.loads(proc.stdout.readline())
        assert parse_err["error"]["code"] == PARSE_ERROR

        send({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}})
        r2, _ = recv_until_id(2)
        sid = r2["result"]["sessionId"]

        send({"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {
            "sessionId": sid, "prompt": [{"type": "text", "text": "say hi"}],
        }})
        r3, msgs3 = recv_until_id(3)
        assert r3["result"]["stopReason"] == "end_turn"
        chunks = [m["params"]["update"]["content"]["text"] for m in msgs3
                  if m.get("method") == "session/update"
                  and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"]
        assert "hello from acp" in "".join(chunks)
    finally:
        proc.stdin.close()
        proc.wait(timeout=15)
    assert proc.returncode == 0


def test_the_end_of_a_turn_says_how_many_calls_its_tokens_come_from(tmp_path, monkeypatch):
    """Each call sends the whole chat again: "1M in" was 16 calls. Without their number it looks wrong."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))

    async def run():
        wire = LiveWire(asyncio.get_running_loop())
        model = scripted(*(ModelResponse(parts=[p]) for p in (ToolCallPart("list_dir", {"path": "."}, tool_call_id="a"), ToolCallPart("list_dir", {"path": "."}, tool_call_id="b"),
                                                              TextPart("done"), TextPart("hi"))))
        srv = ACPServer(io.StringIO(""), wire, model=model, permission_mode="yolo")
        try:
            await srv.handle_message({"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}})
            sid = (await wire.recv_until(lambda m: m.get("id") == 1))["result"]["sessionId"]
            said = []
            for n in (10, 11):
                await srv.handle_message({"id": n, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "look"}]}})
                said.append((await wire.recv_until(lambda m, n=n: m.get("id") == n))["result"])
            turns, whole = [r["_meta"]["swax"]["turn_usage"] for r in said], said[1]["_meta"]["swax"]["session_usage"]
            assert [t["llm_calls"] for t in turns] == [3, 1] and whole["llm_calls"] == 4
            assert [t["input_tokens"] for t in turns] == [r["usage"]["inputTokens"] for r in said]          # each turn has its own sum
            assert sum(t["input_tokens"] for t in turns) == whole["input_tokens"] > 0
        finally:
            await srv.hub.close()

    asyncio.run(run())
