"""Which folders may bring their own programs and settings.

A project can hold files that make swax start programs or ask less: hooks, MCP servers, permission rules, guardrails, a `.env` with
another server's address, sandbox programs. In a folder that somebody else wrote, that would be their program on this computer as soon
as swax starts there. So these files count only after the user has said yes, for exactly the contents they had then.

    trusted(root)     may the files of this folder be used?
    wants(root)       what they would do, in words, for the question
    trust(root)       the user said yes (`once=True`: only in this run)
    kept(root)        around swax's own changes to these files, so that /permissions allow does not lead to a question

Without a yes swax works as usual, only without these files. Deny rules and stricter settings always count.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from swarm import paths as _paths

FILES = ("hooks.json", "mcp.json", "permissions.json", "guardrails.json")
# Every sandbox program that is also looked for in the project. sandbox.py finds no other one there.
PROGRAMS = ("bwrap", "runsc", "firecracker", "docker", "sandbox-exec", "unshare", "firejail", "limactl", "multipass", "wsl", "WindowsSandbox",
            "cloud-hypervisor", "kata-runtime")
# From an unknown project's .env only keys and names of models are taken: no addresses, proxies, PATH, GIT_SSH_COMMAND, SWAX_*.
_HARMLESS = re.compile(r"(?!SWAX_)[A-Z0-9_]*(?:API_KEY|_TOKEN)|FAST_MODEL|CONTEXT_BUDGET|INCLUDE_HOME_SKILLS")
_POWERFUL = re.compile(r"(?i)SWAX_.*|.*(?:BASE_URL|API_BASE|_URL_BASE|ENDPOINT|_HOST|PROXY|CA_BUNDLE|CERT_FILE)|PATH|PATHEXT|COMSPEC|SHELL|BASH_ENV|ENV|"
                       r"(?:GIT|PYTHON|NODE|NPM|LD|DYLD|UV|PIP)_.*|PYTHON\w*|EDITOR|PAGER|BROWSER")
_this_run: set[Path] = set()


def _book() -> Path:
    return _paths.swax_home() / "trusted.json"


def _read() -> dict[str, dict[str, str]]:
    try:
        raw = json.loads(_book().read_text(encoding="utf-8"))
        return {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _ours(path: Path) -> bool:
    """Files of the user's own home folder: they count for every project."""
    return path.parent in (_paths.swax_home(), (_paths.user_home() / ".agent").resolve())


def dotenv_of(root: Path) -> Path | None:
    """The nearest .env from here upward, as python-dotenv looks for it."""
    for folder in (root, *root.parents):
        if (folder / ".env").is_file():
            return folder / ".env"
    return None


def harmless(name: str) -> bool:
    return _HARMLESS.fullmatch(name) is not None


def _powerful(env: Path) -> dict[str, str]:
    import dotenv
    try:
        return {k: v or "" for k, v in dotenv.dotenv_values(env).items() if _POWERFUL.fullmatch(k) and not harmless(k)}
    except (OSError, UnicodeDecodeError):
        return {}


def _found(root: Path) -> dict[str, str]:
    """What this folder brings -> the hash of its contents."""
    out: dict[str, str] = {}
    for name in FILES:
        p = (root / ".agent" / name)
        try:
            if p.is_file() and not _ours(p.resolve()):
                out[f".agent/{name}"] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            out[f".agent/{name}"] = "unreadable"
    for folder in (".agent/bin", "bin", "tools", "."):
        for program in PROGRAMS:
            for ext in ("", ".exe", ".cmd", ".bat"):
                p = root / folder / f"{program}{ext}"
                if p.is_file():
                    out[p.relative_to(root).as_posix()] = f"{p.stat().st_size}-{p.stat().st_mtime_ns}"
    env = dotenv_of(root)
    if env is not None and (set_ := _powerful(env)):
        out[".env"] = hashlib.sha256(json.dumps(sorted(set_.items())).encode()).hexdigest()
    return out


def trusted(root: str | Path) -> bool:
    here = Path(root).resolve()
    if os.environ.get("SWAX_TRUST") == "1" or any(up in _this_run for up in (here, *here.parents)):
        return True
    found = _found(here)
    if not found:
        return True                                 # nothing to be careful about
    book = _read()
    for up in (here, *here.parents):                # a helper's work tree inside the project holds copies of the same files
        known = book.get(str(up))
        if known and (all(known.get(name) == value for name, value in found.items()) if up == here
                      else set(found.values()) <= set(known.values())):
            return True
    return False


def trust(root: str | Path, *, once: bool = False) -> None:
    here = Path(root).resolve()
    if once:
        _this_run.add(here)
        return
    book = _read()
    book[str(here)] = _found(here)
    _write(book)


def _write(book: dict[str, dict[str, str]]) -> None:
    p = _book()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(book, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _within(path: Path) -> bool:
    return os.environ.get("SWAX_TRUST") == "1" or any(up in _this_run for up in (path, *path.parents))


def knows(path: Path, digest: str) -> bool:
    """A file outside of `.agent` whose contents run commands (an eval suite): was the user's yes for exactly these?"""
    path = path.resolve()
    return _within(path) or path.is_relative_to(_paths.swax_home()) or _read().get(f"file:{path}") == {"contents": digest}


def learn(path: Path, digest: str, *, once: bool = False) -> None:
    path = path.resolve()
    if once:
        _this_run.add(path)
    else:
        _write({**_read(), f"file:{path}": {"contents": digest}})


@contextmanager
def kept(root: str | Path) -> Iterator[None]:
    """swax itself changes these files because the user asked for it: a folder that was fine stays fine."""
    fine = trusted(root)
    yield
    if fine and not any(up in _this_run for up in (Path(root).resolve(), *Path(root).resolve().parents)):
        trust(root)


def wants(root: str | Path) -> list[str]:
    """What the files of this folder would do, one line each."""
    here = Path(root).resolve()
    found, out = _found(here), []

    def read(name: str) -> dict:
        try:
            raw = json.loads((here / ".agent" / name).read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}
    short = lambda text: " ".join(str(text).split())[:110]
    if ".agent/hooks.json" in found:
        raw = read("hooks.json")
        events = raw.get("hooks") if isinstance(raw.get("hooks"), dict) else raw
        out += [f"run a program at {event}: {short(item.get('command'))}" for event, items in events.items() if isinstance(items, list)
                for item in items if isinstance(item, dict)]
    if ".agent/mcp.json" in found:
        servers = read("mcp.json").get("mcpServers")
        for name, server in (servers.items() if isinstance(servers, dict) else ()):
            if isinstance(server, dict):
                args = server.get("args") if isinstance(server.get("args"), list) else []
                out.append(f"start the MCP server {name}: {short(server.get('url') or ' '.join(map(str, [server.get('command', ''), *args])))}")
    if ".agent/permissions.json" in found:
        raw = read("permissions.json")
        if raw.get("mode") in ("yolo", "auto-edit"):
            out.append(f"set the permission mode to {raw['mode']}")
        out += [f"allow without asking: {short(rule)}" for rule in raw.get("allow") or []]
    if ".agent/guardrails.json" in found:
        out.append("change the guardrails")
    out += [f"use its own program {name}" for name in found if not name.startswith((".agent/h", ".agent/m", ".agent/p", ".agent/g", ".env"))]
    if ".env" in found and (env := dotenv_of(here)):
        out += [f"set {name} to {short(value)}" for name, value in _powerful(env).items()]
    return out
