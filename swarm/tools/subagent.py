"""Ephemeral Subagents (`task`): exploration & verification that happens in a disposable context.

Four structural rules:
  1. Empty history         — born on call, discarded on return (only the final report crosses back).
  2. Structural WITHHELD   — no `task` (no recursion), no `write_todos` (never touches main's plan),
                             no file-editing/write/delete/swarm/network tools.
  3. Same engine & guards  — reuses Harness + ContextEngineering + parent Workspace root + Sandbox
                             + PermissionPolicy (never a privilege or sandbox escape).
  4. Production safeguards — MAX_TURNS=12 with graceful partial-findings fallback, a timeout,
                             cancellation propagation from parent.stop(), report length cap,
                             and token usage rollup into the parent's session totals.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from swarm.tools.toolbox import LOCAL_TOOLS, Toolbox
from swarm.workspace import Workspace

if TYPE_CHECKING:
    from swarm.harness import Harness

MAX_TURNS = 12
SUBAGENT_BUDGET = 32_000
DEFAULT_TIMEOUT = 180.0          # seconds without any sign of life: a slow or busy model is not a stuck one
LONGEST = 900.0                  # seconds in all
MAX_REPORT_CHARS = 6_000
TOOL_NAMES = ["task"]

# Structural tool sets (disjoint from WITHHELD)
EXPLORE_TOOL_NAMES = frozenset({
    "list_dir", "repo_map", "file_info", "read_file", "grep", "glob",
    "git_status", "git_diff", "git_log", "env_check",
})
VERIFY_TOOL_NAMES = EXPLORE_TOOL_NAMES | frozenset({"bash", "powershell", "run_tests"})

# Structurally withheld from every ephemeral subagent (cannot recurse, cannot edit, cannot touch todos)
WITHHELD = frozenset({
    "task", "write_todos",
    "write_file", "str_replace", "multi_edit", "move_path", "delete_path",
    "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list",
    "http_request", "open_page", "send_message", "list_peers",
    "spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent", "swarm_run", "merge_agent",
    "board_read", "board_add_task", "board_claim_task", "board_complete_task", "board_post_finding",
})


Mode = Literal["explore", "verify", "review"]
REVIEW_TURNS = 24


def subagent_prompt(root, mode: Mode = "explore") -> str:
    if mode == "review":
        role = "You are a reviewer. You read a change somebody else made for a user, and find out whether it does what the user asked for."
        how = ("- Read the changed functions whole, and who calls them, with read_file and grep.\n"
               "- If you can run commands: run the tests once, and small commands for what you doubt. If you can't, work it out from the code.\n"
               "- You never change a file of the project, its data or its settings.")
    elif mode == "verify":
        role = (
            "You are a verification subagent. You were given a self-contained check/test task "
            "by a lead agent. Run the requested checks, inspect failures, and report concise findings."
        )
        how = (
            "- Use bash / powershell (within the active sandbox & permissions) plus read_file / grep "
            "to reproduce or verify behavior.\n"
            "- Never modify source files; report failures with exact test names, error lines, and root cause."
        )
    else:
        role = (
            "You are an exploration subagent. You were given one question by a lead agent "
            "and you answer it. That is the whole job."
        )
        how = (
            "- Use list_dir, glob, grep, file_info, read_file, git_status/diff/log, and read_skill "
            "to find out what is actually true.\n"
            "- You are strictly read-only: read and report, never try to edit anything."
        )
    return (
        f"{role}\n\n"
        "You cannot see the conversation that spawned you, and the lead agent cannot see your "
        "intermediate tool calls. Only your final message crosses back, so it must stand on its own.\n\n"
        f"You are working in {root}. Search inside it. Never scan / or the home directory.\n\n"
        f"How to work:\n{how}\n"
        "- Search efficiently in focused steps and stop as soon as you can answer.\n\n"
        "Your final message is the entire report and the only thing the lead agent pays tokens for — "
        "keep it tight (aim for under 150 words). Findings only: file paths with line numbers, names, "
        "values. No preamble, no restating the question, no long code blocks. Say plainly what you "
        "could not find; a gap is useful, a guess is not."
    )


def build_subagent_toolbox(mode: Mode = "explore", commands: bool = True) -> Toolbox:
    """Build a structurally restricted Toolbox holding ONLY allowed read-only (or verify) tools."""
    allowed = EXPLORE_TOOL_NAMES if mode == "explore" or not commands else VERIFY_TOOL_NAMES
    assert not (allowed & WITHHELD), "Subagent allowed set must remain disjoint from WITHHELD"
    selected = [fn for fn in LOCAL_TOOLS if fn.__name__ in allowed]
    tb = Toolbox(local=False, mcp_config=None, enable_mcp=False)
    tb.add_toolset("subagent_local", FunctionToolset(selected, id="subagent_local"),
                   [fn.__name__ for fn in selected])
    return tb


@dataclass
class SubagentResult:
    sub_id: str
    mode: str
    model_name: str
    report: str
    steps: int
    seconds: float
    usage: Any = None
    partial: bool = False
    cancelled: bool = False
    timed_out: bool = False
    error: str = ""                 # why it broke off


def _cap_report(text: str) -> str:
    clean = (text or "").strip()
    if len(clean) <= MAX_REPORT_CHARS:
        return clean
    return clean[:MAX_REPORT_CHARS] + f"\n… [subagent report capped at {MAX_REPORT_CHARS} chars]"


async def run_subagent(
    parent: "Harness",
    description: str,
    *,
    mode: Mode = "explore",
    model: str | object | None = None,
    max_turns: int = MAX_TURNS,
    timeout: float = DEFAULT_TIMEOUT,
) -> SubagentResult:
    """Run an ephemeral subagent in the parent's workspace root & security context, discarding its history."""
    from swarm.harness import Harness

    sub_id = f"sub-{uuid.uuid4().hex[:6]}"
    started = time.perf_counter()
    if model is not None:
        resolved_model = model
    else:
        from swarm.providers import fast_model_spec
        env_sub = (os.environ.get("SWAX_SUBAGENT_MODEL") or "").strip()
        fast_sub = fast_model_spec(getattr(parent, "model_spec", None)) if mode == "explore" else None
        borrowing = parent.model is not getattr(parent, "own_model", parent.model)
        resolved_model = parent.model if borrowing else env_sub or fast_sub or parent.model

    # Inherits parent's root & OS/Docker sandbox, with an isolated disposable scratch folder
    sub_ws = Workspace(root=parent.workspace.root, name=sub_id, sandbox=parent.workspace.sandbox)
    # nobody asked for the review, so it must not ask the user for each of its commands: there it only reads
    free = getattr(parent.ce.permissions, "mode", "yolo") == "yolo"
    tb = build_subagent_toolbox(mode, commands=mode != "review" or free)

    limit: asyncio.Timeout | None = None
    loop, end = asyncio.get_running_loop(), 0.0

    broke = ""

    def _on_child_event(kind: str, data: dict) -> None:
        nonlocal broke
        if kind == "error":
            broke = f"{type(data.get('exc')).__name__}: {data.get('exc')}"[:300]
        if limit is not None and not limit.expired():
            try:                                        # it lives: the time starts again, up to the end
                limit.reschedule(min(loop.time() + quiet, end))
            except RuntimeError:                        # it is just ending
                pass
        if kind == "tool_start":
            parent._emit("subagent_tool", {"id": sub_id, "mode": mode, "tool": data["tool"], "args": data["args"]})

    quiet = max(0.05, float(timeout))
    child = Harness(
        resolved_model,
        budget=min(max(SUBAGENT_BUDGET, parent.ce.budget // 4), parent.ce.budget),
        toolbox=tb,
        listener=_on_child_event,
        workspace=sub_ws,
        prompt=subagent_prompt(sub_ws.root, mode),
        sandboxed=False,
        include_skills_tool=True,
        include_todos=False,                # structurally withholds write_todos!
        max_steps=max_turns,
        max_tool_concurrency=6,             # parallel read-only batches; mutating/shell tools serialize via _serial_lock
        permissions=parent.ce.permissions,  # same PermissionPolicy: never a privilege escalation!
        guardrails=parent.guardrails.clone_for_child() if parent.guardrails is not None else None,  # isolated turn counters!
    )

    child.is_helper = True
    if resolved_model is parent.model:
        child.model_name = parent.model_name            # with its provider, so it gets the same effort
    parent._emit("subagent_start", {
        "id": sub_id, "mode": mode, "model": child.model_name,
        "description": "Read the change with fresh eyes, and try it" if mode == "review" else description})
    parent._child_subagents.add(child)

    timed_out = False
    output: str | None = None
    try:
        async with child:
            try:
                end = loop.time() + max(LONGEST, quiet)
                async with asyncio.timeout(quiet) as limit:
                    output = await child.turn(description, by_person=False)
            except TimeoutError:
                timed_out = True
                child.stop()
    finally:
        parent._child_subagents.discard(child)
        child.toolbox.kill_running(sub_ws)
        child.toolbox.kill_all_background(sub_ws)
        # Clean up throwaway scratch folder so disposable subagents leave zero disk clutter
        if sub_ws._scratch is not None and sub_ws._scratch.is_dir():
            shutil.rmtree(sub_ws._scratch, ignore_errors=True)

    seconds = time.perf_counter() - started
    partial = False
    cancelled = child.last_cancelled

    if cancelled:
        report = "(subagent stopped by the user.)"
        if child.last_partial_text:
            partial = True
            report = f"(subagent stopped before finishing. Partial findings below.)\n\n{child.last_partial_text}"
    elif timed_out:
        partial = True
        if child.last_partial_text:
            report = (f"(subagent timed out after {int(seconds)}s. Partial findings below.)\n\n"
                      f"{child.last_partial_text}")
        else:
            report = f"(subagent timed out after {int(seconds)}s with nothing to report.)"
    elif child.last_hit_limit:
        partial = True
        if child.last_partial_text:
            report = (f"(stopped after {max_turns} turns, before finishing. Partial findings below — "
                      f"narrow the question and ask again.)\n\n{child.last_partial_text}")
        else:
            report = f"(stopped after {max_turns} turns with nothing to report.)"
    elif broke:
        partial = bool(child.last_partial_text)
        report = f"(the subagent broke off: {broke})" + (f"\n\nWhat it had so far:\n\n{child.last_partial_text}" if partial else "")
    else:
        report = (output or child.last_partial_text or "(the subagent came back with nothing)").strip()

    report = _cap_report(report)
    result = SubagentResult(
        sub_id=sub_id, mode=mode, model_name=child.model_name, report=report,
        steps=child.last_steps, seconds=seconds, usage=child.last_usage,
        partial=partial, cancelled=cancelled, timed_out=timed_out, error=broke,
    )
    parent._emit("subagent_done", {
        "id": sub_id, "mode": mode, "model": child.model_name,
        "steps": result.steps, "seconds": seconds, "usage": result.usage,
        "partial": partial, "cancelled": cancelled, "timed_out": timed_out,
    })
    return result


def reviewer(parent: "Harness") -> Callable[[str], Any]:
    """Who looks at a change before the turn ends (swarm/context/review.py). It never breaks the turn."""
    async def read(question: str) -> str:
        try:
            result = await run_subagent(parent, question, mode="review", max_turns=REVIEW_TURNS)
            broke = result.error or ("it took too long" if result.timed_out and "PROBLEMS" not in result.report else "")
        except Exception as exc:
            broke = type(exc).__name__
        if broke:                               # no model, no memory, a broken tool: the work itself is done
            parent._emit("went_on", {"text": f"The change could not be read again ({broke[:120]}). The answer comes without it."})
            return ""
        return "" if result.cancelled else result.report
    return read


def subagent_toolset(get_parent: Callable[[], "Harness"]) -> FunctionToolset:
    """Expose `task(description, mode)` to a lead agent (never attached to subagents themselves)."""

    async def task(description: str, mode: Literal["explore", "verify"] = "explore") -> str:
        """Hand a self-contained exploration or verification question to a fresh subagent with its own
        disposable context window (MAX_TURNS=12), and get back only its concise findings report.

        Use this to locate where features live, trace behavior across 3+ files, survey modules,
        or run noisy test suites (`mode='verify'`) without filling your main context with dozens
        of tool results. It cannot see your conversation, so include every detail it needs.
        It never edits files; do your own editing.

        Args:
            description: Standalone question: what to find out, where to start looking, and what to report.
            mode: 'explore' (default, strictly read-only) or 'verify' (also allows bash/powershell checks).
        """
        desc = (description or "").strip()
        if not desc:
            raise ModelRetry("Provide a clear, standalone `description` for the subagent.")
        chosen: Literal["explore", "verify"] = "verify" if mode == "verify" else "explore"
        parent = get_parent()
        try:
            res = await run_subagent(parent, desc, mode=chosen)
            return res.report
        except Exception as exc:
            return f"Error running subagent: {type(exc).__name__}: {exc}"

    return FunctionToolset([task], id="subagent")
