"""Ollama on this computer or on another one: is it there, is it running, and starting it (`swarm/local_ai.py`).

    state()     running | stopped (installed here, not started) | absent | unreachable (another computer, no answer)
    hint()      what to do about it, in a sentence; "" when it runs
    start()     starts the one on this computer. Only when the person asks for it

swax looks for programs on this computer only. One on another computer is used when its address was given: searching a
network would mean asking computers that belong to other people.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from swarm import adapters

runs: dict[str, str] = {}               # model -> the local program it was made for (an error names the model only)
HERE = ("localhost", "127.0.0.1", "::1")


def _address() -> str:
    return adapters.ADAPTERS["ollama"].address()


def on_this_computer() -> bool:
    try:
        return (urllib.parse.urlsplit(_address()).hostname or "").lower() in HERE
    except ValueError:
        return False


def program() -> str:
    """The Ollama that is installed here, or ""."""
    if found := shutil.which("ollama"):
        return found
    usual = [Path(os.environ.get("LOCALAPPDATA") or "~") / "Programs" / "Ollama" / "ollama.exe", Path(os.environ.get("ProgramFiles") or "~") / "Ollama" / "ollama.exe"] \
        if sys.platform == "win32" else \
        [Path("/Applications/Ollama.app/Contents/Resources/ollama"), Path("/opt/homebrew/bin/ollama"), Path("/usr/local/bin/ollama"), Path("/usr/bin/ollama")]
    for at in usual:
        try:
            if at.expanduser().is_file():
                return str(at.expanduser())
        except (OSError, RuntimeError):
            pass
    return ""


def as_a_service() -> bool:
    """On Linux its installer makes a system service with a user and a folder of models of its own: started by hand it would show none of them."""
    return sys.platform.startswith("linux") and any(Path(at, "ollama.service").exists() for at in ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system"))


def free_memory() -> float | None:
    """GB of memory that programs can still get on this computer, None if it can't be told."""
    try:
        if sys.platform == "win32":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), *((n, ctypes.c_ulonglong) for n in ("total", "free", "a", "b", "c", "d", "e"))]
            status = Status(length=ctypes.sizeof(Status))
            return status.free / 2**30 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None
        if sys.platform == "darwin":
            said = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=3).stdout
            page = int(re.search(r"page size of (\d+)", said)[1])
            return page * sum(int(n) for n in re.findall(r"Pages (?:free|inactive|speculative|purgeable):\s+(\d+)", said)) / 2**30
        return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) / 2**20
    except (OSError, TypeError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


def answers(*, refresh: bool = False) -> bool:
    try:
        return isinstance(adapters.fetch(_address().removesuffix("/v1") + "/api/version", timeout=2, refresh=refresh), dict)
    except adapters.Refusal:
        return False


def state(*, refresh: bool = False) -> str:
    if answers(refresh=refresh):
        return "running"
    if not on_this_computer():
        return "unreachable"
    return "stopped" if program() else "absent"


def no_answer_there() -> str:
    there = urllib.parse.urlsplit(_address())
    return (f"Ollama at {there.hostname}:{there.port or 443} does not answer. On that computer Ollama must run with OLLAMA_HOST=0.0.0.0, "
            f"as it listens only to itself otherwise, and its firewall must let port {there.port or 443} in.")


def hint(now: str = "") -> str:
    now = now or state()
    if now == "stopped":
        return "Ollama is installed but not running. Start it with " + ("sudo systemctl start ollama" if as_a_service() else "/provider start ollama")
    if now == "unreachable":
        return no_answer_there()
    if now == "absent":
        return "No Ollama was found on this computer. If it is on another computer, give its address with /provider connect ollama"
    return ""


def why_no_answer(model: str) -> str:
    """Why a model of a local program could not be reached; "" for a model of another provider."""
    provider = runs.get(model)
    if provider is None:
        return ""
    if provider == "ollama":
        now = state(refresh=True)
        return hint(now) + "." if now != "running" else f"Ollama runs, but broke off while it worked with {model}. Maybe the memory was not enough: /context 8k asks for less room."
    adapter = adapters.ADAPTERS[provider]
    return f"{adapter.entry.name.removesuffix(' (Local)')} does not answer at {adapter.address()}. Start it and its server."


def start(*, seconds: float = 25) -> tuple[bool, str]:
    """(does it run now, what to tell the person)"""
    now = state(refresh=True)
    if now != "running":
        if now != "stopped" or as_a_service():
            return False, hint(now) + "."
        from swarm.security.sandbox import scrub_env
        mine = {k: v for k, v in os.environ.items() if k.startswith(("OLLAMA_", "CUDA_", "HIP_", "HSA_", "ROCR_", "GPU_"))}
        how = {"creationflags": 0x00000008 | 0x00000200 | 0x08000000} if sys.platform == "win32" else {"start_new_session": True}     # it goes on when swax ends
        try:
            process = subprocess.Popen([program(), "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       env={**scrub_env(), **mine}, cwd=str(Path.home()), **how)
        except OSError as exc:
            return False, f"Ollama could not be started: {exc.strerror or exc}."
        until = time.monotonic() + seconds
        while not answers(refresh=True):
            if process is not None and process.poll() is not None:
                return False, "Ollama was started but ended at once. Start it in a terminal with `ollama serve` to see why."
            if time.monotonic() > until:
                return False, f"Ollama was started but does not answer after {seconds:.0f} seconds. Try again in a moment."
            time.sleep(0.25)
    from swarm import catalog
    adapters.remember("ollama", None)
    many = len(catalog.ollama_models(refresh=True))
    return True, f"Ollama is running, with {many} model{'' if many == 1 else 's'}." if many else \
        "Ollama is running, but it has no model that can chat. Get one in a terminal, for example: ollama pull qwen3:4b"
