"""Lifecycle Hooks Engine (`~/.swax/hooks.json`, `<project>/.agent/hooks.json`, `.claude/settings.json`).

Full Claude Code Hooks Guide implementation supporting:
  - Both swax flat hook entries and Claude Code nested `{matcher, hooks: [...]}` matcher groups
  - Auto-discovery of `~/.swax/hooks.json`, `~/.claude/settings.json`, `<project>/.agent/hooks.json`,
    `<project>/.claude/settings.json`, and `<project>/.claude/settings.local.json` (project files require trust)
  - All 5 handler types:
      1. `command`  Local shell script/command (JSON event payload on stdin, exit 0/2 + JSON stdout)
      2. `http`     POST webhook with SSRF/metadata guard and optional custom headers
      3. `prompt`   Single-turn LLM evaluator returning `{"ok": true|false, "reason": "..."}`
      4. `agent`    Scoped subagent verifier inspecting files/tests and returning `{"ok": true|false, "reason": "..."}`
      5. `mcp_tool` Invokes a tool on a connected MCP server
  - Conditional `if` permission-rule filtering (e.g. `"if": "Bash(git *)"`, `"if": "Edit(*.py)"`)
  - One-shot `once: true` hooks (disarmed automatically after the first successful run)
  - Custom `statusMessage` spinner updates, `systemMessage` user notices, `suppressOutput`, `async: true`
  - `disableAllHooks: true` setting and runtime `/hooks on|off` toggle

Lifecycle Events:
    SessionStart        Session opened
    SessionEnd          Session closed
    UserPromptSubmit    Before processing a user prompt (blocking; can inject additionalContext)
    PermissionRequest   Before prompting the user for permission (JSON `permissionDecision`: allow/deny)
    PermissionDenied    After a permission check denies a tool call
    PreToolUse          Before a tool runs (blocking; can rewrite args via updatedInput)
    PostToolUse         After a tool succeeds (can inject additionalContext)
    PostToolUseFailure  After a tool fails (can inject diagnostic additionalContext)
    PostEdit            After file-editing tools (`write_file`, `str_replace`, `multi_edit`, `move_path`, `delete_path`)
    Stop                Before a turn finishes (blocking with `stop_hook_active` loop guard)
    StopFailure         When a turn ends with an unhandled error
    OnTurnDone          Companion fired when a turn finishes
    SubagentStart       Before an ephemeral/custom subagent runs (can inject additionalContext)
    SubagentStop        After a subagent finishes
    PreCompact          Before context compaction (blocking)
    PostCompact         After context compaction (can re-inject additionalContext)
    Notification        When swax needs user attention (e.g. permission approval)
    ConfigChange        When hook/permission config is reloaded or modified mid-session (blocking)
    WorktreeCreate      When a git worktree is created for a worker or `--worktree` session
    TeammateIdle        When an Agent Team teammate finishes a turn
    TaskCreated         Before a shared board task is created (blocking)
    TaskCompleted       Before a shared board task is marked done (blocking)
    OnSwarmDone         After parallel `swarm_run` completes
    OnPoPVVerified      When a PoPV VerificationReceipt is minted
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import difflib
import ipaddress
import json
import math
import os
import re
import shlex
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import warnings
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable, Literal

from swarm import paths as _paths
from swarm.tools import processes

VALID_EVENTS = (
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "PermissionRequest",
    "PermissionDenied",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PostEdit",
    "Stop",
    "StopFailure",
    "OnTurnDone",
    "SubagentStart",
    "SubagentStop",
    "PreCompact",
    "PostCompact",
    "Notification",
    "ConfigChange",
    "WorktreeCreate",
    "TeammateIdle",
    "TaskCreated",
    "TaskCompleted",
    "OnSwarmDone",
    "OnPoPVVerified",
)
BLOCKING_EVENTS = frozenset({
    "PreToolUse", "UserPromptSubmit", "PermissionRequest", "Stop", "PreCompact",
    "ConfigChange", "TeammateIdle", "TaskCreated", "TaskCompleted",
})
# Per Claude Code spec, PermissionRequest decides via JSON permissionDecision, NOT exit code 2
EXIT_CODE_2_BLOCKING = BLOCKING_EVENTS - {"PermissionRequest"}
IF_ELIGIBLE_EVENTS = frozenset({
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "PostEdit",
    "PermissionRequest", "PermissionDenied",
})
EDIT_TOOLS = {"write_file", "str_replace", "multi_edit", "move_path", "delete_path"}
DEFAULT_HOOK_TIMEOUT = 15.0
DEFAULT_PROMPT_HOOK_TIMEOUT = 30.0
DEFAULT_AGENT_HOOK_TIMEOUT = 60.0
MAX_HOOK_OUTPUT_CHARS = 2_000
MAX_HOOK_CONTEXT_CHARS = 4_000
MAX_STOP_HOOK_BLOCKS = 3

# Reverse alias map so Claude Code matchers like "Write|Edit" or "Bash" match swax tool names
_TOOL_ALIASES_REV: dict[str, tuple[str, ...]] = {
    "read_file": ("Read",),
    "write_file": ("Write",),
    "str_replace": ("Edit",),
    "multi_edit": ("Edit", "MultiEdit"),
    "bash": ("Bash",),
    "powershell": ("Bash", "PowerShell"),
    "bash_background": ("Bash",),
    "grep": ("Grep",),
    "glob": ("Glob",),
    "list_dir": ("LS",),
    "web_fetch": ("WebFetch",),
    "web_search": ("WebSearch",),
    "task": ("Task", "Agent"),
}

_REGEX_HINT = re.compile(r"[|()^$+?\\]")
_IF_EXPR_RE = re.compile(r"^\s*([A-Za-z0-9_.*-]+)(?:\((.*)\))?\s*$")
_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")
_IN_HOOK_AGENT: contextvars.ContextVar[bool] = contextvars.ContextVar("swax_in_hook_agent", default=False)


def _tool_candidates(tool: str) -> list[str]:
    if not tool:
        return []
    return [tool, *_TOOL_ALIASES_REV.get(tool, ())]


def _matches_pattern(pattern: str, candidate: str) -> bool:
    if not candidate:
        return False
    if fnmatch(candidate, pattern):
        return True
    if _REGEX_HINT.search(pattern):
        try:
            if re.fullmatch(pattern, candidate) or re.search(pattern, candidate):
                return True
        except re.error:
            pass
    return False


# Canonical Claude Code tool name mapping for hook payloads (`tool_name` / `tool_input`)
_CLAUDE_TOOL_NAME: dict[str, str] = {
    "read_file": "Read",
    "write_file": "Write",
    "str_replace": "Edit",
    "multi_edit": "MultiEdit",
    "bash": "Bash",
    "powershell": "Bash",
    "bash_background": "Bash",
    "grep": "Grep",
    "glob": "Glob",
    "list_dir": "LS",
    "web_fetch": "WebFetch",
    "web_search": "WebSearch",
    "task": "Agent",
}
_SHELL_HOOK_TOOLS = frozenset({"bash", "powershell", "bash_background", "run_tests"})


def _claude_tool_name(tool: str) -> str:
    return _CLAUDE_TOOL_NAME.get(tool, tool)


def _claude_tool_input(tool: str, args: dict[str, Any] | None, path: str = "") -> dict[str, Any]:
    """Build Claude Code-compatible `tool_input` dict (ensuring `file_path`, `command`, etc.)."""
    out = dict(args) if isinstance(args, dict) else {}
    if path and "file_path" not in out:
        out["file_path"] = path
    if "path" in out and "file_path" not in out:
        out["file_path"] = out["path"]
    if "file_path" in out and "path" not in out:
        out["path"] = out["file_path"]
    if tool in _SHELL_HOOK_TOOLS and "command" not in out:
        cmd_val = out.get("cmd") or out.get("script")
        if cmd_val is not None:
            out["command"] = cmd_val
    if tool == "str_replace":
        out = _renamed(out, _CLAUDE_EDIT_NAMES)
    elif tool == "multi_edit" and isinstance(out.get("edits"), list):
        out["edits"] = [_renamed(e, _CLAUDE_EDIT_NAMES) if isinstance(e, dict) else e for e in out["edits"]]
    return out


# What the text of an edit is called: swax's name -> Claude Code's name
_CLAUDE_EDIT_NAMES = {"old": "old_string", "new": "new_string", "allow_multi_edit": "replace_all"}
_SWAX_EDIT_NAMES = {theirs: ours for ours, theirs in _CLAUDE_EDIT_NAMES.items()}


def _renamed(args: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    return {(k if names.get(k, k) in args else names[k]): v for k, v in args.items()}


def own_input(tool: str, updated: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """A hook's `updatedInput` in swax's own argument names, so that a hook written for Claude Code can change an edit."""
    out = dict(updated)
    if tool == "str_replace":
        out = _renamed(out, _SWAX_EDIT_NAMES)
    elif tool == "multi_edit" and isinstance(out.get("edits"), list):
        out["edits"] = [_renamed(e, _SWAX_EDIT_NAMES) if isinstance(e, dict) else e for e in out["edits"]]
    # the payload has the file under both names; the one that was changed counts
    for ours, theirs in (("path", "file_path"), ("file_path", "path")):
        if ours in args and theirs not in args and theirs in out:
            changed = out.pop(theirs)
            if out.get(ours, args[ours]) == args[ours]:
                out[ours] = changed
    return out


def _parse_timeout(raw: Any, default: float, *, source: str = "", event: str = "") -> float:
    """A positive finite timeout in seconds. For anything else (null, '30s', 0) the hook runs with the default and a warning:
    a safety hook must never be off because of a typing mistake."""
    if raw is _UNSET:
        return default
    try:
        val = math.nan if raw is None or isinstance(raw, bool) else float(raw)
    except (TypeError, ValueError, OverflowError):
        val = math.nan
    if not math.isfinite(val) or val <= 0:
        warnings.warn(f"Hook on {event} has an invalid timeout {raw!r}, so it runs with {default:g} seconds. "
                      f"Write a number of seconds in {source}", RuntimeWarning, stacklevel=3)
        return default
    return val


_UNSET = object()


def _primary_target(tool: str, args: dict[str, Any] | None, path: str = "") -> str:
    a = args if isinstance(args, dict) else {}
    if tool in _SHELL_HOOK_TOOLS:
        return str(a.get("command") or a.get("cmd") or a.get("script") or a.get("args") or path or "").strip()
    if tool in ("web_fetch", "http_request", "open_page"):
        return str(a.get("url") or path or "").strip()
    if tool == "web_search":
        return str(a.get("query") or "").strip()
    return str(a.get("file_path") or a.get("path") or a.get("dst") or a.get("pattern") or path or "").strip()


def matches_if_expr(expr: str, *, tool: str = "", args: dict[str, Any] | None = None, path: str = "") -> bool:
    """Evaluate Claude Code permission-rule `if` filter like `Bash(git *)` or `Edit(*.py)`.

    For shell tools, inspects every sub-command in compound/chained commands (`&&`, `;`, `|`, `sudo`, `env`)
    so `Bash(rm *)` matches `cd a && rm -rf x`, `ls; rm x`, and `sudo rm x`.
    """
    raw = (expr or "").strip()
    if not raw or raw == "*":
        return True
    m = _IF_EXPR_RE.match(raw)
    if not m:
        return False
    tool_pat = m.group(1).strip()
    arg_pat = m.group(2)

    cands = _tool_candidates(tool)
    if not cands:
        return False
    if not any(
        fnmatch(c, tool_pat) or fnmatch(c.lower(), tool_pat.lower())
        for c in cands
    ):
        return False

    if arg_pat is None or arg_pat.strip() in ("", "*"):
        return True
    arg_pat = arg_pat.strip()
    target = _primary_target(tool, args, path)
    if not target:
        return False
    if fnmatch(target, arg_pat) or fnmatch(target.replace("\\", "/"), arg_pat.replace("\\", "/")):
        return True
    if tool in _SHELL_HOOK_TOOLS:
        from swarm.security import commands as _commands
        for sub in _commands.everything(target):
            if fnmatch(sub, arg_pat):
                return True
        return False
    # Basename convenience match for file tools (`Edit(*.py)` matches `src/app.py`)
    if fnmatch(Path(target).name, arg_pat):
        return True
    return False


@dataclass
class HookSpec:
    event: str
    command: str = ""
    matcher: str = "*"
    timeout: float = DEFAULT_HOOK_TIMEOUT
    block_on_fail: bool = False
    source: str = ""
    hook_type: Literal["command", "http", "prompt", "agent", "mcp_tool"] = "command"
    url: str = ""
    headers: dict[str, str] | None = None
    run_async: bool = False
    if_expr: str = ""
    once: bool = False
    status_message: str = ""
    prompt: str = ""
    model: str = ""
    mcp_server: str = ""
    mcp_tool: str = ""
    mcp_args: dict[str, Any] | None = None
    scope_id: str = ""
    _fired_ok: bool = False

    def display_target(self) -> str:
        if self.hook_type == "http":
            return self.url
        if self.hook_type in ("prompt", "agent"):
            return self.prompt.replace("\n", " ")[:90]
        if self.hook_type == "mcp_tool":
            return f"mcp:{self.mcp_server}/{self.mcp_tool}"
        return self.command

    def matches(self, *, tool: str = "", path: str = "", kind: str = "", args: dict[str, Any] | None = None) -> bool:
        if self.once and self._fired_ok:
            return False
        m = (self.matcher or "*").strip()
        if m and m != "*":
            matched_basic = False
            for cand in _tool_candidates(tool):
                if _matches_pattern(m, cand):
                    matched_basic = True
                    break
            if not matched_basic and path:
                if _matches_pattern(m, path) or _matches_pattern(m, Path(path).name):
                    matched_basic = True
            if not matched_basic and kind and _matches_pattern(m, kind):
                matched_basic = True
            if not matched_basic:
                return False
        if self.if_expr and self.event in IF_ELIGIBLE_EVENTS:
            if not matches_if_expr(self.if_expr, tool=tool, args=args, path=path):
                return False
        return True


@dataclass
class HookResult:
    event: str
    command: str
    ok: bool
    exit_code: int
    output: str
    blocked: bool = False
    decision: str = ""
    permission_decision: str = ""
    reason: str = ""
    additional_context: str = ""
    system_message: str = ""
    updated_input: dict[str, Any] | None = None
    async_started: bool = False
    suppress_output: bool = False
    continue_run: bool = True


def _fill(command: str, values: dict[str, str], windows: bool = os.name == "nt") -> str:
    """The command with its {names} replaced. Raises ValueError for a value that Windows' shell can't take safely."""
    out, quote, i, percents = [], "", 0, 0
    while i < len(command):
        m = re.compile(r"\{(event|tool|path|root)\}").match(command, i)
        if m is None:
            c = command[i]
            if c == "\\" and not windows and quote != "'":
                out.append(command[i:i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
            elif not quote and (c == '"' or c == "'" and not windows):
                quote = c
            out.append(c)
            i += 1
            continue
        i, value = m.end(), values[m[1]]
        if m[1] == "path" and value.startswith("-"):
            value = "./" + value                            # a file, not an option
        if windows:
            percents += value.count("%")                    # two of them, also from two values, can name a variable
            if re.search(r'["\r\n\0]', value) or percents > 1:
                raise ValueError(f"the {m[1]} {value!r} holds signs that Windows' shell would run")
            if not quote and value and not re.fullmatch(r"[\w.:\\/+@-]+", value):
                value = f'"{value}"' if not value.endswith("\\") else f'"{value}\\"'
            elif quote and command[i:i + 1] == '"' and value.endswith("\\"):
                value += "\\"
        elif quote == '"':
            value = re.sub(r'([\\"$`])', r"\\\1", value)
        elif quote:
            value = value.replace("'", "'\"'\"'")
        elif value:
            value = shlex.quote(value)
        out.append(value)
    return "".join(out)


def _extract_json_dict(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else None
        except ValueError:
            pass
    # Fallback for LLM prompt/agent responses that wrap JSON inside prose or code fences
    m = _JSON_OBJ_RE.search(text)
    if m:
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else None
        except ValueError:
            return None
    return None


def _parse_json_decision(raw_stdout: str, event: str, *, allow_embedded: bool = False) -> dict[str, Any]:
    """Parse optional Claude-compatible JSON decision payload from hook stdout / HTTP / prompt / agent output."""
    text = (raw_stdout or "").strip()
    if not text:
        return {}
    if allow_embedded:
        data = _extract_json_dict(text)
    else:
        if not text.startswith("{"):
            return {}
        try:
            data = json.loads(text)
        except ValueError:
            return {}
    if not isinstance(data, dict):
        return {}

    hso = data.get("hookSpecificOutput") if isinstance(data.get("hookSpecificOutput"), dict) else {}
    decision = str(data.get("decision") or "").strip().lower()
    perm_dec = str(hso.get("permissionDecision") or data.get("permissionDecision") or "").strip().lower()
    # Support `{"ok": false, "reason": "..."}` used by Claude Code `prompt` and `agent` hooks
    if "ok" in data and isinstance(data["ok"], bool) and not decision:
        decision = "allow" if data["ok"] else "block"
    if not decision and perm_dec in ("deny", "block"):
        decision = "block"
    elif not decision and perm_dec == "allow":
        decision = "allow"
    continue_run = data.get("continue") is not False
    if not continue_run and not decision:
        decision = "block"

    reason = str(
        data.get("reason")
        or data.get("stopReason")
        or hso.get("permissionDecisionReason")
        or ""
    ).strip()[:MAX_HOOK_OUTPUT_CHARS]

    add_ctx = str(
        hso.get("additionalContext")
        or data.get("additionalContext")
        or ""
    ).strip()[:MAX_HOOK_CONTEXT_CHARS]

    sys_msg = str(data.get("systemMessage") or "").strip()[:MAX_HOOK_OUTPUT_CHARS]
    suppress = bool(data.get("suppressOutput", False))

    upd_raw = hso.get("updatedInput") if isinstance(hso.get("updatedInput"), dict) else data.get("updatedInput")
    updated_input = dict(upd_raw) if isinstance(upd_raw, dict) else None

    blocked = (decision == "block") and (event in BLOCKING_EVENTS)
    return {
        "decision": decision,
        "permission_decision": perm_dec if perm_dec in ("allow", "deny", "ask") else "",
        "reason": reason,
        "additional_context": add_ctx,
        "system_message": sys_msg,
        "updated_input": updated_input,
        "blocked": blocked,
        "suppress_output": suppress,
        "continue_run": continue_run,
    }


def _ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified


def _check_http_url(url: str) -> str:
    """Validate an HTTP hook URL: allow http/https (including localhost), block cloud metadata & DNS rebinding to link-local/unspecified IPs."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return f"invalid HTTP hook URL: {url!r}"
    host = parsed.hostname.strip().lower()
    if host in ("metadata.google.internal", "metadata", "metadata.goog"):
        return f"HTTP hook blocked cloud metadata host: {host}"
    try:
        ip = ipaddress.ip_address(host)
        if _ip_blocked(ip):
            return f"HTTP hook blocked link-local/metadata host: {host}"
        return ""
    except ValueError:
        pass
    # Resolve DNS to prevent rebinding/A-record pointing at IMDS 169.254.169.254 / 0.0.0.0
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return ""  # Let the HTTP request itself report DNS failure cleanly
    for _, _, _, _, sockaddr in infos:
        try:
            resolved_ip = ipaddress.ip_address(sockaddr[0])
            if _ip_blocked(resolved_ip):
                return f"HTTP hook blocked host {host!r} resolving to forbidden IP {resolved_ip}"
        except ValueError:
            continue
    return ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"HTTP hook blocked redirect to {newurl}", headers, fp)


def _is_claude_source(source: str) -> bool:
    norm = source.replace("\\", "/").lower()
    return "/.claude/settings" in norm


_TYPE_NEEDS = {"command": ("command",), "http": ("url",), "prompt": ("prompt",), "agent": ("prompt",), "mcp_tool": ("server", "tool")}


def event_name(typed: str) -> str:
    """The event that is meant, in any case; what was typed if there is none."""
    return next((e for e in VALID_EVENTS if e.lower() == typed.lower()), typed)


def _unknown_event(name: str) -> str:
    near = difflib.get_close_matches(name.lower(), [e.lower() for e in VALID_EVENTS], n=1)
    return f"there is no event {name!r}" + (f", did you mean {event_name(near[0])}?" if near else ". /hooks events shows all")


def _filter_mistake(matcher: str, if_expr: str) -> str:
    """Why a matcher or an `if` can never match anything, "" if they are fine. A guard that never runs looks like one that found nothing."""
    if re.search(r"[|()^$+]", matcher):             # without these it is a pattern like *.py, and no regular expression
        try:
            re.compile(matcher)
        except re.error as exc:
            return f"the matcher {matcher!r} is no valid pattern ({exc})"
    if if_expr and not _IF_EXPR_RE.match(if_expr):
        return f"the `if` {if_expr!r} is not understood. Write it like Bash(git *)"
    return ""


def _mistakes(mapping: dict[str, Any], *, claude: bool, whole_file: bool) -> list[str]:
    """What in these hooks would be passed over in silence. Claude Code has events and types that swax does not have: no mistake there."""
    out: list[str] = []

    def entry(ev: str, item: Any, outer: dict[str, Any]) -> None:
        if not isinstance(item, dict):
            out.append(f"{ev}: a hook must be an object, not {json.dumps(item)[:60]}")
            return
        if isinstance(item.get("hooks"), list):
            for one in item["hooks"]:
                entry(ev, one, {k: item[k] for k in ("matcher", "if") if k in item})
            return
        kind = str(item.get("type") or "command").strip().lower()
        if kind not in _TYPE_NEEDS:
            if not claude:
                out.append(f"{ev}: there is no type {kind!r}, only {', '.join(_TYPE_NEEDS)}")
            return
        if missing := [k for k in _TYPE_NEEDS[kind] if not str(item.get(k) or "").strip()]:
            out.append(f"{ev}: a hook of the type {kind} has no \"{missing[0]}\"")
            return
        both = {**outer, **item}
        if why := _filter_mistake(str(both.get("matcher", "*")), str(both.get("if") or "").strip()):
            out.append(f"{ev}: {why}")

    for ev, entries in mapping.items():
        if ev not in VALID_EVENTS:
            if not claude and (not whole_file or isinstance(entries, list)):        # beside the events a file may hold notes of its owner
                out.append(_unknown_event(str(ev)))
        elif not isinstance(entries, list):
            out.append(f"{ev}: a list [ ... ] of hooks is expected")
        else:
            for item in entries:
                entry(ev, item, {})
    return out


def _parse_entry(
    ev: str,
    item: dict[str, Any],
    source: str,
    *,
    scope_id: str = "",
    claude_style: bool | None = None,
) -> list[HookSpec]:
    """Parse either a flat swax hook entry OR a Claude nested `{matcher, hooks: [...]}` block."""
    if not isinstance(item, dict):
        return []
    is_claude = _is_claude_source(source) if claude_style is None else claude_style
    # Claude Code hooks (`.claude/settings*.json` or nested `{matcher, hooks: [...]}`) only block on exit 2 or JSON decision
    default_block = False if is_claude else (ev == "PreToolUse")
    # Claude nested schema: {"matcher": "Write|Edit", "hooks": [{...}]}
    nested = item.get("hooks")
    if isinstance(nested, list):
        outer_matcher = str(item.get("matcher", "*"))
        outer_if = str(item.get("if", "")).strip()
        specs: list[HookSpec] = []
        for sub in nested:
            if not isinstance(sub, dict):
                continue
            merged = {**sub}
            if "matcher" not in merged:
                merged["matcher"] = outer_matcher
            if outer_if and "if" not in merged:
                merged["if"] = outer_if
            specs.extend(_parse_entry(ev, merged, source, scope_id=scope_id, claude_style=True))
        return specs

    raw_type = str(item.get("type") or "command").strip().lower()
    run_async = bool(item.get("async", item.get("run_async", False)))
    matcher = str(item.get("matcher", "*"))
    if_expr = str(item.get("if") or "").strip()
    once = bool(item.get("once", False))
    status_message = str(item.get("statusMessage") or item.get("status_message") or "").strip()
    raw_to = item.get("timeout", _UNSET)

    if raw_type == "http":
        url = str(item.get("url") or "").strip()
        if not url:
            return []
        timeout = _parse_timeout(raw_to, DEFAULT_HOOK_TIMEOUT, source=source, event=ev)
        headers = {str(k): str(v) for k, v in (item.get("headers") or {}).items()} if isinstance(item.get("headers"), dict) else None
        return [HookSpec(
            event=ev,
            command=url,
            matcher=matcher,
            timeout=timeout,
            block_on_fail=bool(item.get("block_on_fail", False)),
            source=source,
            hook_type="http",
            url=url,
            headers=headers,
            run_async=run_async,
            if_expr=if_expr,
            once=once,
            status_message=status_message,
            scope_id=scope_id,
        )]

    if raw_type in ("prompt", "agent"):
        prompt_text = str(item.get("prompt") or "").strip()
        if not prompt_text:
            return []
        default_to = DEFAULT_AGENT_HOOK_TIMEOUT if raw_type == "agent" else DEFAULT_PROMPT_HOOK_TIMEOUT
        timeout = _parse_timeout(raw_to, default_to, source=source, event=ev)
        return [HookSpec(
            event=ev,
            command=prompt_text[:80],
            matcher=matcher,
            timeout=timeout,
            block_on_fail=bool(item.get("block_on_fail", False)),
            source=source,
            hook_type=raw_type,  # type: ignore[arg-type]
            run_async=run_async,
            if_expr=if_expr,
            once=once,
            status_message=status_message,
            prompt=prompt_text,
            model=str(item.get("model") or "").strip(),
            scope_id=scope_id,
        )]

    if raw_type == "mcp_tool":
        server = str(item.get("server") or "").strip()
        tool_name = str(item.get("tool") or "").strip()
        if not server or not tool_name:
            return []
        timeout = _parse_timeout(raw_to, DEFAULT_HOOK_TIMEOUT, source=source, event=ev)
        mcp_args = dict(item["args"]) if isinstance(item.get("args"), dict) else None
        return [HookSpec(
            event=ev,
            command=f"mcp:{server}/{tool_name}",
            matcher=matcher,
            timeout=timeout,
            block_on_fail=bool(item.get("block_on_fail", False)),
            source=source,
            hook_type="mcp_tool",
            run_async=run_async,
            if_expr=if_expr,
            once=once,
            status_message=status_message,
            mcp_server=server,
            mcp_tool=tool_name,
            mcp_args=mcp_args,
            scope_id=scope_id,
        )]

    if raw_type != "command":
        return []
    cmd = str(item.get("command") or "").strip()
    if not cmd:
        return []
    timeout = _parse_timeout(raw_to, DEFAULT_HOOK_TIMEOUT, source=source, event=ev)
    return [HookSpec(
        event=ev,
        command=cmd,
        matcher=matcher,
        timeout=timeout,
        block_on_fail=bool(item.get("block_on_fail", default_block)),
        source=source,
        hook_type="command",
        run_async=run_async,
        if_expr=if_expr,
        once=once,
        status_message=status_message,
        scope_id=scope_id,
    )]


def parse_hooks_mapping(mapping: dict[str, Any], source: str, *, scope_id: str = "") -> dict[str, list[HookSpec]]:
    """Parse a `{EventName: [...]}` dict (from JSON config or YAML frontmatter) into HookSpecs."""
    out: dict[str, list[HookSpec]] = {}
    if not isinstance(mapping, dict):
        return out
    for ev, entries in mapping.items():
        if ev not in VALID_EVENTS or not isinstance(entries, list):
            continue
        parsed: list[HookSpec] = []
        for item in entries:
            parsed.extend(_parse_entry(ev, item, source, scope_id=scope_id))
        if parsed:
            out[ev] = parsed
    return out


def _read_hooks_file(path: Path) -> dict[str, Any]:
    """The whole file. ValueError says in plain words what is wrong with it."""
    text = path.read_bytes()
    try:
        raw = json.loads(text.decode("utf-8-sig").strip() or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"There is a mistake in {path}: {exc.msg}, line {exc.lineno}, column {exc.colno}.") from exc
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"There is a mistake in {path}: it is no readable JSON.") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Not understood in {path}: the file must be an object {{ ... }}.")
    if "hooks" in raw and not isinstance(raw["hooks"], dict):
        raise ValueError(f"Not understood in {path}: \"hooks\" must be an object {{ ... }} with the names of events.")
    return raw


def _save_hooks_file(path: Path, data: dict[str, Any]) -> None:
    """Whole or not at all. A file of the project stays as readable for others as it was."""
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600 if path.parent == _paths.swax_home().resolve() else 0o644
    _paths.write_private(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    if os.name != "nt" and mode != 0o600:
        os.chmod(path, mode)


class HookManager:
    """Loads global + trusted project hooks and executes matching hooks safely with timeout."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root).resolve() if root is not None else Path.cwd().resolve()
        self.hooks: dict[str, list[HookSpec]] = {e: [] for e in VALID_EVENTS}
        self._scoped: dict[str, dict[str, list[HookSpec]]] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self.problems: list[str] = []               # what in the files is not understood: a guard that is off must not look as if it were on
        self._good: dict[Path, dict[str, Any]] = {}     # what was last read from each file
        self.disabled: bool = False
        self.config_disabled: bool = False
        self._harness: Any = None
        self._listener: Callable[[str, dict[str, Any]], None] | None = None
        self.reload()

    def bind(self, *, harness: Any = None, listener: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        """Bind runtime Harness & event listener so `prompt`, `agent`, `mcp_tool`, and `statusMessage` work."""
        if harness is not None:
            self._harness = harness
        if listener is not None:
            self._listener = listener

    def _emit_ui(self, kind: str, data: dict[str, Any]) -> None:
        cb = self._listener
        if cb is not None:
            try:
                cb(kind, data)
            except Exception:
                pass

    def config_paths(self) -> list[Path]:
        user_cfgs = [_paths.swax_home() / "hooks.json"]
        if os.environ.get("INCLUDE_HOME_SKILLS", "1") != "0":
            user_cfgs.append(_paths.user_home() / ".claude" / "settings.json")
        project_cfgs = [
            self.root / ".agent" / "hooks.json",
            self.root / ".claude" / "settings.json",
            self.root / ".claude" / "settings.local.json",
        ]
        from swarm.security import trust
        return [*user_cfgs, *(project_cfgs if trust.trusted(self.root) else [])]

    def reload(self) -> int:
        self.hooks = {e: [] for e in VALID_EVENTS}
        self.config_disabled = False
        self.problems = []
        total = 0
        seen: set[Path] = set()
        for cfg in self.config_paths():
            rp = cfg.resolve()
            if rp in seen or not rp.is_file():
                continue
            seen.add(rp)
            try:
                raw = _read_hooks_file(rp)
            except (OSError, ValueError) as exc:
                raw = self._good.get(rp)
                kept = " The hooks that were read from it before stay on." if raw else " None of its hooks run."
                self.problems.append(f"{exc}{kept}" if isinstance(exc, ValueError) else f"{rp} can't be read: {exc.strerror or exc}.{kept}")
                if raw is None:
                    continue
            else:
                self._good[rp] = raw
            if raw.get("disableAllHooks") is True:
                self.config_disabled = True
            nested = isinstance(raw.get("hooks"), dict)
            mapping = raw["hooks"] if nested else raw
            self.problems += [f"Not understood in {rp}: {m}" for m in _mistakes(mapping, claude=_is_claude_source(str(rp)), whole_file=not nested)]
            for ev, parsed in parse_hooks_mapping(mapping, str(rp)).items():
                self.hooks[ev].extend(parsed)
                total += len(parsed)
        return total

    def add_scoped_hooks(self, scope_id: str, mapping: dict[str, Any], source: str) -> int:
        """Register temporary frontmatter hooks for a subagent or skill invocation."""
        parsed = parse_hooks_mapping(mapping, source, scope_id=scope_id)
        if parsed:
            self._scoped[scope_id] = parsed
        return sum(len(v) for v in parsed.values())

    def remove_scoped_hooks(self, scope_id: str) -> None:
        self._scoped.pop(scope_id, None)

    def _specs_for(self, event: str) -> list[HookSpec]:
        base = list(self.hooks.get(event) or ())
        for scoped_map in self._scoped.values():
            base.extend(scoped_map.get(event) or ())
        return base

    def describe(self) -> list[dict[str, Any]]:
        rows = []
        idx = 1
        for ev in VALID_EVENTS:
            for s in self._specs_for(ev):
                rows.append({
                    "index": idx,
                    "event": ev,
                    "type": s.hook_type,
                    "matcher": s.matcher,
                    "if": s.if_expr,
                    "once": s.once,
                    "fired_ok": s._fired_ok,
                    "status_message": s.status_message,
                    "command": s.display_target(),
                    "timeout": s.timeout,
                    "block_on_fail": s.block_on_fail,
                    "async": s.run_async,
                    "source": s.source,
                })
                idx += 1
        return rows

    def _run_http_sync(self, spec: HookSpec, payload: dict[str, Any]) -> HookResult:
        if bad := _check_http_url(spec.url):
            return HookResult(
                event=spec.event, command=spec.url, ok=False, exit_code=-1,
                output=bad, blocked=spec.block_on_fail, reason=bad,
            )
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "swax-hooks/1", **(spec.headers or {})}
        req = urllib.request.Request(spec.url, data=body, headers=headers, method="POST")
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=max(1.0, spec.timeout)) as resp:
                status = int(getattr(resp, "status", 200))
                raw_text = resp.read(65536).decode("utf-8", errors="replace").strip()
            parsed = _parse_json_decision(raw_text, spec.event)
            ok = 200 <= status < 300
            blocked = bool(parsed.get("blocked")) or (not ok and spec.block_on_fail)
            reason = parsed.get("reason") or ("" if ok else f"HTTP {status}: {raw_text[:300]}")
            return HookResult(
                event=spec.event, command=spec.url, ok=ok and not blocked, exit_code=0 if ok else status,
                output=raw_text[:MAX_HOOK_OUTPUT_CHARS], blocked=blocked,
                decision=parsed.get("decision", ""),
                permission_decision=parsed.get("permission_decision", ""),
                reason=reason,
                additional_context=parsed.get("additional_context", ""),
                system_message=parsed.get("system_message", ""),
                updated_input=parsed.get("updated_input"),
                suppress_output=bool(parsed.get("suppress_output", False)),
                continue_run=bool(parsed.get("continue_run", True)),
            )
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(4096).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            out = f"HTTP {exc.code}: {err_body or exc.reason}"[:MAX_HOOK_OUTPUT_CHARS]
            return HookResult(
                event=spec.event, command=spec.url, ok=False, exit_code=exc.code,
                output=out, blocked=spec.block_on_fail, reason=out,
            )
        except Exception as exc:
            out = f"{type(exc).__name__}: {exc}"[:MAX_HOOK_OUTPUT_CHARS]
            return HookResult(
                event=spec.event, command=spec.url, ok=False, exit_code=-1,
                output=out, blocked=spec.block_on_fail, reason=out,
            )

    def _run_one_sync(self, spec: HookSpec, payload: dict[str, Any]) -> HookResult:
        if spec.hook_type == "http":
            return self._run_http_sync(spec, payload)
        values = {
            "event": spec.event,
            "tool": str(payload.get("tool", "")),
            "path": str(payload.get("path", "")),
            "root": str(self.root),
        }
        try:
            cmd = _fill(spec.command, values)
        except ValueError as exc:
            msg = f"hook not run: {exc}"
            return HookResult(event=spec.event, command=spec.command, ok=False, exit_code=-1,
                              output=msg, blocked=spec.block_on_fail, reason=msg)
        limit = max(1.0, spec.timeout)
        try:
            proc, job = processes.start(
                cmd, shell=True, cwd=self.root, at_end=True,
                env={
                    **os.environ,
                    **{f"SWAX_HOOK_{k.upper()}": v.replace("\0", "") for k, v in values.items()},
                    "CLAUDE_PROJECT_DIR": str(self.root),
                },
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            )
            try:
                stdout, stderr = proc.communicate(json.dumps(payload, ensure_ascii=False, default=str), timeout=limit)
            except BaseException:
                processes.end(proc, job)            # the shell alone is not enough: what it started would go on, and hold us here
                try:
                    proc.communicate(timeout=1)
                except Exception:
                    pass
                raise
            processes.release(proc, job)
            stdout, stderr = (stdout or "").strip(), (stderr or "").strip()
            combined = ((stdout + ("\n" + stderr if stderr else "")) if stdout else stderr).strip()[:MAX_HOOK_OUTPUT_CHARS]
            rc = proc.returncode
            if rc == 0:
                parsed = _parse_json_decision(stdout, spec.event)
                blocked = bool(parsed.get("blocked"))
                return HookResult(
                    event=spec.event, command=cmd, ok=not blocked, exit_code=0,
                    output=combined, blocked=blocked,
                    decision=parsed.get("decision", ""),
                    permission_decision=parsed.get("permission_decision", ""),
                    reason=parsed.get("reason", ""),
                    additional_context=parsed.get("additional_context", ""),
                    system_message=parsed.get("system_message", ""),
                    updated_input=parsed.get("updated_input"),
                    suppress_output=bool(parsed.get("suppress_output", False)),
                    continue_run=bool(parsed.get("continue_run", True)),
                )
            # Claude Code convention: exit code 2 strictly blocks on blocking-eligible events (except PermissionRequest)
            if rc == 2 and spec.event in EXIT_CODE_2_BLOCKING:
                reason = (stderr or stdout or "blocked by hook (exit 2)")[:MAX_HOOK_OUTPUT_CHARS]
                return HookResult(
                    event=spec.event, command=cmd, ok=False, exit_code=2,
                    output=combined or reason, blocked=True, decision="block", reason=reason,
                )
            blocked = spec.block_on_fail and spec.event in EXIT_CODE_2_BLOCKING
            return HookResult(
                event=spec.event, command=cmd, ok=False, exit_code=rc,
                output=combined, blocked=blocked,
                decision="block" if blocked else "",
                reason=(combined or f"exit {rc}") if blocked else "",
            )
        except subprocess.TimeoutExpired:
            msg = f"hook timed out after {limit:g}s"
            return HookResult(
                event=spec.event, command=cmd, ok=False, exit_code=-1,
                output=msg, blocked=spec.block_on_fail, reason=msg if spec.block_on_fail else "",
            )
        except Exception as exc:
            return HookResult(
                event=spec.event, command=cmd, ok=False, exit_code=-1,
                output=f"{type(exc).__name__}: {exc}", blocked=False,
            )

    async def _run_prompt_hook(self, spec: HookSpec, payload: dict[str, Any]) -> HookResult:
        """Execute a Claude Code `type: "prompt"` single-turn LLM evaluator hook."""
        from pydantic_ai import Agent
        from swarm.providers import fast_model_spec, make_model
        from swarm.within import within

        if self._harness is None:
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output="prompt hook requires an active Harness", blocked=False,
            )
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)[:8000]
        user_prompt = (
            spec.prompt.replace("$ARGUMENTS", payload_json)
            if "$ARGUMENTS" in spec.prompt
            else f"{spec.prompt}\n\nEvent payload:\n```json\n{payload_json}\n```"
        )
        model = self._harness.model
        if spec.model:
            if spec.model.lower() == "fast":
                fspec = fast_model_spec(getattr(self._harness, "model_name", None))
                if fspec:
                    model = make_model(fspec)
            else:
                model = make_model(spec.model)

        judge = Agent(
            model,
            system_prompt=(
                "You are a strict lifecycle hook evaluator. "
                "Respond ONLY with a single JSON object: "
                '{"ok": true} or {"ok": false, "reason": "concise explanation"}'
                " (or Claude Code hookSpecificOutput JSON when appropriate)."
            ),
        )
        try:
            res = await within(judge.run(user_prompt), timeout=max(2.0, spec.timeout))
            raw = str(getattr(res, "output", "") or "").strip()
        except Exception as exc:
            msg = f"prompt hook failed: {type(exc).__name__}: {exc}"[:MAX_HOOK_OUTPUT_CHARS]
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output=msg, blocked=spec.block_on_fail, reason=msg if spec.block_on_fail else "",
            )

        parsed = _parse_json_decision(raw, spec.event, allow_embedded=True)
        blocked = bool(parsed.get("blocked"))
        return HookResult(
            event=spec.event, command=spec.display_target(), ok=not blocked, exit_code=0 if not blocked else 2,
            output=raw[:MAX_HOOK_OUTPUT_CHARS], blocked=blocked,
            decision=parsed.get("decision", "block" if blocked else "allow"),
            permission_decision=parsed.get("permission_decision", ""),
            reason=parsed.get("reason", ""),
            additional_context=parsed.get("additional_context", ""),
            system_message=parsed.get("system_message", ""),
            updated_input=parsed.get("updated_input"),
            suppress_output=bool(parsed.get("suppress_output", False)),
            continue_run=bool(parsed.get("continue_run", True)),
        )

    async def _run_agent_hook(self, spec: HookSpec, payload: dict[str, Any]) -> HookResult:
        """Execute a Claude Code `type: "agent"` autonomous subagent verifier hook."""
        from swarm.tools.subagent import run_subagent
        from swarm.within import within

        if self._harness is None:
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output="agent hook requires an active Harness", blocked=False,
            )
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)[:6000]
        body = (
            spec.prompt.replace("$ARGUMENTS", payload_json)
            if "$ARGUMENTS" in spec.prompt
            else f"{spec.prompt}\n\nEvent payload:\n```json\n{payload_json}\n```"
        )
        task = (
            f"{body}\n\n"
            "Verify the condition using read-only/verification tools, then end your response with a JSON verdict: "
            '{"ok": true} or {"ok": false, "reason": "what failed"}.'
        )
        tok = _IN_HOOK_AGENT.set(True)
        try:
            sub = await within(
                run_subagent(self._harness, task, mode="verify", model=spec.model or None),
                timeout=max(5.0, spec.timeout),
            )
            raw = (sub.report or "").strip()
        except Exception as exc:
            msg = f"agent hook failed: {type(exc).__name__}: {exc}"[:MAX_HOOK_OUTPUT_CHARS]
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output=msg, blocked=spec.block_on_fail, reason=msg if spec.block_on_fail else "",
            )
        finally:
            _IN_HOOK_AGENT.reset(tok)

        parsed = _parse_json_decision(raw, spec.event, allow_embedded=True)
        blocked = bool(parsed.get("blocked"))
        return HookResult(
            event=spec.event, command=spec.display_target(), ok=not blocked, exit_code=0 if not blocked else 2,
            output=raw[:MAX_HOOK_OUTPUT_CHARS], blocked=blocked,
            decision=parsed.get("decision", "block" if blocked else "allow"),
            permission_decision=parsed.get("permission_decision", ""),
            reason=parsed.get("reason", ""),
            additional_context=parsed.get("additional_context", ""),
            system_message=parsed.get("system_message", ""),
            updated_input=parsed.get("updated_input"),
            suppress_output=bool(parsed.get("suppress_output", False)),
            continue_run=bool(parsed.get("continue_run", True)),
        )

    async def _run_mcp_tool_hook(self, spec: HookSpec, payload: dict[str, Any]) -> HookResult:
        """Execute a Claude Code `type: "mcp_tool"` handler on an already-connected MCP server."""
        from swarm.within import within

        if self._harness is None:
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output="mcp_tool hook requires an active Harness", blocked=False,
            )
        mcp = getattr(self._harness.toolbox, "mcp", None)
        client = mcp.clients.get(spec.mcp_server.strip().lower().replace("-", "_")) if mcp is not None else None
        if client is None or not getattr(client, "connected", False):
            msg = f"MCP server {spec.mcp_server!r} is not connected"
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output=msg, blocked=spec.block_on_fail, reason=msg if spec.block_on_fail else "",
            )
        call_args = {**(spec.mcp_args or {}), "event_payload": payload}
        try:
            raw_obj = await within(client.call_tool(spec.mcp_tool, call_args), timeout=max(2.0, spec.timeout))
            raw = raw_obj if isinstance(raw_obj, str) else json.dumps(raw_obj, ensure_ascii=False, default=str)
        except Exception as exc:
            msg = f"mcp_tool hook failed: {type(exc).__name__}: {exc}"[:MAX_HOOK_OUTPUT_CHARS]
            return HookResult(
                event=spec.event, command=spec.display_target(), ok=False, exit_code=-1,
                output=msg, blocked=spec.block_on_fail, reason=msg if spec.block_on_fail else "",
            )

        parsed = _parse_json_decision(raw, spec.event)
        blocked = bool(parsed.get("blocked"))
        return HookResult(
            event=spec.event, command=spec.display_target(), ok=not blocked, exit_code=0 if not blocked else 2,
            output=raw[:MAX_HOOK_OUTPUT_CHARS], blocked=blocked,
            decision=parsed.get("decision", ""),
            permission_decision=parsed.get("permission_decision", ""),
            reason=parsed.get("reason", ""),
            additional_context=parsed.get("additional_context", ""),
            system_message=parsed.get("system_message", ""),
            updated_input=parsed.get("updated_input"),
            suppress_output=bool(parsed.get("suppress_output", False)),
            continue_run=bool(parsed.get("continue_run", True)),
        )

    async def _run_spec(self, spec: HookSpec, full_payload: dict[str, Any]) -> HookResult:
        if spec.status_message:
            self._emit_ui("hook_status", {"event": spec.event, "message": spec.status_message})
        if spec.hook_type == "prompt":
            res = await self._run_prompt_hook(spec, full_payload)
        elif spec.hook_type == "agent":
            res = await self._run_agent_hook(spec, full_payload)
        elif spec.hook_type == "mcp_tool":
            res = await self._run_mcp_tool_hook(spec, full_payload)
        else:
            res = await asyncio.to_thread(self._run_one_sync, spec, full_payload)
        # Per Claude Code spec: `once: true` disarms ONLY after a successful non-blocked run
        if spec.once and res.ok and not res.blocked:
            spec._fired_ok = True
        if res.system_message and not res.suppress_output:
            self._emit_ui("hook_message", {"event": spec.event, "message": res.system_message})
        return res

    async def trigger(self, event: str, payload: dict[str, Any]) -> list[HookResult]:
        if self.disabled or self.config_disabled or _IN_HOOK_AGENT.get():
            return []
        specs = self._specs_for(event)
        if not specs:
            return []
        tool = str(payload.get("tool", ""))
        path = str(payload.get("path", ""))
        kind = str(payload.get("kind", ""))
        args = payload.get("args") if isinstance(payload.get("args"), dict) else None
        matched = [s for s in specs if s.matches(tool=tool, path=path, kind=kind, args=args)]
        if not matched:
            return []
        claude_extra: dict[str, Any] = {}
        if tool:
            claude_extra["tool_name"] = _claude_tool_name(tool)
            claude_extra["tool_input"] = _claude_tool_input(tool, args, path)
        full_payload = {"event": event, "hook_event_name": event, "cwd": str(self.root), **claude_extra, **payload}
        results: list[HookResult] = []
        for spec in matched:
            if spec.run_async and (event not in BLOCKING_EVENTS or not spec.block_on_fail):
                task = asyncio.create_task(self._run_spec(spec, full_payload))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
                results.append(HookResult(
                    event=event, command=spec.display_target(),
                    ok=True, exit_code=0, output="", async_started=True,
                ))
                continue
            res = await self._run_spec(spec, full_payload)
            results.append(res)
            if res.blocked or (event == "PermissionRequest" and res.permission_decision in ("allow", "deny")):
                break
        return results

    async def test_event(self, event: str, *, tool: str = "", path: str = "", command_arg: str = "") -> list[HookResult]:
        """Run matching hooks for `event` with a realistic sample payload (used by `/hooks test`)."""
        if event not in self.hooks:
            raise ValueError(f"Unknown hook event {event!r}. Valid events: {', '.join(VALID_EVENTS)}")
        sample: dict[str, Any] = {"dry_run": True}
        if tool:
            sample["tool"] = tool
        elif event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PostEdit", "PermissionRequest", "PermissionDenied"):
            sample["tool"] = "write_file"
        if path:
            sample["path"] = path
        elif event in ("PreToolUse", "PostToolUse", "PostEdit", "PermissionRequest"):
            sample["path"] = "example.py"
        if command_arg:
            sample["args"] = {"command": command_arg}
        elif sample.get("path"):
            sample["args"] = {"path": sample["path"]}
        if event == "UserPromptSubmit":
            sample["prompt"] = "sample prompt"
        elif event in ("Stop", "OnTurnDone"):
            sample.update({"steps": 1, "model": "test", "stop_hook_active": False})
        elif event == "StopFailure":
            sample.update({"error": "sample error", "model": "test"})
        elif event == "Notification":
            sample.update({"kind": "permission_request", "message": "Sample notification"})
        elif event == "WorktreeCreate":
            sample.update({"name": "worker", "branch": "swax/worker", "worktree_path": str(self.root / ".agent/worktrees/worker")})
        elif event == "ConfigChange":
            sample.update({"source": str(self.root / ".agent/hooks.json"), "action": "reload"})
        return await self.trigger(event, sample)


STARTER_HOOKS_CONFIG: dict[str, Any] = {
    "hooks": {
        "PreToolUse": [
            {
                "matcher": "Write|Edit",
                "hooks": [
                    {
                        "type": "command",
                        "command": "python -c \"import json,sys; d=json.load(sys.stdin); p=d.get('path',''); sys.exit(2) if p.endswith('.lock') else sys.exit(0)\"",
                        "statusMessage": "Checking protected files...",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "PostEdit": [
            {
                "matcher": "*.py",
                "command": "python -m py_compile {path}",
                "statusMessage": "Syntax-checking Python edit...",
                "timeout": 15,
            }
        ],
    }
}


def init_hooks_file(root: str | Path | None = None, *, global_scope: bool = False) -> Path:
    """Scaffold a starter `hooks.json` in `<root>/.agent/hooks.json` or `~/.swax/hooks.json`."""
    r = Path(root).resolve() if root is not None else Path.cwd().resolve()
    target = (_paths.swax_home() / "hooks.json") if global_scope else (r / ".agent" / "hooks.json")
    if target.exists():
        raise FileExistsError(f"Hooks config already exists at {target}")
    _save_hooks_file(target, STARTER_HOOKS_CONFIG)
    return target


def add_hook_entry(
    root: str | Path | None,
    *,
    event: str,
    matcher: str = "*",
    command: str = "",
    hook_type: str = "command",
    url: str = "",
    prompt: str = "",
    if_expr: str = "",
    once: bool = False,
    run_async: bool = False,
    status_message: str = "",
    global_scope: bool = False,
) -> Path:
    """Append a Claude-compatible hook entry to `<root>/.agent/hooks.json` or `~/.swax/hooks.json`."""
    event, hook_type = event_name(event), hook_type.lower()
    if event not in VALID_EVENTS:
        raise ValueError(f"Unknown event {event!r}. Valid events: {', '.join(VALID_EVENTS)}")
    if hook_type not in ("command", "http", "prompt", "agent"):
        raise ValueError(f"There is no type {hook_type!r}, only command, http, prompt and agent")
    if why := _filter_mistake(matcher or "*", if_expr) or (_check_http_url(url) if hook_type == "http" else ""):
        raise ValueError(why)
    r = Path(root).resolve() if root is not None else Path.cwd().resolve()
    target = (_paths.swax_home() / "hooks.json") if global_scope else (r / ".agent" / "hooks.json")
    data: dict[str, Any] = {}
    if target.is_file():
        try:
            data = _read_hooks_file(target)
        except ValueError as exc:
            raise ValueError(f"Refusing to overwrite invalid JSON in {target}: {exc}") from exc
    if "hooks" not in data and any(e in data for e in VALID_EVENTS):
        hooks_obj = data                        # the events stand at the top here; beside a "hooks" they would not be read any more
    else:
        hooks_obj = data.setdefault("hooks", {})
    ev_list = hooks_obj.setdefault(event, [])
    if not isinstance(ev_list, list):
        raise ValueError(f"{event} in {target} is no list [ ... ], and adding to it would lose what is there. Repair it first")

    handler: dict[str, Any] = {"type": hook_type}
    if hook_type == "http":
        handler["url"] = url
    elif hook_type in ("prompt", "agent"):
        handler["prompt"] = prompt
    else:
        handler["command"] = command
    if if_expr:
        handler["if"] = if_expr
    if once:
        handler["once"] = True
    if run_async:
        handler["async"] = True
    if status_message:
        handler["statusMessage"] = status_message

    ev_list.append({"matcher": matcher or "*", "hooks": [handler]})
    _save_hooks_file(target.resolve(), data)
    return target


def remove_hook_by_index(hm: HookManager, index: int) -> dict[str, Any]:
    """Remove the 1-based hook listed by `hm.describe()` from its JSON file and reload."""
    rows = hm.describe()
    if index < 1 or index > len(rows):
        raise IndexError(f"Hook index {index} out of range (1..{len(rows)})")
    target_row = rows[index - 1]
    shown = [s for ev in VALID_EVENTS for s in hm._specs_for(ev)][index - 1]
    src_path = Path(target_row["source"])
    if not src_path.is_file():
        raise FileNotFoundError(f"Hook source file not found: {src_path}")
    if shown.scope_id:
        raise ValueError(f"It belongs to a skill or an agent and ends with it. It is written in {src_path}")
    raw = _read_hooks_file(src_path)
    hooks_obj = raw.get("hooks") if isinstance(raw.get("hooks"), dict) else raw
    ev_list = hooks_obj.get(target_row["event"])
    if not isinstance(ev_list, list):
        raise ValueError(f"Event {target_row['event']!r} not found in {src_path}")

    # Match the Nth VALID parsed hook inside that (source, event) so invalid entries never shift indices
    same_pos = sum(
        1 for r in rows[:index - 1]
        if r["source"] == target_row["source"] and r["event"] == target_row["event"]
    )
    now = parse_hooks_mapping({target_row["event"]: ev_list}, str(src_path)).get(target_row["event"], [])
    if len(now) <= same_pos or now[same_pos] != dataclasses.replace(shown, _fired_ok=False):
        hm.reload()
        raise LookupError(f"{src_path} was changed in the meantime, so #{index} may be another hook now. Nothing was removed. /hooks shows the new list")
    seen_pos = 0
    removed = False
    new_ev_list: list[Any] = []
    ev_name = target_row["event"]
    src_str = str(src_path)
    for item in ev_list:
        if removed or not isinstance(item, dict):
            new_ev_list.append(item)
            continue
        if isinstance(item.get("hooks"), list):
            outer_matcher = str(item.get("matcher", "*"))
            outer_if = str(item.get("if", "")).strip()
            kept_subs = []
            for sub in item["hooks"]:
                merged = {**sub} if isinstance(sub, dict) else {}
                if "matcher" not in merged:
                    merged["matcher"] = outer_matcher
                if outer_if and "if" not in merged:
                    merged["if"] = outer_if
                valid_count = len(_parse_entry(ev_name, merged, src_str, claude_style=True)) if isinstance(sub, dict) else 0
                if valid_count == 0:
                    kept_subs.append(sub)
                    continue
                if not removed and seen_pos == same_pos:
                    removed = True
                else:
                    kept_subs.append(sub)
                seen_pos += valid_count
            if kept_subs:
                new_ev_list.append({**item, "hooks": kept_subs})
        else:
            valid_count = len(_parse_entry(ev_name, item, src_str))
            if valid_count == 0:
                new_ev_list.append(item)
                continue
            if seen_pos == same_pos:
                removed = True
            else:
                new_ev_list.append(item)
            seen_pos += valid_count
    if not removed:
        raise LookupError(f"Could not locate hook #{index} inside {src_path}")
    hooks_obj[target_row["event"]] = new_ev_list
    _save_hooks_file(src_path, raw)
    hm.reload()
    return target_row
