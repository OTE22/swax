"""When a long turn pauses and asks to go on: not after a fixed number of steps, but when something looks wrong.

    in circles    of the last 40 steps, fewer than 10 did something that worked and was not done before in this turn
    money         the turn has cost more than $5 on a model with a known price
    very long     400 steps, or 100 on a model whose price nobody knows

SWAX_MAX_STEPS or --max-steps is an exact limit instead of the first and the last. SWAX_MAX_COST=2 changes the money, 0 turns it off.
"""

from __future__ import annotations

import json
import os
from collections import deque
from typing import Any

from swarm import costs

WINDOW, NEW = 40, 10
LONG, LONG_UNKNOWN = 400, 100
MOST_COST = 5.0
FAILED = ("Error", "[Permission denied", "Blocked by policy", "The user denied", "Cancelled", "[Skipped",
          "[Guardrail blocked", "[Blocked by")


def tool_failed(result: str) -> bool:
    return str(result).startswith(FAILED)


def _most_cost() -> float:
    try:
        return max(0.0, float(os.environ.get("SWAX_MAX_COST") or MOST_COST))
    except ValueError:
        return MOST_COST


class Pace:
    """The steps of one turn."""

    def __init__(self, model: str, limit: int | None = None):
        self.model, self.limit = model, limit
        self.most_cost = _most_cost()
        self.priced = costs.pricing_for(model) is not None
        self._seen: set[str] = set()
        self._steps: deque[bool] = deque(maxlen=WINDOW)
        self._new = False

    def result(self, tool: str, args: Any, text: str) -> None:
        """A tool has answered. A call that raised never gets here, so it is no progress either."""
        if tool == "ask_user":                          # the person has just seen where it stands
            self._steps.clear()
            self._new = True
        elif tool != "write_todos" and not tool_failed(text):
            call = json.dumps([tool, args], sort_keys=True, default=str)
            self._new = self._new or call not in self._seen
            self._seen.add(call)

    def on_escalate(self, model: str) -> None:
        """Model escalated mid-turn to a stronger rung: adopt its rate/pricing and clear weak-rung failure history."""
        self.model = model
        self.priced = costs.pricing_for(model) is not None
        self._steps.clear()
        self._new = False

    def pause(self, steps: int, usage: Any, *, cost_usd: float | None = None) -> str:
        """Why the turn should pause before its next step, or "". `steps`: how many it has made."""
        if steps:
            self._steps.append(self._new)
            self._new = False
        if cost_usd is not None:
            cost = max(0.0, float(cost_usd))
        else:
            cost = costs.estimate_cost(self.model, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                                       cached_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens)[0]
        if self.most_cost and cost >= self.most_cost:
            return f"This message has cost about ${cost:.2f} so far."
        if self.limit is not None:
            return f"It reached the limit of {self.limit} steps." if steps >= self.limit else ""
        if len(self._steps) == WINDOW and sum(self._steps) < NEW:
            return f"It seems to go in circles: most of the last {WINDOW} steps repeated something or failed."
        if steps >= (LONG if self.priced else LONG_UNKNOWN):
            return f"It has made {steps} steps for this message."
        return ""
