"""Things that broke with a real model: busy or missing models, /stop, tapes, memory, rules, the sandbox image."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm import catalog
from swarm.cli import app as cli_app
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.security.sandbox import Sandbox
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def too_many(seconds: float) -> ModelHTTPError:
    """OpenRouter's real answer when the 20 free calls of this minute are used up."""
    return ModelHTTPError(429, "a:free", {"message": "Rate limit exceeded: free-models-per-min.", "code": 429, "metadata": {
        "headers": {"X-RateLimit-Limit": "20", "X-RateLimit-Reset": str(int((time.time() + seconds) * 1000))}}})


class Flaky(FunctionModel):
    """Raises the given errors first, one a request, then answers."""

    def __init__(self, name, errors=(), reply=None):
        self.errors, self.requests = list(errors), 0

        async def stream(messages, info):
            out = reply(messages) if reply else "hello"
            if isinstance(out, str):
                yield out
            else:
                yield {0: DeltaToolCall(name=out[0], json_args=json.dumps(out[1]), tool_call_id=f"c{len(messages)}")}
        super().__init__(stream_function=stream, model_name=name)

    @asynccontextmanager
    async def request_stream(self, *args, **kwargs):
        self.requests += 1
        if self.errors:
            raise self.errors.pop(0)
        async with super().request_stream(*args, **kwargs) as stream:
            yield stream


@pytest.fixture
def lab(tmp_path, monkeypatch):
    from swarm import resilience
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(resilience, "_down_until", {})
    monkeypatch.setattr(resilience.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(resilience, "BUSY_WAITS", (0.01, 0.01))
    root = tmp_path / "proj"
    root.mkdir()

    def make(model, **kw):
        events = []
        h = Harness(model, workspace=Workspace(root=root), toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                    listener=lambda k, d: events.append((k, d)), permissions=PermissionPolicy(mode="yolo", root=root), **kw)
        return h, events
    return SimpleNamespace(make=make, root=root, resilience=resilience)


def kinds(events):
    return [k for k, _ in events if k in ("model_wait", "model_switched", "error", "stopped", "done")]


# ------------------------------------------------------- 1. busy or missing models ---

def test_a_minute_limit_is_waited_out_and_the_same_request_is_sent_again(lab):
    opens = time.time() + 1
    model = Flaky("a:free", [too_many(1)])
    h, events = lab.make(model)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_wait", "done"] and model.requests == 2
    assert time.time() >= opens - 0.02


def test_a_daily_limit_is_not_waited_for_and_says_when_it_opens(lab):
    h, events = lab.make(Flaky("a:free", [too_many(5 * 3600)]))
    assert asyncio.run(h.turn("hi")) is None
    assert kinds(events) == ["error"]
    assert "opens again at" in lab.resilience.explain(dict(events)["error"]["exc"])


def test_a_missing_free_model_is_replaced_by_a_free_one_for_this_and_the_next_turn(lab, monkeypatch):
    gone, up = Flaky("gone:free", [ModelHTTPError(404, "gone:free")] * 9), Flaky("up:free")
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [gone, up])
    h, events = lab.make(gone)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_switched", "done"]
    assert dict(events)["done"]["model"] == "up:free"           # say who answered
    assert h.model is gone                                      # the user's choice itself is untouched
    assert asyncio.run(h.turn("again")) == "hello"
    assert gone.requests == 1 and up.requests == 2              # the missing one isn't asked again right away


def test_when_the_last_free_model_is_gone_the_overloaded_ones_are_waited_for(lab, monkeypatch):
    """Seen with a helper: two models were overloaded for a minute, the third did not exist any more, and it gave up."""
    gone, busy = Flaky("gone:free", [ModelHTTPError(404, "gone:free")] * 9), Flaky("busy:free")
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [gone, busy])
    lab.resilience._down_until["busy:free"] = time.time() + 5_000
    ask = gone.request_stream

    def when_asked(*args, **kwargs):            # however long this computer took to get here
        lab.resilience._down_until["busy:free"] = time.time() + 0.4
        return ask(*args, **kwargs)
    gone.request_stream = when_asked
    h, events = lab.make(busy)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_switched", "model_wait", "model_switched", "done"] and gone.requests == 1

    gone.request_stream = ask
    lab.resilience._down_until["busy:free"] = time.time() + 5_000      # hours are not waited for
    lab.resilience._down_until.pop("gone:free")
    h, events = lab.make(busy)
    assert asyncio.run(h.turn("hi")) is None and "model_wait" not in kinds(events)


def test_nothing_is_swapped_for_or_from_a_paid_model(lab, monkeypatch):
    paid, free = Flaky("vendor/paid", [ModelHTTPError(404, "vendor/paid")]), Flaky("up:free")
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [free])
    h, events = lab.make(paid)
    assert asyncio.run(h.turn("hi")) is None
    assert kinds(events) == ["error"] and free.requests == 0

    gone, paid = Flaky("gone:free", [ModelHTTPError(404, "gone:free")]), Flaky("vendor/paid")
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [paid])
    h, events = lab.make(gone)
    assert asyncio.run(h.turn("hi")) is None and paid.requests == 0


def test_an_eval_never_answers_with_another_model(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [Flaky("up:free")])
    h, events = lab.make(Flaky("gone:free", [ModelHTTPError(404, "gone:free")]), stand_ins=False)
    assert asyncio.run(h.turn("hi")) is None and kinds(events) == ["error"]


def test_a_dropped_connection_is_tried_again(lab, monkeypatch):
    from pydantic_ai.exceptions import ModelConnectionError
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [Flaky("up:free")])
    lost = lambda name, n: Flaky(name, [ModelConnectionError(name, "Connection error.")] * n)      # noqa: E731
    for name, n, seen, answer in (("a:free", 2, ["model_wait", "model_wait", "done"], "hello"),
                                  ("b:free", 3, ["model_wait", "model_wait", "model_switched", "done"], "hello"),
                                  ("vendor/paid", 1, ["model_wait", "done"], "hello"),
                                  ("vendor/gone", 9, ["model_wait", "error"], None)):
        h, events = lab.make(lost(name, n))
        assert asyncio.run(h.turn("hi")) == answer and kinds(events) == seen, name
    assert "did not answer" in lab.resilience.explain(dict(events)["error"]["exc"])


def test_without_internet_swax_waits_and_then_stops_instead_of_switching_for_ever(lab, monkeypatch):
    """Seen on a PC that went offline at night: two free models, 2581 switches in six hours."""
    from pydantic_ai.exceptions import ModelConnectionError
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience, "OFFLINE_WAITS", (0.0, 0.0, 0.0))
    lost = lambda name, n: Flaky(name, [ModelConnectionError(name, "Connection error.")] * n)      # noqa: E731

    def run(back_after):
        a, b = lost("a:free", back_after), lost("b:free", 999)
        monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [a, b])
        h, events = lab.make(a)
        answer = asyncio.run(h.turn("hi"))
        return answer, a, b, events, h

    answer, a, b, events, h = run(999)
    assert answer is None and kinds(events)[-1] == "error"
    assert a.requests == 6 and b.requests == 3                  # three tries each, then the chosen one after each longer wait
    assert [d["to"] for k, d in events if k == "model_switched"] == ["b:free", "a:free"]
    assert [d["why"] for k, d in events if k == "model_wait"][-3:] == ["no connection"] * 3
    assert "internet" in lab.resilience.explain(dict(events)["error"]["exc"])
    assert not lab.resilience._down_until                       # the network was off, not the models
    a.errors.clear()
    assert asyncio.run(h.turn("continue")) == "hello" and dict(events)["done"]["model"] == "a:free"

    answer, a, b, events, _ = run(4)                            # the internet comes back while it waits
    assert answer == "hello" and dict(events)["done"]["model"] == "a:free" and kinds(events)[-1] == "done"


def test_a_silent_free_model_is_not_waited_for_ten_minutes(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.2, 0.2, 0.2))

    class Silent(Flaky):
        quiet = 2

        @asynccontextmanager
        async def request_stream(self, *args, **kwargs):
            if self.quiet:
                self.quiet -= 1
                await asyncio.sleep(30)
            async with super().request_stream(*args, **kwargs) as stream:
                yield stream

    h, events = lab.make(Silent("a:free"), stand_ins=False)
    started = time.time()
    assert asyncio.run(h.turn("hi")) == "hello" and time.time() - started < 10
    assert kinds(events) == ["model_wait", "model_wait", "done"]

    model = Silent("a:free")                    # /stop still works while it is silent
    h, events = lab.make(model)
    monkeypatch.setattr(lab.resilience, "SILENCES", (20, 20, 20))

    async def stop_it():
        turn = asyncio.create_task(h.turn("hi"))
        await asyncio.sleep(0.5)
        h.stop()
        await asyncio.wait_for(turn, 5)
    asyncio.run(stop_it())
    assert kinds(events) == ["stopped"]


class Slow(Flaky):
    """Begins each answer after the next of these waits."""

    def __init__(self, name, *waits):
        super().__init__(name)
        self.waits, self.asked = list(waits), 0

    @asynccontextmanager
    async def request_stream(self, *args, **kwargs):
        self.asked += 1
        await asyncio.sleep(self.waits.pop(0) if self.waits else 0)
        async with super().request_stream(*args, **kwargs) as stream:
            yield stream


def test_a_free_answer_that_hangs_is_asked_for_again_soon(lab, monkeypatch):
    """One free answer in ninety hung for one to three minutes, and the next try came at once."""
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    assert lab.resilience.SILENCES[0] <= 30 and lab.resilience.SILENCES[-1] >= 180
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.2, 30.0, 30.0))
    model = Slow("hangs:free", 20)
    h, events = lab.make(model, stand_ins=False)
    started = time.time()
    assert asyncio.run(h.turn("hi")) == "hello" and time.time() - started < 10
    assert kinds(events) == ["model_wait", "done"] and model.asked == 2


def test_each_further_try_waits_longer_so_a_slow_model_still_answers(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.1, 0.2, 30.0))
    model = Slow("slow:free", 1.0, 1.0, 1.0)
    h, events = lab.make(model, stand_ins=False)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_wait", "model_wait", "done"] and model.asked == 3


def test_a_model_that_is_always_slow_to_begin_is_given_its_time_from_then_on(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.2, 30.0, 30.0))
    model = Slow("always-slow:free", 1.0, 1.0, 1.0)
    h, events = lab.make(model, stand_ins=False)
    assert asyncio.run(h.turn("hi")) == "hello" and model.asked == 2
    assert asyncio.run(h.turn("again")) == "hello" and model.asked == 3      # no try was cut off this time
    assert kinds(events).count("model_wait") == 1


def test_a_paid_model_is_never_asked_twice_for_being_slow(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.1, 0.1, 0.1))
    model = Slow("paid", 0.6)
    h, events = lab.make(model, stand_ins=False)
    assert asyncio.run(h.turn("hi")) == "hello" and model.asked == 1 and kinds(events) == ["done"]


def test_an_overloaded_free_model_gets_two_more_tries_then_another_one_answers(lab, monkeypatch):
    busy = Flaky("busy:free", [ModelHTTPError(429, "busy:free", {"message": "temporarily rate-limited upstream"})] * 9)
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [Flaky("up:free")])
    h, events = lab.make(busy)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_wait", "model_wait", "model_switched", "done"] and busy.requests == 3


def upstream_busy(name="busy:free", after="0.02"):
    """The provider names a time again and again, but it is the model that is full, not our account."""
    return ModelHTTPError(429, name, {"message": "Provider returned error", "metadata": {
        "limit_source": "upstream_provider_shared_pool", "headers": {"Retry-After": after}}})


def test_an_overloaded_model_that_always_says_try_again_soon_is_replaced(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "PATIENCE", 0.03)
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [Flaky("up:free")])
    busy = Flaky("busy:free", [upstream_busy() for _ in range(50)])
    h, events = lab.make(busy)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_wait", "model_wait", "model_switched", "done"] and busy.requests == 3


def test_a_paid_model_that_is_overloaded_is_never_replaced(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "PATIENCE", 0.03)
    monkeypatch.setattr(lab.resilience, "MAX_TOTAL_WAIT", 0.05)
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [Flaky("up:free")])
    h, events = lab.make(Flaky("vendor/paid", [upstream_busy("vendor/paid") for _ in range(50)]))
    asyncio.run(h.turn("hi"))
    assert "model_switched" not in kinds(events) and kinds(events)[-1] == "error"


@pytest.mark.parametrize("status", [500, 503, 529])
def test_a_model_that_is_overloaded_for_a_moment_does_not_end_the_task(lab, monkeypatch, status):
    """Google's 503 "currently experiencing high demand" ended a task after 16 steps. No other model steps in: it is not a free one."""
    monkeypatch.setattr(lab.resilience, "DOWN_WAITS", (0.01, 0.02, 0.03))
    model = Flaky("gemini-flash-lite", [ModelHTTPError(status, "gemini-flash-lite", {"error": {"message": "high demand"}})] * 2)
    h, events = lab.make(model)
    assert asyncio.run(h.turn("hi")) == "hello"
    assert kinds(events) == ["model_wait", "model_wait", "done"] and model.requests == 3
    assert [d["why"] for k, d in events if k == "model_wait"] == ["overloaded"] * 2


def test_a_model_that_stays_overloaded_or_is_not_there_ends_with_an_error(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "DOWN_WAITS", (0.01, 0.02, 0.03))
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [])
    for name, status, asked in (("vendor/paid", 503, 4), ("a:free", 503, 4), ("vendor/paid", 404, 1), ("vendor/paid", 400, 1)):
        model = Flaky(name, [ModelHTTPError(status, name)] * 20)
        h, events = lab.make(model)
        assert asyncio.run(h.turn("hi")) is None
        assert kinds(events)[-1] == "error" and model.requests == asked, (name, status)


class Breaks(FunctionModel):
    """Every answer is a list of pieces; an exception among them breaks it off there."""

    def __init__(self, *answers):
        self.asked = []

        async def stream(messages, info):
            self.asked.append(messages)
            for x in answers[min(len(self.asked), len(answers)) - 1]:
                if isinstance(x, Exception):
                    raise x
                yield {0: DeltaToolCall(name=x[0], json_args=x[1], tool_call_id=f"c{len(self.asked)}")} if isinstance(x, tuple) else x
        super().__init__(stream_function=stream, model_name="vendor/paid")


READ = ("read_file", '{"file_path": "a.txt"}')


@pytest.mark.parametrize("broken", [
    ["half an ans", ModelAPIError("vendor/paid", "Connection error: peer closed connection")], ["half", httpx.RemoteProtocolError("peer closed connection")],
    ["half", ModelHTTPError(503, "vendor/paid", "high demand")], [("read_file", '{"file_pa'), ModelAPIError("vendor/paid", "gone")],
])
def test_an_answer_that_breaks_off_is_asked_for_again_and_the_work_goes_on(lab, monkeypatch, broken):
    """A dropped line in the middle of an answer ended the task, however much was done."""
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.01)
    (lab.root / "a.txt").write_text("one")
    model = Breaks([READ], broken, ["whole answer"])
    h, events = lab.make(model)
    assert asyncio.run(h.turn("hi")) == "whole answer"
    assert kinds(events) == ["model_wait", "done"] and dict(events)["model_wait"]["why"] == "broke off"
    assert len(model.asked) == 3 and sum(k == "tool_result" for k, _ in events) == 1        # what was done is not done again
    assert "half" not in str(model.asked[2]) and "half" not in str(h.history)               # the half is not taken for an answer
    done = dict(events)["done"]
    assert done["steps"] == 2 and done["usage"].requests == 3                               # all of them are counted: they may cost money
    assert asyncio.run(h.turn("go on")) == "whole answer"


@pytest.mark.parametrize("error, asked", [(ModelAPIError("vendor/paid", "gone"), 4), (ModelHTTPError(400, "vendor/paid", "refused"), 1), (ModelHTTPError(402, "vendor/paid", "no credit"), 1),
                                          (ValueError("our own mistake"), 1)])
def test_only_accidents_are_repeated_and_not_for_ever(lab, monkeypatch, error, asked):
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.01)
    model = Breaks(["half", error])
    h, events = lab.make(model)
    assert asyncio.run(h.turn("hi")) is None and kinds(events)[-1] == "error" and len(model.asked) == asked


def test_stop_and_steering_work_in_the_pause_after_a_break(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 1.0)

    async def run(act):
        model = Breaks(["half", ModelAPIError("vendor/paid", "gone")], ["whole answer"])
        h, events = lab.make(model)
        turn = asyncio.create_task(h.turn("hi"))
        while "model_wait" not in kinds(events):
            await asyncio.sleep(0.01)
        act(h)
        await asyncio.wait_for(turn, 10)
        return model, kinds(events)
    model, seen = asyncio.run(run(lambda h: h.stop()))
    assert seen[-1] == "stopped" and len(model.asked) == 1
    model, seen = asyncio.run(run(lambda h: h.ce.btw("use tabs")))
    assert seen[-1] == "done" and "use tabs" in str(model.asked[-1])


def test_a_model_that_can_not_use_its_tools_is_explained_in_plain_words(lab):
    h, events = lab.make(Breaks([("no_such_tool", "{}")]))
    assert asyncio.run(h.turn("hi")) is None
    told = lab.resilience.explain(dict(events)["error"]["exc"])
    assert "several times in a row" in told and "/model" in told


def test_our_own_used_up_limit_does_not_change_the_model(lab, monkeypatch):
    monkeypatch.setattr(lab.resilience, "PATIENCE", 0.0)
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [Flaky("up:free")])
    h, events = lab.make(Flaky("a:free", [too_many(5000)]))
    asyncio.run(h.turn("hi"))
    assert kinds(events) == ["error"]


def test_no_credit_is_not_retried(lab):
    model = Flaky("a:free", [ModelHTTPError(402, "a:free", {"message": "insufficient credits"})])
    h, events = lab.make(model)
    asyncio.run(h.turn("hi"))
    assert kinds(events) == ["error"] and model.requests == 1
    assert "no credit" in lab.resilience.explain(dict(events)["error"]["exc"])


def test_stop_ends_the_wait_at_once(lab):
    async def main():
        h, events = lab.make(Flaky("a:free", [too_many(50)]))
        turn = asyncio.create_task(h.turn("hi"))
        while "model_wait" not in kinds(events):
            await asyncio.sleep(0.01)
        assert h.stop()
        await asyncio.wait_for(turn, 5)
        assert kinds(events) == ["model_wait", "stopped"]
    asyncio.run(main())


def test_work_done_before_a_model_error_is_kept(lab):
    (lab.root / "a.txt").write_text("the fact", encoding="utf-8")
    model = Flaky("vendor/paid", reply=lambda messages: ("read_file", {"file_path": "a.txt"}))
    h, events = lab.make(model)
    real = model.request_stream

    def second_fails(*a, **k):
        if model.requests == 1:
            model.errors.append(ModelHTTPError(400, "vendor/paid"))
        return real(*a, **k)
    model.request_stream = second_fails
    asyncio.run(h.turn("read it"))
    assert kinds(events) == ["error"]
    returns = [p for m in h.history if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart)]
    assert returns and "the fact" in str(returns[0].content)


def test_reset_time_is_read_in_every_form():
    from swarm.resilience import seconds_until_reset
    assert 19 < seconds_until_reset(too_many(20)) <= 20.1
    assert seconds_until_reset(ModelHTTPError(429, "m", None, headers={"retry-after": "7"})) == 7
    assert seconds_until_reset(ModelHTTPError(429, "m", {"message": "busy"})) is None
    assert seconds_until_reset(ModelHTTPError(429, "m", {"metadata": {"headers": {"X-RateLimit-Reset": "soon"}}})) is None


# ------------------------------------------------------------- 2. the sandbox image ---

def probe(platform="win32", docker=True):
    from swarm.security.sandbox import detect_backends
    return detect_backends(platform_name=platform, which_fn=lambda n: n if docker and n == "docker" else None,
                           run_fn=lambda cmd, **k: SimpleNamespace(returncode=0, stdout="29.0\n"))


def test_auto_uses_docker_only_with_an_image_the_user_chose(monkeypatch):
    monkeypatch.delenv("SWAX_DOCKER_IMAGE", raising=False)
    sb = Sandbox(mode="auto", platform_name="win32", _probe=probe())
    assert sb.active_backend == "win-job" and not sb.in_container and sb.network == "not blocked"
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(sandbox=sb))
    cli_app.cmd_sandbox("image node:22")
    assert sb.active_backend == "docker" and sb.in_container and sb.network == "blocked"
    sb.allow_network = True
    assert sb.network == "allowed"
    assert Sandbox(mode="docker", platform_name="win32", _probe=probe()).active_backend == "docker"
    monkeypatch.setenv("SWAX_DOCKER_IMAGE", "node:22")
    assert Sandbox(mode="auto", platform_name="win32", _probe=probe()).active_backend == "docker"


def test_a_program_missing_in_the_container_is_explained():
    from swarm.tools.local import _container_hint
    box = Sandbox(mode="docker", platform_name="win32", _probe=probe())
    out = _container_hint(box, "sh: 1: git: not found\n[exit code 127]")
    assert "python:3.12-slim" in out and "/sandbox os" in out
    assert _container_hint(box, "fine") == "fine"
    here = Sandbox(mode="os", platform_name="win32", _probe=probe())
    assert _container_hint(here, "x\n[exit code 127]") == "x\n[exit code 127]"


def test_a_sandbox_chosen_by_name_never_falls_back_to_the_pc(tmp_path, monkeypatch):
    from swarm import workspace
    from swarm.tools import local
    monkeypatch.setattr(Sandbox, "refresh", lambda self, **k: self._probe)
    ws = Workspace(root=tmp_path, sandbox=Sandbox(mode="docker", platform_name="win32", _probe=probe(docker=False)))
    with workspace.use(ws):
        for run in (local.bash, local.bash_background, *([local.powershell] if shutil.which("pwsh") or shutil.which("powershell") else [])):
            assert "was not run" in run("echo hi > made.txt")
    assert not (tmp_path / "made.txt").exists() and not ws.bg_tasks


def test_stopping_a_command_stops_its_container(monkeypatch, tmp_path):
    from swarm.tools import local
    box = Sandbox(mode="docker", platform_name="win32", _probe=probe())
    args = box.prepare("sleep 99", tmp_path).args
    started = []
    monkeypatch.setattr(local.subprocess, "Popen", lambda a, **k: started.append(a))
    monkeypatch.setattr(local.processes, "end", lambda proc, job: None)
    local._kill_tree(SimpleNamespace(args=args, stdin=None))
    assert started == [["docker", "rm", "-f", args[args.index("--name") + 1]]]
    local._kill_tree(SimpleNamespace(args="echo hi", stdin=None))
    assert len(started) == 1
    assert args != box.prepare("sleep 99", tmp_path).args               # a name of its own each time


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe or Git Bash is a question on Windows only")
def test_each_command_goes_to_the_shell_it_was_written_for(tmp_path):
    from swarm import workspace
    from swarm.tools import local
    unix = ["gcc -o a a.c && ./a x", "./run.sh", "for i in 1 2; do echo $i; done", "git commit -m 'fix the bug'", "python -c 'print(1)'", "find . -type f",
            "grep -rn type src", "ls | grep copy", "x=5; echo $x", "echo $(date)", "[ -f a ] && echo y", "sleep 2; echo done", "cd src; python app.py", "cat <<EOF\nhi\nEOF"]
    dos = ["python a.py ./x", "node ./cli.js", "dir /b", "type a.txt", "echo %OS%", "echo it's ok", "python -c \"print('x')\"", "npm test", "pytest -q && echo ok",
           "powershell -Command \"$x=3; $x\"", "cd src && copy a b", "python src\\app.py"]
    assert [c for c in unix if not local._wants_git_bash(c)] == []
    assert [c for c in dos if local._wants_git_bash(c)] == []
    unix = ["python a.py\npython b.py", 'python -c "\nprint(1)\n"', "set -e\nnpm test", "docker run \\\n  -it x", "# a note\nls", 'python -c "\ntype = 1\nset = 2\n"', "# only a note"]
    dos = ["echo %OS%\ndir /b", "# a note\npython a.py", "python src\\a.py\npython src\\b.py", "docker run ^\n  -it x", "taskkill /F /PID 7", "set A=1"]
    assert [c for c in unix if not local._wants_git_bash(c)] == [] == [c for c in dos if local._wants_git_bash(c)]
    if local._find_git_bash() is None:
        pytest.skip("Git Bash is not installed")
    with workspace.use(Workspace(root=tmp_path, sandbox=Sandbox(mode="os", workspace_root=tmp_path))):
        assert local.bash("for i in 1 2; do echo n$i; done").split() == ["n1", "n2"]
        task = local.bash_background("for i in 1 2; do echo n$i; done").split()[3]
        deadline = time.time() + 10
        while "exited" not in (out := local.bash_status(task)) and time.time() < deadline:
            time.sleep(0.05)
        assert "n1" in out and "n2" in out


def test_every_line_of_a_command_runs(tmp_path, monkeypatch):
    """cmd.exe ran the first line and dropped the rest without a word: scripts did half of their work, `python -c "` with a script below it nothing."""
    from swarm import workspace
    from swarm.tools import local
    (tmp_path / "a.py").write_text("print('A')")
    script = 'python -c "\nimport sys\nprint(1 + 1)\n"'
    with workspace.use(Workspace(root=tmp_path)):
        assert local.bash("echo one\n\n# a note\necho two").split() == ["one", "two"]
        if os.name == "nt":
            assert local.bash("echo %OS%\nif 1==2 echo no\npython a.py").split() == ["Windows_NT", "A"]
            task = local.bash_background("echo %OS%\necho two").split()[3]
            assert "two" in local.bash_status(task, wait=10) if "wait" in local.bash_status.__code__.co_varnames else time.sleep(2) or "two" in local.bash_status(task)
            assert "nothing was run" in local.bash("set A=1\necho %A%", shell="cmd")
            if local._find_git_bash():
                assert local.bash(script).split() == ["2"] == local.bash(script, shell="cmd").split()
            monkeypatch.setattr(local, "_find_git_bash", lambda: None)
            assert "nothing was run" in local.bash(script) and "nothing was run" in local.bash_background(script)
            assert local.bash("python a.py\npython a.py").split() == ["A", "A"]


@pytest.mark.parametrize("command, stopped", [
    ("taskkill /F /IM python.exe /T", True), ("taskkill //F //IM node.exe", True), ("killall node", True), ("cd x && pkill -f python", True), ("Stop-Process -Name python -Force", True),
    ("Get-Process python | Stop-Process", True), ("wmic process where name='python.exe' delete", True),
    ("taskkill /F /PID 123", False), ("kill 123", False), ("Stop-Process -Id 5", False), ("Get-Process -Id 5 | Stop-Process", False), ("grep -rn killall src", False), ("Get-Process | Select-Object Name", False)])
def test_programs_are_not_ended_by_their_name_without_a_second_thought(tmp_path, monkeypatch, command, stopped):
    """`taskkill /IM python.exe` to stop a test server ends every Python program of the user."""
    from swarm import workspace
    from swarm.tools import local
    ran = []
    monkeypatch.setattr(local, "_run_foreground", lambda args, **k: ran.append(args) or "ran")
    if os.name != "nt":
        monkeypatch.setattr(local.shutil, "which", lambda name: name)       # as if PowerShell were there
    with workspace.use(Workspace(root=tmp_path)):
        for tool in (local.bash, local.powershell) if "-Process" in command else (local.bash,):
            workspace.current().warned.clear()
            ran.clear()
            first = tool(command)
            assert ("user's own ones" in first and not ran) if stopped else (first == "ran"), first
            assert tool(command) == "ran", "the user may want exactly this"


# ----------------------------------------------------------------------- 3. /stop ---

def test_a_follow_up_does_not_run_after_stop(lab):
    prompts = []

    def reply(messages):
        prompts.append(str(messages[-1]))
        return ("list_dir", {"path": "."})

    async def main():
        h, events = lab.make(Flaky("vendor/m", reply=reply), max_steps=50)
        turn = asyncio.create_task(h.turn("first"))
        while not prompts:
            await asyncio.sleep(0.01)
        assert h.ce.followup("SECOND TASK")
        assert h.stop()
        await asyncio.wait_for(turn, 10)
        assert kinds(events) == ["stopped"]
        assert not any("SECOND TASK" in p for p in prompts)
    asyncio.run(main())


# --------------------------------------------------------------------- 4. /replay ---

@dataclass
class Usage:
    cost: Decimal
    raw: object


def test_a_turn_of_a_real_model_is_recorded(tmp_path):
    from swarm.bus import EventBus
    from swarm.evals.replay import ReplayRecorder
    bus = EventBus()
    hub = SimpleNamespace(events=bus, sessions={})
    rec = ReplayRecorder(hub, session_name="main", base_dir=tmp_path)
    secret = "sk-or-v1-" + "ab12" * 16

    class Odd:
        def __str__(self):
            return f"key {secret}"
    bus.publish("main", "turn_start", {"prompt": "hi"})
    bus.publish("main", "usage", {"usage": Usage(Decimal("0.25"), Odd()), "pair": (1, None, True)})
    bus.publish("main", "answer", {"text": "hello"})
    bus.publish("main", "done", {"tokens": 3})
    bus.publish("main", "idle", {})
    assert rec.save_error == ""
    [tape] = rec.store.list()
    data = tape.events[0]["data"] if tape.events[0]["kind"] == "usage" else tape.events[1]["data"]
    assert data["usage"]["cost"] == 0.25 and data["pair"] == [1, None, True]
    assert secret not in json.dumps(tape.to_dict())


def test_a_tape_that_cannot_be_saved_says_so(tmp_path, monkeypatch):
    from swarm.bus import EventBus
    from swarm.evals.replay import ReplayRecorder
    bus = EventBus()
    rec = ReplayRecorder(SimpleNamespace(events=bus, sessions={}), session_name="main", base_dir=tmp_path)
    monkeypatch.setattr(rec.store, "save", lambda tape: (_ for _ in ()).throw(OSError("disk full")))
    bus.publish("main", "turn_start", {"prompt": "hi"})
    bus.publish("main", "idle", {})
    assert "disk full" in rec.save_error


# --------------------------------------------------------------------- 5. /memory ---

def test_memory_added_between_turns_reaches_the_next_turn(lab):
    from swarm import workspace
    from swarm.context import memory
    seen = []

    async def stream(messages, info):
        seen.append(info.instructions or "")
        yield "ok"

    async def main():
        h, _ = lab.make(FunctionModel(stream_function=stream))
        await h.turn("one")
        with workspace.use(h.workspace):
            memory.remember(h.workspace.root, "The deploy word is ZEBRA")
        await h.turn("two")
    asyncio.run(main())
    assert "ZEBRA" not in seen[0] and "ZEBRA" in seen[1]


# ---------------------------------------------------------------- 6. /permissions ---

@pytest.mark.parametrize("rule, hint", [
    ("run_shell(git push*)", "bash:git push*"), ("Bash(git push:*)", "bash:git push*"), ("git push*", "bash:git push*"),
    ("Read(.env)", "read_file:.env"), ("PowerShell(rm *)", "powershell:rm *"), ("shell:rm*", "bash:rm*"),
    ("wirte_file", "write_file"),
])
def test_a_rule_that_could_never_match_is_refused_with_the_right_form(rule, hint):
    from swarm.security.permissions import rule_problem
    assert hint in rule_problem(rule)
    assert rule_problem(hint) == ""


def test_real_rules_are_accepted_and_the_gap_between_shells_is_named():
    from swarm.security.permissions import rule_gap, rule_problem
    for rule in ("bash:git push*", "*:git push*", "mcp_*", "web_*", "github_create_issue", "read_agent_file"):
        assert rule_problem(rule, tools=["read_agent_file"], servers=["github"]) == ""
    assert "powershell" in rule_gap("bash:git push*") and "*:git push*" in rule_gap("bash:git push*")
    assert rule_gap("*:git push*") == rule_gap("write_file") == ""


def test_the_command_does_not_save_a_useless_rule(tmp_path, monkeypatch):
    pm = PermissionPolicy(root=tmp_path)
    box = SimpleNamespace(describe=lambda: [], mcp=SimpleNamespace(describe=lambda: []))
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(permissions=pm, harness=SimpleNamespace(toolbox=box)))
    for sub in ("deny", "allow", "ask"):
        cli_app.cmd_permissions(f"{sub} run_shell(git push*)")
    assert pm.deny_rules == pm.allow_rules == pm.session_ask == []
    cli_app.cmd_permissions("deny *:git push*")
    assert pm.deny_rules == ["*:git push*"]
    assert all(pm.evaluate(t, {"command": "git push origin"}, tmp_path)[0] == "deny" for t in ("bash", "powershell", "bash_background"))


# ----------------------------------------------------------------- 7. model list ---

def test_models_openrouter_no_longer_has_are_left_out(monkeypatch):
    specs = {e.spec for e in catalog.curated()}
    for gone in ("anthropic/claude-sonnet-4-5", "deepseek/deepseek-r1:free", "google/gemini-2.5-pro",
                 "meta-llama/llama-3.3-70b-instruct:free", "qwen/qwen3-coder:free"):
        assert f"openrouter:{gone}" not in specs
    live = catalog.parse_openrouter({"data": [{"id": "nvidia/nemotron-3.5-super-vl:free"}, {"id": "new/model"}]})
    monkeypatch.setattr(catalog, "openrouter_models", lambda **_: (live, ""))
    monkeypatch.setattr(catalog, "ollama_models", lambda **_: [])
    shown = {e.spec for e in catalog.all_models()[0]}
    assert "super-vl" in shown and "ultra" not in shown and "openrouter:new/model" in shown
    assert "openai:gpt-4.1" in shown                                    # other providers are not judged by this list
    monkeypatch.setattr(catalog, "openrouter_models", lambda **_: ([], "offline"))
    assert "ultra" in {e.spec for e in catalog.all_models()[0]}


# ------------------------------------------------------------------------ 8. /mcp ---

def test_mcp_add_keeps_quoted_paths_and_hashes_whole(monkeypatch):
    from swarm.tools.mcp_client import MCPManager
    calls = []
    runner = SimpleNamespace(harness=SimpleNamespace(toolbox=SimpleNamespace(mcp=MCPManager())),
                             mcp_add=lambda name, words: calls.append((name, words)) or {"status": "connected", "name": name, "tools": []})
    monkeypatch.setattr(cli_app, "runner", runner)
    cli_app.cmd_mcp(r'add files "C:\Program Files\nodejs\npx.cmd" -y server "D:\My Docs" #1 end')
    assert calls == [("files", [r"C:\Program Files\nodejs\npx.cmd", "-y", "server", r"D:\My Docs", "#1", "end"])]


# -------------------------------------------------------- 9. and 10. network, pool ---

def test_the_answer_for_a_friend_follows_the_length_asked_for():
    from swarm.net.node import CONSULTANT_PROMPT
    assert "length" in CONSULTANT_PROMPT and "one sentence" in CONSULTANT_PROMPT


def test_models_share_one_warm_connection_pool(monkeypatch):
    from swarm.providers import make_model, pooled_http_client
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")

    async def main():
        client = pooled_http_client()
        assert client is not None and client is pooled_http_client()
        assert client.timeout.read >= 600                               # big models think for minutes
        a, b = make_model("super-vl"), make_model("ultra")
        assert a.client._client is client and b.client._client is client
        await client.aclose()
        assert pooled_http_client() is not client
    asyncio.run(main())


def test_a_folder_named_h2_does_not_turn_http2_on(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    if subprocess.run([sys.executable, "-c", "import h2.config"], capture_output=True).returncode == 0:
        pytest.skip("h2 is installed")
    (tmp_path / "h2").mkdir()
    code = "from swarm import providers; assert providers._HAS_HTTP2 is False; assert providers.pooled_http_client()"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(Path(__file__).parent.parent)])}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-500:]


def test_model_can_be_given_as_an_option():
    """argparse used to read --model as short for --models, and the default model started without a word."""
    assert cli_app.parse_args(["--model", "ultra"]).model == cli_app.parse_args(["ultra"]).model == "ultra"
    assert cli_app.parse_args([]).model is None
    assert cli_app.parse_args(["--models", "a,b"]).models == "a,b"
