"""The speech models: which there are, where they are kept, and how they are fetched.

Everything runs in a small Python environment of its own, like the search by meaning (whose download code this uses),
but neither needs the other. The files are pinned: only one with the right checksum is ever used.
"""

from __future__ import annotations

import os
import platform
import shutil
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from swarm import paths
from swarm.meaning import setup as base
from swarm.meaning.setup import SetupError, remember

PACKAGES = ["sherpa-onnx==2.0.4", "sherpa-onnx-core==2.0.4", "kaldi-native-fbank==1.24.0",
            "onnxruntime==1.32.0 ; sys_platform != 'darwin' or platform_machine == 'arm64'",         # there is none for Macs with Intel
            "miniaudio==1.73", "cffi==2.1.1", "pycparser==3.0",
            "numpy==2.5.5 ; python_version >= '3.12'", "numpy==2.3.5 ; python_version < '3.12'"]
PACKAGES_SIZE = 160_000_000                             # unpacked


@dataclass(frozen=True)
class Speech:
    name: str
    title: str
    about: str
    repo: str
    revision: str
    files: dict[str, tuple[int, str]]                   # name: (bytes, sha256), in the order they are fetched

    @property
    def size(self) -> int:
        return sum(size for size, _ in self.files.values())


MODELS = {m.name: m for m in (
    Speech("cohere", "Cohere Transcribe 2.0 Nano", "Arabic, English and 12 more languages", "csukuangfj/sherpa-onnx-cohere-transcribe-2.0-nano-int8",
           "e8087fbfca7657daa7b26e19b91f4c4ce4f366ac", {
               "tokens.txt": (207432, "21ab6cd6f8e45f78021764f2e904e66434ff3a82508463a7f0a218eada320899"),
               "cohere-encoder.int8.onnx": (754558826, "7625f9d004119645e2060e4838ac89eeece62b7908d69b210a4d33af56723104"),
               "cohere-decoder.int8.onnx": (199935724, "2cf352c3c11f894d5bee528a5adbaa66751dd541655996085e3fb0d7a52ed706")}),
    Speech("whisper", "Whisper Base", "99 languages, small", "csukuangfj/sherpa-onnx-whisper-base", "bb53ee204431c90d314c1cc08d28d23e5b7927cc", {
               "base-tokens.txt": (816730, "b34b360dbb493e781e479794586d661700670d65564001f23024971d1f2fa126"),
               "base-encoder.int8.onnx": (29120534, "0b8fb1304b6109976038efff5ace81720e00386f3ff6b54ee8c75291ca0a1e11"),
               "base-decoder.int8.onnx": (130672026, "9759d217388a01b3a4c7c15533201067b48ae819c4daafc8624e64b9409dc02d")}),
)}


def home() -> Path:
    """Next to the search if the user has put that on another drive, because then this one is probably full too."""
    chosen = os.environ.get("SWAX_VOICE_HOME", "").strip() or str(base._config().get("voice_home") or "").strip()
    if chosen:
        return Path(chosen).expanduser().resolve()
    return (base.home() if base._config().get("search_home") else paths.swax_home()) / "voice"


def free() -> int:
    place = home()
    while not place.exists() and place != place.parent:
        place = place.parent
    return shutil.disk_usage(place).free


def missing(model: Speech) -> list[str]:
    out = []
    for name, (size, _) in model.files.items():
        try:
            if (home() / model.name / name).stat().st_size != size:
                out.append(name)
        except OSError:
            out.append(name)
    return out


def ready(name: str) -> bool:
    return name in MODELS and base.env_ready(home(), PACKAGES) and not missing(MODELS[name])


def chosen() -> str:
    """The model in use, or "" when there is none yet."""
    name = str(base._config().get("voice_model") or "")
    return name if ready(name) else next((n for n in MODELS if ready(n)), "")


def still_needed(model: Speech) -> int:
    folder = home() / model.name
    here = [folder / f"{name}{end}" for name in model.files for end in ("", ".part")]
    return max(0, model.size - sum(p.stat().st_size for p in here if p.is_file())) + (0 if base.env_ready(home(), PACKAGES) else PACKAGES_SIZE)


def setup(name: str, folder: str = "", say: base.Say = lambda text, part: None, stopped: Callable[[], bool] = lambda: False) -> Path:
    """Downloads what is missing. Can be stopped at any time and run again."""
    if name not in MODELS:
        raise SetupError(f"There is no speech model {name!r}")
    model = MODELS[name]
    if folder:
        remember(voice_home=str(Path(folder).expanduser().resolve()))
    place = home()
    try:
        place.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SetupError(f"Can't use {place}: {exc}") from None
    if free() < still_needed(model):
        raise SetupError(f"{place} has {free() / 1e9:.1f} GB free, and {model.title} needs {still_needed(model) / 1e9:.1f} GB. Choose a folder on another drive")
    lock = base._alone(place)
    try:
        if not base.env_ready(place, PACKAGES):
            say("Downloading the program parts (about 60 MB)", 0.0)
            needs = "sherpa_onnx, kaldi_native_fbank, miniaudio, numpy"
            if sys.platform != "darwin" or platform.machine() == "arm64":           # as in PACKAGES
                needs += ", onnxruntime"
            base.make_env(place, PACKAGES, needs)
        _files(model, place / model.name, say, stopped)
    finally:
        lock.close()
    remember(voice_model=name)
    say("Ready", 1.0)
    return place


def _files(model: Speech, folder: Path, say: base.Say, stopped: Callable[[], bool]) -> None:
    done, began, first, todo = 0, time.monotonic(), None, missing(model)
    for name, want in model.files.items():
        if name in todo:
            def got(have: int, before: int = done) -> None:
                nonlocal first
                now = before + have
                first = now if first is None else first
                speed = (now - first) / max(0.5, time.monotonic() - began)
                left = f", about {max(1, round((model.size - now) / speed / 60))} min left" if speed > 1000 and now - first > 1_000_000 else ""
                say(f"Downloading {model.title}: {now / 1e6:.0f} of {model.size / 1e6:.0f} MB{left}", now / model.size)
            base.fetch(name, folder, got, open_url=lambda n, start: base._open(n, start, model.repo, model.revision), stopped=stopped, expected=want)
        done += want[0]


class Download:
    """The setup in the background, so that swax can be used meanwhile."""

    def __init__(self) -> None:
        self.text, self.part, self.problem, self.model = "", 0.0, "", ""
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, name: str, folder: str = "", tell: Callable[[], None] = lambda: None) -> None:
        """`tell` is called when there is news, at most about once a second, and at the end."""
        if self.running:
            return
        self.text, self.part, self.problem, self.model, last = "Starting", 0.0, "", name, 0.0
        self._stop.clear()

        def say(text: str, part: float) -> None:
            nonlocal last
            self.text, self.part = text, part
            if time.monotonic() - last > 1:
                last = time.monotonic()
                tell()

        def work() -> None:
            try:
                setup(name, folder, say, self._stop.is_set)
            except (SetupError, OSError, sqlite3.Error) as exc:
                self.problem = str(exc)
            self.thread = None
            tell()
        self.thread = threading.Thread(target=work, daemon=True, name="swax-voice-setup")
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()


download = Download()
