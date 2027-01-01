"""The terminal's /commands in an editor's chat, over `swax --acp`.

`_swax/command` {sessionId, id, text, columns} runs a line with the same code as the terminal (cli/app.py), so both
always do the same. A `Desk` stands where the terminal has its Runner: the same methods, on the chat's own session.
What a command prints comes as `_swax/event` {kind: "command", id, text}, with the terminal's colour codes. It may go
on after the answer: a helper that works, a friend who replies.

The answer says what the editor has to do itself:
    prompt   run this as the next turn (/review, /plan <goal>, /autopilot, /followup when idle)
    open     open this saved chat (/resume <id>)
    page     show the Network page, with this friend (/chat @name)
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import re
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from rich import box
from rich.console import Console, Group
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from swarm import workspace
from swarm.cli import app as _app
from swarm.cli import gui as ui
from swarm.cli.docs import COMMAND_DOCS
from swarm.cli.runner import Runner
from swarm.context import skills

if TYPE_CHECKING:
    from swarm.cli.acp import ACPChat, ACPServer

MAX_OUTPUT = 400_000                # characters of one command
_desk: contextvars.ContextVar["Desk"] = contextvars.ContextVar("swax_desk")
_request: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("swax_request")


class _Here:
    """`runner` for the commands in cli/app.py: the desk of the chat that this command was typed in."""

    def __getattr__(self, name: str) -> Any:
        return getattr(_desk.get(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(_desk.get(), name, value)


HERE = _Here()


NARROW = 70                         # an editor's side bar holds about 36 characters, its tabs more than 100


class _Page(Console):
    """The chat draws a frame around each command, so the terminal's own is left out. In a narrow chat it would only take
    room from the text, and in a wide one the signs in its title, which an editor draws wider, push its edge out."""

    def print(self, *objects: Any, **options: Any) -> None:
        super().print(*map(self._bare, objects), **options)

    def _render_buffer(self, buffer: Any) -> str:
        return super()._render_buffer(ui.without_codes(buffer))

    def _bare(self, thing: Any) -> Any:
        if isinstance(thing, Panel):
            title, foot = (Text.from_markup(t.strip()) if isinstance(t, str) else t for t in (thing.title, thing.subtitle))
            if isinstance(title, Text):
                title.stylize(thing.border_style)
                title.stylize("bold")
            return Group(*(self._bare(x) for x in (title, thing.renderable, foot) if x))
        if isinstance(thing, Table) and self.width < NARROW:
            if len(thing.columns) > 2:
                return self._stack(thing)
            thing.box, thing.pad_edge = thing.box and box.SIMPLE_HEAD, False
            for column in thing.columns:
                column.no_wrap, column.overflow = False, "fold"
        return Group(*map(self._bare, thing.renderables)) if isinstance(thing, Group) else thing

    def _stack(self, table: Table) -> Group:
        """Three columns don't fit: each row becomes a few lines, the first cell above the others."""
        out: list[Any] = [Text.from_markup(table.title, style="bold")] if isinstance(table.title, str) else []
        heads = [Text.from_markup(c.header).plain.strip() if isinstance(c.header, str) else "" for c in table.columns]
        for row in zip(*(c.cells for c in table.columns)):
            for n, cell in enumerate(row):
                if isinstance(cell, str):
                    cell = Text.from_markup(cell, style=table.columns[n].style)
                if isinstance(cell, Text):
                    if not cell.plain.strip():
                        continue
                    cell = cell.copy()
                    cell.no_wrap, cell.overflow, cell.justify = False, "fold", "left"
                    if n and heads[n]:
                        cell = Text.assemble((f"{heads[n]}: ", "dim"), cell)
                out.append(Padding(cell, (0, 0, 0, 2 if n else 0)))
        return Group(*out)


class Screen:
    """What one command prints, sent to the editor as it comes. Rich writes to it like to a file."""

    def __init__(self, server: "ACPServer", chat_id: str, id: str, columns: int):
        self.server, self.chat_id, self.id = server, chat_id, id
        self.sent, self.muted, self.stop_next = 0, False, False
        self._lock, self._text = threading.Lock(), ""
        self.console = _Page(file=self, width=columns, height=50, force_terminal=True, color_system="standard",  # type: ignore[arg-type]
                               no_color=False, legacy_windows=False, highlight=False, _environ={"TERM": "xterm"})

    def write(self, text: str) -> int:
        with self._lock:
            self._text += text
        return len(text)

    def flush(self) -> None:
        with self._lock:
            text, self._text = self._text, ""
        if not text or self.muted or self.sent > MAX_OUTPUT:
            return
        self.sent += len(text)
        if self.sent > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + "\n… the rest is not shown\n"
        self.server._notify_swax(self.chat_id, "command", id=self.id, text=text)

    def status(self, text: str | None) -> None:
        if not self.muted:
            self.server._notify_swax(self.chat_id, "command", id=self.id, status=text or "")


class _Talk:
    """/chat: in an editor the conversation is on the Network page."""

    def __init__(self, desk: "Desk"):
        self.desk = desk

    def short(self, address: str) -> str:
        return self.desk.net.short(address)

    def show_friends(self) -> None:
        self.desk.request["page"] = ""

    def open(self, name: str) -> bool:
        try:
            address = self.desk.net._friends.resolve(name)
        except Exception as exc:
            ui.warn(_app._exc_text(exc))
            return False
        if not self.desk.net._friends.is_friend(address):
            names = ", ".join(self.short(a) for a in self.desk.net._friends.friend_addresses()[:5])
            ui.warn(f"{name} is not your friend yet. Your friends: {names or 'none yet, see /net greet'}")
            return False
        self.peer = self.desk.request["page"] = address
        return True

    def say(self, text: str):
        return asyncio.run_coroutine_threadsafe(self.desk.net.handle({"action": "say", "to": self.peer, "text": text}), self.desk.loop)

    def close(self) -> bool:
        ui.info("The Network page has the chats with your friends. The arrow at its top goes back to swax.")
        return True

    def take_draft(self) -> str:
        return ""

    def forget_offer(self) -> None:
        pass


class Desk(Runner):
    """The Runner of one chat in an editor. It starts nothing of its own: the session, the network and the loop are the server's."""

    screen = False

    def __init__(self, server: "ACPServer", chat: "ACPChat"):
        from swarm.checkpoints import CheckpointManager
        from swarm.evals.replay import ReplayRecorder

        self.server, self.chat_of = server, chat
        self.name, self.hub, self.loop = chat.hub_name, server.hub, asyncio.get_running_loop()
        self.session, self.harness, self.ce = chat.session, chat.session.harness, chat.session.harness.ce
        self.sandbox, self.permissions, self.guardrails = chat.sandbox, chat.permissions, chat.session.harness.guardrails
        self.swarm, self.verbose, self.active = server.swarm, False, None
        self.sessions, self.checkpoints = server.store, CheckpointManager(self.session.workspace.root)
        self.recorder: Any = ReplayRecorder(self.hub, session_name=self.name)
        self.opik_tracer: Any = None
        self.totals = {"prompt": 0, "completion": 0, "reasoning": 0, "cached": 0, "calls": 0,
                       "cost_usd": 0.0, "cache_saved_usd": 0.0, "unpriced": 0}
        self.chat: Any = _Talk(self)
        self.columns = 80
        self._running: dict[str, tuple[Screen, set[concurrent.futures.Future]]] = {}
        self._helper_turns: dict[str, int] = {}
        self._screens: dict[str, Screen] = {}            # helper -> where its lines go
        self._new_helpers: set[str] = set()

    # ------------------------------------------------ what differs from a terminal

    @property
    def session_id(self) -> str:                          # type: ignore[override]
        return self.chat_of.id

    @session_id.setter
    def session_id(self, value: str | None) -> None:      # /clear and /sessions delete: the editor handles those chats
        pass

    @property
    def request(self) -> dict[str, Any]:
        """What the editor has to do after the command that is running here. Several can run at once."""
        return _request.get({})

    @property
    def busy(self) -> bool:
        return self.session.busy or self.chat_of.starting

    def rename_session(self, new_name: str) -> str:
        """The window has one name for other swax on this computer; it stands for the chat in which it was given."""
        if self.hub.cross_session is not None:
            self.hub.cross_session.session_name = self.name
        return super().rename_session(new_name)

    def send(self, kind: str, text: str = "", timeout: float | None = 30):
        if kind in ("steer", "btw", "followup"):
            while self.chat_of.starting and not self.session.busy:       # its checkpoint is being saved: the note would be lost
                time.sleep(0.03)
        return super().send(kind, text, timeout)

    @property
    def web_cockpit(self) -> Any:                         # type: ignore[override]
        return self.server.cockpit

    @web_cockpit.setter
    def web_cockpit(self, value: Any) -> None:
        self.server.cockpit = value

    @property
    def net(self):
        return self.server.net_desk()

    @property
    def relay(self) -> Any:                               # type: ignore[override]
        return self.net.relay

    def team(self) -> list:
        mine = [self.session]
        for s in list(self.hub.sessions.values()):        # a helper is always younger than its parent
            if s is not self.session and s.parent in {m.name for m in mine}:
                mine.append(s)
        return mine

    def call(self, coro, timeout: float | None = None):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        screen, waits = self._running.get(_command.get(""), (None, set()))
        waits.add(future)
        if screen is not None and screen.stop_next:       # stopped before it had begun to wait for anything
            screen.stop_next = False
            future.cancel()
        try:
            return future.result(timeout)
        except concurrent.futures.CancelledError:
            raise RuntimeError("stopped") from None
        finally:
            waits.discard(future)

    def start(self, prompt: str) -> None:
        self.request["prompt"] = prompt                   # the editor runs the turns

    run = start

    def save_session(self, title: str = ""):
        rec = self.sessions.save(self.harness, session_id=self.session_id, title=title)
        return self._titled(rec) if title else rec

    def resume_session(self, query: str = "latest"):
        rec = self.sessions.find(query, root=self.harness.workspace.root)
        self.request["open"] = rec.session_id
        return None

    def fork_session(self, source: str = "", *, title: str = "", at_turn: int | None = None):
        if source:
            rec, _, _ = self.sessions.fork(
                source,
                root=self.harness.workspace.root,
                title=title,
                at_turn=at_turn,
                search_all=True,
            )
        else:
            rec, _ = self.sessions.fork_from_harness(
                self.harness,
                source_session_id=self.session_id or "",
                title=title,
                at_turn=at_turn,
                messages=self.harness.so_far(),
            )
        self.request["open"] = rec.session_id
        return rec

    def _titled(self, rec):
        """The editor shows the name of an open chat: it must hear of a new one."""
        if rec.session_id in self.server.chats:
            self.server._notify_swax(rec.session_id, "title", title=rec.title)
        return rec

    def retitle_session(self, query: str, title: str):
        return self._titled(super().retitle_session(query, title))

    def delete_session(self, query: str):
        rec = self.sessions.find(query, root=self.harness.workspace.root, guess=False)
        if rec.session_id in self.server.chats:
            raise FileNotFoundError(f"“{rec.title}” is open here. Delete it from the list of chats: /history")
        return self.sessions.delete(rec.path, root=self.harness.workspace.root)

    # The network of an editor is its Network page (cli/acp_net.py): one connection, wherever it was made.

    def net_connect(self, handle: str, *, relay_url: str | None = None, tags: list[str] | None = None, role: str = "dev",
                    visibility: str = "private", **_: Any) -> dict:
        from swarm.net import prefs
        prefs.update(tags=list(tags or []), role=role, visibility=visibility)
        self.call(self.net.handle({"action": "connect", "handle": handle, "relay": relay_url, "force": True}), timeout=30)
        info = self.network._info()
        self.loop.call_soon_threadsafe(self.net.changed)
        return info

    def net_disconnect(self) -> bool:
        if self.network is None:
            return False
        self.call(self.net.leave(), timeout=15)
        self.loop.call_soon_threadsafe(self.net.changed)
        return True

    @property
    def door(self) -> Any:
        return getattr(self.net, "door", None)

    def full_access(self) -> None:
        """Enable yolo mode safely in ACP without accessing terminal-only prompter internals."""
        self.permissions.set_mode("yolo")
        self.server.settings_changed(self.chat_of)

    def net_host(self, port: int = 8765, anywhere: bool = False) -> int:
        self.call(self.net.open_relay(port, anywhere=anywhere) if anywhere else self.net.open_relay(port), timeout=15)
        self.loop.call_soon_threadsafe(self.net.changed)
        return self.relay.port

    def net_host_stop(self) -> bool:
        if self.relay is None:
            return False
        self.call(self.net._unhost(), timeout=10)
        self.loop.call_soon_threadsafe(self.net.changed)
        return True

    def _show_question(self, friend: str = "") -> None:
        """The question before anything is sent is on the Network page. The answer comes into the box of the command."""
        self.request.update(page=friend, keep=True)
        ui.info("Look at it on the Network page: nothing is sent before you press Send. The answer comes here.")

    def net_ask(self, to: str, question: str, tags: list[str] | None = None):
        if self.network is None or not self.network.connected:
            raise ConnectionError(self._net_offline())
        future, friends = asyncio.run_coroutine_threadsafe(self.net.ask_from_chat(self.name, to, question, tags), self.loop), self.net._friends
        try:
            address = "" if to.startswith("?") else friends.resolve(to)
        except Exception:                                 # not known here: the request says so
            address = ""
        self._show_question(address if address and friends.is_friend(address) else "")
        return future

    def net_council(self, question: str, **how: Any):
        future = super().net_council(question, **how)
        self._show_question()
        return future

    def net_inbox(self) -> list[dict]:
        found = super().net_inbox()
        for item in found:                                # also in the chat with that friend
            if item["kind"] == "note":
                self.loop.call_soon_threadsafe(self.net._receive, item["from"], str(item["body"].get("text", "")))
        return found

    def borrow_use(self, loan) -> bool:
        used = super().borrow_use(loan)
        self.server.settings_changed(self.chat_of)
        return used

    # --------------------------------------------------------------- one line

    async def do(self, id: str, line: str, columns: int, waiting: list[str]) -> dict[str, Any]:
        self.columns, self.waiting = columns, tuple(waiting)
        request: dict[str, Any] = {}
        screen = Screen(self.server, self.chat_of.id, id, columns)
        before = self.harness.history, len(self.harness.history)
        self._running[id] = screen, set()
        word = line.split(None, 1)[0].lower()
        if word == "/borrow":
            self.server.borrower = self

        def go() -> None:
            _desk.set(self), ui.ELSEWHERE.set(screen), _command.set(id), _request.set(request)
            if not isinstance(_app.runner, _Here):
                _app.runner = HERE                        # type: ignore[assignment]
            with workspace.use(self.harness.workspace):   # /scratch, /plan and `!` mean this chat's folder
                _app.handle_command(line)
        try:
            await asyncio.to_thread(go)                   # in a copy of this context, so nothing leaks into the next command
        finally:
            screen.flush()
            self._running.pop(id, None)
        if word == "/rewind" and not self.busy and before != (self.harness.history, len(self.harness.history)):
            await asyncio.to_thread(self.save_session)
            self.server.replay(self.chat_of, again=True)
        return request

    def stop(self, id: str) -> bool:
        screen, waits = self._running.get(id, (None, set()))
        if screen is None:
            return False
        screen.muted = True
        screen.stop_next = not waits
        for future in list(waits):
            future.cancel()
        return True

    # ---------------------------------------------------------------- events

    def _on_helper(self, e) -> None:
        if e.kind == "turn_start" and e.data["sender"] == self.name:
            e = replace(e, data={**e.data, "sender": "main"})
        super()._on_helper(e)

    def _show(self, screen: Screen, draw, event) -> None:
        def go() -> None:
            _desk.set(self), ui.ELSEWHERE.set(screen)
            draw(event)
        contextvars.copy_context().run(go)

    def on_helper(self, event) -> None:
        """A helper of this chat did something: its lines come in a block of their own, one for each task."""
        name = event.session
        if name not in self._screens or event.kind == "turn_start" and name not in self._new_helpers:
            n = self._helper_turns[name] = self._helper_turns.get(name, 0) + 1
            self._screens[name] = Screen(self.server, self.chat_of.id, f"helper:{name}:{n}", self.columns)
            if event.kind != "closed":
                self.server._notify_swax(self.chat_of.id, "helper", id=self._screens[name].id, name=name)
        (self._new_helpers.add if event.kind == "spawned" else self._new_helpers.discard)(name)     # its first task goes on in the same block
        screen = self._screens[name]
        try:
            if event.kind == "answer":                    # all of it: here is room
                self._show(screen, lambda e: ui.show_answer(e.data["text"] or "(no answer)"), event)
            else:
                self._show(screen, self._on_helper, event)
        except Exception as exc:                          # a drawing bug must never break an agent
            screen.write(f"(display error in {event.kind}: {exc})\n")
        screen.flush()
        if event.kind in ("idle", "closed", "spawned"):
            self.server._notify_swax(self.chat_of.id, "command", id=screen.id, done=True)
        if event.kind == "closed":
            self._screens.pop(name, None)

    def on_loan(self, event) -> None:
        """An answer to /borrow, or the end of a loan."""
        n = self._helper_turns["/borrow"] = self._helper_turns.get("/borrow", 0) + 1
        screen = Screen(self.server, self.chat_of.id, f"loan:{n}", self.columns)
        self.server._notify_swax(self.chat_of.id, "helper", id=screen.id, name="Swax Network")
        self._show(screen, self._on_network, event)
        self.server._notify_swax(self.chat_of.id, "command", id=screen.id, done=True)
        self.server.settings_changed(self.chat_of)

    async def finish(self) -> None:
        self.recorder.close()
        if self.opik_tracer is not None:
            tracer, self.opik_tracer = self.opik_tracer, None
            await asyncio.to_thread(tracer.stop)


_command: contextvars.ContextVar[str] = contextvars.ContextVar("swax_command")


def listed(root: str = "") -> list[dict[str, Any]]:
    """Every command, for the editor's list: what it does, how it is written, and whether it can go without more words.
    With the skills of the project at `root`, and the person's own."""
    others: dict[str, list[str]] = {}
    for alias, name in _app.ALIASES.items():
        if alias.startswith("/"):
            others.setdefault(name, []).append(alias)
    rows = []
    for name, (_, summary, when) in _app.COMMANDS.items():
        doc = COMMAND_DOCS.get(name, {})
        usage = str(doc.get("usage") or name)
        rest = usage.split("  |  ")[0].removeprefix(name)
        while "[" in rest and (shorter := re.sub(r"\[[^\[\]]*\]", "", rest)) != rest:      # what may be left out, from the inside out
            rest = shorter
        alone = any(str(o[0]).startswith(("(no args)", "(none)")) for o in doc.get("options", []))
        rows.append({"name": name, "about": summary.partition(": /")[0], "usage": usage, "when": when,
                     "needs": rest.strip().startswith("<") and not alone and name not in ("/find", "/net"), "aliases": others.get(name, []), "kind": "command",
                     "options": [list(o) for o in doc.get("options", [])]})
    for alias, (name, word) in _app.ARG_ALIASES.items():
        next(r for r in rows if r["name"] == name)["aliases"].append(alias)
    taken = {n for r in rows for n in (r["name"], *r["aliases"])}
    rows += [{"name": f"/{name}", "about": about, "usage": f"/{name} [what to do]", "when": "any", "needs": False, "aliases": [], "options": [], "kind": "skill"}
             for name, about in (skills.offered(root) if root else ()) if f"/{name}" not in taken]
    taken = {n for r in rows for n in (r["name"], *r["aliases"])}
    if root:
        from swarm import workflows as _wf
        for wf_name, wf in _wf.discover_custom_commands(root).items():
            cname = f"/{wf_name}"
            if cname not in taken:
                rows.append({"name": cname, "about": wf.description, "usage": f"{cname} {wf.argument_hint}".strip(),
                             "when": "any", "needs": False, "aliases": [], "options": [], "kind": "project"})
    return rows
