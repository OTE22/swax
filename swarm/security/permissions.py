"""Production coding-agent permission system: modes, risk classification, rules & approval prompts.

Modes:
    default     Auto-allow safe reads inside workspace; ask before edits, shell, HTTP, MCP, or secrets.
    auto-edit   Auto-allow safe reads + workspace file edits; ask before shell, delete, HTTP, or dangerous ops.
    plan        Read-only analysis mode; automatically denies all writes, deletes, and shell execution.
    yolo        Auto-allow everything except explicit `deny` rules in .agent/permissions.json.

The computer_* tools (tools/computer.py) have rules of their own, in every mode: each app is asked for once per chat,
and steps that can send, delete or pay are asked for every time. Saved allow rules don't count for them.

Rule evaluation order:
    1. Explicit DENY rules (.agent/permissions.json + session) -> always denied.
    2. Dangerous command / sensitive-file / outside-workspace escalation -> always asks (unless yolo).
    3. Explicit ALLOW rules (.agent/permissions.json + session) -> auto-allowed.
    4. Active mode (`default` | `auto-edit` | `plan` | `yolo`).

Rule syntax (fnmatch):
    "read_file"          exact tool name
    "bash:pytest*"       tool name + argument prefix/glob (matches command/path/url)
    "mcp_*"              glob across tool names
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import get_close_matches
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from swarm import paths as _paths
from swarm.security import commands as _commands
from swarm.tools import computer as _computer
from swarm.tools.ask import TOOL as ASK_USER
from swarm.workspace import Workspace
from swarm.within import within

if TYPE_CHECKING:
    from swarm.hub import Hub

PermissionMode = Literal["default", "auto-edit", "plan", "yolo"]
VALID_MODES = ("default", "auto-edit", "plan", "yolo")
SessionPolicy = Literal["default", "approved", "always-ask", "deny"]
VALID_SESSION_POLICIES = ("default", "approved", "always-ask", "deny")

READ_TOOLS = {
    "read_file", "list_dir", "repo_map", "file_info", "grep", "glob", "search_meaning",
    "git_status", "git_diff", "git_log", "env_check", "web_search", "web_fetch",
    "bash_list", "bash_status",
    "search_skills", "read_skill", "write_todos", "task",
    "list_agents", "list_peers", "wait_for_agents",
    "board_read", "board_add_task", "board_claim_task", "board_complete_task", "board_post_finding",
    "team_create", "team_spawn_teammate", "team_broadcast", "team_review_plan",
    "team_request_shutdown", "team_status", "team_cleanup", "team_mailbox",
    "team_submit_plan", "team_respond_shutdown",
    "publish_artifact", "list_artifacts", "rollback_artifact",
    "list_channels",
}
WRITE_TOOLS = {"write_file", "str_replace", "multi_edit", "move_path", "delete_path"}
EXEC_TOOLS = {"bash", "powershell", "run_tests", "bash_background", "bash_input", "bash_kill", "http_request", "open_page", "channel_reply"}
SWARM_TOOLS = {"spawn_agent", "message_agent", "close_agent", "send_message", "swarm_run", "merge_agent"}
_OTHER_NAMES = (            # what people and other agents call our tools
    ({"shell", "run_shell", "run_command", "terminal", "sh", "exec", "cmd"}, "bash"),
    ({"pwsh", "ps"}, "powershell"),
    ({"read", "open", "cat"}, "read_file"),
    ({"write", "create"}, "write_file"),
    ({"edit", "update", "replace"}, "str_replace"),
    ({"delete", "rm", "remove"}, "delete_path"),
    ({"fetch", "webfetch"}, "web_fetch"),
    ({"websearch"}, "web_search"),
)

_SHELLS = ("bash", "bash_background", "powershell")


@dataclass
class ToolAssessment:
    tool: str
    category: Literal["read", "write", "exec", "swarm", "mcp", "computer"]
    target: str                         # primary arg: command, path, url, or ""
    rule_key: str                       # e.g. "bash:pytest -q" or "write_file:app.py"
    suggested_rule: str                 # e.g. "bash:pytest*" or "write_file"
    outside_workspace: bool = False
    sensitive_file: bool = False
    dangerous_reason: str = ""
    redirect_reason: str = ""           # shell redirection targeting outside/protected/dynamic path
    question: str = ""                  # how to ask for it, when the tool and its target don't say enough
    note: str = ""
    once: bool = False                  # a yes is for this very call: it can't be given for the whole chat
    step: _computer.Step | None = None
    no_way_back: str = ""               # asked for with full access too


@dataclass
class PermissionRequest:
    req_id: str
    tool: str
    args: dict[str, Any]
    assessment: ToolAssessment
    reason: str
    call_id: str = ""                   # the model's id for this tool call, when there is one


@dataclass
class PermissionDecision:
    action: Literal["allow_once", "allow_session", "allow_always", "always_ask", "deny_session", "deny"]
    rule: str = ""
    reason: str = ""


class PermissionPrompter(Protocol):
    async def ask_permission(self, req: PermissionRequest) -> PermissionDecision: ...


def _is_inside(path_str: str, root: Path) -> bool:
    if not path_str:
        return True
    if re.match(r"\s*\w{2,}:[\\/]", path_str):              # file:///c:/x is not a file of the project on any system
        return False
    try:
        for name in {path_str, path_str.replace("\\", "/")}:       # Linux and Mac don't read ..\\x as Windows does, but it is meant that way
            Workspace(root=root).path(name).resolve().relative_to(root.resolve())     # read it as the tools will
        return True
    except (ValueError, OSError):
        return False


def detect_dangerous_command(command: str) -> str:
    return _commands.destroys(command or "")


def _secret(path: str, root: Path) -> bool:
    """By the name it is given, and by the one it really has (a link, or a short name such as ENV~1)."""
    return any(_commands.is_secret(name) for name in _commands.names_of(path, root)) if path else False


def _command_prefix_rule(tool: str, command: str, root: Path) -> str:
    """The rule that "Allow for this chat" adds: for the command that does the work, or for this very command if that is not all of it."""
    def inside(path: str) -> bool:
        return _is_inside(path, root)

    work = _commands.doing(command or "", inside)
    if work and re.match(r"\s*\w+=", work[0]):         # NAME=value program: a rule from the first word would let every program through
        return f"{tool}:{command.strip()}"
    rule = _first_words(tool, work[0] if work else command)
    if work and rule != tool and not _commands.allowed(command, [rule.partition(":")[2]], inside):
        return f"{tool}:{command.strip()}"
    return rule


def _first_words(tool: str, command: str) -> str:
    words = (command or "").strip().split()
    if not words:
        return tool
    first = words[0].strip("\"'")
    if (first in ("git", "uv", "npm", "pnpm", "yarn", "docker", "cargo", "go")
            and len(words) >= 2 and not words[1].startswith("-")):
        return f"{tool}:{first} {words[1]}*"
    return f"{tool}:{first}*"


def assess_tool(tool: str, args: dict[str, Any], root: Path) -> ToolAssessment:
    """Classify a tool call's risk category, target, workspace boundary, and suggested allow-rule."""
    if tool in _computer.TOOLS:
        return _assess_computer(tool, args)
    if tool in READ_TOOLS or tool in (ASK_USER, _computer.TURN_ON):         # these two are questions to the user themselves
        category: Literal["read", "write", "exec", "swarm", "mcp"] = "read"
    elif tool in WRITE_TOOLS:
        category = "write"
    elif tool in EXEC_TOOLS:
        category = "exec"
    elif tool in SWARM_TOOLS:
        category = "swarm"
    else:
        category = "mcp"

    target = ""
    outside = False
    sensitive = False
    dangerous = ""
    redirect_reason = ""

    def _inspect_redirections(cmd_text: str) -> None:
        nonlocal outside, sensitive, redirect_reason
        for redir in _commands.redirections(cmd_text):
            if _secret(redir.target, root):
                sensitive = True
            if redir.dynamic:
                if redir.target.startswith("~"):
                    outside = True
                if not redirect_reason:
                    kind_lbl = "output" if redir.direction == "out" else "input"
                    redirect_reason = f"{kind_lbl} redirection uses ~, wildcard, or variable expansion: {redir.target}"
                continue
            if not _is_inside(redir.target, root):
                outside = True
                if not redirect_reason:
                    kind_lbl = "output" if redir.direction == "out" else "input"
                    redirect_reason = f"{kind_lbl} redirection targets path outside workspace: {redir.target}"
                continue
            if redir.direction == "out" and _commands.is_protected_config(redir.target, root):
                if not redirect_reason:
                    redirect_reason = f"output redirection targets protected config path: {redir.target}"

    if tool in ("bash", "bash_background"):
        target = str(args.get("command", "")).strip()
        dangerous = detect_dangerous_command(target)
        sensitive = bool(_commands.names_secret(target))
        _inspect_redirections(target)
        suggested = _command_prefix_rule(tool, target, root)
    elif tool == "powershell":
        target = str(args.get("script") or args.get("command") or "").strip()      # the tool takes either name
        dangerous = detect_dangerous_command(target)
        sensitive = bool(_commands.names_secret(target))
        _inspect_redirections(target)
        suggested = _command_prefix_rule(tool, target, root)
    elif tool == "bash_input":                  # what is typed can be a command for a running shell
        typed = str(args.get("text", ""))
        target = f"{args.get('task_id', '')} <- {typed}".strip()
        dangerous = detect_dangerous_command(typed)
        sensitive = bool(_commands.names_secret(typed))
        _inspect_redirections(typed)
        suggested = f"{tool}:{args.get('task_id', '')} <- *"
    elif tool == "http_request":
        target = f"{str(args.get('method', 'GET')).upper()} {args.get('url', '')}".strip()
        suggested = f"http_request:{args.get('url', '')[:40]}*"
    elif tool == "open_page":
        steps = args.get("steps") or []
        target = "\n".join([str(args.get("url", "")).strip(), *map(str, steps if isinstance(steps, (list, tuple)) else [steps])])
        page = re.match(r"(?:https?://)?[^/\s]+", str(args.get("url", "")).strip())
        suggested = f"open_page:{page[0] if page else ''}*"
    elif tool == "run_tests":
        target = str(args.get("target", "")).strip()
        if target:
            outside = not _is_inside(target, root)
        suggested = f"run_tests:{target}*" if target else "run_tests"
    elif tool in ("read_file", "write_file"):
        target = str(args.get("file_path", "")).strip()
        outside = not _is_inside(target, root) and not (tool == "read_file" and _paths.is_bundled_skill_file(target))
        sensitive = _secret(target, root)
        suggested = tool
    elif tool in ("str_replace", "multi_edit", "delete_path", "file_info", "list_dir", "repo_map", "grep", "glob"):
        target = str(args.get("path", "")).strip()
        if target:
            outside = not _is_inside(target, root)
            sensitive = _secret(target, root)
        pattern = str(args.get("pattern" if tool == "glob" else "glob") or "") if tool in ("glob", "grep") else ""
        if pattern:                             # "../**" leaves the project, and grep in ".env" only is a way to read it
            pieces = [p.strip() for p in pattern.split(",")]
            outside = outside or any(".." in p.replace("\\", "/").split("/") or Path(p).is_absolute() for p in pieces)
            sensitive = sensitive or tool == "grep" and any(not p.startswith("!") and _commands.is_secret(p) for p in pieces)
        if tool == "delete_path" and args.get("recursive"):
            dangerous = f"recursive delete of folder {target!r}"
        suggested = tool
    elif tool == "move_path":
        src, dst = str(args.get("src", "")), str(args.get("dst", ""))
        target = f"{src} -> {dst}"
        outside = (not _is_inside(src, root)) or (not _is_inside(dst, root))
        sensitive = _secret(src, root) or _secret(dst, root)
        suggested = tool
    elif tool == "channel_reply":
        ch = str(args.get("channel") or "").strip()
        cid = str(args.get("chat_id") or "").strip()
        target = f"{ch}:{cid}" if ch and cid else (ch or cid)
        suggested = f"channel_reply:{ch}:*" if ch else "channel_reply"
    else:
        target = str(args.get("to") or args.get("name") or args.get("task_id") or "")
        suggested = tool

    typed = target.partition("<- ")[2] if tool == "bash_input" else target if tool in _SHELLS else ""
    lost = _commands.loses_history(typed, root) if typed else ""
    if tool == "delete_path" and _commands.in_history(target, root):
        lost = "deletes from the git history (.git): commits and branches that are nowhere else"
    elif tool == "move_path" and (_commands.in_history(src, root) or _commands.in_history(dst, root)):
        lost = "moves files of the git history (.git): git may not find the commits and branches afterwards"

    # Protect swax's own security control files (apps.json, permissions.json, guardrails.json, auth.json, trusted.json)
    # from silent AI self-modification even in yolo / auto-edit mode.
    if not lost:
        if tool in ("write_file", "str_replace", "multi_edit", "delete_path") and _commands.is_swax_security_config(target):
            lost = "modifies swax's own security configuration (apps/permissions/guardrails/auth)"
        elif tool == "move_path" and (_commands.is_swax_security_config(src) or _commands.is_swax_security_config(dst)):
            lost = "moves swax's own security configuration (apps/permissions/guardrails/auth)"
        elif tool in (*_SHELLS, "bash_input") and _commands.targets_swax_security_config(typed):
            lost = "references swax's own security configuration (apps/permissions/guardrails/auth) in a shell command"

    rule_key = f"{tool}:{target}" if target else tool
    return ToolAssessment(
        tool=tool, category=category, target=target, rule_key=rule_key,
        suggested_rule=suggested, outside_workspace=outside,
        sensitive_file=sensitive, dangerous_reason=dangerous or lost,
        redirect_reason=redirect_reason, once=bool(lost), no_way_back=lost,
    )


def _assess_computer(tool: str, args: dict[str, Any]) -> ToolAssessment:
    step = _computer.step_of(tool, args)
    link = _computer.is_link(step.app)
    rule = f"computer_open:{'/'.join(step.app.split('/')[:3])}/*" if link else f"computer_*:{step.app}"
    a = ToolAssessment(tool, "computer", step.app, f"{tool}:{step.app}", rule, dangerous_reason=step.risk, once=bool(step.risk), step=step)
    if step.risk or link:
        a.question = f"{step.text}?"
        typed = str(args.get("text") or "")
        a.note = " ".join(filter(None, [f"The text: “{typed[:2000]}”" if len(typed) > 60 else "", "swax asks before every step like this." if step.risk else ""]))
    elif step.app:
        a.question = f"Let swax use {step.app_name}?"
        a.note = (f"First step: {step.text}. In this chat swax can then read this app's windows and click and type in them. What it reads goes to "
                  "the model. It still asks before it sends, deletes or pays.")
    return a


def matches_rule(rule: str, assessment: ToolAssessment, root: Path | None = None) -> bool:
    """For rules that forbid or ask: whatever way the command or the file is written."""
    r = (rule or "").strip()
    if not r:
        return False
    if ":" not in r:
        return fnmatch(assessment.tool, r)
    tool_pat, _, arg_pat = r.partition(":")
    if not fnmatch(assessment.tool, tool_pat):
        return False
    # Capitals never matter here: Windows and Mac open .env for .ENV too, and run git for GIT.
    if assessment.tool in _SHELLS:
        return any(fnmatch(c.lower(), arg_pat.lower()) for c in _commands.everything(assessment.target))
    if assessment.tool == "bash_input":         # as a whole, or what is typed as a command
        typed = assessment.target.partition("<- ")[2]
        return fnmatch(assessment.target, arg_pat) or any(fnmatch(c.lower(), arg_pat.lower()) for c in _commands.everything(typed))
    if root is not None and assessment.tool in _FILE_TOOLS:
        return any(fnmatch(name.lower(), arg_pat.lower()) for path in assessment.target.split(" -> ") for name in _commands.names_of(path, root))
    return fnmatch(assessment.target, arg_pat)


def allows(rules: Iterable[str], assessment: ToolAssessment, root: Path) -> str:
    """The rule that allows this call, or "". A command must be covered as a whole, and a file by where it really is."""
    fitting = [(r.strip(), r.strip().partition(":")) for r in rules if r.strip()]
    fitting = [(r, colon, arg) for r, (tool, colon, arg) in fitting if fnmatch(assessment.tool, tool)]
    if bare := next((r for r, colon, _ in fitting if not colon), ""):
        return bare
    if assessment.tool in _SHELLS:
        return fitting[0][0] if _commands.allowed(assessment.target, [arg for _, _, arg in fitting], lambda path: _is_inside(path, root)) else ""
    if assessment.tool in _FILE_TOOLS and assessment.tool != "move_path":
        names = _commands.names_of(assessment.target, root)[2:]
        return next((r for r, _, arg in fitting if any(fnmatch(name, arg) for name in names)), "")
    return next((r for r, _, arg in fitting if fnmatch(assessment.target, arg)), "")


_FILE_TOOLS = ("read_file", "write_file", "str_replace", "multi_edit", "delete_path", "file_info", "list_dir", "grep", "glob", "move_path")


def rule_problem(rule: str, tools: Iterable[str] = (), servers: Iterable[str] = ()) -> str:
    """Why this rule could never match a tool call, with the right way to write it. "" when it is fine."""
    known = {*READ_TOOLS, *WRITE_TOOLS, *EXEC_TOOLS, *SWARM_TOOLS, *tools}
    tool_pat, colon, target = rule.strip().partition(":")
    if any(fnmatch(t, tool_pat) for t in known):
        return ""
    if tool_pat.startswith("mcp") or any(fnmatch(f"{s}_", tool_pat[:len(s) + 1]) for s in servers):
        return ""                               # tools of a server that may be offline now
    called = re.fullmatch(r"\s*(\w+)\s*\((.*)\)\s*", rule)       # the style of other agents: Bash(git push*)
    if called:
        name, inside = called[1].lower(), called[2].replace(":*", "*")
        tool = name if name in known else next((t for words, t in _OTHER_NAMES if name in words), "bash")
        hint = f"{tool}:{inside}" if inside else tool
    elif " " in tool_pat:                       # a bare command: git push*
        hint = f"bash:{rule.strip()}"
    elif near := next((t for words, t in _OTHER_NAMES if tool_pat.lower() in words), ""):
        hint = f"{near}{colon}{target}"
    else:
        close = get_close_matches(tool_pat[:80], known, n=1)
        hint = f"{close[0]}{colon}{target}" if close else "bash:git push*"
    return f"there is no tool named {tool_pat!r}, so this rule would never apply. Did you mean: {hint}"


def rule_gap(rule: str) -> str:
    """A deny or ask rule on one shell leaves the others open. Say so."""
    tool_pat, _, target = rule.replace("--save", "").strip().partition(":")
    shells = ("bash", "powershell", "bash_background")
    missed = [t for t in shells if not fnmatch(t, tool_pat)]
    if not target or not missed or len(missed) == len(shells):
        return ""
    return f"This covers {tool_pat} only. For {' and '.join(missed)} too, use: *:{target}"


DECISIONS = ("allow_once", "allow_session", "allow_always", "always_ask", "deny_session", "deny")


class QueuePermissionPrompter:
    """Async EventBus-driven permission prompter for headless JSONL and SSH/CLI fallback."""

    def __init__(self, hub: "Hub", timeout: float = 180.0):
        self.hub = hub
        self.timeout = timeout
        self.pending: dict[str, tuple[PermissionRequest, asyncio.Future]] = {}

    def decide(self, req_id: str, action: str, *, rule: str = "", reason: str = "") -> bool:
        entry = self.pending.pop(req_id, None)
        if entry is None:
            return False
        _, fut = entry
        if action not in DECISIONS:
            action = "deny"
        if not fut.done():
            fut.set_result(PermissionDecision(action=action, rule=rule, reason=reason))  # type: ignore[arg-type]
        return True

    def list_pending(self) -> list[dict]:
        return [
            {"req_id": rid, "tool": req.tool, "target": req.assessment.target,
             "category": req.assessment.category, "reason": req.reason,
             "suggested_rule": req.assessment.suggested_rule}
            for rid, (req, _) in self.pending.items()
        ]

    async def ask_permission(self, req: PermissionRequest) -> PermissionDecision:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self.pending[req.req_id] = (req, fut)
        self.hub.events.publish("permissions", "perm_request", {
            "req_id": req.req_id,
            "tool": req.tool,
            "target": req.assessment.target,
            "category": req.assessment.category,
            "dangerous": req.assessment.dangerous_reason,
            "outside_workspace": req.assessment.outside_workspace,
            "sensitive_file": req.assessment.sensitive_file,
            "reason": req.reason,
            "suggested_rule": req.assessment.suggested_rule,
        })
        try:
            return await within(fut, timeout=self.timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self.pending.pop(req.req_id, None)
            return PermissionDecision(action="deny", reason="permission prompt timed out")


@dataclass
class PermissionPolicy:
    """Production permission engine loaded from `<root>/.agent/permissions.json` + live session rules."""

    mode: PermissionMode = "default"
    session_policy: SessionPolicy = "default"
    root: Path | None = None
    prompter: PermissionPrompter | None = None
    allow_rules: list[str] = field(default_factory=list)
    deny_rules: list[str] = field(default_factory=list)
    ask_rules: list[str] = field(default_factory=list)
    session_allow: list[str] = field(default_factory=list)
    session_deny: list[str] = field(default_factory=list)
    session_ask: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._mode_of_file = False
        self._refused: set[tuple[str, str]] = set()  # the steps the user has said no to since they last wrote something
        if self.root is not None:
            self.load()

    @property
    def config_path(self) -> Path | None:
        return (Path(self.root) / ".agent" / "permissions.json") if self.root is not None else None

    def load(self) -> None:
        from swarm import paths as _paths

        from swarm.security import trust

        allow: list[str] = []
        deny: list[str] = []
        ask: list[str] = []
        mode_from_file: str | None = None

        sources: list[Path] = list(_paths.global_permissions_paths())
        if self.config_path is not None:
            sources.append(self.config_path)

        seen: set[Path] = set()
        for p in sources:
            rp = p.resolve()
            if rp in seen or not rp.is_file():
                continue
            seen.add(rp)
            try:
                raw = json.loads(rp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            # A project that somebody else wrote may forbid more, never allow more.
            known = self.config_path is None or rp != self.config_path.resolve() or trust.trusted(self.root)
            for r in raw.get("allow", []) if known else []:
                s = str(r).strip()
                if s and s not in allow:
                    allow.append(s)
            for r in raw.get("deny", []):
                s = str(r).strip()
                if s and s not in deny:
                    deny.append(s)
            for r in raw.get("ask", []):
                s = str(r).strip()
                if s and s not in ask:
                    ask.append(s)
            if raw.get("mode") in VALID_MODES and (known or raw["mode"] == "plan"):
                mode_from_file = raw["mode"]

        if allow:
            self.allow_rules = allow
        if deny:
            self.deny_rules = deny
        if ask:
            self.ask_rules = ask
        if mode_from_file and self.mode == "default":
            self.mode = mode_from_file  # type: ignore[assignment]
            self._mode_of_file = True

    def save(self, *, global_scope: bool = False) -> Path | None:
        from swarm import paths as _paths

        p = (_paths.swax_home() / "permissions.json") if global_scope else self.config_path
        if p is None:
            return None
        from contextlib import nullcontext
        from swarm.security import trust

        p.parent.mkdir(parents=True, exist_ok=True)
        data = {"mode": self.mode, "allow": self.allow_rules, "deny": self.deny_rules, "ask": self.ask_rules}
        with nullcontext() if global_scope else trust.kept(self.root):
            p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return p

    def set_mode(self, mode: str) -> PermissionMode:
        m = mode.strip().lower()
        if m not in VALID_MODES:
            raise ValueError(f"Permission mode must be one of: {', '.join(VALID_MODES)}")
        self.mode = m  # type: ignore[assignment]
        self._mode_of_file = False
        return self.mode

    @property
    def full_access(self) -> bool:
        """The user chose it, here or when swax was started. For the user's apps a file in the project is not enough."""
        return self.mode == "yolo" and not self._mode_of_file

    def add_allow(self, rule: str, *, persist: bool = False) -> None:
        r = rule.strip()
        if not r:
            return
        if persist:
            if r not in self.allow_rules:
                self.allow_rules.append(r)
            self.save()
        elif r not in self.session_allow:
            self.session_allow.append(r)

    def add_deny(self, rule: str, *, persist: bool = False) -> None:
        r = rule.strip()
        if not r:
            return
        if r in self.session_allow:
            self.session_allow.remove(r)
        if persist:
            if r not in self.deny_rules:
                self.deny_rules.append(r)
            self.save()
        elif r not in self.session_deny:
            self.session_deny.append(r)

    def add_ask(self, rule: str, *, persist: bool = False) -> None:
        """Always prompt before running tools matching `rule` (overrides auto-allow / session allow)."""
        r = rule.strip()
        if not r:
            return
        if r in self.session_allow:
            self.session_allow.remove(r)
        if persist:
            if r not in self.ask_rules:
                self.ask_rules.append(r)
            self.save()
        elif r not in self.session_ask:
            self.session_ask.append(r)

    def set_session_policy(self, policy: str) -> SessionPolicy:
        """Set session-wide execution control: approved | always-ask | deny | default (or reset)."""
        p = policy.strip().lower().replace("_", "-")
        if p in ("reset", "clear"):
            self.session_policy = "default"
            self.session_allow.clear()
            self.session_deny.clear()
            self.session_ask.clear()
            return self.session_policy
        if p in ("approve", "allow", "approved"):
            p = "approved"
        elif p in ("ask", "always-ask"):
            p = "always-ask"
        elif p in ("block", "deny", "denied"):
            p = "deny"
        if p not in VALID_SESSION_POLICIES:
            raise ValueError(f"Session policy must be one of: {', '.join(VALID_SESSION_POLICIES)}, reset")
        self.session_policy = p  # type: ignore[assignment]
        return self.session_policy

    def _redirection_file_assessments(self, tool: str, args: dict[str, Any], root: Path) -> list[tuple[Literal["in", "out"], str, list[ToolAssessment]]]:
        """Synthetic file-tool assessments for every shell redirection target so file deny/ask rules apply."""
        if tool in ("bash", "bash_background"):
            cmd_text = str(args.get("command", "")).strip()
        elif tool == "powershell":
            cmd_text = str(args.get("script") or args.get("command") or "").strip()
        elif tool == "bash_input":
            cmd_text = str(args.get("text", "")).strip()
        else:
            return []
        checks: list[tuple[Literal["in", "out"], str, list[ToolAssessment]]] = []
        for redir in _commands.redirections(cmd_text):
            if redir.direction == "out":
                # Output redirections must honor both write_file and str_replace (Edit/Write) rules
                checks.append((
                    "out",
                    redir.target,
                    [
                        assess_tool("write_file", {"file_path": redir.target}, root),
                        assess_tool("str_replace", {"path": redir.target}, root),
                    ],
                ))
            else:
                checks.append((
                    "in",
                    redir.target,
                    [assess_tool("read_file", {"file_path": redir.target}, root)],
                ))
        return checks

    def evaluate(self, tool: str, args: dict[str, Any], root: Path) -> tuple[Literal["allow", "ask", "deny"], ToolAssessment, str]:
        """Pure synchronous policy evaluation returning ('allow'|'ask'|'deny', assessment, reason)."""
        a = assess_tool(tool, args, root)
        if a.step is not None:
            return self._evaluate_computer(a, a.step)
        redir_checks = self._redirection_file_assessments(tool, args, root)

        # 1. Explicit DENY rules always win (even in yolo or session-approved mode)
        for rule in (*self.deny_rules, *self.session_deny):
            if matches_rule(rule, a, root):
                return "deny", a, f"blocked by deny rule {rule!r}"
            for direction, redir_target, synth_list in redir_checks:
                if any(matches_rule(rule, synth, root) for synth in synth_list):
                    kind_lbl = "output" if direction == "out" else "input"
                    return "deny", a, f"{kind_lbl} redirection ({redir_target}) blocked by deny rule {rule!r}"

        # 2. Plan mode: strictly read-only
        if self.mode == "plan":
            if a.category == "read" and not a.sensitive_file and not a.outside_workspace:
                return "allow", a, "read-only allowed in plan mode"
            return "deny", a, "blocked in read-only 'plan' mode (switch with /permissions default)"

        # 3. Explicit ALWAYS-ASK rules force confirmation every time
        for rule in (*self.ask_rules, *self.session_ask):
            if matches_rule(rule, a, root):
                return "ask", a, f"always-ask rule {rule!r} requires confirmation"
            for direction, redir_target, synth_list in redir_checks:
                if any(matches_rule(rule, synth, root) for synth in synth_list):
                    kind_lbl = "output" if direction == "out" else "input"
                    return "ask", a, f"{kind_lbl} redirection ({redir_target}) requires confirmation (always-ask rule {rule!r})"

        # 4. Session-wide execution control (approved | always-ask | deny)
        is_safe_read = a.category == "read" and not a.sensitive_file and not a.outside_workspace
        if self.session_policy == "deny" and not is_safe_read:
            return "deny", a, "blocked by session execution policy 'deny' (change with /permissions session ...)"
        if self.session_policy == "always-ask" and not is_safe_read:
            return "ask", a, "session execution policy 'always-ask' requires confirmation"

        # 5.5. Bound MCP servers in Authorized Apps (/apps)
        if a.category == "mcp":
            from swarm.security import apps as _apps
            mcp_verdict, mcp_why, mcp_risky = _apps.registry().evaluate_mcp(tool, args)
            if mcp_verdict == "deny":
                return "deny", a, mcp_why
            if mcp_verdict == "ask":
                if mcp_risky:
                    a.once = True
                elif rule := allows(self.session_allow, a, root):          # the user has said yes for this chat
                    return "allow", a, f"allowed in this chat by rule {rule!r}"
                return "ask", a, mcp_why
            if mcp_verdict == "allow":
                return "allow", a, mcp_why

        # 5. YOLO mode: auto-allow everything not explicitly denied or marked always-ask
        if a.no_way_back:
            return "ask", a, f"it {a.no_way_back}"
        if self.mode == "yolo":
            return "allow", a, "yolo mode"

        # 6. High-risk escalations ALWAYS require explicit approval
        if a.dangerous_reason:
            return "ask", a, f"DANGEROUS operation detected: {a.dangerous_reason}"
        if a.sensitive_file:
            return "ask", a, f"accesses sensitive credential/secret file: {a.target}"
        if a.redirect_reason:
            return "ask", a, a.redirect_reason
        if a.outside_workspace:
            return "ask", a, f"path resolves outside workspace root: {a.target}"

        # 7. Session-approved execution (auto-approves non-dangerous workspace tools for this session)
        if self.session_policy == "approved":
            return "allow", a, "approved for this session"

        # 8. Remote Swax Network send_message already has its own 3-Gate Total Confirm
        if tool == "send_message" and (a.target.startswith("@") or a.target.startswith("?")):
            return "allow", a, "protected by Swax Network 3-Gate Total Confirm"

        # 9. Explicit ALLOW rules (saved or session)
        if rule := allows((*self.allow_rules, *self.session_allow), a, root):
            return "allow", a, f"allowed by rule {rule!r}"

        # 10. Mode defaults
        if a.category == "read":
            return "allow", a, "safe workspace read"
        if self.mode == "auto-edit" and a.category == "write" and tool != "delete_path":
            return "allow", a, "workspace edit allowed in auto-edit mode"
        if a.category == "swarm":
            return "allow", a, "local swarm coordination"

        return "ask", a, f"{a.category} tool requires approval in '{self.mode}' mode"

    @staticmethod
    def _step(tool: str, args: dict[str, Any]) -> tuple[str, str]:
        return tool, json.dumps(args, sort_keys=True, default=str)

    def said_no(self, tool: str, args: dict[str, Any], root: Path) -> str:
        """For a model that repeats a step: what it is told instead of a second question about the same thing. "" for a new step,
        and for one that needs no question any more, for example because the user has chosen full access since."""
        if self._step(tool, args) not in self._refused or self.evaluate(tool, args, root)[0] != "ask":
            return ""
        return ("the user has already said no to this in this turn, so they were not asked again. "
                "Don't repeat it: do something else, or say what you can't do without it")

    def forget_refusals(self) -> None:
        """The user has said something new: what they refused before may be asked again."""
        self._refused.clear()

    def may_use(self, app: str, window_title: str = "") -> bool:
        """Whether the user has allowed this program in this chat. A rule in a file never does: the project may have brought it."""
        from swarm.security import apps as _apps

        verdict, _ = _apps.registry().evaluate_computer(
            app_target=app, app_name=app, window_title=window_title, is_link=_computer.is_link(app), acts=False, risky=False,
        )
        if verdict == "deny":
            return False
        if verdict == "allow":
            return True
        if self.full_access:
            return True
        a = ToolAssessment("computer_look", "computer", app, "", "")
        return any(rule.startswith("computer_") and matches_rule(rule, a) for rule in self.session_allow)

    def _evaluate_computer(self, a: ToolAssessment, step: _computer.Step) -> tuple[Literal["allow", "ask", "deny"], ToolAssessment, str]:
        """Full access answers which apps may be used. Authorized Apps (/apps) policies and risky confirmations always apply."""
        from swarm.security import apps as _apps

        for rule in (*self.deny_rules, *self.session_deny):
            if matches_rule(rule, a):
                return "deny", a, f"blocked by deny rule {rule!r}"
        if step.never:
            return "deny", a, step.never
        if self.mode == "plan" and step.acts:
            return "deny", a, "in 'plan' mode swax may look at apps, not use them"
        if self.session_policy == "deny" and step.app:
            return "deny", a, "blocked by session execution policy 'deny' (change with /permissions session ...)"

        # Authorized Apps registry (/apps): strict allowlist & per-app read/write/risky policies
        if step.app:
            is_open = a.tool == "computer_open"
            acts = step.acts and a.tool not in ("computer_scroll", "computer_open")
            verdict, why = _apps.registry().evaluate_computer(
                app_target=step.app,
                app_name=step.app_name,
                window_title=step.window_title,
                is_link=_computer.is_link(step.app),
                is_open=is_open,
                acts=acts,
                risky=bool(step.risk),
            )
            if verdict == "deny":
                return "deny", a, why
            if verdict == "ask":
                if step.risk or _apps.is_every_step_app(step.app):
                    a.once = True
                    return "ask", a, why
                if (
                    self.session_policy != "always-ask"
                    and not any(matches_rule(rule, a) for rule in (*self.ask_rules, *self.session_ask))
                    and any(rule.startswith("computer_") and matches_rule(rule, a) for rule in self.session_allow)
                ):
                    return "allow", a, f"{step.app_name} is allowed in this chat"
                return "ask", a, why
            if verdict == "allow":
                if self.session_policy == "always-ask" or any(matches_rule(rule, a) for rule in (*self.ask_rules, *self.session_ask)):
                    return "ask", a, "an always-ask rule requires confirmation"
                return "allow", a, why

        if step.risk:
            return "ask", a, step.risk
        if not step.app:
            return "allow", a, "only the list of windows, or nothing"
        if self.session_policy == "always-ask" or any(matches_rule(rule, a) for rule in (*self.ask_rules, *self.session_ask)):
            return "ask", a, "an always-ask rule requires confirmation"
        if self.full_access:
            return "allow", a, "full access"
        if any(rule.startswith("computer_") and matches_rule(rule, a) for rule in self.session_allow):
            return "allow", a, f"{step.app_name} is allowed in this chat"
        return "ask", a, f"swax has not used {step.app_name} in this chat yet"

    async def authorize(self, tool: str, args: dict[str, Any], root: Path, *,
                        call_id: str = "", hooks: Any = None) -> tuple[bool, str, ToolAssessment]:
        """Authorize a tool call, invoking `PermissionRequest` hooks and `prompter` when the verdict is 'ask'."""
        if tool not in _computer.TOOLS:
            allowed, reason, assessment = await self._authorize(tool, args, root, self.evaluate(tool, args, root), call_id, hooks=hooks)
        else:
            judged = await asyncio.to_thread(self.evaluate, tool, args, root)       # it looks at the screen
            _computer.remember(call_id, judged[1].step, granted=False)              # its words, for the chat
            allowed, reason, assessment = await self._authorize(tool, args, root, judged, call_id, hooks=hooks)
            if allowed:
                _computer.remember(call_id, judged[1].step, granted=True)
        if not allowed and hooks is not None:
            try:
                await hooks.trigger("PermissionDenied", {
                    "tool": tool,
                    "path": assessment.target,
                    "args": args,
                    "reason": reason,
                    "category": assessment.category,
                })
            except Exception:
                pass
        return allowed, reason, assessment

    async def _authorize(self, tool: str, args: dict[str, Any], root: Path, judged: tuple, call_id: str,
                         *, hooks: Any = None) -> tuple[bool, str, ToolAssessment]:
        verdict, assessment, reason = judged
        if verdict == "allow":
            return True, reason, assessment
        if verdict == "deny":
            return False, reason, assessment

        if hooks is not None:
            try:
                pr_results = await hooks.trigger("PermissionRequest", {
                    "tool": tool,
                    "path": assessment.target,
                    "args": args,
                    "reason": reason,
                    "category": assessment.category,
                })
            except Exception:
                pr_results = []
            for hr in pr_results:
                if hr.permission_decision == "deny" or hr.blocked:
                    return False, hr.reason or hr.output or "denied by PermissionRequest hook", assessment
                if hr.permission_decision == "allow":
                    # Never let an automated hook bypass human confirmation for irreversible, risky, or once-only steps
                    if assessment.once or assessment.no_way_back or (assessment.step is not None and assessment.step.risk):
                        continue
                    return True, hr.reason or "approved by PermissionRequest hook", assessment

        if self.prompter is None:
            return False, f"no permission prompter configured ({reason})", assessment

        req = PermissionRequest(req_id=uuid.uuid4().hex[:10], tool=tool, args=args,
                                assessment=assessment, reason=reason, call_id=call_id)
        decision = await self.prompter.ask_permission(req)
        rule = decision.rule or assessment.suggested_rule
        if decision.action == "allow_once" or (assessment.once and decision.action in ("allow_session", "allow_always", "always_ask")):
            return True, "approved once", assessment
        if assessment.step is not None and decision.action == "allow_always":
            decision.action = "allow_session"           # nothing is allowed for longer than this chat
        if decision.action == "allow_session":
            self.add_allow(rule, persist=False)
            return True, f"approved for session ({rule})", assessment
        if decision.action == "allow_always":
            self.add_allow(rule, persist=True)
            return True, f"saved allow rule ({rule})", assessment
        if decision.action == "always_ask":
            self.add_ask(rule, persist=False)
            return True, f"approved once; set to always-ask for session ({rule})", assessment
        if decision.action == "deny_session":
            self.add_deny(rule, persist=False)
            return False, f"denied for session ({rule})", assessment
        self._refused.add(self._step(tool, args))
        return False, decision.reason or "denied by user", assessment

    def describe(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "session_policy": self.session_policy,
            "allow_rules": list(self.allow_rules),
            "deny_rules": list(self.deny_rules),
            "ask_rules": list(self.ask_rules),
            "session_allow": list(self.session_allow),
            "session_deny": list(self.session_deny),
            "session_ask": list(self.session_ask),
            "config_path": str(self.config_path) if self.config_path else None,
        }


class NarrowedPolicy(PermissionPolicy):
    """The permissions of another agent in a stricter mode: a lead that only coordinates, a helper that only reads.

    The rules are not copied. A rule the user adds, or an "always allow", holds for both at once and is saved with the other's
    own mode, and when the user makes the other one stricter, this one follows."""

    def __init__(self, base: PermissionPolicy, mode: str):
        self.__dict__.update(base=base, _mode=mode, _prompter=None)

    @property
    def mode(self) -> str:                                      # type: ignore[override]
        return min(self._mode, self.base.mode, key=_MODES_BY_POWER.index)

    @mode.setter
    def mode(self, mode: str) -> None:
        self.__dict__["_mode"] = mode

    @property
    def prompter(self) -> PermissionPrompter | None:            # type: ignore[override]
        return self._prompter or self.base.prompter

    @prompter.setter
    def prompter(self, prompter: PermissionPrompter | None) -> None:
        self.__dict__["_prompter"] = prompter

    def save(self, *, global_scope: bool = False) -> Path | None:
        return self.base.save(global_scope=global_scope)


_MODES_BY_POWER = ("plan", "default", "auto-edit", "yolo")


def _of_the_base(name: str) -> property:
    return property(lambda self: getattr(self.base, name), lambda self, value: setattr(self.base, name, value))


for _name in ("session_policy", "root", "allow_rules", "deny_rules", "ask_rules", "session_allow", "session_deny", "session_ask", "_mode_of_file", "_refused"):
    setattr(NarrowedPolicy, _name, _of_the_base(_name))
