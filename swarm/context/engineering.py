"""ContextEngineering: one Pydantic AI capability that decides what the model sees.

    agent = Agent(model, toolsets=toolbox.toolsets(), capabilities=[ce])

Where each job hooks into the Pydantic AI run loop:

    job                          hook                     when
    ---------------------------  -----------------------  -------------------------------------
    1 assemble   system prompt   get_instructions         built once, stable (cache friendly)
                 live block      before_model_request     every request, request-scoped part
    2 retrieve   skills          get_toolset              search_skills / read_skill tools
    3 filter     tool results    after_tool_execute       note_read + offload > 4 KB to scratch
    4 compress   L1 trim         process_history          >= trim_at of the budget, no model call
                 L2 summarize    compact_history          >= summarize_at, or /compact [focus]
    5 inject     steer           wrap_tool_execute        queued tools are skipped, then the text
                 btw / followup  AgentRun.enqueue         'asap' / 'when_idle'
    6 inspect    /context        breakdown()              any time

Every hook applies to every tool, local or MCP: the Toolbox only provides tools.

Steering is called from the UI thread while the run works in another thread.
AgentRun.enqueue / request_compaction / cancel are safe to call from there.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import AbstractCapability, CompactionRequest, CompactionResult
from pydantic_ai.framing import neutralize_tags, register_tag, render_history_as_data, second_model_prompt
from pydantic_ai.messages import (
    CompactionPart,
    EnqueuedMessagesEvent,
    InstructionCapabilityPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    OperatorSource,
    RetryPromptPart,
    SystemPromptPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RequestUsage

from swarm import machine, workspace
from swarm.context import scratch, skills
from swarm.context.todos import Todo, TodoList
from swarm.tools import computer as _computer
from swarm.tools.ask import FAILED, TOO_MANY, TOOL as ASK_USER, Circles

FILE_TOOLS = {"read_file": "file_path", "write_file": "file_path", "str_replace": "path", "multi_edit": "path"}
LOCAL_TOOLS = {
    "bash", "powershell", "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list", "env_check",
    "list_dir", "repo_map", "file_info", "read_file", "write_file", "str_replace", "multi_edit", "move_path", "delete_path",
    "grep", "glob", "search_meaning", "git_status", "git_diff", "git_log", "http_request", "web_search", "web_fetch", "run_tests",
    "read_skill", "search_skills", "write_todos", "send_message", "list_peers", "task",
    "spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent", "swarm_run", "merge_agent",
    "board_read", "board_add_task", "board_claim_task", "board_complete_task", "board_post_finding",
}
EXPLORE_STREAK_TOOLS = {"grep", "glob", "list_dir", "repo_map", "file_info", "read_file"}
PARALLEL_SAFE_TOOLS = frozenset({
    "read_file", "grep", "glob", "search_meaning", "list_dir", "file_info",
    "git_status", "git_diff", "git_log", "repo_map",
    "web_search", "web_fetch", "env_check",
    "read_skill", "search_skills", "list_peers",
    "board_read", "bash_list", "bash_status",
})
SUBAGENT_PRESSURE_AT = 0.45
SUBAGENT_STREAK_AT = 3
MAX_PATH_CHARS = 260        # longer strings are content, not a path
MAX_COMMAND_WORDS = 60      # a shell command is checked for file names up to this many words
MAX_COPY_BYTES = 200_000    # files the agent sees are kept as text up to this size, to diff later
DIFF_LINES_PER_FILE = 40    # outside-change diffs are cut at this many lines per file
DIFF_LINES_TOTAL = 120      # ... and this many in one notice
MAX_GIT_ENTRIES = 200       # git status entries looked at before each request
GIT_TIMEOUT = 3             # seconds
TRIM_MIN_CHARS = 400        # smaller tool results are not worth a stub
TRIM_NAMES_CHARS = 1500     # of such a text, the names it defines are kept, up to this many characters
TRIM_ARG_CHARS = 1000       # write_file content / str_replace text longer than this is trimmed
MIN_SUMMARY_GAIN = 1500     # automatic: don't summarize fewer tokens than this (or 10% of a small budget)
SUMMARY_PART = 600_000      # characters read for a summary at once, if the model can; more goes in several parts
SUMMARY_PART_UNKNOWN = 120_000   # ... by a separate summary model of unknown size
SUMMARY_PIECE = 4_000       # of one message part, for a summary
MIN_FORCED_GAIN = 200       # /compact: a smaller gain is still worth it
STUB_PREFIX = "[Trimmed"
LONG_PROMPT = 0.3           # a message from the user bigger than this part of the budget goes to a file
MIN_LONG_PROMPT = 12_000    # characters; shorter ones always stay whole
CURRENT_TASK = "\n\n## Current task (the user's prompt, word for word)\n"
STEER_NOTE = ("[The user sent this while you were working. Tool calls that had "
              "not run yet were skipped; run again only the ones still needed.]\n")
BTW_NOTE = "[Extra information from the user while you were working. Use it and keep going with the task.]\n"
SKIPPED = ("[Skipped: the user sent a new instruction before this tool ran. "
           "Read it and decide whether this call is still needed.]")
_OFFLOAD_NOTE = re.compile(r"^\[Large output \(([\d.]+) KB, \d+ lines\) saved in full to (\S+?)\.")
TRANSCRIPT_TAG = register_tag("session_transcript")


# ------------------------------------------------------------------ parts ---

@dataclass(kw_only=True)
class LiveContextPart(InstructionCapabilityPart, namespace="swarm", name="live_context"):
    """Time, branch, context use, stale files, the todo list, top of plan.md. Seen by one request only."""


@dataclass(kw_only=True)
class OutsideChangesPart(InstructionCapabilityPart, namespace="swarm", name="outside_changes"):
    """Files someone else changed since the last step, with diffs. Stays in the history, sent once."""


# ---------------------------------------------------------------- summary ---

class Summary(BaseModel):
    """What the summarizer must return. A missing section fails validation and is retried."""
    task: str = Field(description="The user's goals and requests, quoting exact requirements, names and constraints.")
    done: list[str] = Field(description="What the agent did, and the results.")
    key_facts: list[str] = Field(description="File paths, function names, values, commands that worked, "
                                             "decisions, errors and how they were fixed.")
    files_changed: list[str] = Field(default_factory=list, description="Each file created or edited, and how.")
    next_steps: list[str] = Field(default_factory=list, description="Open problems and what to do next.")

    def markdown(self) -> str:
        def block(title, items):
            return f"## {title}\n" + ("\n".join(f"- {i}" for i in items) if items else "- (none)")
        return "\n\n".join([f"## Task\n{self.task}", block("Done so far", self.done),
                            block("Key facts", self.key_facts), block("Files changed", self.files_changed),
                            block("Open problems and next steps", self.next_steps)])


SUMMARY_INSTRUCTIONS = """You compress the history of a coding agent's session so it can keep working with less context.
You get the earlier part of the session as a transcript. Keep every detail the agent needs to continue
the work without the original messages: exact names, paths, values, errors and decisions. Drop chatter.
Long tool outputs are shortened in this transcript only: the agent saw them in full, so don't report them as cut off.
Stay under 500 words in total."""


# ------------------------------------------------------------- components ---

def part_text(part) -> str:
    """The text of one message part, as the model would read it."""
    if isinstance(part, ToolCallPart):
        args = part.args if isinstance(part.args, str) else json.dumps(part.args or {}, ensure_ascii=False)
        return part.tool_name + args
    content = getattr(part, "content", None)
    if content is None:
        return ""
    return content if isinstance(content, str) else _as_text(content)


def _as_text(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _plain_args(args: Any) -> Any:
    """Tool arguments for events: validated models (a Todo) become plain JSON values."""
    from pydantic_core import to_jsonable_python
    return to_jsonable_python(args, fallback=str)


def _mtime(path: str) -> float | None:
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return None


def grep_files(result: str) -> list[str]:
    """File names in grep's output: the unindented lines after the header, without '  (N matches)'."""
    lines = result.splitlines()[1:]
    return [re.sub(r"\s+\(\d+ match(es)?\)$", "", line).strip()
            for line in lines if line.strip() and not line[0].isspace() and not line.startswith("…")]


def _is_file(text: str) -> bool:
    """A short one-line string naming an existing file (relative to the session root or absolute)."""
    if not text or len(text) > MAX_PATH_CHARS or "\n" in text:
        return False
    try:
        return workspace.current().path(text).is_file()
    except (OSError, ValueError):
        return False


def arg_paths(args, depth: int = 0) -> list[str]:
    """Every string in a tool call's arguments, at any key and nested up to 3 levels, that names a file.

    MCP servers name their path arguments freely (path, uri, target_file, source...), so the
    values are checked instead of the keys. File content is long or multi-line, so it is skipped.
    """
    if depth > 3:
        return []
    values = args.values() if isinstance(args, dict) else args if isinstance(args, list) else [args]
    out = []
    for value in values:
        if isinstance(value, str):
            path = value[7:] if value.startswith("file://") else value
            if _is_file(path):
                out.append(path)
        elif isinstance(value, (dict, list)):
            out += arg_paths(value, depth + 1)
    return out


_WORD = re.compile(r'"([^"]+)"|\'([^\']+)\'|([^\s|&<>;()"\']+)')


def command_paths(command: str) -> list[str]:
    """Files named in a shell command: type a.py, python run.py > out.txt, findstr x "my notes.txt"."""
    words = [next(g for g in m.groups() if g) for m in _WORD.finditer(command or "")][:MAX_COMMAND_WORDS]
    return [w for w in words if _is_file(w)]


def counted_parts(message: ModelMessage):
    """Parts that reach the model. Old live blocks are request-scoped, so they no longer count."""
    return [p for p in message.parts if not isinstance(p, LiveContextPart)]


def chars(messages) -> int:
    return sum(len(part_text(p)) for m in messages for p in counted_parts(m))


@dataclass
class Meter:
    """Tokens from characters, calibrated by the input_tokens the API reported last."""
    chars_per_token: float = 3.6
    fixed_chars: int = 0                 # system prompt + tool definitions, sent with every request
    prompt_chars: int = 0
    tool_chars: int = 0
    last_input_tokens: int | None = None

    def calibrate(self, messages: list[ModelMessage]) -> None:
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            if isinstance(msg, ModelResponse):
                tokens = msg.usage.input_tokens if msg.usage else 0
                if tokens:
                    self.last_input_tokens = tokens
                    ratio = (self.fixed_chars + chars(messages[:i])) / tokens
                    self.chars_per_token = min(6.0, max(2.0, ratio))
                return

    def tokens(self, messages, *, with_fixed: bool = True) -> int:
        return int((chars(messages) + (self.fixed_chars if with_fixed else 0)) / self.chars_per_token)


@dataclass
class Freshness:
    """Files the agent has seen, and what changed in the work tree without the agent.

    seen      path -> mtime when the agent last knew the whole file (or its own edit)
    copies    path -> the text as the agent last saw it, to diff an outside edit against
    known     path -> mtime of every dirty or untracked git file at the last check
    head      the commit HEAD pointed at, at the last check
    """
    seen: dict[str, float] = field(default_factory=dict)
    copies: dict[str, str] = field(default_factory=dict)
    known: dict[str, float | None] | None = None      # None until the first check
    head: str = ""
    root: str | None = None                           # git top level; "" = not a repo
    reported: dict[str, float | None] = field(default_factory=dict)   # path -> mtime already reported
    _branch: tuple[float, str] = (0.0, "")

    def note(self, path: str) -> None:
        """The agent now knows this file as it is: remember its modification time and text."""
        try:
            full = workspace.current().path(path).resolve()
            stat = full.stat()
        except OSError:
            return
        self.seen[str(full)] = stat.st_mtime
        if self.known is not None and str(full) in self.known:
            self.known[str(full)] = stat.st_mtime
        text = _read_copy(full, stat.st_size)
        if text is None:
            self.copies.pop(str(full), None)
        else:
            self.copies[str(full)] = text

    def note_new(self, path: str) -> None:
        """The agent saw part of this file (a grep match): track it, but never hide an older change."""
        try:
            full = workspace.current().path(path).resolve()
        except OSError:
            return
        if str(full) not in self.seen and full.is_file():
            self.note(str(full))

    def snapshot(self) -> dict[str, float | None]:
        """Modification times of the tracked files right now (None = missing)."""
        return {path: _mtime(path) for path in self.seen}

    def absorb(self, before: dict[str, float | None]) -> None:
        """After a bash command: files it changed were changed by the agent, so they are not stale.

        A file that was already stale before the command stays stale. One the command deleted is dropped.
        New dirty git files the command made are taken in silently, so they aren't reported as outside edits.
        """
        for path, old in before.items():
            now = _mtime(path)
            if now == old:
                continue
            if now is None:
                self.seen.pop(path, None)
                self.copies.pop(path, None)
            elif old == self.seen.get(path):
                self.note(path)                      # it was fresh, the agent changed it
            else:
                self.seen[path] = now                # stale before: still unknown content
                self.copies.pop(path, None)
        if self.known is not None:
            entries, head = self._git_state()
            if entries is not None:
                for path in entries:
                    if path not in self.seen:
                        self.known[path] = _mtime(path)
                self.head = head or self.head

    def stale(self) -> list[str]:
        out = []
        for path, mtime in self.seen.items():
            try:
                if Path(path).stat().st_mtime != mtime:
                    out.append(scratch.rel(path))
            except OSError:
                out.append(scratch.rel(path) + " (deleted)")
        return out

    # ------------------------------------------------ outside changes ---

    def _git(self, *args: str) -> str | None:
        import subprocess
        try:
            r = subprocess.run(["git", *args], capture_output=True, timeout=GIT_TIMEOUT,
                               stdin=subprocess.DEVNULL, cwd=self.root or workspace.current().root)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None

    def _git_state(self) -> tuple[dict[str, str] | None, str]:
        """Dirty and untracked files (absolute path -> status code) and HEAD, from ONE git call.

        git status --porcelain=v2 --branch gives the commit and branch in its header, so no
        rev-parse or branch call is needed per request. Untracked folders come as one entry.
        Blocking: callers on the event loop run it in a thread (see before_model_request).
        """
        import time
        if self.root is None:
            top = self._git("rev-parse", "--show-toplevel")          # once per session
            self.root = str(Path(top.strip()).resolve()) if top else ""
        if not self.root:
            return None, ""
        out = self._git("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal")
        if out is None:
            return None, ""
        head, branch, entries = "", "", {}
        items = iter(out.split("\0"))
        for item in items:
            if item.startswith("# branch.oid "):
                head = item[13:].strip()
                head = "" if head == "(initial)" else head
            elif item.startswith("# branch.head "):
                branch = item[14:].strip()
            elif len(entries) >= MAX_GIT_ENTRIES or not item or item[0] == "#":
                continue
            elif item[0] == "1":
                fields = item.split(" ", 8)
                entries[self._abs(fields[8])] = fields[1].replace(".", " ")
            elif item[0] == "2":
                fields = item.split(" ", 9)
                entries[self._abs(fields[9])] = fields[1].replace(".", " ")
                next(items, None)                                    # the old name of a rename
            elif item[0] == "u":
                fields = item.split(" ", 10)
                entries[self._abs(fields[10])] = "UU"
            elif item[0] == "?":
                entries[self._abs(item[2:])] = "??"
        self._branch = (time.monotonic(), branch)
        return entries, head

    def _abs(self, rel: str) -> str:
        return str((Path(self.root) / rel.rstrip("/")).resolve())

    def check(self) -> str:
        """Everything changed outside the agent since the last check, as one notice ("" = nothing).

        git status finds changed files anywhere in the repo; the mtimes in `seen` tell the agent's own
        edits from someone else's; the stored copies give the exact diff. A change is reported once.
        """
        entries, head = self._git_state()
        first = self.known is None
        if first:
            self.known = {path: _mtime(path) for path in entries or {}}
            self.head = head
        lines: list[str] = []
        budget = [DIFF_LINES_TOTAL]
        if head and self.head and head != self.head:
            branch = self._branch[1]
            lines.append(f"HEAD moved: {self.head[:7]} -> {head[:7]}" + (f" (branch {branch})" if branch else ""))
        if head:
            self.head = head

        candidates: list[str] = [p for p, m in self.seen.items() if _mtime(p) != m]
        if not first:
            for path, code in (entries or {}).items():
                now = _mtime(path)
                if path in self.seen or now == self.known.get(path, "unset"):
                    continue
                candidates.append(path)
            for path in list(self.known):                         # dirty before, clean now (reverted)
                if entries is not None and path not in entries and path not in self.seen:
                    self.known.pop(path)
        for path in dict.fromkeys(candidates):
            now = _mtime(path)
            if path in self.reported and self.reported[path] == now:
                continue                                          # told already, nothing new since
            self.reported[path] = now
            line = self._describe(path, (entries or {}).get(path, ""), budget)
            if line:
                lines.append(line)
            if self.known is not None and entries is not None and path in entries:
                self.known[path] = _mtime(path)
        if not lines:
            return ""
        return "[Changed outside the agent since the last step]\n" + "\n".join(lines)

    def _describe(self, path: str, code: str, budget: list[int]) -> str:
        import difflib
        rel = scratch.rel(path)
        now = _mtime(path)
        if now is None:
            if path in self.seen:
                self.seen.pop(path)
                self.copies.pop(path, None)
                return f"{rel}: deleted"
            return f"{rel}: deleted" if code.strip() == "D" else ""
        when = datetime.fromtimestamp(now).strftime("%H:%M")
        if path in self.copies:
            try:
                new = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                new = None
            if new is not None:
                old = self.copies[path]
                diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1))[2:]
                added = sum(1 for d in diff if d.startswith("+"))
                removed = sum(1 for d in diff if d.startswith("-"))
                if not diff:
                    self.seen[path] = now                 # touched, same text
                    return ""
                shown = diff[:min(DIFF_LINES_PER_FILE, max(budget[0], 0))]
                budget[0] -= len(shown)
                head = f"{rel} (changed {when}, +{added} -{removed})"
                if len(shown) == len(diff):
                    self.seen[path] = now                 # the agent now knows the new text
                    self.copies[path] = new
                    return head + ":\n" + "\n".join("  " + d for d in shown)
                rest = f"\n  ... {len(diff) - len(shown)} more diff lines: read the file again"
                return head + (":\n" + "\n".join("  " + d for d in shown) if shown else "") + rest
        if path in self.seen:
            return f"{rel} (changed {when}): read it again before editing"
        if code == "??" and Path(path).is_dir():
            count = sum(1 for p in Path(path).rglob("*") if p.is_file())
            return f"{rel}/: new folder, {count} file{'s' if count != 1 else ''}"
        if code == "??":
            try:
                count = len(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())
                return f"{rel}: new file, {count} lines"
            except OSError:
                return f"{rel}: new file"
        stat = self._git("diff", "--numstat", "HEAD", "--", path) or ""
        parts = stat.split()
        if len(parts) >= 2 and parts[0].isdigit():
            return f"{rel} (changed {when}, +{parts[0]} -{parts[1]} vs HEAD)"
        return f"{rel} (changed {when})"

    def git_branch(self) -> str:
        """The branch from the last git status (each request runs one). Asks git only if that is old."""
        import time
        if self._branch[0] and time.monotonic() - self._branch[0] < 10:
            return self._branch[1]
        branch = (self._git("branch", "--show-current") or "").strip()
        self._branch = (time.monotonic(), branch or ("(detached)" if self._git("rev-parse", "HEAD") else ""))
        return self._branch[1]


def _read_copy(path: Path, size: int) -> str | None:
    if size > MAX_COPY_BYTES:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


@dataclass
class Inbox:
    """Steering state shared between the UI thread and the run."""
    lock: threading.Lock = field(default_factory=threading.Lock)
    run: Any = None                                  # the AgentRun while one is going
    accepting: bool = False                          # True from turn start until detach (buffers pre-attach steers)
    skip_tools: bool = False                         # set by steer, cleared at the next model request
    queued: dict[str, tuple[str, str]] = field(default_factory=dict)   # enqueue_id -> (kind, text)
    wrapped: dict[str, str] = field(default_factory=dict)              # enqueue_id -> text as sent to the model
    early: list[tuple[str, str, str, str]] = field(default_factory=list)  # (kind, text, wrapped, priority) before attach


# ------------------------------------------------------------- capability ---

def _why(error: Any) -> str:
    first = next((line.strip() for line in str(error).splitlines() if line.strip()), "")
    return f"The last {TOO_MANY} steps did not work. The last answer was: “{first[:220]}”."


def _step_name(call: Any, args: dict[str, Any]) -> str:
    said = _computer.shown(str(call.tool_call_id)) or next((str(v) for v in args.values() if isinstance(v, str) and v.strip()), "")
    return f"{call.tool_name.replace('_', ' ')} “{' '.join(said.split())[:160]}”" if said else call.tool_name.replace("_", " ")


@dataclass
class ContextEngineering(AbstractCapability[Any]):
    """Owns everything that decides what the model sees. See the module docstring for the map."""

    budget: int = 64_000
    trim_at: float = 0.60
    summarize_at: float = 0.80
    keep_steps: int = 3                       # tool results of the last N model steps are never trimmed
    summary_model: Any = None                 # None: summarize with the model serving the conversation
    summary_window: int | None = None         # of summary_model, if known
    base_prompt: str = ""                     # the agent's own rules, put before the generated sections
    listener: Callable[[str, dict], None] | None = None   # UI events: trimmed, compacted, offloaded, ...
    id: str | None = "context_engineering"
    sandboxed: bool = False                   # True for Swax Network consultant: zero git/repo/scratch leakage
    include_skills_tool: bool = True
    include_todos: bool = True                # False for ephemeral subagents: write_todos structurally withheld
    permissions: Any = None                   # optional swarm.security.permissions.PermissionPolicy
    guardrails: Any = None                    # optional swarm.security.guardrails.GuardrailEngine
    hooks: Any = None                         # optional swarm.hooks.HookManager
    status_provider: Callable[[], list[str]] | None = None   # live environment lines for live_block()
    offload_bytes: int = scratch.OFFLOAD_BYTES
    max_tool_chars: int = scratch.MAX_HARD_TOOL_CHARS

    meter: Meter = field(default_factory=Meter)
    freshness: Freshness = field(default_factory=Freshness)
    inbox: Inbox = field(default_factory=Inbox)
    todos: TodoList = field(default_factory=TodoList)
    last_report: dict = field(default_factory=dict)
    _explore_streak: int = 0
    _last_tokens: int = 0
    _instructions: str | None = None
    _guardrail_warnings: dict[str, list[str]] = field(default_factory=dict)
    circles: Circles | None = None            # only where a person can be asked
    problems: Callable[[str, float], Awaitable[str]] | None = None   # what the editor finds wrong in a file just edited
    _serial_locks: dict[int, asyncio.Lock] = field(default_factory=dict)

    def _serial_lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        lock = self._serial_locks.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            self._serial_locks[loop_id] = lock
        return lock

    @property
    def keep_tokens(self) -> int:
        return self.budget // 4

    def _emit(self, kind: str, data: dict) -> None:
        if self.listener:
            try:
                self.listener(kind, data)
            except Exception:
                pass

    # ======================================================== 1. ASSEMBLE ===

    def system_prompt(self) -> str:
        """Stable text: the agent's rules, project memory, task/todo protocol, scratchpad, and project skills."""
        from swarm.context import memory as _memory

        if self.sandboxed:
            return self.base_prompt.strip()
        mem_block = _memory.load_memory_prompt(workspace.current().root)
        if not self.include_todos:
            # Ephemeral subagent: compact focused prompt + project memory + skills only
            return "\n\n".join(filter(None, [
                self.base_prompt.strip(),
                mem_block,
                "Available skills:\n" + skills.skills_prompt() if self.include_skills_tool else "",
            ]))
        return "\n\n".join(filter(None, [
            self.base_prompt.strip(),
            mem_block,
            "## Task & Todo Management (`write_todos`)\n"
            "- For any multi-step, multi-file, debugging, or feature task (3+ steps), call `write_todos` FIRST to lay out the complete plan before making edits. Skip it only for trivial 1-step answers.\n"
            "- Always pass the FULL ordered list on every `write_todos` call (it replaces the entire list).\n"
            "- Keep EXACTLY ONE item `in_progress` at a time with a clear present-continuous `activeForm` (e.g. 'Fixing auth middleware') — the user sees it live in their status bar.\n"
            "- Mark each item `done` immediately once completed and verified, advancing the next item to `in_progress` in the same call; never batch updates at the end.\n"
            "- If the user sends `/steer`, `/btw`, or you discover new work or blockers, update `write_todos` immediately so the plan stays accurate.\n"
            "- Before finishing your final answer, ensure every task is `done` (or clearly state what remains blocked).\n"
            "- Keep actionable steps in `write_todos` and durable notes/decisions/key facts in `plan.md` — both are re-injected in `<live_context>` every request and survive context compaction.",
            "## Live Steering, Outside Edits & Skills\n"
            "- A `<live_context>` block is refreshed before every model request: trust it over older messages.\n"
            "- `[Changed outside the agent]` notes show exact diffs of files edited by the user or git outside your tools; re-read stale files before editing them.\n"
            "- If the user sends a `/steer` message mid-turn, previously queued tools are skipped — follow the new direction immediately and adjust your todos.\n"
            "- Before using any skill, call `read_skill` with its exact name and follow its instructions. If none of the project skills listed below fits, call `search_skills` with keywords first.",
            scratch.prompt_text(),
            "Available skills:\n" + skills.skills_prompt(),
        ]))

    def get_instructions(self):
        # A function, not the text: the agent is built once, but memory and SWAX.md can change between turns.
        # Read once a turn, so the start of the prompt stays the same (and cached) while the agent works.
        def current(ctx) -> str:
            if self._instructions is None:
                self._instructions = self.system_prompt()
            return self._instructions
        return current

    def live_block(self, context_line: str = "") -> str:
        """Fresh facts for this request only. Never in the system prompt, so the prefix stays cached."""
        lines = [f"time: {datetime.now():%Y-%m-%d %H:%M}"]
        if self.sandboxed:
            if context_line:
                lines.append(f"context: {context_line}")
            return neutralize_tags("\n".join(lines))
        if branch := self.freshness.git_branch():
            lines.append(f"git branch: {branch}")
        ws = workspace.current()
        env_bits: list[str] = []
        if ws.sandbox is not None:
            inside = f", commands run in the Linux container {ws.sandbox.docker_image} and see only its programs" \
                if ws.sandbox.in_container else ""
            env_bits.append(f"sandbox={ws.sandbox.active_backend} (net={ws.sandbox.network}{inside})")
        if self.permissions is not None:
            mode = self.permissions.mode
            env_bits.append(f"permissions={mode}" + (" [READ-ONLY]" if mode == "plan" else ""))
        if self.guardrails is not None and self.guardrails.config.profile != "off":
            gp = self.guardrails.config.profile
            env_bits.append(f"guardrails={gp}" + (" [TAINTED]" if self.guardrails.tainted else ""))
        if env_bits:
            lines.append("security: " + " · ".join(env_bits))
        if ws.bg_tasks:
            active_bg = [f"{t.task_id} ({'running' if t.running else f'exit {t.exit_code}'})"
                         for t in ws.bg_tasks.values()]
            lines.append("background tasks: " + ", ".join(active_bg[:6]))
        if self.status_provider is not None:
            try:
                for extra in self.status_provider():
                    if extra:
                        lines.append(extra)
            except Exception:
                pass
        if context_line:
            lines.append(f"context: {context_line}")
        if self.include_todos:
            pct = (self._last_tokens / self.budget) if self.budget else 0.0
            if pct >= SUBAGENT_PRESSURE_AT:
                lines.append(
                    f"subagent hint: context is at {pct:.0%} — delegate further repo search or test runs "
                    "to task(description) so only a short report enters this window."
                )
            elif self._explore_streak >= SUBAGENT_STREAK_AT:
                lines.append(
                    f"subagent hint: {self._explore_streak} consecutive search/read steps — consider delegating "
                    "the rest of the search to task(description) so only findings enter this history."
                )
        if stale := self.freshness.stale():
            lines.append("changed since you last read them (read again before editing): " + ", ".join(stale))
        if self.todos:
            done = sum(1 for t in self.todos.items if t.status == "done")
            total = len(self.todos.items)
            lines.append(f"todos ({done}/{total} done · update with write_todos):\n" + self.todos.prompt())
        if plan := scratch.plan_top():
            lines.append(f"notes ({scratch.rel(scratch.plan_file())}, top lines):\n{plan}")
        return neutralize_tags("\n".join(lines))

    def usage_line(self, tokens: int) -> str:
        pct = 100 * tokens / self.budget
        return (f"{tokens / 1000:.1f}k of {self.budget / 1000:.0f}k tokens ({pct:.0f}%). "
                f"Old tool outputs are trimmed at {self.trim_at:.0%}, history summarized at {self.summarize_at:.0%}.")

    def _mark_delivered(self, messages) -> None:
        """Drop queued /steer, /btw and /followup texts that are in the request being sent.

        Pydantic AI's EnqueuedMessagesEvent can reach capabilities several steps after the text
        was actually sent, so /pending and /stop would list messages the model already has.
        """
        with self.inbox.lock:
            if not self.inbox.queued:
                return
            sent = []
            for m in list(messages)[-3:]:
                for part in getattr(m, "parts", ()):
                    content = getattr(part, "content", None)
                    if isinstance(content, str):
                        sent.append(content)
                    elif isinstance(content, (list, tuple)):
                        sent.extend(c for c in content if isinstance(c, str))
            blob = "\n".join(sent)
            done = [i for i, w in self.inbox.wrapped.items() if i in self.inbox.queued and w and w[:300] in blob]
            items = [(i, self.inbox.queued.pop(i)) for i in done]
            for i in done:
                self.inbox.wrapped.pop(i, None)
        for _, (kind, text) in items:
            self._emit("delivered", {"kind": kind, "text": text})

    async def before_model_request(self, ctx: RunContext[Any], request_context):
        with self.inbox.lock:
            self.inbox.skip_tools = False      # the steer text is delivered with this request
        self._mark_delivered(request_context.messages)
        if not self.sandboxed:
            # git status and file reads block: run them off the loop that other sessions share.
            if notice := await asyncio.to_thread(self.freshness.check):
                ctx.enqueue(OutsideChangesPart(content=neutralize_tags(notice), source=OperatorSource()))
                self._emit("outside_changes", {"text": notice})
        tokens = self.meter.tokens(request_context.messages)
        self._last_tokens = tokens
        ctx.enqueue(LiveContextPart(content=self.live_block(self.usage_line(tokens)),
                                    source=OperatorSource(), scope="request"))
        self._emit("usage", {"tokens": tokens, "budget": self.budget})
        return request_context

    # ======================================================== 2. RETRIEVE ===

    def get_toolset(self):
        """Context tools: skills (just-in-time retrieval) and the todo list. Code search is in the Toolbox."""
        if self.sandboxed:
            return None
        tools: list[Any] = []
        if self.include_skills_tool:
            tools.extend([search_skills, read_skill])
        if self.include_todos:
            ce = self

            def write_todos(todos: list[Todo]) -> str:
                """Record the plan for a multi-step task. Send the whole list every time.
                Keep exactly one task in_progress and update it as you go.

                Args:
                    todos: Every task, in order, with its current status.
                """
                return ce.set_todos(todos)

            tools.append(write_todos)
        return FunctionToolset(tools, id="context") if tools else None

    def set_todos(self, todos: list[Todo]) -> str:
        text = self.todos.replace(todos)          # raises ModelRetry on two in_progress tasks
        self._emit("todos", self.todos.event())
        return text

    def clear_todos(self) -> None:
        self.todos = TodoList()
        self._emit("todos", self.todos.event())

    # ========================================================== 3. FILTER ===

    def process_tool_result(self, name: str, args: dict, result: Any, call_id: str = "") -> Any:
        """What of a tool result enters the history. Works the same for local and MCP tools."""
        if name in EXPLORE_STREAK_TOOLS:
            self._explore_streak += 1
        elif name != "write_todos":
            self._explore_streak = 0
        self.track_files(name, args, result)
        text = result if isinstance(result, str) else _as_text(result)
        self._emit("tool_result", {"tool": name, "args": _plain_args(args), "result": text, "id": call_id})   # the screen gets it all
        content, info = scratch.offload(
            name, text, offload_bytes=self.offload_bytes, max_hard_chars=self.max_tool_chars)
        if info is None:
            return result
        self._emit("offloaded", {"tool": name, **info})
        return content

    def track_files(self, name: str, args: dict, result: Any) -> None:
        """Remember every file the agent has now seen, so a later outside change shows in the live block.

        read_file / write_file / str_replace   the agent knows the whole file: record it as it is now
        MCP tools named *read* *write* *edit*  the same, for every argument that names a file
        grep, and other tools naming a file    the agent saw part of it: track it if it is new
        bash                                   in wrap_tool_execute: its own edits aren't stale, and
                                               files named in the command are tracked if new
        """
        if name.startswith("computer_") or isinstance(result, str) and result.startswith("Error"):
            return
        if name in FILE_TOOLS:
            self.freshness.note(str(args.get(FILE_TOOLS[name], "")))
            return
        if name == "move_path":
            src = str(workspace.current().path(str(args.get("src", ""))).resolve())
            self.freshness.seen.pop(src, None)
            self.freshness.copies.pop(src, None)
            self.freshness.note(str(args.get("dst", "")))
            return
        if name == "delete_path":
            target = str(workspace.current().path(str(args.get("path", ""))).resolve())
            self.freshness.seen.pop(target, None)
            self.freshness.copies.pop(target, None)
            return
        if name == "grep" and isinstance(result, str):
            for path in grep_files(result):
                self.freshness.note_new(path)
        if name in ("bash", "powershell"):
            return                              # wrap_tool_execute handles it, around the command
        whole = name not in LOCAL_TOOLS and any(word in name for word in ("read", "write", "edit"))
        for path in arg_paths(args):
            if whole:
                self.freshness.note(path)
            else:
                self.freshness.note_new(path)

    async def after_tool_execute(self, ctx, *, call, tool_def, args, result):
        if self.problems is not None and call.tool_name in ("write_file", "str_replace", "multi_edit") and isinstance(result, str) and not result.startswith(("[", *FAILED)):
            file = workspace.current().path(str(args.get(FILE_TOOLS[call.tool_name], ""))).resolve()
            try:
                result += await self.problems(str(file), file.stat().st_mtime)
            except OSError:
                pass
        if self.guardrails is not None:
            pre_warn = self._guardrail_warnings.pop(call.tool_call_id, [])
            result = self.guardrails.filter_post_tool(call.tool_name, result, pre_warnings=pre_warn)
        out = self.process_tool_result(call.tool_name, args, result, call.tool_call_id)
        if self.hooks is not None:
            path_arg = str(args.get("file_path") or args.get("path") or args.get("dst") or "")
            payload = {"tool": call.tool_name, "path": path_arg, "args": _plain_args(args)}
            await self.hooks.trigger("PostToolUse", payload)
            if call.tool_name in ("write_file", "str_replace", "multi_edit", "move_path", "delete_path"):
                await self.hooks.trigger("PostEdit", payload)
        return out

    # ========================================================== 5. INJECT ===
    # (before 4 because it shares the tool hook)

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        """Checkpoint 2: read-only tools run in parallel; mutating/unknown tools serialize so /steer skips cleanly."""
        if call.tool_name in PARALLEL_SAFE_TOOLS:
            return await self._out_of_circles(ctx, call=call, tool_def=tool_def, args=args, handler=handler)
        async with self._serial_lock():
            return await self._out_of_circles(ctx, call=call, tool_def=tool_def, args=args, handler=handler)

    async def _out_of_circles(self, ctx, *, call, **how):
        """The step, and the question to the user when the model seems to be stuck (tools/ask.py)."""
        circles = self.circles
        if circles is None or call.tool_name == ASK_USER:
            return await self._execute_tool_guarded(ctx, call=call, **how)
        if circles.stopped:
            return f"[{circles.over()}]"
        try:
            result = await self._execute_tool_guarded(ctx, call=call, **how)
        except Exception as exc:
            if not circles.failed(ctx.run_step) or not (told := await circles.help(_why(exc))):
                raise
            return f"Error: {exc}\n{told}"
        if not isinstance(result, str) or not result.startswith((*FAILED, "[Permission denied", SKIPPED)):
            circles.worked(ctx.run_step)
        elif result.startswith("[Guardrail blocked (doom_loop)"):
            if told := await circles.help(f"I have done the same step again and again, and it does not help: {_step_name(call, how['args'])}."):
                self.guardrails.forget_repeats()
                return f"[Guardrail blocked (doom_loop): this step was not repeated.]\n{told}"
        elif result.startswith(FAILED) and circles.failed(ctx.run_step):
            told = await circles.help(_why(result))
            return f"{result}\n{told}" if told else result
        return result

    async def on_tool_validate_error(self, ctx, *, call, tool_def, args, error):
        self._tool_failed(call, args, error)
        if self.circles is not None:
            self.circles.failed(ctx.run_step)
        raise error

    def _tool_failed(self, call, args, error: Exception) -> None:
        self._emit("tool_failed", {"tool": call.tool_name, "id": call.tool_call_id, "error": str(error)[:2000],
                                   "args": _plain_args(args) if isinstance(args, dict) else {"raw": str(args)[:2000]}})

    async def _execute_tool_guarded(self, ctx, *, call, tool_def, args, handler):
        async def run_tool(args):
            try:
                return await handler(args)
            except Exception as exc:        # ModelRetry included: the model gets the message and tries again
                self._tool_failed(call, args, exc)
                raise

        who = {"id": call.tool_call_id, "args": _plain_args(args)}
        with self.inbox.lock:
            skip = self.inbox.skip_tools
        if skip:
            self._emit("skipped", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
            return SKIPPED
        if call.tool_name in ("bash", "powershell", "bash_background"):
            box = workspace.current().sandbox
            elsewhere = "" if box is not None and box.mode in ("docker", "gvisor", "microvm") else machine.right_terminal(
                call.tool_name, str(args.get("script") or args.get("command") or ""), str(args.get("shell") or "auto"))
            if elsewhere:                       # before the user is asked about a command that can't work
                self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
                return f"Error: nothing was run. {elsewhere}"
        reason = ""
        if self.permissions is not None:
            allowed, reason, assessment = await self.permissions.authorize(
                call.tool_name, args, workspace.current().root, call_id=call.tool_call_id or "")
            if not allowed:
                self._emit("perm_denied", {"tool": call.tool_name, "target": assessment.target, "reason": reason, **who})
                return f"[Permission denied: {reason}]"
        if self.guardrails is not None:
            await self.guardrails.offer_more_files(call.tool_name, args, self.permissions, seen=reason == "approved once")
            dec = self.guardrails.check_pre_tool(call.tool_name, args)
            if not dec.allowed:
                self._emit("guardrail_blocked", {"tool": call.tool_name, "layer": dec.layer, "reason": dec.reason, **who})
                return f"[Guardrail blocked ({dec.layer}): {dec.reason}]"
            if dec.warnings:
                self._guardrail_warnings[call.tool_call_id] = dec.warnings
        if self.hooks is not None:
            path_arg = str(args.get("file_path") or args.get("path") or args.get("dst") or "")
            h_results = await self.hooks.trigger("PreToolUse", {
                "tool": call.tool_name, "path": path_arg, "args": _plain_args(args),
            })
            for hr in h_results:
                if hr.blocked:
                    self._emit("hook_blocked", {"tool": call.tool_name, "command": hr.command, "output": hr.output, **who})
                    return f"[Blocked by PreToolUse hook: {hr.output or f'exit {hr.exit_code}'}]"
        if call.tool_name in ("bash", "powershell", "bash_background", "run_tests"):
            await machine.offer_docker(workspace.current().sandbox, self.permissions, self._emit)
        self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
        if call.tool_name not in ("bash", "powershell"):
            return await run_tool(args)
        before = self.freshness.snapshot()       # what bash/powershell itself changes is not an outside change
        try:
            return await run_tool(args)
        finally:
            await asyncio.to_thread(self.freshness.absorb, before)
            cmd_text = str(args.get("command") or args.get("script") or "")
            for path in command_paths(cmd_text):
                self.freshness.note_new(path)    # type a.py, python run.py > out.txt ...

    def begin_turn(self) -> None:
        """Mark a turn as starting so early /steer, /btw, /followup are buffered until attach(run)."""
        self._instructions = None
        if self.circles is not None:
            self.circles.new_turn()
        with self.inbox.lock:
            self.inbox.accepting = True

    def attach(self, run) -> None:
        """Call right after `async with agent.iter(...) as run:`. Flushes any early buffered messages."""
        with self.inbox.lock:
            self.inbox.run = run
            self.inbox.accepting = True
            self.inbox.skip_tools = False
            early = list(self.inbox.early)
            self.inbox.early.clear()
            for kind, text, wrapped, priority in early:
                enqueue_id = run.enqueue(wrapped, priority=priority)
                if enqueue_id:
                    self.inbox.queued[enqueue_id] = (kind, text)
                    self.inbox.wrapped[enqueue_id] = wrapped
                if kind == "steer":
                    self.inbox.skip_tools = True

    def detach(self) -> list[tuple[str, str]]:
        """Call when the run ends. Returns follow-ups that were never delivered, to start the next run with."""
        with self.inbox.lock:
            left = list(self.inbox.queued.values()) + [(k, t) for k, t, _, _ in self.inbox.early]
            self.inbox.run, self.inbox.accepting, self.inbox.skip_tools = None, False, False
            self.inbox.queued.clear()
            self.inbox.wrapped.clear()
            self.inbox.early.clear()
        return left

    @property
    def busy(self) -> bool:
        return self.inbox.run is not None or self.inbox.accepting

    def _enqueue(self, kind: str, text: str, wrapped: str, priority: str) -> bool:
        with self.inbox.lock:
            run = self.inbox.run
            if run is None:
                if not self.inbox.accepting:
                    return False
                self.inbox.early.append((kind, text, wrapped, priority))
                if kind == "steer":
                    self.inbox.skip_tools = True
                return True
            enqueue_id = run.enqueue(wrapped, priority=priority)
            if enqueue_id:
                self.inbox.queued[enqueue_id] = (kind, text)
                self.inbox.wrapped[enqueue_id] = wrapped
            if kind == "steer":
                self.inbox.skip_tools = True
        return True

    def steer(self, text: str) -> bool:
        """Change direction now: the tools not yet run are skipped, then the model reads this."""
        return self._enqueue("steer", text, STEER_NOTE + text, "asap")

    def btw(self, text: str) -> bool:
        """Extra information: nothing is skipped, the model reads it at the next request."""
        return self._enqueue("btw", text, BTW_NOTE + text, "asap")

    def followup(self, text: str) -> bool:
        """A new prompt for when the agent would otherwise give its final answer."""
        return self._enqueue("followup", text, text, "when_idle")

    def stop(self) -> bool:
        with self.inbox.lock:
            run = self.inbox.run
        if run is None:
            return False
        run.cancel()
        return True

    def pending(self) -> list[tuple[str, str]]:
        with self.inbox.lock:
            return list(self.inbox.queued.values()) + [(k, t) for k, t, _, _ in self.inbox.early]

    async def on_event(self, ctx, *, event) -> None:
        if isinstance(event, EnqueuedMessagesEvent):
            with self.inbox.lock:
                item = self.inbox.queued.pop(event.enqueue_id, None)
                self.inbox.wrapped.pop(event.enqueue_id, None)
            if item:
                self._emit("delivered", {"kind": item[0], "text": item[1]})

    def listens_to(self, event) -> bool:
        return isinstance(event, EnqueuedMessagesEvent)

    # ======================================================== 4. COMPRESS ===

    def tokens(self, messages) -> int:
        return self.meter.tokens(messages)

    async def process_history(self, ctx: RunContext[Any], messages: list[ModelMessage]) -> list[ModelMessage]:
        """Checkpoint 1, before every model call: measure, trim, and ask for a summary if still too big."""
        self._measure_fixed(ctx)
        self.meter.calibrate(messages)
        messages = self._save_long_prompts(ctx, messages)
        before = self.meter.tokens(messages)
        if before >= self.trim_at * self.budget:
            messages, trimmed = trim(messages, self.keep_steps)
            if trimmed:
                after = self.meter.tokens(messages)
                self._emit("trimmed", {"count": trimmed, "before": before, "after": after})
                before = after
        if before >= self.summarize_at * self.budget:
            ctx.request_compaction(reason="threshold")
        return messages

    def _save_long_prompts(self, ctx: RunContext[Any], messages: list[ModelMessage]) -> list[ModelMessage]:
        """A message bigger than the model can read goes to a file, like a long tool output. Sent whole, it
        would be cut by the provider or summarized away, and the agent would work on something else."""
        params = getattr(ctx, "model_request_parameters", None)
        if not any(tool.name == "read_file" for tool in getattr(params, "function_tools", None) or []):
            return messages                      # an agent that could not look it up
        limit = max(MIN_LONG_PROMPT, int(LONG_PROMPT * self.budget * self.meter.chars_per_token))

        def shorter(item):
            if not isinstance(item, str) or len(item) <= limit:
                return item
            text, files = scratch.save_prompt(item)
            self._emit("prompt_saved", {"chars": len(item), "files": files, "text": (
                f"Your message is very long ({len(item):,} characters), so it was saved in {' and '.join(files)}. "
                "The model gets its beginning and its end, and looks up the rest there.")})
            return text

        out = []
        for m in messages:
            if isinstance(m, ModelRequest):
                parts = []
                for p in m.parts:
                    if isinstance(p, UserPromptPart) and len(part_text(p)) > limit:
                        p = replace(p, content=shorter(p.content) if isinstance(p.content, str) else [shorter(i) for i in p.content])
                    parts.append(p)
                if any(a is not b for a, b in zip(parts, m.parts)):
                    m = replace(m, parts=parts)
            out.append(m)
        return out

    def _measure_fixed(self, ctx: RunContext[Any]) -> None:
        params = getattr(ctx, "model_request_parameters", None)
        from swarm.context.window import tool_chars as size

        tool_chars = sum(size(tool) for tool in getattr(params, "function_tools", None) or [])
        # Some tools bring rules of their own (ask_user, the computer), so the prompt is more than system_prompt().
        self.meter.prompt_chars = sum(len(p.content) for p in getattr(params, "instruction_parts", None) or []) or len(self.system_prompt())
        self.meter.tool_chars = tool_chars
        self.meter.fixed_chars = self.meter.prompt_chars + tool_chars

    async def compact_history(self, ctx: RunContext[Any], request: CompactionRequest) -> CompactionResult | None:
        """Level 2: the oldest messages become one summary; the recent ones stay word for word."""
        messages = request.messages
        force = request.reason in ("manual", "context_overflow")
        before = self.meter.tokens(messages)
        # The kept tail must stay exactly as given (Pydantic AI checks it), so no trimming here:
        # process_history trims it at the next request if it is still too big.
        # /compact keeps only the last step word for word; automatic compaction keeps keep_steps.
        cut = cut_index(messages, self.meter, keep_steps=1 if force else self.keep_steps,
                        keep_tokens=self.keep_tokens, force=force,
                        min_gain=MIN_FORCED_GAIN if force else max(MIN_FORCED_GAIN, min(MIN_SUMMARY_GAIN,
                                                                                         self.budget // 10)))
        report = {"before": before, "forced": force, "focus": request.focus, "summarized": 0}
        if cut is None:
            report["error"] = "nothing old enough to summarize"
            self.last_report = report
            self._emit("compacted", report)
            return None

        head, tail = messages[:cut], messages[cut:]
        self._emit("compacting", {"on": True})      # the model may need a while
        try:
            summary, usage = await self._summarize(head, request.focus, request.conversation_request.model)
        except Exception as exc:                 # rate limit, bad output: keep the history as it is
            report["error"] = f"{type(exc).__name__}: {exc}"
            self.last_report = report
            self._emit("compacted", report)
            return None
        finally:                                 # also when the user stopped it
            self._emit("compacting", {"on": False})

        if not current_task(tail):
            prompt = current_task(head)
            if prompt:
                summary += CURRENT_TASK + prompt
        lead = leading_system_parts(messages)
        part = CompactionPart(content=summary)
        result = [ModelRequest(parts=[*lead, part]), *tail]
        report.update(summarized=len(head), after=self.meter.tokens(result), summary=summary)
        self.last_report = report
        self._emit("compacted", report)
        return CompactionResult(messages=result, part=part, handler="swarm_summary", usage=usage,
                                kept_from=1, metadata={"summarized_messages": len(head)})

    async def _summarize(self, head, focus, conversation_model) -> tuple[str, RequestUsage]:
        """One summary of `head`. What is too long for the model that writes it is read in parts, each with the summary so far:
        with a window of a million tokens, or after a change to a smaller model, one request would lose most of the middle."""
        model = self.summary_model or conversation_model
        room, text, used = self._summary_room(), "", RequestUsage()
        parts = summary_parts(head, room)
        for i, part in enumerate(parts, 1):
            if len(parts) > 1:
                self._emit("compacting", {"on": True, "part": i, "parts": len(parts)})
            transcript = render_history_as_data(
                part, tag=TRANSCRIPT_TAG, max_chars=room, keep="head_and_tail", part_max_chars=SUMMARY_PIECE,
                include=lambda p: not isinstance(p, LiveContextPart))
            ask = (f"This is the summary of the session until here:\n\n{text}\n\nThis is how it went on. Write one summary of all of it, "
                   "and keep what still matters from the first one:\n\n" if text else "Summarize this session so far:\n\n")
            text, usage = await self._summary_of((f"Focus on: {focus}\n\n" if focus else "") + ask + transcript, model)
            used += usage
        return text, used

    def _summary_room(self) -> int:
        """Characters of transcript in one request for a summary."""
        if self.summary_model is not None and not self.summary_window:
            return SUMMARY_PART_UNKNOWN
        window = self.summary_window if self.summary_model is not None else self.budget
        return max(10_000, min(SUMMARY_PART, int(0.6 * window * self.meter.chars_per_token)))

    async def _summary_of(self, prompt: str, model: Any) -> tuple[str, RequestUsage]:
        with second_model_prompt():
            try:
                result = await Agent(model, output_type=Summary, instructions=SUMMARY_INSTRUCTIONS,
                                     retries=2).run(prompt)
                text = result.output.markdown()
            except Exception:                    # weak at structured output: ask for plain markdown
                result = await Agent(model, instructions=SUMMARY_INSTRUCTIONS + "\nUse the sections ## Task, "
                                     "## Done so far, ## Key facts, ## Files changed, ## Open problems and "
                                     "next steps.").run(prompt)
                text = str(result.output).strip()
        u = result.usage
        return text, RequestUsage(input_tokens=u.input_tokens, output_tokens=u.output_tokens)

    def compact(self, focus: str = "") -> bool:
        """/compact while the agent works: done before its next model request. False when idle."""
        with self.inbox.lock:
            run = self.inbox.run
        if run is None:
            return False
        run.request_compaction(reason="manual", focus=focus or None)
        return True

    async def compact_idle(self, agent: Agent, messages: list[ModelMessage], focus: str = "",
                           model: Any = None) -> list[ModelMessage]:
        """/compact between turns. Returns the new history (the old one if nothing was compacted)."""
        result = await agent.compact_history(messages, focus=focus or None, reason="manual", model=model)
        return result.all_messages()

    # ========================================================= 6. INSPECT ===

    def breakdown(self, messages: list[ModelMessage]) -> dict[str, int]:
        """Tokens per category, for /context. Tool schemas are known after the first model call."""
        prompt_chars = self.meter.prompt_chars or len(self.system_prompt())
        cats = {"system prompt": prompt_chars, "tool schemas": self.meter.tool_chars, "your prompts": 0,
                "agent replies + tool calls": 0, "tool results": 0, "trimmed stubs": 0, "summary": 0}
        for m in messages:
            for p in counted_parts(m):
                text = part_text(p)
                if isinstance(p, CompactionPart):
                    cats["summary"] += len(text)
                elif isinstance(p, (UserPromptPart, InstructionCapabilityPart, SystemPromptPart)):
                    cats["your prompts"] += len(text)
                elif isinstance(p, (ToolReturnPart, RetryPromptPart)):
                    cats["trimmed stubs" if text.startswith(STUB_PREFIX) else "tool results"] += len(text)
                else:
                    cats["agent replies + tool calls"] += len(text)
        return {k: int(v / self.meter.chars_per_token) for k, v in cats.items()}


# -------------------------------------------------------- skills as tools ---

def search_skills(query: str, limit: int = 10) -> str:
    """Find skills by keywords when none of the listed skills fits the task.

    Args:
        query: A few keywords describing the task, e.g. "pdf extract tables".
        limit: Maximum number of skills to return.
    """
    return skills.search_skills(query, limit)


def read_skill(name: str) -> str:
    """Read a skill's full instructions. Call this before using a skill.

    Args:
        name: The skill name, exactly as listed.
    """
    try:
        return skills.read_skill(name)
    except KeyError:
        return f"Error: Unknown skill: {name}. Find one with search_skills."
    except OSError as exc:
        return f"Error: {exc}"


# ------------------------------------------------------- history helpers ---

def leading_system_parts(messages) -> list:
    if messages and isinstance(messages[0], ModelRequest):
        lead = []
        for p in messages[0].parts:
            if not isinstance(p, SystemPromptPart):
                break
            lead.append(p)
        return lead
    return []


def current_task(messages) -> str:
    """The last prompt that gave the agent something to do, word for word: also out of an earlier summary, and
    not what the user only added while it worked."""
    for m in reversed(messages):
        for p in reversed(m.parts):
            if isinstance(p, UserPromptPart):
                items = [p.content] if isinstance(p.content, str) else p.content
                text = "\n".join(i for i in items if isinstance(i, str)).strip()
                if text and not text.startswith((STEER_NOTE, BTW_NOTE)):
                    return text
            elif isinstance(p, CompactionPart) and CURRENT_TASK in (p.content or ""):
                return p.content.split(CURRENT_TASK, 1)[1]
    return ""


def _stub(part: ToolReturnPart) -> str:
    text = part_text(part)
    if part.tool_name == "read_skill":
        return f"{STUB_PREFIX}: skill instructions from read_skill. Call read_skill again if you need them.]"
    m = _OFFLOAD_NOTE.match(text)
    if m:
        kb, path = m.groups()
    else:
        path, kb = scratch.save(part.tool_name, text), f"{len(text.encode('utf-8')) / 1024:.1f}"
    first = next((line for line in text.splitlines() if line.strip() and not line.startswith("[Large")), "")[:120]
    return (f"{STUB_PREFIX}: old {part.tool_name} output ({kb} KB) is saved in {path}. "
            f"grep it or read_file it if you need it again. It began: {first}]")


_DEFINES = re.compile(r"^[ \t]*(?:@\w+(?:\.\w+)*\(.*|(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:def|class|function|interface|func|fn|pub fn|struct|type)\s+\w.*"
                      r"|(?:export\s+)?const\s+\w+\s*=\s*(?:async\s*)?\(.*|create\s+table\s.*)$", re.M | re.I)


def _names_in(text: str) -> str:
    """The functions, classes, routes and tables of a trimmed file: without them the model calls what it never wrote."""
    out, room = [], TRIM_NAMES_CHARS
    for line in _DEFINES.findall(text):
        line = line.rstrip(" {:")[:140]
        room -= len(line) + 1
        if room < 0:
            out.append("…")
            break
        out.append(line)
    return "\nIt defines (read the file before you use more than these names):\n" + "\n".join(out) if out else ""


def _trim_args(part: ToolCallPart) -> ToolCallPart:
    if part.tool_name not in ("write_file", "str_replace"):
        return part
    args = part.args_as_dict() if hasattr(part, "args_as_dict") else (part.args or {})
    changed = False
    for key in ("content", "old", "new"):
        value = args.get(key)
        if isinstance(value, str) and len(value) > TRIM_ARG_CHARS:
            args[key] = value[:200] + f"\n… [{len(value)} characters trimmed from the history]" + _names_in(value)
            changed = True
    return replace(part, args=args) if changed else part


def trim(messages: list[ModelMessage], keep_steps: int) -> tuple[list[ModelMessage], int]:
    """Level 1: old tool results become stubs, old reasoning is dropped, big edit arguments are cut.

    The last `keep_steps` model responses, and the results that answer them, are left alone.
    Returns (new messages, number of tool results trimmed). Parts are replaced, never mutated.
    """
    responses = [i for i, m in enumerate(messages) if isinstance(m, ModelResponse)]
    if len(responses) <= keep_steps:
        return messages, 0
    cutoff = responses[-keep_steps] if keep_steps else len(messages)
    out, count = [], 0
    for i, msg in enumerate(messages):
        if i >= cutoff:
            out.append(msg)
        elif isinstance(msg, ModelRequest):
            parts = []
            for p in msg.parts:
                if (isinstance(p, ToolReturnPart) and len(part_text(p)) >= TRIM_MIN_CHARS
                        and not part_text(p).startswith(STUB_PREFIX)):
                    p = replace(p, content=_stub(p))
                    count += 1
                parts.append(p)
            out.append(replace(msg, parts=parts))
        else:
            parts = [_trim_args(p) if isinstance(p, ToolCallPart) else p
                     for p in msg.parts if not isinstance(p, ThinkingPart)]
            out.append(replace(msg, parts=parts or msg.parts))
    return out, count


def summary_parts(messages: list[ModelMessage], room: int) -> list[list[ModelMessage]]:
    """`messages` in parts that fit into `room` characters each, as they are written down for a summary."""
    parts, size = [[]], 0
    for m in messages:
        long = sum(min(SUMMARY_PIECE, len(part_text(p))) + 200 for p in m.parts if not isinstance(p, (LiveContextPart, ThinkingPart)))
        if parts[-1] and size + long > room:
            parts.append([])
            size = 0
        parts[-1].append(m)
        size += long
    return parts


def is_cut_point(messages, k: int) -> bool:
    """A cut before messages[k] never separates a tool call from its result."""
    msg = messages[k]
    if isinstance(msg, ModelResponse):
        return True
    return not any(isinstance(p, (ToolReturnPart, RetryPromptPart)) for p in msg.parts)


def cut_index(messages, meter: Meter, *, keep_steps: int, keep_tokens: int, force: bool,
              min_gain: int = MIN_SUMMARY_GAIN) -> int | None:
    """Where the kept tail starts, or None when summarizing would not help."""
    points = [k for k in range(1, len(messages)) if is_cut_point(messages, k)]
    if not points:
        return None
    if force:
        responses = [i for i, m in enumerate(messages) if isinstance(m, ModelResponse)]
        start = responses[-keep_steps] if len(responses) >= keep_steps else points[0]
        candidates = [k for k in points if k >= start] or [points[-1]]
    else:
        candidates = points
    cut = next((k for k in candidates if meter.tokens(messages[k:], with_fixed=False) <= keep_tokens),
               candidates[-1])
    gain = meter.tokens(messages[:cut], with_fixed=False)
    return cut if gain >= min_gain else None
