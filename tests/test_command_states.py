"""Commands while something else is going on: a helper woke the main session, a turn could not start, a teammate works."""

from __future__ import annotations

import asyncio
import io
import re
import time

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from rich.console import Console

from swarm.cli import app as cli_app
from swarm.cli import gui as ui
from swarm.cli.runner import Runner
from swarm.hub import SessionBusy


def until(true, seconds=10.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if true():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def screen(monkeypatch):
    out = io.StringIO()
    console = Console(file=out, width=240, no_color=True, highlight=False)
    monkeypatch.setattr(ui, "console", console)
    return lambda: re.sub(r"\s+", " ", out.getvalue())


@pytest.fixture
def desk(tmp_path, monkeypatch, screen):
    """A real runner whose model answers only when `desk.gate` is set."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    gate = asyncio.Event()

    async def answer(messages, info):
        await gate.wait()
        return ModelResponse(parts=[TextPart("done")])

    async def stream(messages, info):
        await gate.wait()
        yield "done"

    runner = Runner(FunctionModel(answer, stream_function=stream))
    runner.gate = gate
    runner.open = lambda: runner.loop.call_soon_threadsafe(gate.set)
    monkeypatch.setattr(cli_app, "runner", runner)
    try:
        yield runner
    finally:
        runner.open()
        runner.close()


def woken_by_a_helper(runner):
    """A turn of the main session that this terminal did not start."""
    future = runner.hub.send("main", "prompt", "the tests are green", sender="worker")
    assert until(lambda: runner.session.busy)
    return future


# ---------------------------------------------------------------- busy

def test_the_runner_is_busy_when_a_helper_woke_the_session(desk):
    assert not desk.busy
    turn = woken_by_a_helper(desk)
    assert desk.busy and cli_app.busy()
    desk.open()
    turn.result(10)
    assert until(lambda: not desk.busy)


@pytest.mark.parametrize("command", ["/clear", "/resume latest", "/autopilot add a page"])
def test_idle_commands_are_refused_while_a_helper_turn_runs(desk, screen, command):
    woken_by_a_helper(desk)
    tasks = len(desk.hub.board._tasks)
    cli_app.handle_command(command)
    assert f"{command.split()[0]} can't be used while the agent works" in screen()
    assert "SessionBusy" not in screen() and "started" not in screen()
    assert len(desk.hub.board._tasks) == tasks


def test_stop_ends_a_turn_that_a_helper_started(desk, screen):
    woken_by_a_helper(desk)
    cli_app.handle_command("/stop")
    assert "only works while" not in screen()
    assert until(lambda: not desk.busy)


def test_a_piped_line_waits_for_the_turn_of_a_helper(desk, monkeypatch):
    woken_by_a_helper(desk)
    lines, seen = iter(["next task"]), []

    def read():
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", read)
    monkeypatch.setattr(cli_app, "route", lambda line: seen.append((line, desk.session.busy)))
    desk.loop.call_soon_threadsafe(desk.loop.call_later, 0.4, desk.gate.set)
    cli_app.main_piped()
    assert seen == [("next task", False)]


# ---------------------------------------------------------------- a turn that could not run

@pytest.mark.parametrize("how", ["run", "start"])
def test_a_turn_that_is_refused_is_shown(desk, screen, how):
    turn = woken_by_a_helper(desk)
    getattr(desk, how)("second task")
    assert until(lambda: "still working on a turn" in screen())
    desk.open()
    turn.result(10)


@pytest.mark.parametrize("how", ["run", "start"])
def test_an_unexpected_failure_of_a_turn_is_shown(desk, screen, monkeypatch, how):
    async def broken(*args, **kwargs):
        raise KeyError("history")

    monkeypatch.setattr(desk.harness, "turn", broken)
    getattr(desk, how)("a task")
    assert until(lambda: "KeyError" in screen() and "history" in screen())


def test_a_stopped_turn_is_not_an_error(desk, screen):
    desk.start("a task")
    assert until(lambda: desk.session.busy)
    desk.loop.call_soon_threadsafe(desk.session.turn.cancel)
    assert until(lambda: not desk.busy)
    time.sleep(0.1)
    assert "failed" not in screen() and "cancelled" not in screen()


def test_a_good_turn_shows_no_error(desk, screen):
    desk.open()
    desk.run("a task")
    assert not desk.busy and "failed" not in screen()


def test_busy_is_still_an_error_for_the_programs_that_use_the_hub(desk):
    woken_by_a_helper(desk)
    with pytest.raises(SessionBusy):
        desk.hub.send("main", "prompt", "again").result(5)


# ---------------------------------------------------------------- hints

def test_team_cleanup_names_the_option_of_the_command(desk, screen):
    desk.hub.team.create("demo", lead="main")
    desk.call(desk.hub.team.spawn_teammate("ann", role="tester", model=desk.harness.model, worktree=False), timeout=20)
    desk.hub.send("ann", "prompt", "work")
    assert until(lambda: desk.hub.sessions["ann"].busy)
    cli_app.handle_command("/team cleanup")
    assert "/team cleanup --force" in screen() and "force=True" not in screen()
    cli_app.handle_command("/team cleanup --force")
    assert "Cleaned up team" in screen() and "ann" not in desk.hub.sessions


def test_agents_show_tells_where_a_running_agent_is(desk, screen):
    desk.spawn("ann", desk.harness.model, worktree=False)
    cli_app.handle_command("/agents show ann")
    assert "/bg peek ann" in screen() and "/agents list" in screen() and "Unknown agent" not in screen()
    cli_app.handle_command("/agents show nobody")
    assert "Unknown agent 'nobody'" in screen()


def test_the_line_after_a_turn_says_what_came_from_the_cache():
    """"in 1,009,957" alone looks like a mistake: each step sends the whole chat again, and the provider keeps most of it."""
    from swarm.cli import gui

    def line(**turn):
        with gui.console.capture() as got:
            gui.show_turn_stats({"prompt": 1_009_957, "completion": 1_799, "reasoning": 0, **turn}, 60.0, 16, "test")
        return " ".join(got.get().split())
    assert "16 steps" in line(cached=975_936) and "in 34,021 new + 975,936 cached · out 1,799" in line(cached=975_936)
    assert "in 1,009,957 · out" in line(cached=0) and "in 1,009,957 · out" in line()
