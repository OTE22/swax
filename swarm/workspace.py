"""Workspace: where one session works, so several sessions can run side by side.

    ws = Workspace(root="E:/proj", name="coder")
    with workspace.use(ws):           # set by the Harness around every turn
        local.bash("dir")             # runs in E:/proj, output goes to ws.output_hook

What lives here, instead of in module globals:
    root          the folder tools resolve relative paths against and bash runs in
    scratch_dir   offloaded tool outputs and plan.md, one folder per session
    output_hook   receives each line of a running shell command (the Hub turns it into an event)
    proc          the shell command running now, so /stop can kill only this session's command

The current workspace is a ContextVar. Pydantic AI copies the context into the
worker thread of every sync tool, so tools see their own session's workspace
without taking it as an argument. Outside any session, a default workspace
follows the process working directory (the single-agent CLI and the tests).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

_NAME = re.compile(r"[^a-z0-9_]+")
_STAMP = time.strftime("%Y%m%d-%H%M%S")            # one per process: sessions add their name


class Workspace:
    def __init__(self, root: str | Path | None = None, name: str = "main",
                 output_hook: Callable[[str], None] | None = None, sandbox: Any = None):
        self._root = Path(root).resolve() if root is not None else None   # None: the process cwd
        self.name = _NAME.sub("_", name.lower()).strip("_") or "main"
        self.output_hook = output_hook
        self.sandbox: Any = sandbox        # optional swarm.security.sandbox.Sandbox
        self.proc: Any = None              # the foreground shell command running now
        self.bg_tasks: dict[str, Any] = {} # task_id -> BackgroundTask owned by this session
        self.bg_counter = 0
        self.warned: set[str] = set()      # commands that were refused once, with the reason
        self.killed = False
        self.counter = 0                   # numbered files in the scratch folder
        self._scratch: Path | None = None

    def __repr__(self) -> str:
        return f"Workspace({self.name!r}, root={str(self.root)!r})"

    @property
    def root(self) -> Path:
        return self._root if self._root is not None else Path.cwd()

    @property
    def scratch_root(self) -> Path:
        return self.root / ".agent" / "scratch"

    @property
    def scratch_dir(self) -> Path:
        if self._scratch is None:
            folder = _STAMP if self.name == "main" else f"{_STAMP}-{self.name}"
            self._scratch = self.scratch_root / folder
        return self._scratch

    @property
    def plan_file(self) -> Path:
        return self.scratch_dir / "plan.md"

    def path(self, path: str | Path) -> Path:
        """A path the model gave, resolved against this workspace's root (normalizes container `/workspace/...` and MSYS2 `/e/...` on Windows)."""
        if isinstance(path, str):
            s = path.strip()
            norm_s = s.replace("\\", "/")
            # 0. Container mount path (`/workspace/...`) printed by tracebacks/tools inside Docker/gVisor/microVM sandboxes
            if norm_s == "/workspace" or norm_s.startswith("/workspace/"):
                in_container = bool(self.sandbox is not None and getattr(self.sandbox, "in_container", False))
                if in_container or not Path("/workspace").exists():
                    rel = norm_s[len("/workspace"):].lstrip("/")
                    return self.root / rel if rel else self.root
            if os.name == "nt":
                # 1. MSYS2 / Git Bash POSIX drive path: `/e/foo/bar` -> `E:/foo/bar`
                m = re.match(r"^/([a-zA-Z])/(.*)$", s)
                if m:
                    path = f"{m.group(1).upper()}:/{m.group(2)}"
                else:
                    # 2. Dropped leading slash/colon matching workspace root: `e/YT-AVB/...` -> `E:/YT-AVB/...`
                    root_parts = self.root.resolve().parts
                    if len(root_parts) >= 2:
                        drv = root_parts[0].rstrip("\\/:").lower()
                        top = root_parts[1].lower()
                        if norm_s.lower().startswith(f"{drv}/{top}/") or norm_s.lower() == f"{drv}/{top}":
                            path = f"{drv.upper()}:/{norm_s[len(drv) + 1:]}"
        p = Path(path)
        return p if p.is_absolute() else self.root / p

    def rel(self, path: str | Path) -> str:
        """A path relative to the root, with forward slashes (absolute if it is outside)."""
        try:
            return Path(path).resolve().relative_to(self.root.resolve()).as_posix()
        except (ValueError, OSError):
            return Path(path).as_posix()


_default = Workspace()
_current: ContextVar[Workspace | None] = ContextVar("swarm_workspace", default=None)


def current() -> Workspace:
    return _current.get() or _default


@contextmanager
def use(ws: Workspace) -> Iterator[Workspace]:
    token = _current.set(ws)
    try:
        yield ws
    finally:
        _current.reset(token)
