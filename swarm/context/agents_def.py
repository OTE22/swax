"""Custom Subagent Definitions (`~/.swax/agents/*.md`, `<project>/.agent/agents/*.md`, `.claude/agents/*.md`, `--agents`).

Each custom subagent is a Markdown file with YAML frontmatter (just like Claude Code subagents):

    ---
    name: security-reviewer
    description: Audits auth, input validation, and secrets after sensitive edits.
    tools: [read_file, grep, glob, git_diff, git_log]
    disallowedTools: [write_file, str_replace]
    model: fast
    effort: high
    maxTurns: 15
    skills: [api-security-best-practices]
    memory: project
    isolation: worktree
    permissionMode: plan
    omitMemory: false
    ---
    You are a strict application security reviewer...

Discovery & Precedence (first wins):
  1. CLI `--agents` session-only overrides
  2. Project `.agent/agents/*.md` and `.claude/agents/*.md` (ONLY when folder is trusted via `trust.trusted(root)`)
  3. User `~/.swax/agents/*.md` (and `~/.agent/agents`, `~/.claude/agents` when `INCLUDE_HOME_SKILLS != "0"`)
  4. Built-ins (`explore`, `verify`, `plan`, `review`)
"""

from __future__ import annotations

import json
import os
import re
import threading
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from swarm import paths as _paths
from swarm import workspace
from swarm.context.skills import parse_frontmatter

AgentSource = Literal["builtin", "user", "project", "cli"]
MemoryScope = Literal["", "user", "project"]
IsolationMode = Literal["", "worktree"]

MAX_CATALOG_CHARS = 16_000          # ~4,400 tokens: warn when custom subagent descriptions exceed this
MAX_DESC_CHARS = 320
MAX_PRELOADED_SKILL_CHARS = 16_000  # per preloaded skill so subagent context stays lean
MAX_MEMORY_CHARS = 12_000           # per-subagent MEMORY.md cap

_NAME_RE = re.compile(r"[^a-z0-9_-]+")

# Claude Code tool name aliases -> swax tool name(s) so `.claude/agents/*.md` work seamlessly
TOOL_ALIASES: dict[str, tuple[str, ...]] = {
    "read": ("read_file",),
    "edit": ("str_replace", "multi_edit"),
    "write": ("write_file",),
    "multiedit": ("multi_edit",),
    "bash": ("bash", "powershell"),
    "grep": ("grep",),
    "glob": ("glob",),
    "ls": ("list_dir",),
    "webfetch": ("web_fetch",),
    "websearch": ("web_search",),
    "delete": ("delete_path",),
    "move": ("move_path",),
    "tests": ("run_tests",),
}

# Built-in read-only / verify tool sets (imported by subagent.py)
EXPLORE_TOOL_NAMES = frozenset({
    "list_dir", "repo_map", "file_info", "read_file", "grep", "glob",
    "git_status", "git_diff", "git_log", "env_check",
})
VERIFY_TOOL_NAMES = EXPLORE_TOOL_NAMES | frozenset({"bash", "powershell", "run_tests"})

# Tools that can NEVER be granted to a subagent (no recursive spawning, no touching lead's plan/network)
NEVER_IN_SUBAGENT = frozenset({
    "task", "write_todos",
    "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list",
    "send_message", "list_peers",
    "spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent", "swarm_run", "merge_agent",
    "board_read", "board_add_task", "board_claim_task", "board_complete_task", "board_post_finding",
    "team_create", "team_spawn_teammate", "team_broadcast", "team_review_plan",
    "team_request_shutdown", "team_status", "team_cleanup", "team_mailbox",
    "team_submit_plan", "team_respond_shutdown",
    "publish_artifact", "rollback_artifact",
    "channel_reply",
})

# Permission restrictiveness order: a subagent can only match or narrow the parent's mode, never widen it.
PERMISSION_RANK = {"plan": 0, "default": 1, "auto-edit": 2, "yolo": 3}


@dataclass(frozen=True)
class AgentDef:
    name: str
    description: str
    prompt: str
    tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    model: str = ""
    effort: str = ""
    max_turns: int = 12
    skills: tuple[str, ...] = ()
    memory: MemoryScope = ""
    isolation: IsolationMode = ""
    permission_mode: str = ""
    omit_memory: bool = False
    omit_git: bool = False
    source: AgentSource = "builtin"
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "tools": list(self.tools),
            "disallowed_tools": list(self.disallowed_tools),
            "model": self.model or "inherit",
            "effort": self.effort or "default",
            "max_turns": self.max_turns,
            "skills": list(self.skills),
            "memory": self.memory or "none",
            "isolation": self.isolation or "workspace",
            "permission_mode": self.permission_mode or "inherit",
            "omit_memory": self.omit_memory,
            "source": self.source,
            "path": str(self.path) if self.path else "",
        }


def normalize_agent_name(raw: str) -> str:
    clean = _NAME_RE.sub("-", (raw or "").strip().lower()).strip("-")
    if not clean or len(clean) > 40:
        raise ValueError(f"Agent name {raw!r} must use 1-40 lowercase letters, digits, '-' or '_'.")
    return clean


def _parse_list(val: Any) -> tuple[str, ...]:
    if val is None or val == "":
        return ()
    if isinstance(val, str):
        items = [x.strip() for x in re.split(r"[,\n]+", val) if x.strip()]
    elif isinstance(val, (list, tuple)):
        items = [str(x).strip() for x in val if str(x).strip()]
    else:
        return ()
    return tuple(dict.fromkeys(items))


def _expand_tool_names(raw: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for item in raw:
        key = item.strip().lower().replace("-", "_")
        if key in TOOL_ALIASES:
            out.extend(TOOL_ALIASES[key])
        else:
            out.append(item.strip())
    return tuple(dict.fromkeys(out))


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("true", "yes", "1"):
        return True
    if s in ("false", "no", "0"):
        return False
    return default


def _split_frontmatter_and_body(text: str) -> tuple[dict[str, Any] | None, str]:
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, clean.strip()
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            meta = parse_frontmatter(clean)
            body = "\n".join(lines[idx + 1:]).strip()
            return meta, body
    return None, clean.strip()


def parse_agent_markdown(text: str, *, fallback_name: str = "", source: AgentSource = "user", path: Path | None = None) -> AgentDef | None:
    """Parse one custom subagent `.md` file into an `AgentDef`."""
    meta, body = _split_frontmatter_and_body(text)
    if meta is None:
        return None
    raw_name = str(meta.get("name") or fallback_name).strip()
    if not raw_name:
        return None
    try:
        name = normalize_agent_name(raw_name)
    except ValueError:
        return None
    desc = " ".join(str(meta.get("description") or "").split())[:MAX_DESC_CHARS]
    if not desc:
        desc = f"Custom {name} subagent."
    tools = _expand_tool_names(_parse_list(meta.get("tools")))
    disallowed = _expand_tool_names(_parse_list(meta.get("disallowedTools") or meta.get("disallowed_tools")))
    model = str(meta.get("model") or "").strip()
    if model.lower() == "inherit":
        model = ""
    effort = str(meta.get("effort") or "").strip().lower()
    if effort in ("default", "auto"):
        effort = ""
    raw_turns = meta.get("maxTurns", meta.get("max_turns", 12))
    try:
        max_turns = max(1, min(int(raw_turns), 60))
    except (TypeError, ValueError):
        max_turns = 12
    skills_list = _parse_list(meta.get("skills"))
    mem_raw = str(meta.get("memory") or "").strip().lower()
    memory: MemoryScope = mem_raw if mem_raw in ("user", "project") else ""  # type: ignore[assignment]
    iso_raw = str(meta.get("isolation") or "").strip().lower()
    isolation: IsolationMode = "worktree" if iso_raw == "worktree" else ""
    perm_raw = str(meta.get("permissionMode") or meta.get("permission_mode") or "").strip().lower()
    perm_map = {"acceptEdits".lower(): "auto-edit", "bypassPermissions".lower(): "yolo", "dontAsk".lower(): "default"}
    perm_mode = perm_map.get(perm_raw, perm_raw)
    if perm_mode not in PERMISSION_RANK:
        if perm_raw and path is not None:
            warnings.warn(f"Agent {path}: there is no permissionMode {perm_raw!r}, so it works with yours. Write {', '.join(PERMISSION_RANK)}", RuntimeWarning, stacklevel=2)
        perm_mode = ""
    omit_mem = _parse_bool(meta.get("omitMemory", meta.get("omitClaudeMd", meta.get("omit_memory"))), False)
    omit_git = _parse_bool(meta.get("omitGit", meta.get("omit_git")), omit_mem)
    return AgentDef(
        name=name,
        description=desc,
        prompt=body,
        tools=tools,
        disallowed_tools=disallowed,
        model=model,
        effort=effort,
        max_turns=max_turns,
        skills=skills_list,
        memory=memory,
        isolation=isolation,
        permission_mode=perm_mode,
        omit_memory=omit_mem,
        omit_git=omit_git,
        source=source,
        path=path,
    )


def parse_agent_dict(name: str, data: dict[str, Any], *, source: AgentSource = "cli") -> AgentDef:
    """Parse one `--agents` CLI JSON entry `{description, prompt, tools, ...}` into an `AgentDef`."""
    norm = normalize_agent_name(str(data.get("name") or name))
    body = str(data.get("prompt") or "").strip()
    meta_lines = ["---"]
    for k, v in data.items():
        if k == "prompt" or v is None:
            continue
        meta_lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    if "name" not in data:
        meta_lines.append(f"name: {json.dumps(norm)}")
    meta_lines.append("---")
    parsed = parse_agent_markdown("\n".join(meta_lines) + "\n" + body, fallback_name=norm, source=source)
    if parsed is None:
        raise ValueError(f"Invalid agent definition for {name!r}.")
    return parsed


# ----------------------------------------------------------- built-ins ---

def builtin_agents() -> dict[str, AgentDef]:
    """Built-in subagents shipped with swax (can be overridden by trusted project/user definitions)."""
    return {
        "explore": AgentDef(
            name="explore",
            description="Fast read-only codebase explorer for locating symbols, tracing flows, and surveying 3+ files.",
            prompt=(
                "You are an exploration subagent. You were given one question by a lead agent "
                "and you answer it. That is the whole job.\n\n"
                "- Use list_dir, glob, grep, file_info, read_file, git_status/diff/log, and read_skill "
                "to find out what is actually true.\n"
                "- You are strictly read-only: read and report, never try to edit anything."
            ),
            tools=tuple(sorted(EXPLORE_TOOL_NAMES)),
            model="fast",
            max_turns=12,
            permission_mode="plan",
            omit_memory=True,
            omit_git=True,
            source="builtin",
        ),
        "verify": AgentDef(
            name="verify",
            description="Verification subagent that runs tests, builds, or commands and reports concise root-cause findings.",
            prompt=(
                "You are a verification subagent. You were given a self-contained check/test task "
                "by a lead agent. Run the requested checks, inspect failures, and report concise findings.\n\n"
                "- Use bash / powershell / run_tests (within the active sandbox & permissions) plus read_file / grep "
                "to reproduce or verify behavior.\n"
                "- Never modify source files; report failures with exact test names, error lines, and root cause."
            ),
            tools=tuple(sorted(VERIFY_TOOL_NAMES)),
            max_turns=12,
            omit_memory=False,
            omit_git=False,
            source="builtin",
        ),
        "plan": AgentDef(
            name="plan",
            description="Read-only software architect that researches the codebase and returns a concrete step-by-step implementation plan.",
            prompt=(
                "You are a planning subagent. Research the relevant modules thoroughly and produce a concise, "
                "actionable implementation plan with exact file paths, function names, edge cases, and test strategy.\n\n"
                "- Strictly read-only: do not edit files or run mutating commands.\n"
                "- Cite exact file paths and line numbers for every module you propose to touch."
            ),
            tools=tuple(sorted(EXPLORE_TOOL_NAMES)),
            max_turns=15,
            permission_mode="plan",
            omit_memory=True,
            omit_git=True,
            source="builtin",
        ),
        "review": AgentDef(
            name="review",
            description="Adversarial second-pair-of-eyes code reviewer that checks a change against user requirements.",
            prompt=(
                "You are a reviewer. You read a change somebody else made for a user, and find out whether it does what the user asked for.\n\n"
                "- Read the changed functions whole, and who calls them, with read_file and grep.\n"
                "- If you can run commands: run the tests once, and small commands for what you doubt. If you can't, work it out from the code.\n"
                "- You never change a file of the project, its data or its settings."
            ),
            tools=tuple(sorted(VERIFY_TOOL_NAMES)),
            max_turns=24,
            omit_memory=False,
            omit_git=False,
            source="builtin",
        ),
    }


# ----------------------------------------------------------- registry ---

_cli_agents: dict[str, AgentDef] = {}
_lock = threading.Lock()


def set_cli_agents(raw: str | dict[str, Any] | None) -> dict[str, AgentDef]:
    """Register session-only custom agents from `--agents` (JSON string, JSON file path, or dict)."""
    global _cli_agents
    if raw is None or raw == "":
        with _lock:
            _cli_agents = {}
        return {}
    if isinstance(raw, str):
        text = raw.strip()
        p = Path(text)
        if not text.startswith("{") and p.is_file():
            text = p.read_text(encoding="utf-8")
        parsed = json.loads(text)
    else:
        parsed = raw
    if not isinstance(parsed, dict):
        raise ValueError("--agents expects a JSON object mapping agent names to definitions.")
    loaded: dict[str, AgentDef] = {}
    for name, cfg in parsed.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"Agent definition for {name!r} must be a JSON object.")
        spec = parse_agent_dict(name, cfg, source="cli")
        loaded[spec.name] = spec
    with _lock:
        _cli_agents = loaded
    return dict(loaded)


def _scan_dir(folder: Path, source: AgentSource) -> dict[str, AgentDef]:
    out: dict[str, AgentDef] = {}
    if not folder.is_dir():
        return out
    try:
        files = sorted(folder.glob("*.md"))
    except OSError:
        return out
    for fp in files:
        if not fp.is_file():
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            warnings.warn(f"Skipping agent {fp}: {exc}", RuntimeWarning, stacklevel=2)
            continue
        spec = parse_agent_markdown(text, fallback_name=fp.stem, source=source, path=fp.resolve())
        if spec is None:
            warnings.warn(f"Skipping agent {fp}: missing or invalid frontmatter", RuntimeWarning, stacklevel=2)
            continue
        out.setdefault(spec.name, spec)
    return out


def discover_agents(root: str | Path | None = None) -> dict[str, AgentDef]:
    """Discover all available subagents for `root`.

    Precedence: CLI `--agents` > trusted project `.agent/agents` & `.claude/agents` > user `~/.swax/agents` > built-ins.
    """
    from swarm.security import trust

    r = Path(root).resolve() if root is not None else workspace.current().root.resolve()
    merged: dict[str, AgentDef] = {}

    # 1. CLI session-only overrides
    with _lock:
        for name, spec in _cli_agents.items():
            merged[name] = spec

    # 2. Project-local agents (ONLY if folder is trusted!)
    if trust.trusted(r):
        for folder in _paths.project_agent_dirs(r):
            for name, spec in _scan_dir(folder, "project").items():
                merged.setdefault(name, spec)

    # 3. User-level agents (`~/.swax/agents` always; other home dirs when INCLUDE_HOME_SKILLS != "0")
    inc_home = os.environ.get("INCLUDE_HOME_SKILLS", "1") != "0"
    own = _paths.own_agents_dir().resolve()
    user_dirs = _paths.global_agent_dirs() if inc_home else [own]
    for folder in user_dirs:
        for name, spec in _scan_dir(folder, "user").items():
            merged.setdefault(name, spec)

    # 4. Built-in defaults
    for name, spec in builtin_agents().items():
        merged.setdefault(name, spec)

    return merged


def mistakes(root: str | Path | None = None) -> list[str]:
    """What is wrong with the files of agents."""
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        discover_agents(root)
    return list(dict.fromkeys(str(w.message) for w in said))


def get_agent(name: str, root: str | Path | None = None) -> AgentDef | None:
    clean = (name or "").strip().lower()
    if not clean:
        return None
    agents = discover_agents(root)
    return agents.get(clean)


def custom_agents(root: str | Path | None = None) -> list[AgentDef]:
    """All non-builtin subagents (CLI, project, user) sorted by name."""
    return sorted((a for a in discover_agents(root).values() if a.source != "builtin"), key=lambda a: a.name)


def catalog_lines(root: str | Path | None = None) -> tuple[list[tuple[str, str]], bool]:
    """Return `([(name, formatted_line), ...], truncated_or_over_budget)` for custom subagents."""
    custom = custom_agents(root)
    if not custom:
        return [], False
    lines: list[tuple[str, str]] = []
    used, over = 0, False
    for a in custom:
        tags: list[str] = []
        if a.isolation == "worktree":
            tags.append("worktree")
        if a.permission_mode == "plan" or (a.tools and set(a.tools) <= EXPLORE_TOOL_NAMES):
            tags.append("read-only")
        meta = f" [{', '.join(tags)}]" if tags else ""
        line = f"- {a.name}{meta}: {a.description}"
        if used + len(line) > MAX_CATALOG_CHARS:
            over = True
            line = f"- {a.name}{meta}"
        used += len(line)
        lines.append((a.name, line))
    return lines, over


def catalog_prompt(root: str | Path | None = None) -> tuple[str, str]:
    """Return `(prompt_section, warning)` listing custom subagents for the lead agent."""
    lines, over = catalog_lines(root)
    if not lines:
        return "", ""
    body = (
        "## Custom Subagents (`task(agent=\"<name>\", ...)`)\n"
        "Delegate specialized side-tasks to these custom subagents when their description fits:\n"
        + "\n".join(line for _, line in lines)
    )
    warn = (
        f"Custom subagent descriptions exceed {MAX_CATALOG_CHARS:,} chars (~{MAX_CATALOG_CHARS // 4:,} tokens); "
        "trim their `description` fields and move detail into their system prompts."
        if over else ""
    )
    return body, warn


# ------------------------------------------- preloaded skills & memory ---

async def load_preloaded_skills(
    spec: AgentDef,
    root: str | Path | None = None,
    *,
    permissions: Any = None,
    guardrails: Any = None,
    hooks: Any = None,
) -> str:
    """Load `spec.skills` bodies directly for injection into a subagent's system prompt.

    Commands in these skills (`` !`cmd` ``) pass the same permissions, guardrails and hooks as the agent's own commands."""
    if not spec.skills:
        return ""
    from contextlib import nullcontext
    from swarm.context import skills as _skills

    ctx = workspace.use(workspace.Workspace(root=Path(root))) if root is not None else nullcontext()
    blocks: list[str] = []
    with ctx:
        for name in spec.skills:
            try:
                body = await _skills.read_skill_async(name, permissions=permissions, guardrails=guardrails, hooks=hooks)
            except Exception:
                continue
            if len(body) > MAX_PRELOADED_SKILL_CHARS:
                body = body[:MAX_PRELOADED_SKILL_CHARS] + "\n… [preloaded skill truncated]"
            blocks.append(f"## Preloaded Skill: {name}\n{body}")
    return "\n\n".join(blocks)


def load_agent_memory(spec: AgentDef, root: str | Path) -> str:
    """Load persistent per-subagent `MEMORY.md` when `spec.memory` is `'user'` or `'project'`."""
    if spec.memory not in ("user", "project"):
        return ""
    mem_file = _paths.agent_memory_file(spec.name, spec.memory, Path(root))
    existing = ""
    if mem_file.is_file():
        try:
            existing = mem_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            existing = ""
    if len(existing) > MAX_MEMORY_CHARS:
        existing = existing[-MAX_MEMORY_CHARS:]
    if existing:
        return f"## Persistent Agent Memory ({spec.name} · {spec.memory}: {mem_file})\n{existing}"
    return f"## Persistent Agent Memory ({spec.name} · {spec.memory})\nNo memory saved yet at {mem_file}."


def append_agent_memory(spec: AgentDef, root: str | Path, note: str) -> Path | None:
    """Append a concise note to a subagent's scoped `MEMORY.md` (only when `spec.memory` is configured)."""
    if spec.memory not in ("user", "project") or not note.strip():
        return None
    mem_file = _paths.agent_memory_file(spec.name, spec.memory, Path(root))
    mem_file.parent.mkdir(parents=True, exist_ok=True)
    with open(mem_file, "a", encoding="utf-8") as fh:
        fh.write(note.strip() + "\n")
    return mem_file


def create_agent_file(
    name: str,
    description: str,
    prompt: str = "",
    *,
    project: bool = False,
    root: str | Path | None = None,
    tools: list[str] | None = None,
    model: str = "",
    effort: str = "",
    memory: MemoryScope = "",
    isolation: IsolationMode = "",
) -> Path:
    """Scaffold a new custom subagent `.md` file in `~/.swax/agents/` or `<root>/.agent/agents/`."""
    norm = normalize_agent_name(name)
    r = Path(root).resolve() if root is not None else workspace.current().root.resolve()
    base = (r / ".agent" / "agents") if project else _paths.own_agents_dir()
    target = base / f"{norm}.md"
    if target.exists():
        raise FileExistsError(f"Agent {norm!r} already exists at {target}")
    base.mkdir(parents=True, exist_ok=True)
    desc = " ".join((description or f"Custom {norm} subagent.").split())[:MAX_DESC_CHARS]
    front = ["---", f"name: {norm}", f"description: {json.dumps(desc, ensure_ascii=False)}"]
    if tools:
        front.append(f"tools: [{', '.join(tools)}]")
    if model:
        front.append(f"model: {model}")
    if effort:
        front.append(f"effort: {effort}")
    if memory in ("user", "project"):
        front.append(f"memory: {memory}")
    if isolation == "worktree":
        front.append("isolation: worktree")
    front.append("---")
    body = (prompt or f"You are {norm}. {desc}\n\nBe concise, cite exact file paths and line numbers, and stick to your assigned scope.").strip()
    target.write_text("\n".join(front) + "\n\n" + body + "\n", encoding="utf-8")
    return target
