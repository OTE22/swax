"""Read-only view of the project, for an answer to a friend's question. Only used when the owner allows it for that question.

The question comes from somebody else, so this is narrower than the agent's own tools: it lists, searches and reads,
only files git would share (not ignored ones, not .git), never key or credential files, nothing outside the folder.
Keys that are written inside ordinary files are blanked before the model sees them.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from pydantic_ai.toolsets import FunctionToolset

from swarm.net.identity import sanitize_outbound
from swarm.security.permissions import _SENSITIVE_FILE_RE

MAX_FILES = 20_000
MAX_BYTES = 1_000_000           # larger files are data, not code
MAX_READ = 24_000               # characters in one answer of a tool
SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".agent", ".swax", ".ssh", ".aws"}
PRIVATE_NAMES = (".env", ".npmrc", ".pypirc", ".netrc", ".git-credentials", "auth.json", "id_")
PRIVATE_WORDS = ("secret", "credential", "token", "password")       # in data files; tokenizer.py is just code
DATA_ENDINGS = {"", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".txt", ".env", ".csv", ".properties", ".xml"}


class ProjectView:
    def __init__(self, root: str | Path, max_bytes: int = MAX_BYTES):
        self.root, self.max_bytes = Path(root).resolve(), max_bytes
        home = Path.home().resolve()
        if self.root == home or self.root in home.parents:
            raise ValueError(f"{self.root} is not a project folder, so it can't be opened for a friend's question.")
        self.read: list[str] = []               # what the model really read, to show the owner
        self._files: list[str] | None = None

    def _allowed(self, name: str) -> bool:
        parts = Path(name).parts
        low = parts[-1].lower() if parts else ""
        if not parts or any(p in SKIP_DIRS for p in parts[:-1]) or _SENSITIVE_FILE_RE.search(name) or low.startswith(PRIVATE_NAMES):
            return False
        if Path(low).suffix in DATA_ENDINGS and any(w in low for w in PRIVATE_WORDS):
            return False
        path = self.root / name
        try:                                    # a link may lead out of the project, or to a file that is hidden here
            real = path.resolve(strict=True)
            if not real.is_relative_to(self.root) or not real.is_file() or real.stat().st_size > self.max_bytes:
                return False
            inside = real.relative_to(self.root).as_posix()
            return inside == Path(name).as_posix() or (not path.is_symlink() and inside.lower() == name.lower())
        except OSError:
            return False

    def files(self) -> list[str]:
        if self._files is None:
            try:
                out = subprocess.run(["git", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached",
                                      "--others", "--exclude-standard"], cwd=self.root, capture_output=True, timeout=20,
                                     stdin=subprocess.DEVNULL)
                names = out.stdout.decode("utf-8", "replace").split("\0") if out.returncode == 0 else None
            except (OSError, subprocess.SubprocessError):
                names = None
            if names is None:                   # not a git project
                names = []
                for folder, dirs, found in os.walk(self.root):
                    dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
                    names += [(Path(folder) / f).relative_to(self.root).as_posix() for f in found]
                    if len(names) > MAX_FILES:
                        break
            self._files = sorted(n for n in dict.fromkeys(names[:MAX_FILES]) if n and self._allowed(n))
        return self._files

    def _text(self, name: str) -> str | None:
        data = (self.root / name).read_bytes()
        return None if b"\0" in data[:4096] else sanitize_outbound(data.decode("utf-8", "replace"))[0]

    # ------------------------------------------------------------- the tools

    def list_project(self, contains: str = "") -> str:
        """List the project's files. `contains` keeps only paths with that text in them."""
        hits = [f for f in self.files() if contains.lower() in f.lower()]
        return "\n".join(hits[:400]) + (f"\n… {len(hits) - 400} more, use `contains`" if len(hits) > 400 else "") or "No files match."

    def search_project(self, text: str) -> str:
        """Find lines that contain `text` (plain text, any case) in the project's files."""
        if not text.strip():
            return "Give some text to look for."
        hits: list[str] = []
        for name in self.files():
            try:
                body = self._text(name) if self._allowed(name) else None
            except OSError:
                continue
            for number, line in enumerate((body or "").splitlines(), 1):
                if text.lower() in line.lower():
                    hits.append(f"{name}:{number}: {line.strip()[:200]}")
                    if name not in self.read:
                        self.read.append(name)
                    if len(hits) == 60:
                        return "\n".join(hits) + "\n… more. Search for something more exact."
        return "\n".join(hits) or "Nothing found."

    def read_project_file(self, path: str, first_line: int = 1) -> str:
        """Read one file of the project, from `first_line` on."""
        name = path.strip().replace("\\", "/").removeprefix("./")
        if name not in self.files() or not self._allowed(name):
            return f"{path} is not available. list_project shows what is."
        body = self._text(name)
        if body is None:
            return f"{path} is not a text file."
        if name not in self.read:
            self.read.append(name)
        out, size, start = [], 0, max(1, first_line)
        lines = body.splitlines()
        for number, line in enumerate(lines[start - 1:], start):
            row = f"{number}: {line[:1000]}"
            size += len(row) + 1
            if size > MAX_READ:
                out.append(f"… goes on. Use first_line={number}")
                break
            out.append(row)
        return "\n".join(out) or f"The file has {len(lines)} lines."

    def toolset(self) -> FunctionToolset:
        return FunctionToolset([self.list_project, self.search_project, self.read_project_file], id="project_view")


TOOL_NAMES = ["list_project", "search_project", "read_project_file"]
