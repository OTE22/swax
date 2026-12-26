"""How this PC joins the Swax Network (~/.swax/net.json), so swax can reconnect by itself.

Holds no keys and no messages: a name, the relay's address, and how visible you are.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

from swarm import paths as _paths
from swarm.net.social import VALID_VISIBILITIES


@dataclass
class NetPrefs:
    handle: str = ""
    relay: str = ""
    tags: list[str] = field(default_factory=list)
    role: str = "dev"
    visibility: str = "private"
    popup: bool = True
    auto: bool = False              # connect when swax starts
    host_port: int = 0              # run a relay when swax starts (0: no)
    host_anywhere: bool = False     # that relay can also be reached from other networks, over iroh
    hosted: str = ""                # the editor ran the network here last time: "here" or "anywhere"


def _path() -> Path:
    return _paths.swax_home() / "net.json"


def load() -> NetPrefs:
    try:
        raw = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return NetPrefs()
    prefs = NetPrefs()
    if not isinstance(raw, dict):
        return prefs
    for name, default in asdict(prefs).items():
        if type(raw.get(name)) is type(default):
            setattr(prefs, name, raw[name])
    prefs.tags = [str(t) for t in prefs.tags]
    if prefs.visibility not in VALID_VISIBILITIES:
        prefs.visibility = "private"
    if prefs.hosted not in ("here", "anywhere"):
        prefs.hosted = ""
    if not 0 <= prefs.host_port <= 65535:
        prefs.host_port = 0
    return prefs


def update(**changes) -> NetPrefs:
    prefs = load()
    for name, value in changes.items():
        setattr(prefs, name, value)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(asdict(prefs), indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return prefs


class WindowLock:
    """Held by the swax window that is on the network. Two windows share one identity, and the relay
    signs out the older one, so a second window must not connect by itself. The OS frees it on a crash."""

    def __init__(self):
        self._file = None

    def acquire(self) -> bool:
        if self._file is not None:
            return True
        path = _paths.swax_home() / "net.lock"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file = open(path, "a+b")
        except OSError:
            return False
        try:
            if sys.platform == "win32":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            file.close()
            return False
        self._file = file
        return True

    def release(self) -> None:
        file, self._file = self._file, None
        if file is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        file.close()
