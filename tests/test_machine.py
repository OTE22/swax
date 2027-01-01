"""What this PC has: terminals, programs, the right image, and starting Docker only after a yes."""

from __future__ import annotations

import asyncio
import os
import re
from types import SimpleNamespace

import pytest

from swarm import machine, workspace
from swarm.cli import app as cli_app
from swarm.harness import Harness
from swarm.security.permissions import PermissionDecision, PermissionPolicy
from swarm.security.sandbox import Sandbox
from swarm.tools import local
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def has(*names):
    return lambda name: f"/bin/{name}" if name in names else None


# --------------------------------------------------- 1. know the PC from the start ---

def test_the_agent_is_told_the_terminals_and_programs(tmp_path):
    from swarm.harness import base_prompt
    text = base_prompt(tmp_path)
    assert machine.facts() in text and "Terminals on this PC" in text and "Programs on this PC" in text
    assert "`bash` tool" in text


def test_facts_name_what_is_there_and_what_is_missing(monkeypatch):
    monkeypatch.setattr(machine, "_on_path", lambda: {"git", "python3"})
    monkeypatch.setattr(machine.shutil, "which", has("git", "python3"))
    text = machine.facts.__wrapped__()
    assert "Programs on this PC: git, python3." in text and "Not installed: node, docker." in text
    assert "don't use the `powershell` tool" in text


def test_programs_are_found_by_looking_once_into_each_folder(tmp_path, monkeypatch):
    name = "mytool.CMD" if os.name == "nt" else "mytool"
    (tmp_path / name).write_text("")
    (tmp_path / "notes.txt").write_text("")
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path), str(tmp_path / "gone"), ""]))
    assert "mytool" in machine._on_path()


@pytest.mark.skipif(os.name != "nt", reason="the Store's empty python.exe is a Windows thing")
def test_the_store_placeholder_is_not_python(tmp_path, monkeypatch):
    fake = tmp_path / "WindowsApps" / "python.exe"
    fake.parent.mkdir()
    fake.write_bytes(b"")
    monkeypatch.setattr(machine.shutil, "which", lambda n: str(fake))
    assert machine.find_program("python") is None


# --------------------------------------------------------------- 2. wrong terminal ---

@pytest.mark.parametrize("ran, output, says", [
    ("cmd", "'Get-ChildItem' is not recognized as an internal or external command,\noperable", "`powershell` tool"),
    ("bash", "/usr/bin/bash: line 1: Get-Content: command not found\n[exit code 127]", "`powershell` tool"),
    ("cmd", "'grep' is not recognized as an internal or external command,", "`bash` tool"),
    ("powershell", "The term 'sed' is not recognized as the name of a cmdlet", "`bash` tool"),
    ("powershell", "The token '&&' is not a valid statement separator in this version.", "with ;"),
    ("bash", "sh: 1: nosuch: not found", "not installed"),
    ("cmd", "'nosuch' is not recognized as an internal or external command,", "not installed"),
])
def test_a_command_for_another_terminal_gets_the_right_advice(monkeypatch, ran, output, says):
    monkeypatch.setattr(machine.shutil, "which", has("powershell", "bash"))
    monkeypatch.setattr(machine, "terminals", lambda: {"Git Bash": "", "cmd.exe": ""})
    assert says in machine.wrong_shell_hint(ran, output)


def test_ordinary_failures_get_no_advice(monkeypatch):
    monkeypatch.setattr(machine.shutil, "which", has("git"))
    for output in ("error: not found", "user 12: not found", "FAILED tests/test_a.py", "git: 'x' is not a git command", ""):
        assert machine.wrong_shell_hint("bash", output) == ""


def test_the_advice_is_added_and_the_command_runs_only_once(tmp_path):
    with workspace.use(Workspace(root=tmp_path)):
        out = local.bash("echo x>> ran.txt && nosuchtool99")
    assert "nosuchtool99 is not installed" in out
    assert re.search(r"\[exit code \d+\]$", out)            # still last: the screen shows ✗ by it
    assert (tmp_path / "ran.txt").read_text().split() == ["x"]


@pytest.mark.skipif(os.name != "nt" or local._find_git_bash() is None, reason="needs Windows with Git Bash")
def test_the_agent_can_name_the_shell(tmp_path):
    with workspace.use(Workspace(root=tmp_path)):
        assert local.bash("echo %OS%", shell="bash").strip() == "%OS%"
        assert local.bash("echo $HOME", shell="cmd").strip() == "$HOME"


# --------------------------------------------------------------- 3. starting Docker ---

def docker_probe(up):
    from swarm.security.sandbox import detect_backends
    return detect_backends(platform_name="win32", which_fn=has("docker"), run_fn=lambda cmd, **k: SimpleNamespace(
        returncode=0 if up else 1, stdout="29.0\n" if up else ""))


@pytest.fixture
def docker(monkeypatch):
    """A Docker that is off until it is started, one look later."""
    d = SimpleNamespace(up=False, starts=0, problem="")

    def start():
        d.starts += 1
        d.up = not d.problem
        return d.problem
    monkeypatch.setattr(machine, "start_docker", start)
    monkeypatch.setattr(machine, "docker_state", lambda timeout=5: (d.up, "running (v29.0)" if d.up else "installed (daemon not running)"))
    monkeypatch.setattr(Sandbox, "refresh", lambda self, **k: setattr(self, "_probe", docker_probe(d.up)) or self._probe)
    return d


class Person:
    def __init__(self, action):
        self.action, self.asked = action, []

    async def ask_permission(self, req):
        self.asked.append(req)
        await asyncio.sleep(0.01)
        return PermissionDecision(action=self.action)


def offer(person, sandbox, times=1, mode="default"):
    events = []

    async def main():
        pm = PermissionPolicy(mode=mode, prompter=person)
        await asyncio.gather(*(machine.offer_docker(sandbox, pm, lambda k, d: events.append((k, d))) for _ in range(times)))
    asyncio.run(main())
    return events


def test_docker_starts_after_a_yes_and_two_agents_ask_once(docker):
    person, sb = Person("allow_once"), Sandbox(mode="docker", _probe=docker_probe(False))
    events = offer(person, sb, times=2)
    assert len(person.asked) == 1 and docker.starts == 1
    assert sb.active_backend == "docker"
    assert events == [("docker_starting", {}), ("docker_started", {"ok": True, "problem": ""})]
    assert "restart by themselves" in person.asked[0].assessment.target          # what else will start


def test_full_access_starts_docker_without_a_question(docker):
    person, sb = Person("deny"), Sandbox(mode="docker", _probe=docker_probe(False))
    offer(person, sb, mode="yolo")
    assert person.asked == [] and docker.starts == 1 and sb.active_backend == "docker"


def test_a_no_starts_nothing_and_is_not_asked_again_until_chosen_anew(docker):
    person, sb = Person("deny"), Sandbox(mode="docker", _probe=docker_probe(False))
    offer(person, sb)
    offer(person, sb)
    assert len(person.asked) == 1 and docker.starts == 0
    docker.up = True
    sb.set_mode("docker")
    assert sb.docker_refused is False


def test_nobody_is_asked_when_docker_is_not_wanted_or_nobody_can_answer(docker):
    person = Person("allow_once")
    offer(person, Sandbox(mode="auto", image_chosen=True, _probe=docker_probe(False)))
    offer(person, Sandbox(mode="docker", _probe=docker_probe(True)))
    offer(None, Sandbox(mode="docker", _probe=docker_probe(False)))
    offer(person, None)
    assert person.asked == [] and docker.starts == 0


def test_a_start_that_fails_says_why(docker):
    docker.problem = "Docker Desktop was not found."
    sb = Sandbox(mode="docker", _probe=docker_probe(False))
    assert offer(Person("allow_once"), sb)[-1] == ("docker_started", {"ok": False, "problem": docker.problem})


def test_the_agents_first_command_brings_the_question(docker, tmp_path, monkeypatch):
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel
    ran = []
    monkeypatch.setattr(local, "bash", lambda command, **k: ran.append(docker.up) or "ok")

    async def stream(messages, info):
        if len(messages) == 1:
            yield {0: DeltaToolCall(name="bash", json_args='{"command": "ls"}', tool_call_id="c1")}
        else:
            yield "done"
    person = Person("allow_once")
    h = Harness(FunctionModel(stream_function=stream), toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                workspace=Workspace(root=tmp_path, sandbox=Sandbox(mode="docker", _probe=docker_probe(False))),
                permissions=PermissionPolicy(allow_rules=["bash"], root=tmp_path, prompter=person))
    assert asyncio.run(h.turn("list")) == "done"
    assert [r.tool for r in person.asked] == ["start_docker"]
    assert ran == [True]                                    # Docker was up before the command ran


def test_how_docker_is_started_on_each_system(monkeypatch, tmp_path):
    monkeypatch.setattr(machine.shutil, "which", has("docker"))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    ran, opened = [], []

    def run(code):
        return lambda cmd, **k: ran.append(cmd) or SimpleNamespace(returncode=code)
    assert machine.start_docker(run_fn=run(0)) == "" and ran == [["/bin/docker", "desktop", "start", "--detach"]]
    start = lambda plat: machine.start_docker(run_fn=run(1), popen=lambda cmd, **k: opened.append(cmd), platform=plat)  # noqa: E731
    assert "sudo systemctl start docker" in start("linux")
    assert "not found" in start("win32") and "not found" in start("darwin") and opened == []
    exe = tmp_path / "Docker" / "Docker" / "Docker Desktop.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert start("win32") == "" and opened == [[str(exe)]]
    monkeypatch.setenv("DOCKER_HOST", "tcp://far:2375")
    assert "DOCKER_HOST" in machine.start_docker(run_fn=run(0))
    monkeypatch.setattr(machine.shutil, "which", has())
    assert "not installed" in machine.start_docker(run_fn=run(0))


def test_waiting_for_docker_ends():
    looks = iter([(False, ""), (False, ""), (True, "")])
    assert machine.wait_for_docker(5, state=lambda: next(looks), pause=0) is True
    assert machine.wait_for_docker(0.02, state=lambda: (False, ""), pause=0.01) is False


@pytest.fixture
def screen(monkeypatch):
    lines = []
    for kind in ("ok", "info", "warn", "error"):
        monkeypatch.setattr(cli_app.ui, kind, lambda text, kind=kind: lines.append(f"{kind}: {text}"))
    return lines


def test_the_docker_command(docker, screen, monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    sb = Sandbox(mode="auto", _probe=docker_probe(False))
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(sandbox=sb))
    cli_app.cmd_docker("")
    assert docker.starts == 0 and "/docker start" in capsys.readouterr().out
    cli_app.cmd_docker("start")
    assert docker.starts == 1 and "ok: Docker is ready." in screen
    cli_app.cmd_docker("start")
    assert docker.starts == 1 and any("already running" in line for line in screen)
    cli_app.cmd_docker("stop")
    assert "Usage" in screen[-1]


def test_choosing_the_docker_sandbox_asks_and_a_no_changes_nothing(docker, screen, monkeypatch, tmp_path):
    from swarm.cli import picker
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_app.ui, "INTERACTIVE", True)
    sb = Sandbox(mode="os", _probe=docker_probe(False))
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(sandbox=sb))
    monkeypatch.setattr(picker, "pick", lambda *a, **k: None)
    cli_app.cmd_sandbox("docker")
    assert sb.mode == "os" and docker.starts == 0
    monkeypatch.setattr(picker, "pick", lambda *a, **k: True)
    cli_app.cmd_sandbox("docker")
    assert sb.mode == "docker" and docker.starts == 1


# ------------------------------------------------------------------- 4. the image ---

def test_the_image_follows_the_project(tmp_path):
    assert machine.suggest_image(tmp_path) == ("", "")
    (tmp_path / "package.json").write_text("{}")
    assert machine.suggest_image(tmp_path) == ("node:22", "the project has package.json")
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "a.py").write_text("")
    for i in range(3):                                      # installed packages say nothing about the project
        (tmp_path / "node_modules").mkdir(exist_ok=True)
        (tmp_path / "node_modules" / f"{i}.js").write_text("")
    assert machine.suggest_image(tmp_path)[0] == "python:3.12"
    (tmp_path / ".devcontainer").mkdir()
    file = tmp_path / ".devcontainer" / "devcontainer.json"
    file.write_text('{\n  // ours\n  "image": "ghcr.io/me/dev:1.2"\n}')
    assert machine.suggest_image(tmp_path)[0] == "ghcr.io/me/dev:1.2"
    file.write_text('{\n  "image": "--privileged"\n}')      # a project file must not smuggle in Docker options
    assert machine.suggest_image(tmp_path)[0] == "python:3.12"


def test_image_names_and_the_tip(screen, monkeypatch, tmp_path):
    for good in ("node:22", "ghcr.io/a/b:1.0", "localhost:5000/x", "python"):
        assert machine.valid_image(good)
    for bad in ("--privileged", "-v", "a b", "", "x;y"):
        assert not machine.valid_image(bad)
    (tmp_path / "package.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    sb = Sandbox(mode="os", _probe=docker_probe(True))
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(sandbox=sb))
    cli_app.cmd_sandbox("image --privileged")
    assert sb.docker_image != "--privileged" and "not an image name" in screen[-1]
    cli_app.cmd_sandbox("image")
    assert "/sandbox image node:22" in screen[-1]
    box = Sandbox(mode="docker", _probe=docker_probe(True))
    with workspace.use(Workspace(root=tmp_path, sandbox=box)):
        hint = local._container_hint(box, "git: not found\n[exit code 127]")
        assert "/sandbox image node:22" in hint and hint.endswith("\n[exit code 127]")


def test_a_program_in_the_folder_is_not_called_missing(tmp_path):
    from swarm import workspace
    (tmp_path / "words.exe").write_bytes(b"x")
    with workspace.use(workspace.Workspace(root=tmp_path)):
        assert "./words.exe" in machine.wrong_shell_hint("bash", "bash: line 1: words.exe: command not found")
        said = machine.wrong_shell_hint("cmd", "'words.exe' is not recognized as an internal or external command,")
        assert "lies in this folder" in said and ".\\words.exe" in said or machine.os.name != "nt"
        assert "is not installed" in machine.wrong_shell_hint("bash", "bash: line 1: worms: command not found")
