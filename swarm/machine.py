"""What this PC has: terminals, programs and Docker, so the agent picks the right one the first time.

    facts()               one block for the system prompt: terminals and programs, found once per run
    right_terminal()      before a command runs: is it written for another terminal than the one it was given to?
    wrong_shell_hint()    a command failed because it was written for another terminal: which one to use
    pytest_room()         pytest's own temp folder is locked: another one for it
    suggest_image()       a container image that suits the project
    start_docker()        start Docker; only ever called after the user said yes
    offer_more()          a command needs more than the Windows sandbox gives: ask the user for this one command
    offer_docker()        the agent needs the Docker sandbox and Docker is off: ask the user, start it, wait
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

PROGRAMS = ("git", "gh", "rg", "python", "python3", "uv", "node", "npm", "pnpm", "yarn", "bun", "deno", "go", "cargo", "java",
            "mvn", "dotnet", "php", "ruby", "make", "cmake", "gcc", "docker")
START_SECONDS = 180


def find_program(name: str) -> str | None:
    """Like shutil.which, without Windows' empty python.exe that only opens the Store."""
    path = shutil.which(name)
    if path and os.name == "nt" and "windowsapps" in path.lower():
        try:
            if name.startswith("python") and os.path.getsize(path) == 0:
                return None
        except OSError:
            return None
    return path


def _on_path() -> set[str]:
    """Every program name on the PATH, from one look into each folder: much faster than asking for each name."""
    endings = tuple(e.lower() for e in os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";") if e) if os.name == "nt" else ()
    names = set()
    for folder in dict.fromkeys(os.environ.get("PATH", "").split(os.pathsep)):
        try:
            entries = os.listdir(folder) if folder else []
        except OSError:
            continue
        for name in entries:
            if not endings:
                names.add(name)
            elif name.lower().endswith(endings):
                names.add(name.rpartition(".")[0].lower())
    return names


def terminals() -> dict[str, str]:
    """{what it is: how the agent reaches it} for the terminals installed here."""
    from swarm.tools.local import _find_git_bash
    found = {}
    if os.name == "nt":
        if _find_git_bash():
            found["Git Bash"] = "`bash` tool; Unix-style commands go there by themselves, or pass shell=\"bash\""
        found["cmd.exe"] = "`bash` tool, for everything else, or pass shell=\"cmd\""
    else:
        found["sh"] = "`bash` tool"
    if shutil.which("pwsh"):
        found["PowerShell 7"] = "`powershell` tool"
    elif shutil.which("powershell"):
        found["Windows PowerShell 5.1"] = "`powershell` tool; it has no && or ||, use ; there"
    if os.name == "nt" and shutil.which("wsl"):
        found["WSL"] = "a separate Linux with its own programs: use it only when the user asks for it"
    return found


@lru_cache(maxsize=1)
def facts() -> str:
    there = _on_path()
    have = [p for p in PROGRAMS if p in there and (not p.startswith("python") or find_program(p))]
    if "python" in have and "python3" in have:
        have.remove("python3")
    missing = [p for p in ("git", "python", "node", "docker") if p not in have and f"{p}3" not in have]
    lines = [f"  - {name}: {how}" for name, how in terminals().items()]
    if not any("PowerShell" in line for line in lines):
        lines.append("  - PowerShell is not installed: don't use the `powershell` tool")
    return ("- Terminals on this PC (in a container sandbox only the container's own programs exist):\n" + "\n".join(lines)
            + which_one()
            + f"\n- Programs on this PC: {', '.join(have) or 'none of the usual ones'}."
            + (f" Not installed: {', '.join(missing)}." if missing else ""))


def which_one() -> str:
    """The rule for choosing, when there is a choice."""
    if os.name != "nt" or not (shutil.which("pwsh") or shutil.which("powershell")):
        return ""
    return ("\n- Which one: `bash` for git, uv, python, node, tests, builds, and anything with && or grep, head, tail. `powershell` "
            "for Windows itself: services, processes, the registry, permissions (Get-Acl), $env:NAME, .ps1 files, objects "
            "passed through a pipe. Write each command in the language of the tool you give it to.")


# --------------------------------------------------------------- wrong terminal ---

_UNIX = {"ls", "cat", "grep", "sed", "awk", "head", "tail", "wc", "touch", "which", "find", "export", "source", "chmod", "ln",
         "xargs", "cut", "tr", "uniq", "tee", "diff", "sleep", "uname", "basename", "dirname", "seq", "printf", "mv", "cp", "rm"}
_CMD = {"dir", "copy", "xcopy", "del", "type", "ren", "move", "md", "rd", "cls", "ver", "vol", "assoc", "where"}
_CMDLET = re.compile(r"^[A-Za-z]+-[A-Z][A-Za-z]+$")
_NOT_FOUND = (
    re.compile(r"'([^'\n]+)' is not recognized as an internal or external command"),            # cmd.exe
    re.compile(r"(?m)(?:^|: )([\w.+-]+): command not found\s*$"),                                # bash
    re.compile(r"(?m)^\S*sh: \d+: ([\w.+-]+): not found\s*$"),                                   # sh on Debian, Ubuntu
    re.compile(r"The term '([^'\n]+)' is not\s+recognized"),                                     # PowerShell
)


_VERBS = ("Add|Clear|Compare|Compress|Convert|ConvertFrom|ConvertTo|Copy|Disable|Enable|Expand|Export|Find|ForEach|Format|Get|Group|"
          "Import|Install|Invoke|Join|Measure|Move|New|Out|Pop|Push|Read|Register|Remove|Rename|Resolve|Restart|Resume|Select|Set|"
          "Show|Sort|Split|Start|Stop|Suspend|Tee|Test|Uninstall|Unregister|Update|Wait|Where|Write")
_PS_COMMAND = re.compile(rf"(?:{_VERBS})-[A-Z][A-Za-z]+")
_QUOTED = re.compile(r"@'.*?\n'@|@\".*?\n\"@|'[^']*'|\"(?:[^\"\\]|\\.)*\"", re.S)
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?(?:\n\s*\2(?=\s|$)|\Z)", re.S)
_NOT_IN_POWERSHELL = {"grep", "sed", "awk", "head", "tail", "wc", "touch", "which", "xargs", "chmod", "uname", "export", "source"}


def _first_words(code: str) -> list[str]:
    """The name of each command in a line of commands."""
    parts = re.split(r"[;|&\n(){}]+", code)
    return [words[0] for part in parts if (words := part.split()) and words[1:2] != ["="]]


def right_terminal(tool: str, command: str, shell: str = "auto") -> str:
    """Why `command` belongs in another terminal than `tool`, or "" to run it. Asked before anything runs.

    Only what surely fails is stopped. Text in quotes is left out: `git commit -m "Get-Item && x"` is fine anywhere.
    """
    if os.name != "nt" or not (shutil.which("pwsh") or shutil.which("powershell")):
        return ""                               # one terminal: nothing to choose
    code = _QUOTED.sub("''", command if tool == "powershell" else _HEREDOC.sub(r"<<\2\3", command))
    code = re.sub(r"(?m)(^|\s)#.*$", r"\1", code)
    names = _first_words(code)
    if tool != "powershell":
        name = next((n for n in names if _PS_COMMAND.fullmatch(n) and not shutil.which(n)), "")
        if not name and re.search(r"(?:^|[;\n])\s*&\s+\S", code):
            name = "`& program`"
        if not name and shell != "cmd" and (m := re.search(r"\$env:\w+", code)):
            name = m[0]
        return f"{name} is PowerShell. Send this to the `powershell` tool." if name else ""
    if "Git Bash" not in terminals():
        return ""
    why = next((n for n in names if n in _NOT_IN_POWERSHELL and not shutil.which(n)
                and not re.search(rf"\bfunction\s+{n}\b|\b(?:Set|New)-Alias\b.*\b{n}\b", code)), "")
    if not why and not shutil.which("pwsh") and (m := re.search(r"&&|\|\|", code)):
        why = m[0]
    if not why and (m := re.search(r"\d?>\s*/dev/null|<<-?\s*(?=\w|'')|\bif\s+\[\[?\s|\bfor\s+\w+\s+in\s|\brm\s+-(?:rf|fr)\b", code)):
        why = m[0].strip()
    return f"`{why}` does not work in this PowerShell. Send this to the `bash` tool, or write it in PowerShell." if why else ""


def _root() -> Path:
    from swarm import workspace
    return Path(workspace.current().root)


def wrong_shell_hint(ran: str, output: str) -> str:
    """`ran` is "cmd", "bash" or "powershell". "" when nothing about the terminal went wrong.

    Only advice: the command is never sent again by itself, because its first half may already have run.
    """
    powershell = bool(shutil.which("pwsh") or shutil.which("powershell"))
    unix = os.name != "nt" or "Git Bash" in terminals()
    if ran == "powershell" and re.search(r"token '(?:&&|\|\|)' is not a valid statement separator", output):
        return "This PowerShell has no && or ||. Separate the commands with ; or use the `bash` tool."
    name = next((m[1].strip() for p in _NOT_FOUND if (m := p.search(output))), "")
    if not name:
        return ""
    if _CMDLET.match(name) and ran != "powershell":
        return f"{name} is a PowerShell command: use the `powershell` tool." if powershell else \
            f"{name} is a PowerShell command, and PowerShell is not installed on this PC."
    if name.lower() in _UNIX and ran != "bash" and unix:
        return f"{name} is a Unix command: use the `bash` tool" + (' with shell="bash".' if os.name == "nt" else ".")
    if os.name == "nt" and name.lower() in _CMD and ran != "cmd":
        return f'{name} is a cmd.exe command: use the `bash` tool with shell="cmd".'
    if re.fullmatch(r"[\w.+-]+", name) and any((_root() / (name + end)).is_file() for end in ("", ".exe", ".bat", ".cmd", ".sh")):
        return f"{name} lies in this folder, and is only started with its path: " + (f".\\{name}" if ran in ("cmd", "powershell") and os.name == "nt" else f"./{name}")
    if re.fullmatch(r"[\w.+-]+", name) and not find_program(name):
        return f"{name} is not installed on this PC, or not on its PATH. Another terminal won't have it either."
    return ""


# ------------------------------------------------------------- pytest's temp folder ---

def pytest_room() -> tuple[dict[str, str], str]:
    """({variable for pytest: another folder}, what to tell) when pytest's own temp folder is locked, else ({}, "").

    Tests that once ran as administrator leave a folder only administrators can open. From then on every test that
    asks for a temp folder fails with "Access is denied", and no change to the code can help.
    """
    if os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return {}, ""                           # the user has chosen one
    import getpass
    try:
        user = getpass.getuser()
    except Exception:                           # what pytest does too
        user = "unknown"
    temp = Path(tempfile.gettempdir())
    folder = temp / f"pytest-of-{user}"
    try:
        with os.scandir(folder):
            return {}, ""
    except PermissionError:
        pass
    except OSError:                             # not there yet: pytest makes it
        return {}, ""
    other = temp / f"swax-pytest-{user}"
    try:
        other.mkdir(exist_ok=True)
        with os.scandir(other):
            pass
    except OSError:
        return {}, ""
    return {"PYTEST_DEBUG_TEMPROOT": str(other)}, (
        f"This account can't open pytest's temp folder {folder}, probably because tests once ran as administrator. That is not "
        f"a bug in the project: don't change code for it. swax let pytest use {other} instead. To repair it, the user can "
        "delete the locked folder from a terminal run as administrator.")


# -------------------------------------------------------------- container image ---

IMAGES = (              # official images; these five also bring git
    (("package.json",), "node:22", (".js", ".ts", ".jsx", ".tsx", ".mjs", ".vue")),
    (("pyproject.toml", "requirements.txt", "setup.py", "Pipfile"), "python:3.12", (".py",)),
    (("go.mod",), "golang:1", (".go",)),
    (("Cargo.toml",), "rust:1", (".rs",)),
    (("Gemfile",), "ruby:3", (".rb",)),
)
_PART = r"[a-z0-9]+(?:(?:\.|__?|-+)[a-z0-9]+)*"                 # as Docker has it: no capitals, and a sign only between two letters
IMAGE_NAME = re.compile(rf"(?:[a-zA-Z0-9][a-zA-Z0-9.-]*(?::[0-9]+)?/)?{_PART}(?:/{_PART})*(?::[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,127}})?(?:@sha256:[a-f0-9]{{64}})?")


def valid_image(name: str) -> bool:
    return bool(IMAGE_NAME.fullmatch(name))


def suggest_image(root: str | Path) -> tuple[str, str]:
    """(image, why) for the project in `root`, or ("", "")."""
    root = Path(root)
    for file in (root / ".devcontainer" / "devcontainer.json", root / ".devcontainer.json"):
        try:                                    # the project's own choice; the file may hold comments
            found = re.search(r'^\s*[{,]?\s*"image"\s*:\s*"([^"]+)"', file.read_text(encoding="utf-8"), re.M)
        except (OSError, UnicodeDecodeError):
            continue
        if found and valid_image(found[1]):
            return found[1], f"named in {file.name}"
    hits = [(image, hit, kinds) for files, image, kinds in IMAGES
            if (hit := next((f for f in files if (root / f).is_file()), ""))]
    if len(hits) > 1:                           # e.g. a Python project with a small package.json: what is it mostly?
        count = dict.fromkeys(hits, 0)
        for _, _, names in _walk(root):
            for hit in hits:
                count[hit] += sum(n.endswith(hit[2]) for n in names)
        hits.sort(key=lambda hit: -count[hit])
    return (hits[0][0], f"the project has {hits[0][1]}") if hits else ("", "")


def _walk(root: Path, depth: int = 3):
    from swarm.tools.search import SKIP_DIRS
    for folder, folders, names in os.walk(root):
        folders[:] = [] if len(Path(folder).relative_to(root).parts) >= depth else \
            [f for f in folders if f not in SKIP_DIRS and not f.startswith(".")]
        yield folder, folders, names


# ---------------------------------------------------------------- starting Docker ---

def docker_state(timeout: float = 5) -> tuple[bool, str]:
    """(running, detail)"""
    from swarm.security.sandbox import _docker_daemon_info
    ready, detail, _, _ = _docker_daemon_info(timeout=timeout, force=True)     # now, not what it was up to 30 seconds ago
    return ready, detail


def start_docker(*, run_fn=subprocess.run, popen=subprocess.Popen, platform: str = sys.platform) -> str:
    """Ask Docker to start, without waiting. Returns "" or why it can't be started from here."""
    docker = shutil.which("docker")
    if not docker:
        return "Docker is not installed. Get it from https://docs.docker.com/get-docker/"
    if os.environ.get("DOCKER_HOST"):
        return "DOCKER_HOST points to another Docker, which swax can't start."
    try:                                        # Docker Desktop 4.37 and later, on every system
        done = run_fn([docker, "desktop", "start", "--detach"], capture_output=True, text=True,
                      stdin=subprocess.DEVNULL, timeout=60)
        if done.returncode == 0:
            return ""
    except (OSError, subprocess.TimeoutExpired):
        pass
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        if platform.startswith("win"):
            app = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "Docker Desktop.exe"
            if app.is_file():
                popen([str(app)], **quiet)
                return ""
        elif platform == "darwin":
            if run_fn(["open", "-a", "Docker"], capture_output=True, timeout=30).returncode == 0:
                return ""
        else:
            return "On Linux the Docker service needs your password. Run this yourself: sudo systemctl start docker"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "Docker Desktop was not found. Start it yourself, then try again."


def wait_for_docker(seconds: float = START_SECONDS, *, state=None, pause: float = 2) -> bool:
    state = state or docker_state               # looked up now, so a test can replace it
    end = time.monotonic() + seconds
    while not (ready := state()[0]) and time.monotonic() < end:
        time.sleep(pause)
    return ready


WARNING = "Containers set to restart by themselves start too, with everything they publish. Docker also uses a lot of memory."


_SIGNED_IN = re.compile(r"(?:^|[;&|(\n]\s*)(?:git\b[^;&|\n]*?\s(?:push|pull|fetch|clone|ls-remote|submodule\s+update)\b|gh\s+\w)")
_DOWNLOADS = re.compile(r"(?i)(?:^|[;&|(\n]\s*)(?:\S*[\\/])?(?:(?:npm|pnpm|yarn|bun)(?:\.cmd)?\s+(?:i|install|ci|add|up|update|upgrade|create|init|exec|dlx|audit|view|outdated|publish)\b|yarn\s*(?:$|[;&|\n])|npx\b"
                        r"|(?:\S*python\S*\s+-m\s+)?pip3?(?:\.exe)?\s+(?:install|download)\b|uvx\b|uv\s+(?:sync|add|lock|tool|pip\s+(?:install|sync|compile))\b|poetry\s+(?:install|add|update|lock)\b"
                        r"|cargo\s+(?:add|install|fetch|update)\b|go\s+(?:get|install|mod\s+(?:download|tidy))\b|dotnet\s+(?:restore|add)\b|composer\s+(?:install|require|update)\b)")
_ASKS_A_SITE = re.compile(r"(?i)\b(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^;|\n]*?https?://(?!localhost|127\.|\[::1\])")


def needs_more(tool: str, command: str, shell: str = "auto") -> tuple[str, str]:
    """What a command needs that the Windows sandbox (mxc) does not give: ("outside" | "net" | "", why)."""
    if tool == "bash" and shell == "bash":
        return "outside", "Git Bash can't start in the Windows sandbox"
    code = _QUOTED.sub("''", command)
    if _SIGNED_IN.search(code):
        return "outside", "it needs your sign-in, which the Windows sandbox hides from commands"
    if _DOWNLOADS.search(code) or _ASKS_A_SITE.search(command):
        return "net", "it needs the network, which the Windows sandbox blocks"
    return "", ""


async def offer_more(tool: str, args: dict, sandbox, permissions, emit: Callable[[str, dict], None]) -> str:
    """A command in the Windows sandbox that needs more than it gives: ask for this one command. With full access it is not asked,
    but shown. Returns why nothing may run, or "". What was allowed stands in `sandbox.extra_reach` for this task."""
    from swarm.security.sandbox import extra_reach
    extra_reach.set("")
    if sandbox is None or sandbox.mode != "mxc" or permissions is None:
        return ""
    command = str(args.get("script") or args.get("command") or "")
    kind, why = needs_more(tool, command, str(args.get("shell") or "auto"))
    if not kind or kind == "net" and sandbox.allow_network:
        return ""
    does = "outside the sandbox" if kind == "outside" else "with the network, still in the sandbox"
    if permissions.mode == "yolo" or kind in sandbox.may:
        emit("went_on", {"text": f"This command runs {does}: {why}."})
    else:
        if permissions.prompter is None:
            return f"Error: nothing was run. {why[0].upper()}{why[1:]}, and nobody is here to allow it."
        from swarm.security.permissions import PermissionRequest, ToolAssessment
        answer = await permissions.prompter.ask_permission(PermissionRequest(
            req_id=uuid.uuid4().hex[:10], tool="leave_sandbox" if kind == "outside" else "sandbox_network", args={"command": command},
            assessment=ToolAssessment("leave_sandbox" if kind == "outside" else "sandbox_network", "exec", command,
                                      kind, "commands that need the network, in this chat", once=kind == "outside", question=f"Run this {does}?",
                                      note=f"{why[0].upper()}{why[1:]}.",
                                      dangerous_reason="it can then reach all your files and the network" if kind == "outside" else ""),
            reason=f"{why[0].upper()}{why[1:]}."))
        if answer.action not in ("allow_once", "allow_session", "allow_always", "always_ask"):
            return (f"Error: nothing was run. The user said no to running it {does}. Don't try it another way: go on without it, or ask the user."
                    + (f" They said: {answer.reason}" if answer.reason else ""))
        if kind == "net" and answer.action in ("allow_session", "allow_always"):
            sandbox.may.add(kind)
    extra_reach.set(kind)
    return ""


async def offer_docker(sandbox, permissions, emit: Callable[[str, dict], None]) -> None:
    """The user chose the Docker sandbox and Docker is off: ask once whether to start it, and wait for it.

    With full access it is started without asking. After a no, the command is refused as before.
    """
    if sandbox is None or sandbox.mode not in ("docker", "gvisor") or permissions is None or permissions.prompter is None:
        return
    if sandbox.docker_lock is None:
        sandbox.docker_lock = asyncio.Lock()    # two agents: one question
    async with sandbox.docker_lock:
        if sandbox.docker_ready or sandbox.docker_refused:
            return
        await asyncio.to_thread(sandbox.refresh, force=True)
        if sandbox.docker_ready or not sandbox.docker_installed:
            return
        from swarm.security.permissions import PermissionDecision, PermissionRequest, ToolAssessment
        answer = PermissionDecision("allow_once") if permissions.mode == "yolo" else await permissions.prompter.ask_permission(PermissionRequest(
            req_id=uuid.uuid4().hex[:10], tool="start_docker", args={},
            assessment=ToolAssessment("start_docker", "exec", f"Start Docker now?\n\n{WARNING}", "start_docker", "start_docker",
                                      dangerous_reason="starts Docker and its containers"),
            reason="Your sandbox is Docker, and Docker is off."))
        if answer.action not in ("allow_once", "allow_session", "allow_always", "always_ask"):
            sandbox.docker_refused = True
            return
        emit("docker_starting", {})
        problem = await asyncio.to_thread(start_docker)
        end = time.monotonic() + START_SECONDS
        while not problem and time.monotonic() < end:   # /stop can end this wait
            if (await asyncio.to_thread(docker_state))[0]:
                await asyncio.to_thread(sandbox.refresh, force=True)
                break
            await asyncio.sleep(2)
        if not sandbox.docker_ready:
            problem = problem or f"Docker did not get ready within {START_SECONDS // 60} minutes."
        emit("docker_started", {"ok": not problem, "problem": problem})
