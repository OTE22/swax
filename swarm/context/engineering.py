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
import itertools
import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRequestNode, RunContext
from pydantic_ai.capabilities import AbstractCapability, CompactionRequest, CompactionResult
from pydantic_ai.exceptions import ModelRetry, OutputTokenLimitExceeded
from pydantic_ai.framing import neutralize_tags, register_tag, render_history_as_data, second_model_prompt
from pydantic_ai.messages import (
    CompactionPart,
    EnqueuedMessagesEvent,
    InstructionCapabilityPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    OperatorSource,
    RetryFeedbackPart,
    RetryInfo,
    RetryPromptPart,
    SystemPromptPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RequestUsage

from pydantic_graph import End

from swarm import machine, shared_files, workspace
from swarm.context import learned_memory as _learned_memory
from swarm.context import scratch, skills
from swarm.context import small as _small
from swarm.context import own_data, own_files
from swarm.context.edits import Edits
from swarm.bus import whole
from swarm.changes import ChangeTracker
from swarm.security.sandbox import extra_reach
from swarm.context.proof import Proof
from swarm.context.review import Review
from swarm.context.todos import Todo, TodoList
from swarm.context.tries import LEAVE
from swarm.security.permissions import WRITE_TOOLS
from swarm.tools import browser, computer as _computer
from swarm.tools.web_tools import OLD_YEAR_START, REFUSED_START, old_year, searched_for
from swarm.tools.ask import FAILED, SAID, TOO_MANY, TOOL as ASK_USER, Circles

FILE_TOOLS = {"read_file": "file_path", "write_file": "file_path", "str_replace": "path", "multi_edit": "path"}
LOCAL_TOOLS = {
    "bash", "powershell", "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list", "env_check",
    "list_dir", "repo_map", "file_info", "read_file", "write_file", "str_replace", "multi_edit", "move_path", "delete_path",
    "grep", "glob", "search_meaning", "git_status", "git_diff", "git_log", "http_request", "open_page", "web_search", "web_fetch", "run_tests",
    "read_skill", "search_skills", "write_todos", "send_message", "list_peers", "task",
    "spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent", "swarm_run", "merge_agent",
    "board_read", "board_add_task", "board_claim_task", "board_complete_task", "board_post_finding",
}
EXPLORE_STREAK_TOOLS = {"grep", "glob", "list_dir", "repo_map", "file_info", "read_file"}
CHANGE_ARGS = {"write_file": ("file_path",), "str_replace": ("path",), "multi_edit": ("path",),
               "delete_path": ("path",), "move_path": ("src", "dst")}     # which arguments name the files a tool changes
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
UNKNOWN = -1.0              # in Freshness.seen: somebody else changed the file, and the agent was not shown all of it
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
ASKED = "\n\n## All that the user asked, in order (their own words; … = shortened)\n"
WRITTEN = "\n\n## Files written, moved or deleted so far\n"
ASKED_FIRST, ASKED_EACH = 6_000, 500     # characters of the first request, which often says what to build, and of a later one
ASKED_ALL = 12_000          # ... of all together, or 4% of a small budget
WRITTEN_FILES = 60
THIN_FROM = 24_000          # a transcript this long can't be summed up in a few lines: weak models then tell only the last question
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


try:
    from pydantic_ai._framing import resembles_frame as _looks_like_a_frame        # the very check that refuses the request
except ImportError:
    def _looks_like_a_frame(text: str) -> bool:
        return re.search(r"(?i)[<\uff1c]\s*/?\s*(?:system|pyai\s*:|assistant_thinking)", _TAG_START.sub("<", text)) is not None


_TAG_START = re.compile(r"[<\uff1c\ufe64]|[&\uff06\ufe60](?:lt|#0*60(?![0-9])|#x0*3c(?![0-9a-f]));?", re.IGNORECASE)


def plain_tags(text: str) -> str:
    """For text in swax's own voice that quotes a plan, a file or a command. A `<system>` in it, also one written as
    `&lt;system>`, is refused by pydantic-ai, and then no request is sent at all. Only the lines that have one are changed."""
    text = neutralize_tags(text)
    if not _looks_like_a_frame(text):
        return text
    text = "\n".join(_TAG_START.sub("\u2039", line) if _looks_like_a_frame(line) else line for line in text.split("\n"))
    return _TAG_START.sub("\u2039", text) if _looks_like_a_frame(text) else text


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
The session may hold many tasks, one after the other: sum up all of them, from the first to the last, not only the latest.
Long tool outputs are shortened in this transcript only: the agent saw them in full, so don't report them as cut off."""


# ------------------------------------------------------------- components ---

def _content_text(value: Any) -> str:
    """Serialize part content for token sizing without dumping megabytes of raw BinaryContent image bytes."""
    if isinstance(value, str):
        return value
    if hasattr(value, "data") and isinstance(getattr(value, "data", None), (bytes, bytearray)):
        media = getattr(value, "media_type", "binary")
        return f"[binary:{media}]"
    if isinstance(value, (list, tuple)):
        return "\n".join(_content_text(item) for item in value)
    return _as_text(value)


def part_text(part) -> str:
    """The text of one message part, as the model would read it."""
    if isinstance(part, ToolCallPart):
        args = part.args if isinstance(part.args, str) else json.dumps(part.args or {}, ensure_ascii=False)
        return part.tool_name + args
    content = getattr(part, "content", None)
    if content is None:
        return ""
    return _content_text(content)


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


LONG_THOUGHT = 12_000                    # characters, about a minute


def long_thoughts(messages: list[ModelMessage]) -> int:
    """How many long thoughts there were since the last edit, question to the user, or message of the user."""
    n = 0
    for msg in reversed(messages):
        if not isinstance(msg, ModelResponse):
            if any(isinstance(p, UserPromptPart) for p in msg.parts):
                break
            continue
        if any(isinstance(p, ToolCallPart) and p.tool_name in (*WRITE_TOOLS, ASK_USER) for p in msg.parts):
            break
        n += sum(len(p.content or "") for p in msg.parts if isinstance(p, ThinkingPart)) >= LONG_THOUGHT
    return n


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
    outside: Callable[[str, str, str], None] | None = None            # is told (file, before, after) of each outside change
    told: set[str] = field(default_factory=set)       # noted by the tool itself, while nobody else could write: not again after it
    _branch: tuple[float, str] = (0.0, "")

    def unseen(self, full: Path, others: Callable[[], bool], whole: bool) -> str:
        """What somebody else did to this file that the agent has not seen: as a diff, after which it has."""
        path = str(full)
        if path not in self.seen:
            return f"{scratch.rel(path)}: another swax window wrote it, and you have not read it. Read it first." if whole and full.is_file() and others() else ""
        now = _mtime(path)
        if now == self.seen[path] and (path not in self.copies or _read_copy(full, full.stat().st_size) in (None, self.copies[path])):
            return ""
        said = self._describe(path, "", [DIFF_LINES_TOTAL])
        self.reported[path] = now
        if now is not None and self.seen.get(path) != now:
            self.seen[path] = UNKNOWN               # not all of it was shown: until it is read again
        return said

    def saw(self, full: Path) -> None:
        self.seen.pop(str(full), None)
        self.note(str(full))
        self.told.add(str(full))

    def wrote(self, full: Path) -> None:
        path = str(full)
        self.told.add(path)
        if self.seen.get(path) == UNKNOWN:
            return
        self.seen.pop(path, None)
        self.copies.pop(path, None)
        if full.is_file():
            self.note(path)
        elif not full.exists():                     # a folder went with all that was in it
            for gone in [p for p in self.seen if p.startswith(path + os.sep)]:
                self.seen.pop(gone)
                self.copies.pop(gone, None)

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

    def folders(self, args: dict) -> list[str]:
        """The known new folders around the files of a tool call that nobody has changed: what the tool makes there is no outside change."""
        if not self.known:
            return []
        out = []
        for key in ("file_path", "path", "src", "dst"):
            if not isinstance(name := args.get(key), str) or not name:
                continue
            try:
                full = workspace.current().path(name).resolve()
            except (OSError, ValueError):
                continue
            out += [p for p in map(str, full.parents) if p in self.known and self.known[p] == _mtime(p)]
        return out

    def note_folders(self, folders: list[str]) -> None:
        for path in folders:
            if self.known is not None and path in self.known:
                self.known[path] = _mtime(path)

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

    def absorb(self, before: dict[str, float | None], others: dict[str, int] | None = None, began: float = 0.0) -> list[str]:
        """After a bash command: files it changed were changed by the agent, so they are not stale. Returns them.
        Not those that another swax window wrote while it ran (`others`): these are an outside change.

        A file that was already stale before the command stays stale. One the command deleted is dropped.
        New dirty git files the command made are taken in silently, so they aren't reported as outside edits.
        """
        mine: list[str] = []
        theirs = others or {}
        for path, old in before.items():
            now = _mtime(path)
            if now == old or theirs and shared_files.touches(shared_files.key(path), theirs):
                continue
            mine.append(path)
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
                    if path in self.seen:
                        continue
                    now = _mtime(path)
                    if Path(path).is_dir():             # a new folder is one entry: whose are the files in it?
                        new = [str(f) for f in itertools.islice(Path(path).rglob("*"), 2_000) if (_mtime(str(f)) or 0) >= began and f.is_file()] if began else []
                        mine += [f for f in new if f not in self.seen and not (theirs and shared_files.touches(shared_files.key(f), theirs))]
                    elif now != self.known.get(path, "unset"):
                        if theirs and shared_files.touches(shared_files.key(path), theirs):
                            continue
                        if now is None or now >= began:
                            mine.append(path)
                    self.known[path] = now
                self.head = head or self.head
        return mine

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

        from swarm.security import own_git
        try:
            root = self.root or workspace.current().root
            r = subprocess.run(own_git.argv(root, *args), capture_output=True, timeout=GIT_TIMEOUT,
                               stdin=subprocess.DEVNULL, cwd=root)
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
                if path not in self.known and self._own_folder(path):
                    self.known[path] = now                    # its own write_file has made it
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

    def _own_folder(self, path: str) -> bool:
        """Is every file in it one that the agent knows?"""
        if not Path(path).is_dir():
            return False
        files = [p for p in itertools.islice(Path(path).rglob("*"), 200) if p.is_file()]
        notes = Path(self.root or path) / ".agent" / "scratch"          # where swax itself keeps long outputs and pictures
        return bool(files) and all(str(p.resolve()) in self.seen or p.is_relative_to(notes) for p in files)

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
                if diff and self.outside is not None and self.seen.get(path) != UNKNOWN:
                    self.outside(path, old, new)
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
            what = "something was added or removed in it, now" if path in (self.known or {}) else "new folder,"
            return f"{rel}/: {what} {count} file{'s' if count != 1 else ''}"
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


class _Edit:
    """What an edit tool asks and tells while it holds the file (shared_files.hold), so that nobody can write in between."""

    def __init__(self, ce: "ContextEngineering", root: Path) -> None:
        self.ce, self.root = ce, root

    def unseen(self, file: Path, *, whole: bool = False) -> str:
        ce, full = self.ce, file.resolve()
        ce.freshness.outside = ce.heard
        ce.changes.record_before_edit(self.root, str(file), now=True)         # as it is now: the user may have thought about the question for minutes
        if full.is_dir():
            if not whole:
                return ""
            theirs = ce.own_window.by_others()
            inside = [Path(p) for p in theirs if Path(p).is_relative_to(shared_files.key(full)) and Path(p).is_file()]
            new = [f for f in inside if {shared_files.key(s): m for s, m in ce.freshness.seen.items()}.get(str(f)) != _mtime(str(f))]
            return "\n".join(f"{scratch.rel(f)}: written by another swax window, and you have not read it" for f in new[:20])
        return ce.freshness.unseen(full, lambda: ce.own_window.other_wrote(full), whole)

    def saw(self, file: Path) -> None:
        self.ce.freshness.saw(file.resolve())

    def wrote(self, *files: Path) -> None:
        for file in files:
            self.ce.freshness.wrote(file.resolve())
            self.ce.changes.record_after_edit(self.root, str(file))
        self.ce.own_window.wrote(*files)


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
    held: list[str] = field(default_factory=list)                      # follow-ups that wait until the checks are through


# ------------------------------------------------------------- capability ---

def _why(error: Any) -> str:
    first = next((line.strip() for line in str(error).splitlines() if line.strip()), "")
    return f"The last {TOO_MANY} steps did not work. The last answer was: “{first[:220]}”."


def _step_name(call: Any, args: dict[str, Any]) -> str:
    said = _computer.shown(str(call.tool_call_id)) or next((str(v) for v in args.values() if isinstance(v, str) and v.strip()), "")
    return f"{call.tool_name.replace('_', ' ')} “{' '.join(said.split())[:160]}”" if said else call.tool_name.replace("_", " ")


CUT_AT_MOST = 2             # answers in a row that were all thinking, before the turn ends
ALL_THINKING = ("Your last answer reached the most you can write at once while you were still thinking, so nothing of it was done. "
                "Don't plan everything again. Decide on the first small step now and do it with one tool call.")
CUT_CALL = ("This call was not run: your answer reached the most you can write at once before the call was complete. "
            "Do it in smaller parts: write the first part of the file, then add the rest with more calls.")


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
    omit_memory: bool = False                 # True for lightweight subagents (explore/plan): skip SWAX.md/CLAUDE.md
    omit_git: bool = False                    # True for lightweight subagents (explore/plan): skip git branch lookup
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
    more_room: Callable[[], None] | None = None     # the next answer may be longer, if the model can
    before_change: Callable[[], None] | None = None     # waits until the files as they were are kept (/rewind)
    proof: Proof = field(default_factory=Proof)     # what was changed and not tried yet
    own_data: own_data.OwnData = field(default_factory=own_data.OwnData)     # databases of the project, as they were before the turn
    review: Review = field(default_factory=Review)          # somebody else reads the change
    own_files: own_files.OwnFiles = field(default_factory=own_files.OwnFiles)       # papers and notes of the user, which must not get lost
    episodes: _learned_memory.EpisodeTracker = field(default_factory=_learned_memory.EpisodeTracker)
    changes: ChangeTracker = field(default_factory=ChangeTracker)       # the file edits of this chat, to look at and take back by hunk
    window: shared_files.Window = field(default_factory=shared_files.Window)       # this chat among the other swax windows
    can_use: frozenset[str] = frozenset()     # the built-in tools of this agent; none: it is never asked to try
    _cut: tuple[int, int] = (0, 0)            # (step, how many in a row) of answers that were all thinking
    _explore_streak: int = 0
    _long_thoughts: int = 0
    _fitting: list[str] = field(default_factory=list)      # skills for what the user asked last
    _last_tokens: int = 0
    _instructions: str | None = None
    _guardrail_warnings: dict[str, list[str]] = field(default_factory=dict)
    _left_out: dict[str, str] = field(default_factory=dict)         # arguments a reading tool does not have
    _planned: bool = False                                         # Plan Mode was on earlier in this chat
    _hook_context: list[str] = field(default_factory=list)         # additionalContext injected by lifecycle hooks
    journal: Any = None                       # swarm.actions.Journal: what reaches out of this folder is written down before it is done
    added_tools: Callable[[], set[str]] = set      # tools that a program gave to swax itself: a small model keeps them
    small: str = ""                           # a model with little room: short rules and few tools, see small.py
    for_helper: bool = False
    unfinished: str = ""                      # what an earlier run had begun when it was interrupted
    new_chat: bool = False                    # the first message of a person in an empty chat
    circles: Circles | None = None            # only where a person can be asked
    search_elsewhere: _computer.Elsewhere | None = None     # asks the user to let a refused search go on in their browser
    _old_year_told: tuple[Any, Any] | None = None           # the run and the step in which a search with an old year was sent back
    edits: Edits | None = None                # each file it writes is laid out and checked before anything is run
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

    def add_hook_context(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        if clean not in self._hook_context:
            self._hook_context.append(clean[:4_000])
            if len(self._hook_context) > 8:
                self._hook_context = self._hook_context[-8:]

    def _emit(self, kind: str, data: dict) -> None:
        if self.listener:
            try:
                self.listener(kind, data)
            except Exception:
                pass

    # ======================================================== 1. ASSEMBLE ===

    def system_prompt(self) -> str:
        """Stable text: the agent's rules, project memory, task/todo protocol, scratchpad, and project skills."""
        from swarm.context import agents_def as _agents_def
        from swarm.context import memory as _memory

        if self.sandboxed:
            return self.base_prompt.strip()
        root = workspace.current().root
        mem_block = "" if self.omit_memory else _memory.load_memory_prompt(root)
        if self.small and self.include_todos:
            return _small.system_prompt(root, self.small, mem_block)
        if not self.include_todos:
            # Ephemeral subagent: compact focused prompt + optional project memory + skills only
            return "\n\n".join(filter(None, [
                self.base_prompt.strip(),
                mem_block,
                "Available skills:\n" + skills.skills_prompt(self.budget) if self.include_skills_tool else "",
            ]))
        agents_block, _ = _agents_def.catalog_prompt(root)
        return "\n\n".join(filter(None, [
            self.base_prompt.strip(),
            mem_block,
            "## Task & Todo Management (`write_todos`)\n"
            "- For any multi-step, multi-file, debugging, or feature task (3+ steps), call `write_todos` FIRST to lay out the complete plan before making edits. Skip it only for trivial 1-step answers.\n"
            "- With several points to do, don't work out all of them in your head first: that takes minutes in which nothing gets done. After a first look, take one point, think about that one only, change the code, run its test, then take the next.\n"
            "- Trying it for real is part of the plan: make it the last todo of every task that builds or changes something. Tests alone are not enough. "
            "A web page: start the app with `bash_background` on a free port with test data, never the user's own data, and use it with `open_page`: press each new button, fill in each new form, "
            "also with wrong values, look at it at width 390 too, and stop the server after that. A program: run it once the way its user would. "
            "Repair what you find, and tell the user what you tried and what you could not try.\n"
            "- When two things you were told contradict each other (a wish of the user and an old test, two rules), thinking longer does not solve it: ask the user at once if you can. "
            "If you can't, follow the user's newest words. Never drop a wish silently: name it in your answer.\n"
            "- Always pass the FULL ordered list on every `write_todos` call (it replaces the entire list).\n"
            "- Keep EXACTLY ONE item `in_progress` at a time with a clear present-continuous `activeForm` (e.g. 'Fixing auth middleware') — the user sees it live in their status bar.\n"
            "- Mark each item `done` once verified and the next `in_progress` in one call, never all at the end. "
            "Send it in the same answer as the next step's own call (`write_file`, `bash`, ...): an answer with only todos makes the user wait for nothing.\n"
            "- If the user sends `/steer`, `/btw`, or you discover new work or blockers, update the plan.\n"
            "- Before finishing your final answer, ensure every task is `done` (or clearly state what remains blocked).\n"
            "- Keep actionable steps in `write_todos` and durable notes/decisions/key facts in `plan.md` — both are re-injected in `<live_context>` every request and survive context compaction.",
            "## Live Steering, Outside Edits & Skills\n"
            "- A `<live_context>` block is refreshed before every model request: for the facts it gives, trust it more than older messages.\n"
            "- `[Changed outside the agent]` notes show exact diffs of files edited by the user or git outside your tools; re-read stale files before editing them. Those edits are somebody's work (the user, or another swax window): keep them, and never take them out because your task did not ask for them.\n"
            "- If the user sends a `/steer` message mid-turn, previously queued tools are skipped — follow the new direction immediately and adjust your todos.\n"
            "- Before using any skill, call `read_skill` with its exact name and follow its instructions. If none of the project skills listed below fits, call `search_skills` with keywords first.",
            scratch.prompt_text(),
            "Available skills:\n" + skills.skills_prompt(self.budget),
            agents_block,
        ]))

    def get_instructions(self):
        # A function, not the text: the agent is built once, but memory and SWAX.md can change between turns.
        # Read once a turn, so the start of the prompt stays the same (and cached) while the agent works.
        def current(ctx) -> str:
            if self._instructions is None:
                self._instructions = self.system_prompt()
            return self._instructions
        return current

    def fit_model(self, small: str) -> None:
        """Short rules and few tools ("few", "talk"), or everything ("")."""
        if small != self.small:
            self.small, self._instructions = small, None

    def sends(self, tools: Iterable[str]) -> set[str]:
        """Those of the tools that the model is told about."""
        if not self.small or self.sandboxed:
            return set(tools)
        added = self.added_tools() if self.small != "talk" else set()
        return {t for t in tools if t in added or _small.keeps(self.small, t)}

    async def prepare_tools(self, ctx, tool_defs):
        sent = self.sends(t.name for t in tool_defs)
        return [t for t in tool_defs if t.name in sent]

    def _own_rules_only(self, params: Any) -> Any:
        """The tools that are left out, and the question tool, bring rules of their own: too long for a small model."""
        if not self.small or self.sandboxed or not self.include_todos or not getattr(params, "instruction_parts", None):
            return params
        return replace(params, instruction_parts=[p for p in params.instruction_parts if p.content == self._instructions])

    def small_facts(self) -> str:
        """What a small model has to know now, mostly nothing: it takes the last thing it reads for the question. The date is in its rules."""
        lines = []
        if self.permissions is not None and self.permissions.mode == "plan":
            self._planned = True
            lines.append("Plan Mode is on: only read and plan, change nothing.")
        elif self._planned:
            lines.append("Plan Mode is over: you can change files again.")
        if stale := self.freshness.stale():
            lines.append("These files changed since you read them, read them again before you edit them: " + ", ".join(stale))
        if self.unfinished:
            lines.append(self.unfinished)
        if self._hook_context:
            lines.append("\n".join(self._hook_context))
        return plain_tags("\n".join([*lines, "This is only for you to know. Go on with what the user asked."])) if lines else ""

    def live_block(self, context_line: str = "") -> str:
        """Fresh facts for this request only. Never in the system prompt, so the prefix stays cached."""
        now = datetime.now()
        lines = [f"time: {now:%Y-%m-%d %H:%M} (so it is {now.year}: what you learned is older, also about what is newest or best)"]
        if self.sandboxed:
            if context_line:
                lines.append(f"context: {context_line}")
            return plain_tags("\n".join(lines))
        if not self.omit_git and (branch := self.freshness.git_branch()):
            lines.append(f"git branch: {branch}")
        ws = workspace.current()
        env_bits: list[str] = []
        if ws.sandbox is not None:
            inside = f", commands run in Linux container {ws.sandbox.docker_image} at /workspace (use relative paths, never host C:\\... paths) and see only its programs" \
                if ws.sandbox.in_container else \
                ", commands see only this project and the programs of this PC; write them for PowerShell or cmd, as Git Bash can't start in there" \
                if ws.sandbox.active_backend == "mxc" else ""
            env_bits.append(f"sandbox={ws.sandbox.active_backend} (net={ws.sandbox.network}{inside})")
        if self.permissions is not None:
            mode = self.permissions.mode
            env_bits.append(f"permissions={mode}" + (" [READ-ONLY]" if mode == "plan" else ""))
            if mode == "plan":
                self._planned = True
            elif self._planned:                 # earlier messages still say that it is on
                lines.append("Plan Mode is over, the user turned it off: you can change files again. Don't ask to leave it.")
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
        if self.include_todos and not self.small:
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
        if self._long_thoughts >= 2:
            ask = f"ask the user now with {ASK_USER}, one short question" if self.circles is not None else "take what the user said last, and say so in your answer"
            lines.append(f"you have thought for a long time {self._long_thoughts} times now without changing anything. Don't think it all through again. If two things you were told "
                         f"contradict each other (the task and an old test, for example), {ask}. Otherwise do the next small step now: one edit, or one test that shows what is true.")
        if stale := self.freshness.stale():
            lines.append("changed since you last read them (read again before editing): " + ", ".join(stale))
        if self._fitting and not self.small:
            lines.append("skills that may fit this task (read_skill first if one does): " + ", ".join(self._fitting))
        if self.include_skills_tool and self.freshness.seen and not self.small:
            path_skills = [s for s in skills.for_paths(list(self.freshness.seen.keys())) if s not in self._fitting]
            if path_skills:
                lines.append("path-scoped skills matching active files (read_skill first if relevant): " + ", ".join(path_skills[:6]))
        if self.new_chat:
            lines.append("this chat is new: this is its first message, and you see nothing of earlier chats. If it only makes sense as the next step of something (\"continue\", "
                         "\"the second one\"), don't guess and don't look around the project for it: say that this is a new chat, that an earlier one can be opened from the "
                         "list of chats or with /resume, and ask what they mean.")
        if self.unfinished:
            lines.append(self.unfinished)
        if self._hook_context:
            lines.append("hook context:\n" + "\n".join(self._hook_context))
        if self.todos:
            done = sum(1 for t in self.todos.items if t.status == "done")
            total = len(self.todos.items)
            lines.append(f"todos ({done}/{total} done · update with write_todos):\n" + self.todos.prompt())
        if plan := scratch.plan_top():
            lines.append(f"notes ({scratch.rel(scratch.plan_file())}, top lines):\n{plan}")
        return plain_tags("\n".join(lines))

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
            self._user_spoke()
            self._emit("delivered", {"kind": kind, "text": text})

    async def before_model_request(self, ctx: RunContext[Any], request_context):
        with self.inbox.lock:
            self.inbox.skip_tools = False      # the steer text is delivered with this request
        self._mark_delivered(request_context.messages)
        if not self.sandboxed:
            # git status and file reads block: run them off the loop that other sessions share.
            self.freshness.outside = self.heard
            if notice := await asyncio.to_thread(self.freshness.check):
                self.proof.invalidate_tests()
                ctx.enqueue(OutsideChangesPart(content=plain_tags(notice), source=OperatorSource()))
                self._emit("outside_changes", {"text": notice})
        tokens = self.meter.tokens(request_context.messages)
        self._last_tokens = tokens
        self._long_thoughts = long_thoughts(request_context.messages)
        if self.small:
            # A paragraph about tags ahead of everything, from the first reminder on: a program on this computer then reads the whole chat again.
            request_context = replace(request_context, model_request_parameters=self._own_rules_only(request_context.model_request_parameters),
                                      model_settings={**(request_context.model_settings or {}), "framing_announcement": "never"})
        if self.include_todos and not self.sandboxed and not self.small:
            self._fitting = await asyncio.to_thread(skills.suggest, last_words_of_user(request_context.messages))
        if facts := self.small_facts() if self.small and not self.sandboxed else self.live_block(self.usage_line(tokens)):
            ctx.enqueue(LiveContextPart(content=facts, source=OperatorSource(), scope="request"))
        self._emit("usage", {"tokens": tokens, "budget": self.budget})
        return request_context

    # ======================================================== 2. RETRIEVE ===

    def get_toolset(self):
        """Context tools: skills (just-in-time retrieval) and the todo list. Code search is in the Toolbox."""
        if self.sandboxed:
            return None
        tools: list[Any] = []
        if self.include_skills_tool:
            ce = self

            async def _guarded_read_skill(name: str) -> str:
                """Read a skill's full instructions. Call this before using a skill.

                Args:
                    name: The skill name, exactly as listed.
                """
                try:
                    return await skills.read_skill_async(
                        name,
                        permissions=ce.permissions,
                        guardrails=ce.guardrails,
                        hooks=ce.hooks,
                    )
                except KeyError:
                    from swarm.context import agents_def as _agents_def
                    if ce.include_todos and name in _agents_def.discover_agents():
                        return f'Error: {name} is not a skill but a subagent. Give it its job with task(agent="{name}", description=...).'
                    return f"Error: Unknown skill: {name}. Find one with search_skills."
                except OSError as exc:
                    return f"Error: {exc}"

            _guarded_read_skill.__name__ = "read_skill"
            tools.extend([search_skills, _guarded_read_skill])
        if self.include_todos:
            ce = self

            def write_todos(todos: list[Todo], removed_because: str = "") -> str:
                """Record the plan for a multi-step task. Send the whole list every time.
                Keep exactly one task in_progress and update it as you go.

                Args:
                    todos: Every task, in order, with its current status.
                    removed_because: Only when an open task is no longer in the list: why it need not be done. The user sees it.
                """
                return ce.set_todos(todos, removed_because)

            tools.append(write_todos)
        return FunctionToolset(tools, id="context") if tools else None

    def set_todos(self, todos: list[Todo], why: str = "") -> str:
        text = self.todos.replace(todos, why)     # raises ModelRetry on two in_progress tasks, and when open ones are gone without a word
        self._emit("todos", self.todos.event())
        self.todos.dropped = []                   # said once
        return text

    def clear_todos(self) -> None:
        self.todos = TodoList()
        self._emit("todos", self.todos.event())

    # ========================================================== 3. FILTER ===

    def _old_year(self, ctx: Any, query: str) -> str:
        """Once a turn, for all the searches of that step: who means the old year gets it with the next one."""
        step = (ctx.run_id, ctx.run_step)
        if self._old_year_told not in (None, step) and self._old_year_told[0] == ctx.run_id:
            return ""
        if why := old_year(query, said_to_model(ctx.messages), datetime.now().year):
            self._old_year_told = step
        return why

    def process_tool_result(self, name: str, args: dict, result: Any, call_id: str = "") -> Any:
        """What of a tool result enters the history. Works the same for local and MCP tools."""
        if name in EXPLORE_STREAK_TOOLS:
            self._explore_streak += 1
        elif name != "write_todos":
            self._explore_streak = 0
        self.track_files(name, args, result)
        if name == ASK_USER:
            self._user_spoke()
        text = result if isinstance(result, str) else _as_text(result)
        self._emit("tool_result", {"tool": name, "args": _plain_args(args), "result": text, "id": call_id})   # the screen gets it all
        from swarm.tools.ego import is_guide
        whole = name in ("bash", "powershell") and isinstance(args, dict) and is_guide(str(args.get("command") or args.get("script") or ""))     # a skill, only printed by a program
        content, info = scratch.offload(
            "read_skill" if whole else name, text, offload_bytes=self.offload_bytes, max_hard_chars=self.max_tool_chars)
        if info is None:
            return result
        self._emit("offloaded", {"tool": name, **info})
        return content

    def heard(self, file: str, before: str, after: str) -> None:
        if len(self.review.theirs) < 200:
            self.review.theirs.append((file, before, after))

    @property
    def own_window(self) -> shared_files.Window:
        """Of the chat; a helper works for the one that started it."""
        return shared_files.window_now.get() or self.window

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
        if name in FILE_TOOLS or name in ("move_path", "delete_path"):
            named = str(workspace.current().path(str(args.get(FILE_TOOLS.get(name) or ("src" if name == "move_path" else "path"), ""))).resolve())
            if named in self.freshness.told:            # by the tool, when nobody else could write it. What came after that is not ours
                self.freshness.told.discard(named)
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
        result = whole(result)              # no provider takes half an emoji, and the whole turn would be lost
        refused = call.tool_name == "web_search" and str(result).startswith(REFUSED_START)
        if refused and self.search_elsewhere is not None:       # before anyone sees the result: with a yes it is no failure
            said = await self.search_elsewhere(str(args.get("query") or ""), ctx.run_id, call.tool_call_id or "")
            result = said if said.startswith(_computer.ELSEWHERE) else f"{result} {said}".rstrip()
        if self.edits is not None and isinstance(result, str) and not result.startswith(("[", *FAILED)):
            with shared_files.edits_by(_Edit(self, workspace.current().root)):
                result = await self.edits.look(call.tool_name, args, result, workspace.current().root)
        if self.guardrails is not None:
            pre_warn = self._guardrail_warnings.pop(call.tool_call_id, [])
            if not refused:                                     # nothing came from the web: these are swax's own words
                result = self.guardrails.filter_post_tool(call.tool_name, result, pre_warnings=pre_warn)
        if (left_out := self._left_out.pop(call.tool_call_id, "")) and isinstance(result, str):
            result += f"\n[{left_out}]"
        self.proof.saw(call.tool_name, args, result, workspace.current().root)
        if call.tool_name == ASK_USER and isinstance(result, str) and result.startswith(SAID):
            question, answer = str(args.get("question") or ""), result[len(SAID):].strip()
            self.own_files.answered(question, answer)
            self.review.asked(f"{answer}\n(their answer to: {question})", new=False)
        out = self.process_tool_result(call.tool_name, args, result, call.tool_call_id)
        if not self.omit_memory and not self.sandboxed:
            raw_res = result if isinstance(result, str) else _as_text(result)
            ep_hint, ep_learned = self.episodes.observe_tool(workspace.current().root, call.tool_name, args, raw_res)
            if ep_hint and isinstance(out, str):
                out += ep_hint
                self._emit("episode_recalled", {"tool": call.tool_name})
            if ep_learned is not None:
                self._emit("episode_learned", ep_learned)
        if isinstance(out, str):
            out += self.proof.failing(ASK_USER if self.circles is not None else "") + self.proof.again() + self.proof.subsumed_read()
            out += await self._same_failures()
            if self.can_use and call.tool_name in own_files.LOOKS:
                out += await asyncio.to_thread(self.own_files.changed, workspace.current().root, "\n".join(self.review.wishes))
            if self.can_use and call.tool_name in own_data.LOOKS:
                out += await asyncio.to_thread(self.own_data.changed, workspace.current().root)
        if self.hooks is not None:
            path_arg = str(args.get("file_path") or args.get("path") or args.get("dst") or "")
            out_snippet = out[:1000] if isinstance(out, str) else ""
            is_failure = isinstance(out, str) and (
                out.startswith(("[Error", "Error:", "[Blocked", "[Permission denied", "[Guardrail blocked", "Exit code "))
                or any(out.startswith(p) for p in FAILED)
            )
            payload = {"tool": call.tool_name, "path": path_arg, "args": _plain_args(args), "output": out_snippet}
            hook_notes: list[str] = []
            if is_failure:
                for hr in await self.hooks.trigger("PostToolUseFailure", {**payload, "error": out_snippet}):
                    if hr.additional_context:
                        hook_notes.append(hr.additional_context)
            else:
                for hr in await self.hooks.trigger("PostToolUse", payload):
                    if hr.additional_context:
                        hook_notes.append(hr.additional_context)
                if call.tool_name in ("write_file", "str_replace", "multi_edit", "move_path", "delete_path"):
                    for hr in await self.hooks.trigger("PostEdit", payload):
                        if hr.additional_context:
                            hook_notes.append(hr.additional_context)
            if hook_notes and isinstance(out, str):
                out += "\n[Hook context]\n" + "\n".join(hook_notes)
        return out

    # ========================================================== 5. INJECT ===
    # (before 4 because it shares the tool hook)

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        """Checkpoint 2: read-only tools run in parallel; mutating/unknown tools serialize so /steer skips cleanly."""
        if call.tool_name in PARALLEL_SAFE_TOOLS:
            if self.edits is not None:
                self.edits.warm(call.tool_name, args, workspace.current().root)
            with shared_files.edits_by(_Edit(self, workspace.current().root)):
                return await self._out_of_circles(ctx, call=call, tool_def=tool_def, args=args, handler=handler)
        async with self._serial_lock():
            self.review.keep(call.tool_name, args, workspace.current().root)
            if self.edits is not None:
                self.edits.keep(call.tool_name, args, workspace.current().root)
            touched: list[str] = []
            if call.tool_name in CHANGE_ARGS and not self.sandboxed and isinstance(args, dict):
                touched = [name for key in CHANGE_ARGS[call.tool_name] if isinstance(name := args.get(key), str) and name]
                for name in touched:
                    await asyncio.to_thread(self.changes.record_before_edit, workspace.current().root, name)
            if self.can_use and call.tool_name in own_files.STARTS:
                await asyncio.to_thread(self.own_files.keep, workspace.current().root, Path(scratch.session_dir()))
            if self.can_use and call.tool_name in own_data.STARTS:
                await asyncio.to_thread(self.own_data.keep, workspace.current().root, Path(scratch.session_dir()))
            root = workspace.current().root
            with shared_files.edits_by(_Edit(self, root)):
                return await self._out_of_circles(ctx, call=call, tool_def=tool_def, args=args, handler=handler)

    @staticmethod
    def _reaches_out(tool: str, args: Any, tool_def: Any, assessment: Any) -> str:
        """Why this is written down before it is done, or "". A fault in here keeps nothing from being done."""
        from swarm import actions
        from swarm.security.permissions import assess_tool
        try:
            args = _plain_args(args)
            says = (getattr(tool_def, "metadata", None) or {}).get("annotations") or {}
            a = assessment or assess_tool(tool, args, workspace.current().root)
            return actions.reaches_out(tool, args, mcp=a.category == "mcp" and not says.get("readOnlyHint"), risk=a.dangerous_reason if a.category == "computer" else "")
        except Exception:
            return ""

    async def _same_failures(self) -> str:
        """The same tests fail whatever is changed: first a new plan, then the user, then the turn pauses (context/tries.py)."""
        tries = self.proof.tries
        if note := tries.new_plan():
            self._emit("went_on", {"text": f"The same tests still fail after {tries.tries} changes. swax stops patching and looks for another cause."})
            return note
        circles = self.circles
        if circles is not None and not circles.quiet and not circles.stopped and (why := tries.question()):
            told = await circles.help(why, (LEAVE,))
            if circles.answer == LEAVE:
                tries.leave()
                return f"\n[The user says: leave these failing tests as they are ({tries.failures()}), go on with the rest, and name them in your answer.]"
            if circles.answer:
                tries.again()
            if told:
                return f"\n{told}"
        if circles is None or circles.nobody:
            tries.nobody_there()
        return ""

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
            if type(exc).__name__ == "RunCancelled":
                raise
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

    async def on_node_run_error(self, ctx, *, node, error):
        """An answer that was used up by thinking: the model is told, and goes on."""
        response = getattr(node, "model_response", None)
        if not isinstance(error, OutputTokenLimitExceeded) or response is None:
            raise error
        step, times = self._cut
        times = times + 1 if ctx.run_step == step + 1 else 1
        if times > CUT_AT_MOST:
            raise error
        self._cut = (ctx.run_step, times)
        self._longer("The model used its whole answer for thinking. It goes on.")
        return ModelRequestNode(ModelRequest(parts=[RetryFeedbackPart(ALL_THINKING, retry=RetryInfo(cause="model_retry"))]))

    async def after_node_run(self, ctx, *, node, result):
        """The model wants to finish: once a turn it is asked to try what it changed and did not try."""
        if not isinstance(result, End) or self.circles is not None and self.circles.stopped:
            return result
        tried = self.proof.asked
        text = self.proof.question(self.can_use | {ASK_USER} if self.can_use and self.circles is not None else self.can_use)
        say = "Not finished yet: swax now tries what it changed." if tried != self.proof.asked or self.proof.asked_wrong else "Not finished yet: swax now compares its work with what you asked for."
        if not text and self.can_use and (text := self.proof.open_ends(self.todos.left())):
            say = "Not finished yet: a test still fails, or a point of the plan is open."
        if not text and self.can_use and (text := self.review.expectations(workspace.current().root)):
            say = "Not finished yet: an older test was changed. swax looks whether you asked for that."
        if not text and self.can_use and {"bash", "powershell"} & self.can_use and (text := await asyncio.to_thread(
                self.own_data.old_rows, workspace.current().root, Path(scratch.session_dir()), *self.review.files())):
            say = "Not finished yet: the tables of a database were changed. swax tries that on a copy with the old data."
        if not text and self.can_use and (text := await asyncio.to_thread(self.own_data.only_here, workspace.current().root, self.review.made())):
            say = "Not finished yet: a rule is only in the database file, the program does not make it. swax puts that right."
        if not text and not self.small and (change := await asyncio.to_thread(self.review.wanted, workspace.current().root)):
            self._emit("went_on", {"text": "swax reads its change again with fresh eyes before it answers."})
            text = await self.review.look(change)
            self._emit("second_look", {"text": self.review.report or "(it said nothing)"})
            if text:
                self.proof.reviewed()
                say = "The second look found something. swax checks it."
        if not text and self.can_use and (text := await asyncio.to_thread(self.own_files.question, workspace.current().root, "\n".join(self.review.wishes))):
            say = "Not finished yet: files that may be yours are gone. swax looks whether that was meant to be."
        if not text:
            if not (self.can_use and (text := self.own_data.question(workspace.current().root))):
                self.proof.finished = self.own_data.finished = self.own_files.finished = True
                return result
            say = "Not finished yet: a database of this project has changed. swax now looks whether that was meant to be."
        self._emit("went_on", {"text": say})
        return ModelRequestNode(ModelRequest(parts=[RetryFeedbackPart(text, retry=RetryInfo(cause="model_retry"))]))

    async def before_tool_validate(self, ctx, *, call, tool_def, args):
        last = ctx.messages[-1] if ctx.messages else None
        if (isinstance(last, ModelResponse) and last.finish_reason == "length" and last.parts
                and getattr(last.parts[-1], "tool_call_id", None) == call.tool_call_id and _cut_off(call.args)):
            call.args = {"cut_off": True}       # half a JSON text is refused by some providers when it is sent back
            self._longer(f"The model's answer was too long and ended inside a call of {call.tool_name}. It tries again in smaller parts.")
            error = ModelRetry(CUT_CALL)
            self._tool_failed(call, call.args, error)
            raise error
        if call.tool_name in PARALLEL_SAFE_TOOLS and (extra := _unknown_args(tool_def, args)):
            # a tool that only looks: without the invented argument it does what was meant, a refusal costs a step
            self._left_out[call.tool_call_id] = _takes(tool_def, extra) + " swax left that out."
            given = args if isinstance(args, dict) else json.loads(args)
            return {k: v for k, v in given.items() if k not in extra}
        return args

    def _longer(self, text: str) -> None:
        if self.more_room is not None:
            self.more_room()
        self._emit("went_on", {"text": text})

    async def on_tool_validate_error(self, ctx, *, call, tool_def, args, error):
        if extra := _unknown_args(tool_def, args):
            error = ModelRetry(f"{_takes(tool_def, extra)} Nothing was run. Call it again with these arguments only.")
        self._tool_failed(call, args, error)
        if self.circles is not None:
            self.circles.failed(ctx.run_step)
        raise error

    def _tool_failed(self, call, args, error: Exception) -> None:
        self._emit("tool_failed", {"tool": call.tool_name, "id": call.tool_call_id, "error": str(error)[:2000],
                                   "args": _plain_args(args) if isinstance(args, dict) else {"raw": str(args)[:2000]}})

    async def _execute_tool_guarded(self, ctx, *, call, tool_def, args, handler):
        assessment = None

        async def run_tool(args):
            entry = None
            if self.before_change is not None and call.tool_name not in PARALLEL_SAFE_TOOLS:
                await asyncio.to_thread(self.before_change)
            if self.journal is not None and (why := await asyncio.to_thread(self._reaches_out, call.tool_name, args, tool_def, assessment)):
                entry = await asyncio.to_thread(self.journal.start, call.tool_name, args, why, call.tool_call_id or "", helper=self.for_helper)
            try:
                result = await handler(args)
            except Exception as exc:        # ModelRetry included: the model gets the message and tries again
                if entry is not None and type(exc).__name__ != "RunCancelled":
                    self.journal.end(entry, "failed")
                self._tool_failed(call, args, exc)
                raise
            if entry is not None:
                await asyncio.to_thread(self.journal.end, entry, "failed" if isinstance(result, str) and result.startswith(FAILED) else "done")
            return result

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
            if elsewhere and box is not None and box.mode == "mxc" and call.tool_name == "powershell":      # there is no Git Bash in there
                elsewhere = re.sub(r" Send this to the `bash` tool, or write it in PowerShell\.$", " Write it in PowerShell.", elsewhere)
            if elsewhere:                       # before the user is asked about a command that can't work
                self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
                return f"Error: nothing was run. {elsewhere}"
        if self.edits is not None and (known := self.edits.hold(call.tool_name, args)):
            self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
            return known
        if call.tool_name in ("open_page", "http_request") and (
                why := await asyncio.to_thread(browser.no_use, str(args.get("url") or ""), call.tool_name)):       # before the user is asked about it
            self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
            return f"Error: {why}"
        reason = ""
        if self.permissions is not None and (no := await asyncio.to_thread(self.permissions.said_no, call.tool_name, args, workspace.current().root)):
            self._emit("perm_denied", {"tool": call.tool_name, "target": "", "reason": no, **who})
            return f"[Permission denied: {no}]"
        if self.permissions is not None:
            allowed, reason, assessment = await self.permissions.authorize(
                call.tool_name, args, workspace.current().root, call_id=call.tool_call_id or "", hooks=self.hooks)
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
            from swarm.tools import computer
            for tool, part in computer.each(call.tool_name, args):          # a hook for computer_click has to see every click
                for hr in await self.hooks.trigger("PreToolUse", {"tool": tool, "path": "", "args": part}):
                    if hr.additional_context:
                        self.add_hook_context(hr.additional_context)
                    if hr.blocked or hr.updated_input:
                        why = hr.reason or hr.output or (f"exit {hr.exit_code}" if hr.blocked else f"a hook changes the step {tool}. Call it by itself")
                        self._emit("hook_blocked", {"tool": tool, "command": hr.command, "output": why, **who})
                        return f"[Blocked by PreToolUse hook: {why}]"
            path_arg = str(args.get("file_path") or args.get("path") or args.get("dst") or "")
            h_results = await self.hooks.trigger("PreToolUse", {
                "tool": call.tool_name, "path": path_arg, "args": _plain_args(args),
            })
            mutated = False
            schema_props = (
                (getattr(tool_def, "parameters_json_schema", None) or {}).get("properties")
                if tool_def is not None else None
            )
            for hr in h_results:
                if hr.additional_context:
                    self.add_hook_context(hr.additional_context)
                if hr.blocked:
                    why = hr.reason or hr.output or f"exit {hr.exit_code}"
                    self._emit("hook_blocked", {"tool": call.tool_name, "command": hr.command, "output": why, **who})
                    return f"[Blocked by PreToolUse hook: {why}]"
                if hr.updated_input:
                    from swarm.hooks import own_input
                    valid_updates = {
                        k: v for k, v in own_input(call.tool_name, hr.updated_input, args).items()
                        if (isinstance(schema_props, dict) and k in schema_props) or k in args
                    }
                    if valid_updates:
                        args = {**args, **valid_updates}
                        mutated = True
            if mutated:
                # Re-verify permissions and guardrails on hook-rewritten arguments (hooks can never bypass security!)
                if self.permissions is not None:
                    allowed, reason, assessment = await self.permissions.authorize(
                        call.tool_name, args, workspace.current().root, call_id=call.tool_call_id or "", hooks=self.hooks)
                    if not allowed:
                        self._emit("perm_denied", {"tool": call.tool_name, "target": assessment.target, "reason": reason, **who})
                        msg = f"[Permission denied: {reason}]"
                        fail_notes = [
                            hr.additional_context for hr in await self.hooks.trigger("PostToolUseFailure", {
                                "tool": call.tool_name, "path": str(args.get("file_path") or args.get("path") or ""),
                                "args": _plain_args(args), "error": msg,
                            }) if hr.additional_context
                        ]
                        return msg + ("\n[Hook context]\n" + "\n".join(fail_notes) if fail_notes else "")
                if self.guardrails is not None:
                    dec = self.guardrails.check_pre_tool(call.tool_name, args)
                    if not dec.allowed:
                        self._emit("guardrail_blocked", {"tool": call.tool_name, "layer": dec.layer, "reason": dec.reason, **who})
                        return f"[Guardrail blocked ({dec.layer}): {dec.reason}]"
        if call.tool_name in ("bash", "powershell", "bash_background", "run_tests"):
            await machine.offer_docker(workspace.current().sandbox, self.permissions, self._emit)
            if refused := await machine.offer_more(call.tool_name, args, workspace.current().sandbox, self.permissions, self._emit):
                self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
                self._emit("tool_result", {"tool": call.tool_name, "args": _plain_args(args), "result": refused, "id": call.tool_call_id})
                return refused
        self._emit("tool_start", {"tool": call.tool_name, "args": _plain_args(args), "id": call.tool_call_id})
        if (words := searched_for(call.tool_name, args)) and (why := self._old_year(ctx, words)):
            self._emit("tool_result", {"tool": call.tool_name, "args": _plain_args(args), "result": why, "id": call.tool_call_id})
            return why
        if call.tool_name not in ("bash", "powershell", "run_tests"):
            around = await asyncio.to_thread(self.freshness.folders, args) if call.tool_name in WRITE_TOOLS else []
            from swarm.tools.git_http import leaving_out
            no_words_of = self.permissions.keeps_from_diff(workspace.current().root) if call.tool_name == "git_diff" and self.permissions is not None else None
            try:
                with leaving_out(no_words_of):
                    result = await run_tool(args)
            finally:
                extra_reach.set("")
                self.freshness.note_folders(around)
            return result
        began = time.time_ns()
        before = self.freshness.snapshot()       # what bash/powershell itself changes is not an outside change
        try:
            return await run_tool(args)
        finally:
            extra_reach.set("")                 # a yes to leave the sandbox was for this command only
            await asyncio.to_thread(self._take_in, before, began)
            cmd_text = str(args.get("command") or args.get("script") or "")
            for path in command_paths(cmd_text):
                self.freshness.note_new(path)    # type a.py, python run.py > out.txt ...

    def _take_in(self, before: dict[str, float | None], began: int) -> None:
        window = self.own_window
        mine = self.freshness.absorb(before, window.by_others(began), began / 1e9 - 0.05)       # some disks keep coarse times
        window.wrote(*mine)

    def _user_spoke(self) -> None:
        if self.permissions is not None:
            self.permissions.forget_refusals()

    compact_wanted: str | None = None       # /compact during a turn, not done yet: what to focus on, "" for nothing

    def begin_turn(self) -> None:
        """Mark a turn as starting so early /steer, /btw, /followup are buffered until attach(run)."""
        self._instructions = None
        self._cut = (0, 0)
        self._user_spoke()
        self._hook_context.clear()
        self.changes.begin_turn()
        self.proof.new_turn()
        self.review.new_turn()
        self.own_data.new_turn()
        self.own_files.new_turn()
        self.episodes.new_turn()
        self.todos.new_turn()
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
            if self.compact_wanted is not None:             # asked for before this run began
                run.request_compaction(reason="manual", focus=self.compact_wanted or None)
            early = list(self.inbox.early)
            self.inbox.early.clear()
            for kind, text, wrapped, priority in early:
                enqueue_id = run.enqueue(wrapped, priority=priority)
                if enqueue_id:
                    self.inbox.queued[enqueue_id] = (kind, text)
                    self.inbox.wrapped[enqueue_id] = wrapped
                if kind == "steer":
                    self.inbox.skip_tools = True

    def keep_queued(self) -> None:
        """The run goes on in a new one: what the user sent meanwhile, and what comes in between, goes along."""
        with self.inbox.lock:
            waiting = [(kind, text, self.inbox.wrapped.get(key, text), "when_idle" if kind == "followup" else "asap") for key, (kind, text) in self.inbox.queued.items()]
            self.inbox.early[:0] = waiting
            self.inbox.run = None
            self.inbox.queued.clear()
            self.inbox.wrapped.clear()

    def detach(self) -> list[tuple[str, str]]:
        """Call when the run ends. Returns follow-ups that were never delivered, to start the next run with."""
        with self.inbox.lock:
            left = list(self.inbox.queued.values()) + [(k, t) for k, t, _, _ in self.inbox.early]
            self.inbox.run, self.inbox.accepting, self.inbox.skip_tools = None, False, False
            self.inbox.queued.clear()
            self.inbox.wrapped.clear()
            self.inbox.early.clear()
        return left

    def between_runs(self, left: list[tuple[str, str]]) -> None:
        """The model has answered, but the turn goes on: checks run, or another try starts. Messages are still taken, and what
        was too late for the last run is kept."""
        with self.inbox.lock:
            self.inbox.accepting = True
            self.inbox.held += [text for kind, text in left if kind == "followup"]
            self.inbox.early[:0] = [(kind, text, (STEER_NOTE if kind == "steer" else BTW_NOTE) + text, "asap") for kind, text in left if kind != "followup"]

    def last_words(self) -> list[str]:
        """What still waits when the work is done, to go on with. With nothing there, the turn ends: nothing is taken any more."""
        with self.inbox.lock:
            waiting = self.inbox.held + [text for _, text, _, _ in self.inbox.early]
            self.inbox.held.clear()
            self.inbox.early.clear()
            self.inbox.accepting, self.inbox.skip_tools = bool(waiting), False
        return waiting

    def drop_queued(self) -> None:
        """After /stop, and when a turn ends in another way."""
        self.detach()
        with self.inbox.lock:
            self.inbox.held.clear()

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
            try:
                enqueue_id = run.enqueue(wrapped, priority=priority)
            except Exception:
                # The underlying AgentRun already ended (e.g. while Stop hooks are running): buffer cleanly
                if not self.inbox.accepting:
                    return False
                self.inbox.run = None
                self.inbox.early.append((kind, text, wrapped, priority))
                if kind == "steer":
                    self.inbox.skip_tools = True
                return True
            if enqueue_id:
                self.inbox.queued[enqueue_id] = (kind, text)
                self.inbox.wrapped[enqueue_id] = wrapped
            if kind == "steer":
                self.inbox.skip_tools = True
        return True

    def steer(self, text: str) -> bool:
        """Change direction now: the tools not yet run are skipped, then the model reads this."""
        self.review.asked(text, new=False)
        return self._enqueue("steer", text, STEER_NOTE + text, "asap")

    def btw(self, text: str) -> bool:
        """Extra information: nothing is skipped, the model reads it at the next request."""
        self.review.asked(text, new=False)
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
            return [("followup", t) for t in self.inbox.held] + list(self.inbox.queued.values()) + [(k, t) for k, t, _, _ in self.inbox.early]

    async def on_event(self, ctx, *, event) -> None:
        if isinstance(event, EnqueuedMessagesEvent):
            with self.inbox.lock:
                item = self.inbox.queued.pop(event.enqueue_id, None)
                self.inbox.wrapped.pop(event.enqueue_id, None)
            if item:
                self._user_spoke()
                self._emit("delivered", {"kind": item[0], "text": item[1]})

    def listens_to(self, event) -> bool:
        return isinstance(event, EnqueuedMessagesEvent)

    # ======================================================== 4. COMPRESS ===

    def tokens(self, messages) -> int:
        return self.meter.tokens(messages)

    async def process_history(self, ctx: RunContext[Any], messages: list[ModelMessage]) -> list[ModelMessage]:
        """Checkpoint 1, before every model call: measure, prune/trim when nearing budget, and ask for a summary if still too big."""
        self._measure_fixed(ctx)
        self.meter.calibrate(messages)
        messages = self._save_long_prompts(ctx, messages)
        before = self.meter.tokens(messages)
        if before >= self.trim_at * self.budget:
            ws = workspace.current()
            messages, pruned = prune_superseded(messages, root=ws.root if ws is not None else None)
            if pruned:
                after_prune = self.meter.tokens(messages)
                self._emit("pruned", {"count": pruned, "before": before, "after": after_prune})
                before = after_prune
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
        params = self._own_rules_only(getattr(ctx, "model_request_parameters", None))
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
        if request.reason == "manual":
            self.compact_wanted = None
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

        if self.hooks is not None:
            pre_res = await self.hooks.trigger("PreCompact", {
                "before_tokens": before, "forced": force, "focus": request.focus, "messages": len(messages),
            })
            for hr in pre_res:
                if hr.blocked:
                    report["error"] = f"blocked by PreCompact hook: {hr.reason or hr.output or f'exit {hr.exit_code}'}"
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

        prompt = "" if current_task(tail) else current_task(head)
        summary += kept_record(head, prompt, min(ASKED_ALL, int(0.04 * self.budget * self.meter.chars_per_token)))
        if prompt:
            summary += CURRENT_TASK + prompt
        lead = leading_system_parts(messages)
        part = CompactionPart(content=summary)
        result = [ModelRequest(parts=[*lead, part]), *tail]
        used_model = self.summary_model or request.conversation_request.model
        report.update(
            summarized=len(head),
            after=self.meter.tokens(result),
            summary=summary,
            model=str(getattr(used_model, "model_name", "") or ""),
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
        )
        self.last_report = report
        if self.hooks is not None:
            post_res = await self.hooks.trigger("PostCompact", {
                "before_tokens": before, "after_tokens": report["after"],
                "summarized": len(head), "forced": force,
            })
            for hr in post_res:
                if hr.additional_context:
                    self.add_hook_context(hr.additional_context)
        self._emit("compacted", report)
        return CompactionResult(messages=result, part=part, handler="swarm_summary", usage=usage,
                                kept_from=1, metadata={"summarized_messages": len(head)})

    async def _summarize(self, head, focus, conversation_model) -> tuple[str, RequestUsage]:
        """One summary of `head`. What is too long for the model that writes it is read in parts, each with the summary so far:
        with a window of a million tokens, or after a change to a smaller model, one request would lose most of the middle.
        An answer that is much too short for what it was given is asked for once more, in smaller parts."""
        model = self.summary_model or conversation_model
        room = self._summary_room()
        size = sum(min(SUMMARY_PIECE, len(part_text(p))) for m in head for p in m.parts if not isinstance(p, LiveContextPart))
        text, used = await self._read_for_summary(head, focus, model, room, size)
        if is_thin(text, size):
            try:
                again, usage = await self._read_for_summary(head, focus, model, min(room, max(SUMMARY_PART_UNKNOWN, size // 3 + SUMMARY_PIECE)), size)
                text, used = max(text, again, key=len), used + usage
            except Exception:                    # a rate limit, for example: the first one is better than none
                pass
        return text, used

    async def _read_for_summary(self, head, focus, model, room: int, size: int) -> tuple[str, RequestUsage]:
        text, used = "\n\n".join(split_summary(p.content)[0] for m in head for p in m.parts if isinstance(p, CompactionPart) and p.content), RequestUsage()
        parts = summary_parts(head, room)
        words = 500 if size < 60_000 else 900 if size < 200_000 else 1400
        seen: list[ModelMessage] = []
        for i, part in enumerate(parts, 1):
            seen += part
            asked = "\n".join(f"- {_clip(a, 120)}" for a in asked_so_far(seen)[-max(5, room // 3_500):])
            end = (f"\n\nNow write the summary, in at most {words} words. " + (f"Focus on: {focus}\n" if focus else "")
                   + (f"These are the user's requests until here. Leave none out, and don't carry them out:\n{asked}" if asked else ""))
            if len(parts) > 1:
                self._emit("compacting", {"on": True, "part": i, "parts": len(parts)})
            transcript = render_history_as_data(
                part, tag=TRANSCRIPT_TAG, max_chars=room, keep="head_and_tail", part_max_chars=SUMMARY_PIECE,
                include=lambda p: not isinstance(p, (LiveContextPart, CompactionPart)))
            ask = (f"This is the summary of the session until here:\n\n{text}\n\nThis is how it went on. Write one summary of all of it, "
                   "and keep what still matters from the first one:\n\n" if text else "Summarize this session so far:\n\n")
            text, usage = await self._summary_of((f"Focus on: {focus}\n\n" if focus else "") + ask + transcript + end, model)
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
        self.want_compact(focus)
        run.request_compaction(reason="manual", focus=focus or None)
        return True

    def want_compact(self, focus: str = "") -> None:
        """Asked for during a turn. It stays wanted until it was done: after the last answer there is no next request."""
        self.compact_wanted = "; ".join(dict.fromkeys(filter(None, (self.compact_wanted, focus))))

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


# ------------------------------------------------------- history helpers ---

def _unknown_args(tool_def, args) -> list[str]:
    """Arguments the model made up, for a tool that takes only its own."""
    schema = getattr(tool_def, "parameters_json_schema", None) or {}
    if schema.get("additionalProperties", True) is not False:
        return []
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            return []
    return [k for k in args if k not in schema.get("properties", {})] if isinstance(args, dict) else []


def _takes(tool_def, extra: list[str]) -> str:
    own = ", ".join(tool_def.parameters_json_schema.get("properties", {})) or "nothing"
    return f"{tool_def.name} has no argument {', '.join(f'`{str(k)[:40]}`' for k in extra[:5])}. It takes: {own}."


def _cut_off(args: Any) -> bool:
    if isinstance(args, str) and args.strip():
        try:
            json.loads(args)
        except ValueError:
            return True
        return False
    return not args


def said_to_model(messages) -> str:
    """What the user wrote and what tools have read, without swax's own notes and without the model's words."""
    return "\n".join(str(part.content) for m in messages if isinstance(m, ModelRequest) for part in m.parts
                     if type(part) in (UserPromptPart, ToolReturnPart) and not str(part.content).startswith(OLD_YEAR_START))


def last_words_of_user(messages) -> str:
    """What the person typed last, or "" ."""
    for m in reversed(messages):
        for part in reversed(m.parts) if isinstance(m, ModelRequest) else ():
            if type(part) is UserPromptPart:
                c = part.content
                return c if isinstance(c, str) else "\n".join(x for x in c if isinstance(x, str))
    return ""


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


def _clip(text: str, most: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= most else text[:most].rstrip() + "…"


def split_summary(content: str) -> tuple[str, list[str], list[str], str]:
    """A summary as `compact_history` wrote it: (what the model wrote, the requests, the files, the current task)."""
    content, _, task = content.partition(CURRENT_TASK)
    content, _, files = content.partition(WRITTEN)
    story, _, asked = content.partition(ASKED)
    items = lambda text: [line[2:] for line in text.splitlines() if line.startswith("- ")]
    return story, items(asked), items(files), task


def asked_so_far(messages) -> list[str]:
    """Every request of the user, shortened, the oldest first: also out of an earlier summary."""
    out: list[str] = []

    def add(text: str) -> None:
        text = _clip(text, ASKED_EACH if out else ASKED_FIRST)
        if text and (not out or out[-1] != text):
            out.append(text)

    for m in messages:
        for p in m.parts:
            if isinstance(p, UserPromptPart):
                items = [p.content] if isinstance(p.content, str) else p.content
                text = "\n".join(i for i in items if isinstance(i, str))
                for note in (STEER_NOTE, BTW_NOTE):
                    text = text.removeprefix(note)
                add(text)
            elif isinstance(p, CompactionPart) and p.content:
                _, asked, _, task = split_summary(p.content)
                out += asked
                add(task)
    return out


def written_so_far(messages) -> list[str]:
    """Files that the agent wrote, moved or deleted, each once, the latest last."""
    out: dict[str, None] = {}
    for m in messages:
        for p in m.parts:
            names = []
            if isinstance(p, CompactionPart) and p.content:
                names = split_summary(p.content)[2]
            elif isinstance(p, ToolCallPart) and p.tool_name in ("write_file", "str_replace", "multi_edit", "move_path", "delete_path"):
                args = _call_args_dict(p)
                names = [str(args.get(k)) for k in ("file_path", "path", "source", "destination", "src", "dst") if args.get(k)]
            for name in names:
                out.pop(name, None)
                out[name] = None
    return list(out)


def kept_record(messages, current: str, room: int) -> str:
    """What must not depend on how well a model sums up: the requests in the user's own words, and the files."""
    asked, files = asked_so_far(messages), written_so_far(messages)[-WRITTEN_FILES:]
    if asked and current and asked[-1] in (_clip(current, ASKED_EACH), _clip(current, ASKED_FIRST)):
        asked.pop()                              # it follows in full
    while len(asked) > 2 and sum(len(a) + 3 for a in asked) > room:
        asked.pop(1)                             # the first says what this is about, the latest what counts now
    if asked and len(asked[0]) > max(ASKED_EACH, room):
        asked[0] = _clip(asked[0], max(ASKED_EACH, room))
    return ((ASKED + "\n".join(f"- {a}" for a in asked)) if asked else "") + ((WRITTEN + "\n".join(f"- {f}" for f in files)) if files else "")


def is_thin(summary: str, size: int) -> bool:
    """`size`: characters of the session that it sums up."""
    return size >= THIN_FROM and len(summary) < min(2_000, 700 + size // 300)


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
    args = dict(_call_args_dict(part))
    changed = False
    for key in ("content", "old", "new"):
        value = args.get(key)
        if isinstance(value, str) and len(value) > TRIM_ARG_CHARS:
            args[key] = value[:200] + f"\n… [{len(value)} characters trimmed from the history]" + _names_in(value)
            changed = True
    return replace(part, args=args) if changed else part


PRUNE_MIN_CHARS = 300
_SUPERSEDE_EDIT_TOOLS = {"write_file": "file_path", "str_replace": "path", "multi_edit": "path", "delete_path": "path"}


def _norm_key(raw_path: str, root: Path | None) -> str:
    if not raw_path:
        return ""
    p = Path(raw_path)
    try:
        resolved = (root / p).resolve() if (root is not None and not p.is_absolute()) else p.resolve()
        return str(resolved).lower() if os.name == "nt" else str(resolved)
    except OSError:
        return raw_path.replace("\\", "/").lower()


def _call_args_dict(part: ToolCallPart) -> dict[str, Any]:
    if hasattr(part, "args_as_dict"):
        try:
            d = part.args_as_dict()
            return d if isinstance(d, dict) else {}
        except Exception:
            pass
    return part.args if isinstance(part.args, dict) else {}


def _read_bounds(args: dict[str, Any]) -> tuple[int, int]:
    try:
        offset = max(1, int(args.get("offset") or 1))
    except (TypeError, ValueError):
        offset = 1
    raw_lim = args.get("limit")
    if raw_lim is None:
        return offset, 2000  # local.MAX_READ_LINES; never assume unbounded reads past line 2000
    try:
        return offset, max(1, min(2000, int(raw_lim)))
    except (TypeError, ValueError):
        return offset, 2000


_READ_LINES_RE = re.compile(r"\[lines\s+(\d+)-(\d+)\s+of\s+(\d+)(?:[:\]])")


def _actual_read_range(args: dict[str, Any], result_text: str) -> tuple[int, int] | None:
    """Actual half-open line range `[start, end_excl)` returned by `read_file`.

    Uses `read_file`'s `[lines a-b of N...]` footer when present so a read that hit the
    100 KB / 2,000-line cap never pretends to cover lines that were not actually returned.
    Returns None when the output was offloaded/truncated without exact line bounds.
    """
    matches = list(_READ_LINES_RE.finditer(result_text))
    if matches:
        m = matches[-1]
        start, end = int(m.group(1)), int(m.group(2))
        return (start, end + 1) if end >= start else None
    if "[Output" in result_text or ".agent/scratch/" in result_text:
        return None
    offset, limit = _read_bounds(args)
    line_count = len(result_text.splitlines())
    if line_count == 0:
        return None
    return offset, offset + min(limit, line_count)


def prune_superseded(
    messages: list[ModelMessage],
    *,
    root: Path | None = None,
    keep_steps: int = 1,
) -> tuple[list[ModelMessage], int]:
    """Lossless trajectory reduction before L1 trim: replace older tool returns only when
    strictly superseded by a later successful call covering the same content (a later `read_file`
    that actually returned the same lines, or a later identical `run_tests`), leaving edits and
    the latest `keep_steps` responses untouched."""
    responses = [i for i, m in enumerate(messages) if isinstance(m, ModelResponse)]
    if len(responses) <= keep_steps:
        return messages, 0
    cutoff = responses[-keep_steps] if keep_steps else len(messages)

    call_info: dict[str, tuple[str, dict[str, Any], int]] = {}
    return_ok: dict[str, bool] = {}
    return_text: dict[str, str] = {}
    for idx, msg in enumerate(messages):
        if isinstance(msg, ModelResponse):
            for p in msg.parts:
                if isinstance(p, ToolCallPart) and p.tool_call_id:
                    call_info[p.tool_call_id] = (p.tool_name, _call_args_dict(p), idx)
        elif isinstance(msg, ModelRequest):
            for p in msg.parts:
                if isinstance(p, ToolReturnPart) and p.tool_call_id:
                    txt = part_text(p)
                    return_text[p.tool_call_id] = txt
                    return_ok[p.tool_call_id] = not txt.startswith(("Error", "[Permission denied", "[Guardrail blocked", "[Blocked by", "[Skipped"))

    reads_by_path: dict[str, list[tuple[int, int, int]]] = {}
    latest_tests: dict[str, int] = {}

    for cid, (tname, targs, idx) in call_info.items():
        if not return_ok.get(cid, False):
            continue
        if tname == "read_file":
            key = _norm_key(str(targs.get("file_path") or targs.get("path") or ""), root)
            bounds = _actual_read_range(targs, return_text.get(cid, "")) if key else None
            if key and bounds is not None:
                reads_by_path.setdefault(key, []).append((idx, bounds[0], bounds[1]))
        elif tname == "run_tests":
            tkey = repr(sorted(targs.items(), key=str))
            latest_tests[tkey] = max(latest_tests.get(tkey, -1), idx)

    if not reads_by_path and not latest_tests:
        return messages, 0

    out: list[ModelMessage] = []
    count = 0
    for i, msg in enumerate(messages):
        if i >= cutoff or not isinstance(msg, ModelRequest):
            out.append(msg)
            continue
        parts = []
        changed = False
        for p in msg.parts:
            if (isinstance(p, ToolReturnPart) and p.tool_call_id
                    and len(part_text(p)) >= PRUNE_MIN_CHARS
                    and not part_text(p).startswith(STUB_PREFIX)):
                tname, targs, call_idx = call_info.get(p.tool_call_id, ("", {}, -1))
                stub = ""
                if tname == "read_file":
                    raw = str(targs.get("file_path") or targs.get("path") or "")
                    key = _norm_key(raw, root)
                    label = Path(raw).name or raw
                    my_bounds = _actual_read_range(targs, return_text.get(p.tool_call_id, "")) if key else None
                    if key and my_bounds is not None:
                        my_start, my_end = my_bounds
                        if any(r_idx > call_idx and r_start <= my_start and r_end >= my_end
                               for r_idx, r_start, r_end in reads_by_path.get(key, ())):
                            stub = f"{STUB_PREFIX}: superseded read_file({label}) — covered by a later read.]"
                elif tname == "run_tests":
                    tkey = repr(sorted(targs.items(), key=str))
                    if latest_tests.get(tkey, -1) > call_idx:
                        stub = f"{STUB_PREFIX}: superseded run_tests output — replaced by a later identical run.]"
                if stub:
                    p = replace(p, content=stub)
                    count += 1
                    changed = True
            parts.append(p)
        out.append(replace(msg, parts=parts) if changed else msg)
    return out, count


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
    responses = [i for i, m in enumerate(messages) if isinstance(m, ModelResponse)]
    if keep_steps and len(responses) >= keep_steps:
        limit_k = responses[-keep_steps]
        if force:
            candidates = [k for k in points if k >= limit_k] or [points[-1]]
        else:
            candidates = [k for k in points if k <= limit_k] or [points[0]]
    else:
        candidates = points
    rest = [0] * (len(messages) + 1)            # characters from message k to the end, counted once: a chat can have thousands of steps
    for k in range(len(messages) - 1, -1, -1):
        rest[k] = rest[k + 1] + chars(messages[k:k + 1])
    cut = next((k for k in candidates if int(rest[k] / meter.chars_per_token) <= keep_tokens), candidates[-1])
    gain = int((rest[0] - rest[cut]) / meter.chars_per_token)
    return cut if gain >= min_gain else None
