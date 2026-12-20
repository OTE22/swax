"""Scratchpad: a per-session folder outside the context window.

1. Offload: a tool result bigger than OFFLOAD_BYTES is saved in full to a file.
   The history keeps only a preview (first and last PREVIEW_LINES lines) plus the
   path, so the agent can grep or read_file the rest when it needs it.
2. plan.md: the agent keeps its goal, steps and key facts there. The top
   PLAN_LINES lines go in the live block of every request (see context.py), so
   long tasks stay on track and the plan survives compaction.

Folder:  .agent/scratch/<YYYYmmdd-HHMMSS>/   (the last KEEP_SESSIONS are kept)
"""

import re
import shutil
import time
from pathlib import Path

SCRATCH_ROOT = Path.cwd() / ".agent" / "scratch"
SESSION_DIR = SCRATCH_ROOT / time.strftime("%Y%m%d-%H%M%S")
PLAN_FILE = SESSION_DIR / "plan.md"

OFFLOAD_BYTES = 4096        # results bigger than this go to a file
PREVIEW_LINES = 15          # lines kept from the start and from the end
PREVIEW_LINE_CHARS = 200    # long lines in the preview are cut
PLAN_LINES = 20             # top of plan.md shown in every request
KEEP_SESSIONS = 5           # older session folders are deleted at startup

# The model asked for these on purpose and needs them whole: never offload.
NEVER_OFFLOAD = {"read_file", "read_skill", "write_file", "str_replace"}

_SESSION_NAME = re.compile(r"^\d{8}-\d{6}$")
_counter = 0


def rel(path):
    """Path relative to the working directory, with forward slashes."""
    try:
        return Path(path).resolve().relative_to(Path.cwd()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def cleanup_old_sessions(keep=KEEP_SESSIONS):
    """Delete all but the newest `keep` session folders (this session counts as one)."""
    if not SCRATCH_ROOT.is_dir():
        return 0
    old = sorted(d for d in SCRATCH_ROOT.iterdir()
                 if d.is_dir() and _SESSION_NAME.match(d.name) and d != SESSION_DIR)
    removed = 0
    for folder in old[: max(0, len(old) - (keep - 1))]:
        shutil.rmtree(folder, ignore_errors=True)
        removed += 1
    return removed


def _cut(line):
    return line if len(line) <= PREVIEW_LINE_CHARS else line[:PREVIEW_LINE_CHARS] + "…"


def save(name, text):
    """Write text to a new numbered file in the session folder. Returns its relative path."""
    global _counter
    _counter += 1
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-z0-9_]+", "_", (name or "tool").lower())[:30]
    path = SESSION_DIR / f"{_counter:03d}-{safe}.txt"
    path.write_text(text, encoding="utf-8")
    return rel(path)


def offload(name, result):
    """Return (content for the history, info or None).

    Small results, and tools in NEVER_OFFLOAD, come back unchanged. Big ones are
    written to the session folder; the history gets a preview and the path.
    info = {"path", "bytes", "lines"} for the UI.
    """
    size = len(result.encode("utf-8"))
    if name in NEVER_OFFLOAD or size <= OFFLOAD_BYTES:
        return result, None
    path = SESSION_DIR / save(name, result).rsplit("/", 1)[-1]

    lines = result.splitlines()
    if len(lines) > 2 * PREVIEW_LINES:
        head = [_cut(l) for l in lines[:PREVIEW_LINES]]
        tail = [_cut(l) for l in lines[-PREVIEW_LINES:]]
        middle = [f"… {len(lines) - 2 * PREVIEW_LINES} lines omitted …"]
        preview = head + middle + tail
    else:
        preview = [_cut(l) for l in lines]
    note = (f"[Large output ({size / 1024:.1f} KB, {len(lines)} lines) saved in full to "
            f"{rel(path)}. Preview below. To see more, grep that file or use read_file "
            f"with offset/limit.]")
    info = {"path": rel(path), "bytes": size, "lines": len(lines)}
    return note + "\n" + "\n".join(preview), info


# ------------------------------------------------------------------ plan.md ---

def plan_top():
    """The first PLAN_LINES non-empty-trailing lines of plan.md, or '' if there is none."""
    try:
        text = PLAN_FILE.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    lines = text.splitlines()
    top = "\n".join(lines[:PLAN_LINES])
    if len(lines) > PLAN_LINES:
        top += f"\n… ({len(lines) - PLAN_LINES} more lines in the file)"
    return top


def clear_plan():
    try:
        PLAN_FILE.unlink()
        return True
    except OSError:
        return False


def files():
    """[(relative path, bytes)] in this session's folder, oldest first."""
    if not SESSION_DIR.is_dir():
        return []
    return [(rel(p), p.stat().st_size) for p in sorted(SESSION_DIR.iterdir()) if p.is_file()]


def prompt_text():
    """The system prompt section that explains the scratchpad to the model."""
    return (f"Scratchpad folder (outside your context): {rel(SESSION_DIR)}\n"
            f"- Tool outputs over {OFFLOAD_BYTES // 1024} KB are saved there; you get a preview and the "
            "path. Use grep on that file, or read_file with offset/limit, to see more.\n"
            f"- For tasks with more than 3 steps, keep a plan in {rel(PLAN_FILE)}: the goal, the steps "
            "as '- [ ]' / '- [x]', and key facts you found. Create it with write_file and update it with "
            f"str_replace as you go. Its top {PLAN_LINES} lines are shown to you before every model call, "
            "so keep the most important lines at the top.")
