"""Built-in local tools: shell, background processes, PowerShell, env, and safe filesystem ops.

Context work (tracking read files, offloading big outputs) is not done here:
ContextEngineering applies it to every tool's result.

Every tool works in the current session's Workspace: relative paths resolve against
its root, bash/powershell run there and stream to its output_hook, and kill_running /
bash_kill stop only that session's processes.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from swarm import machine, shared_files, workspace
from swarm.security.sandbox import SandboxUnavailable, extra_reach, no_nul_file
from swarm.tools import ego, processes
from swarm.tools.search import SKIP_DIRS

BASH_TIMEOUT = 180
MAX_BG_TASKS = 12
MOST_WAIT, QUIET_WAIT = 300, 20               # seconds bash_status waits for the end of a task, or for something new
BG_LOG_LINES = 500
MAX_SHELL_OUTPUT_BYTES = 1_000_000  # hard 1 MB capture cap so runaway stdout never OOMs
MAX_SHELL_HEAD_LINES = 400          # when capped, keep first N lines + rolling tail
MAX_SHELL_TAIL_LINES = 400
MAX_READ_LINES = 2000       # read_file without offset/limit stops here...
MAX_READ_BYTES = 100_000    # ...or here (~25k tokens): one read must never fill the context
MAX_LINE_CHARS = 2000       # minified lines are cut


def _kill_tree(proc: subprocess.Popen, job=None) -> None:
    """Kill a shell and everything it started (cmd.exe /c x.exe needs the whole tree)."""
    try:
        processes.end(proc, job)
    finally:
        _remove_container(proc)
        if proc.stdin is not None:      # only now: someone blocked writing to it lets go once the process is dead
            try:
                proc.stdin.close()
            except Exception:
                pass


def _remove_container(proc: subprocess.Popen) -> None:
    """Killing `docker run` leaves its container going: stop that too, without waiting for Docker."""
    args = proc.args
    if not isinstance(args, list):
        return
    mark = next((a for a in args if str(a).startswith("SWAX_RUN=")), "")
    if args[:2] == ["docker", "run"] and "--name" in args:
        stop = ["docker", "rm", "-f", args[args.index("--name") + 1]]
    elif args[:2] == ["docker", "exec"] and mark:       # the container goes on (evals): only what this command started
        stop = ["docker", "exec", args[args.index("-w") + 2], "sh", "-c",
                'for p in /proc/[0-9]*; do tr "\\0" "\\n" 2>/dev/null <$p/environ | grep -qx "$1" && kill -9 ${p#/proc/}; done',
                "sh", mark]
    else:
        return
    try:
        subprocess.Popen(stop, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def kill_running(ws=None) -> bool:
    """Stop the session's running foreground command, if any. Returns True if one was killed."""
    ws = ws or workspace.current()
    proc = ws.proc
    if proc is None or proc.poll() is not None:
        return False
    ws.killed = True
    _kill_tree(proc)
    return True


def _read_lines(stream, partial: list[str]):
    """Yield a process's output line by line. partial[0] is the unfinished last line, e.g. a prompt."""
    decode = codecs.getincrementaldecoder("utf-8")("replace").decode
    rest = ""
    while chunk := stream.buffer.read1(65536):
        *lines, rest = (rest + decode(chunk)).split("\n")
        if len(rest) > MAX_SHELL_OUTPUT_BYTES:
            lines, rest = [*lines, rest], ""
        partial[0] = rest[-MAX_LINE_CHARS:]
        for line in lines:
            yield line.rstrip("\r")
    partial[0] = ""
    if rest:
        yield rest.rstrip("\r")


_told_about_pytest = False


def _with_pytest_room(env: dict[str, str] | None) -> tuple[dict[str, str] | None, str]:
    """(environment for a child process, note): another temp folder for pytest when its own is locked."""
    extra, note = machine.pytest_room()
    return ({**(os.environ if env is None else env), **extra} if extra else env), note


def _run_foreground(popen_args: Any, *, shell: bool, timeout: int, label: str,
                    env: dict[str, str] | None = None) -> str:
    global _told_about_pytest
    env, note = _with_pytest_room(env)
    output = _run_and_wait(popen_args, shell=shell, timeout=timeout, label=label, env=env)
    if note and not _told_about_pytest and "pytest" in label:
        _told_about_pytest = True               # once is enough
        output = _add_note(output, note)
    if re.search(r"\bpytest\b[^|]*\|\s*(?:tail|head)\b", label) and re.search(r"\b\d+ (?:failed|errors?)\b", output[-2000:]):
        output = _add_note(output, "The pipe cuts off why the tests failed. run_tests(failed_only=True) runs only those and shows file, line and reason of each")
    return output


def _run_and_wait(popen_args: Any, *, shell: bool, timeout: int, label: str, env: dict[str, str] | None) -> str:
    ws = workspace.current()
    ws.killed = False
    started = time.time()
    spreads = _spreads(label, popen_args, shell)
    taken = processes.listening() if spreads else None
    proc, job = processes.start(
        popen_args, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ws.root,
        env=env, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    proc.swax_spreads = spreads
    ws.proc = proc
    unfinished = [""]
    head_lines: list[str] = []
    tail_lines: deque[str] = deque(maxlen=MAX_SHELL_TAIL_LINES)
    captured_bytes = 0
    dropped_lines = 0
    dropped_bytes = 0
    capped = False
    hook = ws.output_hook
    state_lock = threading.Lock()
    promoted: list[BackgroundTask | None] = [None]

    def pump():
        nonlocal captured_bytes, dropped_lines, dropped_bytes, capped
        assert proc.stdout is not None
        for line in _read_lines(proc.stdout, unfinished):
            with state_lock:
                bg = promoted[0]
            if bg is not None:
                with bg.lock:
                    bg.lines.append(line)
                    bg.total_lines += 1
                continue
            if hook:
                try:
                    hook(line)
                except Exception:
                    pass
            bsize = len(line.encode("utf-8", "replace")) + 1
            with state_lock:
                if not capped and captured_bytes + bsize <= MAX_SHELL_OUTPUT_BYTES:
                    head_lines.append(line)
                    captured_bytes += bsize
                else:
                    if not capped:
                        capped = True
                        if len(head_lines) > MAX_SHELL_HEAD_LINES:
                            excess = head_lines[MAX_SHELL_HEAD_LINES:]
                            del head_lines[MAX_SHELL_HEAD_LINES:]
                            for ex in excess:
                                tail_lines.append(ex)
                    if len(tail_lines) == MAX_SHELL_TAIL_LINES:
                        evicted = tail_lines[0]
                        dropped_lines += 1
                        dropped_bytes += len(evicted.encode("utf-8", "replace")) + 1
                    tail_lines.append(line)
        with state_lock:
            bg = promoted[0]
        if bg is not None:
            bg.settle()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    promoted_task: BackgroundTask | None = None
    timed_out_killed = False
    left = ""
    try:
        proc.wait(timeout=max(1, int(timeout)))
        if spreads and not ws.killed and processes.alive(proc, job):        # `server &`: its shell is done, the server is not
            ws.bg_counter += 1
            task = BackgroundTask(task_id=f"bg-{ws.bg_counter}-left", name="left", command=label, proc=proc, started=started, job=job, spreads=True, taken=taken)
            ws.bg_tasks[task.task_id] = task
            with state_lock:
                promoted[0] = task              # what it says from now on
            threading.Thread(target=task.settle, daemon=True).start()
            job = None
            left = (f"What you started with `&` goes on running as {task.task_id}: bash_status({task.task_id!r}) shows it and bash_kill({task.task_id!r}) ends it. "
                    "It ends with this chat. bash_background is the better way to start a server")
    except subprocess.TimeoutExpired:
        active = [t for t in ws.bg_tasks.values() if t.running]
        if len(active) < MAX_BG_TASKS:
            # Claude-style auto-background: promote running process without killing it!
            ws.bg_counter += 1
            slug = _safe_slug(label.split()[0] if label else "cmd") or "cmd"
            tid = f"bg-{ws.bg_counter}-{slug}"
            task = BackgroundTask(
                task_id=tid,
                name=slug,
                command=label,
                proc=proc,
                started=started,
                job=job,
                partial=unfinished,
                spreads=spreads,
                taken=taken,
            )
            with state_lock:
                snapshot_lines = list(head_lines) + list(tail_lines)
                for ln in snapshot_lines[-BG_LOG_LINES:]:
                    task.lines.append(ln)
                task.total_lines = len(snapshot_lines) + dropped_lines
                promoted[0] = task
            ws.bg_tasks[tid] = task
            promoted_task = task
            job = None  # ownership transferred to BackgroundTask
            if not reader.is_alive():
                threading.Thread(target=task.settle, daemon=True).start()
        else:
            _kill_tree(proc, job=job)
            job = None
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            timed_out_killed = True
    finally:
        ws.proc = None
        if job:
            processes.release(proc, job)

    if promoted_task is not None:
        with state_lock:
            partial = "\n".join((list(head_lines) + list(tail_lines))[-30:] + unfinished).strip()
        head = (
            f"[Timed out after {timeout}s — moved to background: {promoted_task.task_id} "
            f"(pid {proc.pid})]\n"
            f"Use bash_status({promoted_task.task_id!r}, wait=120) to wait for its end and see the output, or "
            f"bash_kill({promoted_task.task_id!r}) to stop it. "
            "To answer a program that asks for input, start it with bash_background."
        )
        return f"{head}\n\nPartial output so far:\n{partial}" if partial else head

    reader.join(timeout=2)

    with state_lock:
        if capped:
            notice = (f"\n… [output capped at {MAX_SHELL_OUTPUT_BYTES // 1000} KB: "
                      f"{dropped_lines} middle line(s) / ~{dropped_bytes // 1024} KB omitted] …\n")
            output = ("\n".join(head_lines) + notice + "\n".join(tail_lines)).strip()
        else:
            output = "\n".join(head_lines).strip()
    if timed_out_killed:
        return (output + f"\nCommand timed out after {timeout}s (max {MAX_BG_TASKS} background tasks reached): {label}").strip()
    if ws.killed:
        return (output + "\n[stopped by the user]").strip()
    if proc.returncode != 0:
        output += f"\n[exit code {proc.returncode}]"
    return _add_note(output, left) if left else output


def _spreads(command: str, args: Any, shell: bool) -> bool:
    """Does it leave something running with `&`? Only where a Unix shell reads it: in cmd.exe `&` means "and then", in PowerShell "call"."""
    if not re.search(r"(?<![&><|\\])&(?![&>\d])", command):
        return False
    words = [str(a) for a in args[:3]] if isinstance(args, list) else []
    return "-NonInteractive" not in words and (os.name != "nt" or "bash" in Path(words[0] if words else "").name.lower())


_GIT_BASH_PATHS = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)
_POSIX_HINT_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:ls|pwd|sleep|cat|head|tail|grep|find|wc|sed|awk|touch|which|uname|chmod|export)\b"
    r"|2>/dev/null|>/dev/null|\bmkdir\s+-p\b|\brm\s+-[rf]+"
    r"|(?:^|[\s=])'[^']*'(?=$|[\s;&|)])"               # 'one argument': cmd.exe doesn't know single quotes
    r"|\$[A-Za-z_({]|`[^`]+`|;\s*(?:do|then)\b|(?:^|[;&|]\s*)(?:\[\s|source\b|[A-Za-z_]\w*=\S*\s*(?:;|\S))"
    r"|;\s+[A-Za-z]"                                     # a; b
    r"|<<-?\s*['\"]?\w"
    r"|(?:^|[;&|]\s*)\.{1,2}/[\w.-]"                    # ./program: cmd.exe looks for a program named "."
    r"|(?<![&|>^])&\s*(?:$|\n)",                         # server &: cmd.exe would wait for it
)
# as the name of a command only: `find . -type f` and `grep copy` are not cmd.exe
_CMD_ONLY_RE = re.compile(r"%[A-Za-z_][A-Za-z0-9_]*%"
                          r"|(?:^|[;&|(]\s*)(?:dir|type|copy|xcopy|robocopy|tasklist|taskkill(?!\s+//)|powershell|pwsh|cmd|set(?!\s+[-+][a-z]))(?:\.exe)?(?:\s|$)",
                          re.IGNORECASE)
_NO_COMMAND = re.compile(r"(?i)\s*(?:#|::|rem\s|$)")        # a comment, an empty line
_BACKSLASH = re.compile(r"(?<!\\)[\w.]\\[\w.]")            # src\\app.py: Git Bash eats the backslash


def _goes_on(command: str) -> bool:
    """A "quoted text" that goes over the end of a line, as in `python -c "` with a script below it."""
    quotes = 0
    for line in command.split("\n")[:-1]:
        quotes += len(re.findall(r'(?<!\\)"', line))
        if quotes % 2:
            return True
    return False


def _wants_git_bash(command: str) -> bool:
    """Is this written for a Unix shell, on Windows, where the default is cmd.exe?"""
    if os.name != "nt":
        return False
    command = command.strip()
    lines = [x for x in command.splitlines() if not _NO_COMMAND.match(x)]
    if len(lines) > 1:                          # cmd.exe takes the first line and drops the rest without a word
        if "<<" in command or _goes_on(command) or re.search(r"(?<!\\)\\\n", command):
            return True
        if any(_CMD_ONLY_RE.search(x) or x.rstrip().endswith("^") for x in lines):
            return False
        return bool(_POSIX_HINT_RE.search(command)) or not _BACKSLASH.search(re.sub(r'"[^"]*"', "", command))
    if not lines:
        return True                             # only a comment
    command = lines[0]
    return bool(_POSIX_HINT_RE.search(command)) and not _CMD_ONLY_RE.search(command)


def _for_cmd(command: str) -> tuple[str, str]:
    """cmd.exe runs one line only: the lines of a command as one, or ("", why that is not possible)."""
    command = command.strip()
    if "\n" not in command:
        return command, ""
    lines = [x.strip() for x in re.sub(r"\^[ \t]*\r?\n", "", command).splitlines() if not _NO_COMMAND.match(x)]
    names = {m[1].lower() for x in lines if (m := re.match(r'(?i)set\s+(?:/a\s+)?"?(\w+)\s*=', x))}
    if _goes_on(command) or names & {n.lower() for n in re.findall(r"%(\w+)%", command)}:
        return "", ("Error: nothing was run. cmd.exe runs only one line, and this command can't be put into one. "
                    "Write it into a file and run that, or use shell=\"bash\" or the powershell tool.")
    out = ""
    for x in lines:
        if re.match(r"(?i)(?:if|for)\b", x) and not x.endswith("("):
            x = f"({x})"                        # else what follows belongs to the if
        out += x if not out else f" {x}" if out.endswith("(") or re.match(r"(?i)\)|else\b", x) else f"& {x}"
    return out, ""


_BY_NAME = re.compile(r"(?i)\btaskkill\b[^\n;&|]*\s/{1,2}im\b|(?:^|[;&|(\n]\s*)(?:sudo\s+)?(?:killall|pkill)\s+(?!-l\b|--?(?:help|version))|\bstop-process\b[^\n;|]*-(?:process)?name\b"
                      r"|\b(?:get-process|gps)\s+(?!-id\b)[^\n;|]+\|\s*(?:stop-process|spps|kill)\b|\bwmic\s+process\b[^\n]*\bname\b[^\n]*\b(?:delete|terminate)\b")


def _ends_others(command: str, ws) -> str:
    """Programs ended by their name: that takes the user's own ones too. Said once for each command, then it is done as asked."""
    if not _BY_NAME.search(command) or command in ws.warned:
        return ""
    ws.warned.add(command)
    mine = ", ".join(f"{t.task_id} (PID {t.proc.pid})" for t in ws.bg_tasks.values() if t.running)
    return ("Error: nothing was run. This ends every program of that name on the computer, the user's own ones too, and their unsaved work is lost. End only what you started: "
            + (f"bash_kill for {mine}." if mine else "nothing of yours is running.")
            + " For a port that is taken, use another one, or end the one process by its PID when you know that it is yours. Only if the user asked for exactly this, send the same command again.")


def _find_git_bash() -> str | None:
    if os.name != "nt":
        return None
    for p in _GIT_BASH_PATHS:
        if os.path.isfile(p):
            return p
    if git := shutil.which("git"):              # Git installed somewhere else: ...\Git\cmd\git.exe
        near = Path(git).resolve().parent.parent / "bin" / "bash.exe"
        if near.is_file():
            return str(near)
    found = shutil.which("bash")                # Windows' own bash.exe is WSL: another system, other programs
    return None if found and re.search(r"(?i)\\(?:system32|windowsapps)\\", found) else found


def _bash_paths(command: str) -> str:
    """`cd E:\\shop\\app` for Git Bash: outside quotes it eats the backslashes (E:shopapp), so that never works.

    Quoted text and here-documents stay as they are."""
    if "<<" in command:
        return command
    command = no_nul_file(command)
    return re.sub(r"""("(?:\\.|[^"\\])*"|'[^']*')|(?<![\w/\\])([A-Za-z]:(?:\\[\w.@+~-]+)+\\?)""",
                  lambda m: m[1] or m[2].replace("\\", "/"), command)


def _run_posix_on_windows(command: str, *, timeout: int, env: dict[str, str] | None = None) -> str | None:
    """Try Git Bash on Windows for POSIX commands; return None if unavailable or blocked by AppContainer."""
    gb = _find_git_bash()
    if not gb:
        return None
    out = _run_foreground([gb, "-c", _bash_paths(command)], shell=False, timeout=timeout, label=command, env=env)
    if "[exit code 3221225794]" in out or "[exit code -1073741502]" in out:
        return None  # MSYS2 DLL init blocked in restricted sandbox -> fall back cleanly
    return out


def _explain(sandbox, ran: str, output: str) -> str:
    """Say it when a command failed only because of where it ran."""
    if sandbox is not None and sandbox.in_container:
        return _container_hint(sandbox, output)
    if sandbox is not None and sandbox.active_backend == "mxc":
        if extra_reach.get() == "outside":
            return _add_note(output, "This command ran outside the sandbox.")
        if hint := _mxc_hint(sandbox, output):
            return _add_note(output, hint)
    if "[exit code " not in output[-40:] and ran != "powershell":     # PowerShell can fail and still exit 0
        return output
    hint = machine.wrong_shell_hint(ran, output[-4000:])
    return _add_note(output, hint) if hint else output


NO_UNIX = ("Git Bash can't start in the Windows sandbox. Write this for the powershell tool (or for cmd). Only if it can't be done there: "
           "the bash tool with shell=\"bash\", and the user is asked to let this one command run outside the sandbox.")


def _keep(ws, prep) -> None:
    """A command that took too long goes on in the background: what it holds goes with it."""
    for task in ws.bg_tasks.values() if prep.holds is not None else ():
        if task.proc.args is prep.args and task.running:
            task.holds = prep.holds


def _only_bash(command: str) -> bool:
    """Can cmd.exe really not run it? `python -c "import x; print('y')"` looks like Unix, but what stands in "quotes" goes to the program."""
    return _goes_on(command) or bool(re.search(r"\$[A-Za-z_({]", command)) or _wants_git_bash(re.sub(r'"[^"\n]*"', '""', command))


def _mxc_hint(sandbox, output: str) -> str:
    """The Windows sandbox looks like a broken PC to a program. Say what it was."""
    end = output[-4000:]
    if "[exit code " not in output[-40:] and not re.search(r"PermissionDenied|UnauthorizedAccess|Access is denied|Access to the path", end):
        return ""
    if re.search(r"3221225794|-1073741502|STATUS_DLL_INIT_FAILED|cannot spawn", end):
        return f"A program could not start in the Windows sandbox; Git's Unix programs (sh, grep, sed, and git hooks) never can. {NO_UNIX}"
    if re.search(r"error code 623\b|cannot execute the specified program", end):
        return ("Windows starts this program in no sandbox: it is an old kind of .exe, as Anaconda's Scripts folder has them. "
                "For a Python tool write `python -m <tool>` instead.")
    if re.search(r"(?i)access is denied|access to the path|permission denied|PermissionError|EPERM|EACCES|WinError 5\b|unauthorizedaccess", end):
        return ("This ran in the Windows sandbox, which lets a command change only this project, without .git/hooks and .git/config, and read only it and the programs of this PC. "
                "If it needs another folder, ask the user to run /sandbox folder <path> (or <path> write).")
    if not sandbox.allow_network and re.search(
            r"(?i)getaddrinfo|ENOTFOUND|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN|could not resolve|name or service|Max retries exceeded|WinError 10013|WinError 10060|WinError 11001"
            r"|unable to connect|remote name could not be resolved|failed to connect|no such host|dns error|error sending request", end):
        return "This ran in the Windows sandbox without the network, and without servers of this PC that were not started here. The user can allow both with /sandbox net on."
    return ""


def _add_note(output: str, note: str) -> str:
    """Put a note before "[exit code N]": the screen and the guardrails look for that at the very end."""
    body, mark, code = output.rpartition("\n[exit code ")
    return f"{body}\n[{note}]{mark}{code}" if mark else f"{output}\n[{note}]"


def _container_hint(sandbox, output: str) -> str:
    """A missing program in a container looks like a missing program on the PC. Say which one it is."""
    if "[exit code 127]" not in output or not sandbox.in_container or getattr(sandbox, "fixed", False):
        return output
    image, _ = machine.suggest_image(workspace.current().root)
    better = image if image and image != sandbox.docker_image else "<an image that has them>"
    return _add_note(output, f"This ran in the container {sandbox.docker_image}, which has only its own programs, not the "
            "ones on this PC. Don't try to install them there: ask the user to run /sandbox os, or /sandbox image "
                     f"{better}.")


LOCAL_ANSWER = 30               # seconds that a server of this computer gets for one answer to curl
_TO_HERE = re.compile(r"(?i)(?:https?://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):\d+")
_SMALL = re.compile(r"(?i)\s*(?:(?:curl|wget)\b|(?:echo|jq|head|tail|grep|cat|findstr|type)\b|python3?\s+-m\s+json\.tool\b|$)")


def _patience(command: str, timeout: int) -> int:
    """A plain question to an own server is answered at once or never: a server that hangs is no reason to wait for minutes."""
    command = command or ""
    if not re.search(r"(?i)\b(?:curl|wget)\b", command) or not _TO_HERE.search(command) or re.search(r"(?i)https?://", _TO_HERE.sub("", command)):
        return timeout
    bare = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "x", command)
    if re.search(r"\s(?:-m\b|-m?\d|--max-time|--retry|--timeout|-T\b)", bare.replace("-m json.tool", "")) or not all(_SMALL.match(x) for x in re.split(r"&&|\|\||[;|\n]", bare)):
        return timeout
    return min(timeout, LOCAL_ANSWER)


def bash(command: str, timeout: int = BASH_TIMEOUT, shell: str = "auto") -> str:
    """Run a shell command in the session's root (auto-routes POSIX commands to Git Bash on Windows, auto-backgrounds on timeout)."""
    hidden = ego.show(command)
    patience, started = _patience(command, timeout), time.monotonic()
    output = _with_ego(command, hidden, _bash(command, patience, shell))
    if patience < timeout and time.monotonic() - started >= patience:
        output = _add_note(output, f"The server does not answer this: {patience} s are over. Waiting longer seldom helps. Look at its log with bash_status: it may be stuck in this request (a lock it takes twice, "
                                   "a body it reads without Content-Length, a loop). If this answer may really take longer, set --max-time.")
    asked = [int(p) for p in re.findall(r"\b(?:localhost|127\.0\.0\.1|0\.0\.0\.0):(\d{2,5})\b", command or "")]
    return _add_note(output, note) if asked and (note := not_yours(asked)) else output


def _with_ego(command: str, hidden: str, output: str) -> str:
    for note in (hidden, ego.advice(command, output, str(workspace.current().root))):
        if note:
            output = _add_note(output, note)
    return output


def _bash(command: str, timeout: int = BASH_TIMEOUT, shell: str = "auto") -> str:
    """Run a shell command in the session's root (auto-routes POSIX commands to Git Bash on Windows, auto-backgrounds on timeout)."""
    ws = workspace.current()
    if not (command or "").strip():
        return "Error: provide a command to run."
    if os.name != "nt":
        command = no_nul_file(command)
    unix = os.name == "nt" and (shell == "bash" or (shell != "cmd" and _wants_git_bash(command)))
    if shell == "bash" and os.name == "nt" and _find_git_bash() is None:
        return "Error: Git Bash is not installed on this PC. Use shell=\"cmd\" or the powershell tool."
    if refused := _ends_others(command, ws):
        return refused
    unix = unix or os.name == "nt" and _goes_on(command) and _find_git_bash() is not None
    line, no = command, ""
    boxed = ws.sandbox is not None and ws.sandbox.active_backend == "mxc" and extra_reach.get() != "outside"
    if boxed and unix and not _only_bash(command):
        unix = False
    if boxed and unix:
        if re.fullmatch(r"(?:pwd|ls|cat)(?:\s+[\w./\\][\w./\\-]*)?", command.strip()):      # the same in PowerShell
            return powershell(command.strip(), timeout=timeout)
        return f"Error: nothing was run. {NO_UNIX}"
    if os.name == "nt" and not (ws.sandbox is not None and ws.sandbox.in_container):
        line, no = _for_cmd(command)
        if no and not unix:
            return no
    native = "cmd" if os.name == "nt" else "bash"
    if ws.sandbox is not None:
        try:
            prep = ws.sandbox.prepare(line or command, ws.root, kind="bash")
        except SandboxUnavailable as exc:
            return f"Error: {exc}"
        if (
            prep.shell
            and isinstance(prep.args, str)
            and unix
        ):
            res = _run_posix_on_windows(command, timeout=timeout, env=prep.env)
            if res is not None:
                return _explain(ws.sandbox, "bash", res)
        if no:
            return no
        output = _run_foreground(prep.args, shell=prep.shell, timeout=timeout, label=command, env=prep.env)
        _keep(ws, prep)
        return _explain(ws.sandbox, native, output)
    if unix:
        res = _run_posix_on_windows(command, timeout=timeout)
        if res is not None:
            return _explain(None, "bash", res)
        # Fallback inside restricted Windows sandboxes: PowerShell supports pwd/ls/cat/rm/cp/mv natively
        if command.strip() in ("pwd", "ls", "ls ."):
            return powershell(command.strip(), timeout=timeout)
        if no:
            return no
    return _explain(None, native, _run_foreground(line, shell=True, timeout=timeout, label=command))


def powershell(script: str = "", timeout: int = BASH_TIMEOUT, command: str = "") -> str:
    """Run a PowerShell script with UTF-8 output inside the session's root (accepts `script` or `command`)."""
    body = (script or command or "").strip()
    if not body:
        return "Error: provide `script` (or `command`) to run in PowerShell."
    exe = shutil.which("pwsh") or shutil.which("powershell")
    if not exe:
        return "Error: neither pwsh nor powershell is available on PATH."
    ws = workspace.current()
    if refused := _ends_others(body, ws):
        return refused
    hidden = ego.show(body)
    return _with_ego(body, hidden, _powershell(body, exe, timeout))


def _powershell(body: str, exe: str, timeout: int) -> str:
    ws = workspace.current()
    label = body.splitlines()[0][:80]
    if ws.sandbox is not None:
        try:
            prep = ws.sandbox.prepare(body, ws.root, kind="powershell", ps_exe=exe)
        except SandboxUnavailable as exc:
            return f"Error: {exc}"
        output = _run_foreground(prep.args, shell=prep.shell, timeout=timeout, label=label, env=prep.env)
        _keep(ws, prep)
        return _explain(ws.sandbox, "powershell", output)
    wrapped = (
        "$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$ErrorActionPreference = 'Continue'; "
        + body
    )
    return _explain(None, "powershell", _run_foreground(
        [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped],
        shell=False, timeout=timeout, label=label,
    ))


# -------------------------------------------- background shell processes ---

@dataclass
class BackgroundTask:
    task_id: str
    name: str
    command: str
    proc: subprocess.Popen
    started: float
    job: Any = None
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=BG_LOG_LINES))
    total_lines: int = 0
    finished_at: float | None = None
    killed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    partial: list[str] = field(default_factory=lambda: [""])      # the unfinished last line, e.g. a prompt
    told: tuple | None = None                 # what the model saw last
    spreads: bool = False                     # started something with `&`, which goes on after its shell
    holds: Any = None                         # what has to stay open while it runs (security/mxc.py)
    taken: dict[int, set[str]] | None = None  # ports that others listened on before it started

    @property
    def running(self) -> bool:
        if self.proc.poll() is None:
            return True
        if not (self.spreads and self.finished_at is None):
            return False
        with self.lock:
            job = self.job
        return processes.alive(self.proc, job)

    def take_job(self) -> Any:
        """Only one of us may close it."""
        with self.lock:
            job, self.job = self.job, None
        return job

    def settle(self) -> None:
        """Wait for its end, and let go of what belongs to it."""
        try:
            self.proc.wait()
            while self.running:
                time.sleep(0.5)
        except Exception:
            pass
        job = self.take_job()
        self.holds = None
        self.finished_at = self.finished_at or time.time()
        if job:
            processes.release(self.proc, job)

    @property
    def exit_code(self) -> int | None:
        return self.proc.poll()

    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started)


def _safe_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", (name or "").strip().lower()).strip("_")[:24]


_PORT = re.compile(r"(?:--port[= ]|--bind[= ]\S*?:|-p[= ]|-b[= ]\S*?:|\bPORT=|\bhttp\.server\s+|\b(?:0\.0\.0\.0|127\.0\.0\.1|localhost):|\brunserver\s+(?:\S+:)?)(\d{4,5})\b")


def _ports(command: str) -> tuple[int, ...]:
    """The ports a server command names: `uvicorn app:app --port 8000`, `PORT=3000 npm start`."""
    return tuple(sorted({int(p) for p in _PORT.findall(command) if 1024 <= int(p) <= 65535}))[:5]


def bash_background(command: str, name: str = "") -> str:
    """Start a long-running shell command in the background (dev server, watcher, relay)."""
    ws = workspace.current()
    if not (command or "").strip():
        return "Error: provide a command to run."
    if os.name != "nt":
        command = no_nul_file(command)
    active = [t for t in ws.bg_tasks.values() if t.running]
    if len(active) >= MAX_BG_TASKS:
        return f"Error: already running {len(active)} background tasks (max {MAX_BG_TASKS}). Kill one first."
    if refused := _ends_others(command, ws):
        return refused
    line = command
    boxed = ws.sandbox is not None and ws.sandbox.active_backend == "mxc" and extra_reach.get() != "outside"
    if boxed and _only_bash(command):
        return ("Error: nothing was run. Git Bash can't start in the Windows sandbox. Write it for cmd, in one line "
                "(powershell -Command \"...\" works too), or ask the user to run /sandbox auto.")
    if os.name == "nt" and not (ws.sandbox is not None and ws.sandbox.in_container) and not ((_wants_git_bash(command) or _goes_on(command)) and _find_git_bash()):
        line, no = _for_cmd(command)
        if no:
            return no

    ws.bg_counter += 1
    slug, note = _safe_slug(name), f"\n{hidden}" if (hidden := ego.show(command)) else ""
    task_id = f"bg-{ws.bg_counter}" + (f"-{slug}" if slug else "")
    if ws.sandbox is not None:
        try:
            prep = ws.sandbox.prepare(line, ws.root, kind="bash", ports=(ports := _ports(command)), **({"server": True} if boxed else {}))
        except SandboxUnavailable as exc:
            return f"Error: {exc}"
        popen_args, use_shell, env, holds = prep.args, prep.shell, prep.env, prep.holds
        if ports and ws.sandbox.in_container:
            note += ("\nIt runs in a container without a network, so nothing on this computer can reach its port. The user can allow it with /sandbox net on."
                    if not ws.sandbox.allow_network else
                    "\nIt runs in a container: the server must listen on 0.0.0.0 there. On this computer it is " + ", ".join(f"http://127.0.0.1:{p}" for p in ports))
    else:
        popen_args, use_shell, env, holds = line, True, None, None
    if use_shell and (_wants_git_bash(command) or os.name == "nt" and _goes_on(command)) and (git_bash := _find_git_bash()):
        popen_args, use_shell = [git_bash, "-c", _bash_paths(command)], False
    if re.search(r"\|\s*(?:tail|head)\b[^|;&]*$", command):
        note += "\nWith `| tail` or `| head` its output is only seen after it has ended. bash_status shows the last lines by itself: start a server without it."
    env, _ = _with_pytest_room(env)
    taken = processes.listening()
    for port in sorted(set(_ports(command)) & set(taken)):
        note += f"\nPort {port} is already in use by {processes.name_of(min(taken[port]))}, which is not yours: take another port, or your server can't be reached."
    spreads = _spreads(command, popen_args, use_shell)
    proc, job = processes.start(
        popen_args, shell=use_shell, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE, cwd=ws.root, env=env, text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    proc.swax_spreads = spreads
    task = BackgroundTask(task_id=task_id, name=slug or task_id, command=command,
                          proc=proc, started=time.time(), job=job, spreads=spreads, taken=taken, holds=holds)
    ws.bg_tasks[task_id] = task

    def pump():
        try:
            assert proc.stdout is not None
            for line in _read_lines(proc.stdout, task.partial):
                with task.lock:
                    task.lines.append(line)
                    task.total_lines += 1
        finally:
            task.settle()

    threading.Thread(target=pump, daemon=True, name=f"bg-reader-{task_id}").start()
    return f"Started background task {task_id} (PID {proc.pid}): {command}{note}"


def not_yours(ports, ws=None) -> str:
    """A line for the model when a port it asks belongs to somebody who had it before the model's own server started."""
    ws = ws or workspace.current()
    mine = [t for t in ws.bg_tasks.values() if t.running and t.taken is not None]
    asked = [p for p in ports if mine and all(p in t.taken for t in mine)]
    if not asked:
        return ""
    now = processes.listening()
    for port in asked:
        if old := now.get(port, set()) & mine[-1].taken[port]:
            return (f"Port {port} was already in use before you started {mine[-1].task_id}: {processes.name_of(min(old))} answers here, not your server. "
                    "Don't judge your work by this answer. Start your server on another free port. Don't end a program you did not start: ask the user")
    return ""


def who_answers(url: str, output: str) -> str:
    """The answer of a page or an address on this computer, and a warning when it is not the model's own server that gives it."""
    m = re.match(r"(?i)\s*(https?)?(?:://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::(\d{2,5}))?(?:[/?#]|\s*$)", url or "")
    note = not_yours([int(m[2] or (443 if (m[1] or "").lower() == "https" else 80))]) if m else ""
    return f"{output}\n[{note}]" if note else output


def _whose_code(command: str) -> str:
    """A pipe gives the code of its last part: `pytest | tail` ends with 0 also when tests fail."""
    last = re.search(r"\|\s*(tail|head|grep|tee|cat|sort|select-object|out-string)\b[^|;&]*$", command, re.I)
    return f" of `{last.group(1)}`, not of the command before it: read the output" if last else ""


async def wait_for_news(task_id: str, wait: int = 0) -> None:
    """Until the task ends, at most `wait` seconds. Without `wait`, a second look at a task that has said nothing new waits a little by
    itself: slow tests are not a reason to ask the model, or the user, every few seconds."""
    task: BackgroundTask | None = workspace.current().bg_tasks.get(task_id)
    if task is None:
        return
    said = (task.total_lines, task.partial[0])
    ask_end = wait > 0
    until = time.monotonic() + (min(int(wait), MOST_WAIT) if ask_end else QUIET_WAIT if task.told == said else 0)
    while task.running and time.monotonic() < until and (ask_end or (task.total_lines, task.partial[0]) == said):
        await asyncio.sleep(0.2)
    if ask_end and not task.running:
        await asyncio.sleep(0.2)              # its last lines
    task.told = (task.total_lines, task.partial[0])


def bash_status(task_id: str, tail_lines: int = 40) -> str:
    """Check a background task's status, exit code, elapsed time, and recent output lines."""
    ws = workspace.current()
    task: BackgroundTask | None = ws.bg_tasks.get(task_id)
    if task is None:
        known = ", ".join(ws.bg_tasks) or "(none)"
        return f"Error: unknown background task {task_id!r}. Known: {known}"
    tail = max(1, min(int(tail_lines), BG_LOG_LINES))
    with task.lock:
        recent = list(task.lines)[-tail:]
        total = task.total_lines
    waiting = task.partial[0]
    state = "running" if task.running else (
        f"killed (exit {task.exit_code})" if task.killed else f"exited (code {task.exit_code}{_whose_code(task.command)})")
    header = (f"[{task.task_id}] {state} · PID {task.proc.pid} · {task.elapsed():.1f}s · "
              f"{total} output line{'s' if total != 1 else ''}\n$ {task.command}")
    if waiting:
        recent, total = [*recent, waiting], total + 1
    if not recent:
        return header + "\n(no output yet)"
    prefix = f"… showing last {len(recent)} of {total} lines:\n" if total > len(recent) else ""
    return header + "\n" + prefix + "\n".join(recent)


def bash_input(task_id: str, text: str) -> str:
    """Write text to a running background process's stdin."""
    ws = workspace.current()
    task: BackgroundTask | None = ws.bg_tasks.get(task_id)
    if task is None:
        return f"Error: unknown background task {task_id!r}."
    if not task.running:
        return f"Error: task {task_id} is not running (exit code {task.exit_code})."
    if task.proc.stdin is None:
        return f"Error: task {task_id} has no stdin pipe."
    failed: list[Exception] = []

    def write():
        try:
            task.proc.stdin.write(text)
            task.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            failed.append(exc)

    writer = threading.Thread(target=write, daemon=True)     # a program that never reads would block us forever
    writer.start()
    writer.join(timeout=5)
    if writer.is_alive():
        return f"Error: {task_id} is not reading its input, so the text is stuck. Use bash_kill to stop it."
    if failed:
        return f"Error: could not write to {task_id}: {failed[0]}"
    return f"Sent {len(text)} char(s) to {task_id} stdin."


def bash_kill(task_id: str) -> str:
    """Terminate a background process and its child process tree."""
    ws = workspace.current()
    task: BackgroundTask | None = ws.bg_tasks.get(task_id)
    if task is None:
        return f"Error: unknown background task {task_id!r}."
    if not task.running:
        return f"Task {task_id} already exited. This is what it said:\n{bash_status(task_id)}"     # the model may not have seen it
    task.killed = True
    _kill_tree(task.proc, job=task.take_job())
    try:
        task.proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    task.finished_at = time.time()
    return f"Killed background task {task_id} (PID {task.proc.pid})."


def bash_list() -> str:
    """List all background tasks in this session."""
    ws = workspace.current()
    if not ws.bg_tasks:
        return "No background tasks in this session."
    rows = []
    for task in ws.bg_tasks.values():
        state = "running" if task.running else (f"killed" if task.killed else f"exit {task.exit_code}")
        rows.append(f"- {task.task_id} [{state}, PID {task.proc.pid}, {task.elapsed():.1f}s, "
                    f"{task.total_lines} lines]: {task.command[:100]}")
    return "\n".join(rows)


def kill_all_background(ws=None) -> int:
    """Terminate every running background task owned by `ws` (called when a session closes)."""
    ws = ws or workspace.current()
    killed = 0
    for task in list(ws.bg_tasks.values()):
        if task.running:
            task.killed = True
            _kill_tree(task.proc, job=task.take_job())
            killed += 1
    return killed


# ------------------------------------------------------- environment check ---

DEFAULT_BINARIES = ["git", "python", "uv", "node", "npm", "npx", "pwsh", "powershell", "rg", "docker", "gh"]


def env_check(binaries: list[str] | None = None) -> str:
    """Inspect OS, shell, workspace root, test Python interpreter, and CLI binaries / Python packages (no secrets)."""
    import importlib.util
    from swarm.tools.test_runner import detect_test_runner

    ws = workspace.current()
    targets = binaries if binaries else DEFAULT_BINARIES
    runner_kind, runner_cmd = detect_test_runner(ws.root)
    lines = [
        f"OS: {sys.platform} ({os.name})",
        f"Python (swax & default run_tests): {sys.version.split()[0]} ({sys.executable})",
        f"Detected test runner: {runner_kind} -> {' '.join(runner_cmd)}",
        f"Workspace root: {ws.root}",
        "Terminals:",
        *(f"  - {name}: {how}" for name, how in machine.terminals().items()),
        "Binaries / Python packages (in swax Python above):",
    ]
    for name in targets[:25]:
        found = machine.find_program(name)
        pkg = re.sub(r"[^A-Za-z0-9_]", "_", name.strip())
        has_pkg = bool(pkg and pkg.isidentifier() and importlib.util.find_spec(pkg) is not None)
        if found and has_pkg:
            lines.append(f"  - {name}: {found} (also Python package)")
        elif found:
            lines.append(f"  - {name}: {found}")
        elif has_pkg:
            lines.append(f"  - {name}: Python package installed (not a CLI binary)")
        else:
            lines.append(f"  - {name}: (not found)")
    return "\n".join(lines)


# -------------------------------------------------------- safe filesystem ---

def _size_str(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _inside_workspace(target: Path, ws: workspace.Workspace) -> bool:
    try:
        target.resolve().relative_to(ws.root.resolve())
        return True
    except (ValueError, OSError):
        return False


def list_dir(path: str = ".", depth: int = 2, show_hidden: bool = False) -> str:
    """Structured directory tree with file sizes (skips heavy cache/build folders)."""
    ws = workspace.current()
    root = ws.path(path)
    if not root.exists():
        return f"Error: path not found: {path}"
    if root.is_file():
        return file_info(path)
    max_depth = max(1, min(int(depth), 5))
    scratch_root = ws.scratch_root.resolve()
    lines = [f"{ws.rel(root) or '.'}/"]
    max_entries = 250
    shown = 0
    truncated = False

    def walk(folder: Path, prefix: str, level: int) -> None:
        nonlocal shown, truncated
        try:
            entries = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        visible = []
        for e in entries:
            if not show_hidden and e.name.startswith("."):
                continue
            if e.is_dir() and (e.name in SKIP_DIRS or e.resolve() == scratch_root):
                continue
            visible.append(e)
        for idx, entry in enumerate(visible):
            if shown >= max_entries:
                truncated = True
                return
            shown += 1
            is_last = idx == len(visible) - 1
            branch = "└── " if is_last else "├── "
            if entry.is_dir():
                lines.append(f"{prefix}{branch}{entry.name}/")
                if level < max_depth:
                    walk(entry, prefix + ("    " if is_last else "│   "), level + 1)
            else:
                try:
                    sz = _size_str(entry.stat().st_size)
                except OSError:
                    sz = "?"
                lines.append(f"{prefix}{branch}{entry.name}  ({sz})")

    walk(root, "", 1)
    if truncated:
        lines.append(f"… capped at {max_entries} entries; narrow `path` or reduce `depth`.")
    return "\n".join(lines)


def file_info(path: str) -> str:
    """Return file metadata (type, size, line count, binary check, modified time)."""
    ws = workspace.current()
    target = ws.path(path)
    if not target.exists():
        return f"Error: path not found: {path}"
    stat = target.stat()
    mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime))
    if target.is_dir():
        count = sum(1 for _ in target.iterdir())
        return f"{ws.rel(target)}/ · directory · {count} direct item(s) · modified {mtime}"
    is_binary = False
    line_count = None
    try:
        with open(target, "rb") as f:
            sample = f.read(4096)
            is_binary = b"\0" in sample
        if not is_binary and stat.st_size <= 5_000_000:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                line_count = sum(1 for _ in f)
    except OSError:
        pass
    kind = "binary" if is_binary else "text"
    lines_part = f" · {line_count} lines" if line_count is not None else ""
    return f"{ws.rel(target)} · {kind} · {_size_str(stat.st_size)}{lines_part} · modified {mtime}"


def read_file(file_path: str, offset: int | None = None, limit: int | None = None) -> str:
    """Read a file: text, Word, Excel, PowerPoint, PDF or SQLite. offset = first line (1-based), limit = number of lines.

    One read returns at most MAX_READ_BYTES, and without a limit at most
    MAX_READ_LINES lines, with a note saying how to read the rest.
    """
    target = workspace.current().path(file_path)
    if target.is_dir():
        return f"Error: {file_path} is a folder. Use list_dir to see what is in it."
    with open(target, "rb") as f:
        start_bytes = f.read(4096)
    utf16 = start_bytes.startswith((b"\xff\xfe", b"\xfe\xff"))        # what `>` writes in Windows PowerShell
    from swarm.context import documents
    made = ""
    if documents.is_document(target):
        try:
            made = documents.text(target)
        except ValueError as exc:
            return f"Error: {file_path}: {exc}"
    elif b"\0" in start_bytes and not utf16:
        if target.suffix.lower() in documents.OLD:
            return f"Error: {file_path}: swax can't read {target.suffix} files. Save it as {documents.OLD[target.suffix.lower()]} first."
        return f"Error: {file_path} is a binary file ({_size_str(target.stat().st_size)}), so it can't be shown as text."
    if made:
        text = made
    else:
        with shared_files.hold(target):             # not while another swax has written half of it
            with open(target, "r", encoding="utf-16" if utf16 else "utf-8", errors="replace") as file:
                text = file.read()
            shared_files.editor().saw(target)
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


_FROM_OUTSIDE = {"_", "ngettext", "get_ipython", "display", "reveal_type", "__class__"}      # put there by somebody else


def _unknown_names(tree: Any, name: str) -> str:
    """Names a Python file uses and nobody defines: often a function the model only thinks it has written."""
    try:
        from pyflakes import checker, messages as say
    except ImportError:                                 # an installation older than its code: /doctor says so
        return ""
    try:
        found = checker.Checker(tree, filename=name).messages
    except Exception:                                   # the edit is done and good; only the look at it failed
        return ""
    if any(isinstance(m, (say.ImportStarUsed, say.ImportStarUsage)) for m in found):
        return ""                                       # they may come from there
    wrong = [(m.lineno, m.message % m.message_args) for m in found if isinstance(m, (
        say.UndefinedName, say.UndefinedLocal, say.ReturnOutsideFunction, say.YieldOutsideFunction, say.BreakOutsideLoop,
        say.ContinueOutsideLoop)) and not (m.message_args and m.message_args[0] in _FROM_OUTSIDE)]
    if not wrong:
        return ""
    lines = [f"- line {line}: {text}" for line, text in sorted(wrong)[:8]] + ([f"- ... and {len(wrong) - 8} more"] if len(wrong) > 8 else [])
    return f"\n⚠ In {name}, define or import these, or correct the name:\n" + "\n".join(lines)


def _post_edit_syntax_check(path: Path, content: str) -> str:
    """Instant check of a file after editing: Python, JSON, YAML and TOML, and the ids a web page needs."""
    ext = path.suffix.lower()
    content = content.removeprefix("\ufeff")
    if ext == ".py":
        import ast
        try:
            tree = ast.parse(content, filename=str(path.name))
        except SyntaxError as exc:
            return (
                f"\n⚠ SYNTAX ERROR in {path.name} (line {exc.lineno}, col {exc.offset}): "
                f"{exc.msg} — fix this before running tests!"
            )
        except (ValueError, RecursionError):            # a null byte, or far too deep
            return ""
        return _unknown_names(tree, path.name)
    elif ext == ".json":
        import json as _json
        try:
            _json.loads(content)
        except _json.JSONDecodeError as exc:
            return (
                f"\n⚠ JSON SYNTAX ERROR in {path.name} (line {exc.lineno}, col {exc.colno}): "
                f"{exc.msg} — fix this before proceeding!"
            )
    elif ext in (".yml", ".yaml") and "{{" not in content and "{%" not in content and len(content) < 200_000:    # not a template
        import yaml
        try:
            for _ in yaml.parse(content):               # the form only: tags and several documents are fine
                pass
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            where = f" (line {mark.line + 1}, col {mark.column + 1})" if mark else ""
            return f"\n⚠ YAML SYNTAX ERROR in {path.name}{where}: {getattr(exc, 'problem', None) or exc} — fix this before proceeding!"
    elif ext == ".toml":
        import tomllib
        try:
            tomllib.loads(content.replace("\r\n", "\n"))
        except tomllib.TOMLDecodeError as exc:
            return f"\n⚠ TOML SYNTAX ERROR in {path.name}: {exc} — fix this before proceeding!"
    elif ext in (".html", ".htm", ".js", ".mjs"):
        from swarm.tools import page_ids
        try:
            return page_ids.missing(path)
        except (OSError, ValueError):                   # the edit is done; only the look at it failed
            return ""
    return ""


def _nearest_match_hint(content: str, needle: str) -> str:
    """Return the closest matching line number & snippet when str_replace/multi_edit misses."""
    import difflib

    needle_first = next((ln.strip() for ln in needle.splitlines() if ln.strip()), "")
    if not needle_first:
        return ""
    lines = content.splitlines()
    letters, seen = Counter(needle_first), set()
    best_ratio, best_idx = 0.0, -1
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s or s in seen:
            continue
        seen.add(s)
        # The ratio can't be higher than what the lengths, and then the letters, allow. That rules out
        # nearly every line without the slow comparison.
        both, need = len(needle_first) + len(s), max(best_ratio, 0.45)
        if 2.0 * min(len(needle_first), len(s)) / both < need or 2.0 * (letters & Counter(s)).total() / both < need:
            continue
        r = difflib.SequenceMatcher(None, needle_first, s).ratio()
        if r > best_ratio:
            best_ratio, best_idx = r, i
    if best_ratio >= 0.45 and best_idx >= 0:
        if best_ratio > 0.8 and (told := _what_differs(lines, best_idx, needle.splitlines())):
            return told
        lo = max(0, best_idx - 1)
        hi = min(len(lines), best_idx + 3)
        snippet = "\n".join(f"  L{k + 1}: {lines[k]}" for k in range(lo, hi))
        return f"\nClosest match around line {best_idx + 1} ({best_ratio:.0%}), by its first line:\n{snippet}"
    return ""


def _what_differs(lines: list[str], start: int, wanted: list[str]) -> str:
    """The places where a text that was not found differs from the file; "" if they have little in common."""
    import difflib

    while wanted and not wanted[0].strip():
        wanted = wanted[1:]
    if not 2 <= len(wanted) <= 300:             # comparing long texts of repeating lines takes minutes
        return ""
    first, words = lines[start].strip(), Counter(ln.strip() for ln in wanted)
    starts = [i for i, ln in enumerate(lines) if ln.strip() == first][:100]        # the same line may be there many times
    start = max(starts, key=lambda i: (Counter(ln.strip() for ln in lines[i:i + len(wanted)]) & words).total())
    there = lines[start:start + len(wanted) + 20]
    ops = difflib.SequenceMatcher(None, there, wanted, autojunk=False).get_opcodes()
    if ops[-1][0] in ("delete", "replace") and ops[-1][4] - ops[-1][3] < ops[-1][2] - ops[-1][1]:      # what comes after it in the file
        tag, i1, i2, j1, j2 = ops.pop()
        if j2 > j1:
            ops.append((tag, i1, i1 + (j2 - j1), j1, j2))
    same = sum(i2 - i1 for tag, i1, i2, _, _ in ops if tag == "equal")
    wrong = [op for op in ops if op[0] != "equal"]
    if not wrong or same * 2 < len(wanted):
        return ""
    out = [f"\nThe text at line {start + 1} is nearly the same: {same} of {len(wanted)} lines fit. The file has something else here:"]
    for _, i1, i2, j1, j2 in wrong[:4]:
        out.append(f"  line {start + i1 + 1}:")
        out += [f"    file: {ln[:200]!r}" for ln in there[i1:i2][:6]] or ["    file: (no such line)"]
        out += [f"    you:  {ln[:200]!r}" for ln in wanted[j1:j2][:6]] or ["    you:  (left out)"]
    if len(wrong) > 4:
        out.append(f"  and {len(wrong) - 4} more places")
    return "\n".join(out)


def _indent(line: str) -> str:
    return line[:len(line) - len(line.lstrip(" \t"))]


def _other_indent(there: list[str], old: list[str], new: str) -> str | None:
    """`new` with the indentation of the file, when `old` is the same text as `there` but moved in or out, or with spaces for tabs."""
    known: dict[str, str] = {}
    for a, b in zip(there, old):
        if a.strip() and known.setdefault(_indent(b), _indent(a)) != _indent(a):
            return None                         # not moved as one block
    moved = {(len(a) - len(b)) if not (a + b).strip(" ") else None for b, a in known.items()}
    shift = moved.pop() if len(moved) == 1 else None
    steps = {len(b) // len(a) for b, a in known.items() if a and not a.strip("\t") and not b.strip(" ") and len(b) % len(a) == 0 and b}
    unit = steps.pop() if len(steps) == 1 and all(a.strip("\t") == "" for a in known.values()) else 0
    out = []
    for line in new.split("\n"):
        have = _indent(line)
        if not line.strip():
            out.append("")
            continue
        if have in known:
            put = known[have]
        elif shift is not None and not have.strip(" ") and len(have) + shift >= 0:
            put = " " * (len(have) + shift)
        elif unit and not have.strip(" ") and len(have) % unit == 0:
            put = "\t" * (len(have) // unit)
        else:
            return None                         # a guess would break the file
        out.append(put + line[len(have):])
    return "\n".join(out)


def _fuzzy_line_replace(content: str, old: str, new: str) -> tuple[str | None, int]:
    """Fallback matcher: lines that are the same but for spaces at their end, or for the indentation of the whole block. Only when unique."""
    old_lines = old.splitlines()
    if not old_lines:
        return None, 0
    src_lines = content.splitlines(keepends=True)
    stripped_old = [ln.rstrip() for ln in old_lines]
    n = len(stripped_old)
    matches: list[int] = []
    for i in range(len(src_lines) - n + 1):
        window = [src_lines[i + k].rstrip("\r\n").rstrip() for k in range(n)]
        if window == stripped_old:
            matches.append(i)
    if not matches and len("".join(old.split())) >= 12:
        bare = [ln.strip() for ln in old_lines]
        first = next(k for k, ln in enumerate(bare) if ln)
        moved = [i for i in range(len(src_lines) - n + 1) if src_lines[i + first].strip() == bare[first] and [x.strip() for x in src_lines[i:i + n]] == bare]
        if len(moved) == 1 and (fitted := _other_indent([x.rstrip("\r\n") for x in src_lines[moved[0]:moved[0] + n]], old_lines, new)) is not None:
            matches, new = moved, fitted
    if len(matches) != 1:
        return None, len(matches)
    start = matches[0]
    had_trailing_nl = src_lines[start + n - 1].endswith("\n")
    replacement = new + ("\n" if had_trailing_nl and not new.endswith("\n") else "")
    rebuilt = "".join(src_lines[:start]) + replacement + "".join(src_lines[start + n:])
    return rebuilt, 1


def _read_for_edit(target: Path, path: str) -> str:
    try:
        return target.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not a UTF-8 text file, so editing it here would damage it") from None


def _with_line_endings(raw: str, edited: str) -> str:
    """The edited text (with \\n endings) in the line endings of the original file, even when it mixes them."""
    if "\r\n" not in raw:
        return edited
    before = raw.splitlines(keepends=True)
    if all(ln.endswith("\r\n") for ln in before[:-1]):
        return edited.replace("\n", "\r\n")
    old = [ln.replace("\r\n", "\n") for ln in before]
    new = edited.splitlines(keepends=True)
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    end = "\r\n" if raw.count("\r\n") * 2 > raw.count("\n") else "\n"
    middle = [ln.replace("\n", end) for ln in new[head:len(new) - tail]]
    if len(new) == len(old):        # lines were only changed: each keeps its own ending
        middle = [ln.replace("\n", "\r\n" if was.endswith("\r\n") else "\n")
                  for ln, was in zip(new[head:len(new) - tail], before[head:len(old) - tail], strict=True)]
    return "".join(before[:head] + middle + (before[len(before) - tail:] if tail else []))


def write_file(file_path: str, content: str) -> str:
    """Write content to a file (UTF-8), creating folders if needed, with instant syntax validation."""
    target = workspace.current().path(file_path)
    if target.is_dir():
        return f"Error: {file_path or 'the path'!r} is a folder."
    target.parent.mkdir(parents=True, exist_ok=True)
    with shared_files.hold(target):
        if others := shared_files.editor().unseen(target, whole=True):
            return (f"Error: {file_path} was not written: your text would undo what somebody else did there.\n{others}\n"
                    "Keep their change and add yours: use str_replace, or write the file again with both in it.")
        out = content
        if "\r" not in content and target.is_file():       # keep a Windows file's line endings
            was = target.read_bytes()
            if b"\r\n" in was and was.count(b"\r\n") == was.count(b"\n"):
                out = content.replace("\n", "\r\n")
        target.write_bytes(out.encode("utf-8"))
        shared_files.editor().wrote(target)
    warn = _post_edit_syntax_check(target, content)
    return f"Wrote {len(content)} characters to {file_path}{warn}"


def _clip_old(text: str) -> str:
    return text if len(text) <= 300 else text[:200] + f" … ({len(text)} characters)"


def _edit_held(target: Path, edit: Any) -> str:
    """One edit from reading to writing, with nobody between. What somebody else did to the file is told with it."""
    with shared_files.hold(target):
        others = shared_files.editor().unseen(target)
        return edit() + (f"\n[Somebody else changed this file since you last saw it. That is still in it, keep it:\n{others}]" if others else "")


def str_replace(path: str, old: str, new: str, allow_multi_edit: bool = False) -> str:
    """Swap text in a file (CRLF-safe, unique trailing-whitespace fallback, instant syntax check)."""
    target = workspace.current().path(path)
    return _edit_held(target, lambda: _str_replace(target, path, old, new, allow_multi_edit))


def _str_replace(target: Path, path: str, old: str, new: str, allow_multi_edit: bool) -> str:
    if not old:
        return "Error: `old` is empty. Give the text to replace, or use write_file for a whole file."
    raw = _read_for_edit(target, path)
    content = raw.replace("\r\n", "\n")
    old_norm = old.replace("\r\n", "\n")
    new_norm = new.replace("\r\n", "\n")

    hits = content.count(old_norm)
    used_fuzzy = False
    if hits == 0:
        fuzzy_res, fuzzy_hits = _fuzzy_line_replace(content, old_norm, new_norm)
        if fuzzy_res is not None and fuzzy_hits == 1:
            content = fuzzy_res
            used_fuzzy = True
        elif fuzzy_hits > 1:
            return f"Error: '{_clip_old(old)}' matched {fuzzy_hits} times (trailing-whitespace match). Include more surrounding context."
        else:
            hint = _nearest_match_hint(content, old_norm)
            return f"Error: '{_clip_old(old)}' not found in {path}{hint}"
    elif hits > 1 and not allow_multi_edit:
        at = [str(content.count("\n", 0, m.start()) + 1) for m in re.finditer(re.escape(old_norm), content)][:8]
        return (f"Error: '{_clip_old(old)}' found multiple times in {path}, at lines {', '.join(at)}. Add the lines around the one you mean, so that it is there only once, "
                "or use allow_multi_edit=True to replace all occurrences.")
    else:
        content = content.replace(old_norm, new_norm)

    out_bytes = _with_line_endings(raw, content).encode("utf-8")
    target.write_bytes(out_bytes)
    shared_files.editor().wrote(target)
    warn = _post_edit_syntax_check(target, content)
    note = " (matched although the spaces at the start or end of the lines were different; the file's own indentation was kept)" if used_fuzzy else ""
    if len(old) <= 80 and len(new) <= 80:
        return f"Replaced '{old}' with '{new}' in {path}{note}{warn}"
    return (f"Replaced {len(old)} chars ({old.count(chr(10)) + 1} lines) with "
            f"{len(new)} chars ({new.count(chr(10)) + 1} lines) in {path}{note}{warn}")


def multi_edit(path: str, edits: list[dict[str, Any]]) -> str:
    """Apply multiple {old, new} replacements to one file atomically (CRLF-safe + syntax check)."""
    if not edits:
        return "Error: edits list is empty."
    target = workspace.current().path(path)
    return _edit_held(target, lambda: _multi_edit(target, path, edits))


def _multi_edit(target: Path, path: str, edits: list[dict[str, Any]]) -> str:
    raw = _read_for_edit(target, path)
    original = raw.replace("\r\n", "\n")

    updated = original
    errors: list[str] = []
    for idx, item in enumerate(edits, 1):
        old = item.get("old")
        new = item.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            errors.append(f"edit #{idx}: requires non-empty string 'old' and string 'new'")
            continue
        old_norm = old.replace("\r\n", "\n")
        new_norm = new.replace("\r\n", "\n")
        allow_all = bool(item.get("allow_multi_edit", False))
        hits = updated.count(old_norm)
        if hits == 0:
            fuzzy_res, fuzzy_hits = _fuzzy_line_replace(updated, old_norm, new_norm)
            if fuzzy_res is not None and fuzzy_hits == 1:
                updated = fuzzy_res
            else:
                hint = _nearest_match_hint(updated, old_norm)
                errors.append(f"edit #{idx}: text not found ({old[:60]!r}){hint}")
        elif hits > 1 and not allow_all:
            errors.append(f"edit #{idx}: matched {hits} times (make it unique or set allow_multi_edit=True)")
        else:
            updated = updated.replace(old_norm, new_norm)

    if errors:
        return "Error: no edits applied:\n" + "\n".join(f"- {e}" for e in errors)
    out_bytes = _with_line_endings(raw, updated).encode("utf-8")
    target.write_bytes(out_bytes)
    shared_files.editor().wrote(target)
    warn = _post_edit_syntax_check(target, updated)
    return f"Applied {len(edits)} atomic edit(s) to {path}.{warn}"


def planned_edit(ws, tool: str, args: dict[str, Any]) -> tuple[Path, str | None, str] | None:
    """What an edit tool would do, without doing it: (file, text now or None if new, text after).

    None when it can't be shown: another tool, a folder, a binary file, or an edit that won't apply.
    """
    path = str(args.get("file_path") if tool == "write_file" else args.get("path") or "")
    if tool not in ("write_file", "str_replace", "multi_edit", "delete_path") or not path:
        return None
    try:
        target = ws.path(path)
        if target.is_dir():
            return None
        now = target.read_bytes().decode("utf-8").replace("\r\n", "\n") if target.is_file() else None
    except (OSError, ValueError):
        return None
    if tool == "write_file":
        return target, now, str(args.get("content") or "").replace("\r\n", "\n")
    if now is None:
        return None
    if tool == "delete_path":
        return target, now, ""
    edits = args.get("edits") if tool == "multi_edit" else [args]
    after = now
    for item in edits if isinstance(edits, list) else []:
        old, new = (item.get("old"), item.get("new")) if isinstance(item, dict) else (None, None)
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            return None
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        hits = after.count(old)
        if hits == 0:
            fuzzy, n = _fuzzy_line_replace(after, old, new)
            if fuzzy is None or n != 1:
                return None
            after = fuzzy
        elif hits > 1 and not item.get("allow_multi_edit"):
            return None
        else:
            after = after.replace(old, new)
    return target, now, after


def move_path(src: str, dst: str) -> str:
    """Move or rename a file or folder inside the workspace."""
    ws = workspace.current()
    source = ws.path(src)
    dest = ws.path(dst)
    with shared_files.hold(source, dest, dest / source.name):
        return _move_path(ws, source, dest, src)


def _move_path(ws, source: Path, dest: Path, src: str) -> str:
    if not source.exists():
        return f"Error: source not found: {src}"
    if not _inside_workspace(source, ws) or not _inside_workspace(dest, ws):
        return "Error: move_path only operates inside the session workspace root."
    if source.resolve() == ws.root.resolve():
        return "Error: refusing to move the workspace root."
    if dest.is_dir() and not dest.samefile(source):
        dest = dest / source.name                           # like mv: into the folder
    if os.path.lexists(dest) and not (dest.exists() and dest.samefile(source)):
        return f"Error: {ws.rel(dest)} already exists. Delete it first if you want to replace it."
    dest.parent.mkdir(parents=True, exist_ok=True)
    others = shared_files.editor().unseen(source)
    shutil.move(str(source), str(dest))
    shared_files.editor().wrote(source, dest)
    if others:
        return f"Moved {ws.rel(source)} -> {ws.rel(dest)}\n[Somebody else changed this file since you last saw it:\n{others}]"
    return f"Moved {ws.rel(source)} -> {ws.rel(dest)}"


def delete_path(path: str, recursive: bool = False) -> str:
    """Safely delete a file or folder strictly inside the session's workspace root."""
    ws = workspace.current()
    target = ws.path(path)
    with shared_files.hold(target):
        said = _delete_path(ws, target, path, recursive)
        if said.startswith("Deleted"):
            shared_files.editor().wrote(target)
        return said


def _delete_path(ws, target: Path, path: str, recursive: bool) -> str:
    try:
        is_link = bool(os.readlink(target))                 # also a Windows junction, on every Python version
    except (OSError, ValueError):
        is_link = False
    if not target.exists() and not is_link:
        return f"Error: path not found: {path}"
    if is_link:                                             # remove the link, never what it points to
        if not _inside_workspace(target.parent, ws):
            return "Error: refusing to delete a path outside the workspace."
        if os.name == "nt":
            if target.is_dir():
                target.rmdir()
            else:
                try:
                    target.unlink()
                except PermissionError:
                    target.rmdir()  # broken directory symlink or NTFS junction on Windows
        else:
            target.unlink()
        return f"Deleted link {path}"
    resolved = target.resolve()
    root = ws.root.resolve()
    if resolved == root or not _inside_workspace(resolved, ws):
        return "Error: refusing to delete the workspace root or a path outside the workspace."
    if resolved.is_dir():
        if not recursive:
            try:
                resolved.rmdir()
            except OSError:
                return f"Error: folder {path} is not empty. Pass recursive=True to delete its contents."
            return f"Deleted empty folder {ws.rel(resolved)}"
        if others := shared_files.editor().unseen(resolved, whole=True):
            return f"Error: {path} was not deleted: somebody else works in it.\n{others}\nLook at it first, and ask the user if you are not sure."
        shutil.rmtree(resolved)
        return f"Deleted folder {ws.rel(resolved)} recursively."
    if others := shared_files.editor().unseen(resolved, whole=True):
        return f"Error: {path} was not deleted: somebody else changed it since you last saw it.\n{others}\nIf it must still go, delete it again."
    resolved.unlink()
    return f"Deleted file {ws.rel(resolved)}"
