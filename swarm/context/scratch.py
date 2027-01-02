"""Scratchpad: a per-session folder outside the context window.

1. Offload: a tool result bigger than OFFLOAD_BYTES is saved in full to a file.
   The history keeps only a preview (first and last PREVIEW_LINES lines) plus the
   path, so the agent can grep or read_file the rest when it needs it.
2. plan.md: the agent's notes: the goal and key facts it found (the steps go in
   write_todos). The top PLAN_LINES lines go in the live block of every request,
   so they survive compaction.

Folder:  .agent/scratch/<YYYYmmdd-HHMMSS>[-<session>]/   (the last KEEP_SESSIONS are kept)

Every function works on the current session's Workspace (see swarm/workspace.py),
so parallel sessions never share a scratch folder or a plan.
"""

import re
import shutil
import time

from swarm import workspace

OFFLOAD_BYTES = 4096        # results bigger than this go to a file
MAX_SCRATCH_BYTES = 2_000_000   # cap any single saved scratch file at 2 MB (head + tail)
MAX_PREVIEW_CHARS = 6_000       # hard cap on the preview text kept in message history
MAX_HARD_TOOL_CHARS = 100_000   # hard ceiling even for NEVER_OFFLOAD tools (read_skill, etc.)
PREVIEW_LINES = 15          # lines kept from the start and from the end
PREVIEW_LINE_CHARS = 200    # long lines in the preview are cut
PLAN_LINES = 20             # top of plan.md shown in every request
PLAN_CHARS = 4_000          # ... and never more than this of it, however long its lines are
PROMPT_HEAD, PROMPT_TAIL = 6_000, 3_000   # characters kept from a message too long for the model
PROMPT_FILE_CHARS = 400_000 # a very long message goes to files of this size, all of them small enough for grep
KEEP_SESSIONS = 5           # older session folders are deleted at startup
KEEP_HOURS = 48             # ... but none that was used lately: another swax may be working with it

# The model asked for these on purpose and needs them whole: never offload.
NEVER_OFFLOAD = {"read_file", "read_skill", "write_file", "str_replace", "multi_edit",
                 "computer_look", "computer_click", "computer_type", "computer_press", "computer_scroll", "computer_open", "computer_wait", "computer_do", "computer_turn_on", "ask_user"}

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
    removed, since = 0, time.time() - KEEP_HOURS * 3600
    for folder in old[: max(0, len(old) - (keep - 1))]:
        try:
            if max(p.stat().st_mtime for p in (folder, *folder.iterdir())) > since:
                continue
        except OSError:                          # being written or deleted right now
            continue
        shutil.rmtree(folder, ignore_errors=True)
        removed += 1
    return removed


def _cut(line):
    return line if len(line) <= PREVIEW_LINE_CHARS else line[:PREVIEW_LINE_CHARS] + "…"


def save(name, text):
    """Write text to a new numbered file in the session folder (capped at MAX_SCRATCH_BYTES). Returns rel path."""
    ws = workspace.current()
    ws.counter += 1
    ws.scratch_dir.mkdir(parents=True, exist_ok=True)
    ignore = ws.scratch_root / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")      # what is saved here must not end up in the user's commits
    safe = re.sub(r"[^a-z0-9_]+", "_", (name or "tool").lower())[:30]
    path = ws.scratch_dir / f"{ws.counter:03d}-{safe}.txt"
    raw = text.encode("utf-8", "replace")
    if len(raw) > MAX_SCRATCH_BYTES:
        half = MAX_SCRATCH_BYTES // 2 - 100         # the note counts too
        head = raw[:half].decode("utf-8", "ignore")
        tail = raw[-half:].decode("utf-8", "ignore")
        omitted = len(raw) - (half * 2)
        text = head + f"\n… [{omitted:,} bytes omitted: scratch file capped at {MAX_SCRATCH_BYTES // 1000} KB] …\n" + tail
    path.write_text(text, encoding="utf-8", newline="\n")
    return rel(path)


def _extract_failure_digest(lines: list[str], max_lines: int = 45) -> list[str]:
    """Pull actionable pytest/traceback failure lines out of the middle of large tool outputs."""
    out: list[str] = []
    in_failures = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if "=== FAILURES ===" in line or "=== ERRORS ===" in line:
            in_failures = True
            out.append(_cut(line))
            continue
        if "=== short test summary info ===" in line:
            in_failures = False
            out.append(_cut(line))
            continue
        if in_failures:
            # Keep headers, failing code lines (> ...), assertion lines (E   ...), and file:line frames
            if (
                stripped.startswith(("____", "> ", "E ", "FAILED ", "ERROR "))
                or re.search(r"[^\s:]+\.py:\d+:", line)
                or re.search(r"(AssertionError|TypeError|ValueError|AttributeError|KeyError|ImportError|RuntimeError|Error:)", line)
            ):
                out.append(_cut(line))
        else:
            if (
                stripped.startswith(("FAILED ", "ERROR ", "Traceback (most recent call last):"))
                or re.search(r'^\s*File ".*", line \d+', line)
                or re.search(r"^(AssertionError|TypeError|ValueError|AttributeError|KeyError|ImportError|ModuleNotFoundError|SyntaxError|RuntimeError):", stripped)
            ):
                out.append(_cut(line))
        if len(out) >= max_lines:
            out.append("… (more failure lines in scratch file)")
            break
    return out


def offload(name, result, *, offload_bytes: int = OFFLOAD_BYTES, max_hard_chars: int = MAX_HARD_TOOL_CHARS):
    """Return (content for the history, info or None).

    - Normal tools bigger than `offload_bytes` (default 4 KB) are saved to scratch and replaced
      by a compact preview (hard-capped at MAX_PREVIEW_CHARS) + path.
    - Traceback-aware: when a large output contains test failures or tracebacks, key failure lines
      (FAILED, file:line, `> code`, `E   assert`) are preserved in the preview instead of omitted.
    - Tools in NEVER_OFFLOAD bypass the 4 KB threshold, EXCEPT if they exceed `max_hard_chars`
      (100 KB default), in which case they are safely capped & offloaded so no single tool result
      can ever overflow the context window.
    """
    size = len(result.encode("utf-8"))
    bypass = name in NEVER_OFFLOAD
    if bypass and len(result) <= max_hard_chars:
        return result, None
    if not bypass and size <= offload_bytes:
        return result, None
    path = session_dir() / save(name, result).rsplit("/", 1)[-1]

    lines = result.splitlines()
    if len(lines) > 2 * PREVIEW_LINES:
        head = [_cut(l) for l in lines[:PREVIEW_LINES]]
        tail = [_cut(l) for l in lines[-PREVIEW_LINES:]]
        mid_lines = lines[PREVIEW_LINES:-PREVIEW_LINES]
        digest = _extract_failure_digest(mid_lines)
        if digest:
            middle = [
                f"… ({len(mid_lines)} middle lines; extracted {len(digest)} failure/traceback line(s) below) …",
                *digest,
                "… (end of extracted failures) …",
            ]
        else:
            middle = [f"… {len(lines) - 2 * PREVIEW_LINES} lines omitted …"]
        preview = head + middle + tail
    else:
        preview = [_cut(l) for l in lines]
    preview_text = "\n".join(preview)
    if len(preview_text) > MAX_PREVIEW_CHARS:
        preview_text = preview_text[:MAX_PREVIEW_CHARS] + "\n… [preview capped]"
    note = (f"[Large output ({size / 1024:.1f} KB, {len(lines)} lines) saved in full to "
            f"{rel(path)}. Preview below. To see more, grep that file or use read_file "
            f"with offset/limit.]")
    info = {"path": rel(path), "bytes": size, "lines": len(lines)}
    return note + "\n" + preview_text, info


def save_prompt(text):
    """A message from the user that is too long for the model: (its beginning, its end and where the rest is, [files]).

    Nothing is left out of the files, however long the message is."""
    files, at = [], 0
    while at < len(text):
        end = at + PROMPT_FILE_CHARS
        if end < len(text):
            end = text.rfind("\n", at, end) + 1 or end      # whole lines, where there are any
        files.append(save("your_message", text[at:end]))
        at = end
    where = " and ".join(files)
    left = len(text) - PROMPT_HEAD - PROMPT_TAIL
    note = (f"[… {left:,} characters are left out here, because this message from the user is very long ({len(text):,} characters, "
            f"{text.count(chr(10)) + 1:,} lines). It is saved in full in {where}. Look up the rest there with grep, or with "
            "read_file and offset/limit, before you answer: never guess what is in it. The end of the message follows. …]")
    return f"{text[:PROMPT_HEAD]}\n\n{note}\n\n{text[-PROMPT_TAIL:]}", files      # the user's words first: they name the chat


# ------------------------------------------------------------------ plan.md ---

def plan_top():
    """The first PLAN_LINES non-empty-trailing lines of plan.md, or '' if there is none."""
    try:
        raw = plan_file().read_bytes()
    except OSError:
        return ""
    for encoding in ("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", "cp1252"):
        try:
            text = raw.decode(encoding).strip()
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace").strip()
    lines = text.splitlines()
    top = "\n".join(lines[:PLAN_LINES])
    if len(top) > PLAN_CHARS:
        top = f"{top[:PLAN_CHARS]}…\n… ({len(text) - PLAN_CHARS:,} more characters in the file)"
    elif len(lines) > PLAN_LINES:
        top += f"\n… ({len(lines) - PLAN_LINES} more lines in the file)"
    return top


def clear_plan():
    """False when there is none. OSError when it is there and can't be deleted."""
    try:
        plan_file().unlink()
        return True
    except FileNotFoundError:
        return False


def change_plan(before, after=""):
    """plan.md belongs to one conversation: it is put aside for the chat `before`, and the one of `after` is brought back."""
    plan = plan_file()
    try:
        if plan.exists():
            plan.replace(plan.with_name(f"plan-{before or 'unsaved'}.md"))
        if after and (kept := plan.with_name(f"plan-{after}.md")).exists():
            kept.replace(plan)
    except OSError:
        pass                                # open in an editor: it stays where it is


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
            f"- For long tasks, keep notes in {rel(plan_file())}: the goal and key facts you found "
            "(file names, decisions, errors). The steps go in write_todos, not here. Its top "
            f"{PLAN_LINES} lines are shown to you before every model call, so keep the most important "
            "lines at the top.")
