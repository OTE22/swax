"""The plan can't lose a point without a word (context/todos.py), and helpers spend from the limit of the message they work for."""

from __future__ import annotations

import io
import json

import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from rich.console import Console

from swarm import budget
from swarm.cli import gui
from swarm.context.todos import Todo, TodoList
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.workspace import Workspace

pytestmark = pytest.mark.anyio


def plan(*rows):
    return [Todo(content=r[0], status=r[1] if len(r) > 1 else "pending", check=r[2] if len(r) > 2 else "") for r in rows]


def begun(*rows):
    t = TodoList()
    t.new_turn()
    t.replace(plan(*rows))
    return t


def test_an_open_point_does_not_disappear_without_a_word():
    t = begun(("Repair the tax",), ("Write the export",), ("Test both",))
    with pytest.raises(ModelRetry, match="Write the export"):
        t.replace(plan(("Repair the tax", "done"), ("Test both",)))
    assert len(t.items) == 3                                            # the old plan still holds
    t.replace(plan(("Repair the tax", "done"), ("Test both",)), "The export exists already in report.py")
    assert t.event()["dropped"] == ["Write the export"] and "exists already" in t.event()["why"]


def test_a_weak_model_is_asked_once_and_the_user_sees_that_no_reason_came():
    t = begun(("Repair the tax",), ("Write the export",))
    with pytest.raises(ModelRetry):
        t.replace([])
    t.replace([])
    assert t.items == [] and len(t.dropped) == 2 and t.event()["why"] == ""


@pytest.mark.parametrize("new", [
    [("Repair the tax", "done"), ("Write the export", "done")],
    [("repair  the TAX",), ("Write the export",), ("One more",)],
    [("Repair the tax in tax.py",), ("Write the CSV export",)],
    [("Write the export",), ("Repair the tax",)],
], ids=["done", "other case", "said more exactly", "another order"])
def test_what_is_no_loss(new):
    t = begun(("Repair the tax",), ("Write the export",))
    t.replace(plan(*new))
    assert not t.dropped


def test_done_points_may_go_and_so_may_the_plan_of_the_message_before():
    t = begun(("Repair the tax", "done"), ("Write the export",))
    t.replace(plan(("Write the export",)))
    t.new_turn()
    t.replace(plan(("Something else",)))
    assert not t.dropped and len(t.items) == 1


def test_two_points_with_the_same_words_are_two():
    t = begun(("Test it",), ("Test it",))
    with pytest.raises(ModelRetry):
        t.replace(plan(("Test it",)))


def test_the_check_is_seen_by_the_model_and_on_screen(monkeypatch):
    t = begun(("Repair the tax", "in_progress", "pytest tests/test_tax.py passes"), ("Old", "done", "x"))
    assert "done when: pytest tests/test_tax.py passes" in t.prompt() and "done when: x" not in t.prompt()
    assert "pytest" in t.left()[0]
    out = io.StringIO()
    monkeypatch.setattr(gui, "console", Console(file=out, width=120))
    gui.show_todos(t.to_dicts())
    assert "pytest tests/test_tax.py passes" in out.getvalue()
    gui.show_todos([{k: v for k, v in d.items() if k != "check"} for d in t.to_dicts()])             # of an older chat
    assert Todo.model_validate({"content": "a", "status": "pending"}).check == ""


def test_a_thousand_points_do_not_take_long():
    import time
    t = begun(*[(f"Repair function number {n} in file {n % 7}",) for n in range(400)])
    began = time.monotonic()
    with pytest.raises(ModelRetry):
        t.replace(plan(*[(f"Look at module {n}",) for n in range(400)]))
    assert time.monotonic() - began < 8


# --- one limit for a message ------------------------------------------------------------------------------------------

def test_what_all_have_spent():
    s = budget.MessageSpend()
    assert s.put("a", 1.0, 10) == (1.0, 10)
    assert s.put("b", 2.0, 5) == (3.0, 15)
    assert s.put("a", 1.5, 20) == (3.5, 25)                             # up to now, not on top
    assert s.put("c", -4, -4) == (3.5, 25)


def test_the_caps_of_a_turn_count_the_helpers_and_the_session_does_not_count_twice():
    bc = budget.BudgetController(policy=budget.BudgetPolicy(turn_usd=1.0, turn_tokens=1000, session_usd=100.0))
    assert not bc.check_live(turn_usd=0.4, turn_tokens=10, who="main", message=(0.9, 900)).exceeded
    got = bc.check_live(turn_usd=0.4, turn_tokens=10, who="main", message=(1.1, 20))
    assert got.exceeded and got.scope == "turn_usd" and "1.1" in got.reason
    assert bc.check_live(turn_usd=0.4, turn_tokens=10, who="main", message=(0.4, 1200)).scope == "turn_tokens"
    bc.policy = budget.BudgetPolicy(session_usd=1.0)
    assert not bc.check_live(turn_usd=0.4, turn_tokens=10, who="main", message=(5.0, 5)).exceeded


def spender(tmp_path, monkeypatch, per_answer, helper_steps):
    """The lead gives one job to a helper; each answer of a model costs `per_answer` dollars."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SWAX_REVIEW", "off")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    calls = {"lead": 0, "helper": 0}

    def answer(messages, info):
        helper = not any(t.name == "task" for t in info.function_tools)
        who = "helper" if helper else "lead"
        calls[who] += 1
        if helper:
            return ToolCallPart("list_dir", {"path": ".", "depth": calls[who]}, tool_call_id=f"h{calls[who]}") if calls[who] < helper_steps else TextPart("found it")
        return ToolCallPart("task", {"description": "look"}, tool_call_id=f"l{calls[who]}") if calls[who] == 1 else TextPart("done")

    async def stream(messages, info):
        part = answer(messages, info)
        if isinstance(part, TextPart):
            yield part.content
        else:
            yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=part.tool_call_id)}

    async def whole(messages, info):
        return ModelResponse(parts=[answer(messages, info)])
    monkeypatch.setattr(Harness, "_marginal_usd", lambda self, *a, **k: per_answer)
    events = []
    h = Harness(FunctionModel(whole, stream_function=stream), workspace=Workspace(root), permissions=PermissionPolicy(root=root, mode="yolo"),
                listener=lambda k, d: events.append((k, d)))
    from swarm.tools.subagent import subagent_toolset
    if "task" not in str(h.toolbox.describe()):
        h.toolbox.add("subagent", subagent_toolset(lambda: h)) if hasattr(h.toolbox, "add") else None
    return h, events, calls


async def test_a_helper_stops_at_the_limit_of_the_message_and_so_does_its_lead(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_MAX_COST", "5")
    h, events, calls = spender(tmp_path, monkeypatch, 1.0, 50)
    async with h:
        await h.turn("look for it")
    assert calls["helper"], "the helper never ran"
    assert sum(calls.values()) <= 6                                     # before: 5 for the helper and 5 more for the lead
    assert any(k == "step_limit" and "cost about $5" in d["why"] for k, d in events)


async def test_the_next_message_has_its_own_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_MAX_COST", "5")
    h, events, calls = spender(tmp_path, monkeypatch, 1.0, 2)
    async with h:
        for _ in range(3):
            await h.turn("look for it")
    assert not [1 for k, _ in events if k == "step_limit"]
