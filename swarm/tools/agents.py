"""Agent tools: coordinator tools + peer-to-peer send_message (local Hub and Swax Network).

Coordinator tools (coordinator=True only):
    spawn_agent       start a helper session (own git worktree by default)
    message_agent     give it work (prompt) or steer / btw / followup it; returns at once
    wait_for_agents   wait for their turns to end and read their answers
    list_agents       who exists, what each is doing
    close_agent       end a helper (its worktree and branch stay, with the work)

Peer messaging tools (every non-sandboxed session):
    send_message      talk to another local agent ('main', 'scout') OR to a remote developer's
                      swax on the Swax Network ('@handle#fp' or '?system-design,python')
    list_peers        list local agents and online Swax Network mentors you can consult

Helpers never get the coordinator tools, so a helper can't spawn more agents.
Sandboxed consultant sessions get neither toolset.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from typing import TYPE_CHECKING, Literal

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from swarm.within import within

if TYPE_CHECKING:
    from swarm.hub import Hub

MAX_AGENTS = 10                 # sessions in one Hub, the coordinator included
TOOL_NAMES = [
    "spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent",
    "swarm_run", "merge_agent",
]
MESSAGING_TOOL_NAMES = ["send_message", "list_peers"]

COORDINATOR_PROMPT = """You are the coordinator of a parallel agent swarm. You have:
- `swarm_run(tasks, worktree=False|True)`: FASTEST way to fan out N independent tasks in parallel in ONE call!
  Each item is `{"name": "...", "task": "...", "role": "...", "model": "", "worktree": false|true}`.
  All workers run concurrently via asyncio.gather and report back together.
- `spawn_agent` / `message_agent` / `wait_for_agents` / `list_agents` / `close_agent`: for long-lived helpers
  that you want to steer or talk to across multiple turns.
- `merge_agent(name, squash=False, dry_run=False)`: preview (`dry_run=True`) or safely merge a worktree
  worker's branch (`swax/<name>`) into main (auto-committing dirty edits and aborting cleanly on conflict).
- Shared Swarm Blackboard (`board_read`, `board_add_task`, `board_claim_task`, `board_complete_task`,
  `board_post_finding`): coordinate discoveries, contracts, and task handoffs across parallel workers.
Guidelines:
- Delegate only independent subtasks that benefit from parallelism. Do small or sequential work yourself.
- Workers cannot see this conversation: give each worker a complete, self-contained prompt with file paths.
- Use `worktree=True` for coding workers so their edits stay on isolated `swax/<name>` branches until merged.
- Use `worktree=False` for read-only parallel research, code review, or auditing."""

PEER_MESSAGING_PROMPT = """You have send_message and list_peers to communicate with other agents:
- Local peer agents (e.g. 'main', 'scout', 'coder'): pass their session name as `to`.
- Swax Network (experienced / senior developers running swax): pass '@handle#fp' (direct peer)
  or '?tag1,tag2' (e.g. '?system-design,python') to ask an architecture, planning, or hard debugging
  question. Both developers must explicitly confirm before anything leaves either machine, so keep
  questions concise, self-contained, and free of secrets or private credentials."""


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
                                      worktree=worktree, role=task_role, parent=me,
                                      sandbox=mine.workspace.sandbox,
                                      permissions=mine.harness.ce.permissions,
                                      guardrails=mine.harness.guardrails.clone_for_child() if mine.harness.guardrails is not None else None)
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
                answer = await within(asyncio.shield(asyncio.wrap_future(future)), timeout_seconds)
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

    async def swarm_run(
        tasks: list[dict],
        worktree: bool = False,
        auto_close: bool = True,
        timeout_seconds: int = 600,
    ) -> str:
        """One-shot parallel fan-out: spawn N workers concurrently, run all tasks in parallel, and return all results.

        Args:
            tasks: List of worker specs, each a dict with:
                - `task` (required): complete, self-contained prompt for this worker
                - `name` (optional): short lowercase name (e.g. "backend", "tests", "audit")
                - `role` (optional): role instructions for the worker
                - `model` (optional): model spec override (empty = same model as you)
                - `worktree` (optional): override worktree setting for this worker
            worktree: Default True for parallel code editing (isolated git branch `swax/<name>`),
                False (default) for read-only parallel research/review.
            auto_close: True (default) closes each worker after it finishes (worktree branches stay for merge_agent).
            timeout_seconds: Maximum time to wait for each worker (default 600).
        """
        if not tasks:
            raise ModelRetry("Provide a non-empty `tasks` list for swarm_run.")
        try:
            results = await hub.run_swarm(
                tasks, parent=me, worktree=worktree,
                auto_close=auto_close, timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            return f"Error running swarm: {type(exc).__name__}: {exc}"

        blocks: list[str] = []
        for r in results:
            meta = f"{r['outcome']} · {r['seconds']:.1f}s · {r['model']}"
            if r.get("branch"):
                meta += f" · branch `{r['branch']}`"
            body = f"ERROR: {r['error']}" if r.get("error") else (r.get("answer") or "(no answer)")
            blocks.append(f"## {r['name']} ({meta})\n{body}")
        return "\n\n".join(blocks)

    async def merge_agent(
        name: str,
        squash: bool = False,
        cleanup: bool = True,
        dry_run: bool = False,
        commit_message: str = "",
    ) -> str:
        """Preview (`dry_run=True`) or safely merge a helper agent's git worktree branch (`swax/<name>`) into main.

        Automatically closes the helper if still active, commits any dirty edits in its worktree,
        merges cleanly into main (aborting on conflicts), and optionally removes the worktree & branch.

        Args:
            name: The helper agent's name (branch `swax/<name>`).
            squash: True to squash all worker commits into one commit; False for a normal merge commit.
            cleanup: True (default) removes the worktree folder and `swax/<name>` branch after merging.
            dry_run: True to preview commits and diff without modifying main.
            commit_message: Optional custom commit message for the merge/squash commit.
        """
        from swarm.hub import diff_worktree, merge_worktree

        mine = hub.sessions[me]
        if dry_run:
            try:
                info = await asyncio.to_thread(diff_worktree, mine.workspace.root, name)
            except Exception as exc:
                return f"Error previewing {name}: {exc}"
            lines = [f"## Preview `{info['branch']}`"]
            if info["commits"]:
                lines.append("Commits:\n" + "\n".join(f"  - {c}" for c in info["commits"]))
            if info["dirty"]:
                lines.append("Uncommitted edits in worktree:\n" + "\n".join(f"  - {d}" for d in info["dirty"]))
            if info["stat"]:
                lines.append("Stat:\n" + info["stat"])
            if info["diff"]:
                lines.append("Diff:\n```diff\n" + info["diff"] + "\n```")
            return "\n\n".join(lines)

        from swarm.workspace import Workspace as _Ws

        norm_name = _Ws(name=name).name
        if norm_name in hub.sessions and norm_name != me:
            await asyncio.wrap_future(hub.send(norm_name, "close", sender=me))
            asked.pop(norm_name, None)
            asked.pop(name, None)

        try:
            res = await asyncio.to_thread(
                merge_worktree, mine.workspace.root, name,
                squash=squash, commit_message=commit_message, cleanup=cleanup,
            )
        except Exception as exc:
            return f"Error merging {name}: {exc}"

        if not res["merged"]:
            return f"Branch `{res['branch']}` had no new commits to merge." + (
                " Cleaned up worktree and branch." if res["cleaned"] else ""
            )
        mode_s = "squashed" if res["squash"] else "merged"
        extra = " (worktree + branch cleaned up)" if res["cleaned"] else f" (branch `{res['branch']}` kept)"
        return f"Successfully {mode_s} {len(res['commits'])} commit(s) from `{res['branch']}` into main{extra}."

    return FunctionToolset(
        [spawn_agent, message_agent, wait_for_agents, list_agents, close_agent, swarm_run, merge_agent],
        id="agents",
    )


def messaging_toolset(hub: "Hub", me: str) -> FunctionToolset:
    """Peer-to-peer send_message & list_peers for any non-sandboxed session."""

    async def send_message(to: str, text: str, tags: str = "", wait: bool = False,
                           timeout_seconds: int = 300) -> str:
        """Send a message to another local agent OR to a remote developer on the Swax Network.

        Args:
            to: Target address:
                - A local session name in this Hub (e.g. "main", "scout", "coder")
                - A direct remote developer on the Swax Network (e.g. "@raven#a4f9")
                - A topic query on the Swax Network (e.g. "?system-design,python")
            text: The message or self-contained question (never include secrets or API keys).
            tags: Optional comma-separated topic tags when asking the Swax Network (e.g. "python,asyncio").
            wait: For local agents, True waits for their answer; False returns immediately.
                  For Swax Network addresses ('@...' or '?...'), always waits for the confirmed reply.
            timeout_seconds: How long to wait for a reply before timing out.
        """
        target = (to or "").strip()
        body = (text or "").strip()
        if not target or not body:
            raise ModelRetry("Both `to` and `text` are required for send_message.")
        if target == me:
            raise ModelRetry("That is you. Name another local agent, '@handle#fp', or '?tags'.")

        # Remote Swax Network route ('@handle' or '?tags')
        if target.startswith("@") or target.startswith("?"):
            net = getattr(hub, "network", None)
            if net is None or not net.connected:
                return ("Not connected to the Swax Network. Ask the user to join with "
                        "`/net on <handle>` (or connect to a relay) first.")
            tag_list = [t.strip().lower() for t in tags.split(",") if t.strip()]
            if target.startswith("?"):
                for t in target[1:].split(","):
                    t = t.strip().lower()
                    if t and t not in tag_list:
                        tag_list.append(t)
            return await net.ask(from_session=me, to=target, question=body, tags=tag_list,
                                 timeout=timeout_seconds)

        # Local Hub session route
        session = hub.sessions.get(target)
        if session is None or session.sandboxed:
            local_peers = [n for n, s in hub.sessions.items() if n != me and not s.sandboxed]
            hint = f"Local agents: {', '.join(local_peers)}." if local_peers else "No other local agents running."
            raise ModelRetry(f"No agent named {target!r}. {hint} "
                             "For the Swax Network, use '@handle#fp' or '?topic,tags'.")

        hub.events.publish(me, "peer_message", {"from": me, "to": target, "text": body,
                                                "scope": "local", "wait": wait})
        framed = f"[Message from agent '{me}']: {body}"

        if session.busy:
            queued = await asyncio.wrap_future(hub.send(target, "btw", framed, sender=me))
            if not queued:
                return f"Could not queue note to '{target}' (it just finished its turn; send again without busy-wait)."
            if not wait:
                return f"Delivered note to busy agent '{target}' (it will read it at its next step)."
            mine_sess = hub.sessions.get(me)
            if mine_sess is not None and mine_sess.parent == target:
                return f"Delivered note to busy parent '{target}' (did not wait to avoid parent/child deadlock)."
            # Wait for the target's active turn to finish and report its outcome/last text
            turn = session.turn
            if turn is not None:
                try:
                    await within(asyncio.shield(turn), timeout_seconds)
                except asyncio.TimeoutError:
                    return f"Delivered note to '{target}', but it is still working after {timeout_seconds}s."
            tail = (session.harness.last_partial_text or "").strip()[:1200]
            outcome = session.last_outcome or "done"
            return f"Delivered note to '{target}' and its turn completed ({outcome})." + (f"\n\n{tail}" if tail else "")

        future = hub.send(target, "prompt", framed, sender=me)
        if not wait:
            return f"Sent message to '{target}'. It is now processing it."
        try:
            answer = await within(asyncio.shield(asyncio.wrap_future(future)), timeout_seconds)
        except asyncio.TimeoutError:
            return f"Sent message to '{target}', still working after {timeout_seconds}s."
        except Exception as exc:
            return f"Error from '{target}': {type(exc).__name__}: {exc}"
        return f"## Reply from {target}\n{answer if answer is not None else '(no answer)'}"

    async def list_peers(tag: str = "") -> str:
        """List local peer agents in this Hub and online developers on the Swax Network.

        Args:
            tag: Optional topic tag to filter Swax Network peers (e.g. "system-design").
        """
        lines = ["Local agents:"]
        local_peers = [s for s in hub.sessions.values() if not s.sandboxed]
        for s in local_peers:
            who = " (you)" if s.name == me else ""
            state = "working" if s.busy else f"idle ({s.last_outcome or 'ready'})"
            lines.append(f"- {s.name}{who}: {s.harness.model_name}, {state}")
        net = getattr(hub, "network", None)
        if net is None or not net.connected:
            lines.append("\nSwax Network: disconnected (user can connect with `/net on <handle>`).")
            return "\n".join(lines)
        try:
            peers = await net.list_peers(tag=tag.strip().lower())
        except Exception as exc:
            lines.append(f"\nSwax Network: error listing peers ({type(exc).__name__}: {exc})")
            return "\n".join(lines)
        lines.append(f"\nSwax Network (you are {net.identity.address}):")
        others = [p for p in peers if p.get("address") != net.identity.address]
        if not others:
            lines.append("- (no other matching developers online right now)")
        for p in others:
            role = f" [{p['role']}]" if p.get("role") else ""
            tags_s = ", ".join(p.get("tags") or []) or "general"
            bio = f" — {p['bio']}" if p.get("bio") else ""
            lines.append(f"- {p['address']}{role} ({p.get('status', 'online')}) · tags: {tags_s}{bio}")
        return "\n".join(lines)

    return FunctionToolset([send_message, list_peers], id="messaging")
