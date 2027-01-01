"""The plan: a todo list that lives in the session, not in the transcript.

The model replaces the whole list with write_todos. ContextEngineering puts the
current list in the live block before every request, so it is always fresh and
compaction can never lose it. Each session has its own TodoList.

    [x] Read the failing test
    [~] Fix the parser          <- exactly one in_progress at a time
    [ ] Run the tests

A point says how one sees that it is done (`check`). A point that is open can't just disappear: the model says why, and the
user sees it. A new message of the user may bring a new plan.
"""

from __future__ import annotations

import difflib
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from pydantic_ai import ModelRetry

MARKS = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}


class Todo(BaseModel):
    content: str = Field(description="The task, imperative: 'Fix the parser'")
    activeForm: str = Field(default="", description="Present continuous, shown while it runs: 'Fixing the parser'")
    status: Literal["pending", "in_progress", "done"] = Field(
        description="pending, in_progress (exactly one at a time) or done. done: only after its check was seen to hold")
    check: str = Field(default="", description="How you will see that it is done: a test, a command and what it prints, a page that shows something. 'pytest tests/test_tax.py passes'")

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
        self.fresh = False                      # written since the last message of the user
        self._refused = False
        self.dropped: list[str] = []            # by the last change
        self.why = ""

    def new_turn(self) -> None:
        self.fresh = self._refused = False

    def _gone(self, todos: list[Todo]) -> list[str]:
        """Open points that the new list does not have. In other words is still the same point."""
        def flat(text: str) -> str:
            return " ".join(text.casefold().split())
        left = [flat(t.content) for t in todos]
        gone = []
        for t in self.items:
            if flat(t.content) in left:
                left.remove(flat(t.content))
            elif t.status != "done":
                gone.append(t)
        out = []
        for t in gone:
            near = difflib.get_close_matches(flat(t.content)[:300], [x[:300] for x in left], n=1, cutoff=0.55)
            if near:
                left.remove(next(x for x in left if x[:300] == near[0]))
            else:
                out.append(" ".join(t.content.split())[:200])
        return out

    def replace(self, todos: list[Todo], why: str = "") -> str:
        """Replace the whole list. More than one in_progress task asks the model to try again, and so does an open point
        that is gone without a word (once: then it is taken out, and the user is told that no reason was given)."""
        active = sum(1 for t in todos if t.status == "in_progress")
        if active > 1:
            raise ModelRetry(f"{active} tasks are in_progress. Only one may be: send the whole list again.")
        gone, why = self._gone(todos) if self.fresh else [], " ".join(why.split())[:300]
        if gone and not why and not self._refused:
            self._refused = True
            raise ModelRetry("These open points are not in the new list: " + "; ".join(gone[:8]) + ". Send the whole list again with them, "
                             "or say in `removed_because` why they need not be done: the user will see it.")
        self.dropped, self.why, self.fresh = gone, why if gone else "", True
        self.items = list(todos)
        return self.prompt() or "Todo list cleared."

    def prompt(self) -> str:
        return "\n".join(f"{MARKS[t.status]} {t.content}" + (f"  (done when: {t.check})" if t.check and t.status != "done" else "") for t in self.items)

    def active_form(self) -> str | None:
        """What the agent is doing right now, for the status line."""
        from swarm.sessions import plain
        return next((plain(t.activeForm or t.content)[:200] for t in self.items if t.status == "in_progress"), None)

    def to_dicts(self) -> list[dict]:
        return [{k: v for k, v in t.model_dump().items() if v or k != "check"} for t in self.items]

    def event(self) -> dict:
        return {"todos": self.to_dicts(), "active": self.active_form(),
                "done": sum(1 for t in self.items if t.status == "done"), "total": len(self.items),
                **({"dropped": self.dropped, "why": self.why} if self.dropped else {})}

    def left(self) -> list[str]:
        return [t.content + (f" (done when: {t.check})" if t.check else "") for t in self.items if t.status != "done"]

    def __bool__(self) -> bool:
        return bool(self.items)
