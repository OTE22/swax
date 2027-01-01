"""Half of an emoji (a cut text, a file name on Linux) can't be sent to any provider: it must not cost the turn."""
import json

import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox

pytestmark = pytest.mark.anyio


def texts(messages) -> list[str]:
    return [str(getattr(p, "args", "") or getattr(p, "content", "")) for m in messages for p in m.parts]


async def test_neither_from_a_prompt_nor_from_a_tool_does_half_a_character_reach_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    seen = []

    async def model(messages, info):
        seen.append(texts(messages))
        json.dumps(seen[-1], ensure_ascii=False).encode("utf-8")            # what the client of every provider does
        if len(seen) == 1:
            yield {0: DeltaToolCall(name="cut", json_args="{}", tool_call_id="c1")}
        else:
            yield "done"

    def cut() -> str:
        """Gives a text that was cut."""
        return "from a tool \ud83d"
    box = Toolbox(mcp_config=None, enable_mcp=False)
    box.add_toolset("cut", FunctionToolset([cut], id="cut"), ["cut"])
    h = Harness(FunctionModel(stream_function=model), toolbox=box, permissions=PermissionPolicy(mode="yolo"))
    assert await h.turn("from a person \ud83d") == "done"
    said = " ".join(seen[-1])
    assert "from a person \ufffd" in said and "from a tool \ufffd" in said
