"""swax --headless: drive the Hub with JSON lines. Nothing but JSON is written to stdout.

    swax --headless [model] [--root DIR] [--events kind,kind] [--swarm]

stdin, one per line (a line that isn't JSON is a prompt to "main"):
    {"id": "1", "kind": "prompt", "text": "fix the test"}            to defaults to "main"
    {"id": "2", "to": "main", "kind": "steer", "text": "use pytest"}  also btw followup stop compact clear model close
    {"id": "3", "kind": "spawn", "name": "scout", "model": "ollama:qwen3:8b", "root": "E:/copy"}
         optional: "worktree": true (own git worktree), "coordinator": true (agent tools), "role": "..."
    {"id": "4", "kind": "sessions"}
    {"id": "5", "kind": "perm_decide", "req_id": "...", "action": "allow"}      answers a "perm_request" event; also allow_session deny ...
    {"id": "6", "kind": "shutdown"}                                   stop everything and exit

stdout, one per line:
    {"type": "event", "session": "main", "kind": "tool_start", "seq": 7, "time": ..., "data": {...}}
    {"type": "reply", "id": "1", "ok": true, "result": "the final answer"}
    {"type": "reply", "id": "2", "ok": false, "error": "SessionBusy: main is still working on a turn"}

A prompt's reply comes when its turn ends, with "outcome": done, stopped, step_limit or error. After an error "ok" is
false and "error" says what went wrong. At the end of stdin, swax waits for the
running turns, closes every session and exits. Logs and warnings go to stderr.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import sys
import threading
from collections import deque
from typing import Any, TextIO

from swarm import catalog
from swarm.bus import COMMANDS, _plain
from swarm.hub import OUTCOMES, Hub
from swarm.security.permissions import DECISIONS

HUB_OPS = {
    "spawn", "sessions", "shutdown", "subagent",
    "swarm_run", "merge_agent", "board_read", "board_add_task", "board_post_finding", "board_clear",
    "session_list", "session_save", "session_resume", "session_delete",
    "net_connect", "net_disconnect", "net_peers", "net_status", "net_decide",
    "net_discover", "net_greet", "net_friends", "net_block", "net_visibility", "net_inbox", "net_note", "net_council",
    "sandbox_info", "sandbox_set", "perm_info", "perm_mode", "perm_decide",
    "guardrails_info", "guardrails_set",
    "mcp_status", "mcp_add", "mcp_remove", "mcp_reconnect", "mcp_reload",
}

_ASKS_PEOPLE = {"net_council", "net_greet"}         # may take minutes; the next lines don't wait for it
_LONG = {"subagent", "swarm_run"}                   # the next lines wait, but for a decision it may need itself
_DECIDES = {"perm_decide", "net_decide"}

_NEED_TEXT = {"prompt", "steer", "followup", "btw", "model"}


def _message(line: str) -> dict:
    """A line that is JSON must be an object; every other line is a prompt, also `[ERROR] what is this?`."""
    try:
        msg = json.loads(line)
    except ValueError:
        if line.startswith("{"):
            raise
        return {"kind": "prompt", "text": line}
    if not isinstance(msg, dict) or not msg:
        raise ValueError('each line must be a JSON object with a "kind", or plain words')
    return msg


def _kind(line: str) -> str:
    try:
        return str(_message(line).get("kind", "prompt"))
    except ValueError:
        return ""


async def _model(name: Any) -> str:
    """The model's full name. Raises catalog.Unknown. The first time, the list of models may have to be fetched."""
    if str(name).startswith("test:"):               # what it shall answer, spaces too
        return str(name)
    return await asyncio.to_thread(catalog.parse_choice, str(name))


class Headless:
    def __init__(self, stdin: TextIO, stdout: TextIO, events: set[str] | None = None, *,
                 sandbox_mode: str = "auto", permission_mode: str = "default"):
        from pathlib import Path
        from swarm.security.permissions import PermissionPolicy, QueuePermissionPrompter
        from swarm.security.sandbox import Sandbox
        from swarm.sessions import SessionStore

        self.stdin, self.stdout, self.events = stdin, stdout, events
        self.hub = Hub()
        self.sandbox = Sandbox(mode=sandbox_mode, workspace_root=Path.cwd())  # type: ignore[arg-type]
        self.perm_prompter = QueuePermissionPrompter(self.hub)
        self.permissions = PermissionPolicy(
            mode=permission_mode, root=Path.cwd(), prompter=self.perm_prompter)  # type: ignore[arg-type]
        self.session_store = SessionStore()
        self._write_lock = threading.Lock()
        self._pending: set[concurrent.futures.Future] = set()
        self._waiting: set[asyncio.Task] = set()
        self._kept: deque[str | None] = deque()             # lines that came while something of _LONG ran
        self._ended: dict[str, tuple[str, str]] = {}        # session -> how its last turn ended, and the error

    # ------------------------------------------------------------------ out

    def write(self, obj: dict) -> None:
        line = json.dumps(_plain(obj), ensure_ascii=False)
        with self._write_lock:                      # events also come from bash's reader thread
            self.stdout.write(line + "\n")
            self.stdout.flush()

    def on_event(self, event) -> None:
        if event.kind == "turn_start":
            self._ended.pop(event.session, None)
        elif event.kind in OUTCOMES:
            exc = event.data.get("exc")
            self._ended[event.session] = (event.kind, f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc or ""))
        if self.events is None or event.kind in self.events:
            self.write({"type": "event", **event.to_dict()})

    def reply(self, rid: Any, result: Any = None, error: BaseException | str | None = None, **more: Any) -> None:
        if error is None:
            self.write({"type": "reply", "id": rid, "ok": True, "result": result, **more})
        else:
            text = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
            self.write({"type": "reply", "id": rid, "ok": False, "error": text, **more})

    def reply_when_done(self, rid: Any, future: concurrent.futures.Future, turn_of: str | None = None) -> None:
        """`turn_of`: the session whose turn this is. The harness tells about its errors in an event and ends the turn with None."""
        self._pending.add(future)

        def done(f):
            self._pending.discard(f)
            exc: BaseException | str | None = f.exception()
            kind, why = self._ended.get(turn_of, ("", "")) if turn_of is not None else ("", "")
            if exc is None and kind == "error":
                exc = why or "the turn ended with an error"
            self.reply(rid, None if exc else f.result(), exc, **({"outcome": kind} if kind else {}))
        future.add_done_callback(done)

    # ------------------------------------------------------------------- in

    def _read_lines(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        """stdin in a thread: Windows pipes can't be awaited on the Proactor loop."""
        try:
            for line in self.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, line)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def run(self, model: Any, root: str | None = None, swarm: bool = False) -> int:
        from pathlib import Path
        if root is not None:
            resolved = Path(root).resolve()
            self.sandbox.workspace_root = resolved
            self.sandbox.refresh()
            self.permissions.root = resolved
            self.permissions.load()
        self.hub.events.subscribe(self.on_event)
        await self.hub.spawn("main", model, root=root, coordinator=swarm,
                             sandbox=self.sandbox, permissions=self.permissions)
        loop, queue = asyncio.get_running_loop(), asyncio.Queue()
        threading.Thread(target=self._read_lines, args=(loop, queue), daemon=True, name="stdin").start()
        while (line := self._kept.popleft() if self._kept else await queue.get()) is not None:
            if line.strip() and await self.take(line.strip(), queue) == "shutdown":
                break
        else:
            if self._waiting:
                await asyncio.gather(*self._waiting, return_exceptions=True)
            if self._pending:                       # end of input: let running turns finish
                await asyncio.gather(*(asyncio.wrap_future(f) for f in list(self._pending)),
                                     return_exceptions=True)
        for task in self._waiting:
            task.cancel()
        await asyncio.gather(*self._waiting, return_exceptions=True)
        await self.hub.close()
        return 0

    async def take(self, line: str, queue: asyncio.Queue) -> str | None:
        """Handle a line, and read on while it may wait for a decision: the decision comes on the same stdin."""
        kind = _kind(line)
        if kind not in _ASKS_PEOPLE | _LONG:
            return await self.handle(line)
        task = asyncio.create_task(self.handle(line))
        if kind in _ASKS_PEOPLE:
            self._waiting.add(task)
            task.add_done_callback(self._waiting.discard)
            return None
        ended = False
        while not task.done():
            if ended:
                await asyncio.wait({task})
                break
            get = asyncio.create_task(queue.get())
            await asyncio.wait({task, get}, return_when=asyncio.FIRST_COMPLETED)
            if not get.done():
                get.cancel()
                continue
            nxt = get.result()
            if nxt is not None and _kind(nxt.strip()) in _DECIDES:
                await self.handle(nxt.strip())
            else:
                self._kept.append(nxt)
                ended = nxt is None
        return task.result()

    async def handle(self, line: str) -> str | None:
        try:
            msg = _message(line)
        except ValueError as exc:
            self.reply(None, error=f"bad input: {exc}")
            return None
        rid, kind = msg.get("id"), msg.get("kind", "prompt")
        try:
            if kind == "shutdown":
                for session in self.hub.sessions.values():
                    if session.busy:
                        session.harness.stop()
                self.reply(rid, True)
                return "shutdown"
            if kind == "sessions":
                self.reply(rid, [{"name": s.name, "model": s.harness.model_name, "busy": s.busy,
                                  "root": str(s.workspace.root), "active": s.harness.ce.todos.active_form(),
                                  "todos": s.harness.ce.todos.to_dicts()} for s in self.hub.sessions.values()])
                return None
            if kind == "spawn":
                if not str(msg.get("name") or "").strip():
                    raise ValueError("spawn needs a 'name'")
                if msg.get("root") is not None and not os.path.isdir(str(msg["root"])):
                    raise ValueError(f"root is not a folder: {msg['root']}")
                if msg.get("model"):
                    msg["model"] = await _model(msg["model"])
                main_sess = self.hub.sessions.get("main")
                child_gr = (
                    main_sess.harness.guardrails.clone_for_child(root=msg.get("root"))
                    if main_sess is not None and main_sess.harness.guardrails is not None
                    else None
                )
                session = await self.hub.spawn(msg["name"], msg.get("model", "super-vl"), root=msg.get("root"),
                                               budget=msg.get("budget"), worktree=bool(msg.get("worktree")),
                                               coordinator=bool(msg.get("coordinator")), role=msg.get("role", ""),
                                               agent=str(msg.get("agent") or ""),
                                               sandbox=self.sandbox, permissions=self.permissions,
                                               guardrails=child_gr)
                self.reply(rid, {"name": session.name, "model": session.harness.model_name,
                                 "root": str(session.workspace.root)})
                return None
            if kind == "subagent":
                from swarm.tools.subagent import run_subagent

                sess = self.hub.sessions.get(msg.get("to", "main"))
                if sess is None:
                    raise KeyError(f"no session named {msg.get('to', 'main')!r}")
                raw_mode = msg.get("mode", "explore")
                mode = raw_mode if raw_mode in ("explore", "verify", "plan") else "explore"
                if msg.get("model") and msg["model"] not in ("inherit", "fast"):
                    msg["model"] = await _model(msg["model"])
                max_turns = int(msg["max_turns"]) if msg.get("max_turns") is not None else None
                res = await run_subagent(
                    sess.harness, str(msg["text"]), mode=mode,
                    agent=msg.get("agent") or None,
                    resume=msg.get("resume") or None,
                    isolation=msg.get("isolation") or None,
                    model=msg.get("model"),
                    max_turns=max_turns,
                )
                self.reply(rid, {
                    "id": res.sub_id, "mode": res.mode, "agent": res.agent_name, "model": res.model_name,
                    "steps": res.steps, "seconds": round(res.seconds, 2),
                    "partial": res.partial, "report": res.report,
                    "worktree_branch": res.worktree_branch,
                })
                return None
            if kind == "swarm_run":
                tasks = msg.get("tasks") or []
                if msg.get("model"):
                    msg["model"] = await _model(msg["model"])
                results = await self.hub.run_swarm(
                    tasks,
                    parent=msg.get("to", "main"),
                    default_model=msg.get("model"),
                    worktree=bool(msg.get("worktree", False)),
                    auto_close=bool(msg.get("auto_close", True)),
                    timeout_seconds=int(msg.get("timeout_seconds", 600)),
                )
                self.reply(rid, results)
                return None
            if kind == "merge_agent":
                from swarm.hub import diff_worktree, merge_worktree
                sess = self.hub.sessions.get(msg.get("to", "main"))
                if sess is None:
                    raise KeyError(f"no session named {msg.get('to', 'main')!r}")
                name = str(msg["name"])
                if msg.get("dry_run"):
                    self.reply(rid, await asyncio.to_thread(diff_worktree, sess.workspace.root, name))
                else:
                    if name in self.hub.sessions and name != sess.name:
                        await self.hub.close(name)
                    self.reply(rid, await asyncio.to_thread(
                        merge_worktree, sess.workspace.root, name,
                        squash=bool(msg.get("squash", False)),
                        commit_message=str(msg.get("commit_message", "")),
                        cleanup=bool(msg.get("cleanup", True)),
                    ))
                return None
            if kind == "board_read":
                self.reply(rid, self.hub.board.snapshot(str(msg.get("topic", ""))))
                return None
            if kind == "board_add_task":
                t = self.hub.board.add_task(str(msg["title"]), str(msg.get("description", "")), created_by="user")
                self.reply(rid, t.to_dict())
                return None
            if kind == "board_post_finding":
                f = self.hub.board.post_finding(str(msg.get("topic", "general")), str(msg["content"]), author="user")
                self.reply(rid, f.to_dict())
                return None
            if kind == "board_clear":
                self.hub.board.clear()
                self.reply(rid, True)
                return None
            if kind == "sandbox_info":
                self.reply(rid, self.sandbox.describe())
                return None
            if kind == "sandbox_set":
                from swarm.machine import valid_image
                if not isinstance(msg.get("allow_network", False), bool):
                    raise ValueError("allow_network must be true or false")
                if "docker_image" in msg and not valid_image(str(msg["docker_image"])):
                    raise ValueError(f"{msg['docker_image']!r} is not the name of a container image")
                if "mode" in msg:                       # the one that can fail goes first: all of it or nothing
                    self.sandbox.set_mode(str(msg["mode"]))
                if "allow_network" in msg:
                    self.sandbox.allow_network = msg["allow_network"]
                if "docker_image" in msg:
                    self.sandbox.docker_image, self.sandbox.image_chosen = str(msg["docker_image"]), True
                self.reply(rid, self.sandbox.describe())
                return None
            if kind in ("session_list", "session_save", "session_resume", "session_delete"):
                sess = self.hub.sessions.get(msg.get("to", "main"))
                if sess is None:
                    raise KeyError(f"no session named {msg.get('to', 'main')!r}")
                if kind == "session_list":
                    recs = self.session_store.list(
                        root=sess.harness.workspace.root,
                        all_projects=bool(msg.get("all", False)),
                        limit=int(msg.get("limit", 30)),
                    )
                    self.reply(rid, [r.to_dict() for r in recs])
                elif kind == "session_save":
                    if self._pending:
                        await asyncio.gather(*(asyncio.wrap_future(f) for f in list(self._pending)),
                                             return_exceptions=True)
                    rec = self.session_store.save(
                        sess.harness,
                        session_id=msg.get("session_id"),
                        title=str(msg.get("title", "")),
                    )
                    self.reply(rid, rec.to_dict())
                elif kind == "session_resume":
                    if self._pending:
                        await asyncio.gather(*(asyncio.wrap_future(f) for f in list(self._pending)),
                                             return_exceptions=True)
                    rec = self.session_store.restore(
                        sess.harness,
                        query=str(msg.get("session_id") or msg.get("query") or "latest"),
                    )
                    self.reply(rid, rec.to_dict())
                elif kind == "session_delete":
                    rec = self.session_store.delete(
                        str(msg.get("session_id") or msg.get("query") or ""),
                        root=sess.harness.workspace.root,
                    )
                    self.reply(rid, rec.to_dict())
                return None
            if kind == "perm_info":
                self.reply(rid, self.permissions.describe())
                return None
            if kind == "perm_mode":
                self.permissions.set_mode(str(msg["mode"]))
                self.reply(rid, self.permissions.describe())
                return None
            if kind == "perm_decide":
                action = str(msg.get("action", "deny"))
                action = "allow_once" if action == "allow" else action
                if action not in DECISIONS:
                    raise ValueError(f"action must be one of: {', '.join(DECISIONS)}")
                ok = self.perm_prompter.decide(
                    str(msg["req_id"]), action,
                    rule=str(msg.get("rule", "")), reason=str(msg.get("reason", "")))
                self.reply(rid, ok)
                return None
            if kind == "guardrails_info":
                sess = self.hub.sessions.get(msg.get("to", "main"))
                if sess is None:
                    raise KeyError(f"no session named {msg.get('to', 'main')!r}")
                self.reply(rid, sess.harness.guardrails.describe() if sess.harness.guardrails else {"profile": "off"})
                return None
            if kind == "guardrails_set":
                sess = self.hub.sessions.get(msg.get("to", "main"))
                if sess is None:
                    raise KeyError(f"no session named {msg.get('to', 'main')!r}")
                gr = sess.harness.guardrails
                if gr is not None:
                    if "profile" in msg:
                        gr.set_profile(str(msg["profile"]))
                    if msg.get("clear_taint"):
                        gr.clear_taint()
                self.reply(rid, gr.describe() if gr else {"profile": "off"})
                return None
            if kind in ("mcp_status", "mcp_add", "mcp_remove", "mcp_reconnect", "mcp_reload"):
                sess = self.hub.sessions.get(msg.get("to", "main"))
                if sess is None:
                    raise KeyError(f"no session named {msg.get('to', 'main')!r}")
                mcp = sess.harness.toolbox.mcp
                if kind == "mcp_status":
                    self.reply(rid, mcp.describe())
                elif kind == "mcp_add":
                    from swarm.tools.mcp_client import MCPServerSpec, check_url
                    if msg.get("url"):
                        spec = MCPServerSpec(name=msg["name"], kind="http", target=msg["url"],
                                             url=check_url(str(msg["url"])), headers=msg.get("headers"))
                    else:
                        cmd = str(msg["command"])
                        args = list(msg.get("args") or [])
                        spec = MCPServerSpec(name=msg["name"], kind="stdio", target=" ".join([cmd, *args]),
                                             command=cmd, args=args, env=msg.get("env"), cwd=msg.get("cwd"))
                    self.reply(rid, await mcp.add_live(spec))
                elif kind == "mcp_remove":
                    self.reply(rid, await mcp.remove(str(msg["name"])))
                elif kind == "mcp_reconnect":
                    self.reply(rid, await mcp.reconnect(str(msg["name"])))
                elif kind == "mcp_reload":
                    self.reply(rid, await mcp.reload_config(msg.get("path")))
                return None
            if kind == "net_connect":
                from swarm.net.identity import Identity
                from swarm.net.node import QueueConfirmHandler, SwaxNode

                ident = Identity.load_or_create(msg["handle"], path=msg.get("identity_path"))
                node = SwaxNode(self.hub, ident, relay_url=msg.get("relay"),
                                tags=msg.get("tags") or [], role=msg.get("role", "dev"),
                                bio=msg.get("bio", ""), status=msg.get("status", "online"),
                                visibility=msg.get("visibility", "public"),
                                model_family=msg.get("model_family", ""),
                                confirm=QueueConfirmHandler(self.hub))
                self.reply(rid, await node.connect())
                return None
            if kind == "net_discover":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.discover(msg.get("tag", "")))
                return None
            if kind == "net_greet":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.greet(str(msg["to"]), str(msg.get("intro", ""))))
                return None
            if kind == "net_friends":
                from swarm.net.social import FriendStore
                store = self.hub.network.friends if self.hub.network is not None else FriendStore()
                self.reply(rid, store.describe())
                return None
            if kind == "net_block":
                from swarm.net.social import FriendStore
                store = self.hub.network.friends if self.hub.network is not None else FriendStore()
                if self.hub.network is not None:
                    await self.hub.network.block(str(msg["address"]))
                else:
                    store.block(str(msg["address"]))
                self.reply(rid, True)
                return None
            if kind == "net_visibility":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.set_status(visibility=str(msg["visibility"])))
                return None
            if kind == "net_inbox":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.fetch_inbox())
                return None
            if kind == "net_note":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.send_offline_note(str(msg["to"]), str(msg["text"])))
                return None
            if kind == "net_council":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.ask_council(
                    str(msg["question"]),
                    tags=msg.get("tags"),
                    count=int(msg.get("count", 3)),
                    diverse=bool(msg.get("diverse", True)),
                    verify=bool(msg.get("verify", True)),
                    friends_only=bool(msg.get("friends_only", False)),
                    quorum=int(msg.get("quorum", 2)),
                    save_skill=bool(msg.get("save_skill", False)),
                ))
                return None
            if kind == "net_disconnect":
                if self.hub.network is not None:
                    await self.hub.network.disconnect()
                self.reply(rid, True)
                return None
            if kind == "net_peers":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.list_peers(msg.get("tag", "")))
                return None
            if kind == "net_status":
                if self.hub.network is None or not self.hub.network.connected:
                    raise ConnectionError("not connected to Swax Network")
                self.reply(rid, await self.hub.network.set_status(
                    msg.get("status"), tags=msg.get("tags"), role=msg.get("role"), bio=msg.get("bio")))
                return None
            if kind == "net_decide":
                node = self.hub.network
                if node is None or not hasattr(node.confirm, "decide"):
                    raise ConnectionError("no queue confirmation handler active")
                ok = node.confirm.decide(str(msg["req_id"]), msg)
                self.reply(rid, ok)
                return None
            if kind not in COMMANDS:
                raise ValueError(f"unknown kind {kind!r}; one of {', '.join(sorted(COMMANDS | HUB_OPS))}")
            to, text = msg.get("to", "main"), msg.get("text", "")
            if not isinstance(text, str) or kind in _NEED_TEXT and not text.strip():
                raise ValueError(f"{kind} needs a 'text' with words in it")
            if kind == "model":
                text = await _model(text)
            future = self.hub.send(to, kind, text, sender=msg.get("sender", "user"))
            self.reply_when_done(rid, future, to if kind == "prompt" else None)
        except Exception as exc:
            self.reply(rid, error=exc)
        return None


def main(model: Any, root: str | None = None, events: set[str] | None = None, swarm: bool = False, *,
         sandbox_mode: str = "auto", permission_mode: str = "default") -> int:
    for stream in (sys.stdout, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    if root is not None and not os.path.isdir(root):
        print(f"swax --headless: --root is not a folder: {root}", file=sys.stderr)
        return 2
    try:
        from swarm.tools import processes
        return asyncio.run(processes.with_ctrl_c(Headless(
            sys.stdin, sys.stdout, events,
            sandbox_mode=sandbox_mode, permission_mode=permission_mode,
        ).run(model, root, swarm)))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:                        # e.g. a missing API key: say so on stderr
        print(f"swax --headless: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
