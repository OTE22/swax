"""What a fork holds when the user wrote while swax worked, and what is sent to the model after it."""

import asyncio
import threading
import time
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.cli import app, gui
from swarm.cli.runner import Runner
from swarm.harness import Harness
from swarm.sessions import _count_turns, slice_messages_at_turn
from swarm.workspace import Workspace

def test_sessions_fork_while_the_agent_works(tmp_path, monkeypatch):
    """The real Runner. /fork says no while swax works; /sessions fork does it."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home")); ws = tmp_path / "w"; ws.mkdir(); monkeypatch.chdir(ws)
    inside, go, n, said = threading.Event(), threading.Event(), [0], []
    async def model(messages, info):
        n[0] += 1
        if n[0] == 2:
            inside.set(); await asyncio.to_thread(go.wait, 20)
        yield f"answer {n[0]}"
    for k in ("ok", "warn", "error", "info"): monkeypatch.setattr(gui, k, lambda m, k=k, **kw: said.append((k, str(m))))
    r = Runner(FunctionModel(stream_function=model)); monkeypatch.setattr(app, "runner", r)
    def wait():
        t = time.time()
        while r.busy and time.time() - t < 20: time.sleep(0.05)
    try:
        r.start("first question"); wait(); orig = r.session_id; print("original", orig, [(x.session_id, x.turns) for x in r.list_sessions()])
        r.start("second question"); assert inside.wait(20)
        app.handle_command("/fork"); app.handle_command("/sessions fork 1 --at 1"); fork = r.session_id
        go.set(); wait(); time.sleep(0.3)
        text = {x.session_id: Path(x.path).read_text("utf-8") for x in r.list_sessions()}
        print(said); print({k: ("second question" in v, "answer 2" in v) for k, v in text.items()}, "orig", orig, "fork", fork)
        assert "answer 2" in text[orig], "the answer of the running turn is not in the chat where it was asked"
        assert fork == orig, "/sessions fork is refused like /fork"
    finally:
        go.set(); r.close() if hasattr(r, "close") else None

U = lambda t: ModelRequest(parts=[UserPromptPart(t)])
C = lambda *ids: ModelResponse(parts=[ToolCallPart("read_file", {"path": i}, i) for i in ids])
R = lambda *ids: ModelRequest(parts=[ToolReturnPart("read_file", "x", i) for i in ids])
T = lambda t: ModelResponse(parts=[TextPart(t)])

def problems(ms):
    """What OpenAI and Anthropic refuse: a call without its result right after it, or a result without its call."""
    bad = []
    for i, m in enumerate(ms):
        if isinstance(m, ModelResponse):
            need = {p.tool_call_id for p in m.parts if isinstance(p, ToolCallPart)}
            nxt = ms[i + 1] if i + 1 < len(ms) else None
            got = {p.tool_call_id for p in nxt.parts if isinstance(p, (ToolReturnPart, RetryPromptPart))} if isinstance(nxt, ModelRequest) else set()
            if need - got: bad.append(f"{i}: no result for {need - got}")
        else:
            prev = ms[i - 1] if i else None
            have = {p.tool_call_id for p in prev.parts if isinstance(p, ToolCallPart)} if isinstance(prev, ModelResponse) else set()
            lost = {p.tool_call_id for p in m.parts if isinstance(p, ToolReturnPart)} - have
            if lost: bad.append(f"{i}: result without call {lost}")
    return bad

def test_real_steer_in_a_turn_is_not_a_turn_of_its_own(tmp_path):
    n = 0
    async def main():
        nonlocal n
        async def model(messages, info):
            nonlocal n
            n += 1
            if n == 1:
                h.ce.steer("also check b"); yield {0: DeltaToolCall(name="list_dir", json_args='{"path": "."}', tool_call_id="k1")}
            elif n == 2: yield {0: DeltaToolCall(name="list_dir", json_args='{"path": "."}', tool_call_id="k2")}
            else: yield f"answer {n}"
        h = Harness(FunctionModel(stream_function=model), workspace=Workspace(tmp_path))
        async with h:
            await h.turn("first question"); await h.turn("second question")
        return h.history
    ms = asyncio.run(main())
    for i, m in enumerate(ms): print(i, type(m).__name__, [(p.part_kind, str(getattr(p, "content", ""))[:40]) for p in m.parts])
    assert _count_turns(ms) == 2
    for t in (1, 2):
        s, _ = slice_messages_at_turn(ms, t); print("at", t, "->", len(s), "messages, last", type(s[-1]).__name__, problems(s))
    one, _ = slice_messages_at_turn(ms, 1)
    assert any("answer" in str(getattr(p, "content", "")) for m in one for p in m.parts), "--at 1 has no answer of turn 1"

CASES = {
    "steer in the same request as the results": ([U("a"), C("1"), ModelRequest(parts=[ToolReturnPart("t", "x", "1"), UserPromptPart("steer")]), T("done"), U("b"), T("ok")], 1),
    "partial results at the end": ([U("a"), C("1", "2"), R("1")], None),
    "two results in two requests": ([U("a"), C("1", "2"), R("1"), R("2")], None),
    "call before the last message": ([U("a"), C("1"), U("b"), T("ok")], None),
    "cancelled call in an earlier turn, cut there": ([U("a"), C("1"), U("b"), T("ok"), U("c"), T("ok")], 2),
    "parallel, one refused": ([U("a"), C("1", "2"), ModelRequest(parts=[ToolReturnPart("t", "x", "1"), RetryPromptPart("bad", tool_name="t", tool_call_id="2")]), T("ok")], None),
    "only a call": ([U("a"), C("1")], None),
}
def test_a_fork_cut_at_a_steer_keeps_the_finished_work():
    from swarm.context.engineering import STEER_NOTE
    ms = [U("a"), C("1"), ModelRequest(parts=[ToolReturnPart("t", "RESULT", "1"), UserPromptPart(STEER_NOTE + "steer")]), T("done"), U("b"), T("ok")]
    s, _ = slice_messages_at_turn(ms, 1); assert "RESULT" in str(s) and "done" in str(s), s

@pytest.mark.parametrize("name", CASES)
def test_the_harness_sends_a_valid_history_after_a_fork(tmp_path, name):
    """What the model really gets: pydantic-ai may repair the history before it is sent."""
    ms, at = CASES[name]; s, _ = slice_messages_at_turn(ms, at); got = []
    async def model(messages, info): got.append(list(messages)); yield "ok"
    async def main():
        h = Harness(FunctionModel(stream_function=model), workspace=Workspace(tmp_path)); h.history = s
        async with h: await h.turn("next")
    asyncio.run(main())
    print(name, [[p.part_kind for p in m.parts] for m in got[0]], problems(got[0])); assert not problems(got[0])
