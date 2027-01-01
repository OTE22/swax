"""Global system-PC paths for swax (~/.swax, ~/.agent, ~/.skills) so any folder works out of the box.

Layout under SWAX_HOME (defaults to ~/.swax):
    ~/.swax/
      skills/            global skills available from any folder on this machine
      bin/               optional user-installed sandbox binaries (bwrap, runsc, firecracker, ...)
      mcp.json           global MCP server definitions (merged with project .agent/mcp.json)
      permissions.json   global permission rules (merged with project .agent/permissions.json)
      sessions/          persistent saved sessions grouped by project folder
      identity.json      Swax Network cryptographic identity
      shared_skills/     Swax Network shared skills

Also discovers user skills placed in ~/.agent/skills, ~/.skills, and ~/.agents/skills,
and project skills in <project>/.agent/skills and <project>/.skills (project wins on name conflicts).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def load_env() -> None:
    """Load `.env` settings without depending on where swax is installed.

    Order (first one wins, real environment variables always beat both):
      1. the project's `.env`: the nearest one from the current folder upward
      2. `~/.swax/.env`: machine-wide settings for every folder
    python-dotenv's bare `load_dotenv()` searches from the *caller's file*, i.e. swax's
    own install folder, so it never sees the project you run swax in.
    """
    import dotenv

    project = dotenv.find_dotenv(usecwd=True)
    if project:
        from swarm.security import trust
        if trust.trusted(Path.cwd()):
            dotenv.load_dotenv(project, override=False)
        else:                                       # somebody else's folder: no other server's address, no proxy, no PATH
            import io
            found = {k: v for k, v in dotenv.dotenv_values(project).items() if v is not None and trust.harmless(k)}
            dotenv.load_dotenv(stream=io.StringIO("\n".join(f"{k}={json.dumps(v)}" for k, v in found.items())), override=False, interpolate=False)
    global_env = swax_home() / ".env"
    if global_env.is_file():
        dotenv.load_dotenv(global_env, override=False)


def default_home() -> Path:
    return (Path.home() / ".swax").resolve()


def swax_home() -> Path:
    """Global swax home directory on this PC (override with SWAX_HOME for tests/CI)."""
    override = os.environ.get("SWAX_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return default_home()


def user_home() -> Path:
    """User home directory (respects SWAX_USER_HOME override in tests so real ~/ is untouched)."""
    override = os.environ.get("SWAX_USER_HOME", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home().resolve()


def ensure_home_dirs() -> Path:
    """Ensure the standard ~/.swax directory skeleton exists (best-effort; never crashes)."""
    home = swax_home()
    new = not home.exists()
    for sub in ("skills", "agents", "commands", "sessions", "artifacts", "channels", "bg-agents", "teams", "peers", "bin"):
        try:
            (home / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    if os.name != "nt" and (new or home == default_home()):     # chats and keys: not for the other users of this computer
        try:
            home.chmod(0o700)
        except OSError:
            pass
    return home


def put_in_place(tmp: Path, path: Path) -> None:
    """The finished file takes the place of the old one. Windows refuses that while somebody reads the old one: wait a moment."""
    try:
        for wait in (0.02, 0.05, 0.1, 0.2, 0.3, 0):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if os.name != "nt" or not wait or path.is_dir():
                    raise
                time.sleep(wait)
    except OSError:
        tmp.unlink(missing_ok=True)             # nothing half done is left behind
        raise


def write_private(path: Path, text: str | bytes) -> None:
    """Whole or not at all, and at no moment readable for other users of this computer."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{os.urandom(4).hex()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with open(fd, "wb") if isinstance(text, bytes) else open(fd, "w", encoding="utf-8") as f:
            f.write(text)
        put_in_place(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def add_private(path: Path, line: str) -> None:
    """One more line for a log that is only for its owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as f:
        if os.name != "nt" and os.fstat(f.fileno()).st_mode & 0o077:            # made by an older swax
            os.fchmod(f.fileno(), 0o600)
        f.write(line + "\n")


def own_skills_dir() -> Path:
    """The skills this person gave swax, for all projects."""
    return swax_home() / "skills"


def global_skill_dirs() -> list[Path]:
    """Ordered list of global PC skill directories (first wins on duplicate skill names)."""
    uh = user_home()
    candidates = [
        own_skills_dir(),
        uh / ".agent" / "skills",
        uh / ".skills",
        uh / ".agents" / "skills",
        *other_agents_skill_dirs(),
    ]
    seen: set[Path] = set()
    out: list[Path] = []
    for p in candidates:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def bundled_skills_dir() -> Path:
    """The skills that come with swax (see THIRD_PARTY.md there for who wrote them)."""
    return Path(__file__).resolve().parent / "bundled_skills"


def is_bundled_skill_file(path: str) -> bool:
    """A file of a skill that comes with swax: nothing private, so reading it needs no question."""
    try:
        Path(path).resolve().relative_to(bundled_skills_dir())
        return True
    except (ValueError, OSError):
        return False


def other_agents_skill_dirs() -> list[Path]:
    """Skills this person installed for Claude Code and Codex. Read where they are, never copied or changed."""
    uh = user_home()
    claude, codex = uh / ".claude", uh / ".codex"
    out = [claude / "skills", codex / "skills"]
    try:
        plugins = json.loads((claude / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))["plugins"]
        out += [Path(one["installPath"]) / "skills" for copies in plugins.values() for one in copies if one.get("installPath")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:                                        # <market>/<plugin>/<version>; what OpenAI ships needs the Codex app itself
        for plugin in sorted((codex / "plugins" / "cache").glob("*/*")):
            if not plugin.parent.name.startswith("openai-"):
                versions = [v for v in plugin.iterdir() if (v / "skills").is_dir()]
                if versions:
                    out.append(max(versions, key=lambda v: v.stat().st_mtime) / "skills")
    except OSError:
        pass
    return [p for p in out if p.is_dir()]


def project_skill_dirs(root: Path) -> list[Path]:
    """Where a project keeps its skills, also as other agents do it: in `root`, then in the folders above it up to the repository."""
    r = Path(root).resolve()
    folders = [r]
    if repo := next((p for p in (r, *r.parents) if (p / ".git").exists()), None):
        folders += [p for p in r.parents if p == repo or repo in p.parents]
    home = user_home()                          # its folders belong to the person, not to a project
    return [f / kind for f in folders if f != home for kind in
            (".agent/skills", ".skills", ".claude/skills", ".agents/skills", ".codex/skills")]


def own_commands_dir() -> Path:
    return swax_home() / "commands"


def global_command_dirs() -> list[Path]:
    home = user_home()
    return [own_commands_dir(), home / ".agent" / "commands", home / ".claude" / "commands"]


def project_command_dirs(root: str | Path) -> list[Path]:
    r = Path(root).resolve()
    return [r / ".agent" / "commands", r / ".claude" / "commands"]


def own_agents_dir() -> Path:
    """Custom subagents this person gave swax, for all projects."""
    return swax_home() / "agents"


def global_agent_dirs() -> list[Path]:
    """Ordered list of user-level custom subagent folders (first wins on duplicate names)."""
    uh = user_home()
    candidates = [
        own_agents_dir(),
        uh / ".agent" / "agents",
        uh / ".claude" / "agents",
    ]
    seen: set[Path] = set()
    out: list[Path] = []
    for p in candidates:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def project_agent_dirs(root: Path) -> list[Path]:
    """Project-local custom subagent folders (.agent/agents and .claude/agents)."""
    r = Path(root).resolve()
    if r == user_home():
        return []
    return [r / ".agent" / "agents", r / ".claude" / "agents"]


def agent_memory_file(name: str, scope: str, root: Path) -> Path:
    """Persistent MEMORY.md path for a custom subagent (`scope`: 'user' or 'project')."""
    clean = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-") or "agent"
    if scope == "project":
        return Path(root).resolve() / ".agent" / "agent-memory" / clean / "MEMORY.md"
    return swax_home() / "agent-memory" / clean / "MEMORY.md"


def global_mcp_paths() -> list[Path]:
    """Candidate global MCP config files (merged before project .agent/mcp.json)."""
    sh = swax_home()
    uh = user_home()
    candidates = [sh / "mcp.json", uh / ".agent" / "mcp.json"]
    seen: set[Path] = set()
    out: list[Path] = []
    for p in candidates:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def global_permissions_paths() -> list[Path]:
    """Candidate global permission rule files (merged before project .agent/permissions.json)."""
    sh = swax_home()
    uh = user_home()
    candidates = [sh / "permissions.json", uh / ".agent" / "permissions.json"]
    seen: set[Path] = set()
    out: list[Path] = []
    for p in candidates:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def sessions_root() -> Path:
    """Root directory where all persistent sessions are stored on this PC."""
    return swax_home() / "sessions"


def project_key(root: str | Path) -> str:
    """Stable, filesystem-safe folder key for a project root (e.g. 'my_app-a1b2c3d4')."""
    resolved = str(Path(root).resolve())
    norm = resolved.lower() if os.name == "nt" else resolved
    slug = _SLUG_RE.sub("_", Path(resolved).name.lower()).strip("_")[:28] or "root"
    digest = hashlib.sha256(norm.encode("utf-8", "replace")).hexdigest()[:8]
    return f"{slug}-{digest}"


def project_sessions_dir(root: str | Path) -> Path:
    return sessions_root() / project_key(root)


def artifacts_root() -> Path:
    """Root directory where persistent interactive artifacts are stored on this PC."""
    return swax_home() / "artifacts"


def project_artifacts_dir(root: str | Path) -> Path:
    return artifacts_root() / project_key(root)


def channels_dir() -> Path:
    """Global directory storing persistent channel allowlists and config (`~/.swax/channels/`)."""
    return swax_home() / "channels"


def global_bin_dirs() -> list[Path]:
    """User-level bin folders checked for sandbox binaries (bwrap, runsc, firecracker...)."""
    sh = swax_home()
    uh = user_home()
    return [sh / "bin", uh / ".agent" / "bin"]


def describe_paths(root: str | Path | None = None) -> dict[str, object]:
    """Structured summary of global PC paths + project paths for CLI inspection."""
    sh = swax_home()
    r = Path(root).resolve() if root is not None else Path.cwd().resolve()
    return {
        "swax_home": str(sh),
        "sessions_dir": str(sessions_root()),
        "project_sessions_dir": str(project_sessions_dir(r)),
        "global_skills": [str(p) for p in global_skill_dirs()],
        "project_skills": [str(p) for p in project_skill_dirs(r)],
        "global_agents": [str(p) for p in global_agent_dirs()],
        "project_agents": [str(p) for p in project_agent_dirs(r)],
        "global_mcp": [str(p) for p in global_mcp_paths()],
        "project_mcp": str(r / ".agent" / "mcp.json"),
        "global_permissions": [str(p) for p in global_permissions_paths()],
        "project_permissions": str(r / ".agent" / "permissions.json"),
    }
