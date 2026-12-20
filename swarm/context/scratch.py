"""Scratchpad: a per-session folder outside the context window.

1. Offload: a tool result bigger than OFFLOAD_BYTES is saved in full to a file.
   The history keeps only a preview (first and last PREVIEW_LINES lines) plus the
   path, so the agent can grep or read_file the rest when it needs it.
2. plan.md: the agent keeps its goal, steps and key facts there. The top
   PLAN_LINES lines go in the live block of every request (see context.py), so
   long tasks stay on track and the plan survives compaction.

Folder:  .agent/scratch/<YYYYmmdd-HHMMSS>[-<session>]/   (the last KEEP_SESSIONS are kept)

Every function works on the current session's Workspace (see swarm/workspace.py),
so parallel sessions never share a scratch folder or a plan.
"""

import re
import shutil

from swarm import workspace

OFFLOAD_BYTES = 4096        # results bigger than this go to a file
PREVIEW_LINES = 15          # lines kept from the start and from the end
PREVIEW_LINE_CHARS = 200    # long lines in the preview are cut
PLAN_LINES = 20             # top of plan.md shown in every request
KEEP_SESSIONS = 5           # older session folders are deleted at startup

# The model asked for these on purpose and needs them whole: never offload.
NEVER_OFFLOAD = {"read_file", "read_skill", "write_file", "str_replace"}

_SESSION_NAME = re.compile(r"^\d{8}-\d{6}(-[a-z0-9_]+)?$")


def session_dir():
    return workspace.current().scratch_dir


def plan_file():
    return workspace.current().plan_file


def rel(path):
    """Path relative to the session's root folder, with forward slashes."""
    return workspace.current().rel(path)


def cleanup_old_sessions(keep=KEEP_SESSIONS):
    """Delete all but the newest `keep` session folders (this session counts as one)."""
    root, mine = workspace.current().scratch_root, session_dir()
    if not root.is_dir():
        return 0
    old = sorted(d for d in root.iterdir()
                 if d.is_dir() and _SESSION_NAME.match(d.name) and d != mine)
    removed = 0
    for folder in old[: max(0, len(old) - (keep - 1))]:
        shutil.rmtree(folder, ignore_errors=True)
        removed += 1
    return removed


def _cut(line):
    return line if len(line) <= PREVIEW_LINE_CHARS else line[:PREVIEW_LINE_CHARS] + "…"


def save(name, text):
    """Write text to a new numbered file in the session folder. Returns its relative path."""
    ws = workspace.current()
    ws.counter += 1
    ws.scratch_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-z0-9_]+", "_", (name or "tool").lower())[:30]
    path = ws.scratch_dir / f"{ws.counter:03d}-{safe}.txt"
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
    path = session_dir() / save(name, result).rsplit("/", 1)[-1]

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
        text = plan_file().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    lines = text.splitlines()
    top = "\n".join(lines[:PLAN_LINES])
    if len(lines) > PLAN_LINES:
        top += f"\n… ({len(lines) - PLAN_LINES} more lines in the file)"
    return top


def clear_plan():
    try:
        plan_file().unlink()
        return True
    except OSError:
        return False


def files():
    """[(relative path, bytes)] in this session's folder, oldest first."""
    folder = session_dir()
    if not folder.is_dir():
        return []
    return [(rel(p), p.stat().st_size) for p in sorted(folder.iterdir()) if p.is_file()]


def prompt_text():
    """The system prompt section that explains the scratchpad to the model."""
    return (f"Scratchpad folder (outside your context): {rel(session_dir())}\n"
            f"- Tool outputs over {OFFLOAD_BYTES // 1024} KB are saved there; you get a preview and the "
            "path. Use grep on that file, or read_file with offset/limit, to see more.\n"
            f"- For tasks with more than 3 steps, keep a plan in {rel(plan_file())}: the goal, the steps "
            "as '- [ ]' / '- [x]', and key facts you found. Create it with write_file and update it with "
            f"str_replace as you go. Its top {PLAN_LINES} lines are shown to you before every model call, "
            "so keep the most important lines at the top.")
