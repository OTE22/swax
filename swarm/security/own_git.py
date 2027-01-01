"""Programs that the git settings of a folder name.

`.git/config` can say that git must start a program to look at the files (core.fsmonitor, a filter, a diff of its own). swax asks git
about the folder by itself, before the user has allowed anything. In a folder from somebody else (unpacked, on a shared disk, or a
repository hidden as ordinary files inside a clone) that would be their program. So these settings count as something the folder brings,
see trust.py: until the user has said yes, swax does not run git there. Nothing is changed in the settings or for the user's own git.

    programs(where)     {setting: what it starts}, also of the files it includes and of submodules
    check(where)        raises Unknown if there are some and the user has not said yes
    argv(where, ...)    check(), and the command: without hooks, which swax's own looking around has no need of

Hooks (.git/hooks) run only for what the user lets git do, such as a commit; many projects have some, so they lead to no question.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

_STARTS = re.compile(r"(?is)core\.fsmonitor|diff\.external|diff\..+\.(?:command|textconv)|filter\..+\.(?:clean|smudge|process)|merge\..+\.driver|"
                     r"gpg\.(?:.+\.)?(?:program|defaultkeycommand)")
# A clone without all objects (git clone --filter) gets what is missing in the middle of a diff, and then these count too.
_FETCHES = re.compile(r"(?is)core\.(?:sshcommand|gitproxy|askpass)|credential\.(?:.+\.)?helper|remote\..+\.(?:uploadpack|vcs)|protocol\.(?:.+\.)?allow")
_MAYBE = re.compile(rb"(?i)fsmonitor|external|\[\s*(?:diff|filter|merge|gpg|include)|promisor|partialclone")       # without these words there is nothing to find
_LFS = re.compile(r"git-lfs (?:clean|smudge)(?: --skip)?(?: --)? %f|git-lfs filter-process(?: --skip)?")
_YES_NO = {"", "true", "false", "yes", "no", "on", "off", "0", "1"}
_GITLINK = b"\x00\x00\xe0\x00"      # the mode of a submodule in git's index
_HEAD = re.compile(rb"ref:[ \t\r\n]*refs/.*|[0-9a-fA-F]{40}.*", re.S)
_DEEP = 12
_known: dict[tuple, dict[str, str]] = {}            # (file, time, size) -> its settings


REFUSED = "swax does not run git here"


class Unknown(OSError):
    """Git is not run here."""


def _run(args: list[str], where: Path) -> bytes:
    flags = {"creationflags": 0x08000000} if os.name == "nt" else {}
    return subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=where, capture_output=True, stdin=subprocess.DEVNULL, timeout=10, check=True, **flags).stdout


def _text(file: Path) -> bytes:
    try:
        return file.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return b""


def _names(file: Path) -> str:
    """The folder that a .git file or a commondir names: git takes off only the end of the line."""
    return os.fsdecode(_text(file)).rstrip("\r\n")


def _common(folder: Path) -> Path:
    """A work tree has the settings, objects and refs of its repository."""
    said = _names(folder / "commondir")
    return (folder / said).resolve() if said else folder


def _whole(folder: Path) -> bool:
    """Git's own rules for a repository (is_git_directory), or stricter."""
    head, common = folder / "HEAD", _common(folder)
    return (not head.is_symlink() and _HEAD.fullmatch(_text(head)[:255]) is not None
            and all((common / name).is_dir() and os.access(common / name, os.X_OK) for name in ("objects", "refs")))


def _git_folders(where: Path) -> list[Path]:
    """As git looks for it, from here upward: .git, or a folder that is a repository itself. Git goes past one that is broken, so all
    are taken up to the first that is surely whole: one too many leads to a question at most, one too few would start a program."""
    found = []
    for folder in (where, *where.parents):
        dot = folder / ".git"
        if dot.is_file():                       # git goes there, or stops with an error
            return [*found, (folder / _names(dot).removeprefix("gitdir: ")).resolve()]
        for maybe in (dot, folder):
            if maybe == dot and dot.is_dir() or os.path.lexists(maybe / "HEAD"):
                found.append(maybe)
                if _whole(maybe):
                    return found
    return found


def _settings(file: Path, deep: int = 0) -> dict[str, str]:
    """All settings of this file and of those it includes, whatever the condition is: a branch can change."""
    raw = _text(file)
    if not _MAYBE.search(raw):
        return {}
    if deep > _DEEP:
        raise ValueError("the settings include each other")
    stat = file.stat()
    key = (str(file), stat.st_mtime_ns, stat.st_size)
    if key not in _known:
        if len(_known) > 500:
            _known.clear()
        pairs = [line.partition("\n") for line in _run(["config", "--file", str(file), "--null", "--list"], file.parent).decode("utf-8", "replace").split("\0") if line]
        _known[key] = {f"{name}\0{n}": value for n, (name, _, value) in enumerate(pairs)}       # the same name can be there twice
    out = {}
    for name, value in _known[key].items():
        out[f"{file}\0{name}"] = value
        if re.fullmatch(r"(?is)include(?:if\..+)?\.path", name.split("\0")[0]):
            more = Path(os.path.expanduser(value))
            more = Path(os.path.normpath(file.parent / more))
            if more != file:
                out |= _settings(more, deep + 1)
    return out


def _submodules(folders: list[Path], where: Path) -> dict[str, Path]:
    """git status looks into them too, with the settings that they have. By their path in the repository: two can have the same name."""
    if not any(_GITLINK in _text(index) for folder in folders for index in (folder / "index", *folder.glob("sharedindex.*"))):
        return {}
    top = Path(_run(["rev-parse", "--show-toplevel"], where).decode("utf-8", "replace").rstrip("\r\n"))
    rows = _run(["ls-files", "--stage", "-z"], top).split(b"\0")
    found = [row.partition(b"\t")[2].decode("utf-8", "surrogateescape") for row in rows if row.startswith(b"160000 ")]
    return {name: top / name for name in found if os.path.lexists(top / name / ".git")}


def programs(where: str | Path, _deep: int = 0) -> dict[str, str]:
    try:
        here = Path(where).resolve()
        folders = _git_folders(here)
        files = dict.fromkeys(file for folder in folders for file in (_common(folder) / "config", folder / "config.worktree"))
        found = [(k.split("\0")[1], v) for file in files for k, v in _settings(file).items()]
        partial = any(re.fullmatch(r"(?is)remote\..+\.promisor|extensions\.partialclone", k) for k, _ in found)
        out = {}
        for key, value in found:
            low = key.lower()
            if (_STARTS.fullmatch(key) and not (low == "core.fsmonitor" and value.lower() in _YES_NO) and not (low.startswith("filter.lfs.") and _LFS.fullmatch(value))
                    or partial and (_FETCHES.fullmatch(key) or low.startswith("remote.") and low.endswith("url") and "::" in value)):
                if value.strip():
                    out[key if key not in out else f"{key} ({len(out)})"] = value
        if out:
            return out                      # git is not asked about submodules by then
        if _deep < _DEEP:
            for name, sub in _submodules(folders, here).items():
                out |= {f"{name}: {k}": v for k, v in programs(sub, _deep + 1).items()}
        return out
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"settings that can't be read": type(exc).__name__}


def digest(found: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(found.items())).encode()).hexdigest()


def check(where: str | Path) -> None:
    from swarm.security import trust
    from swarm.security.shown import shown
    found = programs(where)
    if found and not trust.git_known(where, digest(found)):
        name, value = next(iter(found.items()))
        raise Unknown(f"{REFUSED}: the git settings of this folder start a program ({shown(name, 80)} = {shown(value, 160)}), and the user has not "
                      "said yes to that. They can: start `swax` in this folder in a terminal, or use --trust")


def argv(where: str | Path, *args: str) -> list[str]:
    check(where)
    return ["git", "-c", "core.hooksPath=/dev/null", *args]
