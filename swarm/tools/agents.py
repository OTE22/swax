"""Agent tools: what a coordinator session calls to run a swarm through the Hub.

    spawn_agent       start a helper session (own git worktree by default)
    message_agent     give it work (prompt) or steer / btw / followup it; returns at once
    wait_for_agents   wait for their turns to end and read their answers
    list_agents       who exists, what each is doing
    close_agent       end a helper (its worktree and branch stay, with the work)

Only a coordinator gets these tools. Helpers don't, so a helper can't start more agents.
Every command carries the coordinator's name as its sender, so the event stream shows
who asked whom.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from typing import TYPE_CHECKING, Literal

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

if TYPE_CHECKING:
    from swarm.hub import Hub

MAX_AGENTS = 6                  # sessions in one Hub, the coordinator included
TOOL_NAMES = ["spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent"]

COORDINATOR_PROMPT = """You are the coordinator of a small swarm. With spawn_agent you can start helper agents
that work in parallel with you; message_agent gives them work and wait_for_agents collects their answers.
- Delegate only independent subtasks that can run at the same time. Do small or sequential work yourself.
- A helper does not see this conversation: send it a complete, self-contained task with file names and the goal.
- Helpers that edit code get their own git worktree (the default): a copy of the last commit on branch
  swax/<name>. Review their work with git diff, then merge it yourself. Uncommitted changes in your
  folder are not in their worktree.
- Use worktree=False only for read-only work (research, review) in your own folder."""


def agent_toolset(hub: "Hub", me: str) -> FunctionToolset:
    asked: dict[str, concurrent.futures.Future] = {}        # helper -> its current prompt's Future

    def _session(name: str):
        if name == me:
            raise ModelRetry("That is you. Name one of your helpers (list_agents shows them).")
        session = hub.sessions.get(name)
        if session is None:
            raise ModelRetry(f"No agent named {name!r}. Start it with spawn_agent, or see list_agents.")
        return session

    async def spawn_agent(name: str, task_role: str = "", model: str = "", worktree: bool = True) -> str:
        """Start a helper agent that works in parallel with you. Then give it work with message_agent.

        Args:
            name: Short lowercase name, e.g. "scout" or "tests".
            task_role: What this helper is for, added to its instructions, e.g. "You write the tests".
            model: A model spec such as "ultra" or "ollama:qwen3:8b". Empty: the same model as you.
            worktree: True (default): its own git worktree and branch swax/<name>, so its edits never
                collide with yours. False: it works in your folder; use that only for read-only work.
        """
        if len(hub.sessions) >= MAX_AGENTS:
            raise ModelRetry(f"There are already {len(hub.sessions)} agents (the limit is {MAX_AGENTS}). "
                             "Close one with close_agent first.")
        mine = hub.sessions[me]
        try:
            session = await hub.spawn(name, model or mine.harness.model, root=mine.workspace.root,
                                      worktree=worktree, role=task_role, parent=me)
        except Exception as exc:              # a taken name, no git repo for a worktree, a bad model spec
            return f"Error: could not start {name}: {type(exc).__name__}: {exc}"
        where = (f"its own worktree {session.workspace.root} on branch swax/{session.name}" if worktree
                 else f"your folder {session.workspace.root}")
        return f"Started {session.name} ({session.harness.model_name}) in {where}. Give it work with message_agent."

    async def message_agent(name: str, text: str,
                            kind: Literal["prompt", "steer", "btw", "followup"] = "prompt") -> str:
        """Send a helper a message. Returns at once; the helper works in parallel.

        Args:
            name: The helper's name.
            text: For a prompt, the complete task: the helper doesn't see your conversation.
            kind: prompt = new task (the helper must be idle); steer = change course now;
                btw = extra information; followup = run after its current task.
        """
        session = _session(name)
        if kind == "prompt" and session.busy:
            raise ModelRetry(f"{name} is still working. Wait for it with wait_for_agents, "
                             "or use kind='followup' or 'steer'.")
        future = hub.send(name, kind, text, sender=me)
        if kind == "prompt":
            asked[name] = future
            return f"{name} got the task. Collect its answer with wait_for_agents."
        queued = await asyncio.wrap_future(future)
        return f"{kind} sent to {name}." if queued else f"{name} is idle, so the {kind} was not queued: send a prompt."

    async def wait_for_agents(names: list[str], timeout_seconds: int = 600) -> str:
        """Wait until these helpers finish their current task, and return their answers.

        Args:
            names: The helpers to wait for.
            timeout_seconds: Give up waiting after this long (the helpers keep working).
        """
        for name in names:
            _session(name)

        async def one(name):
            future = asked.get(name)
            if future is None:
                return f"## {name}\n(no task was sent to {name} with message_agent)"
            try:
                answer = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), timeout_seconds)
            except asyncio.TimeoutError:
                return f"## {name}\n(still working after {timeout_seconds}s; wait again later)"
            except Exception as exc:
                asked.pop(name, None)
                return f"## {name}\nfailed: {type(exc).__name__}: {exc}"
            asked.pop(name, None)
            outcome = hub.sessions[name].last_outcome if name in hub.sessions else "done"
            return f"## {name} ({outcome})\n{answer if answer is not None else '(no answer)'}"

        return "\n\n".join(await asyncio.gather(*(one(n) for n in names)))

    async def list_agents() -> str:
        """Every agent in the swarm: model, folder, and whether it is working."""
        lines = []
        for s in hub.sessions.values():
            state = "working" + (f": {s.harness.ce.todos.active_form()}" if s.harness.ce.todos.active_form() else "") \
                if s.busy else f"idle ({s.last_outcome or 'no task yet'})"
            who = " (you)" if s.name == me else ""
            lines.append(f"- {s.name}{who}: {s.harness.model_name}, {state}, folder {s.workspace.root}")
        return "\n".join(lines)

    async def close_agent(name: str) -> str:
        """End a helper. Its worktree and branch stay, with its work, until you remove them.

        Args:
            name: The helper's name.
        """
        session = _session(name)
        root = session.workspace.root
        await asyncio.wrap_future(hub.send(name, "close", sender=me))
        asked.pop(name, None)
        return f"Closed {name}. Its files are still in {root}."

    return FunctionToolset([spawn_agent, message_agent, wait_for_agents, list_agents, close_agent], id="agents")
