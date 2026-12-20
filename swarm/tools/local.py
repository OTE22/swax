"""Built-in local tools: shell and file editing. Toolbox wraps them as Pydantic AI tools.

Context work (tracking read files, offloading big outputs) is not done here:
ContextEngineering applies it to every tool's result.
"""

import os
import subprocess
import threading

BASH_TIMEOUT = 180

# Set by the UI to receive each output line of a running command as it appears.
OUTPUT_HOOK = None
_current_proc = None      # the shell command running right now (so /stop can kill it)
_killed = False


def _kill_tree(proc):
    """Kill a shell and everything it started (cmd.exe /c x.exe needs the whole tree)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()


def kill_running():
    """Stop the command that is running right now, if any. Returns True if one was killed."""
    global _killed
    proc = _current_proc
    if proc is None or proc.poll() is not None:
        return False
    _killed = True
    _kill_tree(proc)
    return True


def bash(command: str):
    """Run a shell command (cmd.exe on Windows), streaming its output to OUTPUT_HOOK."""
    global _current_proc, _killed
    _killed = False
    proc = subprocess.Popen(
        command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    _current_proc = proc
    lines = []

    def pump():
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            lines.append(line)
            if OUTPUT_HOOK:
                try:
                    OUTPUT_HOOK(line)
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
        _current_proc = None
    reader.join(timeout=2)

    output = "\n".join(lines).strip()
    if timed_out:
        return (output + f"\nCommand timed out after {BASH_TIMEOUT}s: {command}").strip()
    if _killed:
        return (output + "\n[stopped by the user]").strip()
    if proc.returncode != 0:
        output += f"\n[exit code {proc.returncode}]"
    return output


def read_file(file_path: str, offset: int = None, limit: int = None):
    """Read a file. offset = first line (1-based), limit = number of lines."""
    with open(file_path, "r", encoding="utf-8", errors="replace") as file:
        text = file.read()
    if offset is None and limit is None:
        return text
    lines = text.splitlines()
    start = max(1, int(offset or 1))
    end = len(lines) if limit is None else min(len(lines), start - 1 + max(1, int(limit)))
    if start > len(lines):
        return f"Error: {file_path} has only {len(lines)} lines (asked for line {start})"
    part = "\n".join(lines[start - 1:end])
    if start > 1 or end < len(lines):
        part += f"\n[lines {start}-{end} of {len(lines)}]"
    return part


def write_file(file_path: str, content: str):
    """Write content to a file (UTF-8), creating folders if needed"""
    folder = os.path.dirname(file_path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(file_path, "w", encoding="utf-8") as file:
        file.write(content)
    return f"Wrote {len(content)} characters to {file_path}"

def str_replace(path: str, old: str, new: str,allow_multi_edit=False):
    """SWAP exact text in a file. old_str must match exactly once"""
    with open(path, "r", encoding="utf-8") as file:
        content = file.read()
    if content.count(old) == 0:
        return f"Error: '{old}' not found in {path}"
    if content.count(old) > 1 and not allow_multi_edit:
        return f"Error: '{old}' found multiple times in {path}. Use allow_multi_edit=True to replace all occurrences."
    content = content.replace(old, new)
    with open(path, "w", encoding="utf-8") as file:
        file.write(content)
    return f"Replaced '{old}' with '{new}' in {path}"
