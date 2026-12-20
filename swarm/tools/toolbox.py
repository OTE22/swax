"""Toolbox: every tool the agent can call, kept apart from context engineering.

Three kinds of source, all ending up as Pydantic AI toolsets:

1. local    built-in Python tools (bash, read_file, write_file, str_replace, grep, glob)
2. stdio    local MCP servers, started as a child process  (command + args)
3. http     remote MCP servers, reached over streamable HTTP (url + headers)

MCP servers can be added in code (add_stdio / add_http) or listed in
.agent/mcp.json, which uses the same "mcpServers" shape as Claude Desktop,
Claude Code and Cursor:

    {"mcpServers": {
        "fs":   {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]},
        "docs": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
    }}

Every MCP server's tools get the server name as a prefix (fs_read_file), so
two servers can never clash with each other or with the local tools.

Context engineering (offloading big results, tracking files that were read,
skipping tools after /steer) is NOT done here: ContextEngineering applies it
to every tool call, local or MCP, through its tool hooks.
"""

from __future__ import annotations

import functools
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic_ai.toolsets import AbstractToolset, FunctionToolset, PrefixedToolset

from swarm.tools import local as _local
from swarm.tools import search

MCP_CONFIG = Path.cwd() / ".agent" / "mcp.json"
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


# ------------------------------------------------------------ local tools ---
# Thin typed wrappers: Pydantic AI builds each tool's JSON schema from the
# signature and the docstring, so these are what the model reads.

def bash(command: str) -> str:
    """Run a shell command and return its output. On Windows this is cmd.exe.

    Args:
        command: The command line to run. It is stopped after 180 seconds.
    """
    return _local.bash(command)


def read_file(file_path: str, offset: int | None = None, limit: int | None = None) -> str:
    """Read a text file. Without a limit, at most 2000 lines / 100 KB are returned. For big files, read only the lines you need.

    Args:
        file_path: Path of the file, relative to the working directory or absolute.
        offset: First line to read, starting at 1.
        limit: Number of lines to read.
    """
    return _local.read_file(file_path, offset, limit)


def write_file(file_path: str, content: str) -> str:
    """Create or overwrite a file with the given content. Folders are created if needed.

    Args:
        file_path: Path of the file to write.
        content: The full new content of the file.
    """
    return _local.write_file(file_path, content)


def str_replace(path: str, old: str, new: str, allow_multi_edit: bool = False) -> str:
    """Replace exact text in a file. `old` must match exactly once unless allow_multi_edit is true.

    Args:
        path: Path of the file to edit.
        old: The exact text to find, including whitespace.
        new: The text to put in its place.
        allow_multi_edit: Replace every occurrence instead of requiring exactly one.
    """
    return _local.str_replace(path, old, new, allow_multi_edit)


def grep(pattern: str, path: str = ".", glob: str = "", ignore_case: bool = False,
         files_only: bool = False, max_results: int = 100) -> str:
    """Search file contents with a regular expression. Use this instead of findstr.

    Args:
        pattern: Python regular expression to look for.
        path: Folder or file to search in.
        glob: Only search files matching this pattern, e.g. "*.py" or "**/*.md".
        ignore_case: Match without regard to case.
        files_only: Return only the names of matching files.
        max_results: Stop after this many matching lines.
    """
    return search.grep(pattern, path, glob, ignore_case, files_only, max_results)


def glob(pattern: str, path: str = ".", max_results: int = 100) -> str:
    """Find files by name pattern, newest first. Use this instead of dir /s.

    Args:
        pattern: Glob pattern such as "**/*.py" or "src/*.ts".
        path: Folder to search in.
        max_results: Return at most this many files.
    """
    return search.glob(pattern, path, max_results)


def _safe(fn):
    """A failing local tool returns "Error: ..." for the model to read, instead of ending the run."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}"
    return run


LOCAL_TOOLS = [_safe(f) for f in (bash, read_file, write_file, str_replace, grep, glob)]


# --------------------------------------------------------------- registry ---

@dataclass
class ToolSource:
    """One entry in the toolbox, for listing in the UI."""
    name: str
    kind: Literal["local", "stdio", "http"]
    target: str                      # what it runs or where it connects
    toolset: AbstractToolset
    tool_names: list[str] = field(default_factory=list)   # filled for local; MCP lists on connect


class Toolbox:
    """Owns every toolset the agent gets. Context engineering never lives here."""

    def __init__(self, *, local: bool = True, mcp_config: str | Path | None = MCP_CONFIG):
        self.sources: dict[str, ToolSource] = {}
        if local:
            toolset = FunctionToolset(LOCAL_TOOLS, id="local")
            self.sources["local"] = ToolSource("local", "local", "built-in Python tools", toolset,
                                               [f.__name__ for f in LOCAL_TOOLS])
        if mcp_config and Path(mcp_config).is_file():
            self.load_config(mcp_config)

    # -- adding MCP servers -------------------------------------------------

    def add_stdio(self, name: str, command: str, args: list[str] | None = None, *,
                  env: dict[str, str] | None = None, cwd: str | None = None) -> ToolSource:
        """A local MCP server: a child process that speaks MCP over stdin/stdout."""
        from fastmcp.client.transports import StdioTransport
        from pydantic_ai.mcp import MCPToolset

        transport = StdioTransport(command, list(args or []), env={**os.environ, **(env or {})}, cwd=cwd)
        target = " ".join([command, *(args or [])])
        return self._add(name, "stdio", target, MCPToolset(transport, id=f"mcp_{name}"))

    def add_http(self, name: str, url: str, *, headers: dict[str, str] | None = None) -> ToolSource:
        """A remote MCP server over streamable HTTP (or SSE, if the URL ends in /sse)."""
        from pydantic_ai.mcp import MCPToolset

        toolset = MCPToolset(url, id=f"mcp_{name}", headers=headers) if headers else MCPToolset(url, id=f"mcp_{name}")
        return self._add(name, "http", url, toolset)

    def load_config(self, path: str | Path = MCP_CONFIG) -> list[ToolSource]:
        """Add every server in an mcpServers JSON file. ${VAR} and ${VAR:-default} are expanded."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        added = []
        for name, entry in (raw.get("mcpServers") or {}).items():
            if entry.get("disabled"):
                continue
            entry = _expand_env(entry)
            if entry.get("command"):
                added.append(self.add_stdio(name, entry["command"], entry.get("args"),
                                            env=entry.get("env"), cwd=entry.get("cwd")))
            elif entry.get("url"):
                added.append(self.add_http(name, entry["url"], headers=entry.get("headers")))
            else:
                raise ValueError(f"MCP server {name!r} in {path} needs a 'command' or a 'url'")
        return added

    def remove(self, name: str) -> bool:
        return self.sources.pop(name, None) is not None

    def _add(self, name: str, kind, target: str, toolset: AbstractToolset) -> ToolSource:
        name = name.lower().replace("-", "_")
        if not _NAME.match(name):
            raise ValueError(f"MCP server name {name!r} must be lowercase letters, digits and _")
        if name in self.sources:
            raise ValueError(f"a tool source named {name!r} already exists")
        source = ToolSource(name, kind, target, PrefixedToolset(toolset, prefix=name))
        self.sources[name] = source
        return source

    def add_toolset(self, name: str, toolset: AbstractToolset, tool_names: list[str]) -> ToolSource:
        """Built-in tools from inside swax (e.g. the agent tools), without a name prefix."""
        if name in self.sources:
            raise ValueError(f"a tool source named {name!r} already exists")
        source = ToolSource(name, "local", "built-in", toolset, list(tool_names))
        self.sources[name] = source
        return source

    # -- what the agent gets ------------------------------------------------

    def toolsets(self) -> list[AbstractToolset]:
        return [s.toolset for s in self.sources.values()]

    def describe(self) -> list[dict]:
        """[{name, kind, target, tools}] for a /tools listing."""
        return [{"name": s.name, "kind": s.kind, "target": s.target, "tools": s.tool_names}
                for s in self.sources.values()]

    @staticmethod
    def kill_running(ws=None) -> bool:
        """Stop the session's running shell command (used by /stop)."""
        return _local.kill_running(ws)


_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _expand_env(value):
    if isinstance(value, str):
        def sub(m):
            if m.group(1) in os.environ:
                return os.environ[m.group(1)]
            if m.group(2) is not None:
                return m.group(2)
            raise ValueError(f"environment variable {m.group(1)} is not set")
        return _VAR.sub(sub, value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value
