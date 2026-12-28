"""Inline `@file` / `@folder` reference expansion and `ultrathink` turn-level reasoning trigger.

Complements `swarm/context/vision.py` (which attaches `@image.png` as binary vision parts):
  - `@path/to/file.py`  -> inlines a workspace text file inside `<referenced_file path="...">`
  - `@path/to/dir/`     -> inlines a compact workspace directory listing inside `<referenced_dir path="...">`
  - `ultrathink`        -> boosts reasoning effort for that single turn to the model's highest level

Security & hygiene:
  - Never resolves outside `root`, never inlines secret files (`.env`, `.pem`, `id_rsa`, etc.),
    skips binary files and image extensions (left for `vision.py`), and respects `allowed(path)`
    for non-human/peer prompts.
  - Non-existent `@mentions` (such as `@api-worker` or `@raven#a4f9`) are left untouched.
"""

from __future__ import annotations

import html as _html
import re
from collections.abc import Callable
from pathlib import Path

from swarm.context.vision import IMAGE_MEDIA_TYPES
from swarm.security import commands as _commands

MAX_REF_FILE_CHARS = 12_000
MAX_TOTAL_REF_CHARS = 36_000
MAX_DIR_ENTRIES = 60
SKIP_DIR_NAMES = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache"})

_AT_REF_RE = re.compile(
    r'(?<![\w.])@(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s,;)\]}<>]+))'
)
_ULTRATHINK_RE = re.compile(r"\bultrathink\b", re.IGNORECASE)


def detect_ultrathink(prompt: str) -> bool:
    """True when the prompt invokes single-turn maximum reasoning (`ultrathink`)."""
    return bool(prompt and _ULTRATHINK_RE.search(prompt))


def expand_at_references(
    prompt: str,
    root: str | Path | None = None,
    *,
    allowed: Callable[[str], bool] | None = None,
) -> tuple[str, list[str]]:
    """Expand valid workspace `@file` and `@dir` references in `prompt`.

    Returns `(expanded_prompt, attached_relative_paths)`. If no valid workspace files/dirs
    matched, returns `(prompt, [])` unchanged.
    """
    if not prompt or "@" not in prompt:
        return prompt, []

    base = Path(root).resolve() if root is not None else Path.cwd().resolve()
    blocks: list[str] = []
    attached: list[str] = []
    seen: set[Path] = set()
    budget_left = MAX_TOTAL_REF_CHARS

    for m in _AT_REF_RE.finditer(prompt):
        raw_ref = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if not raw_ref or "#" in raw_ref:
            continue
        # Strip trailing punctuation often attached in prose (e.g. "see @app.py.")
        cleaned = raw_ref.rstrip(".,:!?")
        if not cleaned or cleaned.startswith("//") or cleaned.startswith("\\\\"):
            continue
        if _commands.is_secret(cleaned):
            continue
        if allowed is not None and not allowed(cleaned):
            continue

        cand = Path(cleaned)
        try:
            resolved = cand.resolve() if cand.is_absolute() else (base / cand).resolve()
            rel = resolved.relative_to(base).as_posix()
        except (OSError, ValueError):
            continue

        # Re-check secret & allowlist AFTER symlink/path resolution (prevents symlink -> .env disclosure)
        if _commands.is_secret(rel) or _commands.is_secret(resolved.name):
            continue
        if allowed is not None and not allowed(rel):
            continue

        if resolved in seen or not resolved.exists():
            continue

        safe_rel = _html.escape(rel, quote=True)
        if resolved.is_file():
            if resolved.suffix.lower() in IMAGE_MEDIA_TYPES:
                continue  # handled as multimodal image by vision.py
            if budget_left <= 0:
                continue
            try:
                raw_bytes = resolved.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw_bytes[:1024]:
                continue  # skip binary files
            text = raw_bytes.decode("utf-8", errors="replace")
            cap = min(MAX_REF_FILE_CHARS, budget_left)
            if len(text) > cap:
                text = text[:cap] + f"\n… [truncated at {cap:,} chars]"
            blocks.append(f'<referenced_file path="{safe_rel}">\n{text}\n</referenced_file>')
            budget_left -= len(text)
            seen.add(resolved)
            attached.append(rel)
        elif resolved.is_dir():
            if budget_left <= 0:
                continue
            try:
                children = sorted(
                    (c for c in resolved.iterdir() if c.name not in SKIP_DIR_NAMES),
                    key=lambda p: (not p.is_dir(), p.name.lower()),
                )
            except OSError:
                continue
            entries = [f"{c.name}/" if c.is_dir() else c.name for c in children[:MAX_DIR_ENTRIES]]
            if len(children) > MAX_DIR_ENTRIES:
                entries.append(f"… (+{len(children) - MAX_DIR_ENTRIES} more)")
            listing = "\n".join(entries) or "(empty directory)"
            blocks.append(f'<referenced_dir path="{safe_rel}/">\n{listing}\n</referenced_dir>')
            budget_left -= len(listing)
            seen.add(resolved)
            attached.append(f"{rel}/")

    if not blocks:
        return prompt, []
    return prompt + "\n\n" + "\n\n".join(blocks), attached
