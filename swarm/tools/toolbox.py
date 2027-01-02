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

import asyncio
import functools
import json
import os
import sys
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset

from swarm.tools import browser as _browser
from swarm.tools import git_http
from swarm.tools import local as _local
from swarm.tools import repo_map as _repo_map
from swarm.tools import search
from swarm.tools import web_tools as _web_tools
from swarm.tools.mcp_client import (_may_use,
    DEFAULT_CALL_TIMEOUT,
    DEFAULT_CONNECT_TIMEOUT,
    MCPManager,
    MCPServerSpec,
    normalize_server_name,
)

MCP_CONFIG = Path.cwd() / ".agent" / "mcp.json"
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


# ------------------------------------------------------------ local tools ---
# Thin typed wrappers: Pydantic AI builds each tool's JSON schema from the
# signature and the docstring, so these are what the model reads.

def bash(command: str, timeout: int = 180, shell: Literal["auto", "bash", "cmd"] = "auto") -> str:
    """Run a shell command and return its output. On Windows, Unix-style commands go to Git Bash and the rest to cmd.exe.

    If the command exceeds `timeout` seconds, it is automatically promoted to a background task
    and returns a task_id you can inspect with `bash_status` or stop with `bash_kill`.

    Args:
        command: The command line to run.
        timeout: Seconds to wait in foreground before moving to background (default 180).
        shell: Windows only: "bash" or "cmd" when the automatic choice was wrong.
    """
    return _local.bash(command, timeout=timeout, shell=shell)


def powershell(script: str = "", timeout: int = 180, command: str = "") -> str:
    """Run a PowerShell script with UTF-8 output: for Windows itself (services, registry, permissions, processes, .ps1).
    Use `bash` for git, tests, builds and Unix-style commands.

    Args:
        script: PowerShell script or command to execute.
        timeout: Maximum seconds before moving to background (default 180).
        command: Alias for `script`.
    """
    return _local.powershell(script=script, timeout=timeout, command=command)


def bash_background(command: str, name: str = "") -> str:
    """Start a long-running shell command in the background (dev server, watcher, relay).

    Args:
        command: Shell command to start in the background.
        name: Optional short label, e.g. "api" or "relay".
    """
    return _local.bash_background(command, name)


async def bash_status(task_id: str, tail_lines: int = 40, wait: int = 0) -> str:
    """Check if a background task is running or exited and read its latest output lines.

    Args:
        task_id: Task ID returned by bash_background (e.g. "bg-1-api").
        tail_lines: Number of recent output lines to show (default 40).
        wait: Seconds to wait for it to end, at most 300. For tests and builds: one call with wait=120 instead of asking again and again.
    """
    await _local.wait_for_news(task_id, wait)
    return _local.bash_status(task_id, tail_lines)


def bash_input(task_id: str, text: str) -> str:
    """Send input text to a running background process's stdin (include '\\n' for Enter).

    Args:
        task_id: Task ID returned by bash_background.
        text: Text to write to stdin.
    """
    return _local.bash_input(task_id, text)


def bash_kill(task_id: str) -> str:
    """Terminate a background task and its entire child process tree.

    Args:
        task_id: Task ID returned by bash_background.
    """
    return _local.bash_kill(task_id)


def bash_list() -> str:
    """List all active and recently finished background tasks in this session."""
    return _local.bash_list()


def env_check(binaries: list[str] | None = None) -> str:
    """Inspect OS, Python, workspace root, and installed CLI tools (git, uv, node, rg, docker, gh...).

    Args:
        binaries: Optional list of binary names to check; defaults to common dev tools.
    """
    return _local.env_check(binaries)


def list_dir(path: str = ".", depth: int = 2, show_hidden: bool = False) -> str:
    """Show a clean directory tree with file sizes (skips .git, .venv, node_modules, caches).

    Args:
        path: Folder to inspect (default '.').
        depth: Max nesting depth from 1 to 5 (default 2).
        show_hidden: Include dot-files/dot-folders if True.
    """
    return _local.list_dir(path, depth, show_hidden)


def repo_map(path: str = ".", max_files: int = 60, max_chars: int = 12_000) -> str:
    """Fast AST/symbol map of classes, functions, methods, and signatures across the workspace.

    Use this before reading multiple files to understand the architecture in one compact call.

    Args:
        path: File or subfolder to map (default '.').
        max_files: Maximum source files to include (default 60).
        max_chars: Maximum output length in characters (default 12000).
    """
    return _repo_map.repo_map(path, max_files, max_chars)


def file_info(path: str) -> str:
    """Get a file's size, line count, binary/text status, and mtime before reading it.

    Args:
        path: Path to the file or folder.
    """
    return _local.file_info(path)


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


def multi_edit(path: str, edits: list[dict]) -> str:
    """Apply multiple exact {old, new} replacements to one file atomically (all or nothing).

    Args:
        path: Path of the file to edit.
        edits: List of dicts, each with 'old', 'new', and optional 'allow_multi_edit'.
    """
    return _local.multi_edit(path, edits)


def move_path(src: str, dst: str) -> str:
    """Move or rename a file or folder inside the workspace.

    Args:
        src: Existing relative or workspace path.
        dst: Destination path inside the workspace.
    """
    return _local.move_path(src, dst)


def delete_path(path: str, recursive: bool = False) -> str:
    """Safely delete a file or folder strictly inside the workspace root.

    Args:
        path: File or folder to delete.
        recursive: Must be True to delete a non-empty folder.
    """
    return _local.delete_path(path, recursive)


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


def git_status(path: str = "") -> str:
    """Show git branch, ahead/behind, and concise modified/untracked file status."""
    return git_http.git_status(path)


def git_diff(path: str = "", staged: bool = False, base: str = "", max_lines: int = 300) -> str:
    """Show a unified git diff (working tree, staged, or vs a branch/ref like 'main').

    Args:
        path: Optional file or folder to scope the diff.
        staged: True to show staged (--cached) changes.
        base: Optional base ref/branch to diff against (e.g. "main" or "swax/coder").
        max_lines: Cap returned diff lines (default 300).
    """
    return git_http.git_diff(path, staged, base, max_lines)


def git_log(limit: int = 15, path: str = "") -> str:
    """Show compact recent git commits (hash, date, author, subject).

    Args:
        limit: Number of commits to return (default 15).
        path: Optional file or folder filter.
    """
    return git_http.git_log(limit, path)


def http_request(url: str, method: str = "GET", headers: dict[str, str] | None = None,
                 body: str | None = None, timeout: int = 15) -> str:
    """Send an HTTP/HTTPS request (probe local dev servers or fetch endpoints cleanly).

    Args:
        url: Full http:// or https:// URL.
        method: HTTP verb (GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS).
        headers: Optional request headers dict.
        body: Optional request body string (JSON auto-detected for Content-Type).
        timeout: Timeout in seconds (default 15).
    """
    return _local.who_answers(url, git_http.http_request(url, method, headers, body, timeout))


def _as_list(steps: Any) -> Any:
    """Some models write the steps as one text: click "A" | type "B" = x, or [wait 500, click "A"]. The user is asked about the list, so it is taken apart here."""
    if not isinstance(steps, str):
        return steps
    text = steps.strip()
    if text.startswith("["):
        try:
            return json.loads(text)
        except ValueError:
            text = text.removeprefix("[").removesuffix("]")
    parts = re.split(r"""\s+\|\s+|\n|,\s*(?=["']?(?:click|type|press|wait|expect|goto)\b)""", text)
    return [_browser.bare(s) for s in (p.strip().rstrip(",") for p in parts) if s]


def open_page(url: str, steps: Annotated[list[str] | None, BeforeValidator(_as_list)] = None, width: int = 1280) -> str:
    """Open a page of the app you are building in a real, hidden browser and use it like a person: click, type, read.

    Use it to try what you built, before you say it works. It returns what the page shows, errors in the page, requests that failed,
    what each click changed and sent, and clicks that did nothing (a dead button). The steps of one call follow each other in the same page, so a login stays;
    the next call begins again without it. It is not for the internet (web_search, web_fetch) and not a way into the user's own browser. A line with ⚠ or FAILED is a finding about the app: look for its cause in the code.

    Args:
        url: http://127.0.0.1:PORT/... of the running app (start it with bash_background first), or an .html file of the project.
        steps: What to do, in order: click "Save" | type "Username" = admin (also picks from a list) | press Enter | expect "Saved" | expect not "Error" | goto /users | wait 500.
            Things are named by the text or label that a person sees, or by a selector such as #save.
        width: Width of the window. 390 shows it as on a phone.
    """
    return _local.who_answers(url, _browser.open_page(url, steps, width))


def web_search(query: str, max_results: int = 5) -> str:
    """Search the web for documentation, APIs, or error solutions (Tavily/Brave/Exa if key set, else DuckDuckGo).

    Args:
        query: Concise search query. For what is newest or best, leave the year out or take it from `time:`, never from memory.
        max_results: Number of results to return (1-10, default 5).
    """
    return _web_tools.web_search(query, max_results)


def web_fetch(url: str, max_chars: int = 12_000, timeout: int = 15) -> str:
    """Fetch a web page and extract clean readable text (strips scripts/styles/HTML tags).

    Args:
        url: Full http:// or https:// URL to read.
        max_chars: Max characters to return (default 12000).
        timeout: Request timeout in seconds (default 15).
    """
    return _web_tools.web_fetch(url, max_chars, timeout)


def run_tests(target: str = "", failed_only: bool = False, fail_fast: bool = False,
              keyword: str = "", timeout: int = 180) -> str:
    """Run the project's test suite with auto-detected .venv/pytest (or npm/cargo/go) and structured failure tracebacks.

    Prefer this over raw `bash("pytest")` — it automatically finds the project's virtualenv pytest,
    runs with `--tb=short`, and returns exact `file:line` + `E   assert` diffs for every failure.

    Args:
        target: Optional test file or node ID (e.g. "tests/test_auth.py::test_login").
        failed_only: Re-run only tests that failed in the last run (`pytest --lf`).
        fail_fast: Stop on the first failure (`pytest -x`).
        keyword: Optional pytest `-k` expression to filter test names.
        timeout: Timeout in seconds (default 180).
    """
    from swarm.tools import test_runner as _test_runner
    return _test_runner.run_tests(
        target=target, failed_only=failed_only, fail_fast=fail_fast,
        keyword=keyword, timeout=timeout,
    )


def _where_it_is(exc: Exception) -> str:
    """For a file that is not there: the files of that name that are, as models get the folder wrong more often than the name."""
    if not isinstance(exc, FileNotFoundError) or not exc.filename:
        return ""
    from swarm import workspace
    name, root, found, until = Path(str(exc.filename)).name.lower(), workspace.current().root, [], time.monotonic() + 0.5
    for folder, folders, files in os.walk(root):
        folders[:] = sorted(f for f in folders if f not in search.SKIP_DIRS and not f.startswith("."))
        found += [(Path(folder) / f).relative_to(root).as_posix() for f in files if f.lower() == name]
        if len(found) > 3 or time.monotonic() > until:
            break
    return f". Use one that exists in this project: {', '.join(found[:3])}" if found else ""


def _safe(fn):
    """A failing local tool returns "Error: ..." for the model to read, instead of ending the run."""
    import inspect
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def arun(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:
                return f"Error: {type(exc).__name__}: {exc}{await asyncio.to_thread(_where_it_is, exc)}"
        return arun

    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            return f"Error: {type(exc).__name__}: {exc}{_where_it_is(exc)}"
    return run


LOCAL_TOOLS = [_safe(f) for f in (
    bash, powershell, bash_background, bash_status, bash_input, bash_kill, bash_list, env_check,
    list_dir, repo_map, file_info, read_file, write_file, str_replace, multi_edit, move_path, delete_path,
    grep, glob, git_status, git_diff, git_log, http_request, open_page, web_search, web_fetch, run_tests,
)]


# --------------------------------------------------------------- registry ---

@dataclass
class ToolSource:
    """One entry in the toolbox, for listing in the UI."""
    name: str
    kind: Literal["local", "stdio", "http"]
    target: str                      # what it runs or where it connects
    toolset: AbstractToolset
    tool_names: list[str] = field(default_factory=list)   # filled for local; MCP lists on connect


# the sets that swax adds itself (hub, teams, subagent, the terminal, VS Code, the network)
SWAX_SETS = frozenset({"ask", "computer", "computer-off", "agents", "team_lead", "teammate", "messaging", "subagent", "meaning", "swarm_board",
                       "artifacts", "channels", "shared_skills", "project_view"})


class Toolbox:
    """Owns every toolset the agent gets (in-process local tools + resilient MCPManager)."""

    def __init__(self, *, local: bool = True, mcp_config: str | Path | None = MCP_CONFIG,
                 enable_mcp: bool = True, load_global_mcp: bool = True):
        from swarm import paths as _paths

        self.sources: dict[str, ToolSource] = {}
        self._enable_mcp = enable_mcp
        self.mcp = MCPManager(config_path=mcp_config)
        if local:
            toolset = FunctionToolset(LOCAL_TOOLS, id="local")
            self.sources["local"] = ToolSource("local", "local", "built-in Python tools", toolset,
                                               [f.__name__ for f in LOCAL_TOOLS])
        if enable_mcp and mcp_config is not None:
            if load_global_mcp:
                for gpath in _paths.global_mcp_paths():
                    if gpath.is_file() and gpath.resolve() != Path(mcp_config).resolve():
                        self._load(gpath)
                self.mcp.config_path = Path(mcp_config)
            if Path(mcp_config).is_file() and _may_use(Path(mcp_config)):
                self._load(Path(mcp_config))

    def _load(self, path: Path) -> None:
        """A damaged list of servers must not keep swax from starting: it is left out, and said which file it is."""
        try:
            before = len(self.mcp.problems)
            self.mcp.load_config(path, replace=True, skip_bad=True)
            for why in self.mcp.problems[before:]:
                print(f"swax: left out: {why}", file=sys.stderr)
        except ValueError as exc:
            self.mcp.problems.append(str(exc))
            print(f"swax: its MCP servers are left out: {exc}", file=sys.stderr)

    # -- adding MCP servers (managed by self.mcp for fault isolation & hot-reload) --

    def add_stdio(self, name: str, command: str, args: list[str] | None = None, *,
                  env: dict[str, str] | None = None, cwd: str | None = None,
                  connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
                  call_timeout: float = DEFAULT_CALL_TIMEOUT) -> ToolSource:
        """A local MCP server: a child process that speaks MCP over stdin/stdout."""
        clean = normalize_server_name(name)
        if clean in self.sources:
            raise ValueError(f"a tool source named {clean!r} already exists")
        client = self.mcp.add_stdio(clean, command, args, env=env, cwd=cwd,
                                    connect_timeout=connect_timeout, call_timeout=call_timeout)
        self._enable_mcp = True
        return ToolSource(client.spec.name, "stdio", client.spec.hide(client.spec.target), self.mcp, client.tool_names)

    def add_http(self, name: str, url: str, *, headers: dict[str, str] | None = None,
                 connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
                 call_timeout: float = DEFAULT_CALL_TIMEOUT) -> ToolSource:
        """A remote MCP server over streamable HTTP (or SSE, if the URL ends in /sse)."""
        clean = normalize_server_name(name)
        if clean in self.sources:
            raise ValueError(f"a tool source named {clean!r} already exists")
        client = self.mcp.add_http(clean, url, headers=headers,
                                   connect_timeout=connect_timeout, call_timeout=call_timeout)
        self._enable_mcp = True
        return ToolSource(client.spec.name, "http", client.spec.hide(client.spec.target), self.mcp, client.tool_names)

    def load_config(self, path: str | Path = MCP_CONFIG) -> list[ToolSource]:
        """Add every server in an mcpServers JSON file. ${VAR} and ${VAR:-default} are expanded."""
        clients = self.mcp.load_config(path)
        self._enable_mcp = True
        return [ToolSource(c.spec.name, c.spec.kind, c.spec.hide(c.spec.target), self.mcp, c.tool_names) for c in clients]

    def remove(self, name: str) -> bool:
        if self.sources.pop(name, None) is not None:
            return True
        return self.mcp.clients.pop(name, None) is not None

    def add_toolset(self, name: str, toolset: AbstractToolset, tool_names: list[str]) -> ToolSource:
        """Built-in tools from inside swax (e.g. the agent tools), without a name prefix."""
        if name in self.sources or name in self.mcp.clients:
            raise ValueError(f"a tool source named {name!r} already exists")
        source = ToolSource(name, "local", "built-in", toolset, list(tool_names))
        self.sources[name] = source
        return source

    def added(self) -> set[str]:
        """The tools that a program gave to swax itself. A model with little room keeps them, see swarm/context/small.py."""
        own = {f.__name__ for f in LOCAL_TOOLS}
        return {t for s in self.sources.values() if s.name not in SWAX_SETS for t in s.tool_names if t not in own}

    # -- what the agent gets ------------------------------------------------

    def toolsets(self) -> list[AbstractToolset]:
        out = [s.toolset for s in self.sources.values()]
        if self._enable_mcp:
            out.append(self.mcp)
        return out

    def describe(self) -> list[dict]:
        """[{name, kind, target, tools, ...}] for /tools and /mcp listings."""
        rows = [{"name": s.name, "kind": s.kind, "target": s.target, "tools": list(s.tool_names)}
                for s in self.sources.values()]
        rows.extend(self.mcp.describe())
        return rows

    @staticmethod
    def kill_running(ws=None) -> bool:
        """Stop the session's running foreground shell command (used by /stop)."""
        return _local.kill_running(ws)

    @staticmethod
    def kill_all_background(ws=None) -> int:
        """Stop every background shell process owned by this session (used on close)."""
        return _local.kill_all_background(ws)
