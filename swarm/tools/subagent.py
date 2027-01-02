"""Ephemeral & Custom Subagents (`task`): exploration, verification, planning, and specialized workers.

Four structural rules:
  1. Isolated history      — born empty on call (or explicitly resumed via `resume=<sub_id>`),
                             only the concise final report crosses back to the lead agent.
  2. Structural safety     — `NEVER_IN_SUBAGENT` (no `task` recursion, no `write_todos`, no swarm
                             spawning/messaging) is structurally withheld from every subagent.
                             Built-in `explore`/`verify`/`plan`/`review` further withhold all write tools.
  3. Same engine & guards  — reuses Harness + ContextEngineering + parent Workspace root (or isolated
                             git worktree) + Sandbox + monotonic PermissionPolicy (a subagent can only
                             restrict permissions relative to its parent, never escalate).
  4. Production safeguards — MAX_TURNS=12 (or per-agent `maxTurns`) with graceful partial-findings
                             fallback, timeout with sign-of-life rescheduling, cancellation propagation
                             from parent.stop(), report length cap, and token usage rollup.
"""

from __future__ import annotations

import asyncio
import copy
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from swarm.context import agents_def as _agents_def
from swarm.security import own_git
from swarm.tools.toolbox import LOCAL_TOOLS, Toolbox
from swarm.workspace import Workspace

if TYPE_CHECKING:
    from swarm.context.agents_def import AgentDef
    from swarm.harness import Harness

MAX_TURNS = 12
SUBAGENT_BUDGET = 32_000
DEFAULT_TIMEOUT = 180.0          # seconds without any sign of life: a slow or busy model is not a stuck one
LONGEST = 900.0                  # seconds in all
MAX_REPORT_CHARS = 6_000
MAX_RESUMABLE_SESSIONS = 10
TOOL_NAMES = ["task"]

# Structural tool sets (disjoint from WITHHELD)
EXPLORE_TOOL_NAMES = frozenset({
    "list_dir", "repo_map", "file_info", "read_file", "grep", "glob",
    "git_status", "git_diff", "git_log", "env_check",
})
VERIFY_TOOL_NAMES = EXPLORE_TOOL_NAMES | frozenset({"bash", "powershell", "run_tests"})

# Structurally withheld from built-in read-only/verify ephemeral subagents (cannot recurse, cannot edit, cannot touch todos)
WITHHELD = frozenset({
    "task", "write_todos",
    "write_file", "str_replace", "multi_edit", "move_path", "delete_path",
    "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list",
    "http_request", "open_page", "send_message", "list_peers",
    "spawn_agent", "message_agent", "wait_for_agents", "list_agents", "close_agent", "swarm_run", "merge_agent",
    "board_read", "board_add_task", "board_claim_task", "board_complete_task", "board_post_finding",
})

Mode = Literal["explore", "verify", "review", "plan"]
REVIEW_TURNS = 24


class _NobodyToAsk:
    """For a check that swax does by itself: the user did not ask for it, so it does not ask the user."""

    async def ask_permission(self, req: Any) -> Any:
        from swarm.security.permissions import PermissionDecision
        return PermissionDecision(action="deny", reason=f"{req.reason}, and nobody can be asked during this check. Go on with the files of the project, with their exact names")


def restrict_permissions(parent_perms: Any, requested_mode: str) -> Any:
    """Monotonically narrow a parent's PermissionPolicy for a subagent/worker.

    A subagent's `permissionMode` can ONLY restrict permissions relative to its parent
    (e.g. parent `auto-edit` -> subagent `plan` or `default`). Requesting a wider mode
    (e.g. `yolo` under a `default` parent) is silently ignored and the parent policy is kept.
    """
    if parent_perms is None or not requested_mode:
        return parent_perms
    req = requested_mode.strip().lower()
    rank = _agents_def.PERMISSION_RANK
    if rank.get(req, 99) > rank.get(getattr(parent_perms, "mode", "default"), 1):
        return parent_perms
    from swarm.security.permissions import NarrowedPolicy
    return NarrowedPolicy(parent_perms, req)


def subagent_prompt(
    root: Any,
    mode: Mode = "explore",
    *,
    agent_def: "AgentDef | None" = None,
    preloaded_skills: str = "",
    agent_memory: str = "",
    memory_path: Path | None = None,
) -> str:
    if agent_def is not None and agent_def.prompt and agent_def.source != "builtin":
        role_block = agent_def.prompt.strip()
        base = (
            f"{role_block}\n\n"
            "You cannot see the conversation that spawned you, and the lead agent cannot see your "
            "intermediate tool calls. Only your final message crosses back, so it must stand on its own.\n\n"
            f"You are working in {root}. Work inside it. Never scan / or the home directory.\n\n"
            "Keep your final report concise and actionable: file paths with line numbers, concrete findings, "
            "and plain statements of anything you could not verify."
        )
    elif mode == "review":
        role = "You are a reviewer. You read a change somebody else made for a user, and find out whether it does what the user asked for."
        how = ("- Read the changed functions whole, and who calls them, with read_file and grep.\n"
               "- If you can run commands: run the tests once, and small commands for what you doubt. If you can't, work it out from the code.\n"
               "- You never change a file of the project, its data or its settings.")
        base = _builtin_envelope(role, how, root)
    elif mode == "plan":
        role = (
            "You are a software architect and planning subagent. You were given a goal by a lead agent "
            "to inspect the relevant code and return a concrete, file-backed implementation plan."
        )
        how = (
            "- Use list_dir, glob, grep, file_info, read_file, git_status/diff/log to understand the exact code.\n"
            "- You are strictly read-only: never modify files.\n"
            "- Return ordered implementation steps with exact file paths, symbol names, edge cases, and verification steps."
        )
        base = _builtin_envelope(role, how, root)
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
        base = _builtin_envelope(role, how, root)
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
        base = _builtin_envelope(role, how, root)

    extras = [base]
    if preloaded_skills:
        extras.append(preloaded_skills)
    if agent_memory:
        extras.append(agent_memory)
    if memory_path is not None:
        extras.append(
            f"## Persistent Agent Memory Path\n"
            f"Your persistent memory file is `{memory_path}` (loaded automatically on future runs)."
        )
    return "\n\n".join(filter(None, extras))


def _builtin_envelope(role: str, how: str, root: Any) -> str:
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


def build_subagent_toolbox(
    mode: Mode = "explore",
    commands: bool = True,
    *,
    agent_def: "AgentDef | None" = None,
) -> Toolbox:
    """Build a structurally restricted Toolbox for a built-in or custom subagent."""
    if agent_def is None or (agent_def.source == "builtin" and not agent_def.disallowed_tools):
        allowed = EXPLORE_TOOL_NAMES if mode in ("explore", "plan") or not commands else VERIFY_TOOL_NAMES
        assert not (allowed & WITHHELD), "Subagent allowed set must remain disjoint from WITHHELD"
    else:
        if agent_def.tools:
            allowed_set = set(agent_def.tools)
        else:
            allowed_set = {fn.__name__ for fn in LOCAL_TOOLS}
        allowed_set -= _agents_def.NEVER_IN_SUBAGENT
        allowed_set -= set(agent_def.disallowed_tools)
        if mode == "review" and not commands:
            allowed_set -= {"bash", "powershell", "run_tests"}
        allowed = frozenset(allowed_set)
        assert not (allowed & _agents_def.NEVER_IN_SUBAGENT), "Subagent allowed set must remain disjoint from NEVER_IN_SUBAGENT"

    selected = [fn for fn in LOCAL_TOOLS if fn.__name__ in allowed]
    tb = Toolbox(local=False, mcp_config=None, enable_mcp=False)
    tb.add_toolset("subagent_local", FunctionToolset(selected, id="subagent_local"),
                   [fn.__name__ for fn in selected])
    return tb


def _git_head(cwd: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


# Ignored by git, and made again by the tool that made them. Anything else that git ignores (.env, a database,
# results, a build) may exist only in this worktree, so it counts as work.
_REMADE = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis", ".tox", ".nox", ".eggs", ".venv", "venv",
    "node_modules", ".parcel-cache", ".turbo", ".gradle", ".ds_store", "thumbs.db",
})
_OWN_NOTES = frozenset({"scratch", "worktrees", "pytest-tmp", "pytest-full.log", "history.txt", "permissions.json"})  # in .agent/


def _is_remade(rel: str) -> bool:
    parts = [p.lower() for p in rel.split("/") if p]
    if any(p in _REMADE or p.endswith((".pyc", ".pyo", ".egg-info")) for p in parts):
        return True
    return len(parts) > 1 and parts[0] == ".agent" and parts[1] in _OWN_NOTES


def ignored_work(wt_path: Path) -> list[str]:
    """Files and folders in a worktree that git ignores and nobody can make again. They go with the folder, without a trace.
    Raises when git can't tell."""
    st = subprocess.run(own_git.argv(wt_path, "status", "--porcelain", "-z", "--ignored", "--untracked-files=normal"), cwd=wt_path,
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=True)
    found: list[str] = []
    for entry in st.stdout.split("\0"):
        if not entry.startswith("!! "):
            continue
        rel = entry[3:]
        if _is_remade(rel):
            continue
        if rel.endswith("/"):                             # git names only the folder: look what is in it
            top = wt_path / rel
            inside = (f for f in top.rglob("*") if not f.is_dir())
            if not any(not _is_remade(f.relative_to(wt_path).as_posix()) for f in inside):
                continue
        found.append(rel)
    return found


def _worktree_has_changes(wt_path: Path, base_head: str) -> bool:
    """True if the worktree has uncommitted edits/untracked files, ignored files that can't be made again, new commits
    beyond base_head, or if git inspection fails (fail-safe: never treat git failure as 'clean')."""
    try:
        st = subprocess.run(own_git.argv(wt_path, "status", "--porcelain", "--untracked-files=normal"), cwd=wt_path,
                            capture_output=True, text=True, timeout=10)
        if st.returncode != 0:
            return True
        if st.stdout.strip():
            return True
        if ignored_work(wt_path):
            return True
        if base_head:
            rev = subprocess.run(
                ["git", "rev-list", "--count", "HEAD", f"^{base_head}"],
                cwd=wt_path, capture_output=True, text=True, timeout=10,
            )
            if rev.returncode != 0:
                return True
            if int((rev.stdout.strip() or "0")) > 0:
                return True
    except Exception:
        return True
    return False


def _branch_has_unique_commits(repo_root: Path, branch: str) -> bool:
    """True if `branch` has commits not reachable from any other branch/tag/remote ref (or if git fails)."""
    if not branch:
        return False
    full_ref = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
    try:
        refs_res = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes", "refs/tags"],
            cwd=repo_root, capture_output=True, text=True, timeout=10,
        )
        if refs_res.returncode != 0:
            return True
        all_refs = [r.strip() for r in refs_res.stdout.splitlines() if r.strip()]
        if full_ref not in all_refs:
            return False
        other_refs = [r for r in all_refs if r != full_ref]
        if not other_refs:
            return True
        rev = subprocess.run(
            ["git", "rev-list", "--count", full_ref, "--not", *other_refs],
            cwd=repo_root, capture_output=True, text=True, timeout=10,
        )
        if rev.returncode != 0:
            return True
        return int((rev.stdout.strip() or "0")) > 0
    except Exception:
        return True


def _cleanup_worktree(repo_root: Path, wt_path: Path, branch: str, *, delete_branch: bool = True) -> None:
    """Remove an unused clean worktree and (only if created in this run AND having no unique commits) its branch."""
    try:
        subprocess.run(
            own_git.argv(repo_root, "worktree", "remove", "--force", str(wt_path)),
            cwd=repo_root, capture_output=True, text=True, timeout=20,
        )
    except Exception:
        pass
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    if branch and delete_branch and not _branch_has_unique_commits(repo_root, branch):
        try:
            subprocess.run(
                ["git", "branch", "-d", branch],
                cwd=repo_root, capture_output=True, text=True, timeout=15,
            )
        except Exception:
            pass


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
    agent_name: str = ""
    worktree_branch: str = ""
    worktree_path: str = ""


def _cap_report(text: str) -> str:
    clean = (text or "").strip()
    if len(clean) <= MAX_REPORT_CHARS:
        return clean
    return clean[:MAX_REPORT_CHARS] + f"\n… [subagent report capped at {MAX_REPORT_CHARS} chars]"


def _resolve_subagent_model(
    parent: "Harness",
    *,
    explicit_model: str | object | None,
    agent_def: "AgentDef | None",
    mode: str,
    want_worktree: bool = False,
    task_text: str = "",
) -> str | object:
    if explicit_model is not None:
        return explicit_model
    borrowing = parent.model is not getattr(parent, "own_model", parent.model)
    if borrowing:
        return parent.model
    from swarm import budget as _budget_mod
    from swarm.providers import fast_model_spec
    parent_spec = getattr(parent, "model_spec", None)
    bc = getattr(parent, "budget", None)

    force_fast = False
    if agent_def is not None and agent_def.model and agent_def.model.lower() != "inherit":
        if agent_def.model.lower() == "fast":
            force_fast = True
        else:
            return agent_def.model

    env_sub = (os.environ.get("SWAX_SUBAGENT_MODEL") or "").strip()
    if env_sub and not force_fast:
        return env_sub

    if bc is not None and isinstance(parent_spec, str):
        bc.reload_if_changed()
        if bc.effective_route_mode() == "off":
            # Single-model strategy or per-chat pin: never silently switch subagents to another model
            if not force_fast:
                return parent.model
        elif force_fast or mode in ("explore", "plan"):
            sub_dec = _budget_mod.choose_subagent_route(
                parent_spec, bc.policy, worktree=want_worktree, task=task_text,
                force_fast=force_fast, pin_single=bc.pin_single,
            )
            if sub_dec is not None:
                return sub_dec.spec
            if bc.policy.pool:
                return parent.model

    if force_fast or mode in ("explore", "plan"):
        if bc is None or bc.effective_route_mode() != "off" or force_fast:
            fast_sub = fast_model_spec(parent_spec)
            if fast_sub:
                return fast_sub
    return parent.model


def _store_resumable(parent: "Harness", sub_id: str, entry: dict[str, Any]) -> None:
    sessions = getattr(parent, "_subagent_sessions", None)
    if not isinstance(sessions, dict):
        return
    sessions.pop(sub_id, None)
    sessions[sub_id] = entry
    while len(sessions) > MAX_RESUMABLE_SESSIONS:
        oldest = next(iter(sessions))
        sessions.pop(oldest, None)


async def run_subagent(
    parent: "Harness",
    description: str,
    *,
    mode: Mode = "explore",
    agent: str | None = None,
    agent_def_override: "AgentDef | None" = None,
    resume: str | None = None,
    isolation: str | None = None,
    model: str | object | None = None,
    max_turns: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> SubagentResult:
    """Run an ephemeral or custom subagent in the parent's workspace (or an isolated worktree)."""
    from swarm import paths as _paths
    from swarm.harness import Harness

    started = time.perf_counter()
    prior_history: list[Any] = []
    resumed_root: Path | None = None
    existing_branch = ""

    if resume:
        sessions = getattr(parent, "_subagent_sessions", {})
        saved = sessions.get(resume) if isinstance(sessions, dict) else None
        if not saved:
            msg = f"(cannot resume: unknown or expired subagent session {resume!r}.)"
            return SubagentResult(
                sub_id=resume, mode=mode, model_name=parent.model_name,
                report=msg, steps=0, seconds=0.0, error=f"Unknown subagent session {resume!r}",
            )
        sub_id = resume
        prior_history = list(saved.get("history") or [])
        if not agent and saved.get("agent_name"):
            agent = saved["agent_name"]
        if saved.get("mode") in ("explore", "verify", "review", "plan"):
            mode = saved["mode"]
        saved_root = saved.get("root")
        existing_branch = str(saved.get("worktree_branch") or "")
        if saved_root and Path(saved_root).is_dir() and (existing_branch or not saved.get("isolated")):
            resumed_root = Path(saved_root)
        elif saved.get("isolated"):
            isolation = "worktree"              # its copy is gone (nothing was changed in it, or it was merged): a new one, never the user's folder
            existing_branch = ""
    else:
        sub_id = f"sub-{uuid.uuid4().hex[:6]}"

    # Resolve custom or built-in AgentDef
    agent_def: AgentDef | None = agent_def_override
    if agent_def is not None:
        if agent_def.name in ("explore", "verify", "review", "plan"):
            mode = agent_def.name  # type: ignore[assignment]
    elif agent:
        agent_def = _agents_def.get_agent(agent, parent.workspace.root)
        if agent_def is None:
            avail = ", ".join(sorted(_agents_def.discover_agents(parent.workspace.root)))
            msg = f"(unknown subagent {agent!r}. Available agents: {avail})"
            return SubagentResult(
                sub_id=sub_id, mode=mode, model_name=parent.model_name,
                report=msg, steps=0, seconds=0.0, error=f"Unknown subagent {agent!r}",
            )
        if agent_def.name in ("explore", "verify", "review", "plan"):
            mode = agent_def.name  # type: ignore[assignment]
    else:
        agent_def = _agents_def.get_agent(mode, parent.workspace.root)

    effective_agent_name = agent_def.name if agent_def is not None else mode
    effective_max_turns = max_turns if max_turns is not None else (
        agent_def.max_turns if agent_def and agent_def.max_turns else MAX_TURNS
    )
    # Worktree isolation (explicit param or agent frontmatter `isolation: worktree`)
    want_worktree = (
        (isolation or "").strip().lower() == "worktree"
        or (agent_def is not None and agent_def.isolation == "worktree")
    )
    resolved_model = _resolve_subagent_model(
        parent, explicit_model=model, agent_def=agent_def, mode=mode,
        want_worktree=want_worktree, task_text=description,
    )
    work_root = resumed_root or parent.workspace.root
    created_worktree = False
    created_branch = False
    worktree_branch = existing_branch
    base_head = ""
    if want_worktree and resumed_root is None:
        from swarm.hub import make_worktree_info
        try:
            work_root, created_worktree, created_branch = await asyncio.to_thread(
                make_worktree_info, parent.workspace.root, sub_id
            )
            worktree_branch = f"swax/{sub_id}"
            base_head = await asyncio.to_thread(_git_head, work_root)
        except Exception as exc:
            msg = f"(worktree isolation unavailable: {exc})"
            return SubagentResult(
                sub_id=sub_id, mode=mode, model_name=parent.model_name,
                report=msg, steps=0, seconds=time.perf_counter() - started,
                error=str(exc), agent_name=effective_agent_name,
            )

    # Inherits parent's root (or isolated worktree) & OS/Docker sandbox, with an isolated disposable scratch folder
    sub_ws = Workspace(root=work_root, name=sub_id, sandbox=parent.workspace.sandbox)
    # Monotonic permission narrowing: a subagent can only restrict, never widen parent permissions
    child_perms = restrict_permissions(parent.ce.permissions, agent_def.permission_mode if agent_def else "")
    if mode == "review" and not agent and agent_def_override is None and child_perms is not None:
        child_perms = copy.copy(child_perms)
        child_perms.prompter = _NobodyToAsk()
    # nobody asked for the review, so it must not ask the user for each of its commands: there it only reads
    free = getattr(child_perms, "mode", "yolo") == "yolo"
    tb = build_subagent_toolbox(mode, commands=mode != "review" or free, agent_def=agent_def)

    preloaded_skills = (
        await _agents_def.load_preloaded_skills(
            agent_def, parent.workspace.root, permissions=child_perms, guardrails=parent.guardrails, hooks=parent.hooks)
        if agent_def and agent_def.skills else ""
    )
    agent_memory = (
        _agents_def.load_agent_memory(agent_def, parent.workspace.root)
        if agent_def and agent_def.memory else ""
    )
    mem_path = (
        _paths.agent_memory_file(agent_def.name, agent_def.memory, parent.workspace.root)
        if agent_def and agent_def.memory else None
    )

    limit: asyncio.Timeout | None = None
    loop, end = asyncio.get_running_loop(), 0.0
    broke = ""
    spent: dict[str, Any] = {}

    def _on_child_event(kind: str, data: dict) -> None:
        nonlocal broke
        if kind in ("done", "spent") and data.get("turn_usd") is not None:     # its own count: a subscription or a free tier costs nothing
            spent["turn_usd"] = spent.get("turn_usd", 0.0) + float(data["turn_usd"])
            spent["priced"] = spent.get("priced", True) and data.get("priced") is not False
        if kind == "error":
            broke = f"{type(data.get('exc')).__name__}: {data.get('exc')}"[:300]
        if limit is not None and not limit.expired():
            try:                                        # it lives: the time starts again, up to the end
                limit.reschedule(min(loop.time() + quiet, end))
            except RuntimeError:                        # it is just ending
                pass
        if kind == "tool_start":
            parent._emit("subagent_tool", {
                "id": sub_id, "mode": mode, "agent": effective_agent_name,
                "tool": data["tool"], "args": data["args"],
            })

    quiet = max(0.05, float(timeout))
    hook_extra = ""
    if parent.hooks is not None:
        sub_start_res = await parent.hooks.trigger("SubagentStart", {
            "sub_id": sub_id, "mode": mode, "agent": effective_agent_name,
            "model": str(resolved_model), "description": description[:500],
        })
        ctx_parts = [hr.additional_context for hr in sub_start_res if hr.additional_context]
        if ctx_parts:
            hook_extra = "## Hook Context\n" + "\n".join(ctx_parts)

    base_sub_prompt = subagent_prompt(
        sub_ws.root, mode,
        agent_def=agent_def,
        preloaded_skills=preloaded_skills,
        agent_memory=agent_memory,
        memory_path=mem_path,
    )
    if hook_extra:
        base_sub_prompt = f"{base_sub_prompt}\n\n{hook_extra}"

    child = Harness(
        resolved_model,
        budget=min(max(SUBAGENT_BUDGET, parent.ce.budget // 4), parent.ce.budget),
        toolbox=tb,
        listener=_on_child_event,
        workspace=sub_ws,
        prompt=base_sub_prompt,
        sandboxed=False,
        include_skills_tool=True,
        include_todos=False,                # structurally withholds write_todos!
        max_steps=effective_max_turns,
        max_tool_concurrency=6,             # parallel read-only batches; mutating/shell tools serialize via _serial_lock
        permissions=child_perms,            # same or stricter PermissionPolicy: never a privilege escalation!
        guardrails=parent.guardrails.clone_for_child(root=work_root) if parent.guardrails is not None else None,  # isolated turn counters + worktree root!
        effort_override=agent_def.effort if agent_def else "",
        omit_memory=bool(agent_def.omit_memory) if agent_def else False,
        omit_git=bool(agent_def.omit_git) if agent_def else False,
        is_helper=True,
        budget_controller=parent.budget,
    )
    if prior_history:
        child.history = prior_history

    child.is_helper, child.leader = True, parent
    refused: list[str] = []
    if parent.ce.search_elsewhere is not None:          # a helper asks nobody: the one that sent it can

        async def leave_to_parent(query: str, run: Any, call_id: str) -> str:
            if (q := " ".join(query.split())[:200]) not in refused:
                refused.append(q)
            return "You can't ask the user from here. The one who sent you is told which searches are left over, and can."
        child.ce.search_elsewhere = leave_to_parent
    child.journal = child.ce.journal = parent.journal
    if resolved_model is parent.model:
        child.model_name = parent.model_name            # with its provider, so it gets the same effort
    parent._emit("subagent_start", {
        "id": sub_id, "mode": mode, "agent": effective_agent_name, "model": child.model_name,
        "resumed": bool(resume), "worktree": bool(worktree_branch),
        "description": "Read the change with fresh eyes, and try it" if mode == "review" else description,
    })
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

    # Worktree lifecycle: clean up automatically if no files/commits changed; keep branch if modified
    kept_wt_path = ""
    if created_worktree:
        dirty = await asyncio.to_thread(_worktree_has_changes, work_root, base_head)
        if dirty:
            kept_wt_path = str(work_root)
        else:
            await asyncio.to_thread(
                _cleanup_worktree, parent.workspace.root, work_root, worktree_branch, delete_branch=created_branch
            )
            worktree_branch = ""
            work_root = parent.workspace.root
    elif worktree_branch and work_root.is_dir():
        kept_wt_path = str(work_root)

    # Save session for optional follow-up resume
    if child.history and mode != "review":
        _store_resumable(parent, sub_id, {
            "history": list(child.history),
            "agent_name": effective_agent_name,
            "mode": mode,
            "root": str(work_root),
            "worktree_branch": worktree_branch,
            "isolated": want_worktree or bool(existing_branch),
            "model_name": child.model_name,
        })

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
            report = (f"(stopped after {effective_max_turns} turns, before finishing. Partial findings below — "
                      f"narrow the question and ask again.)\n\n{child.last_partial_text}")
        else:
            report = f"(stopped after {effective_max_turns} turns with nothing to report.)"
    elif broke:
        partial = bool(child.last_partial_text)
        report = f"(the subagent broke off: {broke})" + (f"\n\nWhat it had so far:\n\n{child.last_partial_text}" if partial else "")
    else:
        report = (output or child.last_partial_text or "(the subagent came back with nothing)").strip()

    report = _cap_report(report)
    if refused:
        report += (f"\n\n(DuckDuckGo refused these searches of the helper: {', '.join(f'“{q}”' for q in refused[:5])}. If they still matter, "
                   "call web_search for them yourself: swax then asks the user whether you may search in their browser.)")
    result = SubagentResult(
        sub_id=sub_id, mode=mode, model_name=child.model_name, report=report,
        steps=child.last_steps, seconds=seconds, usage=child.last_usage,
        partial=partial, cancelled=cancelled, timed_out=timed_out, error=broke,
        agent_name=effective_agent_name, worktree_branch=worktree_branch, worktree_path=kept_wt_path,
    )
    parent._emit("subagent_done", {
        "id": sub_id, "mode": mode, "agent": effective_agent_name, "model": child.model_name,
        "steps": result.steps, "seconds": seconds, "usage": result.usage,
        "partial": partial, "cancelled": cancelled, "timed_out": timed_out,
        "worktree_branch": worktree_branch, **spent,
    })
    if parent.hooks is not None:
        await parent.hooks.trigger("SubagentStop", {
            "sub_id": sub_id, "mode": mode, "agent": effective_agent_name,
            "steps": result.steps, "seconds": round(seconds, 2),
            "partial": partial, "cancelled": cancelled, "timed_out": timed_out,
            "worktree_branch": worktree_branch,
        })
    return result


async def run_skill_fork(
    parent: "Harness",
    skill_name: str,
    arguments: str = "",
    *,
    model: str | object | None = None,
    max_turns: int | None = None,
) -> SubagentResult:
    """Execute a `context: fork` skill inside an isolated subagent honoring its agent, model, effort, and allowed-tools."""
    from swarm import workspace as _ws
    from swarm.context import skills as _skills

    root = parent.workspace.root
    with _ws.use(parent.workspace):
        sm = _skills.meta(skill_name, root)
        if sm is None:
            raise KeyError(f"Unknown skill: {skill_name}")
        cat = _skills.catalog(root)
        cat.called.add(sm.name)
        base = _agents_def.get_agent(sm.agent, root) if sm.agent else None
        skill_perms = restrict_permissions(parent.ce.permissions, base.permission_mode if base is not None else "")
        skill_body = await _skills.read_skill_async(
            sm.name,
            arguments=arguments,
            permissions=skill_perms,
            guardrails=parent.guardrails,
            hooks=parent.hooks,
        )

    tools = sm.allowed_tools or (base.tools if base is not None else ())
    chosen_model = sm.model or (base.model if base is not None else "")
    chosen_effort = sm.effort or (base.effort if base is not None else "")
    combined_prompt = "\n\n".join(filter(None, [
        base.prompt if base is not None else "",
        f"## Skill Instructions ({sm.name})\n{skill_body}",
    ]))
    spec = _agents_def.AgentDef(
        name=f"skill-{sm.name}",
        description=sm.description or f"Forked skill {sm.name}",
        prompt=combined_prompt,
        tools=tools,
        disallowed_tools=base.disallowed_tools if base is not None else (),
        model=chosen_model,
        effort=chosen_effort,
        max_turns=base.max_turns if base is not None else MAX_TURNS,
        permission_mode=base.permission_mode if base is not None else "",
        isolation=base.isolation if base is not None else "",
        omit_memory=base.omit_memory if base is not None else False,
        omit_git=base.omit_git if base is not None else False,
        source="user",
    )
    task_text = (
        f"Execute skill `{sm.name}` with arguments: {arguments}"
        if arguments else f"Execute skill `{sm.name}` according to your instructions."
    )
    mode: Mode = sm.agent if sm.agent in ("explore", "verify", "plan") else "explore"  # type: ignore[assignment]
    return await run_subagent(
        parent, task_text,
        mode=mode,
        agent_def_override=spec,
        model=model,
        max_turns=max_turns,
    )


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
    """Expose `task(description, mode, agent, resume, isolation)` to a lead agent (never attached to subagents)."""

    async def task(
        description: str,
        mode: Literal["explore", "verify", "plan"] = "explore",
        agent: str = "",
        resume: str = "",
        isolation: Literal["", "worktree"] = "",
    ) -> str:
        """Hand a self-contained exploration, planning, verification, or custom-agent task to a subagent
        with its own context window, and get back only its concise findings report.

        Use this to locate where features live, trace behavior across 3+ files, design a plan
        (`mode='plan'`), run noisy test suites (`mode='verify'`), or invoke a specialized custom
        subagent by name (`agent='<name>'`) without filling your main context with dozens of tool results.
        Pass `resume='<sub-id>'` from a previous `task` result to continue that subagent with its prior
        context intact, or `isolation='worktree'` to isolate edits on a temporary git branch.

        Args:
            description: Standalone question or task: what to find/do, where to look, and what to report.
            mode: Built-in mode: 'explore' (default, fast read-only), 'verify' (adds sandboxed shell/tests),
                or 'plan' (fast read-only architect). Ignored when `agent` names a custom subagent.
            agent: Optional custom (or built-in) subagent name from `~/.swax/agents/`, `.agent/agents/`,
                or `.claude/agents/` (e.g. 'security-reviewer').
            resume: Optional subagent ID (`sub-...`) from a prior `task` call to continue its conversation.
            isolation: Optional `'worktree'` to run the subagent in a temporary isolated git worktree.
        """
        desc = (description or "").strip()
        if not desc:
            raise ModelRetry("Provide a clear, standalone `description` for the subagent.")
        chosen: Mode = mode if mode in ("explore", "verify", "plan") else "explore"
        parent = get_parent()
        try:
            res = await run_subagent(
                parent, desc,
                mode=chosen,
                agent=(agent or "").strip() or None,
                resume=(resume or "").strip() or None,
                isolation=(isolation or "").strip() or None,
            )
            meta = [f"subagent: {res.sub_id}"]
            if res.agent_name and res.agent_name != chosen:
                meta.append(f"agent: {res.agent_name}")
            if res.worktree_branch:
                meta.append(f"worktree: {res.worktree_branch}")
            return f"{res.report}\n\n[{' | '.join(meta)}]"
        except Exception as exc:
            return f"Error running subagent: {type(exc).__name__}: {exc}"

    return FunctionToolset([task], id="subagent")
