"""The harness sees that nothing gets better (context/tries.py), and says itself what the tests said."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.context.proof import Proof
from swarm.context.tries import ASK, LEAVE, PAUSE, PLAN, Tries
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.tools import local
from swarm.tools.ask import ANOTHER_WAY, STOP_HERE, Circles, NotPossible
from swarm.workspace import Workspace

pytestmark = pytest.mark.anyio

PYTEST = ("[run_tests · FAIL (exit 1)] cmd: C:\\venv\\python.exe -m pytest -q\nSummary: 2 failed, 7 passed in {t}s\n\nActionable Failures:\n\n"
          "1. tests/test_a.py::test_tax  [tests/test_a.py:{n}]\n   E assert 1 == 2\n\n2. tests/test_a.py::test_sum  [tests/test_a.py:{n}]\n   E assert 3 == 4")
RUNNERS = {
    "pytest": PYTEST,
    "pytest in a shell": "=== FAILURES ===\nE   assert 1 == 2\nFAILED tests/test_a.py::test_tax - assert 1 == 2\n2 failed, 7 passed in {t}s",
    "jest": "  ✕ adds tax ({n} ms)\n  ● adds tax\n    expect(received).toBe(expected)\nTests:       2 failed, 7 passed, 9 total\nTime:        {t} s",
    "go": "--- FAIL: TestTax ({t}s)\n    tax_test.go:{n}: got 1, want 2\nFAIL\nexit status 1\nFAIL\tshop\t{t}s\n2 failed",
    "cargo": "test tax ... FAILED\nthread 'tax' panicked at src/lib.rs:{n}:5:\nassertion failed\ntest result: FAILED. 7 passed; 2 failed; finished in {t}s",
    "node": "✖ adds tax ({t}ms)\nnot ok 3 - adds tax\nℹ pass 7\nℹ fail 2\nℹ duration_ms {t}",
    "compiler": "error[E0308]: mismatched types\n  --> src/lib.rs:{n}:9\n2 failures",
}


def rounds(p, text, n, root, start=0, tool="run_tests"):
    """Edit and test, n times."""
    args = {} if tool == "run_tests" else {"command": "npm test"}
    for k in range(start, start + n):
        p.saw("str_replace", {"path": "tax.py", "old": f"{k}", "new": f"{k + 1}"}, "ok", root)
        p.saw(tool, args, text.replace("{t}", f"{k}.{k}1").replace("{n}", str(10 + k)), root)


@pytest.mark.parametrize("runner", RUNNERS)
def test_the_same_failures_are_seen_whatever_the_test_runner(tmp_path, runner):
    p = Proof()
    rounds(p, RUNNERS[runner], 1, tmp_path, tool="bash")
    assert p.tries.tries == 0 and not p.tries.new_plan()                 # nothing was tried against it yet
    rounds(p, RUNNERS[runner], PLAN - 1, tmp_path, 1, tool="bash")
    assert p.tries.tries == PLAN - 1 and not p.tries.new_plan()
    rounds(p, RUNNERS[runner], 1, tmp_path, PLAN, tool="bash")
    note = p.tries.new_plan()
    assert p.tries.tries == PLAN and "tax.py" in note and "new plan" in note
    assert not p.tries.new_plan()                                       # once


def test_failures_that_change_are_work_that_gets_on(tmp_path):
    p = Proof()
    for k in range(12):
        rounds(p, f"FAILED tests/t.py::test_{k} - assert 1 == 2\n{12 - k} failed in 1s", 1, tmp_path)
        assert not p.tries.new_plan() and p.tries.tries == 0


def test_one_test_with_another_message_each_time_gets_double_the_room(tmp_path):
    p = Proof()
    for k in range(2 * PLAN):
        rounds(p, f"FAILED tests/t.py::test_x - assert {k} == 99\n1 failed in 1s", 1, tmp_path)
        assert not p.tries.new_plan()
    rounds(p, "FAILED tests/t.py::test_x - assert 77 == 99\n1 failed in 1s", 1, tmp_path)
    assert p.tries.new_plan()


def test_back_and_forth_between_two_faults_is_seen(tmp_path):
    p, a, b = Proof(), "FAILED t.py::test_a - x\n1 failed", "FAILED t.py::test_b - y\n1 failed"
    for _ in range(PLAN):
        rounds(p, a, 1, tmp_path)
        rounds(p, b, 1, tmp_path)
        assert not p.tries.new_plan()
    rounds(p, a, 1, tmp_path)
    assert p.tries.new_plan()


def test_what_is_no_try(tmp_path):
    p = Proof()
    for _ in range(8):                                                  # looking, failed edits and notes change nothing
        p.saw("read_file", {"file_path": "a.py"}, "x", tmp_path)
        p.saw("str_replace", {"path": "a.py"}, "Error: old text not found", tmp_path)
        p.saw("write_file", {"file_path": "NOTES.md"}, "ok", tmp_path)
        p.saw("bash", {"command": "python show_values.py"}, "1", tmp_path)
        p.saw("run_tests", {}, PYTEST, tmp_path)
    assert p.tries.tries == 0


def test_a_pass_of_the_same_tests_starts_again_and_another_pass_does_not(tmp_path):
    p = Proof()
    rounds(p, PYTEST, PLAN + 1, tmp_path)
    p.saw("run_tests", {"target": "other.py"}, "[run_tests · PASS] cmd: pytest other.py\nSummary: 3 passed in 1s", tmp_path)
    assert p.tries.tries == 0                                           # nothing fails in what ran last
    rounds(p, PYTEST, 1, tmp_path)
    assert p.tries.tries == PLAN + 1
    p.saw("run_tests", {}, "[run_tests · PASS] cmd: C:\\venv\\python.exe -m pytest -q\nSummary: 9 passed in 1s", tmp_path)
    rounds(p, PYTEST, 1, tmp_path)
    assert p.tries.tries == 0


@pytest.mark.parametrize("text", ["FAILED " + "a" * 2_000_000, "1" * 500_000, "x::" * 200_000, "(" * 300_000, " " * 300_000,
                                  "\n".join(f"FAILED t.py::test_{n} - assert" for n in range(20_000))], ids=["word", "digits", "names", "brackets", "spaces", "many"])
def test_a_huge_output_does_not_take_long(text):
    t, began = Tries(), time.monotonic()
    t.ran("pytest", text, True)
    assert time.monotonic() - began < 3


@pytest.mark.parametrize("results, edits_after, state, words", [
    ([], True, "not_run", "Tests: not run"),
    (["ok"], False, "passed", "Tests: 9 passed (pytest -q)"),
    (["bad"], False, "failed", "Tests: 2 failed, 7 passed (pytest -q)"),
    (["bad", "ok"], False, "passed", "9 passed"),
    (["ok"], True, "not_run", "not run since the last change"),
    (["bad"], True, "failed", "not run again"),
])
def test_what_stands_under_the_answer(tmp_path, results, edits_after, state, words):
    p, said = Proof(), {"ok": "[run_tests · PASS] cmd: C:\\venv\\python.exe -m pytest -q\nSummary: 9 passed in 1s", "bad": PYTEST}
    p.saw("write_file", {"file_path": "a.py"}, "ok", tmp_path)
    for r in results:
        p.saw("run_tests", {}, said[r], tmp_path)
    if edits_after:
        p.saw("write_file", {"file_path": "b.py"}, "ok", tmp_path)
    got = p.standing()
    assert got["state"] == state and words in got["text"] and "venv" not in got["text"]


def test_nothing_stands_there_when_no_code_was_touched(tmp_path):
    p = Proof()
    p.saw("read_file", {"file_path": "a.py"}, "x", tmp_path)
    p.saw("write_file", {"file_path": "README.md"}, "ok", tmp_path)
    assert p.standing() is None


# --- a whole turn ------------------------------------------------------------------------------------------------------

def harness(tmp_path, monkeypatch, edits, final="All tests pass, the work is complete."):
    """A model that edits and tests, again and again, and never repairs it."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SWAX_REVIEW", "off")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "tax.py").write_text("def tax(x):\n    return x\n", encoding="utf-8")
    (root / "test_tax.py").write_text("from tax import tax\n\n\ndef test_tax():\n    assert tax(1) == 2\n", encoding="utf-8")
    events, seen, step = [], [], {"n": 0}

    def answer(messages):
        seen.append(str(messages[-1]))
        n = step["n"]
        step["n"] += 1
        if n >= 2 * edits or "Use no more tools" in seen[-1]:
            return TextPart(final)
        if n % 2:
            return ToolCallPart("bash", {"command": "python -m pytest -q -p no:cacheprovider test_tax.py"}, tool_call_id=f"c{n}")
        return ToolCallPart("write_file", {"file_path": "tax.py", "content": f"def tax(x):\n    return x  # {n}\n"}, tool_call_id=f"c{n}")

    async def stream(messages, info):
        part = answer(messages)
        if isinstance(part, TextPart):
            yield part.content
        else:
            yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=part.tool_call_id)}

    async def whole(messages, info):
        return ModelResponse(parts=[answer(messages)])
    h = Harness(FunctionModel(whole, stream_function=stream), workspace=Workspace(root), permissions=PermissionPolicy(root=root, mode="yolo"),
                listener=lambda k, d: events.append((k, d)))

    # the answer of pytest, without starting it 20 times
    monkeypatch.setattr(local, "_run_foreground", lambda *a, **k: f"FAILED test_tax.py::test_tax - assert 1 == 2\n1 failed, 7 passed in 0.{step['n']}s\n[exit code 1]")
    return h, events, seen


async def test_a_turn_that_gets_nowhere_pauses_when_nobody_can_be_asked(tmp_path, monkeypatch):
    h, events, seen = harness(tmp_path, monkeypatch, 60)
    async with h:
        await h.turn("repair the tax")
    assert any("same tests still fail" in s and "new plan" in s for s in seen)
    why = [d["why"] for k, d in events if k == "step_limit"]
    assert why and f"after {PAUSE} changes" in why[0] and h.last_steps <= 2 * (PAUSE + 1)
    assert h.history                                                    # "continue" goes on from here


@pytest.mark.parametrize("answer, goes_on", [(STOP_HERE, False), (ANOTHER_WAY, True), (LEAVE, True), ("the tax is 100 %", True), (None, True)])
async def test_the_user_is_asked_with_what_was_tried(tmp_path, monkeypatch, answer, goes_on):
    h, events, seen = harness(tmp_path, monkeypatch, ASK + 2)
    asked = []

    async def ask(q):
        asked.append(q)
        return answer
    h.ce.circles = Circles(ask, h.ce._emit)
    async with h:
        await h.turn("repair the tax")
    assert len(asked) == 1 and "test_tax" in asked[0].text and "tax.py" in asked[0].text and LEAVE in asked[0].options
    edits = sum(k == "tool_start" and d["tool"] == "write_file" for k, d in events)
    assert edits == (ASK + 2 if goes_on else ASK + 1)
    assert not [1 for k, _ in events if k == "step_limit"]


async def test_nobody_there_is_not_an_answer(tmp_path, monkeypatch):
    h, events, _ = harness(tmp_path, monkeypatch, 60)

    async def ask(q):
        raise NotPossible
    h.ce.circles = Circles(ask, h.ce._emit)
    async with h:
        await h.turn("repair the tax")
    assert [d for k, d in events if k == "step_limit"]


async def test_swax_says_what_the_tests_said_when_the_model_says_something_else(tmp_path, monkeypatch):
    h, events, _ = harness(tmp_path, monkeypatch, 1)
    async with h:
        out = await h.turn("repair the tax")
    assert "All tests pass" in out
    tests = [d for k, d in events if k == "done"][-1]["tests"]
    assert tests["state"] == "failed" and tests["failed"] == 1 and tests["passed"] == 7
