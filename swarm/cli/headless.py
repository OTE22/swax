"""swax --headless: drive the Hub with JSON lines. Nothing but JSON is written to stdout.

    swax --headless [model] [--root DIR] [--events kind,kind] [--swarm]

stdin, one per line (a line that isn't JSON is a prompt to "main"):
    {"id": "1", "kind": "prompt", "text": "fix the test"}            to defaults to "main"
    {"id": "2", "to": "main", "kind": "steer", "text": "use pytest"}  also btw followup stop compact clear model close
    {"id": "3", "kind": "spawn", "name": "scout", "model": "ollama:qwen3:8b", "root": "E:/copy"}
         optional: "worktree": true (own git worktree), "coordinator": true (agent tools), "role": "..."
    {"id": "4", "kind": "sessions"}
    {"id": "5", "kind": "shutdown"}                                   stop everything and exit

stdout, one per line:
    {"type": "event", "session": "main", "kind": "tool_start", "seq": 7, "time": ..., "data": {...}}
    {"type": "reply", "id": "1", "ok": true, "result": "the final answer"}
    {"type": "reply", "id": "2", "ok": false, "error": "SessionBusy: main is still working on a turn"}

A prompt's reply comes when its turn ends. At the end of stdin, swax waits for the
running turns, closes every session and exits. Logs and warnings go to stderr.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sys
import threading
from typing import Any, TextIO

from swarm.bus import COMMANDS, _plain
from swarm.hub import Hub

HUB_OPS = {"spawn", "sessions", "shutdown"}


class Headless:
    def __init__(self, stdin: TextIO, stdout: TextIO, events: set[str] | None = None):
        self.stdin, self.stdout, self.events = stdin, stdout, events
        self.hub = Hub()
        self._write_lock = threading.Lock()
        self._pending: set[concurrent.futures.Future] = set()

    # ------------------------------------------------------------------ out

    def write(self, obj: dict) -> None:
        line = json.dumps(_plain(obj), ensure_ascii=False)
        with self._write_lock:                      # events also come from bash's reader thread
            self.stdout.write(line + "\n")
            self.stdout.flush()

    def on_event(self, event) -> None:
        if self.events is None or event.kind in self.events:
            self.write({"type": "event", **event.to_dict()})

    def reply(self, rid: Any, result: Any = None, error: BaseException | str | None = None) -> None:
        if error is None:
            self.write({"type": "reply", "id": rid, "ok": True, "result": result})
        else:
            text = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
            self.write({"type": "reply", "id": rid, "ok": False, "error": text})

    def reply_when_done(self, rid: Any, future: concurrent.futures.Future) -> None:
        self._pending.add(future)

        def done(f):
            self._pending.discard(f)
            exc = f.exception()
            self.reply(rid, None if exc else f.result(), exc)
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
        self.hub.events.subscribe(self.on_event)
        await self.hub.spawn("main", model, root=root, coordinator=swarm)
        loop, queue = asyncio.get_running_loop(), asyncio.Queue()
        threading.Thread(target=self._read_lines, args=(loop, queue), daemon=True, name="stdin").start()
        while (line := await queue.get()) is not None:
            if line.strip() and await self.handle(line.strip()) == "shutdown":
                break
        else:
            if self._pending:                       # end of input: let running turns finish
                await asyncio.gather(*(asyncio.wrap_future(f) for f in list(self._pending)),
                                     return_exceptions=True)
        await self.hub.close()
        return 0

    async def handle(self, line: str) -> str | None:
        try:
            msg = json.loads(line) if line.startswith("{") else {"kind": "prompt", "text": line}
            if not isinstance(msg, dict):
                raise ValueError("each line must be a JSON object")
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
                session = await self.hub.spawn(msg["name"], msg.get("model", "super-vl"), root=msg.get("root"),
                                               budget=msg.get("budget"), worktree=bool(msg.get("worktree")),
                                               coordinator=bool(msg.get("coordinator")), role=msg.get("role", ""))
                self.reply(rid, {"name": session.name, "model": session.harness.model_name,
                                 "root": str(session.workspace.root)})
                return None
            if kind not in COMMANDS:
                raise ValueError(f"unknown kind {kind!r}; one of {', '.join(sorted(COMMANDS | HUB_OPS))}")
            future = self.hub.send(msg.get("to", "main"), kind, msg.get("text", ""), sender=msg.get("sender", "user"))
            self.reply_when_done(rid, future)
        except Exception as exc:
            self.reply(rid, error=exc)
        return None


def main(model: Any, root: str | None = None, events: set[str] | None = None, swarm: bool = False) -> int:
    for stream in (sys.stdout, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        return asyncio.run(Headless(sys.stdin, sys.stdout, events).run(model, root, swarm))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:                        # e.g. a missing API key: say so on stderr
        print(f"swax --headless: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
