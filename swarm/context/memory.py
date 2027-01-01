"""Project Memory & Instruction Discovery (`SWAX.md`, `AGENTS.md`, `CLAUDE.md`, `~/.swax/memory/`).

Automatically loads:
  1. Project instruction files in `<root>`: `SWAX.md`, `AGENTS.md`, `CLAUDE.md` (if present).
  2. Global user memory: `~/.swax/memory/global.md`.
  3. Per-project durable memory: `~/.swax/memory/<project-key>.md`.

Users can add/list/remove durable rules anytime with `/remember [--global] <rule>` and `/memory`.
"""

from __future__ import annotations

import re

from datetime import datetime, timezone
from pathlib import Path

from swarm import paths as _paths
from swarm import shared_files

PROJECT_DOC_NAMES = ("SWAX.md", "AGENTS.md", "CLAUDE.md")
MAX_DOC_CHARS = 8_000
MAX_TOTAL_MEMORY_CHARS = 12_000
MAX_RULE_CHARS = 2_000
MAX_GLOBAL_CHARS, MAX_PROJECT_CHARS = 3_000, 4_000
_BULLET_RE = re.compile(r"[-*+] ")


def memory_dir() -> Path:
    return _paths.swax_home() / "memory"


def global_memory_path() -> Path:
    return memory_dir() / "global.md"


def project_memory_path(root: str | Path) -> Path:
    return memory_dir() / f"{_paths.project_key(root)}.md"


def _text(path: Path) -> str:
    """The file as it is: letters of another encoding survive a change, and a mark of Notepad in front is no letter."""
    return path.read_bytes().decode("utf-8-sig", errors="surrogateescape")


def _newest(path: Path, max_chars: int) -> str:
    """The rules, and when there are too many the newest: those stand at the end."""
    text = _read_trimmed(path, 10_000_000)
    if len(text) <= max_chars:
        return text
    return "… [older rules truncated]\n" + text[-max_chars:].partition("\n")[2]


def too_long(root: str | Path) -> list[str]:
    """Which memories are longer than what the model gets to see."""
    return [scope for scope, path, most in (("project", project_memory_path(root), MAX_PROJECT_CHARS), ("global", global_memory_path(), MAX_GLOBAL_CHARS))
            if len(_read_trimmed(path, 10_000_000)) > most]


def _read_trimmed(path: Path, max_chars: int = MAX_DOC_CHARS) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return ""
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n… [truncated at {max_chars} chars]"
    return text


def remember(root: str | Path, rule: str, *, global_scope: bool = False) -> Path:
    """Append a durable memory/rule to the project or global memory file."""
    clean = " ".join((rule or "").strip().splitlines()).strip()
    if not clean:
        raise ValueError("Memory rule cannot be empty.")
    if len(clean) > MAX_RULE_CHARS:
        raise ValueError(f"A rule can have {MAX_RULE_CHARS:,} characters at most, this one has {len(clean):,}. Put long instructions in SWAX.md.")
    target = global_memory_path() if global_scope else project_memory_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    line = f"- [{stamp}] {clean}\n"
    with shared_files.hold(target):
        if not target.is_file():
            header = "# Global Swax Memory\n\n" if global_scope else f"# Project Memory ({Path(root).resolve().name})\n\n"
            target.write_text(header + line, encoding="utf-8")
        else:
            glue = "" if target.read_bytes()[-1:] in (b"", b"\n") else "\n"           # the last line was written by hand
            with open(target, "a", encoding="utf-8") as f:
                f.write(glue + line)
    return target


def list_memories(root: str | Path) -> dict[str, list[str]]:
    """Return bullet entries from global and project memory files."""
    def _bullets(p: Path) -> list[str]:
        if not p.is_file():
            return []
        try:
            lines = p.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            return []
        return [l[2:].strip() for l in lines if _BULLET_RE.match(l)]

    return {
        "global": _bullets(global_memory_path()),
        "project": _bullets(project_memory_path(root)),
    }


def forget_memory(root: str | Path, query: str, *, global_scope: bool = False) -> bool:
    """Remove a memory entry by 1-based index or substring match."""
    target = global_memory_path() if global_scope else project_memory_path(root)
    with shared_files.hold(target):
        return _forget(target, query)


def _forget(target: Path, query: str) -> bool:
    if not target.is_file():
        return False
    lines = _text(target).splitlines(keepends=True)
    bullets = [i for i, l in enumerate(lines) if _BULLET_RE.match(l)]
    q = (query or "").strip()
    remove_idx: int | None = None
    if re.fullmatch(r"[+-]?\d+", q):            # a position: never fall back to text search
        pos = int(q) - 1
        if 0 <= pos < len(bullets):
            remove_idx = bullets[pos]
    elif q:
        ql = q.lower()
        for i in bullets:
            text = re.sub(r"^[-*+] \[\d{4}-\d{2}-\d{2}\]\s*", "", lines[i])   # match the rule, not its date
            if ql in text.lower():
                remove_idx = i
                break
    if remove_idx is None:
        return False
    del lines[remove_idx]
    _paths.write_private(target.resolve(), ("".join(lines).rstrip() + "\n").encode("utf-8", errors="surrogateescape"))
    return True


def sections(root: str | Path) -> list[tuple[str, str]]:
    """Project instruction docs (SWAX.md/AGENTS.md/CLAUDE.md) and durable memories, as (title, text)."""
    r = Path(root).resolve()
    found = [(name, _read_trimmed(r / name)) for name in PROJECT_DOC_NAMES]
    found.append(("Global User Memory", _newest(global_memory_path(), MAX_GLOBAL_CHARS)))
    found.append(("Project Memory", _newest(project_memory_path(r), MAX_PROJECT_CHARS)))
    return [(name, text) for name, text in found if text]


def load_memory_prompt(root: str | Path) -> str:
    """All of them together, for the system prompt."""
    found = sections(root)
    if not found:
        return ""
    # What the user told swax to remember always gets in. The instruction files share the rest: a short one is whole, long ones are cut alike.
    room = MAX_TOTAL_MEMORY_CHARS - sum(len(t) for n, t in found if n not in PROJECT_DOC_NAMES) - 400
    docs = sorted((len(t), n) for n, t in found if n in PROJECT_DOC_NAMES)
    most = {}
    for left, (size, name) in zip(range(len(docs), 0, -1), docs):
        most[name] = min(size, room // left)
        room -= most[name]
    found = [(n, t if len(t) <= most.get(n, len(t)) else t[:most[n]] + "\n… [truncated]") for n, t in found]
    combined = "## Project Instructions & Durable Memory\n" + "\n\n".join(f"### {name}\n{text}" for name, text in found)
    if len(combined) > MAX_TOTAL_MEMORY_CHARS:
        combined = combined[:MAX_TOTAL_MEMORY_CHARS] + "\n… [memory truncated]"
    return combined
