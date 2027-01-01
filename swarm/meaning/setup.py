"""The home of the search: the model files, checked and resumable, and a small Python environment to run them.

The environment is apart from swax's own: the packages are large, most people never need them, and this way they
sit on the same drive as the model instead of in the user's profile.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from swarm import paths

REPO = "onnx-community/embeddinggemma-2-ONNX"           # Google's google/embeddinggemma-2 (Apache 2.0), made ready for ONNX Runtime
REVISION = "daa72c51243991dfcaf9f9137d2c573d8f7790c0"
MODEL = "embeddinggemma-2"
FILES = {                                               # name: (bytes, sha256), in the order they are fetched
    "tokenizer.json": (32170510, "4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4"),
    "onnx/model_q4.onnx": (490742, "f9eeba97acddf139b8ee2ddf04bc30dceafa88de93fadf74d7644e0d61a477a9"),
    "onnx/model_q4.onnx_data": (174028800, "c3975f2d1ab7a1878ae31a7d7a9b7804a827aff3800b60dfceafce21cac3df49"),
    "onnx/vision_encoder_q4.onnx": (159400, "7ea284226d4938f0ad921ab091f1d80a9ca699aa802984ef5cd5eec4f4761d96"),
    "onnx/vision_encoder_q4.onnx_data": (108957696, "0a9d6c927334f152a33dd90874f65d6ea5228999abe6a450d3f7813677fa704c"),
    "onnx/audio_encoder_q4.onnx": (245543, "c4cce3370e72262280d00293cac038896050a03a8e9a27e10b061ca97510296e"),
    "onnx/audio_encoder_q4.onnx_data": (189075968, "ba9328e6341360974083085b44b2bba265003bda564740f7c4c23ed9928f17e2"),
}
PACKAGES = ["onnxruntime==1.32.0", "tokenizers==0.23.3", "numpy==2.5.5 ; python_version >= '3.12'", "numpy==2.3.5 ; python_version < '3.12'",
            "pillow==13.0.0", "av==18.1.1"]             # installed without what they ask for but never use here
NEEDED = sum(size for size, _ in FILES.values()) + 250_000_000      # the packages, unpacked
Say = Callable[[str, float], None]                      # what is going on, and how far: 0 to 1


class SetupError(Exception):
    pass


def home() -> Path:
    """The folder of the search. `/find setup E:\\models` puts it on another drive."""
    chosen = os.environ.get("SWAX_SEARCH_HOME", "").strip() or str(_config().get("search_home") or "").strip()
    return Path(chosen).expanduser().resolve() if chosen else paths.swax_home() / "search"


def free() -> int:
    """Bytes free on the drive of the search, whose folder may not be there yet."""
    place = home()
    while not place.exists() and place != place.parent:
        place = place.parent
    return shutil.disk_usage(place).free


def _config() -> dict:
    from swarm import auth
    return auth.load_config()


def remember(**values: object) -> None:
    from swarm import auth
    with auth.changing_config() as cfg:
        cfg.update(values)
        for name in [k for k, v in cfg.items() if v is None]:
            del cfg[name]


def python(place: Path | None = None) -> Path:
    env = (place or home()) / "env"
    return env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def missing_files() -> list[str]:
    folder = home() / MODEL
    out = []
    for name, (size, _) in FILES.items():
        try:
            if (folder / name).stat().st_size != size:
                out.append(name)
        except OSError:
            out.append(name)
    return out


def _env_mark(place: Path | None = None) -> Path:
    return (place or home()) / "env" / "swax-packages.json"


def env_ready(place: Path | None = None, packages: list[str] | None = None) -> bool:
    try:
        return python(place).is_file() and json.loads(_env_mark(place).read_text(encoding="utf-8")) == (packages or PACKAGES)
    except (OSError, ValueError):
        return False


def installed() -> bool:
    return env_ready() and not missing_files()


def still_needed() -> int:
    """Bytes of disk the rest of the download takes."""
    if installed():
        return 0
    folder = home() / MODEL
    here = [(folder / name).with_name(Path(name).name + end) for name in FILES for end in ("", ".part")]
    return max(0, NEEDED - sum(p.stat().st_size for p in here if p.is_file()) - (250_000_000 if env_ready() else 0))


def on() -> bool:
    return _config().get("search_on", True) is not False and installed()


# --------------------------------------------------------------- the model files ---

def _open(name: str, start: int, repo: str = REPO, revision: str = REVISION):
    headers = {"User-Agent": "python"} | ({"Range": f"bytes={start}-"} if start else {})
    return urllib.request.urlopen(urllib.request.Request(f"https://huggingface.co/{repo}/resolve/{revision}/{name}", headers=headers), timeout=60)


def fetch(name: str, folder: Path, got: Callable[[int], None], *, open_url: Callable = _open, tries: int = 30, pause: float = 5.0,
          stopped: Callable[[], bool] = lambda: False, expected: tuple[int, str] | None = None) -> None:
    """One file. A broken connection goes on where it stopped, also after swax was closed. Only a file with the right checksum gets its name."""
    size, sha = expected or FILES[name]
    target = folder / name
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    failed, checked_twice = 0, False
    while True:
        digest, have = hashlib.sha256(), 0
        if part.is_file():
            with part.open("rb") as f:
                while piece := f.read(1 << 20):
                    digest.update(piece)
                    have += len(piece)
        got(min(have, size))
        try:
            if have < size:
                with open_url(name, have) as r, part.open("ab" if have and r.status == 206 else "wb") as f:
                    if have and r.status != 206:                    # the server starts from the beginning
                        digest, have = hashlib.sha256(), 0
                    while piece := r.read(1 << 16):
                        if stopped():
                            raise SetupError("Stopped. The same command goes on from here")
                        f.write(piece)
                        digest.update(piece)
                        have += len(piece)
                        failed = 0
                        got(min(have, size))
            if have == size and digest.hexdigest() == sha:
                part.replace(target)
                return
            if have >= size:                                        # complete but wrong: once more from the start
                part.unlink()
                if checked_twice:
                    raise SetupError(f"{name} does not have the right checksum. Nothing was installed from it")
                checked_twice = True
                continue
            raise OSError("the connection ended early")
        except OSError as exc:
            code = getattr(exc, "code", 0)
            failed += 1
            if (400 <= code < 500 and code not in (408, 416, 429)) or failed > tries:
                raise SetupError(f"Can't download {name}: {exc}. What is here is kept; the same command goes on from here") from None
            if code == 416 and part.is_file():
                part.unlink()
            time.sleep(min(60.0, pause * failed))


# ------------------------------------------------------------ where the model runs ---

def _run(*command: str, cache: Path | None = None) -> None:
    cache = cache or home() / "cache"
    env = {**os.environ, "UV_CACHE_DIR": str(cache), "PIP_CACHE_DIR": str(cache), "UV_LINK_MODE": "copy", "UV_HTTP_TIMEOUT": "300"}
    flags = {"creationflags": 0x08000000} if os.name == "nt" else {}
    done = subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, **flags)
    if done.returncode:
        raise SetupError(f"{Path(command[0]).stem} could not prepare it: {(done.stderr or done.stdout).strip()[-600:]}")


def make_env(place: Path | None = None, packages: list[str] | None = None, needs: str = "onnxruntime, tokenizers, numpy, PIL.Image, av") -> None:
    """A small Python of its own in `place`, with these packages and nothing they would bring along."""
    place, packages = place or home(), packages or PACKAGES
    env, uv, cache = place / "env", shutil.which("uv"), place / "cache"
    program = python(place)
    if not program.is_file():
        _run(*([uv, "venv", "--no-project", "--python", sys.executable, str(env)] if uv else [sys.executable, "-m", "venv", str(env)]), cache=cache)
    install = [uv, "pip", "install", "--python", str(program)] if uv else [str(program), "-m", "pip", "install", "--disable-pip-version-check"]
    _run(*install, "--no-deps", "--only-binary", ":all:", *packages, cache=cache)
    _run(str(program), "-I", "-c", f"import {needs}", cache=cache)
    _env_mark(place).write_text(json.dumps(packages), encoding="utf-8")
    shutil.rmtree(cache, ignore_errors=True)


def _alone(place: Path | None = None):
    """Only one swax downloads at a time. The lock goes away with the program that holds it, also after a crash."""
    lock = sqlite3.connect((place or home()) / "setup.lock", timeout=0, isolation_level=None, check_same_thread=False)
    try:
        lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError:
        lock.close()
        raise SetupError("Another swax is downloading it already") from None
    return lock


def setup(folder: str = "", say: Say = lambda text, part: None, stopped: Callable[[], bool] = lambda: False) -> Path:
    """Downloads what is missing. Can be stopped at any time and run again."""
    if folder:
        place = Path(folder).expanduser().resolve()
        try:
            place.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SetupError(f"Can't use {place}: {exc}") from None
        remember(search_home=str(place))
    place = home()
    place.mkdir(parents=True, exist_ok=True)
    if free() < still_needed():
        raise SetupError(f"{place} has {free() / 1e9:.1f} GB free, and the search needs {still_needed() / 1e9:.1f} GB. "
                         "Choose a folder on another drive: /find setup <folder>")
    lock = _alone()
    try:
        _install(place, say, stopped)
    finally:
        lock.close()
    remember(search_on=True, search_wanted=None)
    say("Ready", 1.0)
    return place


def _install(place: Path, say: Say, stopped: Callable[[], bool]) -> None:
    if not env_ready():
        say("Downloading the program parts (about 80 MB)", 0.0)
        make_env()
    total, done, began, first = sum(size for size, _ in FILES.values()), 0, time.monotonic(), None
    missing = missing_files()
    for name, (size, _) in FILES.items():
        if name in missing:
            def got(have: int, before: int = done, name: str = name) -> None:
                nonlocal first
                now = before + have
                first = now if first is None else first
                speed = (now - first) / max(0.5, time.monotonic() - began)
                left = f", about {max(1, round((total - now) / speed / 60))} min left" if speed > 1000 and now - first > 1_000_000 else ""
                say(f"Downloading Google's EmbeddingGemma 2: {now / 1e6:.0f} of {total / 1e6:.0f} MB{left}", now / total)
            fetch(name, place / MODEL, got, stopped=stopped)
        done += size


class Download:
    """The setup in the background, so that swax can be used meanwhile. One per program."""

    def __init__(self) -> None:
        self.text, self.part, self.problem = "", 0.0, ""
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, folder: str = "", tell: Callable[[], None] = lambda: None) -> None:
        """`tell` is called when there is news, at most about once a second, and at the end."""
        if self.running:
            return
        remember(search_wanted=True)                    # swax may be closed before the end; the next one goes on
        self.text, self.part, self.problem, last = "Starting", 0.0, "", 0.0
        self._stop.clear()

        def say(text: str, part: float) -> None:
            nonlocal last
            self.text, self.part = text, part
            if time.monotonic() - last > 1 or part >= 1:
                last = time.monotonic()
                tell()

        def work() -> None:
            try:
                setup(folder, say, self._stop.is_set)
            except (SetupError, OSError, sqlite3.Error) as exc:
                self.problem = str(exc)
            self.thread = None
            tell()
        self.thread = threading.Thread(target=work, daemon=True, name="swax-search-setup")
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()
        remember(search_wanted=None)


download = Download()


def wanted() -> bool:
    """Said yes to, and not finished: swax was closed before the end, or a new swax needs other packages."""
    cfg = _config()
    return not installed() and (bool(cfg.get("search_wanted")) or (cfg.get("search_on") is True and not missing_files()))

