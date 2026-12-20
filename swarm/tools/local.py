"""Built-in local tools: shell and file editing. Toolbox wraps them as Pydantic AI tools.

Context work (tracking read files, offloading big outputs) is not done here:
ContextEngineering applies it to every tool's result.

Every tool works in the current session's Workspace: relative paths resolve against
its root, bash runs there and streams to its output_hook, and kill_running stops
only that session's command.
"""

import os
import subprocess
import threading

from swarm import workspace

BASH_TIMEOUT = 180


def _kill_tree(proc):
    """Kill a shell and everything it started (cmd.exe /c x.exe needs the whole tree)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()


def kill_running(ws=None):
    """Stop the session's running command, if any. Returns True if one was killed."""
    ws = ws or workspace.current()
    proc = ws.proc
    if proc is None or proc.poll() is not None:
        return False
    ws.killed = True
    _kill_tree(proc)
    return True


def bash(command: str):
    """Run a shell command (cmd.exe on Windows) in the session's root, streaming to its output_hook."""
    ws = workspace.current()
    ws.killed = False
    proc = subprocess.Popen(
        command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ws.root,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    ws.proc = proc
    lines = []
    hook = ws.output_hook

    def pump():
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            lines.append(line)
            if hook:
                try:
                    hook(line)
                except Exception:
                    pass

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=BASH_TIMEOUT)
        timed_out = False
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        proc.wait()
        timed_out = True
    finally:
        ws.proc = None
    reader.join(timeout=2)

    output = "\n".join(lines).strip()
    if timed_out:
        return (output + f"\nCommand timed out after {BASH_TIMEOUT}s: {command}").strip()
    if ws.killed:
        return (output + "\n[stopped by the user]").strip()
    if proc.returncode != 0:
        output += f"\n[exit code {proc.returncode}]"
    return output


MAX_READ_LINES = 2000       # read_file without offset/limit stops here...
MAX_READ_BYTES = 100_000    # ...or here (~25k tokens): one read must never fill the context
MAX_LINE_CHARS = 2000       # minified lines are cut


def read_file(file_path: str, offset: int = None, limit: int = None):
    """Read a file. offset = first line (1-based), limit = number of lines.

    One read returns at most MAX_READ_BYTES, and without a limit at most
    MAX_READ_LINES lines, with a note saying how to read the rest.
    """
    with open(workspace.current().path(file_path), "r", encoding="utf-8", errors="replace") as file:
        text = file.read()
    lines = text.splitlines()
    start = max(1, int(offset or 1))
    if start > max(len(lines), 1):
        return f"Error: {file_path} has only {len(lines)} lines (asked for line {start})"
    wanted = len(lines) if limit is None else min(len(lines), start - 1 + max(1, int(limit)))
    end, size, cut = start - 1, 0, False
    out = []
    for line in lines[start - 1:wanted]:
        if len(line) > MAX_LINE_CHARS:
            line, cut = line[:MAX_LINE_CHARS] + " …[line cut]", True
        size += len(line.encode("utf-8")) + 1
        if (limit is None and len(out) >= MAX_READ_LINES) or size > MAX_READ_BYTES:
            break
        out.append(line)
        end += 1
    if offset is None and limit is None and end == len(lines) and not cut:
        return text                                    # the whole file, unchanged
    part = "\n".join(out)
    if end < wanted:
        part += (f"\n[lines {start}-{end} of {len(lines)}: stopped at {MAX_READ_LINES} lines / "
                 f"{MAX_READ_BYTES // 1000} KB. Read the rest with offset={end + 1} and limit, or grep the file.]")
    elif start > 1 or end < len(lines):
        part += f"\n[lines {start}-{end} of {len(lines)}]"
    return part


def write_file(file_path: str, content: str):
    """Write content to a file (UTF-8), creating folders if needed"""
    target = workspace.current().path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8") as file:
        file.write(content)
    return f"Wrote {len(content)} characters to {file_path}"

def str_replace(path: str, old: str, new: str,allow_multi_edit=False):
    """SWAP exact text in a file. old_str must match exactly once"""
    target = workspace.current().path(path)
    with open(target, "r", encoding="utf-8") as file:
        content = file.read()
    if content.count(old) == 0:
        return f"Error: '{old}' not found in {path}"
    if content.count(old) > 1 and not allow_multi_edit:
        return f"Error: '{old}' found multiple times in {path}. Use allow_multi_edit=True to replace all occurrences."
    content = content.replace(old, new)
    with open(target, "w", encoding="utf-8") as file:
        file.write(content)
    return f"Replaced '{old}' with '{new}' in {path}"
