"""The programs swax starts: one place that starts them, knows all of what they started in turn, and ends all of it.

A shell is not the program: `npm run dev` is sh -> npm -> node, and ending sh leaves node running, with its port and its files.
    Windows      a job object holds the whole tree. It ends with swax, also when swax itself is killed.
    Linux, Mac   the shell leads a process group. On Linux a mark in the environment also finds what has left the group.

`python -m app &` ends its shell at once and goes on: `alive()` still sees it. Ports that somebody else had before are kept in mind, so
that nobody tries his own server and gets the answers of another program.
"""

from __future__ import annotations

import atexit
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any

MARK = "SWAX_TASK"
PATIENCE = 2.0                          # seconds to end by itself after a polite request
_KILL_ON_CLOSE, _SUSPENDED = 0x2000, 0x4
_started: weakref.WeakSet = weakref.WeakSet()
_over = False                           # swax ends, or its work was broken off with Ctrl+C: what starts now ends at once


def start(args: Any, *, env: dict[str, str] | None = None, at_end: bool = False, **kw: Any) -> tuple[subprocess.Popen, Any]:
    """Popen, so that `end` reaches everything it starts. Returns (process, job); the job is None outside of Windows.
    `at_end`: it may still start when the work was broken off (a hook for the end of the session)."""
    if os.name == "nt":
        proc = subprocess.Popen(args, env=env, creationflags=kw.pop("creationflags", 0) | _SUSPENDED, **kw)
        try:
            job = make_job(proc)            # before its first step: Git's bash.exe starts the real one at once, and that one was outside
        finally:
            _go(proc)
    else:
        mark = uuid.uuid4().hex[:16]
        proc, job = subprocess.Popen(args, env={**(os.environ if env is None else env), MARK: mark}, start_new_session=True, **kw), None
        proc.swax_mark = mark
    proc.swax_job = job
    _started.add(proc)
    if _over and not at_end:                # looked at after it was added: `end_all` sees it, or it is ended here
        end(proc)
    return proc, job


# ---------------------------------------------------------------- Windows: job objects ---

def _k32():
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.argtypes, k32.CreateJobObjectW.restype = [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE
    k32.AssignProcessToJobObject.argtypes, k32.AssignProcessToJobObject.restype = [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL
    k32.TerminateJobObject.argtypes, k32.TerminateJobObject.restype = [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL
    k32.CloseHandle.argtypes, k32.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
    k32.QueryInformationJobObject.restype = wintypes.BOOL
    return k32


def _go(proc: subprocess.Popen) -> None:
    """Let a program that was started paused run. One that can't be woken would hang for ever: end it and say so."""
    import ctypes
    from ctypes import wintypes
    if not hasattr(proc, "_handle"):        # a stand-in of a test
        return
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
    if resume(int(proc._handle)) < 0:
        proc.kill()
        raise OSError("Windows did not let the program start")


def _end_with_us(k32, job, on: bool) -> None:
    """Whether Windows ends the whole job when its last handle goes, which is also what happens when swax dies."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("flags", wintypes.DWORD), ("c", ctypes.c_size_t), ("d", ctypes.c_size_t),
                    ("e", wintypes.DWORD), ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("m", ctypes.c_size_t * 4)]
    info = Extended()
    info.basic.flags = _KILL_ON_CLOSE if on else 0
    k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))


def make_job(proc: subprocess.Popen):
    """A job object for the program and all that it starts. None outside of Windows, or when Windows refuses."""
    if os.name != "nt":
        return None
    try:
        k32 = _k32()
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        if not k32.AssignProcessToJobObject(job, int(proc._handle)):
            k32.CloseHandle(job)
            return None
        _end_with_us(k32, job, True)
        return job
    except Exception:
        return None


def close_job(job) -> None:
    """The program ended by itself. What it left on purpose (an app it opened, a build daemon) goes on."""
    if job and os.name == "nt":
        try:
            k32 = _k32()
            _end_with_us(k32, job, False)
            k32.CloseHandle(job)
        except Exception:
            pass


def _in_job(job) -> int:
    import ctypes
    from ctypes import wintypes

    class Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD), ("total", wintypes.DWORD), ("active", wintypes.DWORD), ("ended", wintypes.DWORD)]
    info = Accounting()
    return info.active if _k32().QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None) else 0


# ------------------------------------------------------------ Linux and Mac: groups ---

def _members(proc: subprocess.Popen) -> list[int]:
    """Everything that is still running of what `proc` started, itself too."""
    group, mark = proc.pid, getattr(proc, "swax_mark", "")
    if not mark:                            # not started here: only if it leads a group of its own, never ours
        try:
            if os.getpgid(group) != group:
                return [group] if proc.poll() is None else []
        except OSError:
            return []
    if not sys.platform.startswith("linux"):
        try:
            os.killpg(group, 0)
        except OSError:                     # gone, or only dead ones are left (macOS says "not permitted" for those)
            return []
        return [group]
    out, want = [], f"{MARK}={mark}".encode() if mark else b"\0\0"
    for folder in Path("/proc").glob("[0-9]*"):
        try:
            state, _, pgrp = (folder / "stat").read_text(errors="replace").rpartition(")")[2].split()[:3]
            if state in "ZX" or int(folder.name) == os.getpid():
                continue
            if int(pgrp) == group or want in (folder / "environ").read_bytes().split(b"\0"):
                out.append(int(folder.name))
        except (OSError, ValueError):       # it ended a moment ago, or it is somebody else's
            continue
    return out


def _signal(proc: subprocess.Popen, pids: list[int], sig: int) -> None:
    if getattr(proc, "swax_mark", "") or proc.pid in pids:
        try:
            if proc.pid != os.getpgrp():
                os.killpg(proc.pid, sig)
        except OSError:
            pass
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


# --------------------------------------------------------------------------- ending ---

def alive(proc: subprocess.Popen, job=None) -> bool:
    """Is anything of it still running, also when the shell that started it has ended?"""
    if proc.poll() is None:
        return True
    if os.name == "nt":
        return bool(job) and _in_job(job) > 0
    return bool(getattr(proc, "swax_mark", "")) and bool(_members(proc))


def end(proc: subprocess.Popen, job=None) -> None:
    """End it and everything it started: politely, and by force after two seconds."""
    if os.name != "nt":
        for sig, patience in ((signal.SIGTERM, PATIENCE), (signal.SIGKILL, 1.0), (signal.SIGKILL, 1.0)):
            if not (left := _members(proc)):
                break
            _signal(proc, left, sig)
            until = time.monotonic() + patience
            while time.monotonic() < until and (proc.poll() is None or _members(proc)):
                time.sleep(0.05)
        proc.poll()
        return
    ours = job or getattr(proc, "swax_job", None)
    if ours:
        terminated = False
        try:
            terminated = bool(_k32().TerminateJobObject(ours, 1))
            if terminated:
                proc.wait(timeout=3)
        except Exception:
            terminated = False
        finally:
            if job:                         # given to us to close; otherwise its owner still has it
                proc.swax_job = None
                close_job(job)
        if terminated:
            return
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def release(proc: subprocess.Popen, job) -> None:
    """It has ended by itself, and nobody will ask for it again."""
    proc.swax_job = None
    close_job(job)


def end_all() -> None:
    """swax itself ends now: nothing it started may stay behind, nor what another thread starts in this moment."""
    global _over
    _over = True
    for _ in range(20):                     # no lock: this runs in a signal handler, and another thread may be adding one
        try:
            started = list(_started)
            break
        except RuntimeError:
            continue
    else:
        started = []
    for proc in started:
        try:
            if proc.poll() is None or getattr(proc, "swax_spreads", False):
                end(proc)
        except Exception:
            pass


atexit.register(end_all)


def end_with_swax() -> None:
    """A closed terminal, or `kill`: Python would be gone without a word, and leave our servers behind. (Windows does it with the jobs.)"""
    if os.name == "nt" or threading.current_thread() is not threading.main_thread():
        return

    def gone(number, frame):
        end_all()
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
    for name in ("SIGTERM", "SIGHUP"):
        if signal.getsignal(number := getattr(signal, name)) == signal.SIG_DFL:         # nohup ignores SIGHUP: leave it so
            signal.signal(number, gone)


@contextmanager
def ctrl_c():
    """Ctrl+C reaches only swax, as commands have a group of their own: pass it on, or swax waits for them to end."""
    global _over
    before = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(before):
        yield
        return

    _over = False

    def pressed(number, frame):
        end_all()
        before(number, frame)
    signal.signal(signal.SIGINT, pressed)
    try:
        yield
        _over = False                       # not after an interruption: a thread of the work may start its command only now
    finally:
        signal.signal(signal.SIGINT, before)


async def with_ctrl_c(work: Any) -> Any:
    """`work`, inside a running loop: asyncio's own handler for Ctrl+C is in place then, and is called after ours."""
    with ctrl_c():
        return await work


# ---------------------------------------------------------------------------- ports ---

def listening() -> dict[int, set[str]]:
    """port -> who listens on it: the process id on Windows and Mac, the number of the socket on Linux."""
    found: dict[int, set[str]] = {}
    try:
        if sys.platform.startswith("linux"):
            for name in ("tcp", "tcp6"):
                for row in Path(f"/proc/net/{name}").read_text().splitlines()[1:]:
                    cells = row.split()
                    if cells[3] == "0A":
                        found.setdefault(int(cells[1].rpartition(":")[2], 16), set()).add(cells[9])
        elif os.name == "nt":
            out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace", timeout=5, stdin=subprocess.DEVNULL, creationflags=0x08000000).stdout
            for m in re.finditer(r"(?m)^\s*TCP\s+\S+:(\d+)\s+(?:0\.0\.0\.0|\[::\]):0\s+\S+\s+(\d+)\s*$", out):       # its word for "listening" is translated
                found.setdefault(int(m[1]), set()).add(m[2])
        else:
            out = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
            pid = ""
            for line in out.splitlines():
                if line[:1] == "p":
                    pid = line[1:]
                elif line[:1] == "n" and (port := line.rpartition(":")[2]).isdigit():
                    found.setdefault(int(port), set()).add(pid)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return found


def name_of(owner: str) -> str:
    """"python.exe (PID 24108)", or "another program"."""
    try:
        if os.name == "nt":
            row = subprocess.run(["tasklist", "/FI", f"PID eq {int(owner)}", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace", timeout=5,
                                 stdin=subprocess.DEVNULL, creationflags=0x08000000).stdout
            return f"{m[1]} (PID {owner})" if (m := re.match(r'\s*"([^"]+)"', row)) else "another program"
        if not sys.platform.startswith("linux"):
            name = subprocess.run(["ps", "-o", "comm=", "-p", str(int(owner))], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL).stdout.strip()
            return f"{Path(name).name} (PID {owner})" if name else "another program"
        for fd in Path("/proc").glob("[0-9]*/fd/*"):
            try:
                if os.readlink(fd) == f"socket:[{owner}]":
                    return f"{(fd.parents[1] / 'comm').read_text().strip()} (PID {fd.parents[1].name})"
            except OSError:
                continue
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "another program"
