"""The two buses that connect sessions to the outside world and to each other.

    EventBus     out: what happened. Sessions publish, anyone subscribes (CLI, a JSON log, another agent).
    MessageBus   in:  what to do. Anyone sends a Command to a session by name and gets a Future back.

Both are safe to use from any thread. Sessions run on one asyncio loop (the Hub's).

Event kinds a session publishes (data in brackets):
    turn_start [prompt]  thinking [step]  thinking_delta [step, delta]  text_delta [step, delta]  step [step, text, calls]  answer [text]
    tool_start [tool, args, id]  tool_output [line]  tool_result [tool, args, result]  skipped
    usage [tokens, budget]  offloaded  trimmed  compacting [on]  compacted  delivered [kind, text]  outside_changes [text]
    done [usage, seconds, steps, model, tokens, budget]  stopped  step_limit [max_steps, why]  error [exc]
    rejected [kind, reason]  idle  closed

Command kinds: prompt steer btw followup stop compact clear model close
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import itertools
import json
import math
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

COMMANDS = {"prompt", "steer", "btw", "followup", "stop", "compact", "context", "clear", "model", "close"}


@dataclass(frozen=True)
class Event:
    session: str
    kind: str
    data: dict = field(default_factory=dict)
    seq: int = 0
    time: float = 0.0

    def to_dict(self) -> dict:
        return {"session": self.session, "kind": self.kind, "seq": self.seq, "time": self.time,
                "data": _plain(self.data)}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


@dataclass(frozen=True)
class Command:
    to: str
    kind: str
    text: str = ""
    sender: str = "user"
    data: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in COMMANDS:
            raise ValueError(f"unknown command {self.kind!r}; one of {', '.join(sorted(COMMANDS))}")
        object.__setattr__(self, "text", whole_text(self.text))


def whole_text(text: str) -> str:
    """Text that can be encoded: half of an emoji (a lone surrogate, from a cut string or a file name on Linux) becomes \ufffd."""
    if text.isascii():
        return text
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def whole(value: Any) -> Any:
    """The same for every text in lists and dicts."""
    if isinstance(value, str):
        return whole_text(value)
    if isinstance(value, dict):
        return {whole(k): whole(v) for k, v in value.items()}
    return [whole(v) for v in value] if isinstance(value, list) else value


def _plain(value: Any) -> Any:
    """Event data as JSON-safe values: dataclasses (usage) become dicts, exceptions become text."""
    if isinstance(value, dict):
        return {whole_text(str(k)): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, BaseException):
        return whole_text(f"{type(value).__name__}: {value}")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _plain({f.name: getattr(value, f.name) for f in dataclasses.fields(value)})
    if isinstance(value, str):
        return whole_text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None                     # NaN and Infinity are no JSON: a browser can't read a line with them
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return whole_text(str(value))


# ------------------------------------------------------------------ events ---

@dataclass(eq=False)
class _Subscriber:
    fn: Callable[[Event], None]
    session: str | None
    kinds: frozenset[str] | None

    def wants(self, event: Event) -> bool:
        return ((self.session is None or event.session == self.session)
                and (self.kinds is None or event.kind in self.kinds))


class EventBus:
    """Fan-out of events. A subscriber that raises never breaks the session or other subscribers."""

    def __init__(self):
        self._subs: list[_Subscriber] = []
        self._lock = threading.Lock()
        self._seq = itertools.count(1)

    def subscribe(self, fn: Callable[[Event], None], *, session: str | None = None,
                  kinds: Iterable[str] | None = None) -> Callable[[], None]:
        """Call fn(event) for every matching event, on the thread that published it. Returns unsubscribe."""
        sub = _Subscriber(fn, session, frozenset(kinds) if kinds is not None else None)
        with self._lock:
            self._subs.append(sub)

        def unsubscribe():
            with self._lock:
                if sub in self._subs:
                    self._subs.remove(sub)
        return unsubscribe

    def publish(self, session: str, kind: str, data: dict | None = None) -> Event:
        with self._lock:
            event = Event(session, kind, data or {}, next(self._seq), time.time())
            subs = list(self._subs)
        for sub in subs:
            if sub.wants(event):
                try:
                    sub.fn(event)
                except Exception:
                    pass
        return event

    async def stream(self, *, session: str | None = None, kinds: Iterable[str] | None = None,
                     until: Callable[[Event], bool] | None = None) -> AsyncIterator[Event]:
        """Async iteration over events, for consumers on the Hub's loop. Stops after `until` is true."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Event] = asyncio.Queue()

        def push(event):
            if _running_loop() is loop:
                queue.put_nowait(event)
            else:
                loop.call_soon_threadsafe(queue.put_nowait, event)

        unsubscribe = self.subscribe(push, session=session, kinds=kinds)
        try:
            while True:
                event = await queue.get()
                yield event
                if until and until(event):
                    return
        finally:
            unsubscribe()


def _running_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


# ---------------------------------------------------------------- messages ---

class MessageBus:
    """One mailbox per session. send() works from any thread and returns a concurrent Future."""

    def __init__(self):
        self._boxes: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = {}
        self._lock = threading.Lock()

    def open(self, name: str) -> asyncio.Queue:
        """Create a mailbox on the running loop. The session reads (Command, Future) pairs from it."""
        queue: asyncio.Queue = asyncio.Queue()
        with self._lock:
            if name in self._boxes:
                raise ValueError(f"a session named {name!r} already exists")
            self._boxes[name] = (asyncio.get_running_loop(), queue)
        return queue

    def close(self, name: str) -> None:
        with self._lock:
            self._boxes.pop(name, None)

    def names(self) -> list[str]:
        with self._lock:
            return list(self._boxes)

    def send(self, command: Command) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            box = self._boxes.get(command.to)
        if box is None:
            future.set_exception(KeyError(f"no session named {command.to!r}"))
            return future
        loop, queue = box
        if _running_loop() is loop:
            queue.put_nowait((command, future))
        else:
            loop.call_soon_threadsafe(queue.put_nowait, (command, future))
        return future
