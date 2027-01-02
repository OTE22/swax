"""What fills the context window, for the user: messages, tools, skills, prompt, memory, and what is still free.

Counted from what the next request sends, so it is also right before the first message, after /mcp add, and when a tool is turned off.
Tokens are characters divided by what the provider's own counts showed (`Meter`).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from swarm.harness import Harness

MOST_ITEMS = 60

_MESSAGES = {"your prompts": "Your messages", "agent replies + tool calls": "Answers and tool calls", "tool results": "Tool results",
             "trimmed stubs": "Shortened tool results", "summary": "Summary of older messages"}


def tool_chars(tool: Any) -> int:
    return len(tool.name) + len(tool.description or "") + len(json.dumps(tool.parameters_json_schema))


async def _sent(h: Harness) -> tuple[dict[str, int], int]:
    """The tools of the next request with their size, and the size of the rules that some of them bring along."""
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage

    ctx = RunContext(deps=None, model=h.model, usage=RunUsage())
    sets = [*h.toolbox.toolsets(), h.ce.get_toolset()]
    tools: dict[str, int] = {}
    rules = 0
    for toolset in filter(None, sets):
        has = await toolset.get_tools(ctx)
        tools |= {name: tool_chars(has[name].tool_def) for name in has if name in h.ce.sends(has)}
        said = await toolset.get_instructions(ctx)
        for part in said if isinstance(said, (list, tuple)) else [said]:
            rules += len(getattr(part, "content", part) or "")
    return tools, 0 if h.ce.small else rules


async def view(h: Harness) -> dict[str, Any]:
    """{window, limit, used, size, free, trim_at, summarize_at, parts: [{id, title, tokens, note, items: [{title, tokens, group}]}]}"""
    from swarm import catalog
    from swarm.context import agents_def, memory, size, skills

    h._refit()
    ce, meter = h.ce, h.ce.meter
    tools, rules = await _sent(h)
    prompt = ce.system_prompt()
    remembered = [] if ce.sandboxed or ce.omit_memory else memory.sections(h.workspace.root)
    memory_chars = len(memory.load_memory_prompt(h.workspace.root)) if remembered else 0
    listed = "Available skills:\n" + skills.skills_prompt(ce.budget)
    skill_chars = len(listed) if listed in prompt else 0
    agents_block, agents_warn = ("", "") if ce.sandboxed or not ce.include_todos else agents_def.catalog_prompt(h.workspace.root)
    agents_chars = len(agents_block) if agents_block and agents_block in prompt else 0
    mcp = {name: route[0] for name, route in h.toolbox.mcp._routes.items() if name in tools}

    # The ring in the editor and the automatic summary use the same numbers.
    meter.prompt_chars, meter.tool_chars = len(prompt) + rules, sum(tools.values())
    meter.fixed_chars = meter.prompt_chars + meter.tool_chars

    def tokens(chars: float) -> int:
        return round(chars / meter.chars_per_token)

    def items(sizes: list[tuple[str, int, str]]) -> list[dict[str, Any]]:
        sizes = sorted(sizes, key=lambda x: (x[2], -x[1]))
        out = [{"title": title, "tokens": tokens(size), **({"group": group} if group else {})} for title, size, group in sizes[:MOST_ITEMS]]
        if rest := sizes[MOST_ITEMS:]:
            out.append({"title": f"{len(rest)} more", "tokens": tokens(sum(size for _, size, _ in rest))})
        return out

    said = ce.breakdown(h.history)
    messages = [{"title": title, "tokens": said[key]} for key, title in _MESSAGES.items() if said[key]]
    listed_skills = skills.listed_lines(ce.budget) if skill_chars else []
    listed_agents = agents_def.catalog_lines(h.workspace.root)[0] if agents_chars else []
    servers = [c for c in h.toolbox.mcp.clients.values() if c.connected]
    parts = [
        {"id": "messages", "title": "Messages", "tokens": sum(m["tokens"] for m in messages), "items": messages},
        {"id": "tools", "title": "System tools", "tokens": tokens(sum(size for name, size in tools.items() if name not in mcp)),
         "items": items([(name, size, "") for name, size in tools.items() if name not in mcp])},
        {"id": "skills", "title": "Skills", "tokens": tokens(skill_chars), "note": "" if skill_chars else "None listed",
         "items": items([(name, len(line), "") for name, line in listed_skills])},
        *(
            [{"id": "agents", "title": "Custom subagents", "tokens": tokens(agents_chars),
              "note": agents_warn or "",
              "items": items([(name, len(line), "") for name, line in listed_agents])}]
            if (agents_chars or agents_warn) else []
        ),
        {"id": "mcp", "title": "MCP tools", "tokens": tokens(sum(tools[name] for name in mcp)),
         "note": "" if mcp else "The connected servers have none" if servers else "No server connected",
         "items": items([(name.removeprefix(server + "_"), tools[name], server) for name, server in mcp.items()])},
        {"id": "prompt", "title": "System prompt", "tokens": tokens(max(0, meter.prompt_chars - memory_chars - skill_chars - agents_chars)), "items": []},
        # Pydantic AI leaves them out unless asked: a server writes them itself, and the model would obey them like swax's own rules.
        {"id": "mcp_instructions", "title": "MCP server instructions", "tokens": 0, "note": "Not sent to the model, for safety", "items": []},
        {"id": "memory", "title": "Memory files", "tokens": tokens(memory_chars),
         "note": "" if remembered else "No SWAX.md, AGENTS.md or CLAUDE.md here", "items": items([(name, len(text), "") for name, text in remembered])},
    ]
    used = sum(p["tokens"] for p in parts)
    return {"window": catalog.window(h.model_name), "limit": size.chosen(h.model_name), "used": used, "size": ce.budget, "free": max(0, ce.budget - used), "trim_at": ce.trim_at, "summarize_at": ce.summarize_at, "parts": parts}
