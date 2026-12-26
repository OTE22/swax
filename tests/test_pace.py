"""When a long turn pauses: not after a fixed number of steps, but in circles, over the money, or after very many."""

from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm import costs, pace
from swarm.harness import Harness
from swarm.pace import Pace


def used(inp=0, out=0):
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_tokens=0, cache_write_tokens=0)


def walk(p, results, start=0):
    """Makes the steps; returns (how many were made, why it paused)."""
    for n, (tool, args, text) in enumerate(results, start + 1):
        p.result(tool, args, text)
        if why := p.pause(n, used()):
            return n, why
    return len(results), ""


def test_work_that_goes_forward_is_not_paused_at_40():
    n, why = walk(Pace("test"), [("read_file", {"path": f"{i}.py"}, "text") for i in range(300)])
    assert (n, why) == (300, "")


def test_repair_and_test_again_is_going_forward():
    steps = [s for i in range(100) for s in (("str_replace", {"new": i}, "Edited"), ("run_tests", {}, "1 failed"))]
    assert walk(Pace("test"), steps) == (200, "")


@pytest.mark.parametrize("step", [("bash", {"command": "ls"}, "a.py"), ("write_todos", {}, "ok")])
def test_the_same_again_and_again_is_paused(step):
    n, why = walk(Pace("test"), [step] * 100)
    assert n == 40 and "circles" in why


def test_new_calls_that_all_fail_are_paused():
    n, why = walk(Pace("test"), [("read_file", {"path": f"{i}"}, "Error: no such file") for i in range(100)])
    assert n == 40 and "circles" in why


def test_back_and_forth_between_two_edits_is_paused():
    steps = [("str_replace", {"new": "ab"[i % 2]}, "Edited") for i in range(100)]
    assert walk(Pace("test"), steps)[0] == 40


def test_a_question_to_the_person_starts_the_count_again():
    same = ("bash", {"command": "ls"}, "a.py")
    assert walk(Pace("test"), [same] * 30 + [("ask_user", {}, "yes")] + [same] * 100)[0] > 60


def test_there_is_an_end_also_for_new_things():
    n, why = walk(Pace("test"), [("bash", {"command": f"echo {i}"}, "ok") for i in range(1000)])
    assert n == pace.LONG and "400 steps" in why


def test_an_unknown_price_ends_earlier(monkeypatch):
    monkeypatch.setattr(costs, "pricing_for", lambda model: None)
    assert walk(Pace("some:model"), [("bash", {"command": f"echo {i}"}, "ok") for i in range(1000)])[0] == pace.LONG_UNKNOWN


def test_money(monkeypatch):
    monkeypatch.setattr(costs, "pricing_for", lambda model: (1.0, 10.0, 0.1))
    p = Pace("vendor/m")
    assert not p.pause(1, used(4_000_000)) and "$6.00" in p.pause(2, used(5_000_000, 100_000))
    monkeypatch.setenv("SWAX_MAX_COST", "0")
    assert not Pace("vendor/m").pause(2, used(50_000_000))
    monkeypatch.setenv("SWAX_MAX_COST", "1.5")
    assert Pace("vendor/m", limit=100).pause(2, used(2_000_000))            # an exact limit of steps does not turn it off
    monkeypatch.setenv("SWAX_MAX_COST", "a lot")
    assert Pace("vendor/m").most_cost == pace.MOST_COST


def test_an_exact_limit_is_exact():
    steps = [("bash", {"command": f"echo {i}"}, "ok") for i in range(100)]
    assert walk(Pace("test", 7), steps)[0] == 7
    assert walk(Pace("test", 60), [("bash", {"command": "ls"}, "ok")] * 100)[0] == 60


def model(path_of, answer_at):
    async def stream(messages, info):
        n = sum(isinstance(m, ModelResponse) for m in messages)
        if n >= answer_at:
            yield "done"
        else:
            yield {0: DeltaToolCall(name="list_dir", json_args='{"path": "%s"}' % path_of(n), tool_call_id=f"c{n}")}
    return FunctionModel(stream_function=stream)


@pytest.mark.anyio
@pytest.mark.parametrize("limit, circles, steps", [(None, False, None), (None, True, 40), (5, False, 5)])
async def test_a_real_turn(tmp_path, monkeypatch, limit, circles, steps):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SWAX_MAX_STEPS", raising=False)
    for i in range(60):
        (tmp_path / f"d{i}").mkdir()
    events = []
    h = Harness(model(lambda n: "." if circles else f"d{n}", 60), max_steps=limit, listener=lambda k, d: events.append((k, d)))
    async with h:
        output = await h.turn("look at every folder")
        paused = [d for k, d in events if k == "step_limit"]
        if steps is None:
            assert "done" in str(output) and not paused and not h.last_hit_limit and h.last_steps == 61
            return
        assert h.last_hit_limit and paused == [{"max_steps": steps, "why": h.why_paused}] and h.last_steps == steps
        kept = [p for m in h.history for p in m.parts]
        assert sum(isinstance(p, ToolCallPart) for p in kept) == sum(isinstance(p, ToolReturnPart) for p in kept) == steps
        assert not any(isinstance(p, TextPart) for p in kept)
        await h.turn("continue")                        # goes on with everything it had
        assert h.last_steps > 0 and len(h.history) > 2 * steps


def test_a_strangers_question_keeps_its_fixed_limit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SWAX_MAX_STEPS", raising=False)
    assert Harness("test", sandboxed=True).max_steps == 40 and Harness("test").max_steps is None
