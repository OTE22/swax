"""ask_user: the model asks, the user clicks an answer or writes one, and the same turn goes on with it.

Without it a model that is unsure can only guess, try the same thing again, or end its turn. Only the chat a person
talks to has this tool: helpers and the agents that answer friends on the Swax Network do not.

A confused model often does not notice that it is confused, so swax asks by itself too (class Circles): when the model
wants to do the same step again and again, or when several steps in a row have failed. This holds for every tool.

    extension   a card above the message box (cli/acp.py ──▶ _swax/ask)
    editors     the buttons they show for permissions, so only with answers to choose from
    terminal    above the input line, answered by typing (cli/questions.py)
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import AbstractToolset

TOOL = "ask_user"
MOST = 6                        # answers to choose from
SAID = "The user answered: "

INSTRUCTIONS = f"""## Asking the user ({TOOL})
- When you are unsure what the user means, when only they can know or decide something, when two things you were told contradict each other, or when you are stuck (the same step failed twice, the screen stays the same), call `{TOOL}`: one short question with 2 to 4 answers to choose from, the one you would take first. They can also write their own. Then go on in the same turn.
- Look for this before each step that changes, deletes or sends something. Does what the user named fit more than one thing (two people with the same name, two files that could be meant), or do two files say different things about what you are to build? Then ask which one holds, before the step. Don't take the first, the newest or the likeliest one, and don't do it first and mention it afterwards.
- Ask with this tool, not at the end of a message. Don't guess and don't repeat a step that did not work.
- Don't ask for what you can find out yourself, and not whether you may do something the user has asked for: swax asks for permission by itself.
- Never ask for passwords, codes or keys."""


class NotPossible(Exception):
    """Nobody can be asked here."""


@dataclass(frozen=True)
class Question:
    text: str
    options: tuple[str, ...] = ()
    call_id: str = ""
    note: str = ""              # what the user should know before they answer


Ask = Callable[[Question], Awaitable[str | None]]       # the answer; None when the user skipped it


def choices(options: Any) -> tuple[str, ...]:
    """Short, one of each, and not the "something else" that is always there."""
    kept: dict[str, str] = {}
    for option in options or []:
        line = " ".join(str(option).split())[:200]
        if line and line.lower().strip(" .…()") not in ("other", "something else", "none of these"):
            kept.setdefault(line.lower(), line)
    return tuple(kept.values())[:MOST]


FAILED = ("Error", "[Guardrail blocked", "[Blocked by")
TOO_MANY = 4                    # steps in a row in which nothing worked
ANOTHER_WAY, STOP_HERE = "Try another way", "Stop and tell me how far you are"


class Circles:
    """Of one agent: sees that the model goes round in circles, and asks the user what to do."""

    def __init__(self, ask: Ask, tell: Callable[[str, dict[str, Any]], None]):
        self.ask, self.tell, self.asked = ask, tell, 0
        self.new_turn()

    def new_turn(self) -> None:
        self.bad: set[int] = set()              # the steps of the model that failed, since the last one that worked
        self.good_step, self.quiet, self.stopped = -1, False, False
        self.nobody = False                     # nobody can be asked here
        self.answer = ""                        # the last one

    def failed(self, step: int) -> bool:
        """Several calls can belong to one step; it failed if none of them worked. True when it is time to ask."""
        if step != self.good_step:
            self.bad.add(step)
        return len(self.bad) >= TOO_MANY and not self.quiet

    def worked(self, step: int) -> None:
        self.good_step = step
        self.bad.clear()

    async def help(self, why: str, more: tuple[str, ...] = ()) -> str:
        """What the model is told; "" when nobody has answered. After "Skip" it does not ask again in this turn."""
        self.bad.clear()
        if self.quiet or self.stopped:
            return ""
        self.asked += 1
        q = Question(f"I seem to be stuck. {why} What should I do?", (ANOTHER_WAY, *more, STOP_HERE), f"stuck-{self.asked}")
        self.tell("tool_start", {"tool": TOOL, "args": {"question": q.text, "options": list(q.options)}, "id": q.call_id})
        answer = None
        try:
            answer = (await self.ask(q) or "").strip()
        except NotPossible:
            self.nobody = True
        finally:
            self.tell("tool_result", {"tool": TOOL, "args": {}, "id": q.call_id, "result": SAID + answer if answer else "The user skipped the question."})
        self.answer = answer or ""
        self.quiet, self.stopped = not answer, answer == STOP_HERE
        if self.stopped:
            return f"[{self.over()}]"
        return f"[You were going in circles, so swax asked the user what to do. {SAID}{answer}. Do that now, and don't repeat what did not work.]" if answer else ""

    @staticmethod
    def over() -> str:
        return "The user wants you to stop here. Use no more tools: end your turn now, and say what is done, what is not, and why"


def toolset(ask: Ask) -> AbstractToolset:
    global RunContext
    from pydantic_ai import RunContext
    from pydantic_ai.toolsets import FunctionToolset
    one_by_one = asyncio.Lock()

    async def ask_one(asked: Question) -> str | None:
        async with one_by_one:
            return await ask(asked)

    async def ask_user(ctx: RunContext[Any], question: str, options: list[str] | None = None) -> str:
        """Ask the user one question and wait for the answer. Use it when you are unsure what they want, when only they can decide, or when you are stuck.

        Args:
            question: One short question in the user's language, with what they need to know to answer it.
            options: 2 to 4 short answers to choose from, the best first. The user can always write another one.
        """
        asked = Question(question.strip()[:2_000], choices(options), str(ctx.tool_call_id or ""))
        if not asked.text:
            return "Error: the question is empty."
        try:
            answer = await ask_one(asked)
        except NotPossible:
            return "Error: the user can't be asked here. End your turn with the question instead."
        if answer is None or not answer.strip():
            return "The user skipped the question. Don't ask the same again. Do what needs no guess. Send, share, publish, start, delete or overwrite nothing on a guess: end your turn then, and say what you need to know."
        return SAID + answer.strip()

    tools = FunctionToolset([ask_user], id="ask", instructions=INSTRUCTIONS)
    tools.ask_one = ask_one                                                 # type: ignore[attr-defined] - for Circles
    return tools
