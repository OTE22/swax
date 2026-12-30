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
                    _swax/ask                   a question of the model, for clients that say _meta.swaxAsk
                    _swax/problems              what the editor finds wrong in a file just edited, for clients that say _meta.swaxProblems
                    _swax/tidy                  the text of such a file, laid out by the formatter of the editor (_meta.swaxTidy)

  swax's own (ACP leaves names starting with "_" to agents; the swax VS Code extension uses them):
                    _swax/models, _swax/model, _swax/provider, _swax/steer, _swax/compact, _swax/delete_session, _swax/mask, _swax/mask_view, _swax/cache, _swax/context, _swax/effort, _swax/sandbox, _swax/computer,
                    _swax/net (see acp_net.py), _swax/find (search by meaning), _swax/voice (speech to text)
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
import re
import sys
import threading
import time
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
from swarm import effort as _effort
from swarm import prompt_cache as _prompt_cache
from swarm.costs import estimate_cost, pricing_for
from swarm.harness import base_prompt
from swarm.updater import repair_hint as _repair_hint
from swarm.hub import Hub, Session
from swarm.security import masking as _masking
from swarm.security.permissions import PermissionDecision, PermissionPolicy, PermissionRequest
from swarm.security.sandbox import Sandbox
from swarm.sessions import SessionStore, for_people, new_session_id, user_text
from swarm.resilience import explain
from swarm.pace import tool_failed
from swarm.tools import agents as _agents
from swarm.tools import ask as _ask
from swarm.tools import computer as _computer
from swarm.tools.local import planned_edit
from swarm.tools.lsp import Problem
from swarm.tools.mcp_client import MCPServerSpec
from swarm.tools.toolbox import Toolbox
from swarm.updater import package_version
from swarm import workspace as _workspace
from swarm.within import within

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
    {"id": "yolo", "name": "Full access", "description": "Asks nothing, except before it sends, deletes or pays in an app, or deletes the git history. Use it only in a folder you can afford to lose"},
]
EDIT_TOOLS = ("write_file", "str_replace", "multi_edit", "delete_path")
SAVE_EVERY = 20                 # seconds: a running turn is saved no more often than this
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
    "run_tests": "execute",
    "bash_background": "execute",
    "bash_input": "execute",
    "bash_kill": "execute",
    "bash_status": "read",
    "bash_list": "read",
    "env_check": "read",
    "list_dir": "search",
    "repo_map": "search",
    "file_info": "read",
    "read_file": "read",
    "read_skill": "read",
    "search_skills": "search",
    "grep": "search",
    "glob": "search",
    "search_meaning": "search",
    "git_status": "read",
    "git_diff": "read",
    "git_log": "read",
    "write_file": "edit",
    "str_replace": "edit",
    "multi_edit": "edit",
    "move_path": "move",
    "delete_path": "delete",
    "http_request": "fetch",
    "open_page": "fetch",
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
    **dict.fromkeys(_computer.TOOLS, "other"),
    _ask.TOOL: "other",
    _computer.TURN_ON: "other",
}

USAGE_KEYS = ("input_tokens", "output_tokens", "reasoning_tokens", "cached_tokens", "cache_write_tokens", "cache_write_1h_tokens", "llm_calls")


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


def title_for(name: str, args: dict[str, Any], call_id: str = "") -> str:
    if name == _ask.TOOL:
        return str(args.get("question") or "A question")[:160]
    if name == _computer.TURN_ON:
        return "Ask to turn Computer on"
    if name in _computer.TOOLS:                 # a ref such as e12 says nothing to a person
        verb = {"look": "Look at", "type": "Type into", "wait": "Wait for"}.get(name[9:], name[9:].capitalize())
        return _computer.shown(call_id) or f"{verb} {args.get('window') or args.get('target') or args.get('name') or 'the open windows'}"
    if name == "bash":
        return str(args.get("command") or "bash")[:120]
    if name == "powershell":
        return f"powershell: {str(args.get('script') or '')[:100]}"
    if name == "run_tests":
        bits = [str(args.get("target") or "").strip()]
        if args.get("failed_only"):
            bits.append("--lf")
        if args.get("fail_fast"):
            bits.append("-x")
        return f"run_tests {' '.join(b for b in bits if b)}".strip()
    if name == "repo_map":
        return f"repo_map {args.get('path', '.')}".strip()
    if name == "open_page":
        return f"open_page {args.get('url', '')}".strip()
    if name in ("read_file", "write_file"):
        return f"{name} {args.get('file_path', '')}".strip()
    if name in ("str_replace", "multi_edit", "delete_path", "file_info", "list_dir"):
        return f"{name} {args.get('path', '')}".strip()
    if name == "move_path":
        return f"move {args.get('src', '')} -> {args.get('dst', '')}"
    if name == "grep":
        return f"grep /{args.get('pattern', '')}/"
    if name == "search_meaning":
        return f"search_meaning {args.get('query') or args.get('file', '')}"
    if name == "glob":
        return f"glob {args.get('pattern', '')}"
    if name == "task":
        return f"subagent [{args.get('agent') or args.get('mode', 'explore')}]: {str(args.get('description', ''))[:80]}"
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
            msg = await within(fut, timeout=timeout)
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
        self.far: dict[str, tuple[PermissionRequest, asyncio.Future]] = {}     # open cards that a channel or the web page may answer too

    def list_pending(self) -> list[dict[str, Any]]:
        return [{"req_id": rid, "tool": req.tool, "target": req.assessment.target, "category": req.assessment.category,
                 "reason": req.reason, "suggested_rule": req.assessment.suggested_rule} for rid, (req, _) in self.far.items()]

    def decide(self, req_id: str, action: str, *, rule: str = "", reason: str = "") -> bool:
        """An answer from somewhere else than the card."""
        req, fut = self.far.get(req_id, (None, None))
        if fut is None or fut.done():
            return False
        fut.set_result({"allow_once": "allow_once", "allow_session": "allow_once" if req.assessment.once else "allow_always",
                        "allow_always": "allow_once" if req.assessment.once else "allow_always",
                        "deny_session": "reject_always"}.get(action, "reject_once"))
        return True

    def _helper(self) -> str:
        """The helper that asks (/spawn, /bg, /swarm, /team), or "": it goes on working when the turn of the chat ends or is stopped."""
        name = _workspace.current().name
        return name if name != self.chat.hub_name and name in self.chat.session.hub.sessions else ""

    async def ask_permission(self, req: PermissionRequest) -> PermissionDecision:
        helper = self._helper()
        if self.chat.cancelled and not helper:
            return PermissionDecision(action="deny", reason="cancelled")
        call_id = req.call_id or req.req_id
        a = req.assessment
        title = a.question or (f"{req.tool}: {a.target}" if a.target else req.tool)
        edit = planned_edit(self.chat.session.workspace, req.tool, req.args)
        try:
            answer = await self._first_answer(req, {
                "sessionId": self.chat.id,
                "toolCall": {
                    "toolCallId": call_id,
                    "title": title[:160],
                    "kind": TOOL_KINDS.get(req.tool, "other"),
                    "status": "pending",
                    "rawInput": req.args,
                    **({"content": diff_content(*edit)} if edit else {}),
                },
                "options": [o for o in PERMISSION_OPTIONS if not a.once or o["optionId"] in ("allow_once", "reject_once")],
                "_meta": {"swax": {"tool": req.tool, "helper": helper, "reason": req.reason, "rule": req.assessment.suggested_rule,
                                   "danger": req.assessment.dangerous_reason,
                                   "outside": req.assessment.outside_workspace,
                                   "question": a.question, "note": a.note, "step": a.step.text if a.step else ""}},
            })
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

    async def _first_answer(self, req: PermissionRequest, card: dict[str, Any]) -> Any:
        """The answer of the card in the editor, or that of a paired person on a channel or of the /web page, whichever is first."""
        a, hub = req.assessment, self.chat.session.hub
        far: asyncio.Future = asyncio.get_running_loop().create_future()
        self.far[req.req_id] = (req, far)
        here = asyncio.ensure_future(self.conn.request("session/request_permission", card, timeout=PERMISSION_TIMEOUT))
        hub.events.publish("permissions", "perm_request", {
            "req_id": req.req_id, "session": self.chat.hub_name, "tool": req.tool, "target": a.target, "reason": req.reason})
        try:
            await asyncio.wait({here, far}, return_when=asyncio.FIRST_COMPLETED)
            if here.done():
                return here.result()
            return {"outcome": {"outcome": "selected", "optionId": far.result()}}
        finally:
            if not here.done() and self.chat.desk is not None:      # our own editor takes the card away, also when who asked is gone
                self.conn.notify("_swax/event", {"sessionId": self.chat.id, "kind": "answered", "toolCallId": card["toolCall"]["toolCallId"]})
            self.far.pop(req.req_id, None)
            here.cancel()


class ACPQuestions:
    """ask_user: a card in our own extension; in other editors the buttons they have for permissions."""

    def __init__(self, server: "ACPServer", chat_id: str):
        self.server, self.chat_id = server, chat_id

    async def __call__(self, q: _ask.Question) -> str | None:
        server, chat = self.server, self.server.chats.get(self.chat_id)
        if chat is None or chat.cancelled:
            return None
        call = {"sessionId": self.chat_id, "toolCallId": q.call_id, "question": q.text, "options": list(q.options), **({"note": q.note} if q.note else {})}
        try:
            if server.swax_client:
                answer = (await server.conn.request("_swax/ask", call, timeout=PERMISSION_TIMEOUT) or {}).get("answer")
                return str(answer) if answer else None
            if not q.options:
                raise _ask.NotPossible
            answer = await server.conn.request("session/request_permission", {
                "sessionId": self.chat_id,
                "toolCall": {"toolCallId": q.call_id, "title": q.text, "kind": "other", "status": "pending"},
                "options": [*({"optionId": f"answer-{n}", "name": o, "kind": "allow_once"} for n, o in enumerate(q.options)),
                            {"optionId": "skip", "name": "Skip", "kind": "reject_once"}],
            }, timeout=PERMISSION_TIMEOUT)
        except ProtocolError:
            return None
        chosen = str(((answer or {}).get("outcome") or {}).get("optionId") or "")
        return next((o for n, o in enumerate(q.options) if chosen == f"answer-{n}"), None)


class EditorCare:
    """What the editor does for a file swax has just written: it lays it out, and its language servers say what is wrong. See context/edits.py."""

    def __init__(self, conn: Any, chat_id: str, tidies: bool):
        self.conn, self.chat_id, self.tidies = conn, chat_id, tidies

    async def problems(self, file: Path) -> tuple[list[Problem], int] | None:
        try:
            said = await self.conn.request("_swax/problems", {"sessionId": self.chat_id, "path": str(file), "since": int(file.stat().st_mtime * 1000)}, timeout=15) or {}
            found = [Problem(int(p["line"]), str(p["text"])[:240], p["kind"] == "error", str(p.get("from") or ""), str(p.get("code") or "")) for p in said.get("problems") or []]
            return (found, int(said.get("more") or 0)) if found or said.get("heard") else None
        except (ProtocolError, OSError, AttributeError, KeyError, TypeError, ValueError):
            return None

    async def form(self, file: Path, text: str, lines: list[tuple[int, int]] | None, options: dict[str, Any]) -> str | None:
        if not self.tidies:
            return None
        try:
            said = await self.conn.request("_swax/tidy", {"sessionId": self.chat_id, "path": str(file), "text": text, "lines": lines, "options": options}, timeout=12) or {}
            return said["text"] if isinstance(said.get("text"), str) else None
        except (ProtocolError, AttributeError):
            return None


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
    desk: Any = None                        # runs the /commands (cli/acp_commands.py); our own extension only
    starting: bool = False                  # a turn is about to begin
    pending_model: list[asyncio.Task] = field(default_factory=list)   # in-flight session/set_model tasks
    saved_at: float = 0.0
    outside: bool = False                   # this turn was not started by the editor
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
            "cache_write_tokens": int(getattr(u, "cache_write_tokens", 0) or 0),
            "cache_write_1h_tokens": int(getattr(u, "cache_write_1h_tokens", 0) or 0),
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
        self.asks = False                       # and _swax/ask
        self.computer_follows = False           # its Computer button shows it when the chat has turned Computer on
        self.checks = self.tidies = False       # and _swax/problems, _swax/tidy

        _paths.ensure_home_dirs()
        self.conn = ACPConnection(stdout)
        self.hub = Hub()
        self.store = SessionStore()
        self.chats: dict[str, ACPChat] = {}
        self._by_hub_name: dict[str, ACPChat] = {}
        self._helpers: dict[str, ACPChat] = {}  # helper -> the chat it works for
        self._bg_tasks: set[asyncio.Task] = set()
        self.hub.events.subscribe(self._on_hub_event)
        self.hub.channels.bind_permission_decider(
            lambda req_id, action: any(c.permissions.prompter.decide(req_id, action) for c in list(self.chats.values())))
        self.net: NetDesk | None = None         # the Swax Network, once the editor asks for it
        self.cockpit: Any = None                # /web
        self.borrower: Any = None               # the chat that asked a friend for tokens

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
            "title": title_for(name, args, str(d.get("id") or "")),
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
            self._on_other_event(event)
            return
        kind, d = event.kind, event.data
        if kind in ("done", "spent", "subagent_done") and chat.desk is not None and d.get("usage") is not None:
            chat.desk.count(d["usage"], str(d.get("model") or ""))

        if kind == "thinking":
            chat.streamed_text_this_step = False
            if time.monotonic() - chat.saved_at > SAVE_EVERY:      # a long job must survive a crash of the editor
                self._save(chat, now=True)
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
            if name in _computer.TOOLS:
                loop = asyncio.get_running_loop()
                _computer.watch.begin(chat.id, lambda: loop.call_soon_threadsafe(self._escaped, chat))
            edit = planned_edit(chat.session.workspace, name, args) if name in EDIT_TOOLS else None
            if edit:
                chat.before[call_id] = edit[:2]
            self._notify_update(chat.id, {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": title_for(name, args, call_id),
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
        elif kind == "compacting":
            self._notify_swax(chat.id, "compacting", on=bool(d.get("on")), part=int(d.get("part") or 0), parts=int(d.get("parts") or 0))
        elif kind == "compacted" and not d.get("error"):
            self._notify_swax(chat.id, "compacted", before=d.get("before"), after=d.get("after"))
        elif kind in ("prompt_saved", "went_on"):
            self._notify_swax(chat.id, "note", text=str(d.get("text") or ""))
        elif kind == "outside_changes":
            self._notify_swax(chat.id, "outside_changes", text=str(d.get("text") or "")[:2000])
        elif kind == "pruned":
            self._notify_swax(chat.id, "pruned", count=int(d.get("count") or 0), before=int(d.get("before") or 0), after=int(d.get("after") or 0))
        elif kind == "cache":
            self._notify_swax(chat.id, "cache", **d)
        elif kind == "masked":
            self._notify_swax(chat.id, "masked", count=int(d.get("count") or 0), new=d.get("new") or {})
        elif kind == "delivered":
            if d.get("kind") == "followup":
                chat.streamed_text_this_step = False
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
        elif kind in ("done", "spent"):
            u = d.get("usage")
            delta = chat.record_usage(u) if u is not None else {}
            self._notify_update(chat.id, {
                "sessionUpdate": "usage_update",
                "used": int(d.get("tokens") or 0),
                "size": int(d.get("budget") or chat.session.harness.ce.budget),
                **self._cost(chat, d.get("model"), delta),
                "_meta": {"swax": {"last_call": delta, "session_usage": dict(chat.usage),
                                   "price_unknown": pricing_for(str(d.get("model") or "")) is None,
                                   "seconds": d.get("seconds"), "steps": d.get("steps"), "model": d.get("model")}},
            })

        if kind == "turn_start" and d.get("sender") != "acp":           # /web started it, or another agent
            chat.outside = True
            self._notify_swax(chat.id, "turn", text=for_people(str(d.get("prompt") or "")))
        elif kind == "idle" and chat.outside:
            chat.outside = False
            self._save(chat)
            self._notify_swax(chat.id, "turn_end", error=chat.error, cancelled=bool(chat.session.harness.last_cancelled))
            chat.error = ""

    def _on_other_event(self, event) -> None:
        """Helpers show in the chat they belong to; answers about a loan, in the chat that asked for it."""
        if event.session == "network":
            if self.borrower is not None and event.kind in ("net_loan_answer", "net_loan_over") and event.data.get("side") != "lent":
                self.borrower.on_loan(event)
            return
        if event.session == "channels":
            d = event.data
            said = {"channel_pairing": "{sender_id} wants to write to this chat over the channel {channel}. To allow it, type: /channels pair {channel} {code}",
                    "channel_message": "Message of {sender_id} over the channel {channel}.",
                    "channel_perm_verdict": "The open question was answered over the channel {channel}: {action}."}.get(event.kind)
            ch = self.hub.channels.channels.get(str(d.get("channel") or ""))
            chat = self._by_hub_name.get(ch.main) if ch is not None else None
            if said and chat is not None and (event.kind != "channel_perm_verdict" or d.get("applied")):
                self._notify_swax(chat.id, "note", text=said.format(**{**d, "action": str(d.get("action") or "").replace("_", " ")}))
            return
        if event.session in ("team", "board"):
            chat, d = self._by_hub_name.get(self.hub.team.lead) if self.hub.team.active else None, event.data
            said = {"plan_submitted": "{author} has a plan ({plan_id}). Read it with /team mail. Then type /team approve {plan_id}, or /team reject {plan_id} and what to change.",
                    "shutdown_accepted": "{target} has ended its work. {response_reason}", "shutdown_rejected": "{target} wants to go on: {response_reason}",
                    "task_done": "Task {task_id} is done by {owner}: {title}", "task_blocked": "Task {task_id} is blocked ({owner}): {title}"}.get(str(d.get("action")))
            if said and chat is not None:
                self._notify_swax(chat.id, "note", text=said.format(**d).strip())
            return
        session, name = self.hub.sessions.get(event.session), event.session
        if event.kind == "spawned" and event.data.get("parent") and not event.data.get("sandboxed"):
            owner = self._helpers.get(event.data["parent"]) or self._by_hub_name.get(event.data["parent"])
            if owner is not None:
                self._helpers[name] = owner
        owner = self._helpers.get(name)
        if owner is None or owner.desk is None or not self.swax_client:
            return
        if event.kind in ("spawned", "turn_start", "tool_start", "todos", "answer", "stopped", "step_limit", "error", "rejected",
                          "model_wait", "model_switched", "idle", "closed"):
            owner.desk.on_helper(event)
        elif event.kind in ("done", "spent") and event.data.get("usage") is not None:
            owner.desk.count(event.data["usage"], str(event.data.get("model") or ""))
        if event.kind == "closed" and session is None:
            self._helpers.pop(name, None)

    def _save(self, chat: ACPChat, now: bool = False) -> None:
        """`now`: in the middle of a turn, with what there is."""
        h = chat.session.harness
        messages = h.so_far() if now else h.history
        chat.saved_at = time.monotonic()
        if messages:
            try:
                self.store.save(h, session_id=chat.id, messages=messages)
            except Exception:
                pass

    def _cost(self, chat: ACPChat, model: Any, delta: dict[str, int] | None = None) -> dict[str, Any]:
        """The session's estimated cost so far; left out for free models and prices we don't know."""
        src = delta if delta is not None else chat.turn_usage
        turn, _ = estimate_cost(str(model or ""), input_tokens=src.get("input_tokens", 0),
                                output_tokens=src.get("output_tokens", 0),
                                cached_tokens=src.get("cached_tokens", 0),
                                cache_write_tokens=src.get("cache_write_tokens", 0),
                                cache_write_1h_tokens=src.get("cache_write_1h_tokens", 0))
        chat.cost += turn
        return {"cost": {"amount": round(chat.cost, 6), "currency": "USD"}} if chat.cost else {}

    # ---------------------------------------------------- JSON-RPC methods ---

    async def initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        client = (params.get("clientCapabilities") or {}).get("_meta") or {}
        self.swax_client, self.asks = bool(client.get("swax")), bool(client.get("swaxAsk"))
        self.computer_follows = bool(client.get("swaxComputer"))
        self.checks, self.tidies = bool(client.get("swaxProblems")), bool(client.get("swaxTidy"))
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": True, "sse": False},
                "sessionCapabilities": {"systemPrompt": {}, "list": {}},
                "_meta": {"swax": {"extension": 1, "network": 1, "mask": 1, "maskView": 1, "documents": 1, "cache": 1, "context": 1, "effort": 1, "sandbox": 1, "voice": 1, "commands": 1, "computer": int(_computer.supported()), "find": 1}},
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
        from swarm import paths as _paths
        from swarm.security import trust
        if self.swax_client:                        # VS Code starts the extension only in folders that the user trusts
            trust.trust(cwd, once=True)
            _paths.load_env()
        elif not trust.trusted(cwd):
            print(f"swax: this folder brings settings of its own ({'; '.join(trust.wants(cwd)[:3])}). They are not used. "
                  "Start `swax` there once to allow them.", file=sys.stderr)
        if isinstance(self.model, str) and not _auth.has_credentials_for(self.model):
            raise ProtocolError(AUTH_REQUIRED, f"No API key for {self.model}. {_repair_hint() or 'Run `swax --setup` in a terminal to add one.'}")

        hub_name = f"acp_{chat_id}"
        sb = Sandbox(mode=self.sandbox_mode, workspace_root=cwd)  # type: ignore[arg-type]
        perms = PermissionPolicy(mode=self.permission_mode, root=cwd)  # type: ignore[arg-type]
        tb = Toolbox(mcp_config=cwd / ".agent" / "mcp.json", enable_mcp=True)
        for spec in parse_acp_mcp_servers(mcp_entries):
            tb.mcp.register(spec, replace=True)
        elsewhere = None
        if _computer.supported():               # there, but not shown to the model while the Computer button is off
            tb.add_toolset("computer", _computer.toolset(perms.may_use), list(_computer.TOOLS))
            if self.asks and self.computer_follows:
                told = lambda: self.conn.notify("_swax/computer", {"on": True, "sessionId": chat_id})      # noqa: E731
                tb.add_toolset("computer-off", _computer.switch(ACPQuestions(self, chat_id), told), [_computer.TURN_ON])
                elsewhere = _computer.search_in_browser(ACPQuestions(self, chat_id), told, perms)
        if self.asks or not self.swax_client:   # an older extension has no card for it
            tb.add_toolset("ask", _ask.toolset(ACPQuestions(self, chat_id)), [_ask.TOOL])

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
        session.harness.ce.search_elsewhere = elsewhere
        if self.checks and session.harness.ce.edits is not None:
            session.harness.ce.edits.editor = EditorCare(self.conn, chat_id, self.tidies)
        if self.swax_client:
            from swarm.cli.acp_commands import Desk
            chat.desk = Desk(self, chat)
            try:                                    # so that swax in a terminal finds this window: /peers, @name
                bridge = await self.hub.enable_cross_session(session_name=session.name, root=cwd)
                if bridge.session_name not in self.hub.sessions:        # the chat it stood for was closed
                    bridge.session_name = session.name
            except OSError:
                pass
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
        lent = getattr(h.model, "loan", None) is not None               # /borrow: a friend's model, for this chat only
        current = self.model if isinstance(self.model, str) and not lent else h.model_name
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
        include_archived = bool(params.get("includeArchived"))
        tag = str(params.get("tag") or "")
        found = await asyncio.to_thread(
            self.store.list, cwd, all_projects=not cwd, limit=100, include_archived=include_archived, tag=tag
        )
        return {"sessions": [{"sessionId": r.session_id, "cwd": r.root, "title": r.title, "updatedAt": r.updated_at,
                              "_meta": {"swax": {
                                  "turns": r.turns, "model": r.model,
                                  "pinned": r.pinned, "archived": r.archived, "tags": list(r.tags),
                                  "forked_from": r.forked_from, "fork_turn": r.fork_turn,
                              }}} for r in found]}

    async def delete_session(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = str(params["sessionId"])
        chat = self.chats.get(sid)
        if chat is not None and (chat.session.busy or chat.starting):
            raise ProtocolError(INTERNAL_ERROR, "that session is still working; stop it first")
        if chat is not None:
            self.chats.pop(sid, None)
            self._by_hub_name.pop(chat.hub_name, None)
            if chat.desk is not None and getattr(chat.desk, "recorder", None) is not None:
                try:
                    chat.desk.recorder.close()
                except Exception:
                    pass
            try:
                await asyncio.wrap_future(self.hub.send(chat.hub_name, "close", sender="acp"))
            except Exception:
                pass
        for rec in self.store.list(all_projects=True, limit=100_000, include_archived=True):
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
        chat, spec = self._chat(params), await asyncio.to_thread(_catalog.parse_choice, str(params["modelId"]))
        gone, why = _catalog.not_listed(spec)
        if gone:
            raise ProtocolError(INVALID_PARAMS, why)
        if not _auth.has_credentials_for(spec):
            raise ProtocolError(AUTH_REQUIRED, f"No API key for {spec}. {_repair_hint() or 'Run `swax --setup` in a terminal to add one.'}")
        name = await asyncio.wrap_future(self.hub.send(chat.hub_name, "model", spec))
        self.model = spec
        _auth.save_default_model(spec)
        _catalog.add_recent(spec)
        full, provider = await asyncio.to_thread(_catalog.full_name, spec, fetch=True)
        h = chat.session.harness
        await asyncio.to_thread(h._refit)                       # the list may only be here now, and the size is in it
        self._notify_update(chat.id, {"sessionUpdate": "usage_update", "used": h.ce.tokens(h.history), "size": h.ce.budget})
        return {"_meta": {"swax": {"name": name, "id": spec, "fullName": full, "provider": provider}}}

    async def used_model(self, params: dict[str, Any]) -> dict[str, Any]:
        """What /model says: the full name and the provider, nothing else."""
        name, provider = await asyncio.to_thread(_catalog.describe, self._chat(params).session.harness.model_name)
        return {"name": name, "provider": provider}

    async def provider(self, params: dict[str, Any]) -> dict[str, Any]:
        """/provider for the editor: list, connect, test, refresh, usage, enable, disable, disconnect. A key only comes in,
        with `connect`; none is ever sent back. Every answer has the list of providers as it is now."""
        from swarm import adapters, vault
        from swarm.cli import models_ui
        what, pid = str(params.get("do") or "list"), str(params.get("id") or "")
        if what != "list" and pid not in adapters.ADAPTERS:
            raise ProtocolError(INVALID_PARAMS, f"unknown provider {pid!r}")
        answer: dict[str, Any] = {}

        def run() -> None:
            if what == "connect":
                models_ui.save(pid, str(params.get("key") or "") or None, str(params.get("address") or "") or None)
            if what in ("connect", "test"):
                ask = models_ui.needs_an_answer(pid)
                found = models_ui.test_model(pid, self.model if isinstance(self.model, str) else None) if ask else None
                if ask and not params.get("agreed"):                # the editor asks the person, then comes back
                    answer["ask"] = {"model": found.id if found else "", "free": bool(found and found.tier == adapters.FREE)}
                else:
                    adapters.ADAPTERS[pid].test(str(params.get("model") or "") or (found.id if found else ""))
            elif what == "refresh":
                models, problem = _catalog.provider_models(pid, refresh=True)
                answer.update(count=len(models), problem=problem)
            elif what == "usage":
                answer["usage"] = adapters.ADAPTERS[pid].usage()
            elif what in ("enable", "disable"):
                adapters.set_enabled(pid, what == "enable")
            elif what == "disconnect":
                adapters.disconnect(pid)
                _catalog.forget_list(pid)
            elif what != "list":
                raise ValueError(f"do can't be {what!r}")

        try:
            await asyncio.to_thread(run)
        except (vault.VaultError, adapters.Refusal) as exc:
            raise ProtocolError(INTERNAL_ERROR, str(exc)) from None
        answer["providers"] = []
        for p, a in adapters.ADAPTERS.items():
            st, e = adapters.status(p), a.entry
            answer["providers"].append({
                "id": p, "name": e.name, "about": e.summary, "state": st.state, "detail": "; ".join(filter(None, [st.detail, _auth.two_keys(p)])), "ready": adapters.ready(p),
                "needsKey": bool(e.env_var), "hasKey": bool(e.env_var and a.key()), "keyUrl": e.key_url, "variable": e.env_var,
                "address": (a.address() or e.default_base_url) if e.base_url_env else None, "saved": p in _auth.load_auth()})
        return answer

    async def models(self, params: dict[str, Any]) -> dict[str, Any]:
        """Everything /list shows in the terminal."""
        entries, status = await asyncio.to_thread(_catalog.all_models)
        names = {p.id: p.name for p in _auth.PROVIDERS}
        from swarm import adapters
        from swarm.cli.models_ui import abilities, price
        ready = {pid: adapters.ready(pid) for pid in names}
        return {
            "status": status,
            "recent": _catalog.recent_models(),
            "models": [{"id": e.spec, "name": e.label, "provider": names.get(e.provider, e.provider),
                        "free": e.tier == "free", "tier": e.tier, "price": price(e.info), "can": abilities(e.info), "note": e.note, "ready": ready.get(e.provider, False)}
                       for e in entries],
        }

    async def steer(self, params: dict[str, Any]) -> dict[str, Any]:
        """Say something to a working agent: it reads it before its next step."""
        chat = self._chat(params)
        while chat.starting:
            await asyncio.sleep(0.01)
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

    async def mask_view(self, params: dict[str, Any]) -> dict[str, Any]:
        """What masking does, for the user's own screen. {}: this chat so far. {path}: a file as the model would get it.
        {path, read: true}: a Word, Excel, PowerPoint, PDF or database file as text, to add it to a message."""
        from swarm.security import mask_view
        mask, path = self._chat(params).session.harness.mask, params.get("path")

        def run() -> dict[str, Any]:
            if not path:
                return mask_view.view(mask)
            at = Path(str(path))
            at = at if at.is_absolute() else Path(self._chat(params).session.harness.workspace.root) / at
            if params.get("read"):
                from swarm.context import documents
                return {"text": documents.text(at, 100_000)}
            return mask_view.preview(mask if mask.on else _masking.Mask(), at)      # off: only an example
        try:
            return await asyncio.to_thread(run)
        except (OSError, ValueError) as exc:
            raise ProtocolError(INVALID_PARAMS, str(exc)) from None
        except ImportError:
            raise ProtocolError(INTERNAL_ERROR, "the dbcloak package is missing. Install swax again") from None

    async def cache(self, params: dict[str, Any]) -> dict[str, Any]:
        """How long providers are asked to keep the prompt: "", "5m" or "1h", for every chat from its next message on."""
        try:
            return {"keep": _prompt_cache.configure(params.get("keep"))}
        except ValueError as exc:
            raise ProtocolError(INVALID_PARAMS, str(exc)) from None

    async def sandbox(self, params: dict[str, Any]) -> dict[str, Any]:
        """Where the commands of this chat run. `where` ("docker" | "auto") and `network` (true | false) change it; `look` asks Docker again."""
        chat = self._chat(params)
        box, root, where, network = chat.sandbox, chat.session.harness.workspace.root, params.get("where"), params.get("network")

        def run() -> dict[str, Any]:
            if where is not None:
                box.choose(str(where), root)
            if network is not None:
                box.allow_network = bool(network)
            return box.view(root, look=bool(params.get("look")))
        try:
            return await asyncio.to_thread(run)
        except ValueError as exc:
            raise ProtocolError(INVALID_PARAMS, str(exc)) from None

    async def effort(self, params: dict[str, Any]) -> dict[str, Any]:
        """How hard this chat's model may be told to think. With `level` ("" for the model's own) also chooses it, for every
        chat with this model, from the next message on. No levels: the model has no such choice."""
        h, level = self._chat(params).session.harness, params.get("level")

        def run() -> dict[str, Any]:
            if level is not None:
                _effort.choose(h.model_name, _effort.understood(str(level), _effort.choices(h.model, h.model_name)))
            return _effort.view(h.model, h.model_name)
        try:
            return await asyncio.to_thread(run)
        except ValueError as exc:
            raise ProtocolError(INVALID_PARAMS, str(exc)) from None

    async def computer(self, params: dict[str, Any]) -> dict[str, Any]:
        """The Computer button: whether the chats may see and use the user's apps, from their next step on."""
        if not isinstance(params.get("on"), bool):
            raise ProtocolError(INVALID_PARAMS, "expected {on: true or false}")
        try:
            return {"on": await asyncio.to_thread(_computer.configure, params["on"])}
        except _computer.ComputerError as exc:
            raise ProtocolError(INTERNAL_ERROR, str(exc)) from None

    async def voice(self, params: dict[str, Any]) -> dict[str, Any]:
        """Speaking a message. {do: state | setup | stop | record | finish | cancel, model, folder, language}. Everything stays on this
        computer, and what was recorded is dropped once it is text. `_swax/voice` notifications say how far a download is."""
        from swarm.meaning.setup import SetupError
        from swarm.voice import client, setup
        do, loop, language = params.get("do"), asyncio.get_running_loop(), str(params.get("language") or "")
        if language and not re.fullmatch(r"[a-z]{2,3}", language):
            raise ProtocolError(INVALID_PARAMS, "expected a language code such as ar or en")

        def about() -> dict[str, Any]:
            d = setup.download
            return {"chosen": setup.chosen(), "home": str(setup.home()), "free": setup.free(), "downloading": d.running, "text": d.text,
                    "part": round(d.part, 4), "problem": d.problem, "model": d.model,
                    "models": [{"name": m.name, "title": m.title, "about": m.about, "needed": setup.still_needed(m), "ready": setup.ready(m.name)}
                               for m in setup.MODELS.values()]}
        try:
            if do == "setup":
                name, folder = str(params.get("model") or ""), str(params.get("folder") or "")
                if name not in setup.MODELS or (folder and not Path(folder).is_absolute()):
                    raise ProtocolError(INVALID_PARAMS, "expected a speech model and the full path of a folder")
                if setup.ready(name):
                    setup.remember(voice_model=name)
                    client.program.close()                  # the next recording starts with the other model
                else:
                    setup.download.start(name, folder, lambda: loop.call_soon_threadsafe(lambda: self.conn.notify("_swax/voice", about())))
            elif do == "stop":
                setup.download.stop()
            elif do == "record":
                return await asyncio.to_thread(client.record, language)
            elif do == "finish":
                return await asyncio.to_thread(client.finish, language)
            elif do == "cancel":
                await asyncio.to_thread(client.cancel)
                return {}
            elif do != "state":
                raise ProtocolError(INVALID_PARAMS, f"unknown request {do!r}")
        except (client.VoiceError, SetupError) as exc:
            raise ProtocolError(INTERNAL_ERROR, str(exc)) from None
        return await asyncio.to_thread(about)

    async def find(self, params: dict[str, Any]) -> dict[str, Any]:
        """Search by meaning. {do: state | setup | stop | on | off | search | add | forget, cwd, …}. While the model is
        downloaded, `_swax/find` notifications say how far it is."""
        from swarm.meaning import client, setup
        do, loop = params.get("do"), asyncio.get_running_loop()
        root = Path(str(params.get("cwd") or ".")).resolve()

        def about() -> dict[str, Any]:
            d = setup.download
            return {"installed": setup.installed(), "on": setup.on(), "home": str(setup.home()), "downloading": d.running,
                    "text": d.text, "part": round(d.part, 4), "problem": d.problem, "free": setup.free(),
                    "needed": setup.still_needed(), "wanted": setup.wanted(), "offered": bool(_auth.load_config().get("search_offered"))}
        try:
            if do == "setup":
                folder = str(params.get("folder") or "")
                if folder and not Path(folder).is_absolute():
                    raise ProtocolError(INVALID_PARAMS, "expected the full path of a folder")

                def tell() -> None:
                    client.look_again()
                    loop.call_soon_threadsafe(lambda: self.conn.notify("_swax/find", about()))
                setup.download.start(folder, tell)
            elif do == "stop":
                setup.download.stop()
            elif do == "offered":                       # the user was asked, here or in the terminal: once is enough
                setup.remember(search_offered=True)
            elif do in ("on", "off"):
                setup.remember(search_on=do == "on")
                client.look_again()
                if do == "off":
                    client.program.close()
            elif do == "search":
                return await asyncio.to_thread(client.search, root, str(params.get("text") or ""), str(params.get("file") or ""),
                                               [str(k) for k in params.get("kinds") or []], max(1, min(30, int(params.get("limit") or 8))),
                                               max(0.0, min(25.0, float(params.get("wait") or client.FIRST_WAIT))))
            elif do == "add":
                return await asyncio.to_thread(client.add, root, str(params["path"]), str(params.get("name") or ""))
            elif do == "forget":
                await asyncio.to_thread(client.forget, root)
            elif do != "state":
                raise ProtocolError(INVALID_PARAMS, f"unknown request: {do}")
            return about()
        except (client.SearchError, setup.SetupError, OSError) as exc:
            raise ProtocolError(INTERNAL_ERROR, str(exc)) from None

    def net_desk(self) -> NetDesk:
        if self.net is None:
            from swarm.cli.acp_net import NetDesk
            self.net = NetDesk(self.hub, lambda data: self.conn.notify("_swax/net", data))
        return self.net

    def settings_changed(self, chat: ACPChat) -> None:
        self._notify_swax(chat.id, "settings", **self._choices(chat))

    async def commands(self, params: dict[str, Any]) -> dict[str, Any]:
        """Every /command of the terminal, for the editor's list."""
        from swarm.cli.acp_commands import listed
        return {"commands": await asyncio.to_thread(listed, str(params.get("cwd") or ""))}

    async def command(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run a /command as the terminal does. {sessionId, id, text, columns, waiting}, or {sessionId, stop: id}."""
        chat = self._chat(params)
        if chat.desk is None:
            raise ProtocolError(INVALID_PARAMS, "only swax's own extension runs /commands")
        if params.get("stop"):
            return {"stopped": chat.desk.stop(str(params["stop"]))}
        text, waiting = str(params.get("text") or "").strip(), params.get("waiting") or []
        if not text.startswith("/") or not params.get("id") or not isinstance(waiting, list):
            raise ProtocolError(INVALID_PARAMS, "expected {sessionId, id, text: \"/command …\"}")
        todo = await chat.desk.do(str(params["id"]), text, max(30, min(200, int(params.get("columns") or 80))), [str(w) for w in waiting])
        if text.split(None, 1)[0].lower() == "/find":                   # the editor's own search page shows the same
            self.conn.notify("_swax/find", await self.find({"do": "state"}))
        return {**todo, **self._choices(chat), "used": chat.desk.ce.tokens(chat.desk.harness.history), "size": chat.desk.ce.budget}

    async def network(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self.net_desk().handle(params)
        except (OSError, LookupError, ValueError, asyncio.TimeoutError) as exc:
            raise ProtocolError(INTERNAL_ERROR, str(exc.args[0]) if exc.args else "No answer in time.") from None

    async def compact(self, params: dict[str, Any]) -> dict[str, Any]:
        chat = self._chat(params)
        h = chat.session.harness
        queued = await asyncio.wrap_future(self.hub.send(chat.hub_name, "compact", str(params.get("text") or "")))
        report = {} if queued else h.ce.last_report or {}       # queued: the last report is about an earlier time
        return {"used": h.ce.tokens(h.history), "size": h.ce.budget, "note": str(report.get("error") or ""), "queued": bool(queued)}

    async def context(self, params: dict[str, Any]) -> dict[str, Any]:
        """What fills this chat's context window, part by part: see swarm/context/window.py."""
        return await asyncio.wrap_future(self.hub.send(self._chat(params).hub_name, "context"))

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
        self.store.opened(chat.session.harness, rec)
        self.replay(chat)
        return self._choices(chat)

    def replay(self, chat: ACPChat, again: bool = False) -> None:
        """Sends the whole conversation, oldest first. `again`: the editor has shown it, but it is another one now (/rewind)."""
        from swarm.context.engineering import BTW_NOTE, STEER_NOTE
        cwd, messages, todos = chat.session.workspace.root, chat.session.harness.history, chat.session.harness.ce.todos.items
        if again:
            self._notify_swax(chat.id, "replay")
        calls: dict[str, tuple[str, dict[str, Any]]] = {}
        for msg in messages:
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, UserPromptPart):
                        text = for_people(user_text(part.content))
                        for note in (STEER_NOTE, BTW_NOTE):         # for the model, not for the person who wrote it
                            text = text.replace(note, "")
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
                if msg.state != "complete" or msg.finish_reason == "length":        # half an answer must not look like a whole one
                    self._notify_swax(chat.id, "note", text="This answer is not complete: " + (
                        "it reached the most that the model writes at once." if msg.finish_reason == "length" else "it was stopped."))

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
        h._refit()
        self._notify_update(chat.id, {
            "sessionUpdate": "usage_update", "used": h.ce.tokens(h.history), "size": h.ce.budget,
        })
        if again:
            self._notify_swax(chat.id, "replayed")

    async def session_cancel(self, params: dict[str, Any]) -> None:
        chat = self.chats.get(str(params.get("sessionId") or ""))
        if chat is None:
            return
        self._stop(chat)

    def _stop(self, chat: ACPChat) -> None:
        waiting = sum(kind in ("steer", "btw", "followup") for kind, _ in chat.session.harness.ce.pending())
        if waiting and not chat.cancelled:
            self._notify_swax(chat.id, "note", text=f"Stopped. {waiting} message{'s' if waiting > 1 else ''} that swax had not read yet "
                                                    f"{'are' if waiting > 1 else 'is'} dropped too: send {'them' if waiting > 1 else 'it'} again if you still want {'them' if waiting > 1 else 'it'}.")
        chat.cancelled = True
        _computer.stop()
        chat.session.harness.stop()

    def _escaped(self, chat: ACPChat) -> None:
        """Esc twice, in whatever window, while this chat uses the computer."""
        _computer.watch.end(chat.id)
        if chat.session.busy and not chat.cancelled:
            self._stop(chat)
            self._notify_swax(chat.id, "note", text="Stopped, because you pressed Esc twice.")

    async def _run_prompt(self, request_id: Any, params: dict[str, Any]) -> None:
        try:
            sid = str(params.get("sessionId") or "")
            chat = self.chats.get(sid)
            if chat is None:
                raise ProtocolError(INVALID_PARAMS, f"unknown session {sid!r}")
            if chat.session.busy or chat.starting:
                raise ProtocolError(INTERNAL_ERROR, "a turn is already running; cancel it first")

            text = prompt_text(params.get("prompt") or [])
            chat.cancelled = False
            chat.turn_usage = Counter()
            chat.current_call_id = None
            chat.error = ""
            chat.before.clear()
            chat.starting = True                        # until it is busy, so that a note sent now is not refused
            try:
                while pending := [t for t in chat.pending_model if not t.done()]:
                    await asyncio.gather(*pending, return_exceptions=True)
                chat.pending_model[:] = [t for t in chat.pending_model if not t.done()]
                if chat.cancelled:                      # stopped while waiting for model switch
                    self.conn.reply(request_id, {"stopReason": "cancelled"})
                    return
                if chat.desk is not None:               # what /rewind goes back to
                    try:
                        await asyncio.to_thread(chat.desk.checkpoints.create, chat.session.harness, label=text[:60])
                    except Exception:
                        pass
                    if chat.cancelled:                  # stopped before it began
                        self.conn.reply(request_id, {"stopReason": "cancelled"})
                        return
                turn = asyncio.ensure_future(self.hub.ask(chat.hub_name, text, sender="acp"))
                while not (chat.session.busy or turn.done()):
                    await asyncio.sleep(0.005)
            finally:
                chat.starting = False
            await turn

            h = chat.session.harness
            if chat.cancelled or h.last_cancelled:
                stop_reason = "cancelled"
            elif h.last_hit_limit:
                stop_reason = "max_turn_requests"
            elif h.last_cut:
                stop_reason = "max_tokens"
            else:
                stop_reason = "end_turn"

            self._save(chat)
            if chat.error and stop_reason in ("end_turn", "max_tokens"):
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
                "_meta": {"swax": {"model": h.model_name, "session_usage": dict(chat.usage), "turn_usage": dict(chat.turn_usage), "paused": h.why_paused}},
            })
        except ProtocolError as err:
            self.conn.fail(request_id, err.code, str(err))
        except Exception as exc:
            self.conn.fail(request_id, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")
        finally:
            _computer.watch.end(str(params.get("sessionId") or ""))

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
            if request_id is None:
                return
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
            "_swax/model": self.used_model,
            "_swax/provider": self.provider,
            "_swax/steer": self.steer,
            "_swax/compact": self.compact,
            "_swax/delete_session": self.delete_session,
            "_swax/net": self.network,
            "_swax/mask": self.mask,
            "_swax/mask_view": self.mask_view,
            "_swax/cache": self.cache,
            "_swax/context": self.context,
            "_swax/effort": self.effort,
            "_swax/sandbox": self.sandbox,
            "_swax/computer": self.computer,
            "_swax/find": self.find,
            "_swax/voice": self.voice,
            "_swax/commands": self.commands,
            "_swax/command": self.command,
        }
        handler = handlers.get(method)

        if request_id is None:
            return  # unknown notification: ignore per JSON-RPC 2.0
        if handler is None:
            self.conn.fail(request_id, METHOD_NOT_FOUND, f"method not found: {method}")
            return
        if method == "session/set_model":
            chat = self.chats.get(str(params.get("sessionId") or ""))
            prior = [t for t in (chat.pending_model if chat is not None else []) if not t.done()]
            holder: list[asyncio.Task] = []

            async def _switch() -> None:
                try:
                    if prior:
                        await asyncio.gather(*prior, return_exceptions=True)
                    await self._answer(handler, request_id, params)
                finally:
                    if chat is not None and holder and holder[0] in chat.pending_model:
                        chat.pending_model.remove(holder[0])

            task = asyncio.create_task(_switch(), name=f"acp-model-{request_id}")
            holder.append(task)
            self._bg_tasks.add(task)
            if chat is not None:
                chat.pending_model.append(task)
            task.add_done_callback(self._bg_tasks.discard)
            return
        if method in (
            "session/new", "session/load",
            "_swax/compact", "_swax/context", "_swax/steer", "_swax/computer",
            "_swax/net", "_swax/find", "_swax/voice", "_swax/provider", "_swax/models",
            "_swax/effort", "_swax/sandbox", "_swax/mask_view", "_swax/commands", "_swax/command",
        ):  # may take a while: stdin must stay responsive for session/cancel and permission replies
            task = asyncio.create_task(self._answer(handler, request_id, params), name=f"acp-side-{request_id}")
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
            for chat in self.chats.values():
                if chat.desk is not None:
                    await chat.desk.finish()
            if self.cockpit is not None:
                await self.cockpit.close()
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
