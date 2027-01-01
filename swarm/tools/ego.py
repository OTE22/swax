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

_WORKS = re.compile(r"""(?<![\w.-])ego-browser(?:\.exe)?["']?(?:\s+--[\w-]+(?:=\S+)?)*\s+nodejs\b""")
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
