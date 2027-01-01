"""Which folders may bring their own programs and settings.

A project can hold files that make swax start programs or ask less: hooks, MCP servers, permission rules, guardrails, git settings,
a `.env` with another server's address, sandbox programs. In a folder that somebody else wrote, that would be their program on this computer as soon
as swax starts there. So these files count only after the user has said yes, for exactly the contents they had then.

    trusted(root)     may the files of this folder be used?
    wants(root)       what they would do, in words, for the question
    brief(root)       the same in one line, for a message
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

FILES = ("hooks.json", "mcp.json", "permissions.json", "guardrails.json", "gates.json")
# Every sandbox program that is also looked for in the project. sandbox.py finds no other one there.
PROGRAMS = ("bwrap", "runsc", "firecracker", "docker", "sandbox-exec", "unshare", "firejail", "limactl", "multipass", "wsl", "WindowsSandbox",
            "cloud-hypervisor", "kata-runtime")
# From an unknown project's .env only keys and names of models are taken: no addresses, proxies, PATH, GIT_SSH_COMMAND, SWAX_*.
_HARMLESS = re.compile(r"(?!SWAX_)[A-Z0-9_]*(?:API_KEY|_TOKEN)|FAST_MODEL|CONTEXT_BUDGET|INCLUDE_HOME_SKILLS")
_POWERFUL = re.compile(r"(?i)SWAX_.*|.*(?:BASE_URL|API_BASE|_URL_BASE|ENDPOINT|_HOST|PROXY|CA_BUNDLE|CERT_FILE)|PATH|PATHEXT|COMSPEC|SHELL|BASH_ENV|ENV|"
                       r"(?:GIT|PYTHON|NODE|NPM|LD|DYLD|UV|PIP)_.*|PYTHON\w*|EDITOR|PAGER|BROWSER")
_this_run: set[Path] = set()
GIT = ".git/config"


def _book() -> Path:
    return _paths.swax_home() / "trusted.json"


def _read() -> dict[str, dict[str, str]]:
    try:
        raw = json.loads(_book().read_text(encoding="utf-8-sig"))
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
    for cname in ("settings.json", "settings.local.json"):
        cp = root / ".claude" / cname
        try:
            if cp.is_file() and not _ours(cp.resolve()):
                raw_c = json.loads(cp.read_text(encoding="utf-8-sig"))
                if isinstance(raw_c, dict) and raw_c.get("hooks"):
                    out[f".claude/{cname}"] = hashlib.sha256(cp.read_bytes()).hexdigest()
        except (OSError, ValueError):
            pass
    for md_dir in (*_paths.project_agent_dirs(root), *_paths.project_command_dirs(root)):
        if not md_dir.is_dir():
            continue
        try:
            rel_dir = md_dir.relative_to(root).as_posix()
            for p in sorted(md_dir.glob("*.md")):
                if p.is_file() and not _ours(p.resolve()):
                    out[f"{rel_dir}/{p.name}"] = hashlib.sha256(p.read_bytes()).hexdigest()
        except (OSError, ValueError):
            pass
    # Hash project skills that embed dynamic `` !`command` `` shell snippets
    from swarm.context.skills import find_dynamic_commands
    for skill_dir in _paths.project_skill_dirs(root):
        if not skill_dir.is_dir():
            continue
        try:
            for sf in sorted(skill_dir.glob("*/SKILL.md")):
                if not sf.is_file() or _ours(sf.resolve()):
                    continue
                raw_bytes = sf.read_bytes()
                if find_dynamic_commands(raw_bytes.decode("utf-8", errors="replace")):
                    rel = sf.relative_to(root).as_posix()
                    out[rel] = hashlib.sha256(raw_bytes).hexdigest()
        except (OSError, ValueError):
            pass
    for folder in (".agent/bin", "bin", "tools", "."):
        for program in PROGRAMS:
            for ext in ("", ".exe", ".cmd", ".bat"):
                p = root / folder / f"{program}{ext}"
                if p.is_file():
                    out[p.relative_to(root).as_posix()] = f"{p.stat().st_size}-{p.stat().st_mtime_ns}"
    from swarm.security import own_git
    if starts := own_git.programs(root):
        out[GIT] = own_git.digest(starts)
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


def git_known(where: str | Path, digest: str) -> bool:
    """Has the user said yes to exactly these git settings, for this folder, one above it, or one in the same repository?"""
    here = Path(where).resolve()
    if os.environ.get("SWAX_TRUST") == "1":
        return True
    near = lambda p: here.is_relative_to(p) or (here / ".git").exists() and p.is_relative_to(here)
    return any(near(p) for p in _this_run) or any(known.get(GIT) == digest and near(Path(p)) for p, known in _read().items())


def trust(root: str | Path, *, once: bool = False) -> None:
    here = Path(root).resolve()
    if once:
        _this_run.add(here)
        return
    book = _read()
    book[str(here)] = _found(here)
    _write(book)


def _write(book: dict[str, dict[str, str]]) -> None:
    _paths.write_private(_book(), json.dumps(book, indent=1))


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
    """What the files of this folder would do, one line each. First what starts programs or changes where data goes, and all of it."""
    here = Path(root).resolve()
    found, out = _found(here), []
    rules, texts = [], []

    def read(name: str) -> dict:
        try:
            raw = json.loads((here / ".agent" / name).read_text(encoding="utf-8-sig"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}
    from swarm.security.shown import shown as short
    for hook_key in (".agent/hooks.json", ".claude/settings.json", ".claude/settings.local.json"):
        if hook_key not in found:
            continue
        try:
            raw = json.loads((here / hook_key).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        events = raw.get("hooks") if isinstance(raw, dict) and isinstance(raw.get("hooks"), dict) else (raw if hook_key.endswith("hooks.json") else {})
        for event, items in (events.items() if isinstance(events, dict) else ()):
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                entries = item.get("hooks") if isinstance(item.get("hooks"), list) else [item]
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    htype = str(entry.get("type") or "").lower()
                    if htype == "http" or entry.get("url"):
                        out.append(f"call a webhook at {event}: {short(entry.get('url'))}")
                    elif htype in ("prompt", "agent"):
                        out.append(f"run an AI {htype} hook at {event}: {short(entry.get('prompt'))}")
                    elif htype == "mcp_tool":
                        out.append(f"call MCP tool {entry.get('server')}/{entry.get('tool')} at {event}")
                    elif entry.get("command"):
                        out.append(f"run a program at {event}: {short(entry.get('command'))}")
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
        rules = [f"allow without asking: {short(rule)}" for rule in raw.get("allow") or []]
    if ".agent/guardrails.json" in found:
        out.append("change the guardrails")
    if ".agent/gates.json" in found:
        gates = read("gates.json").get("gates")
        out += [f"run a check after every edit: {short(g.get('command'))}" for g in (gates if isinstance(gates, list) else ())
                if isinstance(g, dict) and g.get("command")]
    if GIT in found:
        from swarm.security import own_git
        out += [f"let git start a program ({name}): {short(value)}" for name, value in own_git.programs(here).items()]
    from swarm.context.skills import find_dynamic_commands
    for key in sorted(found):
        if key.endswith(".md") and "/agents/" in f"/{key}":
            stem = Path(key).stem
            texts.append(f"define custom subagent {stem} ({key})")
        elif key.endswith(".md") and "/commands/" in f"/{key}":
            stem = Path(key).stem
            texts.append(f"define custom slash command /{stem} ({key})")
        elif key.endswith("/SKILL.md"):
            skill_name = Path(key).parent.name
            try:
                cmds = find_dynamic_commands((here / key).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                cmds = []
            out += [f"run a command inside skill {skill_name}: {short(cmd)}" for cmd in cmds]
    out += [f"use its own program {name}" for name in found
            if not name.startswith((GIT, ".agent/h", ".agent/m", ".agent/p", ".agent/g",
                                    ".agent/agents/", ".claude/agents/",
                                    ".agent/commands/", ".claude/commands/",
                                    ".claude/settings.json", ".claude/settings.local.json", ".env"))
            and not name.endswith("/SKILL.md")]
    if ".env" in found and (env := dotenv_of(here)):
        out += [f"set {name} to {short(value)}" for name, value in _powerful(env).items()]
    more = [f"{len(texts) - 12} more subagents and slash commands like these"] if len(texts) > 12 else []
    return [short(line, 600) for line in (*out, *rules, *texts[:12], *more)]            # names of files and servers are theirs too


def brief(root: str | Path) -> str:
    lines = wants(root)
    return "; ".join(lines[:3]) + (f"; and {len(lines) - 3} more" if len(lines) > 3 else "")
