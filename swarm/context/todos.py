"""The plan: a todo list that lives in the session, not in the transcript.

The model replaces the whole list with write_todos. ContextEngineering puts the
current list in the live block before every request, so it is always fresh and
compaction can never lose it. Each session has its own TodoList.

    [x] Read the failing test
    [~] Fix the parser          <- exactly one in_progress at a time
    [ ] Run the tests
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator
from pydantic_ai import ModelRetry

MARKS = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}


class Todo(BaseModel):
    content: str = Field(description="The task, imperative: 'Fix the parser'")
    activeForm: str = Field(default="", description="Present continuous, shown while it runs: 'Fixing the parser'")
    status: Literal["pending", "in_progress", "done"] = Field(
        description="pending, in_progress (exactly one at a time) or done")

    @field_validator("status", mode="before")
    @classmethod
    def _lenient(cls, value):
        """Models sometimes say 'completed', 'DONE', or 'in progress'; non-strings/unknown fall back safely."""
        if not isinstance(value, str):
            return "pending"
        norm = value.strip().lower().replace("-", "_").replace(" ", "_")
        norm = {"completed": "done", "complete": "done", "finished": "done", "active": "in_progress", "working": "in_progress"}.get(norm, norm)
        return norm if norm in MARKS else "pending"


class TodoList:
    def __init__(self):
        self.items: list[Todo] = []

    def replace(self, todos: list[Todo]) -> str:
        """Replace the whole list. More than one in_progress task asks the model to try again."""
        active = sum(1 for t in todos if t.status == "in_progress")
        if active > 1:
            raise ModelRetry(f"{active} tasks are in_progress. Only one may be: send the whole list again.")
        self.items = list(todos)
        return self.prompt() or "Todo list cleared."

    def prompt(self) -> str:
        return "\n".join(f"{MARKS[t.status]} {t.content}" for t in self.items)

    def active_form(self) -> str | None:
        """What the agent is doing right now, for the status line."""
        from swarm.sessions import plain
        return next((plain(t.activeForm or t.content)[:200] for t in self.items if t.status == "in_progress"), None)

    def to_dicts(self) -> list[dict]:
        return [t.model_dump() for t in self.items]

    def event(self) -> dict:
        return {"todos": self.to_dicts(), "active": self.active_form(),
                "done": sum(1 for t in self.items if t.status == "done"), "total": len(self.items)}

    def left(self) -> list[str]:
        return [t.content for t in self.items if t.status != "done"]

    def __bool__(self) -> bool:
        return bool(self.items)
