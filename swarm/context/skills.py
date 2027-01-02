"""Skill discovery and search, across both project and global system-PC skill folders.

As in Claude Code: a person's own skill wins over the project's, and both over one that comes with the program.
  1. mine:    ~/.swax/skills, for all projects
  2. project: .agent/skills, .skills, .claude/skills, .agents/skills and .codex/skills of the project,
              and of the folders above it up to the repository
  3. home:    ~/.agent/skills, ~/.skills, ~/.agents/skills, and what is installed for Claude Code and Codex, read in place
  4. swax:    the skills that come with swax (swarm/bundled_skills)
The first two are listed for the model with their descriptions; the others are found by search or suggested.
In the frontmatter, `disable-model-invocation: true` leaves a skill to the person (/name), and
`user-invocable: false` leaves it to the model.

Because global skills live in the user's PC home directory, running `swax` from ANY
folder on the machine automatically has access to all installed global skills.
"""

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import threading
import warnings
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from swarm import paths as _paths
from swarm import workspace

HOME_SKILLS = Path.home() / ".agents" / "skills"
_FRONTMATTER_READ_BYTES = 8192
_DYNAMIC_CMD_RE = re.compile(r"!`([^`\r\n]+)`")
_POS_ARG_RE = re.compile(r"\$([1-9]\d*)")
_VAR_SUB_RE = re.compile(r"\$ARGUMENTS|\$([1-9]\d*)")
_MAX_DYNAMIC_OUT_CHARS = 8_000
_DYNAMIC_TIMEOUT = 10.0


@dataclass(frozen=True)
class SkillMeta:
    name: str
    description: str
    source: str
    path: Path
    context: str = ""                 # "" or "fork"
    agent: str = ""                   # e.g. "explore", "verify", "plan", or custom agent name
    model: str = ""
    effort: str = ""
    allowed_tools: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    argument_hint: str = ""
    disable_model_invocation: bool = False
    user_invocable: bool = True


def _parse_str_list(val: Any) -> tuple[str, ...]:
    if val is None or val == "":
        return ()
    if isinstance(val, str):
        items = [x.strip() for x in re.split(r"[,\n]+", val) if x.strip()]
    elif isinstance(val, (list, tuple)):
        items = [str(x).strip() for x in val if str(x).strip()]
    else:
        return ()
    return tuple(dict.fromkeys(items))


def _expand_allowed_tools(raw: tuple[str, ...]) -> tuple[str, ...]:
    if not raw:
        return ()
    from swarm.context.agents_def import TOOL_ALIASES
    out: list[str] = []
    for item in raw:
        key = item.strip().lower().replace("-", "_")
        if key in TOOL_ALIASES:
            out.extend(TOOL_ALIASES[key])
        else:
            out.append(item.strip())
    return tuple(dict.fromkeys(out))


def find_dynamic_commands(text: str) -> list[str]:
    """Return every `` !`command` `` expression outside fenced code blocks."""
    if "!`" not in text:
        return []
    found: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines():
        s = line.lstrip()
        if s.startswith(("```", "~~~")):
            ch = s[0]
            if not in_fence:
                in_fence, fence_char = True, ch
            elif ch == fence_char:
                in_fence, fence_char = False, ""
            continue
        if in_fence:
            continue
        for m in _DYNAMIC_CMD_RE.finditer(line):
            cmd = m.group(1).strip()
            if cmd:
                found.append(cmd)
    return found


def _exec_dynamic_cmd_sync(cmd: str, cwd: Path, *, guardrails: Any = None) -> str:
    try:
        proc = subprocess.run(
            cmd, shell=True, cwd=str(cwd),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_DYNAMIC_TIMEOUT, stdin=subprocess.DEVNULL,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode != 0 and not out:
            out = f"[exit {proc.returncode}: {(proc.stderr or '').strip()[:300]}]"
        if len(out) > _MAX_DYNAMIC_OUT_CHARS:
            out = out[:_MAX_DYNAMIC_OUT_CHARS] + "\n… [truncated]"
        out = out or "(no output)"
        if guardrails is not None:
            out = guardrails.filter_post_tool("bash", out)
        return out
    except subprocess.TimeoutExpired:
        return f"[dynamic command timed out after {int(_DYNAMIC_TIMEOUT)}s]"
    except Exception as exc:
        return f"[dynamic command error: {type(exc).__name__}: {exc}]"


def _expand_dynamic_commands(
    text: str,
    *,
    allow_exec: bool,
    cwd: Path,
    arguments: str = "",
    permissions: Any = None,
    guardrails: Any = None,
) -> str:
    """Replace `` !`command` `` expressions from the skill file itself (never from user args),
    enforcing PermissionPolicy (including plan mode & deny rules) and GuardrailEngine.
    `arguments` goes into the words of the skill only: what a command printed stays as it is."""
    if "!`" not in text:
        return _substitute_skill_args(text, arguments=arguments)
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines(keepends=True):
        s = line.lstrip()
        if s.startswith(("```", "~~~")):
            ch = s[0]
            if not in_fence:
                in_fence, fence_char = True, ch
            elif ch == fence_char:
                in_fence, fence_char = False, ""
            out_lines.append(_substitute_skill_args(line, arguments=arguments))
            continue
        if in_fence or "!`" not in line:
            out_lines.append(_substitute_skill_args(line, arguments=arguments))
            continue

        def _run_match(m: re.Match[str]) -> str:
            cmd = m.group(1).strip()
            if not allow_exec:
                return f"[dynamic command skipped: untrusted skill source (`{cmd}`)]"
            if permissions is not None:
                verdict, _assessment, reason = permissions.evaluate("bash", {"command": cmd}, cwd)
                if verdict != "allow":
                    return f"[dynamic command blocked by permissions ({verdict}): {reason}]"
            if guardrails is not None:
                dec = guardrails.check_pre_tool("bash", {"command": cmd})
                if not dec.allowed:
                    return f"[dynamic command blocked by guardrail ({dec.layer}): {dec.reason}]"
            return _exec_dynamic_cmd_sync(cmd, cwd, guardrails=guardrails)

        last = 0
        for m in _DYNAMIC_CMD_RE.finditer(line):
            out_lines += [_substitute_skill_args(line[last:m.start()], arguments=arguments), _run_match(m)]
            last = m.end()
        out_lines.append(_substitute_skill_args(line[last:], arguments=arguments))
    return "".join(out_lines)


async def _expand_dynamic_commands_async(
    text: str,
    *,
    allow_exec: bool,
    cwd: Path,
    arguments: str = "",
    permissions: Any = None,
    guardrails: Any = None,
    hooks: Any = None,
) -> str:
    """Async version that runs the exact same PermissionPolicy.authorize + GuardrailEngine + PreToolUse gates as bash."""
    import asyncio as _asyncio

    if "!`" not in text:
        return _substitute_skill_args(text, arguments=arguments)
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines(keepends=True):
        s = line.lstrip()
        if s.startswith(("```", "~~~")):
            ch = s[0]
            if not in_fence:
                in_fence, fence_char = True, ch
            elif ch == fence_char:
                in_fence, fence_char = False, ""
            out_lines.append(_substitute_skill_args(line, arguments=arguments))
            continue
        if in_fence or "!`" not in line:
            out_lines.append(_substitute_skill_args(line, arguments=arguments))
            continue

        pieces: list[str] = []
        last = 0
        for m in _DYNAMIC_CMD_RE.finditer(line):
            pieces.append(_substitute_skill_args(line[last:m.start()], arguments=arguments))
            last = m.end()
            cmd = m.group(1).strip()
            if not allow_exec:
                pieces.append(f"[dynamic command skipped: untrusted skill source (`{cmd}`)]")
                continue
            if permissions is not None:
                allowed, reason, _assessment = await permissions.authorize("bash", {"command": cmd}, cwd, hooks=hooks)
                if not allowed:
                    pieces.append(f"[dynamic command blocked by permissions: {reason}]")
                    continue
            if guardrails is not None:
                dec = guardrails.check_pre_tool("bash", {"command": cmd})
                if not dec.allowed:
                    pieces.append(f"[dynamic command blocked by guardrail ({dec.layer}): {dec.reason}]")
                    continue
            if hooks is not None:
                hres = await hooks.trigger("PreToolUse", {"tool": "bash", "path": "", "args": {"command": cmd}})
                blocked_hr = next((hr for hr in hres if hr.blocked), None)
                if blocked_hr is not None:
                    why = blocked_hr.reason or blocked_hr.output or f"exit {blocked_hr.exit_code}"
                    pieces.append(f"[dynamic command blocked by PreToolUse hook: {why}]")
                    continue
            out = await _asyncio.to_thread(_exec_dynamic_cmd_sync, cmd, cwd, guardrails=guardrails)
            pieces.append(out)
        pieces.append(_substitute_skill_args(line[last:], arguments=arguments))
        out_lines.append("".join(pieces))
    return "".join(out_lines)


def _substitute_skill_dir(text: str, *, skill_dir: Path) -> str:
    dir_str = skill_dir.as_posix()
    return text.replace("${CLAUDE_SKILL_DIR}", dir_str).replace("${SWAX_SKILL_DIR}", dir_str)


def _substitute_skill_args(text: str, *, arguments: str = "") -> str:
    """Single-pass replacement of `$ARGUMENTS` and `$1`, `$2`, ... in template text only."""
    if not arguments:
        return text
    try:
        pos = shlex.split(arguments)
    except ValueError:
        pos = arguments.split()

    def _repl(m: re.Match[str]) -> str:
        if m.group(0) == "$ARGUMENTS":
            return arguments
        idx = int(m.group(1)) - 1
        return pos[idx] if 0 <= idx < len(pos) else ""

    return _VAR_SUB_RE.sub(_repl, text)


def _substitute_skill_vars(text: str, *, skill_dir: Path, arguments: str = "") -> str:
    """Expand `${CLAUDE_SKILL_DIR}`, `${SWAX_SKILL_DIR}`, `$ARGUMENTS`, and `$1`, `$2`, ... (single pass)."""
    return _substitute_skill_args(_substitute_skill_dir(text, skill_dir=skill_dir), arguments=arguments)


def _include_home():
    # INCLUDE_HOME_SKILLS=0 in .env leaves out what other agents have installed on this computer
    return os.environ.get("INCLUDE_HOME_SKILLS", "1") != "0"


def _fast_parse_simple_yaml(block_lines: list[str]) -> dict | None:
    """Fast-path parser for flat `key: value` frontmatter; returns None to fall back to PyYAML."""
    out: dict = {}
    for raw in block_lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw[0] in (" ", "\t") or stripped.startswith("- "):
            return None  # nested or list structure -> use PyYAML
        colon = raw.find(":")
        if colon <= 0:
            return None
        key = raw[:colon].strip()
        val = raw[colon + 1:].strip()
        if not key or val in ("|", ">", "|-", ">-", "|+", ">+"):
            return None
        if val.startswith(("{", "[", "&", "*")):
            return None
        if val[:1] == '"' and "\\" in val or val[:1] == "'" and "''" in val[1:-1]:
            return None  # escapes: only YAML reads them right
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        out[key] = val
    return out


def parse_frontmatter(text):
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            block = lines[1:index]
            fast = _fast_parse_simple_yaml(block)
            if fast is not None:
                return fast
            import yaml
            data = yaml.safe_load("\n".join(block))
            return data if isinstance(data, dict) else None
    return None


def _disk_cache_path() -> Path:
    return _paths.swax_home() / "cache" / "skills_index.json"


_CACHE_FORMAT = 2         # one more when parse_frontmatter reads something in another way
_disk_cache_mem: tuple[tuple[str, int, int], dict[str, dict]] | None = None


def _load_disk_cache() -> dict[str, dict]:
    global _disk_cache_mem
    try:
        p = _disk_cache_path()
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
        if _disk_cache_mem is not None and _disk_cache_mem[0] == key:
            return _disk_cache_mem[1]
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            _disk_cache_mem = (key, raw)
            return raw
    except Exception:
        pass
    return {}


def _save_disk_cache(cache: dict[str, dict]) -> None:
    global _disk_cache_mem
    try:
        p = _disk_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        # default=str: YAML turns `date_added: 2026-01-31` into a date, which JSON does not know
        tmp.write_text(json.dumps(cache, ensure_ascii=False, default=str), encoding="utf-8")
        tmp.replace(p)
        st = p.stat()
        _disk_cache_mem = ((str(p), st.st_mtime_ns, st.st_size), cache)
    except Exception:
        pass


skipped: dict[str, str] = {}                                # SKILL.md -> why it is not used: /skills says it


def _scan(skill_dir, disk_cache: dict[str, dict] | None = None, dirty: list[bool] | None = None, known=()):
    """{name: (frontmatter, SKILL.md path)} for one folder of skills (mtime-cached), without the names in `known`."""
    found = {}
    if not skill_dir.is_dir():
        return found
    try:
        entries = sorted(os.scandir(skill_dir), key=lambda e: e.name)
    except OSError:
        return found
    for entry in entries:
        if entry.name in known:                 # an earlier folder has it: thousands of file checks saved
            continue
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        key = os.path.join(entry.path, "SKILL.md")
        try:
            st = os.stat(key)
        except OSError:
            continue
        cached = disk_cache.get(key) if disk_cache is not None else None
        if (
            cached
            and cached.get("v") == _CACHE_FORMAT
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("size") == st.st_size
            and isinstance(cached.get("data"), dict)
        ):
            found[entry.name] = (cached["data"], Path(key))
            continue
        skill_file = Path(key)
        try:
            with open(key, "r", encoding="utf-8") as fh:
                head = fh.read(_FRONTMATTER_READ_BYTES)
            data = parse_frontmatter(head)
        except Exception as exc:
            skipped[key] = "it is not UTF-8" if isinstance(exc, UnicodeDecodeError) else " ".join(str(exc).split())[:160]
            warnings.warn(f"Skipping {skill_file}: {exc}", RuntimeWarning, stacklevel=2)
            continue
        if data is None:
            skipped[key] = "it does not start with --- and its name and description"
            warnings.warn(f"Skipping {skill_file}: missing or invalid frontmatter", RuntimeWarning, stacklevel=2)
            continue
        skipped.pop(key, None)
        found[entry.name] = (data, skill_file)
        if disk_cache is not None:
            disk_cache[key] = {"v": _CACHE_FORMAT, "mtime_ns": st.st_mtime_ns, "size": st.st_size, "data": data}
            if dirty is not None:
                dirty[0] = True
    return found


def _scan_dirs(dirs):
    """Scan an ordered list of skill folders; earlier folders win on duplicate skill names."""
    existing = [Path(folder) for folder in dirs if Path(folder).is_dir()]
    if not existing:
        return {}
    disk_cache = _load_disk_cache()
    dirty = [False]
    merged = {}
    for folder in existing:
        for name, entry in _scan(folder, disk_cache=disk_cache, dirty=dirty, known=merged).items():
            if name not in merged:
                merged[name] = entry
    if dirty[0]:
        _save_disk_cache(disk_cache)
    return merged


def _says(data: dict, key: str) -> bool | None:
    value = str(data.get(key, "")).strip().lower()
    return {"true": True, "yes": True, "false": False, "no": False}.get(value)


class Catalog:
    """The skills one project sees, the first of each name: see the top of this file."""

    def __init__(self, project_dirs, home, shipped=None, mine=None, off=()):
        self.skills, self.paths, self.sources = {}, {}, {}
        if isinstance(project_dirs, (str, Path)):
            project_dirs = [project_dirs]
        self.off = {}                              # name -> source, of the ones that are turned off
        self.shipped = set(shipped or {})
        for source, entries in (("mine", mine or {}), ("project", _scan_dirs(project_dirs)), ("home", home), ("swax", shipped or {})):
            for name, (data, path) in entries.items():
                if name in off or source == "swax" and SHIPPED in off:
                    self.off.setdefault(name, source)
                elif name not in self.skills:
                    self.skills[name], self.paths[name], self.sources[name] = data, path, source
        self.for_person = {n for n, d in self.skills.items() if _says(d, "disable-model-invocation")}
        self.for_model = {n for n, d in self.skills.items() if _says(d, "user-invocable") is False}
        self.path_scoped = {
            n: globs for n, d in self.skills.items()
            if (globs := _parse_str_list(d.get("paths")))
        }
        self.called = set()                        # for_person skills the person called: the model may read them now
        self.call_args: dict[str, str] = {}        # name -> latest /name <args> string for $ARGUMENTS / $1 substitution
        self.project = self.of("project")
        self.listed = [
            n for n in self.of("mine") + self.project
            if n not in self.for_person and n not in self.path_scoped
        ]
        self.index = {}                            # name -> (name words, description words), on first search
        self.suggested = ("", [])                  # the last task and the skills that fit it

    def of(self, source: str) -> list[str]:
        return [n for n, src in self.sources.items() if src == source]


_lock = threading.Lock()
_home = None
_home_key = None
_shipped = None
_catalogs = {}        # root -> (state of the folders, Catalog)
SHIPPED = "shipped"      # in place of a name: all skills that come with swax


def reset_cache() -> None:
    """Clear cached skill catalogs (used after installing skills or changing SWAX_HOME in tests)."""
    global _home, _home_key, _disk_cache_mem
    with _lock:
        _home = None
        _home_key = None
        _disk_cache_mem = None
        _catalogs.clear()


def catalog(root=None):
    """The skills of the project at `root` (default: the current session's root). Cached per root."""
    global _home, _home_key, _shipped
    root = Path(root or workspace.current().root).resolve()
    inc_home = _include_home()
    own_dir = _paths.own_skills_dir().resolve()
    global_dirs = tuple(d for d in _paths.global_skill_dirs() if d != own_dir) if inc_home else ()
    project_dirs = _paths.project_skill_dirs(root)
    # a skill that is added, removed or turned off while swax runs counts at once
    state = tuple(_changed(p) for p in (own_dir, _settings_path(), *project_dirs))
    key = (inc_home, global_dirs)
    with _lock:
        if _home is None or _home_key != key:
            _home = _scan_dirs(global_dirs) if inc_home else {}
            _home_key = key
            _catalogs.clear()
        if root not in _catalogs or _catalogs[root][0] != state:
            if _shipped is None:
                _shipped = _scan_dirs([_paths.bundled_skills_dir()])
            _catalogs[root] = state, Catalog(project_dirs, _home, _shipped, _scan_dirs([own_dir]), turned_off())
        return _catalogs[root][1]


def _changed(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


# ----------------------------------------------- what a person can do with them ---

def _settings_path() -> Path:
    return _paths.swax_home() / "skills.json"


def turned_off() -> set[str]:
    try:
        return _names_off(json.loads(_settings_path().read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, RecursionError):
        return set()


def _names_off(saved: Any) -> set[str]:
    names = saved.get("off") if isinstance(saved, dict) else None
    return {n for n in names if isinstance(n, str)} if isinstance(names, list) else set()


def called(name: str) -> str:
    """The name as its folder has it: it may be typed in any case. KeyError if there is none."""
    cat = catalog()
    known = [SHIPPED, *cat.skills, *cat.off, *turned_off()]
    found = name if name in known else next((n for n in known if n.lower() == name.lower()), None)
    if found is None:
        raise KeyError(name)
    return found


def turn(name: str, on: bool) -> None:
    """Turn a skill on or off, in all projects. `shipped`: all that come with swax."""
    from swarm import auth
    name = called(name)
    with auth._changing(_settings_path()) as saved:             # another window may turn one off at the same moment
        off = _names_off(saved)
        (off.discard if on else off.add)(name)
        saved["off"] = sorted(off)
    with _lock:
        _catalogs.clear()


def add(name: str, *, project: bool = False) -> Path:
    """Copy a skill to the person's own ones, or into the project, where it can be changed. Never over another one."""
    cat = catalog()
    source = cat.paths[name].parent                             # KeyError: it is turned off, or there is none
    base = Path(workspace.current().root) / ".agent" / "skills" if project else _paths.own_skills_dir()
    target = base / name
    if target.exists():
        raise FileExistsError(str(target))
    base.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", ".git"))
    except OSError:                                             # a full disk: half a skill would count as the whole one from now on
        shutil.rmtree(target, ignore_errors=True)
        raise
    shipped = _paths.bundled_skills_dir()
    if source.parent == shipped and not (target / "LICENSE.txt").exists():        # its authors ask that the license goes along
        ours = "claude-plugins-official-Apache-2.0.txt" if name in ("build-mcp-server", "frontend-design") else "ecc-MIT.txt"
        shutil.copyfile(shipped / "LICENSES" / ours, target / "LICENSE.txt")
    with _lock:
        _catalogs.clear()
    return target


def offered(root=None) -> list[tuple[str, str]]:
    """(name, what it does) of the skills shown while a person types "/": their own and the project's."""
    cat = catalog(root)
    out: list[tuple[str, str]] = []
    for n in cat.of("mine") + cat.project:
        if n in cat.for_model:
            continue
        data = cat.skills[n]
        hint = str(data.get("argument-hint") or data.get("argument_hint") or "").strip()
        desc = " ".join(str(data.get("description", "")).split())[:200]
        label = f"[{hint}] {desc}".strip() if hint else desc
        out.append((n, label))
    return out


def meta(name: str, root=None) -> SkillMeta | None:
    """Return structured Claude-compatible metadata for skill `name` (case-insensitive)."""
    cat = catalog(root)
    resolved = next((n for n in cat.skills if n.lower() == (name or "").strip().lower()), "")
    if not resolved:
        return None
    d = cat.skills[resolved]
    ctx = str(d.get("context") or "").strip().lower()
    if ctx != "fork":
        ctx = ""
    effort = str(d.get("effort") or "").strip().lower()
    if effort in ("default", "auto"):
        effort = ""
    return SkillMeta(
        name=resolved,
        description=" ".join(str(d.get("description") or "").split()),
        source=cat.sources[resolved],
        path=cat.paths[resolved],
        context=ctx,
        agent=str(d.get("agent") or "").strip(),
        model=str(d.get("model") or "").strip(),
        effort=effort,
        allowed_tools=_expand_allowed_tools(_parse_str_list(d.get("allowed-tools") or d.get("allowed_tools"))),
        paths=_parse_str_list(d.get("paths")),
        argument_hint=str(d.get("argument-hint") or d.get("argument_hint") or "").strip(),
        disable_model_invocation=resolved in cat.for_person,
        user_invocable=resolved not in cat.for_model,
    )


def for_paths(file_paths: list[str] | set[str], root=None) -> list[str]:
    """Return path-scoped skills (`paths:` frontmatter) matching any of `file_paths`."""
    if not file_paths:
        return []
    cat = catalog(root)
    if not cat.path_scoped:
        return []
    norm_files = [str(p).replace("\\", "/").lstrip("./") for p in file_paths if p]
    matched: list[str] = []
    for name, globs in cat.path_scoped.items():
        if name in cat.for_person:
            continue
        hit = False
        for f in norm_files:
            pf = PurePosixPath(f)
            for pat in globs:
                norm_pat = pat.replace("\\", "/").lstrip("./")
                if fnmatch(f, norm_pat) or fnmatch(pf.name, norm_pat) or pf.match(norm_pat):
                    hit = True
                    break
            if hit:
                break
        if hit:
            matched.append(name)
    return matched


def _yaml(value: str) -> str:
    """A value for the frontmatter: as it is when it is a plain word, else in quotes."""
    plain = re.fullmatch(r"[A-Za-z][\w./-]*(:[\w./-]+)*", value) and value.lower() not in ("true", "false", "yes", "no", "on", "off", "null", "y", "n")
    return value if plain else json.dumps(value, ensure_ascii=False)


def create_skill_file(
    name: str,
    description: str,
    body: str = "",
    *,
    project: bool = False,
    fork: bool = False,
    manual: bool = False,
    agent: str = "",
    model: str = "",
    allowed_tools: list[str] | None = None,
    paths: list[str] | None = None,
    root=None,
) -> Path:
    """Scaffold a lean progressive-disclosure `SKILL.md` in `~/.swax/skills/<name>/` or `<root>/.agent/skills/<name>/`."""
    clean = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    if not clean or len(clean) > 40:
        raise ValueError(f"Skill name {name!r} must use 1-40 lowercase letters, digits, '-' or '_'.")
    r = Path(root or workspace.current().root).resolve()
    base = (r / ".agent" / "skills") if project else _paths.own_skills_dir()
    folder = base / clean
    target = folder / "SKILL.md"
    if target.exists():
        raise FileExistsError(str(target))
    desc = " ".join((description or f"Custom skill {clean}.").split())
    front = ["---", f"name: {clean}", f"description: {json.dumps(desc, ensure_ascii=False)}"]
    if fork:
        front.append("context: fork")
    if agent:
        front.append(f"agent: {_yaml(agent)}")
    if model:
        front.append(f"model: {_yaml(model)}")
    if allowed_tools:
        plain = all(_yaml(t) == t for t in allowed_tools)
        front.append(f"allowed-tools: {', '.join(allowed_tools) if plain else json.dumps(allowed_tools, ensure_ascii=False)}")
    if paths:
        front.append(f"paths: {json.dumps(list(paths), ensure_ascii=False)}")
    if manual:
        front.append("disable-model-invocation: true")
    front.append("---")
    if len("\n".join(front)) >= _FRONTMATTER_READ_BYTES:        # the end would not be read, and so none of it
        raise ValueError("The description is too long. One or two sentences are enough: they say when the skill fits.")
    folder.mkdir(parents=True, exist_ok=True)
    default_body = (
        f"# {clean}\n\n"
        f"{desc}\n\n"
        "Checklist for `$ARGUMENTS`:\n"
        "1. Inspect only the relevant files first.\n"
        "2. Apply minimal, verified changes and report concise results.\n\n"
        "<!-- Progressive disclosure: keep SKILL.md <= 150 lines; put detailed specs in `${CLAUDE_SKILL_DIR}/references/` -->"
    )
    content = (body or default_body).strip()
    target.write_text("\n".join(front) + "\n\n" + content + "\n", encoding="utf-8")
    reset_cache()
    return target


def audit_skills(root=None, *, budget: int | None = None) -> dict[str, Any]:
    """Audit skill token overhead across all 4 tiers and return concrete optimization hints. `budget`: what the model can
    take in, in tokens. The list in the prompt depends on it."""
    cat = catalog(root)
    by_source: dict[str, int] = {"mine": 0, "project": 0, "home": 0, "swax": 0}
    for src in cat.sources.values():
        by_source[src] = by_source.get(src, 0) + 1

    # Measure prompt block using active workspace or provided root
    if root is not None:
        ws = workspace.Workspace(Path(root))
        with workspace.use(ws):
            block = skills_prompt(budget)
    else:
        block = skills_prompt(budget)

    oversized: list[dict[str, Any]] = []
    mine_count = sum(1 for n in cat.listed if cat.sources[n] == "mine")
    fork_count = 0
    path_scoped_count = len(cat.path_scoped)
    manual_count = len(cat.for_person - cat.for_model)

    for name in cat.listed:
        p = cat.paths.get(name)
        m = meta(name, root)
        if m is not None and m.context == "fork":
            fork_count += 1
        if p is not None and p.is_file():
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            if sz > 8_192:
                oversized.append({
                    "name": name,
                    "source": cat.sources.get(name, ""),
                    "bytes": sz,
                    "est_tokens": sz // 4,
                    "path": str(p),
                })
    oversized.sort(key=lambda item: item["bytes"], reverse=True)

    recommendations: list[str] = []
    if mine_count > 10:
        recommendations.append(
            f"{mine_count} skills are in ~/.swax/skills/ (Hot tier, listed on every call). "
            "Keep <= 10 daily-driver skills there and move specialized/rare skills to ~/.agents/skills/ (0 upfront tokens)."
        )
    if oversized:
        top = ", ".join(f"{o['name']} (~{o['est_tokens']:,} tok)" for o in oversized[:3])
        recommendations.append(
            f"{len(oversized)} always-listed SKILL.md file(s) exceed 8 KB ({top}). "
            "Trim SKILL.md to <= 150 lines and move deep reference tables into `${CLAUDE_SKILL_DIR}/references/`."
        )
    if cat.listed and fork_count == 0 and len(cat.listed) >= 3:
        recommendations.append(
            "Add `context: fork` (with `model: fast`) to heavy audit/review/research skills so intermediate tool output stays out of your main chat."
        )
    if cat.listed and path_scoped_count == 0 and len(cat.listed) >= 5:
        recommendations.append(
            "Add `paths: [\"*.sql\", ...]` to framework/domain skills or `disable-model-invocation: true` to manual workflows for 0 upfront token cost."
        )
    if not recommendations:
        recommendations.append("Skill layout is lean and token-efficient.")

    return {
        "total": len(cat.skills),
        "by_source": by_source,
        "listed_count": len(cat.listed),
        "prompt_chars": len(block),
        "prompt_tokens": len(block) // 4,
        "path_scoped": path_scoped_count,
        "manual_only": manual_count,
        "forked_listed": fork_count,
        "oversized": oversized,
        "recommendations": recommendations,
    }


def call(name: str, words: str) -> str | None:
    """The message for `/name words`, or None when a person can't call such a skill."""
    cat = catalog()
    name = next((n for n in cat.skills if n.lower() == name.lower()), "")
    if not name or name in cat.for_model:
        return None
    cat.called.add(name)
    if words:
        cat.call_args[name] = words
    else:
        cat.call_args.pop(name, None)
    text = f'Use the skill "{name}": load it with read_skill first and follow it.'
    return f"{text} Where it says $ARGUMENTS, these are meant:\n\n{words}" if words else text


MOST_FOR_ONE, MOST_LISTED, LEAST_FOR_ONE = 1_536, 8_000, 40      # characters: one description, all lines together, less says nothing


def _room(budget: int | None) -> int:
    """Characters for the list. It is paid for in every request, so it gets 1% of what the model can take in, as in Claude Code."""
    return min(MOST_LISTED, budget * 4 // 100) if budget else MOST_LISTED


def listed_lines(budget: int | None = None) -> list[tuple[str, str]]:
    """(name, its line in the prompt). The model decides by these lines which skill it needs, and loads the text of that one with
    read_skill. So every name stays; when there are too many, the long descriptions are cut, all to the same length."""
    cat = catalog()
    about = {n: " ".join(str(cat.skills[n].get("description", "")).split()) for n in cat.listed}
    left, most = _room(budget) - sum(len(n) + 5 for n in about), 0
    for waiting, size in zip(range(len(about), 0, -1), sorted(len(a) for a in about.values())):
        most = left // waiting                      # what each of those that are left may have
        if size > most:
            break
        left, most = left - size, MOST_FOR_ONE      # this one is shorter: the others share what it does not need
    most = min(most, MOST_FOR_ONE)
    return [(n, f"- {n}: {a}" if len(a) <= most else f"- {n}: {a[:most - 1].rstrip()}…" if most >= LEAST_FOR_ONE else f"- {n}") for n, a in about.items()]


def skills_prompt(budget: int | None = None):
    """Skills listed in the system prompt.

    Only the person's own and the project's are listed. The others (often 1,000+) would cost
    ~70k tokens per request, so the model finds them with search_skills instead.
    """
    cat = catalog()
    lines = [line for _, line in listed_lines(budget)]
    others = len(cat.skills) - len(cat.listed) - len(cat.for_person)
    if others:
        lines.append(f"(+ {others} more skills not listed here. Call search_skills with a few "
                     "keywords to find one, then read_skill to load it.)")
    return "\n".join(lines) or "(no skills installed)"


# --------------------------------------------------------------- search ---

_STOP = {"a", "an", "the", "and", "or", "for", "to", "of", "in", "on", "with", "how",
         "i", "me", "my", "is", "it", "use", "using", "skill", "skills", "want", "need"}


def _words(text):
    words = set()
    for w in re.findall(r"[^\W_]+", str(text).lower()):
        if len(w) > 3 and w.endswith("s"):
            w = w[:-1]  # browsers -> browser
        if len(w) > 1 and w not in _STOP:
            words.add(w)
    return words


_INDEX_LOCK = threading.RLock()


def _index(cat):
    with _INDEX_LOCK:
        if not cat.index:
            built = {}
            for name, data in cat.skills.items():
                if name in cat.for_person:
                    continue
                built[name] = (_words(name.replace("-", " ")), _words(data.get("description", "")))
            cat.index = built
        return cat.index


def _prefix(q, words):
    return len(q) >= 4 and any(len(w) >= 4 and (w.startswith(q) or q.startswith(w)) for w in words)


def _score(cat, query_words, name, idf):
    """Rare words count more; a skill matching more of the query ranks higher."""
    name_words, desc_words = _index(cat)[name]
    total, matched = 0.0, 0
    for q in query_words:
        if q in name_words:
            hit = 5
        elif _prefix(q, name_words):
            hit = 3
        elif q in desc_words:
            hit = 2
        elif _prefix(q, desc_words):
            hit = 1
        else:
            continue
        total += hit * idf[q]
        matched += 1
    if not matched:
        return 0.0
    total *= matched / len(query_words)
    if cat.sources.get(name) in ("mine", "project"):
        total *= 1.2  # prefer the ones made for this person or project
    return total


def _idf(cat, query_words):
    index = _index(cat)
    n = len(index) or 1
    out = {}
    for q in query_words:
        df = sum(1 for nw, dw in index.values() if q in nw or q in dw or _prefix(q, nw))
        out[q] = math.log((n + 1) / (df + 1)) + 1
    return out


def search_skills(query: str, limit: int = 10) -> str:
    """Find skills by keywords in their name and description. Returns the best matches."""
    query_words = _words(query)
    if not query_words:
        return "Give a few keywords, e.g. search_skills('pdf extract tables')."
    cat = catalog()
    idf = _idf(cat, query_words)
    ranked = sorted(
        ((_score(cat, query_words, n, idf), n) for n in _index(cat)),
        key=lambda pair: (-pair[0], pair[1]),
    )
    hits = [(s, n) for s, n in ranked if s > 0][: max(1, min(int(limit), 25))]
    if not hits:
        return f"No skills match '{query}'. Try other or fewer keywords{'' if query.isascii() else ', in English too'}."
    out = [f"{len(hits)} skills match '{query}' (best first). Call read_skill with a name to load it."]
    for _, name in hits:
        desc = " ".join(str(cat.skills[name].get("description", "")).split())
        out.append(f"- {name} [{cat.sources[name]}]: {desc[:220]}")
    return "\n".join(out)



# words that say what kind of text a skill is, not what it is about
_GENERIC = _words("pattern practice best workflow expert pro coding standard development developer engineer guide "
                  "automation tool builder helper review testing test design code app application project new")
_trigger_words = None
_SUGGEST_FROM = 20_000          # characters of a long message that are looked at


def _triggers() -> dict[str, list[set[str]]]:
    """For skills that come with swax: groups of words, a skill fits when all words of one group are in the task."""
    global _trigger_words
    if _trigger_words is None:
        try:
            raw = json.loads((_paths.bundled_skills_dir() / "triggers.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        _trigger_words = {name: [_words(group) for group in groups] for name, groups in raw.items()}
    return _trigger_words


def suggest(task: str, limit: int = 3) -> list[str]:
    """Skills that clearly fit what the person asked, best first. Better none than a wrong one.

    The skills of swax have words that call them. Of any other skill every telling word of the name must be
    in the task, and the description must share more of it."""
    cat = catalog()
    if cat.suggested[0] == task:
        return cat.suggested[1]
    said = _words(task[:_SUGGEST_FROM])
    triggers, found = _triggers(), []
    for name, (name_words, desc_words) in _index(cat).items():
        if name in cat.listed:                  # the model sees these anyway
            continue
        shared = len((desc_words & said) - _GENERIC)
        hit = max((len(g) for g in triggers.get(name, ()) if g <= said), default=0)
        if not hit:
            telling = name_words - _GENERIC
            if not telling or not telling <= said or len(shared_rest := (desc_words & said) - telling - _GENERIC) < 3 \
                    or len(name_words) == 1 and len(shared_rest) < 6:
                continue
        found.append((hit, shared, name))
    best = [name for *_, name in sorted(found, key=lambda f: (-f[0], -f[1], f[2]))][:limit]
    cat.suggested = (task, best)
    return best


def _load_skill_raw(name: str, *, arguments: str = "") -> tuple[Path, str, str, str]:
    cat = catalog()
    paths = cat.paths
    if name in cat.for_person and name not in cat.called:
        raise OSError(f"Only the user can start the skill {name}, by typing /{name}.")
    if name not in paths:
        raise KeyError(f"Unknown skill: {name}")
    skill_file = paths[name]
    try:
        text = skill_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise OSError(f"Cannot read skill {name} at {skill_file}: {exc}") from exc
    effective_args = arguments or cat.call_args.get(name, "")
    src = cat.sources.get(name, "")
    return skill_file, text, effective_args, src


def read_skill(
    name: str,
    *,
    arguments: str = "",
    permissions: Any = None,
    guardrails: Any = None,
) -> str:
    """Open a skill and return its full instructions.

    Security order: expand `${CLAUDE_SKILL_DIR}` -> execute ONLY `` !`cmd` `` from the
    skill file itself (gated by trust, PermissionPolicy, and GuardrailEngine) -> substitute
    `$ARGUMENTS` / `$1..$9` in a single pass so user arguments can never trigger command execution.
    """
    from swarm.security import trust

    skill_file, text, effective_args, src = _load_skill_raw(name, arguments=arguments)
    text = _substitute_skill_dir(text, skill_dir=skill_file.parent)
    if "!`" in text:
        root = Path(workspace.current().root).resolve()
        allow_exec = (src == "mine") or (src == "project" and trust.trusted(root))
        text = _expand_dynamic_commands(
            text, allow_exec=allow_exec, cwd=root, arguments=effective_args, permissions=permissions, guardrails=guardrails,
        )
    else:
        text = _substitute_skill_args(text, arguments=effective_args)
    return text + _own_files(skill_file.parent) + _guide_of(skill_file, src, text, permissions)


async def read_skill_async(
    name: str,
    *,
    arguments: str = "",
    permissions: Any = None,
    guardrails: Any = None,
    hooks: Any = None,
) -> str:
    """Async skill loader used by tools and forked skills so `` !`cmd` `` runs full bash permission/hook/guardrail gates."""
    from swarm.security import trust

    skill_file, text, effective_args, src = _load_skill_raw(name, arguments=arguments)
    text = _substitute_skill_dir(text, skill_dir=skill_file.parent)
    if "!`" in text:
        root = Path(workspace.current().root).resolve()
        allow_exec = (src == "mine") or (src == "project" and trust.trusted(root))
        text = await _expand_dynamic_commands_async(
            text, allow_exec=allow_exec, cwd=root, arguments=effective_args,
            permissions=permissions, guardrails=guardrails, hooks=hooks,
        )
    else:
        text = _substitute_skill_args(text, arguments=effective_args)
    return text + _own_files(skill_file.parent) + _guide_of(skill_file, src, text, permissions)


def _guide_of(skill_file: Path, src: str, text: str, permissions: Any) -> str:
    """ego-browser keeps its real instructions in the program. Only for a skill of the user, also one from Claude Code or Codex, never for one that came with a project."""
    if src not in ("mine", "home") or skill_file.parent.name != "ego-browser":
        return ""
    from swarm.tools import ego
    return ego.guide(text, permissions)


def _own_files(folder: Path) -> str:
    """Scripts and references a skill talks about are next to it, not in the project: say where."""
    files = []
    for f in sorted(folder.rglob("*")):
        if f.is_file() and f.name != "SKILL.md" and not f.name.upper().startswith("LICENSE") and "__pycache__" not in f.parts:
            files.append(f.relative_to(folder).as_posix())
            if len(files) == 40:
                files.append("...")
                break
    return f"\n\n[Folder of this skill: {folder.as_posix()}\nFiles in it: {', '.join(files)}]" if files else ""


if __name__ == "__main__":
    import sys
    print(search_skills(" ".join(sys.argv[1:])) if len(sys.argv) > 1 else skills_prompt())