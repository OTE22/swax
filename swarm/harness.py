"""Harness: the model, the Toolbox and ContextEngineering wired into one Pydantic AI agent.

    harness = Harness("super-vl", listener=print)
    async with harness:                       # keeps MCP servers connected between turns
        await harness.turn("fix the failing test")

From another thread while a turn runs:
    harness.ce.steer("use pytest, not unittest")   harness.ce.btw("the db is sqlite")
    harness.ce.followup("then update the README")  harness.ce.compact("keep the API names")
    harness.stop()

Every event goes to one listener(kind, data):
    from the turn loop     thinking, step, answer, done, stopped, step_limit, error
    from ContextEngineering usage, tool_start, tool_result, skipped, offloaded, delivered,
                           trimmed, compacted

Try it:  uv run python -m swarm.harness "list the python files here"   (CONTEXT_BUDGET=6000 shows compaction)
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Callable

from dotenv import load_dotenv
from pydantic_ai import Agent
from pydantic_ai.exceptions import RunCancelled, UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, TextPart, ToolCallPart
from pydantic_ai.usage import UsageLimits

from swarm.context.engineering import ContextEngineering
from swarm.tools.toolbox import Toolbox

MODELS = {
    "super-vl": "nvidia/nemotron-3.5-super-vl:free",     # vision + language, 120B
    "ultra": "nvidia/nemotron-3-ultra-550b-a55b:free",   # biggest, strongest reasoning
}
MAX_STEPS = 40          # safety limit: model calls per turn

BASE_PROMPT = f"""You are a coding agent. Your job is to code.
Your tools: bash (cmd.exe on Windows), read_file, write_file, str_replace, grep, glob, read_skill, search_skills,
plus any MCP server tools, whose names start with the server name.
Your working directory is {os.getcwd()}"""

Listener = Callable[[str, dict], None]


def make_model(name: str):
    """An OpenRouter model from a key in MODELS or a full model id. Reads API_KEY from .env."""
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openrouter import OpenRouterProvider

    load_dotenv()
    provider = OpenRouterProvider(api_key=os.environ["API_KEY"], app_title="swarm-of-agent")
    return OpenAIChatModel(MODELS.get(name, name), provider=provider)


class Harness:
    def __init__(self, model: str | object = "super-vl", *, budget: int | None = None,
                 toolbox: Toolbox | None = None, listener: Listener | None = None):
        self.listener = listener
        self.model_name = MODELS.get(model, model) if isinstance(model, str) else getattr(model, "model_name", "model")
        self.model = make_model(model) if isinstance(model, str) else model
        self.toolbox = toolbox or Toolbox()
        self.ce = ContextEngineering(base_prompt=BASE_PROMPT, listener=self._emit,
                                     budget=budget or int(os.environ.get("CONTEXT_BUDGET", "64000")))
        # One tool at a time: /steer can skip the rest, and the live panel shows one tool.
        self.agent = Agent(self.model, toolsets=self.toolbox.toolsets(), capabilities=[self.ce],
                           max_tool_concurrency=1)
        self.history: list[ModelMessage] = []

    def _emit(self, kind: str, data: dict) -> None:
        if self.listener:
            self.listener(kind, data)

    async def __aenter__(self):
        await self.agent.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.agent.__aexit__(*exc)

    def set_model(self, name: str) -> str:
        self.model = make_model(name)
        self.model_name = MODELS.get(name, name)
        return self.model_name

    async def turn(self, prompt: str) -> str | None:
        """One user turn. Follow-ups queued during it, and never delivered, run right after it."""
        output = None
        while prompt is not None:
            output, left = await self._run(prompt)
            followups = [text for kind, text in left if kind == "followup"]
            prompt = "\n\n".join(followups) if followups else None
            if prompt:
                self._emit("delivered", {"kind": "followup", "text": prompt})
        return output

    async def _run(self, prompt: str):
        started, step, output = time.perf_counter(), 0, None
        try:
            async with self.agent.iter(prompt, message_history=self.history, model=self.model,
                                       usage_limits=UsageLimits(request_limit=MAX_STEPS)) as run:
                self.ce.attach(run)
                async for node in run:
                    if Agent.is_model_request_node(node):
                        step += 1
                        self._emit("thinking", {"step": step})
                    elif Agent.is_call_tools_node(node):
                        self._emit_response(node.model_response, step)
            self.history = run.result.all_messages()
            output = run.result.output
            self._emit("done", {"usage": run.result.usage, "seconds": time.perf_counter() - started,
                                "steps": step, "model": self.model_name,
                                "tokens": self.ce.tokens(self.history), "budget": self.ce.budget})
        except RunCancelled as stopped:
            self.history = stopped.all_messages()       # complete: a new turn continues from it
            self._emit("stopped", {})
        except UsageLimitExceeded:
            self._emit("step_limit", {"max_steps": MAX_STEPS})
        except Exception as exc:                        # rate limit, network: the history stays as it was
            self._emit("error", {"exc": exc})
        finally:
            left = self.ce.detach()
        return output, left

    def _emit_response(self, response, step: int) -> None:
        text = "".join(p.content for p in response.parts if isinstance(p, TextPart)).strip()
        calls = [{"id": p.tool_call_id, "name": p.tool_name, "args": p.args_as_dict()}
                 for p in response.parts if isinstance(p, ToolCallPart)]
        if calls:
            self._emit("step", {"step": step, "text": text, "calls": calls})
        else:
            self._emit("answer", {"text": text})

    def stop(self) -> bool:
        self.toolbox.kill_running()
        return self.ce.stop()

    async def compact(self, focus: str = "") -> bool:
        """/compact: queued for the next model request while busy (True), done now while idle (False)."""
        if self.ce.compact(focus):
            return True
        self.history = await self.ce.compact_idle(self.agent, self.history, focus)
        return False

    def clear(self) -> None:
        self.history = []
        self.ce.freshness = type(self.ce.freshness)()      # forget seen files, copies and the git baseline


async def _demo(prompt: str) -> None:
    def show(kind, data):
        if kind == "usage":
            return
        if kind in ("step", "answer"):
            print(f"\n[{kind}] {data.get('text', '')[:300]}  {[c['name'] for c in data.get('calls', [])]}")
        elif kind == "tool_result":
            print(f"  ← {data['tool']}: {data['result'][:150]!r}")
        else:
            print(f"[{kind}] { {k: v for k, v in data.items() if k not in ('summary', 'result')} }")

    harness = Harness(os.environ.get("MODEL", "super-vl"), listener=show)
    async with harness:
        await harness.turn(prompt)


if __name__ == "__main__":
    asyncio.run(_demo(" ".join(sys.argv[1:]) or "List the python files in this folder with glob."))
