"""Several swax windows in one folder.

Each file is changed by one swax at a time (`hold`), no swax writes over what another one did without having seen it
(`Window.unseen`), and who changed what is written down (`Window.wrote`), so that /rewind takes back only its own.

Under ~/.swax/locks: `NN.lock`, one for many files, so that nothing is left in the project; and `changes.jsonl`, one line for
each change: when, which window, which process, which file. Never what was in it.
A command (bash) can't be held back. What it changed is found afterwards, see Freshness in context/engineering.py.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from swarm import paths as _paths

WAIT = 15.0                     # seconds for a file that another swax is writing: that takes milliseconds
LOCKS = 64
MOST_BYTES = 1_000_000          # of changes.jsonl; then only the last change of each window to each file is kept
KEEP_DAYS = 14

_in_process = [threading.RLock() for _ in range(LOCKS + 1)]
_let_go = [-9.0] * (LOCKS + 1)  # when this program last gave each of them back
_held = threading.local()       # the locks this thread has from the system, and how often


class Busy(ValueError):
    """Another swax is writing this file, and doesn't end."""


def _folder() -> Path | None:
    """None: a test without a home of its own, which must not write into the real one."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"):
        return None
    return _paths.swax_home() / "locks"


def key(path: str | Path) -> str:
    """One name for one file, however it was written."""
    return os.path.normcase(os.path.realpath(path))


def _system_lock(file: Any, on: bool) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB if on else fcntl.LOCK_UN)
        return True
    except (BlockingIOError, PermissionError):
        return False


@contextlib.contextmanager
def _lock(number: int, until: float, what: str) -> Iterator[None]:
    mine: dict[int, int] = _held.__dict__.setdefault("numbers", {})
    if not _in_process[number].acquire(timeout=max(0.0, until - time.monotonic())):
        raise Busy(f"{what} is being changed by another swax chat right now. Nothing was done; try again in a moment.")
    file = None
    try:
        folder = _folder()
        if not mine.get(number) and folder is not None:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                file = open(folder / f"{number:02}.lock", "a+b")
                if time.monotonic() - _let_go[number] < 0.05:       # had it just now: one that waits for it goes first, or it may wait for ever
                    time.sleep(0.006)
                while not _system_lock(file, True):
                    if time.monotonic() >= until:
                        raise Busy(f"{what} is being changed by another swax window right now. Nothing was done; try again in a moment.")
                    time.sleep(random.uniform(0.001, 0.004))
            except Busy:
                file.close()
                file = None
                raise
            except OSError:             # a home that can't be written, a disk without locks: as good as it gets
                if file is not None:
                    file.close()
                    file = None
        mine[number] = mine.get(number, 0) + 1
        try:
            yield
        finally:
            mine[number] -= 1
    finally:
        if file is not None:
            with contextlib.suppress(OSError):
                _system_lock(file, False)
            file.close()
            _let_go[number] = time.monotonic()
        _in_process[number].release()


@contextlib.contextmanager
def hold(*files: str | Path) -> Iterator[None]:
    """Nobody else among the swax windows of this computer changes these files meanwhile. Busy if that can't be had."""
    numbers = {int(hashlib.sha256(key(f).encode("utf-8", "surrogatepass")).hexdigest(), 16) % LOCKS: f for f in files}
    until = time.monotonic() + WAIT
    with contextlib.ExitStack() as all_of_them:
        for number in sorted(numbers):              # always in this order: two that each wait for the other's would never end
            all_of_them.enter_context(_lock(number, until, Path(numbers[number]).name))
        yield


# ------------------------------------------------------------- who changed what ---

@dataclass
class Change:
    at: int             # time.time_ns()
    window: str
    pid: int
    started: str
    path: str


class _Log:
    """changes.jsonl, of which only what is new is read."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.file: Path | None = None
        self.read_to = 0
        self.mark: tuple = ()
        self.changes: list[Change] = []

    def all(self) -> list[Change]:
        folder = _folder()
        if folder is None:
            return []
        file = folder / "changes.jsonl"
        with self.lock:
            try:
                with open(file, "rb") as f:
                    info = os.fstat(f.fileno())
                    mark = (file, info.st_ino)
                    if mark != self.mark or info.st_size < self.read_to:
                        self.mark, self.read_to, self.changes = mark, 0, []
                    f.seek(self.read_to)
                    new = f.read()
            except OSError:
                return []
            new = new[:new.rfind(b"\n") + 1]
            self.read_to += len(new)
            for line in new.splitlines():
                with contextlib.suppress(ValueError, TypeError, KeyError):
                    c = json.loads(line)
                    self.changes.append(Change(int(c["t"]), str(c["w"]), int(c["p"]), str(c["s"]), str(c["f"])))
            return list(self.changes)

    def add(self, window: str, files: list[str]) -> None:
        folder = _folder()
        if folder is None or not files:
            return
        me, at = {"w": window, "p": os.getpid(), "s": _started(os.getpid())}, time.time_ns()
        text = "\n".join(json.dumps({"t": at, **me, "f": f}) for f in files)
        try:
            with _lock(LOCKS, time.monotonic() + WAIT, "the list of changes"):
                _paths.add_private(folder / "changes.jsonl", text)
                if (folder / "changes.jsonl").stat().st_size > MOST_BYTES:
                    last = {(c.window, c.path): c for c in self.all() if c.at > at - KEEP_DAYS * 86_400 * 10**9}
                    kept = sorted(last.values(), key=lambda c: c.at)[-MOST_BYTES // 500:]
                    _paths.write_private(folder / "changes.jsonl", "".join(
                        json.dumps({"t": c.at, "w": c.window, "p": c.pid, "s": c.started, "f": c.path}) + "\n" for c in kept))
        except (OSError, Busy):             # the change itself is done, and must not fail because of this
            pass


_log = _Log()
_alive: dict[tuple[int, str], tuple[float, bool]] = {}
_here: weakref.WeakValueDictionary[str, Window] = weakref.WeakValueDictionary()        # the chats of this program
_own_start = ""


def _started(pid: int) -> str:
    global _own_start
    from swarm.bg_agents import pid_started
    if pid != os.getpid():
        return pid_started(pid)
    _own_start = _own_start or pid_started(pid)
    return _own_start


def _open(c: Change) -> bool:
    """Whether the window that did it is still there."""
    if c.pid == os.getpid():
        return c.window in _here and c.started == _started(c.pid)
    at, was = _alive.get((c.pid, c.started), (-99.0, False))
    if time.monotonic() - at > 2:
        from swarm.bg_agents import _pid_alive
        was = _pid_alive(c.pid) and bool(c.started) and _started(c.pid) == c.started      # an ended one is still known while its parent holds on to it
        _alive[c.pid, c.started] = time.monotonic(), was
    return was


@dataclass
class Window:
    """One chat, with its helpers. Two of them in one program (the editor) are two."""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    opened: int = field(default_factory=time.time_ns)

    def __post_init__(self) -> None:
        _here[self.id] = self

    def wrote(self, *files: str | Path) -> None:
        """Changed, made or deleted."""
        _log.add(self.id, [key(f) for f in files])

    def by_others(self, since: int = 0) -> dict[str, int]:
        """file or folder: when another window changed it last, if that was after `since`. Only of windows that were open together with
        this one: what an earlier chat did, which is closed now, is nobody's work in progress."""
        out: dict[str, int] = {}
        for c in _log.all():
            if c.at > since and c.window != self.id and (c.at > self.opened or _open(c)):
                out[c.path] = max(c.at, out.get(c.path, 0))
        return out

    def other_wrote(self, file: str | Path, since: int = 0) -> bool:
        return touches(key(file), self.by_others(since))


def touches(file: str, changed: dict[str, int]) -> bool:
    """Whether this file, a folder it is in, is among them. `file` as key() gives it."""
    return bool(changed) and (file in changed or any(str(p) in changed for p in Path(file).parents))


# ------------------------------------------------------- what the edit tools ask ---

class Editor(Protocol):
    """The chat whose tool is running: context/engineering.py."""

    def unseen(self, file: Path, *, whole: bool = False) -> str:
        """What somebody else did to it that this chat doesn't know, in words; "" for nothing. `whole`: all of it is to go, so
        also if this chat has never looked at what another window made there."""

    def saw(self, file: Path) -> None: ...
    def wrote(self, *files: Path) -> None: ...


class _Nobody:
    def unseen(self, file: Path, *, whole: bool = False) -> str:
        return ""

    def saw(self, file: Path) -> None:
        pass

    def wrote(self, *files: Path) -> None:
        pass


_editor: ContextVar[Editor] = ContextVar("swax_editor", default=_Nobody())


def editor() -> Editor:
    return _editor.get()


@contextlib.contextmanager
def edits_by(who: Editor) -> Iterator[None]:
    token = _editor.set(who)
    try:
        yield
    finally:
        _editor.reset(token)


window_now: ContextVar[Window | None] = ContextVar("swax_window", default=None)      # a helper works for the window that started it
