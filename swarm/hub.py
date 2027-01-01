"""Hub: runs several headless sessions side by side on one asyncio loop.

    hub = Hub()
    coder = await hub.spawn("coder", "ultra", root="E:/proj")
    scout = await hub.spawn("scout", "ollama:qwen3:8b", root="E:/proj-copy")
    hub.events.subscribe(print)                           # every event of every session
    answer = await hub.ask("coder", "fix the failing test")   # waits for the turn
    hub.send("scout", "prompt", "list the TODOs")            # returns a Future at once
    hub.send("coder", "steer", "use pytest")                 # from any thread
    await hub.close()

    in                                 out
    hub.send(to, kind, text) ──► MessageBus ──► Session.serve() ──► Harness.turn()
                                                     │
    subscribers ◄── EventBus ◄── harness listener ◄──┘   (tagged with the session name)

The agents mostly wait on the network, so one loop runs them all at once. A turn is
a task of its own, so a session keeps reading its mailbox while it works: steer,
btw, followup and stop reach it mid-turn.

A coordinator session (coordinator=True) also gets the agent tools (swarm/tools/agents.py),
so the model itself can spawn helpers, message them and wait for their answers.
worktree=True gives a session its own git worktree in <repo>/.agent/worktrees/<name>
on branch swax/<name>, so parallel coders never edit the same files.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import subprocess
from pathlib import Path
from typing import Any, Callable

from swarm import artifacts as _artifacts
from swarm import channels as _channels
from swarm import teams as _teams
from swarm.bus import Command, EventBus, MessageBus
from swarm.harness import Harness, base_prompt
from swarm.meaning import client as meaning
from swarm.tools import agents, subagent, swarm_board
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace
from swarm.within import within

OUTCOMES = {"done", "stopped", "step_limit", "error"}
PEOPLE = {"user", "acp", "web"}          # senders whose words a person typed: the terminal, the editor, the browser


class TurnEnded(RuntimeError):
    """A turn was cancelled or its session closed: somebody wanted that, it is not a fault."""


class SessionBusy(RuntimeError):
    """A prompt arrived while the session was still working on a turn."""


class Session:
    def __init__(self, hub: Hub, name: str, harness: Harness, mailbox: asyncio.Queue, *, sandboxed: bool = False):
        self.hub, self.name, self.harness, self.mailbox = hub, name, harness, mailbox
        self.sandboxed = sandboxed
        self.turn: asyncio.Task | None = None
        self.serving: asyncio.Task | None = None
        self.last_outcome = ""                 # done, stopped, step_limit or error: how the last turn ended
        self.parent: str | None = None         # the coordinator that spawned it

    @property
    def busy(self) -> bool:
        return self.turn is not None and not self.turn.done()

    @property
    def workspace(self) -> Workspace:
        return self.harness.workspace

    def publish(self, kind: str, data: dict | None = None) -> None:
        self.hub.events.publish(self.name, kind, data)

    async def serve(self) -> None:
        """Read commands until 'close'. Each one's result goes to its Future."""
        while True:
            command, future = await self.mailbox.get()
            if command.kind == "close":
                try:
                    await self._close()
                except Exception as exc:
                    if not future.done():
                        future.set_exception(exc)
                else:
                    if not future.done():
                        future.set_result(True)
                finally:
                    while not self.mailbox.empty():
                        try:
                            _, pending_fut = self.mailbox.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if not pending_fut.done():
                            pending_fut.set_exception(TurnEnded(f"Session {self.name!r} closed"))
                return
            try:
                result = await self.handle(command, future)
            except Exception as exc:
                if not future.done():
                    future.set_exception(exc)
                continue
            if result is not _LATER and not future.done():
                future.set_result(result)

    async def handle(self, command: Command, future: concurrent.futures.Future) -> Any:
        h, kind, text = self.harness, command.kind, command.text
        if kind == "prompt":
            if self.busy:
                self.publish("rejected", {"kind": kind, "reason": "busy", "sender": command.sender})
                raise SessionBusy(f"{self.name} is still working on a turn")
            h.expect_turn()
            self.turn = asyncio.create_task(self._turn(text, command.sender, future), name=f"turn-{self.name}")
            return _LATER
        if kind == "steer":
            return h.ce.steer(text)
        if kind == "btw":
            return h.ce.btw(text)
        if kind == "followup":
            return h.ce.followup(text)
        if kind == "stop":
            return h.stop()
        if kind == "compact":
            return await h.compact(text)
        if kind == "context":
            return await h.context_view()
        if kind == "clear":
            if self.busy:
                raise SessionBusy(f"{self.name} is working; stop it before /clear")
            h.clear()
            return True
        if kind == "model":
            return h.set_model(text)
        raise ValueError(f"unhandled command {kind!r}")

    async def _turn(self, prompt: str, sender: str, future: concurrent.futures.Future) -> None:
        self.publish("turn_start", {"prompt": prompt, "sender": sender})
        try:
            output = await self.harness.turn(prompt, by_person=sender in PEOPLE)
            while not self.harness.last_cancelled and self.hub.team.active and self.name in self.hub.team.members:
                follow = await self.hub.team.on_teammate_idle(self.name, str(output or ""))
                if not follow:
                    break
                output = await self.harness.turn(follow, by_person=False)
            if not future.done():
                future.set_result(output)
        except BaseException as exc:          # the harness reports its own errors; this is a bug or a cancel
            if not future.done():
                future.set_exception(exc if isinstance(exc, Exception) else TurnEnded("turn cancelled"))
            if not isinstance(exc, Exception):
                raise
        finally:
            self.publish("idle", {})

    async def _close(self) -> None:
        if self.busy:
            self.harness.stop()
            try:
                await within(asyncio.shield(self.turn), 10)
            except Exception:
                self.turn.cancel()
        try:
            self.harness.toolbox.kill_all_background(self.workspace)
            await self.harness.__aexit__(None, None, None)
        finally:
            self.hub.messages.close(self.name)
            self.hub.sessions.pop(self.name, None)
            self.publish("closed", {})


_LATER = object()        # the Future is resolved later (a prompt: when its turn ends)


class Hub:
    def __init__(self):
        self.events = EventBus()
        self.messages = MessageBus()
        self.sessions: dict[str, Session] = {}
        self.board = swarm_board.SwarmBoard(self)
        self.team = _teams.TeamManager(self)
        self.artifacts = _artifacts.ArtifactStore(hub=self)
        self.channels = _channels.ChannelManager(self)
        self.web_cockpit: Any = None                  # optional WebCockpit attached while running
        self.cross_session: Any = None                # optional CrossSessionBridge (swarm.cross_session)
        self.network: Any = None                      # optional SwaxNode attached via swarm.net.node

    async def enable_cross_session(self, *, session_name: str = "main", name: str = "", root: str | Path | None = None):
        """Start the authenticated local cross-session loopback bridge for this Hub."""
        from swarm.cross_session import CrossSessionBridge

        if self.cross_session is not None:
            return self.cross_session
        bridge = CrossSessionBridge(self, session_name=session_name, name=name, root=root)
        await bridge.start()
        self.cross_session = bridge

        def _on_status(ev):
            if ev.session == bridge.session_name and ev.kind in ("turn_start", "idle"):
                bridge.refresh_status()

        self.events.subscribe(_on_status)
        return bridge

    async def spawn(self, name: str, model: str | object = "super-vl", *, root: str | Path | None = None,
                    budget: int | None = None, toolbox: Toolbox | None = None, prompt: str | None = None,
                    worktree: bool = False, coordinator: bool = False, role: str = "",
                    agent: str = "",
                    parent: str | None = None, allow_messaging: bool = True,
                    allow_subagent: bool = True, allow_board: bool = True, sandboxed: bool = False,
                    include_skills_tool: bool = True, sandbox: Any = None,
                    permissions: Any = None, guardrails: Any = None,
                    budget_controller: Any = None) -> Session:
        """Start a session on the running loop.

        root=None works in the process's working directory. worktree=True works in a new git
        worktree of the repo at root instead. coordinator=True adds the agent tools.
        agent=<name> applies a custom or built-in AgentDef (prompt, tools, effort, memory, isolation).
        sandboxed=True creates a locked-down consultant session (no local tools, no messaging).
        """
        from swarm import paths as _paths
        from swarm.context import agents_def as _agents_def
        from swarm.providers import fast_model_spec
        from swarm.tools.toolbox import LOCAL_TOOLS
        from pydantic_ai.toolsets import FunctionToolset

        name = Workspace(name=name).name                  # the same normalized name everywhere
        if name in self.sessions:
            raise ValueError(f"a session named {name!r} already exists")
        if sandboxed:
            worktree = False
            coordinator = False
            allow_messaging = False
            allow_subagent = False
            allow_board = False
            agent = ""

        base_root_path = Path(root).resolve() if root is not None else Path.cwd().resolve()
        if not self.sessions or name == "main":
            self.artifacts.root = base_root_path
        agent_spec = None
        if agent:
            agent_spec = _agents_def.get_agent(agent, base_root_path)
            if agent_spec is None:
                avail = ", ".join(sorted(_agents_def.discover_agents(base_root_path)))
                raise ValueError(f"Unknown agent {agent!r}. Available agents: {avail}")
            if agent_spec.isolation == "worktree":
                worktree = True
            if agent_spec.permission_mode:
                permissions = subagent.restrict_permissions(permissions, agent_spec.permission_mode)

        if worktree:
            root = await asyncio.to_thread(make_worktree, root or Path.cwd(), name)
            lead_sess = self.sessions.get("main") or (self.sessions.get(parent) if parent else None)
            if lead_sess is not None and lead_sess.harness.hooks is not None:
                try:
                    await lead_sess.harness.hooks.trigger("WorktreeCreate", {
                        "name": name,
                        "branch": f"swax/{name}",
                        "worktree_path": str(root),
                    })
                except Exception:
                    pass
        ws = Workspace(root, name, sandbox=sandbox)
        if guardrails is not None and getattr(guardrails, "_is_child", False):
            guardrails.root = ws.root.resolve()
        ws.output_hook = lambda line: self.events.publish(name, "tool_output", {"line": line})
        if sandboxed:
            toolbox = toolbox or Toolbox(local=False, mcp_config=None, enable_mcp=False)
        else:
            toolbox = toolbox or Toolbox(mcp_config=ws.root / ".agent" / "mcp.json")
        if agent_spec is not None and (agent_spec.tools or agent_spec.disallowed_tools):
            allowed_local = set(agent_spec.tools) if agent_spec.tools else {fn.__name__ for fn in LOCAL_TOOLS}
            allowed_local -= set(agent_spec.disallowed_tools)
            if name != "main":
                allowed_local -= _agents_def.NEVER_IN_SUBAGENT
            selected = [fn for fn in LOCAL_TOOLS if fn.__name__ in allowed_local]
            toolbox.sources.pop("local", None)
            toolbox.add_toolset("local", FunctionToolset(selected, id="local"), [fn.__name__ for fn in selected])
        holder: list[Session] = []
        if coordinator:
            toolbox.add_toolset("agents", agents.agent_toolset(self, name), agents.TOOL_NAMES)
            if "team_lead" not in toolbox.sources:
                toolbox.add_toolset("team_lead", _teams.team_lead_toolset(self, name), _teams.TEAM_LEAD_TOOL_NAMES)
        if allow_messaging and "messaging" not in toolbox.sources:
            toolbox.add_toolset("messaging", agents.messaging_toolset(self, name), agents.MESSAGING_TOOL_NAMES)
        if allow_subagent and "subagent" not in toolbox.sources:
            toolbox.add_toolset("subagent", subagent.subagent_toolset(lambda: holder[0].harness), subagent.TOOL_NAMES)
        if not sandboxed and "local" in toolbox.sources and toolbox._enable_mcp and "meaning" not in toolbox.sources:
            toolbox.add_toolset("meaning", meaning.toolset(), [meaning.TOOL])           # shown to the model once the user has set it up
        if allow_board and "swarm_board" not in toolbox.sources:
            toolbox.add_toolset("swarm_board", swarm_board.board_toolset(self.board, name), swarm_board.BOARD_TOOL_NAMES)
        if not sandboxed and agent_spec is None and "artifacts" not in toolbox.sources:
            toolbox.add_toolset("artifacts", _artifacts.artifact_toolset(self.artifacts, self, name), _artifacts.ARTIFACT_TOOL_NAMES)
        if not sandboxed and agent_spec is None and "channels" not in toolbox.sources:
            toolbox.add_toolset("channels", _channels.channel_toolset(self.channels), _channels.CHANNEL_TOOL_NAMES)
        if prompt is None and not sandboxed and (role or coordinator or agent_spec is not None):
            parts = [base_prompt(ws.root)]
            if agent_spec is not None:
                if agent_spec.prompt:
                    parts.append(f"## Agent Profile ({agent_spec.name})\n{agent_spec.prompt.strip()}")
                if agent_spec.skills:
                    from swarm.hooks import HookManager
                    preloaded = await _agents_def.load_preloaded_skills(
                        agent_spec, base_root_path, permissions=permissions, guardrails=guardrails,
                        hooks=HookManager(base_root_path))
                    if preloaded:
                        parts.append(preloaded)
                if agent_spec.memory:
                    amem = _agents_def.load_agent_memory(agent_spec, base_root_path)
                    if amem:
                        parts.append(amem)
                    mpath = _paths.agent_memory_file(agent_spec.name, agent_spec.memory, base_root_path)
                    parts.append(f"## Persistent Agent Memory Path\nYour persistent memory file is `{mpath}`.")
            if role:
                parts.append(f"Your role: {role}")
            if coordinator:
                parts.append(agents.COORDINATOR_PROMPT)
                parts.append(_teams.TEAM_LEAD_PROMPT)
            prompt = "\n\n".join(filter(None, parts))

        if agent_spec is not None and agent_spec.model and agent_spec.model.lower() != "inherit" and (model is None or model == ""):
            if agent_spec.model.lower() == "fast":
                parent_spec = getattr(self.sessions.get(parent).harness, "model_spec", None) if parent and parent in self.sessions else None
                model = fast_model_spec(parent_spec) or "super-vl"
            else:
                model = agent_spec.model
        if model is None or model == "":
            model = "super-vl"

        def listener(kind, data):
            if kind in OUTCOMES and holder:
                holder[0].last_outcome = kind
            self.events.publish(name, kind, data)

        def status_provider() -> list[str]:
            lines: list[str] = []
            siblings = [s for s in self.sessions.values() if s.name != name and not s.sandboxed]
            if siblings:
                parts = []
                for s in siblings:
                    act = s.harness.ce.todos.active_form() if s.busy else ""
                    st = f"working: {act}" if act else ("working" if s.busy else "idle")
                    parts.append(f"{s.name} ({st})")
                lines.append("sibling agents: " + ", ".join(parts))
            if team_line := self.team.live_summary(name):
                lines.append(team_line)
            if board_line := self.board.live_summary():
                lines.append(board_line)
            if self.cross_session is not None:
                from swarm.cross_session import discover_local_sessions
                try:
                    other_terms = discover_local_sessions(exclude_instance=self.cross_session.instance_id)
                except Exception:
                    other_terms = []
                if other_terms:
                    summary = ", ".join(f"{p.name} ({Path(p.root).name}, {p.status})" for p in other_terms[:6])
                    lines.append(f"other local swax sessions (this session is `{self.cross_session.name}`): {summary}")
            if toolbox.mcp.clients:
                mcps = [f"{c.spec.name} ({c.status}" + (f", {len(c.tool_names)} tools)" if c.connected else ")")
                        for c in toolbox.mcp.clients.values()]
                lines.append("mcp servers: " + ", ".join(mcps))
            net = self.network
            if net is not None and net.connected:
                tags_s = f" · tags: {', '.join(net.tags)}" if net.tags else ""
                lines.append(f"swax network: online as {net.identity.address} ({net.role}, {net.status}{tags_s})")
            if self.channels.channels:
                ch_parts = [f"{c.name} ({c.kind}{', relay' if c.permission_relay else ''})" for c in self.channels.channels.values() if c.running]
                if ch_parts:
                    lines.append("active channels (reply via `channel_reply`): " + ", ".join(ch_parts))
            return lines

        harness = Harness(model, budget=budget, toolbox=toolbox, workspace=ws, prompt=prompt,
                          listener=listener, sandboxed=sandboxed, include_skills_tool=include_skills_tool,
                          permissions=permissions, guardrails=guardrails,
                          status_provider=None if sandboxed else status_provider,
                          effort_override=agent_spec.effort if agent_spec is not None else "",
                          omit_memory=bool(agent_spec.omit_memory) if agent_spec is not None and name != "main" else False,
                          omit_git=bool(agent_spec.omit_git) if agent_spec is not None and name != "main" else False,
                          max_steps=(agent_spec.max_turns if agent_spec is not None and agent_spec.max_turns and name != "main" else None),
                          is_helper=(parent is not None),
                          budget_controller=budget_controller)
        if parent in self.sessions:
            harness.leader = self.sessions[parent].harness
        await harness.__aenter__()                    # connects this session's MCP servers
        session = Session(self, name, harness, self.messages.open(name), sandboxed=sandboxed)
        session.parent = parent
        holder.append(session)
        self.sessions[name] = session
        session.serving = asyncio.create_task(session.serve(), name=f"serve-{name}")
        self.events.publish(name, "spawned", {"model": harness.model_name, "root": str(ws.root),
                                              "worktree": worktree, "coordinator": coordinator,
                                              "agent": agent_spec.name if agent_spec is not None else "",
                                              "parent": parent, "sandboxed": sandboxed})
        return session

    def send(self, to: str, kind: str, text: str = "", *, sender: str = "user", **data) -> concurrent.futures.Future:
        """Send a command from any thread. The Future gets its result (a prompt's: the turn's output)."""
        return self.messages.send(Command(to, kind, text, sender, data))

    async def ask(self, to: str, prompt: str, *, sender: str = "user") -> Any:
        """Prompt a session and wait for the turn's output (None if it stopped or failed)."""
        return await asyncio.wrap_future(self.send(to, "prompt", prompt, sender=sender))

    async def run_swarm(
        self,
        tasks: list[dict[str, Any]],
        *,
        parent: str = "main",
        default_model: str | object | None = None,
        worktree: bool = False,
        auto_close: bool = True,
        timeout_seconds: int = 600,
    ) -> list[dict[str, Any]]:
        """One-shot parallel fan-out: spawn N workers concurrently, run all tasks in parallel, collect results."""
        import time as _time

        if not tasks:
            raise ValueError("Provide at least one task for run_swarm.")
        parent_sess = self.sessions.get(parent)
        base_root = parent_sess.workspace.root if parent_sess is not None else Path.cwd()
        base_model = default_model if default_model is not None else (
            parent_sess.harness.model if parent_sess is not None else "super-vl")
        base_sandbox = parent_sess.workspace.sandbox if parent_sess is not None else None
        base_perms = parent_sess.harness.ce.permissions if parent_sess is not None else None
        base_guardrails = parent_sess.harness.guardrails if parent_sess is not None else None
        base_budget = parent_sess.harness.budget if parent_sess is not None else None

        slots = max(0, agents.MAX_AGENTS - len(self.sessions))
        if len(tasks) > slots:
            raise RuntimeError(
                f"Cannot launch {len(tasks)} parallel workers: only {slots} slot(s) free "
                f"(active={len(self.sessions)}, max={agents.MAX_AGENTS}). Close idle helpers first."
            )

        self.events.publish(parent, "swarm_start", {"count": len(tasks), "worktree": worktree})
        used_names = set(self.sessions.keys())

        def _pick_name(raw_name: str, idx: int) -> str:
            base = Workspace(name=raw_name or f"worker{idx}").name
            cand = base
            n = 2
            while cand in used_names:
                cand = f"{base}_{n}"
                n += 1
            used_names.add(cand)
            return cand

        from swarm.context import agents_def as _agents_def
        from swarm.providers import fast_model_spec
        specs: list[dict[str, Any]] = []
        for idx, item in enumerate(tasks, 1):
            if isinstance(item, str):
                item = {"task": item}
            prompt_text = str(item.get("task") or item.get("prompt") or "").strip()
            if not prompt_text:
                raise ValueError(f"Worker {idx} has no `task`.")
            w_agent = str(item.get("agent") or "").strip()
            w_spec = _agents_def.get_agent(w_agent, base_root) if w_agent else None
            w_name = _pick_name(str(item.get("name", "") or w_agent), idx)
            w_wt = bool(item["worktree"]) if "worktree" in item else (
                True if (w_spec is not None and w_spec.isolation == "worktree") else bool(worktree)
            )
            w_model = item.get("model")
            parent_spec = getattr(parent_sess.harness, "model_spec", None) if parent_sess is not None else None
            parent_bc = getattr(parent_sess.harness, "budget", None) if parent_sess is not None else None
            force_fast = False
            if not w_model and w_spec is not None and w_spec.model and w_spec.model.lower() != "inherit":
                if w_spec.model.lower() == "fast":
                    force_fast = True
                else:
                    w_model = w_spec.model
            if not w_model and parent_bc is not None and isinstance(parent_spec, str):
                from swarm import budget as _budget_mod
                parent_bc.reload_if_changed()
                sub_dec = _budget_mod.choose_subagent_route(
                    parent_spec, parent_bc.policy, worktree=w_wt, task=prompt_text,
                    force_fast=force_fast, pin_single=parent_bc.pin_single,
                )
                if sub_dec is not None:
                    w_model = sub_dec.spec
            if not w_model and force_fast:
                w_model = fast_model_spec(parent_spec) or base_model
            specs.append({
                "name": w_name,
                "task": prompt_text,
                "role": str(item.get("role") or item.get("task_role") or "").strip(),
                "agent": w_agent,
                "model": w_model or base_model,
                "worktree": w_wt,
            })

        async def _run_one(spec: dict[str, Any]) -> dict[str, Any]:
            started = _time.perf_counter()
            sess: Session | None = None
            board_task = self.board.add_task(
                f"[{spec['name']}] {spec['task'][:72]}", spec["task"], created_by=parent)
            self.board.claim_task(owner=spec["name"], task_id=board_task.task_id)
            try:
                sess = await self.spawn(
                    spec["name"],
                    spec["model"],
                    root=base_root,
                    worktree=spec["worktree"],
                    role=spec["role"],
                    agent=spec["agent"],
                    parent=parent,
                    sandbox=base_sandbox,
                    permissions=base_perms,
                    guardrails=base_guardrails.clone_for_child() if base_guardrails is not None else None,
                    budget_controller=base_budget,
                )
                answer = await within(
                    self.ask(sess.name, spec["task"], sender=parent),
                    timeout=max(5, int(timeout_seconds)),
                )
                outcome = sess.last_outcome or "done"
                text_out = answer if answer is not None else "(no answer)"
                self.board.complete_task(
                    board_task.task_id, text_out[:300],
                    owner=spec["name"], status="done" if outcome == "done" else "blocked",
                )
                return {
                    "name": sess.name,
                    "role": spec["role"],
                    "model": sess.harness.model_name,
                    "worktree": spec["worktree"],
                    "branch": f"swax/{sess.name}" if spec["worktree"] else "",
                    "root": str(sess.workspace.root),
                    "outcome": outcome,
                    "seconds": round(_time.perf_counter() - started, 2),
                    "answer": text_out,
                    "error": "",
                }
            except asyncio.TimeoutError:
                self.board.complete_task(
                    board_task.task_id, f"timed out after {timeout_seconds}s",
                    owner=spec["name"], status="blocked",
                )
                return {
                    "name": spec["name"],
                    "role": spec["role"],
                    "model": sess.harness.model_name if sess else str(spec["model"]),
                    "worktree": spec["worktree"],
                    "branch": f"swax/{spec['name']}" if spec["worktree"] else "",
                    "root": str(sess.workspace.root) if sess else "",
                    "outcome": "timeout",
                    "seconds": round(_time.perf_counter() - started, 2),
                    "answer": "",
                    "error": f"timed out after {timeout_seconds}s",
                }
            except Exception as exc:
                self.board.complete_task(
                    board_task.task_id, f"{type(exc).__name__}: {exc}",
                    owner=spec["name"], status="blocked",
                )
                return {
                    "name": spec["name"],
                    "role": spec["role"],
                    "model": str(spec["model"]),
                    "worktree": spec["worktree"],
                    "branch": f"swax/{spec['name']}" if spec["worktree"] else "",
                    "root": str(sess.workspace.root) if sess else "",
                    "outcome": "error",
                    "seconds": round(_time.perf_counter() - started, 2),
                    "answer": "",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            finally:
                if auto_close and sess is not None and sess.name in self.sessions:
                    try:
                        await self.close(sess.name)
                    except Exception:
                        pass

        results = list(await asyncio.gather(*(_run_one(s) for s in specs)))
        succeeded = sum(1 for r in results if r["outcome"] == "done")
        self.events.publish(parent, "swarm_done", {
            "count": len(results),
            "succeeded": succeeded,
        })
        if parent_sess is not None and parent_sess.harness.hooks is not None:
            await parent_sess.harness.hooks.trigger("OnSwarmDone", {
                "count": len(results),
                "succeeded": succeeded,
                "worktree": worktree,
                "outcomes": [r["outcome"] for r in results],
            })
        return results

    async def close(self, name: str | None = None) -> None:
        """Close one session, or all of them (and disconnect the Swax Network & cross-session bridge when closing all)."""
        if name is None and self.cross_session is not None:
            try:
                await self.cross_session.stop()
            except Exception:
                pass
            self.cross_session = None
        if name is None:
            try:
                await self.channels.close()
            except Exception:
                pass
        if name is None and self.network is not None:
            try:
                await self.network.disconnect()
            except Exception:
                pass
            self.network = None
        names = [name] if name else list(self.sessions)
        waits = [asyncio.wrap_future(self.send(n, "close")) for n in names if n in self.sessions]
        await asyncio.gather(*waits, return_exceptions=True)


def make_worktree_info(root: str | Path, name: str) -> tuple[Path, bool, bool]:
    """Create or reuse `<repo>/.agent/worktrees/<name>` on branch `swax/<name>`.

    Returns `(worktree_path, created_worktree, created_branch)` so callers only clean up
    worktrees and branches that they created in the current run.
    """
    import subprocess

    from swarm.security import own_git

    def git(*args, cwd):
        r = subprocess.run(own_git.argv(cwd, *args), cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
        return r.stdout.strip()

    top = Path(git("rev-parse", "--show-toplevel", cwd=root)).resolve()
    path = top / ".agent" / "worktrees" / name
    if (path / ".git").exists():
        return path, False, False
    branch = f"swax/{name}"
    exists = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=top,
                            capture_output=True, stdin=subprocess.DEVNULL).returncode == 0
    path.parent.mkdir(parents=True, exist_ok=True)
    if not (ignore := path.parent / ".gitignore").exists():         # `git add .` in the project must not take them along
        ignore.write_text("*\n", encoding="utf-8")
    # A worktree folder deleted by hand stays registered in git and blocks `worktree add`.
    subprocess.run(["git", "worktree", "prune"], cwd=top, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
    if exists:
        git("worktree", "add", str(path), branch, cwd=top)
        return path, True, False
    git("worktree", "add", "-b", branch, str(path), "HEAD", cwd=top)
    return path, True, True


def make_worktree(root: str | Path, name: str) -> Path:
    """<repo>/.agent/worktrees/<name> on branch swax/<name>, from HEAD. Reused if it exists."""
    return make_worktree_info(root, name)[0]


def _identity_args(cwd: str | Path) -> list[str]:
    """Commit as the user when git knows who they are; as `swax` only on a machine with no identity
    (a fresh PC or CI), where `git commit` would otherwise fail."""
    name = _run_git(["config", "user.name"], cwd, check=False).stdout.strip()
    email = _run_git(["config", "user.email"], cwd, check=False).stdout.strip()
    out = []
    if not name:
        out += ["-c", "user.name=swax"]
    if not email:
        out += ["-c", "user.email=swax@local"]
    return out


def _run_git(args: list[str], cwd: str | Path, *, check: bool = True) -> subprocess.CompletedProcess:
    from swarm.security import own_git
    own_git.check(cwd)              # hooks run: a merge or a commit is what the user asked for
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r


def diff_worktree(root: str | Path, name: str, *, max_lines: int = 300) -> dict[str, Any]:
    """Inspect a helper agent's worktree branch (`swax/<name>`) vs current HEAD (including dirty edits)."""
    clean = Workspace(name=name).name
    branch = f"swax/{clean}"
    top = Path(_run_git(["rev-parse", "--show-toplevel"], root).stdout.strip()).resolve()
    wt_path = top / ".agent" / "worktrees" / clean

    branch_exists = _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], top, check=False).returncode == 0
    if not branch_exists:
        raise RuntimeError(f"No worktree branch {branch!r} found for agent {clean!r}.")

    commits = [l for l in _run_git(["log", "--oneline", f"HEAD..{branch}"], top, check=False).stdout.splitlines() if l.strip()]
    stat = _run_git(["diff", "--stat", f"HEAD...{branch}"], top, check=False).stdout.strip()
    diff_text = _run_git(["diff", f"HEAD...{branch}"], top, check=False).stdout
    dirty_lines: list[str] = []
    dirty_diff = ""
    if wt_path.is_dir():
        dirty_lines = [l for l in _run_git(["status", "--porcelain"], wt_path, check=False).stdout.splitlines() if l.strip()]
        if dirty_lines:
            dirty_diff = _run_git(["diff", "HEAD"], wt_path, check=False).stdout

    combined = "\n".join(p for p in (diff_text.strip(), dirty_diff.strip()) if p)
    lines = combined.splitlines()
    truncated = len(lines) > max_lines
    shown = "\n".join(lines[:max_lines]) + (f"\n… ({len(lines) - max_lines} more diff lines)" if truncated else "")
    return {
        "agent": clean,
        "branch": branch,
        "worktree": str(wt_path) if wt_path.is_dir() else "",
        "commits": commits,
        "dirty": dirty_lines,
        "stat": stat,
        "diff": shown,
    }


def kept_for(res: dict[str, Any]) -> str:
    """Why a merge left the worktree there, in words. Empty when it did not."""
    unseen = res.get("ignored_files") or []
    if not unseen or res.get("cleaned"):
        return ""
    more = f" and {len(unseen) - 5} more" if len(unseen) > 5 else ""
    return (f" Its folder .agent/worktrees/{res['agent']} holds files that git ignores, so they were not merged: "
            f"{', '.join(unseen[:5])}{more}.")


def merge_worktree(
    root: str | Path,
    name: str,
    *,
    squash: bool = False,
    commit_message: str = "",
    cleanup: bool = True,
    ready: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Commit any dirty worktree changes on `swax/<name>`, merge cleanly into main, and optionally clean up.

    `ready` is called once nothing speaks against the merge, before anything changes: the time to close the helper."""
    clean = Workspace(name=name).name
    branch = f"swax/{clean}"
    top = Path(_run_git(["rev-parse", "--show-toplevel"], root).stdout.strip()).resolve()
    wt_path = top / ".agent" / "worktrees" / clean

    if _run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], top, check=False).returncode != 0:
        raise RuntimeError(f"No worktree branch {branch!r} found for agent {clean!r}.")

    # Ensure main checkout is clean enough to merge safely
    main_dirty = [l for l in _run_git(["status", "--porcelain"], top, check=False).stdout.splitlines()
                  if l.strip() and not l.startswith("?? .agent/")]          # swax's own folder, worktrees included
    if main_dirty:
        raise RuntimeError(
            "Main working tree has uncommitted changes; commit or stash them before merging "
            f"{branch}: {', '.join(main_dirty[:5])}"
        )
    if ready:
        ready()

    auto_committed = False
    unseen: list[str] = []                  # ignored by git, so neither committed nor merged: the folder stays for them
    if wt_path.is_dir():
        from swarm.tools.subagent import ignored_work
        wt_dirty = [l for l in _run_git(["status", "--porcelain", "--untracked-files=normal"], wt_path).stdout.splitlines() if l.strip()]
        unseen = ignored_work(wt_path)
        if wt_dirty:
            _run_git(["add", "-A"], wt_path)
            _run_git(
                [*_identity_args(wt_path), "commit", "-m", f"swax({clean}): worktree changes"],
                wt_path,
            )
            auto_committed = True

    commits = [l for l in _run_git(["log", "--oneline", f"HEAD..{branch}"], top, check=False).stdout.splitlines() if l.strip()]
    if not commits:
        cleaned = False
        if cleanup and not unseen:
            if wt_path.is_dir():
                _run_git(["worktree", "remove", "--force", str(wt_path)], top, check=False)
            _run_git(["branch", "-D", branch], top, check=False)
            cleaned = True
        return {
            "agent": clean, "branch": branch, "merged": False, "reason": "no new commits to merge",
            "commits": [], "auto_committed": auto_committed, "cleaned": cleaned, "ignored_files": unseen,
        }

    msg = (commit_message or "").strip() or f"Merge swax agent '{clean}' ({branch})"
    if squash:
        m = _run_git([*_identity_args(top), "merge", "--squash", branch], top, check=False)
        if m.returncode != 0:
            _run_git(["reset", "--merge"], top, check=False)
            raise RuntimeError(f"Merge conflict while squashing {branch}: {(m.stderr or m.stdout).strip()}")
        _run_git([*_identity_args(top), "commit", "-m", msg], top)
    else:
        m = _run_git(
            [*_identity_args(top), "merge", "--no-ff", "-m", msg, branch],
            top, check=False,
        )
        if m.returncode != 0:
            _run_git(["merge", "--abort"], top, check=False)
            raise RuntimeError(f"Merge conflict while merging {branch} (aborted cleanly): {(m.stderr or m.stdout).strip()}")

    cleaned = False
    if cleanup and not unseen:
        if wt_path.is_dir():
            _run_git(["worktree", "remove", "--force", str(wt_path)], top, check=False)
        _run_git(["branch", "-D", branch], top, check=False)
        cleaned = True

    return {
        "agent": clean,
        "branch": branch,
        "merged": True,
        "squash": squash,
        "commits": commits,
        "auto_committed": auto_committed,
        "cleaned": cleaned,
        "ignored_files": unseen,
    }
