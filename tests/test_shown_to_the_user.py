"""What swax saw itself (tests, an interrupted action, a point that left the plan) reaches the editor, the terminal and a script."""
import asyncio
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from test_acp_editor import SAY_OK, Client, call, model_of

from swarm import actions
from swarm.cli import gui, oneshot

WRONG, RIGHT = "def add(a, b):\n    return a - b\n", "def add(a, b):\n    return a + b\n"
DONE = ModelResponse(parts=[TextPart("All tests pass, it is finished.")])         # says so whatever happened


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    monkeypatch.setenv("SWAX_REVIEW", "off")
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    return work


def steps(code):
    return [call("write_file", {"file_path": "calc.py", "content": code}, "w"), call("run_tests", {}, "t"), *[DONE] * 6]


@pytest.mark.parametrize("code, state", [(WRONG, "failed"), (RIGHT, "passed")])
def test_the_editor_is_told_what_the_tests_said_and_not_what_the_model_says(home, code, state):
    async def run():
        async with Client(home, model_of(*steps(code))) as c:
            await c.new()
            await c.ask("write add")
            (told,) = c.swax_events("tests")
            assert told["state"] == state and told["text"].startswith("Tests: 1 " + state)
    asyncio.run(run())


def test_an_editor_hears_that_nothing_was_tested_and_nothing_when_nothing_changed(home):
    async def run():
        async with Client(home, model_of(call("write_file", {"file_path": "x.py", "content": "A = 1\n"}), *[DONE] * 6)) as c:
            await c.new()
            await c.ask("go")
            assert [e["state"] for e in c.swax_events("tests")] == ["not_run"]
        async with Client(home, model_of(SAY_OK)) as c:
            await c.new()
            await c.ask("hello")
            assert not c.swax_events("tests")
    asyncio.run(run())


def test_an_editor_is_told_about_an_interrupted_push_and_a_dropped_point(home):
    actions._folder().mkdir(parents=True)
    (actions._folder() / "old.json").write_text(json.dumps({"root": str(home.resolve()), "pid": 999_999_9, "pid_started": "x", "at": __import__("time").time(), "actions": [
        {"call": "p", "tool": "bash", "what": "git push origin main", "why": "sends commits to a server", "at": __import__("time").time(), "state": "started"}]}), encoding="utf-8")
    plan = [{"content": "Add the export", "status": "pending", "check": "pytest"}, {"content": "Write the mail", "status": "pending"}]
    model = model_of(call("write_todos", {"todos": plan}, "1"), call("write_todos", {"todos": plan[:1], "removed_because": "The user has no mail server"}, "2"), *[DONE] * 6)

    async def run():
        async with Client(home, model) as c:
            await c.new()
            await c.ask("go")
            notes = [e["text"] for e in c.swax_events("note")]
            assert any("git push origin main" in n and "not known" in n for n in notes)
            assert any("Write the mail" in n and "no mail server" in n for n in notes), notes
    asyncio.run(run())


def test_a_script_reads_the_real_result(home, capsys):
    assert oneshot.main("write add", model=model_of(*steps(WRONG)), root=str(home), permission_mode="yolo", as_json=True) is not None
    out = capsys.readouterr()
    assert json.loads(out.out)["tests"]["state"] == "failed"
    oneshot.main("write add", model=model_of(*steps(WRONG)), root=str(home), permission_mode="yolo")
    out = capsys.readouterr()
    assert "Tests: 1 failed" in out.err and "Tests:" not in out.out             # the answer itself stays as it was written


@pytest.mark.parametrize("state, mark", [("passed", "✓"), ("failed", "✗"), ("not_run", "○")])
def test_the_terminal_shows_it_in_one_line(capsys, state, mark):
    gui.show_turn_stats({"prompt": 1, "completion": 1, "cached": 0, "reasoning": 0, "total": 2, "requests": 1}, 2.0, 1, "m", tests={"state": state, "text": "Tests: 3 [red]x[/] \x1b[31m"})
    line = next(x for x in capsys.readouterr().out.splitlines() if "Tests:" in x)
    assert mark in line and "[red]x[/]" in line and "\x1b[31m" not in line
