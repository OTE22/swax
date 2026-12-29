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
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic_ai import RunContext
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
        return None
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
            ts = self._factory()
            try:
                await within(ts.__aenter__(), timeout=timeout or self.spec.connect_timeout)
            except BaseException as exc:
                try:
                    await within(ts.__aexit__(type(exc), exc, exc.__traceback__), timeout=5.0)
                except Exception:
                    pass
                self._toolset = None
                self.status = "offline"
                why = f"{type(exc).__name__}: {exc}" if str(exc) else f"no answer within {timeout or self.spec.connect_timeout:.0f} s"
                self.last_error = f"{why}{self.spec.last_words()}{self.spec.kept_back()}"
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
                    self.tool_names = [f"{self.spec.name}_{getattr(t, 'name', str(t))}" for t in listed]
            except Exception:
                pass
            return True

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
        if not self.connected or self._toolset is None:
            return {}
        try:
            tools = await within(self._toolset.get_tools(ctx), timeout=self.spec.connect_timeout)
            self.tool_names = [f"{self.spec.name}_{name}" for name in tools]
            return tools
        except Exception as exc:
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.status = "offline"
            return {}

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
                return f"Error: MCP server {self.spec.name!r} {self.last_error}"
            except Exception as exc:
                if attempt == 0 and _looks_transient(exc):
                    self.last_error = f"reconnecting after {type(exc).__name__}: {exc}"
                    if await self.connect():
                        continue
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                return f"Error: MCP server {self.spec.name!r} tool {raw_name!r}: {self.last_error}"
        return f"Error: MCP server {self.spec.name!r} failed."

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "kind": self.spec.kind,
            "target": self.spec.target,
            "status": self.status,
            "tools": list(self.tool_names),
            "calls": self.calls,
            "errors": self.errors,
            "error": self.last_error,
            "warning": self.spec.open_secret(),
        }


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

    def load_config(self, path: str | Path | None = None, *, replace: bool = False) -> list[ManagedMCPClient]:
        target = Path(path) if path is not None else self.config_path
        if target is None or not target.is_file():
            return []
        self.config_path = target
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{target} can't be read: {exc}") from None
        if not isinstance(raw, dict) or not isinstance(raw.get("mcpServers", {}), dict):
            raise ValueError(f'{target} must look like {{"mcpServers": {{...}}}}')
        specs: list[MCPServerSpec] = []
        for name, entry in (raw.get("mcpServers") or {}).items():
            if not isinstance(entry, dict):
                raise ValueError(f"MCP server {name!r} in {target} must be a JSON object")
            if entry.get("disabled"):
                continue
            entry = expand_env(entry)
            try:
                raw_ct = entry.get("connectTimeout", DEFAULT_CONNECT_TIMEOUT)
                raw_tt = entry.get("timeout", DEFAULT_CALL_TIMEOUT)
                c_timeout = float(DEFAULT_CONNECT_TIMEOUT if raw_ct is None else raw_ct)
                t_timeout = float(DEFAULT_CALL_TIMEOUT if raw_tt is None else raw_tt)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"MCP server {name!r} in {target} has invalid timeout: {exc}") from None
            if entry.get("command"):
                raw_args = entry.get("args")
                if raw_args is not None and not isinstance(raw_args, list):
                    raise ValueError(f"MCP server {name!r} in {target}: 'args' must be a list of strings")
                specs.append(MCPServerSpec(
                    name=name, kind="stdio",
                    target=" ".join([str(entry["command"]), *[str(a) for a in (raw_args or [])]]),
                    command=str(entry["command"]), args=[str(a) for a in (raw_args or [])],
                    env=entry.get("env") if isinstance(entry.get("env"), dict) else None,
                    cwd=entry.get("cwd"), connect_timeout=c_timeout, call_timeout=t_timeout,
                ))
            elif entry.get("url"):
                specs.append(MCPServerSpec(
                    name=name, kind="http", target=str(entry["url"]), url=str(entry["url"]),
                    headers=entry.get("headers") if isinstance(entry.get("headers"), dict) else None,
                    connect_timeout=c_timeout, call_timeout=t_timeout,
                ))
            else:
                raise ValueError(f"MCP server {name!r} in {target} needs a 'command' or a 'url'")
        return [self.register(spec, replace=replace) for spec in specs]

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
        """Re-read .agent/mcp.json (preserving global MCP servers) and reconnect live."""
        from swarm import paths as _paths

        target = Path(path) if path is not None else self.config_path
        # Validate new config upfront before tearing down active servers
        probe = MCPManager()
        for gpath in _paths.global_mcp_paths():
            if gpath.is_file():
                try:
                    probe.load_config(gpath)
                except ValueError:
                    pass
        if target is not None and target.is_file() and _may_use(target):
            probe.load_config(target, replace=True)

        await self.close_all()
        self.clients.clear()
        self._routes.clear()
        for client in probe.clients.values():
            self.register(client.spec, replace=True)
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
            for raw_name, tool in raw_tools.items():
                prefixed = f"{server_name}_{raw_name}"
                new_routes[prefixed] = (server_name, raw_name, tool)
                out[prefixed] = replace(
                    tool,
                    toolset=self,
                    tool_def=replace(tool.tool_def, name=prefixed),
                )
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
