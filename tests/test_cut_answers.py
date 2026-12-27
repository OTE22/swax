"""An answer that reaches the most a model writes at once: used up by thinking, or cut inside a tool call."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryFeedbackPart, ToolReturnPart
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel

from swarm import catalog
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


class Cut(FunctionModel):
    """Plays one list of pieces after the other; those in `cut` end at the length limit."""

    def __init__(self, answers, cut):
        self.rooms, self.seen, self.turn = [], [], 0

        async def stream(messages, info):
            self.rooms.append(info.model_settings["max_tokens"])
            self.seen.append(messages)
            now, self.turn = min(self.turn, len(answers) - 1), self.turn + 1
            self.now = now
            for piece in answers[now]:
                yield piece
        super().__init__(stream_function=stream)
        self.cut = cut

    def request_stream(self, *args, **kw):
        opened, me = super().request_stream(*args, **kw), self

        class Opened:
            async def __aenter__(self):
                response = await opened.__aenter__()
                if me.now in me.cut:
                    response.finish_reason = "length"
                return response

            async def __aexit__(self, *exc):
                return await opened.__aexit__(*exc)
        return Opened()


THINKS = [{0: DeltaThinkingPart(content="hmm, let me plan all of it ...")}]


def write(path, text, id, index=0, whole=True):
    args = '{"file_path": "%s", "content": "%s"}' % (path, text)
    return {index: DeltaToolCall(name="write_file", json_args=args if whole else args[:-6], tool_call_id=id)}


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_MAX_OUTPUT_TOKENS", raising=False)
    root = tmp_path / "proj"
    root.mkdir()

    def go(answers, cut, most=65_536, window=1_000_000):
        monkeypatch.setattr(catalog, "window", lambda spec: window)
        monkeypatch.setattr(catalog, "find", lambda *a, **k: SimpleNamespace(max_output=most, context=window))
        model, events = Cut(answers, set(cut)), []

        async def main():
            async with Harness(model, workspace=Workspace(root=root), listener=lambda k, d: events.append((k, d)),
                               toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                               permissions=PermissionPolicy(mode="yolo", root=root)) as h:
                h.model_name = "openrouter:some/model"
                out = await h.turn("do it")
                return SimpleNamespace(out=out, h=h, model=model, events=events, root=root,
                                       kinds=[k for k, _ in events], told=[d["text"] for k, d in events if k == "went_on"])
        return asyncio.run(main())
    return go


def test_an_answer_that_was_all_thinking_does_not_end_the_turn(run):
    got = run([THINKS, ["done"]], [0])
    assert got.out == "done" and "error" not in got.kinds and len(got.told) == 1
    assert got.model.rooms == [16_384, 32_768]
    last = got.model.seen[1][-1]
    assert isinstance(last, ModelRequest) and any("still thinking" in str(getattr(p, "content", "")) for p in last.parts)


def test_a_model_that_only_ever_thinks_is_stopped(run):
    got = run([THINKS], [0])
    assert len(got.model.rooms) == 3 and "error" in got.kinds and got.model.rooms == [16_384, 32_768, 65_536]


def test_good_steps_between_count_as_a_new_start(run):
    steps = []
    for n in range(4):
        steps += [THINKS, [write(f"f{n}.txt", "x", f"c{n}")]]
    got = run([*steps, ["done"]], [0, 2, 4, 6])
    assert got.out == "done" and len(got.told) == 4 and len(list(got.root.glob("f*.txt"))) == 4


@pytest.mark.parametrize("most, window", [(None, 1_000_000), (16_384, 1_000_000), (65_536, 65_536)])
def test_the_room_only_grows_where_the_model_is_known_to_allow_it(run, most, window):
    got = run([THINKS, ["done"]], [0], most=most, window=window)
    assert got.out == "done" and got.model.rooms == [16_384, 16_384]


def test_a_limit_the_user_has_set_stays(run, monkeypatch):
    monkeypatch.setenv("SWAX_MAX_OUTPUT_TOKENS", "5000")
    got = run([THINKS, ["done"]], [0])
    assert got.out == "done" and got.model.rooms == [5000, 5000]


def test_a_tool_call_that_was_cut_off_is_not_run_and_tried_again(run):
    got = run([[write("big.txt", "half a file", "c1", whole=False)], [write("big.txt", "small", "c2")], ["done"]], [0])
    assert got.out == "done" and (got.root / "big.txt").read_text() == "small" and got.model.rooms[1] == 32_768
    assert "smaller parts" in got.told[0] and "error" not in got.kinds
    assert [d["id"] for k, d in got.events if k == "tool_failed"] == ["c1"]


def test_the_calls_before_the_one_that_was_cut_off_are_done(run):
    both = [write("a.txt", "one", "c1"), write("b.txt", "two", "c2", index=1, whole=False)]
    got = run([both, [write("b.txt", "two", "c3")], ["done"]], [0])
    assert got.out == "done" and (got.root / "a.txt").read_text() == "one" and (got.root / "b.txt").read_text() == "two"
    first = next(m for m in got.h.history if isinstance(m, ModelResponse))
    assert first.tool_calls[1].args == {"cut_off": True}            # no half JSON goes back to the provider
    answered = {p.tool_call_id for m in got.h.history for p in m.parts if isinstance(p, ToolReturnPart)}
    assert {"c1", "c2", "c3"} <= answered


def test_half_an_answer_in_words_still_ends_the_turn(run):
    got = run([["half an ans"]], [0])
    assert got.out == "half an ans" and got.h.last_cut and not got.told
    assert not any(isinstance(p, RetryFeedbackPart) for m in got.h.history for p in m.parts)


def test_an_invented_argument_of_a_reading_tool_is_left_out_and_said(run):
    got = run([[{0: DeltaToolCall(name="git_status", json_args='{"command": "git status"}', tool_call_id="c1")}], ["done"]], [])
    said = next(p.content for m in got.model.seen[1] for p in m.parts if isinstance(p, ToolReturnPart))
    assert got.out == "done" and "tool_failed" not in got.kinds
    assert "git_status has no argument `command`. It takes: path." in said


def test_an_invented_argument_of_a_writing_tool_is_refused_with_its_own_names(run):
    wrong = {0: DeltaToolCall(name="write_file", json_args='{"file_path": "a.txt", "content": "x", "mode": "append"}', tool_call_id="c1")}
    got = run([[wrong], ["done"]], [])
    assert not (got.root / "a.txt").exists() and "tool_failed" in got.kinds
    said = str(got.model.seen[1][-1].parts)
    assert "has no argument `mode`" in said and "file_path, content" in said and "Nothing was run" in said
