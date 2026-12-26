"""What fills the context window (swarm/context/window.py): the parts must add up to what is really sent."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from pydantic_ai.models.function import FunctionModel

from swarm.harness import Harness
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

ECHO = Path(__file__).with_name("mcp_echo_server.py")


def _parts(view):
    return {p["id"]: p for p in view["parts"]}


def test_the_parts_add_up_to_what_is_sent(tmp_path):
    (tmp_path / "SWAX.md").write_text("Always answer in rhymes. " * 40, encoding="utf-8")
    sent = {}

    async def model(messages, info):
        sent.update(prompt=len(info.instructions or ""), tools=sum(
            len(t.name) + len(t.description or "") + len(json.dumps(t.parameters_json_schema)) for t in info.function_tools),
            names={t.name for t in info.function_tools})
        yield "Done."

    async def run():
        box = Toolbox(mcp_config=None, load_global_mcp=False)
        box.add_stdio("echo", sys.executable, [str(ECHO)])
        h = Harness(FunctionModel(stream_function=model), workspace=Workspace(tmp_path), toolbox=box, stand_ins=False)
        async with h:
            for _ in range(100):                    # a server may start a little later
                if h.toolbox.mcp.clients["echo"].connected:
                    break
                await asyncio.sleep(0.1)
            before = await h.context_view()         # nothing was sent yet
            fixed = h.ce.meter.prompt_chars, h.ce.meter.tool_chars
            await h.turn("hello " * 50)
            return before, fixed, await h.context_view(), h
    before, fixed, after, h = asyncio.run(run())

    assert fixed == (sent["prompt"], sent["tools"])
    parts = _parts(before)
    assert parts["messages"]["tokens"] == 0 and parts["mcp"]["tokens"] > 0 and parts["memory"]["tokens"] > 200
    assert [i["title"] for i in parts["memory"]["items"]] == ["SWAX.md"]
    assert {i["group"] for i in parts["mcp"]["items"]} == {"echo"}
    assert {f"echo_{i['title']}" for i in parts["mcp"]["items"]} == {n for n in sent["names"] if n.startswith("echo_")}
    assert not any(i["title"].startswith("echo_") for i in parts["tools"]["items"])
    assert _parts(after)["messages"]["tokens"] > 50
    for view in (before, after):
        assert view["used"] == sum(p["tokens"] for p in view["parts"]) and view["used"] + view["free"] == view["size"]
        for p in view["parts"]:
            listed = sum(i["tokens"] for i in p["items"])                  # skills and memory have a heading, too
            assert not p["items"] or -len(p["items"]) <= p["tokens"] - listed <= (60 if p["id"] in ("skills", "memory") else len(p["items"]))
    assert abs(after["used"] - h.ce.tokens(h.history)) < 10          # the ring shows the same


def test_an_empty_folder_says_why_a_part_is_empty(tmp_path):
    async def run():
        h = Harness(FunctionModel(lambda m, i: None), workspace=Workspace(tmp_path), stand_ins=False,
                    toolbox=Toolbox(mcp_config=None, load_global_mcp=False))
        return _parts(await h.context_view())
    parts = asyncio.run(run())
    assert parts["mcp"]["note"] == "No server connected" and "safety" in parts["mcp_instructions"]["note"]
    assert list(parts) == ["messages", "tools", "skills", "mcp", "prompt", "mcp_instructions", "memory"]
