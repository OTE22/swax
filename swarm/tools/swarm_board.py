"""Shared Swarm Blackboard & Task Queue for parallel agent coordination.

Every Hub owns one thread-safe `SwarmBoard` so parallel agents can:
  - Post & atomically claim tasks (`board_add_task`, `board_claim_task`, `board_complete_task`)
    preventing two parallel workers from doing duplicate work.
  - Share discoveries, API contracts, schemas, or file locations (`board_post_finding`)
    and read everything posted by siblings (`board_read`).
  - Surface a concise 1-line summary in every agent's `<live_context>`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

if TYPE_CHECKING:
    from swarm.hub import Hub

BOARD_TOOL_NAMES = [
    "board_read",
    "board_add_task",
    "board_claim_task",
    "board_complete_task",
    "board_post_finding",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


@dataclass
class BoardTask:
    task_id: str
    title: str
    description: str = ""
    status: Literal["open", "claimed", "done", "blocked"] = "open"
    owner: str = ""
    created_by: str = "main"
    result: str = ""
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "owner": self.owner,
            "created_by": self.created_by,
            "result": self.result,
            "updated_at": self.updated_at,
        }


@dataclass
class BoardFinding:
    finding_id: str
    author: str
    topic: str
    content: str
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "author": self.author,
            "topic": self.topic,
            "content": self.content,
            "created_at": self.created_at,
        }


class SwarmBoard:
    """Thread-safe shared blackboard + atomic task queue for one Hub."""

    def __init__(self, hub: "Hub | None" = None):
        self._hub = hub
        self._lock = threading.Lock()
        self._tasks: dict[str, BoardTask] = {}
        self._findings: list[BoardFinding] = []
        self._task_seq = 0
        self._finding_seq = 0

    def _emit(self, action: str, author: str, detail: dict[str, Any]) -> None:
        if self._hub is not None:
            self._hub.events.publish("board", "board_update", {"action": action, "author": author, **detail})

    def add_task(self, title: str, description: str = "", *, created_by: str = "main") -> BoardTask:
        t = (title or "").strip()
        if not t:
            raise ValueError("Task title cannot be empty.")
        with self._lock:
            self._task_seq += 1
            tid = f"T{self._task_seq}"
            task = BoardTask(task_id=tid, title=t, description=(description or "").strip(), created_by=created_by)
            self._tasks[tid] = task
        self._emit("task_added", created_by, task.to_dict())
        return task

    def claim_task(self, owner: str, task_id: str = "") -> BoardTask | None:
        """Atomically claim `task_id` (or the next open task if empty). Returns None if none available."""
        with self._lock:
            if task_id:
                key = task_id.strip().upper()
                task = self._tasks.get(key)
                if task is None:
                    raise KeyError(f"Unknown board task {task_id!r}.")
                if task.status == "claimed" and task.owner != owner:
                    raise RuntimeError(f"Task {key} is already claimed by {task.owner!r}.")
                if task.status == "done":
                    raise RuntimeError(f"Task {key} is already done.")
                task.status = "claimed"
                task.owner = owner
                task.updated_at = _now_iso()
            else:
                task = next((t for t in self._tasks.values() if t.status == "open"), None)
                if task is None:
                    return None
                task.status = "claimed"
                task.owner = owner
                task.updated_at = _now_iso()
        self._emit("task_claimed", owner, task.to_dict())
        return task

    def complete_task(
        self,
        task_id: str,
        result: str,
        *,
        owner: str,
        status: Literal["done", "blocked"] = "done",
    ) -> BoardTask:
        key = task_id.strip().upper()
        st: Literal["done", "blocked"] = "blocked" if status == "blocked" else "done"
        with self._lock:
            task = self._tasks.get(key)
            if task is None:
                raise KeyError(f"Unknown board task {task_id!r}.")
            task.status = st
            task.owner = task.owner or owner
            task.result = (result or "").strip()
            task.updated_at = _now_iso()
        self._emit(f"task_{st}", owner, task.to_dict())
        return task

    def post_finding(self, topic: str, content: str, *, author: str = "main") -> BoardFinding:
        top = (topic or "").strip() or "general"
        body = (content or "").strip()
        if not body:
            raise ValueError("Finding content cannot be empty.")
        with self._lock:
            self._finding_seq += 1
            fid = f"F{self._finding_seq}"
            finding = BoardFinding(finding_id=fid, author=author, topic=top, content=body)
            self._findings.append(finding)
        self._emit("finding_posted", author, finding.to_dict())
        return finding

    def snapshot(self, topic: str = "") -> dict[str, Any]:
        top_q = (topic or "").strip().lower()
        with self._lock:
            tasks = [t.to_dict() for t in self._tasks.values()]
            findings = [
                f.to_dict() for f in self._findings
                if not top_q or top_q in f.topic.lower() or top_q in f.content.lower()
            ]
        return {"tasks": tasks, "findings": findings}

    def clear(self) -> None:
        with self._lock:
            self._tasks.clear()
            self._findings.clear()
            self._task_seq = 0
            self._finding_seq = 0
        self._emit("cleared", "user", {})

    def has_items(self) -> bool:
        with self._lock:
            return bool(self._tasks or self._findings)

    def live_summary(self) -> str:
        """Compact 1-line status injected into `<live_context>` when the board is active."""
        with self._lock:
            if not self._tasks and not self._findings:
                return ""
            counts = {"open": 0, "claimed": 0, "done": 0, "blocked": 0}
            for t in self._tasks.values():
                counts[t.status] = counts.get(t.status, 0) + 1
            n_tasks = len(self._tasks)
            n_find = len(self._findings)
        bits: list[str] = []
        if n_tasks:
            detail = ", ".join(f"{v} {k}" for k, v in counts.items() if v)
            bits.append(f"{n_tasks} task(s) ({detail})")
        if n_find:
            bits.append(f"{n_find} finding(s)")
        return "swarm board: " + " · ".join(bits) + " — call board_read() to coordinate"

    def render_markdown(self, topic: str = "") -> str:
        snap = self.snapshot(topic)
        lines: list[str] = []
        if snap["tasks"]:
            lines.append("## Shared Tasks")
            marks = {"open": "[ ]", "claimed": "[~]", "done": "[x]", "blocked": "[!]"}
            for t in snap["tasks"]:
                who = f" (@{t['owner']})" if t["owner"] else ""
                desc = f" — {t['description']}" if t["description"] else ""
                res = f"\n    result: {t['result']}" if t["result"] else ""
                lines.append(f"- {marks.get(t['status'], '[ ]')} **{t['task_id']}** {t['title']}{who}{desc}{res}")
        if snap["findings"]:
            lines.append("## Shared Findings")
            for f in snap["findings"]:
                lines.append(f"- **{f['finding_id']}** [{f['topic']}] by `{f['author']}` ({f['created_at']}): {f['content']}")
        return "\n".join(lines) or "(swarm board is empty)"


def board_toolset(board: SwarmBoard, me: str) -> FunctionToolset:
    """Expose shared swarm blackboard tools to an agent."""

    def board_read(topic: str = "") -> str:
        """Read the shared Swarm Blackboard (all shared tasks and findings posted by parallel agents).

        Args:
            topic: Optional keyword to filter findings by topic/content.
        """
        return board.render_markdown(topic)

    def board_add_task(title: str, description: str = "") -> str:
        """Add a task to the shared swarm queue so any idle parallel agent can claim it.

        Args:
            title: Short task title, e.g. 'Add unit tests for auth middleware'.
            description: Optional details, file paths, or acceptance criteria.
        """
        try:
            task = board.add_task(title, description, created_by=me)
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Added shared task {task.task_id}: {task.title}"

    def board_claim_task(task_id: str = "") -> str:
        """Atomically claim a shared task (by ID like 'T1', or leave empty to claim the next open task).

        Args:
            task_id: Specific task ID (e.g. 'T1') or empty string for the next open task.
        """
        try:
            task = board.claim_task(owner=me, task_id=task_id)
        except (KeyError, RuntimeError) as exc:
            raise ModelRetry(str(exc)) from exc
        if task is None:
            return "No open tasks left on the swarm board."
        desc = f"\nDetails: {task.description}" if task.description else ""
        return f"Claimed {task.task_id}: {task.title}{desc}"

    def board_complete_task(task_id: str, result: str, status: Literal["done", "blocked"] = "done") -> str:
        """Mark a shared board task as done (or blocked) and publish its outcome for sibling agents.

        Args:
            task_id: The task ID, e.g. 'T1'.
            result: Concise summary of what was completed, changed files, or what is blocking it.
            status: 'done' (default) or 'blocked'.
        """
        try:
            task = board.complete_task(task_id, result, owner=me, status=status)
        except KeyError as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Marked {task.task_id} as {task.status}: {task.result}"

    def board_post_finding(topic: str, content: str) -> str:
        """Post a shared discovery, schema, file path, or handoff note visible to all parallel agents.

        Args:
            topic: Short topic label, e.g. 'api-contract', 'auth', 'test-failures'.
            content: Concise factual note for sibling agents.
        """
        try:
            finding = board.post_finding(topic, content, author=me)
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Posted {finding.finding_id} [{finding.topic}] to swarm board."

    return FunctionToolset(
        [board_read, board_add_task, board_claim_task, board_complete_task, board_post_finding],
        id="swarm_board",
    )
