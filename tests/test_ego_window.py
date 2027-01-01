"""swax works in the user's ego browser with the user looking on: its window is there before the first step, never only a hidden service."""
import os
import sys

import pytest

from swarm import workspace
from swarm.tools import ego, local
from swarm.workspace import Workspace


@pytest.mark.parametrize("command", [
    "ego-browser nodejs < .ego/round-1.mjs", "cat a.mjs | ego-browser nodejs", "ego-browser.exe nodejs -e 'x'", "cd x && ego-browser --ego-server-name=app-a nodejs < a",
    '& "C:\\Users\\x y\\.local\\share\\ego\\active_version_dir\\ego-browser.exe" nodejs -e "1"', "Get-Content a.mjs | ego-browser nodejs", "~/.local/bin/ego-browser nodejs <<'EOF'\n1\nEOF"])
def test_work_in_the_browser_is_noticed(command):
    assert ego.works_in_it(command)


@pytest.mark.parametrize("command", ["ego-browser skill", "ego-browser --help", "cat ~/.claude/skills/ego-browser/SKILL.md", "npm i my-ego-browser nodejs", "ls .ego", "node app.js", ""])
def test_other_commands_open_no_window(command):
    assert not ego.works_in_it(command)


class Screen:
    """`state`: "", "hidden" or "seen". `comes`: after how many starts there is a window."""
    def __init__(self, state, comes=1):
        self.state, self.comes, self.opened = state, comes, []

    def open(self, program, *, by_explorer):
        self.opened.append("explorer" if by_explorer else "direct")
        if len(self.opened) >= self.comes:
            self.state = "seen"


@pytest.fixture
def screen(monkeypatch):
    def make(**kw):
        s = Screen(**kw)
        monkeypatch.setattr(ego, "program", lambda: "C:/ego/ego.exe")
        monkeypatch.setattr(ego, "_state", lambda program: s.state)
        monkeypatch.setattr(ego, "_open", s.open)
        monkeypatch.setattr(ego, "WAIT", 0.3)
        return s
    return make


def test_a_hidden_browser_gets_its_window_once(screen):
    s = screen(state="hidden")
    for command in ("ego-browser nodejs < a", "ego-browser nodejs < b", "ls"):         # then it is there
        assert ego.show(command) == "" and s.opened == ["direct"]


def test_one_that_does_not_run_is_started_by_explorer_so_that_it_outlives_swax(screen):
    s = screen(state="")
    assert ego.show("ego-browser nodejs < a") == "" and s.opened == ["explorer"]
    s = screen(state="", comes=2)
    assert ego.show("ego-browser nodejs < a") == "" and s.opened == ["explorer", "direct"]


def test_a_window_that_is_there_is_left_alone(screen):
    s = screen(state="seen")
    assert ego.show("ego-browser nodejs < a") == "" and s.opened == []


def test_when_no_window_comes_the_model_hears_what_to_tell_the_user(screen):
    screen(state="hidden", comes=99)
    assert "Start menu" in ego.show("ego-browser nodejs < a")


def test_without_ego_lite_nothing_happens(monkeypatch):
    monkeypatch.setattr(ego, "program", lambda: "")
    monkeypatch.setattr(ego, "_open", lambda *a, **k: pytest.fail("opened"))
    assert ego.show("ego-browser nodejs < a") == ""


@pytest.mark.parametrize("how", ["bash", "powershell", "bash_background"])
def test_every_way_to_run_a_command_shows_the_browser_first(tmp_path, monkeypatch, how):
    if how == "powershell" and os.name != "nt":
        pytest.skip("Windows")
    asked = []
    monkeypatch.setattr(ego, "show", lambda command: asked.append(command) or "the window did not come")
    with workspace.use(ws := Workspace(tmp_path)):
        said = getattr(local, how)("echo ego-browser nodejs")
        local.kill_all_background(ws)
    assert asked == ["echo ego-browser nodejs"] and "the window did not come" in said


@pytest.mark.skipif(sys.platform != "win32", reason="Windows")
def test_looking_for_windows_of_a_program():
    assert ego._state(sys.executable + ".not-there") == ""
    assert ego.program() == "" or ego.program().lower().endswith("ego.exe")
