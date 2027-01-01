"""Microsoft's MXC process container: Windows itself keeps a command inside the project.

    supported()     can this PC do it? "" or the reason why not
    find()          the runner that was downloaded before, checked, or None
    install()       download it from Microsoft's npm package, 43 MB, only after the user said yes
    start_install() the same in the background, for the editor; progress() tells how far it is
    policy()        what one command may reach, as MXC wants to read it
    launch()        (arguments, environment) for subprocess

A command sees the project (read and write) and the programs on this PC (read only). Nothing else: not the user's other files,
not their keys, no registry, and the network only after /sandbox net on. It works without Docker, WSL or administrator rights.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

from swarm import paths as _paths

VERSION = "1.3.0"
URL = f"https://registry.npmjs.org/@microsoft/mxc-sdk/-/mxc-sdk-{VERSION}.tgz"
SIZE = 43_160_677
SHA512 = "E8JQKWf3D5E82lvrNF6UiCyR5NDjK7jXOokg7zZWWGmDhLTHZJ1K67Xr7XKgpfWimKEn82UJDPPHqca2WWzQ2Q=="
RUNNERS = {     # the only file swax takes out of the package
    "x64": (13_368_168, "99d697f3a29b16432ed6e53b339302acb554cf7750526a9815416e4311bc1bb5"),
    "arm64": (7_797_048, "328cc9bc9513a4091b0c35c630f698dd021804693589179646d6fe8d5730c912"),
}
BUILDS = {26100: 9278, 26200: 9278, 26300: 9550, 28000: 2804}      # Windows 11 build -> the first update that has it
NO_START = 0xC0000142                           # a program that Windows did not let start in there
ABOUT = (f"It is a program from Microsoft (MXC {VERSION}), a download of {SIZE // 1_000_000} MB. "
         "It sends Microsoft basic diagnostics (when a command starts, ends or fails), and has no switch to turn that off.")


class MxcError(RuntimeError):
    """It can't be used, and the text says why."""


def _windows() -> tuple[int, int] | None:
    """(build, update) of this Windows, e.g. (26200, 10251)."""
    if sys.platform != "win32":
        return None
    import winreg
    update = 0
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
            update = int(winreg.QueryValueEx(key, "UBR")[0])
    except (OSError, ValueError):
        pass
    return sys.getwindowsversion().build, update


def _arch() -> str:
    machine = (os.environ.get("PROCESSOR_ARCHITEW6432") or platform.machine()).lower()
    return {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, "")


def supported() -> str:
    """Why this computer can't do it, or ""."""
    version = _windows()
    if version is None:
        return "it is for Windows 11 only"
    if not _arch():
        return "it needs a 64-bit PC"
    build, update = version
    if build < min(BUILDS):
        return f"it needs Windows 11 version 24H2 or newer, and this is build {build}"
    if update < (least := BUILDS.get(build, 0)):
        return f"this Windows needs its updates first: it is {build}.{update}, and it must be at least {build}.{least}"
    return ""


def folder() -> Path:
    return _paths.swax_home() / "tools" / "mxc" / VERSION


@functools.lru_cache(maxsize=8)
def _genuine(path: str, size: int, changed: int, arch: str) -> bool:
    return size == RUNNERS[arch][0] and hashlib.sha256(Path(path).read_bytes()).hexdigest() == RUNNERS[arch][1]


def find() -> Path | None:
    """The runner, when it is there and is exactly the file Microsoft published."""
    exe, arch = folder() / "wxc-exec.exe", _arch()
    try:
        info = exe.stat()
        return exe if arch and _genuine(str(exe), info.st_size, info.st_mtime_ns, arch) else None
    except OSError:
        return None


def state() -> tuple[bool, str]:
    """(can it be used now?, where it is or what is missing)."""
    if why := supported():
        return False, why
    if exe := find():
        return True, str(exe)
    if _job.running:
        return False, f"downloading: {progress()['percent']}%"
    return False, "not downloaded: /sandbox mxc gets it"


# ------------------------------------------------------------------ download

def _fetch(part: Path, tell: Callable[[int], None], stop: Callable[[], bool]) -> None:
    """Into `part`, going on where an earlier try ended."""
    tries = 0
    while (have := part.stat().st_size if part.exists() else 0) < SIZE:
        request = urllib.request.Request(URL, headers={"User-Agent": "swax", **({"Range": f"bytes={have}-"} if have else {})})
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                more = have > 0 and answer.status == 206
                with open(part, "ab" if more else "wb") as out:
                    have = have if more else 0
                    while block := answer.read(1 << 16):
                        if stop():
                            raise MxcError("The download was stopped. The next try goes on from there.")
                        have += len(block)
                        if have > SIZE:
                            raise ValueError("more than it should be")
                        out.write(block)
                        tell(have)
                        tries = 0
            if have < SIZE:
                raise OSError("the connection ended early")
        except ValueError:
            part.unlink(missing_ok=True)
            raise MxcError("The download is not the file Microsoft published, so it was deleted.") from None
        except OSError as exc:                  # urllib's errors are OSErrors too
            tries += 1
            if tries >= 4 or isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403, 404, 410):
                raise MxcError(f"The download failed ({getattr(exc, 'reason', None) or exc}). The next try goes on from there.") from None
            time.sleep(tries)


_installing = threading.Lock()


def install(tell: Callable[[int], None] = lambda have: None, stop: Callable[[], bool] = lambda: False) -> Path:
    """Download, check, and keep the one file that is needed. `tell` gets the bytes that are there. Ask the user before."""
    if why := supported():
        raise MxcError(f"The Windows sandbox can't be used on this computer: {why}.")
    with _installing:
        if exe := find():
            return exe
        home, arch = folder(), _arch()
        part = home / "download.part"
        try:
            home.mkdir(parents=True, exist_ok=True)
            _fetch(part, tell, stop)
            data = part.read_bytes()
            if base64.b64encode(hashlib.sha512(data).digest()).decode() != SHA512:
                part.unlink(missing_ok=True)
                raise MxcError("The download is not the file Microsoft published, so it was deleted.")
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                member = tar.extractfile(f"package/bin/{arch}/wxc-exec.exe")
                program = member.read() if member else b""
            fresh = home / f"{uuid.uuid4().hex}.new"
            fresh.write_bytes(program)
            os.replace(fresh, home / "wxc-exec.exe")
            part.unlink(missing_ok=True)
        except (OSError, KeyError, tarfile.TarError) as exc:
            raise MxcError(f"The Windows sandbox could not be saved in {home}: {exc}") from None
        if (exe := find()) is None:
            raise MxcError("The program in the download is not the one Microsoft published, so it is not used.")
        return exe


class _Job:
    def __init__(self) -> None:
        self.have, self.problem, self.running = 0, "", False


_job, _job_lock = _Job(), threading.Lock()


def progress() -> dict:
    """{"running", "percent", "problem"} of the download in the background."""
    return {"running": _job.running, "percent": min(99, _job.have * 100 // SIZE) if _job.running else 0, "problem": _job.problem}


def start_install(done: Callable[[], None] = lambda: None) -> None:
    """Download in the background. `done` is called when it can be used."""
    with _job_lock:
        if _job.running:
            return
        _job.have, _job.problem, _job.running = 0, "", True

    def run() -> None:
        try:
            install(lambda have: setattr(_job, "have", have))
        except Exception as exc:
            _job.problem = str(exc)
        else:
            done()
        finally:
            _job.running = False
    threading.Thread(target=run, name="mxc-download", daemon=True).start()


# ------------------------------------------------------------------ what a command may reach

def _holds(outer: Path, inner: Path) -> bool:
    return inner == outer or outer in inner.parents


def _too_much(path: Path) -> bool:
    """A whole drive, the user's folder or anything above it: that would be no sandbox any more."""
    return path == Path(path.anchor) or any(_holds(path, p) for p in {_paths.user_home(), Path.home(), _paths.swax_home()})


def _python_home(venv: Path) -> Path | None:
    """The Python a .venv was made with. A project can write anything into that file, so there has to be a Python."""
    try:
        m = re.search(r"(?mi)^home\s*=\s*(.+?)\s*$", (venv / "pyvenv.cfg").read_text("utf-8", "replace"))
    except OSError:
        return None
    return Path(m[1]) if m and (Path(m[1]) / "python.exe").is_file() else None


def _repository(root: Path) -> Path | None:
    """The .git folder a worktree belongs to. Only when that folder names this worktree too: a command in here could write
    any path into the project's .git file, but nothing outside."""
    link = root / ".git"
    try:
        if not link.is_file():
            return None
        m = re.match(r"gitdir:\s*(.+?)\s*$", link.read_text("utf-8", "replace"))
        own = (root / m[1]).resolve() if m else None
        if own is None or own.parent.name != "worktrees" or own.parent.parent.name != ".git":
            return None
        back = Path((own / "gitdir").read_text("utf-8", "replace").strip())
        return own.parent.parent if back.resolve() == link.resolve() else None
    except OSError:
        return None


def programs(env: dict[str, str], root: Path) -> list[Path]:
    """The folders of this PC's programs, to read and start but not to change."""
    get = {k.upper(): v for k, v in env.items()}.get
    home = _paths.user_home()
    found: list[Path] = []
    for text in (get("PATH") or "").split(os.pathsep):
        text = text.strip().strip('"')
        if not text or not os.path.isabs(text):
            continue
        place = Path(text)
        found.append(place)
        if place.name.lower() in ("scripts", "bin") and ((place.parent / "python.exe").is_file() or (place.parent / "pyvenv.cfg").is_file()):
            found.append(place.parent)
        if (place.parent / "lib").is_dir() and place.name.lower() == "bin" and not place.parent.name.startswith("."):
            found.append(place.parent)          # a JDK, a compiler
    for name in ("JAVA_HOME", "GOROOT", "VIRTUAL_ENV", "CONDA_PREFIX", "DOTNET_ROOT", "NVM_HOME", "NVM_SYMLINK", "RUSTUP_HOME"):
        if value := get(name):
            found.append(Path(value))
    # by name, as the folders around these hold sign-ins too
    found += [home / ".rustup", home / ".cargo" / "registry", home / "go" / "pkg" / "mod", home / ".m2" / "repository", home / ".nuget" / "packages",
              home / "AppData" / "Roaming" / "uv" / "python", Path(sys.prefix), Path(sys.base_prefix)]
    for venv in (root / ".venv", root / "venv", Path(get("VIRTUAL_ENV") or root / ".venv")):
        if base := _python_home(venv):
            found.append(base)
    out: dict[str, Path] = {}
    for place in found:
        try:
            if not place.is_dir():
                continue
            real = place.resolve()
        except OSError:
            continue
        both = [place, real]                    # a linked folder: the link, and what it leads to
        if real != place and real.parent == place.parent.resolve() and real.parent.name.lower() not in ("appdata", "roaming", "local", "locallow"):
            both.append(real.parent)            # python\\current -> python\\3.12: reading the link needs the folder around it
        for p in both:
            if not _too_much(p) and not _holds(real, root) and not _holds(root, real):      # a .venv in the project can be changed
                out.setdefault(os.path.normcase(str(p)), p)
    return list(out.values())


class Hold:
    """Keeps files and folders from being renamed or deleted, and so every folder above them too, until it is let go. In the
    sandbox .git/hooks can't be changed, but .git as a whole could be moved away and another one, with its own hooks, put there."""

    def __init__(self, paths: list[Path]) -> None:
        self.handles: list[int] = []
        if sys.platform != "win32":
            return
        import ctypes
        from ctypes import wintypes
        self._close = ctypes.WinDLL("kernel32").CloseHandle
        self._close.argtypes = [wintypes.HANDLE]
        create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        for path in paths:                      # read; others may read and write, not delete; open what is there, folders too
            handle = create(str(path), 0x80000000, 0x1 | 0x2, None, 3, 0x02000000, None)
            if handle not in (None, wintypes.HANDLE(-1).value):
                self.handles.append(handle)

    def let_go(self) -> None:
        while self.handles:
            self._close(self.handles.pop())

    __del__ = let_go


def git_places(root: Path) -> list[Path]:
    """What git starts programs from, later and outside of here: not to be changed or moved."""
    root = Path(root).resolve()
    own = [root / ".git"] if (root / ".git").is_file() else []
    for git in {root / ".git", _repository(root) or root / ".git"}:
        own += [p for p in (git / "hooks", git / "config") if p.exists()]
    return own


_GIT = re.compile(r"(?i)user\.(?:name|email|signingkey)|commit\.gpgsign|tag\.gpgsign|gpg\.format|init\.defaultbranch|pull\.(?:rebase|ff)|push\.default"
                  r"|core\.(?:autocrlf|eol|safecrlf|longpaths|symlinks|filemode|ignorecase)|merge\.conflictstyle|safe\.directory")


def git_settings() -> Path | None:
    """The user's git settings for commands in there, without the ones that can hold a password or start a program."""
    git = shutil.which("git")
    if not git:
        return None
    try:
        said = subprocess.run([git, "config", "--global", "--includes", "--null", "--list"], capture_output=True, timeout=10,
                              stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        said = ""
    lines = []
    for pair in said.split("\0"):
        key, _, value = pair.partition("\n")
        if _GIT.fullmatch(key):
            section, _, name = key.rpartition(".")
            quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
            lines.append(f'[{section}]\n\t{name} = "{quoted}"\n')
    place = _paths.swax_home() / "tools" / "mxc" / "git" / "config"
    text = "".join(lines)
    try:
        if not place.is_file() or place.read_text("utf-8") != text:
            place.parent.mkdir(parents=True, exist_ok=True)
            fresh = place.with_name(f"{uuid.uuid4().hex}.new")
            fresh.write_text(text, "utf-8", newline="\n")
            os.replace(fresh, place)
    except OSError:
        return None
    return place


def policy(command_line: str, root: Path, env: dict[str, str], *, network: bool = False, server: bool = False,
           folders: dict[str, bool] | None = None) -> dict:
    """`folders`: what the user allowed besides, {path: may it be changed?}. `server`: this PC may open its ports."""
    root = Path(root).resolve()
    if _too_much(root):
        raise MxcError(f"{root} holds all your files, so a sandbox around it would protect nothing. Start swax in a project folder")
    write, read = [root], programs(env, root)
    if repository := _repository(root):
        write.append(repository)
    for place, change in (folders or {}).items():
        (write if change else read).append(Path(place))
    env = {k: v for k, v in env.items() if k and not k.startswith("=") and k.upper() not in ("TEMP", "TMP", "MXC_CONFIG_BASE64", "GIT_CONFIG_GLOBAL")}
    if settings := git_settings():
        env["GIT_CONFIG_GLOBAL"] = str(settings)
        read.append(settings.parent)
    read += git_places(root)
    return {
        "version": "1.0.0", "containment": "processcontainer", "lifecycle": {"destroyOnExit": True},
        "process": {"commandLine": command_line, "cwd": str(root), "env": [f"{k}={v}" for k, v in env.items()], "inheritDefaultEnv": False},
        "filesystem": {"readwritePaths": [str(p) for p in write], "readonlyPaths": [str(p) for p in read]},
        "ui": {"disable": False, "clipboard": "none", "injection": False},
        "network": {"egress": {"default": "allow" if network else "deny"},
                    "ingress": {"default": "deny", "hostLoopback": "allow" if network or server else "deny"}},
    }


def command_line(command: str) -> str:
    """As subprocess does it with shell=True."""
    return f'{os.environ.get("COMSPEC") or "cmd.exe"} /d /c "{command}"'


def launch(exe: Path, config: dict, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """(arguments, environment). The settings go through the environment: not on the command line, where every program can read them."""
    text = base64.b64encode(json.dumps(config).encode()).decode()
    env = {k: v for k, v in env.items() if k.upper() != "MXC_CONFIG_BASE64"}
    if len(text) < 32_000:                      # Windows takes no longer variable
        return [str(exe), "--config-env"], {**env, "MXC_CONFIG_BASE64": text}
    place = _paths.swax_home() / "tools" / "mxc" / "run"
    try:
        place.mkdir(parents=True, exist_ok=True)
        for old in place.glob("*.json"):        # the runner has read it long ago
            if time.time() - old.stat().st_mtime > 60:
                old.unlink(missing_ok=True)
        file = place / f"{uuid.uuid4().hex}.json"
        file.write_text(json.dumps(config), "utf-8")
    except OSError as exc:
        raise MxcError(f"the command is long, and its settings could not be saved: {exc}") from None
    return [str(exe), str(file)], env
