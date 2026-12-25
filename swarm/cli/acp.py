"""ACP mode (`swax --acp`): Agent Client Protocol (v1) JSON-RPC 2.0 server over stdin/stdout.

Lets editors (Zed, JetBrains, Neovim, VS Code ACP clients) and multi-agent orchestrators
drive `swax` over newline-delimited JSON-RPC 2.0 with bidirectional requests:

  client -> agent   initialize      protocol version + agentCapabilities + agentInfo
                    authenticate    auth handshake (no-op when env keys are configured)
                    session/new     start a session (cwd, mcpServers, optional append systemPrompt)
                    session/load    reopen a saved ~/.swax session and replay its transcript
                    session/prompt  run one turn; streams session/update and replies on completion
                    session/cancel  cancel an in-flight turn (notification)
                    session/list    saved sessions of a folder, newest first
                    session/set_mode, session/set_model

  agent -> client   session/update              agent_message_chunk, agent_thought_chunk, tool_call,
                                                tool_call_update (file edits as diffs), plan, usage_update
                    session/request_permission  ask the client to approve/deny a tool call (edits as a diff)

  swax's own (ACP leaves names starting with "_" to agents; the swax VS Code extension uses them):
                    _swax/models, _swax/steer, _swax/compact, _swax/delete_session, _swax/mask,
                    _swax/net (see acp_net.py)
                    _swax/event     live command output, waiting for a model, compaction...; only sent to
                                    clients that say clientCapabilities._meta.swax

Reuses the exact same `Hub`, `Harness`, `Sandbox`, `PermissionPolicy`, `MCPManager`,
and `SessionStore` as the terminal CLI.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from swarm import auth as _auth
from swarm import catalog as _catalog
from swarm import paths as _paths
from swarm.costs import estimate_cost
from swarm.harness import base_prompt
from swarm.hub import Hub, Session
from swarm.security import masking as _masking
from swarm.security.permissions import PermissionDecision, PermissionPolicy, PermissionRequest
from swarm.security.sandbox import Sandbox
from swarm.sessions import SessionStore, new_session_id
from swarm.resilience import explain
from swarm.tools import agents as _agents
from swarm.tools.local import planned_edit
from swarm.tools.mcp_client import MCPServerSpec
from swarm.tools.toolbox import Toolbox
from swarm.updater import package_version

if TYPE_CHECKING:
    from swarm.cli.acp_net import NetDesk

PROTOCOL_VERSION = 1

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603
AUTH_REQUIRED = -32000          # ACP: no usable API key

MODES = [
    {"id": "default", "name": "Ask first", "description": "Asks before it edits files or runs commands"},
    {"id": "auto-edit", "name": "Auto-edit", "description": "Edits files by itself, asks before commands"},
    {"id": "plan", "name": "Plan", "description": "Reads and plans only, changes nothing"},
    {"id": "yolo", "name": "Full access", "description": "Never asks. Use it only in a folder you can afford to lose"},
]
EDIT_TOOLS = ("write_file", "str_replace", "multi_edit", "delete_path")
MAX_DIFF_CHARS = 400_000        # bigger edits are reported without their text
PERMISSION_TIMEOUT = 3600.0     # a person may be away from the editor for a while
MAX_RESULT_CHARS = 100_000      # of a tool result; the model's own copy is shortened separately
MAX_LINE_CHARS = 2_000          # of one live output line
MAX_OUTPUT_LINES = 500          # live output lines sent per tool call; the result has the rest

PERMISSION_OPTIONS = [
    {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Allow for this session", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Deny", "kind": "reject_once"},
    {"optionId": "reject_always", "name": "Deny for this session", "kind": "reject_always"},
]

# ACP tool call kind classification (icons in editors like Zed)
TOOL_KINDS: dict[str, str] = {
    "bash": "execute",
    "powershell": "execute",
    "bash_background": "execute",
    "bash_input": "execute",
    "bash_kill": "execute",
    "bash_status": "read",
    "bash_list": "read",
    "env_check": "read",
    "list_dir": "search",
    "file_info": "read",
    "read_file": "read",
    "read_skill": "read",
    "search_skills": "search",
    "grep": "search",
    "glob": "search",
    "git_status": "read",
    "git_diff": "read",
    "git_log": "read",
    "write_file": "edit",
    "str_replace": "edit",
    "multi_edit": "edit",
    "move_path": "move",
    "delete_path": "delete",
    "http_request": "fetch",
    "write_todos": "think",
    "task": "think",
    "spawn_agent": "think",
    "message_agent": "think",
    "wait_for_agents": "think",
    "list_agents": "read",
    "close_agent": "think",
    "swarm_run": "think",
    "merge_agent": "edit",
    "board_read": "read",
    "board_add_task": "think",
    "board_claim_task": "think",
    "board_complete_task": "think",
    "board_post_finding": "think",
    "send_message": "fetch",
    "list_peers": "read",
}

USAGE_KEYS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_tokens", "llm_calls")


class ProtocolError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def shorten(text: str) -> str:
    """The start and the end of a long result."""
    cut = len(text) - MAX_RESULT_CHARS
    half = MAX_RESULT_CHARS // 2
    return f"{text[:half]}\n\n… {cut:,} characters left out …\n\n{text[-half:]}" if cut > 0 else text


def text_content(text: str) -> dict[str, Any]:
    return {"type": "content", "content": {"type": "text", "text": text}}


def tool_failed(result: str) -> bool:
    return str(result).startswith((
        "Error", "[Permission denied", "Blocked by policy", "The user denied", "Cancelled", "[Skipped",
        "[Guardrail blocked", "[Blocked by",
    ))


def diff_content(path: Any, old: str | None, new: str) -> list[dict[str, Any]]:
    """ACP `diff` content for one file. Empty when nothing changed or it is too big to send."""
    if old == new or len(old or "") + len(new) > MAX_DIFF_CHARS:
        return []
    return [{"type": "diff", "path": str(path), "oldText": old, "newText": new}]


def replayed_diffs(cwd: Path, name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    """Diffs for an edit in a reopened session: only the changed parts are known, not the whole file."""
    path = str(args.get("file_path") or args.get("path") or "")
    if not path:
        return []
    if name == "write_file":
        return diff_content(cwd / path, None, str(args.get("content") or ""))
    edits = args.get("edits") if name == "multi_edit" else [args] if name == "str_replace" else []
    return [d for e in edits if isinstance(e, dict)
            for d in diff_content(cwd / path, str(e.get("old") or ""), str(e.get("new") or ""))] \
        if isinstance(edits, list) else []


def title_for(name: str, args: dict[str, Any]) -> str:
    if name == "bash":
        return str(args.get("command") or "bash")[:120]
    if name == "powershell":
        return f"powershell: {str(args.get('script') or '')[:100]}"
    if name in ("read_file", "write_file"):
        return f"{name} {args.get('file_path', '')}".strip()
    if name in ("str_replace", "multi_edit", "delete_path", "file_info", "list_dir"):
        return f"{name} {args.get('path', '')}".strip()
    if name == "move_path":
        return f"move {args.get('src', '')} -> {args.get('dst', '')}"
    if name == "grep":
        return f"grep /{args.get('pattern', '')}/"
    if name == "glob":
        return f"glob {args.get('pattern', '')}"
    if name == "task":
        return f"subagent [{args.get('mode', 'explore')}]: {str(args.get('description', ''))[:80]}"
    if name == "swarm_run":
        return f"swarm_run ({len(args.get('tasks') or [])} workers)"
    return name


def prompt_text(blocks: list[dict[str, Any]]) -> str:
    """Convert ACP prompt content blocks (text, resource_link, embedded resource) to prompt text."""
    parts: list[str] = []
    for block in blocks or []:
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "resource_link":
            parts.append(f"[file: {block.get('uri')}]")
        elif kind == "resource":
            resource = block.get("resource") or {}
            if "text" in resource:
                parts.append(f'<file uri="{resource.get("uri", "")}">\n{resource["text"]}\n</file>')
            else:
                parts.append(f"[binary resource: {resource.get('uri', '')}]")
        else:
            raise ProtocolError(INVALID_PARAMS, f"content type {kind!r} is not supported")
    return "\n\n".join(p for p in parts if p)


def parse_acp_mcp_servers(entries: list[dict[str, Any]] | None) -> list[MCPServerSpec]:
    """Translate ACP's `mcpServers` list into `MCPServerSpec` items for `MCPManager`."""
    specs: list[MCPServerSpec] = []
    for entry in entries or []:
        name = str(entry["name"])
        transport = entry.get("type")
        if transport in ("http", "streamable-http"):
            headers = {h["name"]: h["value"] for h in entry.get("headers") or []}
            url = str(entry["url"])
            specs.append(MCPServerSpec(name=name, kind="http", target=url, url=url, headers=headers or None))
        elif transport in (None, "stdio"):
            cmd = str(entry["command"])
            args = [str(a) for a in (entry.get("args") or [])]
            env = {e["name"]: e["value"] for e in entry.get("env") or []}
            specs.append(MCPServerSpec(
                name=name, kind="stdio", target=" ".join([cmd, *args]),
                command=cmd, args=args, env=env or None,
            ))
        else:
            raise ProtocolError(INVALID_PARAMS, f"MCP transport {transport!r} is not supported")
    return specs


# ------------------------------------------------------ JSON-RPC 2.0 wire ---


class ACPConnection:
    """Bidirectional newline-delimited JSON-RPC 2.0 connection over an asyncio loop."""

    def __init__(self, out: TextIO):
        self.out = out
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._waiting: dict[Any, asyncio.Future] = {}

    def send(self, payload: dict[str, Any]) -> None:
        line = json.dumps({"jsonrpc": "2.0", **payload}, ensure_ascii=False)
        with self._lock:
            self.out.write(line + "\n")
            self.out.flush()

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.send({"method": method, "params": params})

    def reply(self, request_id: Any, result: Any) -> None:
        self.send({"id": request_id, "result": result})

    def fail(self, request_id: Any, code: int, message: str) -> None:
        self.send({"id": request_id, "error": {"code": code, "message": message}})

    async def request(self, method: str, params: dict[str, Any], *, timeout: float = 300.0) -> Any:
        """Send an agent->client JSON-RPC request and await the client's response."""
        loop = asyncio.get_running_loop()
        req_id = f"swax-{next(self._ids)}"
        fut: asyncio.Future = loop.create_future()
        self._waiting[req_id] = fut
        self.send({"id": req_id, "method": method, "params": params})
        try:
            msg = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._waiting.pop(req_id, None)
            raise ProtocolError(INTERNAL_ERROR, f"client timed out answering {method}") from exc
        except asyncio.CancelledError:
            self._waiting.pop(req_id, None)
            raise
        if "error" in msg:
            err = msg["error"] or {}
            raise ProtocolError(int(err.get("code", INTERNAL_ERROR)), str(err.get("message", "")))
        return msg.get("result")

    def resolve_response(self, message: dict[str, Any]) -> None:
        """Wake the coroutine waiting on an agent->client request."""
        fut = self._waiting.pop(message.get("id"), None)
        if fut is not None and not fut.done():
            fut.set_result(message)

    def hang_up(self) -> None:
        """Client disconnected: fail every pending agent->client request cleanly."""
        for req_id in list(self._waiting):
            self.resolve_response({"id": req_id, "error": {"code": INTERNAL_ERROR, "message": "client disconnected"}})


# ---------------------------------------- Bidirectional Permission Prompter ---


class ACPPermissionPrompter:
    """Bridges swax's PermissionPolicy directly to ACP `session/request_permission`."""

    def __init__(self, conn: ACPConnection, chat: "ACPChat"):
        self.conn = conn
        self.chat = chat

    async def ask_permission(self, req: PermissionRequest) -> PermissionDecision:
        if self.chat.cancelled:
            return PermissionDecision(action="deny", reason="cancelled")
        call_id = req.call_id or req.req_id
        title = f"{req.tool}: {req.assessment.target}" if req.assessment.target else req.tool
        edit = planned_edit(self.chat.session.workspace, req.tool, req.args)
        try:
            answer = await self.conn.request("session/request_permission", {
                "sessionId": self.chat.id,
                "toolCall": {
                    "toolCallId": call_id,
                    "title": title[:160],
                    "kind": TOOL_KINDS.get(req.tool, "other"),
                    "status": "pending",
                    "rawInput": req.args,
                    **({"content": diff_content(*edit)} if edit else {}),
                },
                "options": PERMISSION_OPTIONS,
                "_meta": {"swax": {"tool": req.tool, "reason": req.reason, "rule": req.assessment.suggested_rule,
                                   "danger": req.assessment.dangerous_reason,
                                   "outside": req.assessment.outside_workspace}},
            }, timeout=PERMISSION_TIMEOUT)
        except (ProtocolError, asyncio.CancelledError):
            return PermissionDecision(action="deny", reason="client cancelled or disconnected")

        outcome = (answer or {}).get("outcome") or {}
        if outcome.get("outcome") != "selected":
            return PermissionDecision(action="deny", reason="cancelled by client")
        choice = outcome.get("optionId")
        if choice == "allow_once":
            return PermissionDecision(action="allow_once")
        if choice == "allow_always":
            return PermissionDecision(action="allow_session", rule=req.assessment.suggested_rule)
        if choice == "reject_always":
            # Remember denial for the rest of this session
            self.chat.permissions.add_deny(req.assessment.suggested_rule, persist=False)
            return PermissionDecision(action="deny", reason="denied for this session")
        return PermissionDecision(action="deny", reason="denied by client")


# ----------------------------------------------------------- ACP Chat State ---


@dataclass
class ACPChat:
    id: str
    hub_name: str
    session: Session
    permissions: PermissionPolicy
    sandbox: Sandbox
    cancelled: bool = False
    current_call_id: str | None = None
    streamed_text_this_step: bool = False
    error: str = ""                         # why the last turn failed
    before: dict[str, tuple[Path, str | None]] = field(default_factory=dict)   # call id -> file before the edit
    output_lines: int = 0
    active_task: asyncio.Task | None = None
    cost: float = 0.0
    usage: Counter = field(default_factory=Counter)
    turn_usage: Counter = field(default_factory=Counter)
    sub_seq: itertools.count = field(default_factory=lambda: itertools.count(1))

    def record_usage(self, u: Any) -> dict[str, int]:
        inp = int(getattr(u, "input_tokens", 0) or 0)
        out = int(getattr(u, "output_tokens", 0) or 0)
        reas = int(getattr(u, "output_reasoning_tokens", 0) or 0)
        cached = int(getattr(u, "cache_read_tokens", 0) or 0)
        calls = int(getattr(u, "requests", 0) or 0)
        delta = {
            "input_tokens": inp,
            "output_tokens": out,
            "reasoning_tokens": reas,
            "cached_tokens": cached,
            "llm_calls": calls,
        }
        for k, v in delta.items():
            self.usage[k] += v
            self.turn_usage[k] += v
        return delta


# -------------------------------------------------------------- ACP Server ---


class ACPServer:
    """Drives one `Hub` over JSON-RPC 2.0 according to the Agent Client Protocol v1 spec."""

    def __init__(
        self,
        stdin: TextIO,
        stdout: TextIO,
        *,
        model: Any = "super-vl",
        swarm: bool = False,
        sandbox_mode: str = "auto",
        permission_mode: str = "default",
    ):
        self.stdin = stdin
        self.stdout = stdout
        self.model = model
        self.swarm = swarm
        self.sandbox_mode = sandbox_mode
        self.permission_mode = permission_mode
        self.swax_client = False                # our own extension: it understands _swax/event

        _paths.ensure_home_dirs()
        self.conn = ACPConnection(stdout)
        self.hub = Hub()
        self.store = SessionStore()
        self.chats: dict[str, ACPChat] = {}
        self._by_hub_name: dict[str, ACPChat] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self.hub.events.subscribe(self._on_hub_event)
        self.net: NetDesk | None = None         # the Swax Network, once the editor asks for it

    # ---------------------------------------------- EventBus -> session/update

    def _notify_update(self, chat_id: str, update: dict[str, Any]) -> None:
        self.conn.notify("session/update", {"sessionId": chat_id, "update": update})

    def _notify_swax(self, chat_id: str, kind: str, **data: Any) -> None:
        if self.swax_client:
            self.conn.notify("_swax/event", {"sessionId": chat_id, "kind": kind, **data})

    def _refused(self, chat: ACPChat, d: dict[str, Any], why: str) -> None:
        """A call that ended without running: the client may never have seen it start."""
        name, args = str(d.get("tool") or "tool"), d.get("args") or {}
        self._notify_update(chat.id, {
            "sessionUpdate": "tool_call",
            "toolCallId": str(d.get("id") or chat.current_call_id or "unknown"),
            "title": title_for(name, args),
            "kind": TOOL_KINDS.get(name, "other"),
            "status": "failed",
            "rawInput": args,
            "content": [text_content(why)],
            "_meta": {"swax": {"tool": name}},
        })

    def _edited(self, chat: ACPChat, call_id: str, failed: bool) -> list[dict[str, Any]]:
        """What the edit really did to the file, now that it ran."""
        path, old = chat.before.pop(call_id, (None, None))
        if path is None or failed:
            return []
        try:
            new = path.read_bytes().decode("utf-8").replace("\r\n", "\n") if path.is_file() else ""
        except (OSError, ValueError):
            return []
        return diff_content(path, old, new)

    def _on_hub_event(self, event) -> None:
        chat = self._by_hub_name.get(event.session)
        if chat is None:
            return
        kind, d = event.kind, event.data

        if kind == "thinking":
            chat.streamed_text_this_step = False
        elif kind == "thinking_delta":
            if d.get("delta"):
                self._notify_update(chat.id, {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": str(d["delta"])},
                })
        elif kind == "text_delta":
            delta = str(d.get("delta") or "")
            if delta:
                chat.streamed_text_this_step = True
                self._notify_update(chat.id, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": delta},
                })
        elif kind == "step":
            if (d.get("text") or "").strip() and not chat.streamed_text_this_step:
                self._notify_update(chat.id, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": d["text"]},
                })
        elif kind == "answer":
            if (d.get("text") or "").strip() and not chat.streamed_text_this_step:
                self._notify_update(chat.id, {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": d["text"]},
                })
        elif kind == "tool_start":
            call_id = str(d.get("id") or "unknown")
            name = str(d.get("tool") or "tool")
            args = d.get("args") or {}
            chat.current_call_id = call_id
            chat.output_lines = 0
            edit = planned_edit(chat.session.workspace, name, args) if name in EDIT_TOOLS else None
            if edit:
                chat.before[call_id] = edit[:2]
            self._notify_update(chat.id, {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": title_for(name, args),
                "kind": TOOL_KINDS.get(name, "other"),
                "status": "in_progress",
                "rawInput": args,
                **({"locations": [{"path": str(edit[0])}]} if edit else {}),
                "_meta": {"swax": {"tool": name}},
            })
        elif kind == "tool_result":
            name = str(d.get("tool") or "tool")
            result = str(d.get("result") or "")
            call_id = str(d.get("id") or chat.current_call_id or "unknown")
            failed = tool_failed(result)
            chat.current_call_id = None
            self._notify_update(chat.id, {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "status": "failed" if tool_failed(result) else "completed",
                "content": [*self._edited(chat, call_id, failed), text_content(shorten(result))],
                **({} if self.swax_client else {"rawOutput": shorten(result)}),      # the same text again
            })
        elif kind == "tool_output":
            chat.output_lines += 1
            if chat.output_lines <= MAX_OUTPUT_LINES:
                self._notify_swax(chat.id, "output", toolCallId=chat.current_call_id, line=str(d.get("line") or "")[:MAX_LINE_CHARS])
        elif kind == "tool_failed":
            chat.before.pop(str(d.get("id")), None)
            self._refused(chat, d, f"Error: {d.get('error')}")
        elif kind == "perm_denied":
            self._refused(chat, d, f"[Permission denied: {d.get('reason')}]")
        elif kind == "guardrail_blocked":
            self._refused(chat, d, f"[Guardrail blocked ({d.get('layer')}): {d.get('reason')}]")
        elif kind == "hook_blocked":
            self._refused(chat, d, f"[Blocked by a PreToolUse hook: {d.get('output')}]")
        elif kind == "error":
            exc = d.get("exc")
            detail = f"{type(exc).__name__}: {exc}"[:600]
            chat.error = "\n".join(filter(None, [explain(exc), detail])) if isinstance(exc, BaseException) else detail
        elif kind == "usage":
            self._notify_update(chat.id, {
                "sessionUpdate": "usage_update", "used": int(d.get("tokens") or 0), "size": int(d.get("budget") or 0),
            })
        elif kind == "model_wait":
            self._notify_swax(chat.id, "wait", model=str(d.get("model")), seconds=float(d.get("seconds") or 0),
                              why=str(d.get("why") or ""))
        elif kind == "model_switched":
            self._notify_swax(chat.id, "model_switched", old=str(d.get("from")), new=str(d.get("to")), why=str(d.get("why")))
        elif kind == "compacted" and not d.get("error"):
            self._notify_swax(chat.id, "compacted", before=d.get("before"), after=d.get("after"))
        elif kind == "masked":
            self._notify_swax(chat.id, "masked", count=int(d.get("count") or 0))
        elif kind == "delivered":
            self._notify_swax(chat.id, "delivered", how=str(d.get("kind")), text=str(d.get("text") or ""))
        elif kind == "skipped":
            call_id = str(d.get("id") or chat.current_call_id or "unknown")
            self._notify_update(chat.id, {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "status": "failed",
                "content": [text_content("Cancelled or skipped.")],
            })
        elif kind == "todos":
            status_map = {"pending": "pending", "in_progress": "in_progress", "done": "completed"}
            entries = [
                {
                    "content": str(t.get("content", "")),
                    "priority": "medium",
                    "status": status_map.get(str(t.get("status", "pending")), "pending"),
                }
                for t in (d.get("todos") or [])
            ]
            self._notify_update(chat.id, {"sessionUpdate": "plan", "entries": entries})
        elif kind == "subagent_tool":
            name = str(d.get("tool") or "tool")
            args = d.get("args") or {}
            self._notify_update(chat.id, {
                "sessionUpdate": "tool_call",
                "toolCallId": f"{d.get('id', 'sub')}-{next(chat.sub_seq)}",
                "title": f"subagent: {title_for(name, args)}",
                "kind": TOOL_KINDS.get(name, "other"),
                "status": "completed" if self.swax_client else "in_progress",     # its end is never reported
                "rawInput": args,
                "_meta": {"swax": {"tool": name, "subagent": str(d.get("id") or "sub")}},
            })
        elif kind == "subagent_done":
            if d.get("usage") is not None:
                chat.record_usage(d["usage"])
        elif kind == "done":
            u = d.get("usage")
            delta = chat.record_usage(u) if u is not None else {}
            self._notify_update(chat.id, {
                "sessionUpdate": "usage_update",
                "used": int(d.get("tokens") or 0),
                "size": int(d.get("budget") or chat.session.harness.ce.budget),
                **self._cost(chat, d.get("model")),
                "_meta": {"swax": {"last_call": delta, "session_usage": dict(chat.usage),
                                   "seconds": d.get("seconds"), "steps": d.get("steps"), "model": d.get("model")}},
            })

    def _cost(self, chat: ACPChat, model: Any) -> dict[str, Any]:
        """The session's estimated cost so far; left out for free models and prices we don't know."""
        turn, _ = estimate_cost(str(model or ""), input_tokens=chat.turn_usage["input_tokens"],
                                output_tokens=chat.turn_usage["output_tokens"],
                                cached_tokens=chat.turn_usage["cached_tokens"])
        chat.cost += turn
        return {"cost": {"amount": round(chat.cost, 6), "currency": "USD"}} if chat.cost else {}

    # ---------------------------------------------------- JSON-RPC methods ---

    async def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        self.swax_client = bool(((params.get("clientCapabilities") or {}).get("_meta") or {}).get("swax"))
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": False},
                "sessionCapabilities": {"systemPrompt": {}, "list": {}},
                "_meta": {"swax": {"extension": 1, "network": 1, "mask": 1}},
            },
            "agentInfo": {"name": "swax", "title": "swax", "version": package_version()},
            "authMethods": [],
        }

    async def authenticate(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def _spawn_chat(
        self,
        chat_id: str,
        *,
        cwd: Path,
        mcp_entries: list[dict[str, Any]] | None = None,
        extra_system_prompt: str = "",
    ) -> ACPChat:
        if not cwd.exists():
            raise ProtocolError(INVALID_PARAMS, f"cwd does not exist: {cwd}")
        if isinstance(self.model, str) and not _auth.has_credentials_for(self.model):
            raise ProtocolError(AUTH_REQUIRED, f"No API key for {self.model}. Run `swax --setup` in a terminal to add one.")

        hub_name = f"acp_{chat_id}"
        sb = Sandbox(mode=self.sandbox_mode, workspace_root=cwd)  # type: ignore[arg-type]
        perms = PermissionPolicy(mode=self.permission_mode, root=cwd)  # type: ignore[arg-type]

        tb = Toolbox(mcp_config=cwd / ".agent" / "mcp.json", enable_mcp=True)
        for spec in parse_acp_mcp_servers(mcp_entries):
            tb.mcp.register(spec, replace=True)

        prompt_parts = [base_prompt(cwd)]
        if self.swarm:
            prompt_parts.append(_agents.COORDINATOR_PROMPT)
        if extra_system_prompt:
            prompt_parts.append(extra_system_prompt)
        full_prompt = "\n\n".join(filter(None, prompt_parts))

        session = await self.hub.spawn(
            hub_name,
            self.model,
            root=cwd,
            toolbox=tb,
            prompt=full_prompt,
            coordinator=self.swarm,
            sandbox=sb,
            permissions=perms,
        )
        chat = ACPChat(id=chat_id, hub_name=session.name, session=session, permissions=perms, sandbox=sb)
        perms.prompter = ACPPermissionPrompter(self.conn, chat)
        self.chats[chat.id] = chat
        self._by_hub_name[session.name] = chat
        return chat

    async def session_new(self, params: dict[str, Any]) -> dict[str, Any]:
        cwd = Path(params.get("cwd") or ".").resolve()
        extra_prompt = ""
        sys_cfg = params.get("systemPrompt")
        if sys_cfg:
            if sys_cfg.get("mode") != "append":
                raise ProtocolError(INVALID_PARAMS, f"system prompt mode {sys_cfg.get('mode')!r} is not supported")
            extra_prompt = prompt_text(sys_cfg.get("content") or [])

        chat_id = new_session_id()
        while chat_id in self.chats:
            chat_id = new_session_id()

        await self._spawn_chat(
            chat_id,
            cwd=cwd,
            mcp_entries=params.get("mcpServers"),
            extra_system_prompt=extra_prompt,
        )
        return {"sessionId": chat_id, **self._choices(self.chats[chat_id])}

    def _choices(self, chat: ACPChat) -> dict[str, Any]:
        """The current permission mode and model, and what they can be changed to."""
        h = chat.session.harness
        current = self.model if isinstance(self.model, str) else h.model_name
        listed = {current: h.model_name}
        for spec in _catalog.recent_models():
            if not any(_catalog.same_model(spec, seen) for seen in listed):
                listed[spec] = spec
        return {
            "modes": {"currentModeId": chat.permissions.mode, "availableModes": MODES},
            "models": {"currentModelId": current,
                       "availableModels": [{"modelId": spec, "name": name} for spec, name in listed.items()]},
        }

    def _chat(self, params: dict[str, Any]) -> ACPChat:
        chat = self.chats.get(str(params.get("sessionId") or ""))
        if chat is None:
            raise ProtocolError(INVALID_PARAMS, f"unknown session {params.get('sessionId')!r}")
        return chat

    async def session_list(self, params: dict[str, Any]) -> dict[str, Any]:
        cwd = params.get("cwd")
        found = await asyncio.to_thread(self.store.list, cwd, all_projects=not cwd, limit=100)
        return {"sessions": [{"sessionId": r.session_id, "cwd": r.root, "title": r.title, "updatedAt": r.updated_at,
                              "_meta": {"swax": {"turns": r.turns, "model": r.model}}} for r in found]}

    async def delete_session(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = str(params["sessionId"])
        chat = self.chats.get(sid)
        if chat is not None and chat.session.busy:
            raise ProtocolError(INTERNAL_ERROR, "that session is still working; stop it first")
        for rec in self.store.list(all_projects=True, limit=100_000):
            if rec.session_id == sid:           # the exact one only: find() also matches titles
                Path(rec.path).unlink(missing_ok=True)
        return {}

    async def set_mode(self, params: dict[str, Any]) -> dict[str, Any]:
        chat = self._chat(params)
        chat.permissions.set_mode(str(params["modeId"]))
        self._notify_update(chat.id, {"sessionUpdate": "current_mode_update", "currentModeId": chat.permissions.mode})
        return {}

    async def set_model(self, params: dict[str, Any]) -> dict[str, Any]:
        """Like /model in the terminal: also the default for new sessions."""
        chat, spec = self._chat(params), str(params["modelId"]).strip()
        if not _auth.has_credentials_for(spec):
            raise ProtocolError(AUTH_REQUIRED, f"No API key for {spec}. Run `swax --setup` in a terminal to add one.")
        name = await asyncio.wrap_future(self.hub.send(chat.hub_name, "model", spec))
        self.model = spec
        _auth.save_default_model(spec)
        _catalog.add_recent(spec)
        return {"_meta": {"swax": {"name": name}}}

    async def models(self, params: dict[str, Any]) -> dict[str, Any]:
        """Everything /models shows in the terminal."""
        entries, status = await asyncio.to_thread(_catalog.all_models)
        names = {p.id: p.name for p in _auth.PROVIDERS}
        ready = {pid: bool(_auth.key_source(pid)) for pid in names}
        return {
            "status": status,
            "recent": _catalog.recent_models(),
            "models": [{"id": e.spec, "name": e.label, "provider": names.get(e.provider, e.provider),
                        "free": e.tier == "free", "note": e.note, "ready": ready.get(e.provider, False)}
                       for e in entries],
        }

    async def steer(self, params: dict[str, Any]) -> dict[str, Any]:
        """Say something to a working agent: it reads it before its next step."""
        chat = self._chat(params)
        if not chat.session.busy:
            raise ProtocolError(INTERNAL_ERROR, "nothing is running")
        await asyncio.wrap_future(self.hub.send(chat.hub_name, "steer", str(params.get("text") or "")))
        return {}

    async def mask(self, params: dict[str, Any]) -> dict[str, Any]:
        """Data masking on or off for every chat, from its next request to the model."""
        words = params.get("words") or []
        if not isinstance(params.get("on"), bool) or not isinstance(words, list):
            raise ProtocolError(INVALID_PARAMS, "expected {on: true or false, words: [...]}")
        try:
            now = _masking.configure(params["on"], [str(w) for w in words])
        except ImportError:
            raise ProtocolError(INTERNAL_ERROR, "the dbcloak package is missing. Install swax again, or run "
                                                "`pip install dbcloak` in its Python environment") from None
        return {"on": now.on, "words": len(now.words)}

    async def network(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.net is None:
            from swarm.cli.acp_net import NetDesk
            self.net = NetDesk(self.hub, lambda data: self.conn.notify("_swax/net", data))
        try:
            return await self.net.handle(params)
        except (OSError, LookupError, ValueError, asyncio.TimeoutError) as exc:
            raise ProtocolError(INTERNAL_ERROR, str(exc.args[0]) if exc.args else "No answer in time.") from None

    async def compact(self, params: dict[str, Any]) -> dict[str, Any]:
        chat = self._chat(params)
        h = chat.session.harness
        await asyncio.wrap_future(self.hub.send(chat.hub_name, "compact", str(params.get("text") or "")))
        report = h.ce.last_report or {}
        return {"used": h.ce.tokens(h.history), "size": h.ce.budget, "note": str(report.get("error") or "")}

    async def session_load(self, params: dict[str, Any]) -> dict[str, Any]:
        """Reopen a saved ~/.swax session and replay its history as ACP session/update notifications."""
        session_id = str(params["sessionId"])
        cwd = Path(params.get("cwd") or ".").resolve()
        try:
            rec, messages, todos = self.store.load(session_id, root=cwd, search_all=True)
        except FileNotFoundError as exc:
            raise ProtocolError(INVALID_PARAMS, str(exc)) from exc

        if rec.session_id in self.chats:
            chat = self.chats[rec.session_id]
            if chat.session.busy:
                raise ProtocolError(INTERNAL_ERROR, "that session is still working")
        else:
            chat = await self._spawn_chat(
                rec.session_id,
                cwd=cwd,
                mcp_entries=params.get("mcpServers"),
            )

        chat.session.harness.history = list(messages)
        chat.session.harness.ce.todos.items = list(todos)

        # Replay history to the client in chronological order
        calls: dict[str, tuple[str, dict[str, Any]]] = {}
        for msg in messages:
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, UserPromptPart):
                        text = part.content if isinstance(part.content, str) else str(part.content)
                        self._notify_update(chat.id, {
                            "sessionUpdate": "user_message_chunk",
                            "content": {"type": "text", "text": text},
                        })
                    elif isinstance(part, ToolReturnPart):
                        name, args = calls.get(part.tool_call_id, (part.tool_name, {}))
                        result = str(part.content)
                        self._notify_update(chat.id, {
                            "sessionUpdate": "tool_call",
                            "toolCallId": part.tool_call_id or "unknown",
                            "title": title_for(name, args),
                            "kind": TOOL_KINDS.get(name, "other"),
                            "status": "failed" if tool_failed(result) else "completed",
                            "rawInput": args,
                            "content": [*([] if tool_failed(result) else replayed_diffs(cwd, name, args)),
                                        text_content(shorten(result))],
                            "_meta": {"swax": {"tool": name}},
                        })
            elif isinstance(msg, ModelResponse):
                for part in msg.parts:
                    if isinstance(part, ThinkingPart) and part.content.strip():
                        self._notify_update(chat.id, {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": part.content},
                        })
                    elif isinstance(part, TextPart) and part.content.strip():
                        self._notify_update(chat.id, {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": part.content},
                        })
                    elif isinstance(part, ToolCallPart):
                        calls[part.tool_call_id] = (part.tool_name, part.args_as_dict())

        if todos:
            status_map = {"pending": "pending", "in_progress": "in_progress", "done": "completed"}
            self._notify_update(chat.id, {
                "sessionUpdate": "plan",
                "entries": [
                    {"content": t.content, "priority": "medium", "status": status_map.get(t.status, "pending")}
                    for t in todos
                ],
            })
        h = chat.session.harness
        self._notify_update(chat.id, {
            "sessionUpdate": "usage_update", "used": h.ce.tokens(h.history), "size": h.ce.budget,
        })
        return self._choices(chat)

    async def session_cancel(self, params: dict[str, Any]) -> None:
        chat = self.chats.get(str(params.get("sessionId") or ""))
        if chat is None:
            return
        chat.cancelled = True
        chat.session.harness.stop()

    async def _run_prompt(self, request_id: Any, params: dict[str, Any]) -> None:
        try:
            sid = str(params.get("sessionId") or "")
            chat = self.chats.get(sid)
            if chat is None:
                raise ProtocolError(INVALID_PARAMS, f"unknown session {sid!r}")
            if chat.session.busy:
                raise ProtocolError(INTERNAL_ERROR, "a turn is already running; cancel it first")

            text = prompt_text(params.get("prompt") or [])
            chat.cancelled = False
            chat.turn_usage = Counter()
            chat.current_call_id = None
            chat.error = ""
            chat.before.clear()

            await self.hub.ask(chat.hub_name, text, sender="acp")

            h = chat.session.harness
            if chat.cancelled or h.last_cancelled:
                stop_reason = "cancelled"
            elif h.last_hit_limit:
                stop_reason = "max_turn_requests"
            else:
                stop_reason = "end_turn"

            if h.history:
                try:
                    self.store.save(h, session_id=chat.id)
                except Exception:
                    pass
            if chat.error and stop_reason == "end_turn":
                raise ProtocolError(INTERNAL_ERROR, chat.error)

            self.conn.reply(request_id, {
                "stopReason": stop_reason,
                "usage": {
                    "inputTokens": chat.turn_usage["input_tokens"],
                    "outputTokens": chat.turn_usage["output_tokens"],
                    "totalTokens": chat.turn_usage["input_tokens"] + chat.turn_usage["output_tokens"],
                    "thoughtTokens": chat.turn_usage["reasoning_tokens"],
                    "cachedReadTokens": chat.turn_usage["cached_tokens"],
                },
                "_meta": {"swax": {"model": h.model_name, "session_usage": dict(chat.usage)}},
            })
        except ProtocolError as err:
            self.conn.fail(request_id, err.code, str(err))
        except Exception as exc:
            self.conn.fail(request_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------ dispatch & loop ---

    async def handle_message(self, message: dict[str, Any]) -> None:
        # Response to one of our agent->client requests (e.g. session/request_permission)
        if "method" not in message:
            self.conn.resolve_response(message)
            return

        method = message["method"]
        params = message.get("params") or {}
        request_id = message.get("id")
        if not isinstance(params, dict):
            if request_id is not None:
                self.conn.fail(request_id, INVALID_PARAMS, "params must be an object")
            return

        if method == "session/prompt":
            task = asyncio.create_task(self._run_prompt(request_id, params), name=f"acp-prompt-{request_id}")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return

        if method == "session/cancel":
            await self.session_cancel(params)
            if request_id is not None:
                self.conn.reply(request_id, {})
            return

        handlers = {
            "initialize": self.initialize,
            "authenticate": self.authenticate,
            "session/new": self.session_new,
            "session/load": self.session_load,
            "session/list": self.session_list,
            "session/set_mode": self.set_mode,
            "session/set_model": self.set_model,
            "_swax/models": self.models,
            "_swax/steer": self.steer,
            "_swax/compact": self.compact,
            "_swax/delete_session": self.delete_session,
            "_swax/net": self.network,
            "_swax/mask": self.mask,
        }
        handler = handlers.get(method)

        if request_id is None:
            return  # unknown notification: ignore per JSON-RPC 2.0
        if handler is None:
            self.conn.fail(request_id, METHOD_NOT_FOUND, f"method not found: {method}")
            return
        if method == "_swax/net":               # may wait for another PC: the chats must go on meanwhile
            task = asyncio.create_task(self._answer(handler, request_id, params), name=f"acp-net-{request_id}")
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return
        await self._answer(handler, request_id, params)

    async def _answer(self, handler, request_id: Any, params: dict[str, Any]) -> None:
        try:
            result = await handler(params)
            self.conn.reply(request_id, result)
        except ProtocolError as err:
            self.conn.fail(request_id, err.code, str(err))
        except (KeyError, TypeError, ValueError) as bad:
            self.conn.fail(request_id, INVALID_PARAMS, f"bad params: {bad}")
        except Exception as exc:
            self.conn.fail(request_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    def _read_lines(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        """Read stdin in a daemon thread (Windows Proactor loop cannot await pipe FDs directly)."""
        try:
            for line in self.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, line)
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        threading.Thread(target=self._read_lines, args=(loop, queue), daemon=True, name="acp-stdin").start()
        try:
            while (raw := await queue.get()) is not None:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError("JSON-RPC message must be an object")
                except (json.JSONDecodeError, ValueError) as broken:
                    self.conn.send({"id": None, "error": {"code": PARSE_ERROR, "message": str(broken)}})
                    continue
                await self.handle_message(msg)
        finally:
            for chat in self.chats.values():
                chat.cancelled = True
                chat.session.harness.stop()
            self.conn.hang_up()
            if self.net is not None:
                await self.net.close()
            if self._bg_tasks:
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            await self.hub.close()
        return 0


def main(
    model: Any = "super-vl",
    *,
    swarm: bool = False,
    sandbox_mode: str = "auto",
    permission_mode: str = "default",
) -> int:
    """Entrypoint for `swax --acp`: isolates private wire FDs so stray prints never corrupt JSON-RPC."""
    wire_in = os.fdopen(os.dup(0), "r", encoding="utf-8", errors="replace")
    wire_out = os.fdopen(os.dup(1), "w", encoding="utf-8", errors="replace")
    devnull = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull, 0)
        os.dup2(2, 1)
    finally:
        os.close(devnull)
    sys.stdout = sys.stderr

    try:
        server = ACPServer(
            wire_in, wire_out,
            model=model, swarm=swarm,
            sandbox_mode=sandbox_mode, permission_mode=permission_mode,
        )
        return asyncio.run(server.run())
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"swax --acp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            wire_out.flush()
        except Exception:
            pass
