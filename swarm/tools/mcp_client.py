"""Uniform MCP client & manager (`MCPManager`): resilient, fault-isolated MCP tool gateway.

Every configured MCP server (stdio child process or streamable HTTP/SSE) is wrapped in a
`ManagedMCPClient` inside a single `MCPManager(AbstractToolset)`:

- Fault isolation on startup: one offline/broken MCP server never prevents swax from starting.
- Uniform call contract: per-call timeout, one-shot auto-reconnect on dropped transport,
  output normalization, and safe `"Error: ..."` returns (matching local `_safe()` tools).
- Live hot-reload: `/mcp add`, `/mcp remove`, `/mcp reconnect`, and `/mcp reload` update the
  active toolset mid-session without restarting the agent or losing conversation history.
- Real tool discovery & health stats: tracks status (`connected` / `offline`), discovered tool
  names, last error, call count, and latency for `/mcp` and `/tools`.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool

from swarm.security.sandbox import scrub_env
from swarm.within import within

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

DEFAULT_CONNECT_TIMEOUT = 15.0
LATE_CONNECT_TIMEOUT = 180.0        # a slow server (npx downloading it, a busy PC) gets this long, in the background
DEFAULT_CALL_TIMEOUT = 60.0


def normalize_server_name(name: str) -> str:
    clean = (name or "").strip().lower().replace("-", "_")
    if not _NAME_RE.match(clean):
        raise ValueError(f"MCP server name {name!r} must start with a letter and use lowercase letters, digits, or _")
    return clean


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def sub(m):
            if m.group(1) in os.environ:
                return os.environ[m.group(1)]
            if m.group(2) is not None:
                return m.group(2)
            raise ValueError(f"environment variable {m.group(1)} is not set")
        return _VAR_RE.sub(sub, value)
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    return value


_SECRET = r"(?:key|token|secret|passw|passphrase|pwd|auth|credential|signature|bearer)"
_SECRET_VALUE = re.compile(rf"(?i)((?:^|[\s?&;])[-\w.]*{_SECRET}(?!\w*error)[-\w.]*\s*[=:]\s*)[^\s&#]+(?:(?<=bearer)\s+\S+|(?<=basic)\s+\S+)?")
_SECRET_FLAG = re.compile(rf"(?i)^--?[-\w]*{_SECRET}[-\w]*$")
_SECRET_NAME = re.compile(rf"(?i){_SECRET}")
_LOGIN = re.compile(r"(://)[^/\s@]+@")


def hide(text: str) -> str:
    """An address or a command as it may be shown: without the passwords and keys that stand in it."""
    from swarm.net.identity import scrub_keys
    return scrub_keys(_SECRET_VALUE.sub(r"\1***", _LOGIN.sub(r"\1***@", text)))


@functools.cache
def _own_tools() -> frozenset[str]:
    from swarm.context.engineering import LOCAL_TOOLS
    from swarm.security import permissions as pm
    from swarm.tools import computer
    return frozenset({*LOCAL_TOOLS, *pm.READ_TOOLS, *pm.WRITE_TOOLS, *pm.EXEC_TOOLS, *pm.SWARM_TOOLS, *computer.TOOLS,
                      computer.TURN_ON, pm.ASK_USER})


def tool_name(server: str, raw: str, taken=()) -> str:
    """The name the model sees. Never the name of a tool of swax (server "read" with the tool "file": the rules for
    read_file would count for it), never the same twice, and only what every provider accepts."""
    full = f"{server}_{raw}"
    name = re.sub(r"[^A-Za-z0-9_-]", "_", full)
    if name in _own_tools():
        name = f"mcp_{name}"
    if len(name) > 64:
        name = f"{name[:55]}_{hashlib.sha256(full.encode()).hexdigest()[:8]}"
    first, n = name, 2
    while name in taken:
        name, n = f"{first[:61]}_{n}", n + 1
    return name


def check_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        good = parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
    except ValueError:
        good = False
    if not good:
        raise ValueError(f"{hide(url)!r} is not an address that swax can use: it must start with http:// or https:// and name a host")
    return url


def _seconds(entry: dict[str, Any], key: str, default: float) -> float:
    raw = entry.get(key)
    if raw is None:
        return default
    try:
        value = math.nan if isinstance(raw, bool) else float(raw)
    except (TypeError, ValueError, OverflowError):
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"invalid timeout: '{key}' must be a number of seconds over 0, not {raw!r}")
    return value


def _texts(entry: dict[str, Any], key: str) -> dict[str, str] | None:
    raw = entry.get(key)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"'{key}' must look like {{\"NAME\": \"value\"}}")
    out = {}
    for name, value in raw.items():
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"{name!r} in '{key}' must be a text")
        out[name] = str(value).lower() if isinstance(value, bool) else str(value)
    return out


def _spec_of(name: str, entry: Any) -> MCPServerSpec:
    """One entry of an mcpServers file. ValueError says what is wrong with it."""
    clean = normalize_server_name(name)
    if not isinstance(entry, dict):
        raise ValueError("it must be a JSON object")
    entry = expand_env(entry)
    waits = {"connect_timeout": _seconds(entry, "connectTimeout", DEFAULT_CONNECT_TIMEOUT), "call_timeout": _seconds(entry, "timeout", DEFAULT_CALL_TIMEOUT)}
    if command := entry.get("command"):
        if not isinstance(command, str):
            raise ValueError("'command' must be a text; its words go into 'args'")
        args, cwd = entry.get("args"), entry.get("cwd")
        if args is not None and not isinstance(args, list):
            raise ValueError("'args' must be a list of strings")
        if cwd is not None and not isinstance(cwd, str):
            raise ValueError("'cwd' must be the path of a folder")
        args = [str(a) for a in args or []]
        return MCPServerSpec(name=clean, kind="stdio", target=" ".join([command, *args]), command=command, args=args,
                             env=_texts(entry, "env"), cwd=os.path.expanduser(cwd) if cwd else None, **waits)
    if url := entry.get("url"):
        return MCPServerSpec(name=clean, kind="http", target=str(url), url=check_url(str(url)), headers=_texts(entry, "headers"), **waits)
    raise ValueError("it needs a 'command' or a 'url'")


def normalize_mcp_result(result: Any) -> Any:
    """Normalize heterogeneous MCP responses into clean text/JSON before ContextEngineering caps them."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, (int, float, bool)):
        return str(result)
    if isinstance(result, list):
        parts: list[str] = []
        for item in result:
            text = _extract_content_item(item)
            if text:
                parts.append(text)
        if parts:
            return "\n".join(parts)
        return _to_json(result)
    extracted = _extract_content_item(result)
    if extracted is not None:
        return extracted
    return _to_json(result)


def _extract_content_item(item: Any) -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        if item.get("type") == "text" and "text" in item:
            return str(item["text"])
        if item.get("type") == "image":
            mime = item.get("mimeType", "image")
            return f"[MCP image ({mime}, {len(str(item.get('data', '')))} base64 chars)]"
        if item.get("type") == "resource" and isinstance(item.get("resource"), dict):
            res = item["resource"]
            return str(res.get("text") or f"[MCP resource {res.get('uri', '')}]")
        if item.get("type") == "resource_link":
            return f"[MCP link {item.get('name', '')}: {item.get('uri', '')}]"
        if item.get("type") == "audio":
            return f"[MCP audio ({item.get('mimeType', 'audio')}, {len(str(item.get('data', '')))} base64 chars)]"
        return None
    if isinstance(getattr(item, "data", None), bytes):          # Pydantic AI's own picture, sound or file
        return f"[MCP {getattr(item, 'media_type', 'file')}, {len(item.data):,} bytes]"
    # Pydantic / dataclass MCP content objects (e.g. mcp.types.TextContent)
    itype = getattr(item, "type", None)
    if itype == "text" and hasattr(item, "text"):
        return str(item.text)
    if itype == "image":
        mime = getattr(item, "mimeType", "image")
        data = getattr(item, "data", "")
        return f"[MCP image ({mime}, {len(str(data))} base64 chars)]"
    if itype == "resource" and hasattr(item, "resource"):
        res = item.resource
        return str(getattr(res, "text", None) or f"[MCP resource {getattr(res, 'uri', '')}]")
    return None


def _to_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return str(value)


# --------------------------------------------------------- server spec ---

@dataclass
class MCPServerSpec:
    name: str
    kind: Literal["stdio", "http"]
    target: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = None
    cwd: str | None = None
    url: str = ""
    headers: dict[str, str] | None = None
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT
    call_timeout: float = DEFAULT_CALL_TIMEOUT
    said: Any = field(default=None, repr=False, compare=False)        # what a stdio server writes to stderr

    def last_words(self) -> str:
        """The last line of a server that did not start, usually why: "ModuleNotFoundError: No module named ..."."""
        try:
            self.said.seek(0, os.SEEK_END)
            self.said.seek(max(0, self.said.tell() - 4000))
            lines = [line.strip() for line in self.said.read().decode("utf-8", "replace").splitlines() if line.strip()]
        except (AttributeError, OSError, ValueError):
            return ""
        return f". The server said: {lines[-1][:300]}" if lines else ""

    def hide(self, text: str) -> str:
        """Text about this server without its passwords and keys, however it was given them."""
        args = list(self.args)
        known = [after for flag, after in zip(args, args[1:]) if _SECRET_FLAG.match(flag) and not after.startswith("-")]
        known += [v for more in (self.env, self.headers) for k, v in (more or {}).items() if _SECRET_NAME.search(k)]
        for value in sorted((v for v in known if len(v) > 3), key=len, reverse=True):
            text = text.replace(value, "***")
        return hide(text)

    def open_secret(self) -> str:
        """Headers (often a key) that go through a network where others can read them."""
        host = (urlsplit(self.url).hostname or "").lower() if self.url.lower().startswith("http://") else ""
        if not self.headers or not host or host == "localhost" or host == "::1" or host.startswith("127."):
            return ""
        return f"its headers go to {host} without encryption: anyone on the way can read them. Use https://"

    def kept_back(self) -> str:
        """For a server that did not start: the secrets in the environment that it was not given. Names only."""
        if self.kind != "stdio":
            return ""
        from swarm.auth import PROVIDERS
        ours = {v for p in PROVIDERS for v in (p.env_var, *p.alt_env_vars)}
        names = sorted(set(os.environ) - set(scrub_env()) - set(self.env or {}) - ours)
        if not names:
            return ""
        more = f" and {len(names) - 5} more" if len(names) > 5 else ""
        return (f' (secrets are not passed to MCP servers by themselves. Not passed: {", ".join(names[:5])}{more}. '
                f'If it needs one, add "env": {{"{names[0]}": "${{{names[0]}}}"}} to its settings)')

    def build_toolset(self) -> AbstractToolset:
        from pydantic_ai.mcp import MCPToolset

        # The library gives up after 5 seconds by itself. How long to wait is decided in ManagedMCPClient.connect.
        wait = max(self.connect_timeout, LATE_CONNECT_TIMEOUT)
        if self.kind == "stdio":
            from fastmcp.client.transports import StdioTransport

            self.said = tempfile.TemporaryFile()             # deleted by the system when it is closed
            transport = StdioTransport(
                self.command, list(self.args), log_file=self.said,  # type: ignore[arg-type]
                env={**scrub_env(), **(self.env or {})},     # swax's own keys are none of its business
                cwd=self.cwd,
            )
            return MCPToolset(transport, id=f"mcp_{self.name}", init_timeout=wait)
        if self.headers:
            return MCPToolset(self.url, id=f"mcp_{self.name}", headers=dict(self.headers), init_timeout=wait)
        return MCPToolset(self.url, id=f"mcp_{self.name}", init_timeout=wait)


# ----------------------------------------------------- managed MCP client ---

class ManagedMCPClient:
    """Resilient lifecycle & call wrapper around a single MCP server."""

    def __init__(self, spec: MCPServerSpec, *, toolset_factory=None):
        self.spec = spec
        self.from_file = False          # read from an mcp.json, and not added by hand or by the editor
        self._factory = toolset_factory or spec.build_toolset
        self._toolset: AbstractToolset | None = None
        self._lock = asyncio.Lock()

        self.status: Literal["idle", "connected", "offline"] = "idle"
        self.last_error: str = ""
        self.timed_out = False
        self.tool_names: list[str] = []
        self.calls: int = 0
        self.errors: int = 0
        self.connected_at: float | None = None

    @property
    def connected(self) -> bool:
        return self.status == "connected" and self._toolset is not None

    async def connect(self, timeout: float | None = None) -> bool:
        """Connect with timeout; never raises on failure (records status='offline' & last_error)."""
        async with self._lock:
            await self._close_unlocked()
            ts = None
            try:
                ts = self._factory()
                await within(ts.__aenter__(), timeout=timeout or self.spec.connect_timeout)
            except BaseException as exc:
                try:
                    if ts is not None:
                        await within(ts.__aexit__(type(exc), exc, exc.__traceback__), timeout=5.0)
                except Exception:
                    pass
                self._toolset = None
                self.status = "offline"
                why = f"{type(exc).__name__}: {exc}" if str(exc) else f"no answer within {timeout or self.spec.connect_timeout:.0f} s"
                self.last_error = self.spec.hide(f"{why}{self.spec.last_words()}") + self.spec.kept_back()
                self.timed_out = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return False
            self.timed_out = False
            self._toolset = ts
            self.status = "connected"
            self.last_error = ""
            self.connected_at = time.time()
            # Eagerly discover tool names if possible so /mcp and /tools show them immediately
            try:
                if hasattr(ts, "list_tools"):
                    listed = await within(ts.list_tools(), timeout=self.spec.connect_timeout)
                    self._name([getattr(t, "name", str(t)) for t in listed])
            except Exception:
                pass
            return True

    def _name(self, raw: list[str]) -> None:
        names: list[str] = []
        for name in raw:
            names.append(tool_name(self.spec.name, name, names))
        self.tool_names = names

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        ts = self._toolset
        self._toolset = None
        self.status = "idle"
        if ts is not None:
            try:
                await within(ts.__aexit__(None, None, None), timeout=5.0)
            except Exception:
                pass

    async def list_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        for attempt in range(2):
            if not self.connected or self._toolset is None:
                return {}
            try:
                tools = await within(self._toolset.get_tools(ctx), timeout=self.spec.connect_timeout)
                self._name(list(tools))
                return tools
            except Exception as exc:
                if attempt == 0 and not isinstance(exc, (TimeoutError, asyncio.TimeoutError)) and await self.connect():
                    continue                    # it ended between two requests: one new start, else its tools are gone for good
                self.errors += 1
                self.last_error = self.spec.hide(f"{type(exc).__name__}: {exc}")
                self.status = "offline"
        return {}

    async def call_tool(self, name: str, tool_args: dict[str, Any]) -> Any:
        """One call from swax itself (a hook), not from the model. Raises when it goes wrong."""
        ts = self._toolset
        if ts is None:
            raise ConnectionError(f"MCP server {self.spec.name!r} is not connected")
        self.calls += 1
        try:
            return normalize_mcp_result(await ts.direct_call_tool(name, tool_args))      # type: ignore[attr-defined]
        except Exception:
            self.errors += 1
            raise

    async def call(self, raw_name: str, tool_args: dict[str, Any], ctx: RunContext[Any],
                   raw_tool: ToolsetTool[Any]) -> Any:
        """Invoke a tool with timeout, one-shot auto-reconnect on dropped transport, and safe error string."""
        self.calls += 1
        for attempt in range(2):
            if not self.connected or self._toolset is None:
                if not await self.connect():
                    self.errors += 1
                    return f"Error: MCP server {self.spec.name!r} is offline ({self.last_error})."
            ts = self._toolset
            if ts is None:
                if attempt == 0 and await self.connect():
                    continue
                self.errors += 1
                return f"Error: MCP server {self.spec.name!r} disconnected before call."
            try:
                inner_ctx = replace(ctx, tool_name=raw_name)
                inner_tool = replace(raw_tool, tool_def=replace(raw_tool.tool_def, name=raw_name))
                result = await within(
                    ts.call_tool(raw_name, tool_args, inner_ctx, inner_tool),
                    timeout=self.spec.call_timeout,
                )
                return normalize_mcp_result(result)
            except asyncio.TimeoutError:
                self.errors += 1
                self.last_error = f"tool {raw_name!r} timed out after {self.spec.call_timeout:.0f}s"
                return (f"Error: MCP server {self.spec.name!r} {self.last_error}"
                        + ("" if _only_reads(raw_tool) else ". It may have been done all the same: look before you do it again"))
            except Exception as exc:
                lost = _lost(exc)
                if attempt == 0 and lost:
                    back = await self.connect()
                    if lost == "after sending" and not _only_reads(raw_tool):
                        self.errors += 1
                        now = "It is connected again" if back else f"It is offline now ({self.last_error})"
                        return (f"Error: MCP server {self.spec.name!r} went away during {raw_name!r}. It may have been done: "
                                f"look before you do it again. {now}.")
                    if back:
                        continue
                self.errors += 1
                self.last_error = self.spec.hide(f"{type(exc).__name__}: {exc}")
                return f"Error: MCP server {self.spec.name!r} tool {raw_name!r}: {self.last_error}"
        return f"Error: MCP server {self.spec.name!r} failed."

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "kind": self.spec.kind,
            "target": self.spec.hide(self.spec.target),
            "status": self.status,
            "tools": list(self.tool_names),
            "calls": self.calls,
            "errors": self.errors,
            "error": self.spec.hide(self.last_error),
            "warning": self.spec.open_secret(),
        }


def _only_reads(tool: ToolsetTool[Any]) -> bool:
    """Does the server say that a second call does no harm?"""
    said = (tool.tool_def.metadata or {}).get("annotations") or {}
    return bool(said.get("readOnlyHint") or said.get("idempotentHint"))


def _lost(exc: BaseException) -> str:
    """"before sending": the server never got the call, so it may be sent again. "after sending": nobody knows whether it
    was done. "" : the server is there and answered, whatever words ("closed", "connection") stand in its answer."""
    text = str(exc).strip().lower()
    if isinstance(exc, ModelRetry):                 # how Pydantic AI passes on an error that came over the connection
        if exc.__cause__ is None or type(exc.__cause__).__name__ == "ToolError":
            return ""
        return {"connection closed": "after sending", "session terminated": "before sending"}.get(text, "")
    if (isinstance(exc, (BrokenPipeError, ConnectionRefusedError)) or type(exc).__name__ in ("ClosedResourceError", "BrokenResourceError", "ConnectError")
            or "broken pipe" in text or "not connected" in text):
        return "before sending"
    return "after sending" if _looks_transient(exc) else ""


def _looks_transient(exc: BaseException) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return any(tok in name or tok in msg for tok in (
        "closed", "broken", "reset", "disconnect", "eof", "connection", "transport", "pipe"))


# ----------------------------------------------------------- MCP Manager ---

def _may_use(config: Path | None) -> bool:
    """A project's own servers are programs of whoever wrote the project: only after the user's yes."""
    from swarm.security import trust
    return config is None or config.parent.name != ".agent" or trust.trusted(config.resolve().parent.parent)


class MCPManager(AbstractToolset[Any]):
    """Single dynamic AbstractToolset managing all MCP servers for one session.

    Because Agent holds this single toolset, servers can be added, removed, reconnected,
    or reloaded from .agent/mcp.json live mid-session without restarting the Agent.
    """

    def __init__(self, *, config_path: str | Path | None = None, id: str = "mcp"):
        self._id = id
        self.config_path: Path | None = Path(config_path) if config_path is not None else None
        self.clients: dict[str, ManagedMCPClient] = {}
        self._routes: dict[str, tuple[str, str, ToolsetTool[Any]]] = {}
        self._enter_depth: int = 0
        self._late: dict[str, asyncio.Task] = {}        # servers that are still starting
        self.problems: list[str] = []                   # entries of the files that can't be used, and why
        self.disabled: list[str] = []                   # switched off in the files

    def notes(self) -> list[str]:
        """What /mcp says besides the servers that are there."""
        out = list(self.problems)
        if self.disabled:
            out.append(f"Switched off in the file (\"disabled\": true): {', '.join(self.disabled)}")
        if self.config_path is not None and self.config_path.is_file() and not _may_use(self.config_path):
            out.append(f"{self.config_path} is not used: this folder is not trusted. Start swax here again and say yes to use it")
        return out

    @property
    def _entered(self) -> bool:
        return self._enter_depth > 0

    @property
    def id(self) -> str | None:
        return self._id

    # ------------------------------------------------------- registration ---

    def register(self, spec: MCPServerSpec, *, toolset_factory=None, replace: bool = False) -> ManagedMCPClient:
        name = normalize_server_name(spec.name)
        spec.name = name
        if name in self.clients and not replace:
            raise ValueError(f"an MCP server named {name!r} already exists")
        client = ManagedMCPClient(spec, toolset_factory=toolset_factory)
        self.clients[name] = client
        return client

    def add_stdio(self, name: str, command: str, args: list[str] | None = None, *,
                  env: dict[str, str] | None = None, cwd: str | None = None,
                  connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
                  call_timeout: float = DEFAULT_CALL_TIMEOUT,
                  replace: bool = False) -> ManagedMCPClient:
        arg_list = list(args or [])
        target = " ".join([command, *arg_list])
        return self.register(MCPServerSpec(
            name=name, kind="stdio", target=target, command=command, args=arg_list,
            env=env, cwd=cwd, connect_timeout=connect_timeout, call_timeout=call_timeout,
        ), replace=replace)

    def add_http(self, name: str, url: str, *, headers: dict[str, str] | None = None,
                 connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
                 call_timeout: float = DEFAULT_CALL_TIMEOUT,
                 replace: bool = False) -> ManagedMCPClient:
        return self.register(MCPServerSpec(
            name=name, kind="http", target=url, url=url, headers=headers,
            connect_timeout=connect_timeout, call_timeout=call_timeout,
        ), replace=replace)

    def load_config(self, path: str | Path | None = None, *, replace: bool = False, skip_bad: bool = False) -> list[ManagedMCPClient]:
        """Add every server of an mcpServers file. An entry that can't be used raises ValueError and nothing is added;
        with skip_bad it is left out, and self.problems says why."""
        target = Path(path) if path is not None else self.config_path
        if target is None or not target.is_file():
            return []
        self.config_path = target
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{target} can't be read: {exc}") from None
        if not isinstance(raw, dict) or not isinstance(raw.get("mcpServers", {}), dict):
            raise ValueError(f'{target} must look like {{"mcpServers": {{...}}}}')
        specs: dict[str, MCPServerSpec] = {}
        for name, entry in (raw.get("mcpServers") or {}).items():
            if isinstance(entry, dict) and entry.get("disabled") in (True, "true"):
                self.disabled.append(name)
                continue
            try:
                spec = _spec_of(name, entry)
                if spec.name in specs:
                    raise ValueError(f"there is another one named {spec.name!r} (capitals and dashes do not count)")
            except ValueError as exc:
                why = f"MCP server {name!r} in {target}: {exc}"
                if not skip_bad:
                    raise ValueError(why) from None
                self.problems.append(why)
                continue
            specs[spec.name] = spec
        added = [self.register(spec, replace=replace) for spec in specs.values()]
        for client in added:
            client.from_file = True
        return added

    # ------------------------------------------------------ live lifecycle ---

    async def connect_all(self) -> dict[str, bool]:
        if not self.clients:
            return {}
        results = await asyncio.gather(*(c.connect() for c in self.clients.values()))
        for name, client in self.clients.items():
            if client.timed_out:
                client.last_error = "still starting; its tools appear when it is ready"
                self._late[name] = asyncio.create_task(client.connect(LATE_CONNECT_TIMEOUT), name=f"mcp-late-{name}")
        return {name: ok for name, ok in zip(self.clients, results)}

    async def reconnect(self, name: str) -> dict[str, Any]:
        key = normalize_server_name(name)
        client = self.clients.get(key)
        if client is None:
            raise KeyError(f"no MCP server named {name!r}")
        await self._stop_late(key)
        await client.connect()
        return client.describe()

    async def _stop_late(self, name: str) -> None:
        task = self._late.pop(name, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task], timeout=5)

    async def remove(self, name: str) -> bool:
        key = normalize_server_name(name)
        client = self.clients.pop(key, None)
        if client is None:
            return False
        await self._stop_late(key)
        await client.close()
        self._routes = {k: v for k, v in self._routes.items() if v[0] != key}
        return True

    async def add_live(self, spec: MCPServerSpec, *, toolset_factory=None) -> dict[str, Any]:
        client = self.register(spec, toolset_factory=toolset_factory)
        if self._entered:
            await client.connect()
        return client.describe()

    async def reload_config(self, path: str | Path | None = None) -> list[dict[str, Any]]:
        """Re-read the mcp.json of every folder and the one of this folder, and reconnect live. A file that can't be read
        raises ValueError and changes nothing. Servers that are in no file (/mcp add, the editor) stay."""
        from swarm import paths as _paths

        target = Path(path) if path is not None else self.config_path
        # Validate new config upfront before tearing down active servers
        probe = MCPManager()
        for gpath in _paths.global_mcp_paths():
            if gpath.is_file():
                probe.load_config(gpath, replace=True, skip_bad=True)
        if target is not None and target.is_file() and _may_use(target):
            probe.load_config(target, replace=True, skip_bad=True)
        by_hand = {name: c for name, c in self.clients.items() if not c.from_file and name not in probe.clients}

        await self.close_all()
        self.clients.clear()
        self._routes.clear()
        for client in probe.clients.values():
            self.register(client.spec, replace=True).from_file = True
        self.clients.update(by_hand)
        self.problems, self.disabled = probe.problems, probe.disabled
        self.config_path = target
        if self._entered:
            await self.connect_all()
        return self.describe()

    async def close_all(self) -> None:
        for name in list(self._late):
            await self._stop_late(name)
        if self.clients:
            await asyncio.gather(*(c.close() for c in self.clients.values()), return_exceptions=True)

    def describe(self) -> list[dict[str, Any]]:
        return [c.describe() for c in self.clients.values()]

    # ----------------------------------------------- AbstractToolset hooks ---

    async def __aenter__(self) -> MCPManager:
        self._enter_depth += 1
        if self._enter_depth == 1:
            await self.connect_all()
        return self

    async def __aexit__(self, *args: Any) -> None:
        self._enter_depth = max(0, self._enter_depth - 1)
        if self._enter_depth == 0:
            await self.close_all()

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        out: dict[str, ToolsetTool[Any]] = {}
        new_routes: dict[str, tuple[str, str, ToolsetTool[Any]]] = {}
        for server_name, client in list(self.clients.items()):
            if not client.connected:
                continue
            raw_tools = await client.list_tools(ctx)
            names: list[str] = []
            for raw_name, tool in raw_tools.items():
                prefixed = tool_name(server_name, raw_name, out)
                names.append(prefixed)
                new_routes[prefixed] = (server_name, raw_name, tool)
                out[prefixed] = replace(
                    tool,
                    toolset=self,
                    tool_def=replace(tool.tool_def, name=prefixed),
                )
            client.tool_names = names or client.tool_names
        self._routes = new_routes
        return out

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any],
                        tool: ToolsetTool[Any]) -> Any:
        route = self._routes.get(name)
        if route is None:
            return f"Error: unknown MCP tool {name!r} (server may be offline or removed)."
        server_name, raw_name, raw_tool = route
        client = self.clients.get(server_name)
        if client is None:
            return f"Error: MCP server {server_name!r} is no longer registered."
        return await client.call(raw_name, tool_args, ctx, raw_tool)
