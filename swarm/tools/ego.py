"""The window of ego lite, the browser that the ego-browser skill works in.

When `ego-browser nodejs` finds no ego lite running, it starts one as a service whose windows are all hidden: the work goes on where nobody
can see it. The browser is the user's own, with their logins, so swax opens it the normal way first. One that runs hidden gets a window by
that too, and goes on with what it does. Only Windows: there is no ego lite for Linux, and on a Mac this was not tried.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time

_WORKS = re.compile(r"""(?<![\w.-])ego-browser(?:\.exe)?["']?(?:\s+--[\w-]+(?:=\S+)?)*\s+nodejs\b""", re.IGNORECASE)
WAIT = 8.0              # seconds, twice; a cold start of a browser can take a while
_one = threading.Lock()


def works_in_it(command: str) -> bool:
    return _WORKS.search(command or "") is not None


def program() -> str:
    """Where Windows says that ego lite is. Never looked for in the project."""
    if os.name != "nt":
        return ""
    import winreg
    for place in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            path = winreg.QueryValue(place, r"Software\Microsoft\Windows\CurrentVersion\App Paths\ego.exe").strip('"')
        except OSError:
            continue
        if os.path.isabs(path) and os.path.isfile(path):
            return path
    return ""


def _state(program: str) -> str:
    """"" not running, "hidden", or "seen": it has a window that the user can get at. A minimized one counts, that was the user."""
    import ctypes as C
    from ctypes import wintypes as W
    user, kernel = C.WinDLL("user32"), C.WinDLL("kernel32")
    kernel.OpenProcess.restype, kernel.OpenProcess.argtypes = W.HANDLE, (W.DWORD, W.BOOL, W.DWORD)
    kernel.CloseHandle.argtypes = (W.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD))
    user.GetWindowThreadProcessId.argtypes = (W.HWND, C.POINTER(W.DWORD))
    user.IsWindowVisible.argtypes = user.GetWindowTextLengthW.argtypes = (W.HWND,)
    each = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    user.EnumWindows.argtypes = (each, W.LPARAM)
    whose: dict[int, bool] = {}
    found: set[str] = set()

    def is_ego(pid: int) -> bool:
        process = kernel.OpenProcess(0x1000, False, pid)
        if not process:
            return False
        try:
            name, size = C.create_unicode_buffer(1024), W.DWORD(1024)
            return bool(kernel.QueryFullProcessImageNameW(process, 0, name, C.byref(size))) and os.path.normcase(name.value) == os.path.normcase(program)
        finally:
            kernel.CloseHandle(process)

    def look(window, _):
        pid = W.DWORD()
        user.GetWindowThreadProcessId(window, C.byref(pid))
        if pid.value not in whose:
            whose[pid.value] = is_ego(pid.value)
        if whose[pid.value]:
            found.add("seen" if user.IsWindowVisible(window) and user.GetWindowTextLengthW(window) else "hidden")
        return "seen" not in found
    user.EnumWindows(each(look), 0)
    return max(found, default="")               # "seen" comes after "hidden"


def _open(program: str, *, by_explorer: bool) -> None:
    """As a click in the Start menu does. If it runs already, this only tells it to open a window. Otherwise Explorer starts it: as a child of
    swax it would be closed together with it."""
    from swarm.security.sandbox import scrub_env
    explorer = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
    subprocess.Popen([explorer, program] if by_explorer else [program], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     env=scrub_env(), creationflags=0x208)       # DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP


def _comes(program: str, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(0.15)
        if _state(program) == "seen":
            return True
    return False


def show(command: str) -> str:
    """Before a command that works in ego lite: its window is there. Returns what to say if it did not come, otherwise ""."""
    if not works_in_it(command) or not (path := program()):
        return ""
    with _one:                                  # several helpers at once: one window
        try:
            if (state := _state(path)) == "seen":
                return ""
            _open(path, by_explorer=not state)
            if _comes(path, WAIT):
                return ""
            _open(path, by_explorer=False)      # Explorer does not always do it
            if _comes(path, WAIT):
                return ""
        except OSError:
            pass
    return "ego lite works without a window now, so the user can't see it. Tell them: open ego (lite) in the Start menu to watch"


# --------------------------------------------------- what makes the next round quicker ---

# Measured in real chats: nearly every round wrote its script into a file first, because the guide of ego-browser knows only PowerShell on
# Windows, and the scripts slept for fixed times. Said when it happens, as the guide is not ours to change.
_GUIDE = re.compile(r"""(?<![\w.-])ego-browser(?:\.exe)?["']?\s+skill\b""", re.IGNORECASE)
_INLINE = "ego-browser nodejs <<'EOF' … EOF"
_FILE = re.compile(r"""(?:<\s*(?!<)|\b(?:cat|type|Get-Content)\s+|import\(\s*)["']?(file:/{2,3}[^"')]+|"[^"]+\.m?js"|[^\s"'<|]+\.m?js)""", re.IGNORECASE)
_PAUSE = re.compile(r"waitForTimeout\(\s*([\d_]+)")
_STATE = re.compile(r"(?:^\[|; )\d+ \x00(\d+)\x00 (ready|finished|user_control|closed)\b")
_open_spaces: dict[str, list[str]] = {}         # project -> the spaces that were made there and not ended


def _own_command() -> str:
    """Where ego lite puts its command for this user. Never the one that is first on the PATH, and never one in the project."""
    from pathlib import Path

    from swarm import workspace
    home, root = Path.home() / ".local", workspace.current().root.resolve()
    for path in ([home / "share/ego/active_version_dir/ego-browser.exe"] if os.name == "nt" else [home / "bin/ego-browser"]):
        if path.is_file() and not path.is_relative_to(root) and not path.resolve().is_relative_to(root):
            return str(path)
    return ""


def guide(skill: str, permissions: object = None) -> str:
    """For the ego-browser skill of the user: what `ego-browser skill` prints. The skill itself only says to run that, and a model that cut the output with
    `head` or never read it guessed its way through the browser. It prints a text and does nothing else; "" when it is not there or not allowed."""
    if "ego-browser skill" not in skill or not (program := _own_command()):
        return ""
    from swarm import workspace
    from swarm.security.sandbox import scrub_env
    command = "ego-browser skill"
    if permissions is not None and permissions.evaluate("bash", {"command": command}, workspace.current().root)[0] == "deny":      # type: ignore[attr-defined]
        return ""
    try:
        done = subprocess.run([program, "skill"], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                              env=scrub_env(), cwd=os.path.expanduser("~"), creationflags=0x08000000 if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode or "end of guide" not in done.stdout or len(done.stdout) > 80_000:
        return ""
    return f"\n\n[swax has already run `{command}`. This is all of it, don't run it again:]\n\n{done.stdout.strip()}\n\n[{advice(command, done.stdout, '')}]"


def is_guide(command: str) -> bool:
    return _GUIDE.search(command or "") is not None


def _has_bash() -> bool:
    from swarm.tools.local import _find_git_bash
    return os.name != "nt" or _find_git_bash() is not None


def _script(named: str) -> str:
    """The text of a script that was given as a file; "" when it can't be read."""
    from urllib.parse import unquote, urlsplit
    path = named.strip("\"' ")
    if path.lower().startswith("file:"):
        path = unquote(urlsplit(path).path)
        path = path[1:] if re.match(r"/[A-Za-z]:", path) else path
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(200_000)
    except (OSError, ValueError):
        return ""


def _spaces(output: str) -> list[tuple[str, str]]:
    """Name and state of each work space, from the line that every script ends with. Titles of pages are in it too: what is in quotes is never read as a state."""
    line = next((x for x in reversed(output[-8_000:].splitlines()) if re.match(r'\[\d+ "', x)), "")
    quoted: list[str] = []
    bare = re.sub(r'"((?:[^"\\]|\\.)*)"', lambda m: f"\x00{quoted.append(m[1]) or len(quoted) - 1}\x00", line.replace("\x00", ""))
    return [(" ".join(quoted[int(n)].split())[:60], state) for n, state in _STATE.findall(bare)]


def advice(command: str, output: str, project: str) -> str:
    """What to say to the model after this command; "" when it went as quickly as it can."""
    command = command or ""
    if is_guide(command):
        inline = (f"Give the script to the `bash` tool directly, {_INLINE}. It works on this PC, also on Windows: never write a script file first. " if _has_bash() else "")
        whole = "" if "end of guide" in output or "|" not in command else "This was only a part of the guide: run `ego-browser skill` alone to read all of it. "
        return (f"From swax, to be quick here: {whole}{inline}First script: createTaskSpace, goto, print the snapshot. Second script: useTaskSpace with the same name, no goto "
                "as the page is still open, then everything you can plan at once (fill in all the fields, click), wait for what has to come, print the snapshot last. "
                "Wait with waitForSelector, waitForURL or waitForFunction for something that is not on the page yet, never with waitForTimeout. Stay in this one space, also after an error. "
                "task.finish({ keep: [] }) closes it: call it in a script of its own, only when the whole job is done")
    if not works_in_it(command):
        return ""
    notes, file = [], None if "<<" in command else _FILE.search(command)
    script = _script(file[1]) if file else command
    if file and _has_bash():
        notes.append(f"Next time without a file, that saves a step: {_INLINE} in the `bash` tool")
    if (slept := sum(int(ms.replace("_", "") or 0) for ms in _PAUSE.findall(script)) / 1000) >= 1:
        notes.append(f"This script slept {slept:g} seconds with waitForTimeout. waitForSelector, waitForURL or waitForFunction go on as soon as the page is ready")
    if missing := re.search(r"TypeError: ((?:page|task)\.\w+) is not a function", output):
        notes.append(f"{missing[1]} does not exist, this is not Playwright. help() in a script lists what there is; a check box is ticked with page.click")
    elif "nodejs process exited with code" in output and "goto(" in script and (ref := re.search(r"""["'](@\d+)["']""", script.partition("goto(")[2])):
        notes.append(f"After goto the refs of an earlier snapshot, such as {ref[1]}, are not valid any more. The page is still open in the space: leave goto out, or use "
                     "what stands next to the ref in the snapshot, such as css:… or role:button[name=\"…\"]")
    if ".finish(" in script and re.search(r"\.(?:goto|snapshot|click|fill|evaluate)\(", script) and any(state in ("closed", "finished") for _, state in _spaces(output)):
        notes.append("This script has closed its space and the page with it. If the job goes on, begin with createTaskSpace again and leave finish out: it belongs in a script of its own, when all is done")
    known = _open_spaces.setdefault(project, [])
    made = "createTaskSpace" in script
    others = []
    for name, state in _spaces(output):
        if state in ("closed", "finished"):
            known[:] = [k for k in known if k != name]
        elif state == "ready" and name not in known:
            others = list(known) if made else others
            known.append(name)
            del known[:-20]
    if others:
        notes.append(f"Still open from before: {', '.join(chr(34) + o + chr(34) for o in others[-5:])}. Each open space keeps its pages in memory. One job needs one space: "
                     "go on in it with useTaskSpace, and end those you don't need any more with task.finish({ keep: [] })")
    return f"From swax: {'. '.join(notes)}" if notes else ""
