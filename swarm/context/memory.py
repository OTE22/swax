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

PROJECT_DOC_NAMES = ("SWAX.md", "AGENTS.md", "CLAUDE.md")
MAX_DOC_CHARS = 8_000
MAX_TOTAL_MEMORY_CHARS = 12_000


def memory_dir() -> Path:
    return _paths.swax_home() / "memory"


def global_memory_path() -> Path:
    return memory_dir() / "global.md"


def project_memory_path(root: str | Path) -> Path:
    return memory_dir() / f"{_paths.project_key(root)}.md"


def _read_trimmed(path: Path, max_chars: int = MAX_DOC_CHARS) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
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
    target = global_memory_path() if global_scope else project_memory_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    line = f"- [{stamp}] {clean}\n"
    if not target.is_file():
        header = "# Global Swax Memory\n\n" if global_scope else f"# Project Memory ({Path(root).resolve().name})\n\n"
        target.write_text(header + line, encoding="utf-8")
    else:
        with open(target, "a", encoding="utf-8") as f:
            f.write(line)
    return target


def list_memories(root: str | Path) -> dict[str, list[str]]:
    """Return bullet entries from global and project memory files."""
    def _bullets(p: Path) -> list[str]:
        if not p.is_file():
            return []
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        return [l[2:].strip() for l in lines if l.startswith("- ")]

    return {
        "global": _bullets(global_memory_path()),
        "project": _bullets(project_memory_path(root)),
    }


def forget_memory(root: str | Path, query: str, *, global_scope: bool = False) -> bool:
    """Remove a memory entry by 1-based index or substring match."""
    target = global_memory_path() if global_scope else project_memory_path(root)
    if not target.is_file():
        return False
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    bullets = [i for i, l in enumerate(lines) if l.startswith("- ")]
    q = (query or "").strip()
    remove_idx: int | None = None
    if re.fullmatch(r"[+-]?\d+", q):            # a position: never fall back to text search
        pos = int(q) - 1
        if 0 <= pos < len(bullets):
            remove_idx = bullets[pos]
    elif q:
        ql = q.lower()
        for i in bullets:
            text = re.sub(r"^- \[\d{4}-\d{2}-\d{2}\]\s*", "", lines[i])   # match the rule, not its date
            if ql in text.lower():
                remove_idx = i
                break
    if remove_idx is None:
        return False
    del lines[remove_idx]
    target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return True


def sections(root: str | Path) -> list[tuple[str, str]]:
    """Project instruction docs (SWAX.md/AGENTS.md/CLAUDE.md) and durable memories, as (title, text)."""
    r = Path(root).resolve()
    found = [(name, _read_trimmed(r / name)) for name in PROJECT_DOC_NAMES]
    found.append(("Global User Memory", _read_trimmed(global_memory_path(), 3_000)))
    found.append(("Project Memory", _read_trimmed(project_memory_path(r), 4_000)))
    return [(name, text) for name, text in found if text]


def load_memory_prompt(root: str | Path) -> str:
    """All of them together, for the system prompt."""
    found = sections(root)
    if not found:
        return ""
    combined = "## Project Instructions & Durable Memory\n" + "\n\n".join(f"### {name}\n{text}" for name, text in found)
    if len(combined) > MAX_TOTAL_MEMORY_CHARS:
        combined = combined[:MAX_TOTAL_MEMORY_CHARS] + "\n… [memory truncated]"
    return combined
