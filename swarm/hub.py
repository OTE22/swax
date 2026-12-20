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
from pathlib import Path
from typing import Any

from swarm.bus import Command, EventBus, MessageBus
from swarm.harness import Harness, base_prompt
from swarm.tools import agents
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

OUTCOMES = {"done", "stopped", "step_limit", "error"}


class SessionBusy(RuntimeError):
    """A prompt arrived while the session was still working on a turn."""


class Session:
    def __init__(self, hub: Hub, name: str, harness: Harness, mailbox: asyncio.Queue):
        self.hub, self.name, self.harness, self.mailbox = hub, name, harness, mailbox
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
                await self._close()
                future.set_result(True)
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
            output = await self.harness.turn(prompt)
            if not future.done():
                future.set_result(output)
        except BaseException as exc:          # the harness reports its own errors; this is a bug or a cancel
            if not future.done():
                future.set_exception(exc if isinstance(exc, Exception) else RuntimeError("turn cancelled"))
            if not isinstance(exc, Exception):
                raise
        finally:
            self.publish("idle", {})

    async def _close(self) -> None:
        if self.busy:
            self.harness.stop()
            try:
                await asyncio.wait_for(asyncio.shield(self.turn), 10)
            except Exception:
                self.turn.cancel()
        try:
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

    async def spawn(self, name: str, model: str | object = "super-vl", *, root: str | Path | None = None,
                    budget: int | None = None, toolbox: Toolbox | None = None, prompt: str | None = None,
                    worktree: bool = False, coordinator: bool = False, role: str = "",
                    parent: str | None = None) -> Session:
        """Start a session on the running loop.

        root=None works in the process's working directory. worktree=True works in a new git
        worktree of the repo at root instead. coordinator=True adds the agent tools.
        """
        name = Workspace(name=name).name                  # the same normalized name everywhere
        if name in self.sessions:
            raise ValueError(f"a session named {name!r} already exists")
        if worktree:
            root = await asyncio.to_thread(make_worktree, root or Path.cwd(), name)
        ws = Workspace(root, name)
        ws.output_hook = lambda line: self.events.publish(name, "tool_output", {"line": line})
        toolbox = toolbox or Toolbox(mcp_config=ws.root / ".agent" / "mcp.json")
        if coordinator:
            toolbox.add_toolset("agents", agents.agent_toolset(self, name), agents.TOOL_NAMES)
        if prompt is None and (role or coordinator):
            prompt = "\n\n".join(filter(None, [base_prompt(ws.root), role and f"Your role: {role}",
                                                 coordinator and agents.COORDINATOR_PROMPT]))
        holder: list[Session] = []

        def listener(kind, data):
            if kind in OUTCOMES and holder:
                holder[0].last_outcome = kind
            self.events.publish(name, kind, data)

        harness = Harness(model, budget=budget, toolbox=toolbox, workspace=ws, prompt=prompt, listener=listener)
        await harness.__aenter__()                    # connects this session's MCP servers
        session = Session(self, name, harness, self.messages.open(name))
        session.parent = parent
        holder.append(session)
        self.sessions[name] = session
        session.serving = asyncio.create_task(session.serve(), name=f"serve-{name}")
        self.events.publish(name, "spawned", {"model": harness.model_name, "root": str(ws.root),
                                              "worktree": worktree, "coordinator": coordinator, "parent": parent})
        return session

    def send(self, to: str, kind: str, text: str = "", *, sender: str = "user", **data) -> concurrent.futures.Future:
        """Send a command from any thread. The Future gets its result (a prompt's: the turn's output)."""
        return self.messages.send(Command(to, kind, text, sender, data))

    async def ask(self, to: str, prompt: str, *, sender: str = "user") -> Any:
        """Prompt a session and wait for the turn's output (None if it stopped or failed)."""
        return await asyncio.wrap_future(self.send(to, "prompt", prompt, sender=sender))

    async def close(self, name: str | None = None) -> None:
        """Close one session, or all of them."""
        names = [name] if name else list(self.sessions)
        waits = [asyncio.wrap_future(self.send(n, "close")) for n in names if n in self.sessions]
        await asyncio.gather(*waits, return_exceptions=True)


def make_worktree(root: str | Path, name: str) -> Path:
    """<repo>/.agent/worktrees/<name> on branch swax/<name>, from HEAD. Reused if it exists."""
    import subprocess

    def git(*args, cwd):
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
        return r.stdout.strip()

    top = Path(git("rev-parse", "--show-toplevel", cwd=root)).resolve()
    path = top / ".agent" / "worktrees" / name
    if (path / ".git").exists():
        return path
    branch = f"swax/{name}"
    exists = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=top,
                            capture_output=True, stdin=subprocess.DEVNULL).returncode == 0
    path.parent.mkdir(parents=True, exist_ok=True)
    if exists:
        git("worktree", "add", str(path), branch, cwd=top)
    else:
        git("worktree", "add", "-b", branch, str(path), "HEAD", cwd=top)
    return path
