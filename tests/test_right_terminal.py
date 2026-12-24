"""Commands go to the terminal they are written for, and a locked pytest folder doesn't stop the tests."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm import machine, workspace
from swarm.context.engineering import ContextEngineering
from swarm.security.permissions import PermissionPolicy
from swarm.tools import local, test_runner
from swarm.workspace import Workspace


@pytest.fixture
def windows(monkeypatch):
    """A Windows PC with Git Bash and only the old PowerShell."""
    has = {"powershell", "git", "python"}
    monkeypatch.setattr(machine, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(machine.shutil, "which", lambda n, *a, **k: f"C:/{n}.exe" if n in has else None)
    monkeypatch.setattr(machine, "terminals", lambda: {"Git Bash": "", "cmd.exe": "", "Windows PowerShell 5.1": ""})
    return has


@pytest.mark.parametrize("tool, command", [
    ("bash", "Get-ChildItem C:/ | Select-Object -First 3"),
    ("bash", "cd src; Get-Content a.txt"),
    ("bash", r"& .venv\Scripts\python.exe -m pytest"),
    ("bash", r'cd "E:\x y"; & .venv\Scripts\python.exe -m pytest -q'),
    ("bash", "python -m pytest -q 2>&1 | Select-Object -Last 60"),
    ("bash", "echo $env:PATH"),
    ("bash_background", "Start-Process notepad"),
])
def test_powershell_given_to_bash(windows, tool, command):
    assert "`powershell` tool" in machine.right_terminal(tool, command)


@pytest.mark.parametrize("command", [
    "cd src && python -m pytest", "python x.py | tail -5", "ls | grep foo", "export A=1; python x.py", "python x.py 2>/dev/null",
    "rm -rf build", "if [ -f a.txt ]; then echo yes; fi", "for f in *.py; do echo $f; done", "cat <<EOF\nhi\nEOF",
])
def test_bash_given_to_powershell(windows, command):
    assert "`bash` tool" in machine.right_terminal("powershell", command)


@pytest.mark.parametrize("tool, command", [
    ("bash", 'git commit -m "Get-Item && Set-Content now work"'),
    ("bash", "powershell -Command \"Get-Process | Select-Object -First 1\""),
    ("bash", "cat > a.ps1 <<'EOF'\nGet-Process\n& x.exe\n$env:A\nEOF\necho done"),
    ("bash", "grep -rn 'Get-ChildItem' ."), ("bash", "sleep 5 & echo started"), ("bash", "ls -la && rm -rf build | tail -3"),
    ("bash", "echo hi  # Get-Process"), ("bash", "apt-get install x; pre-commit run; docker-compose up"),
    ("bash", "dir & type a.txt"),
    ("powershell", r"& .venv\Scripts\python.exe -m pytest -q 2>&1 | Select-Object -Last 60"),
    ("powershell", 'git commit -m "a && b | grep c"'), ("powershell", "@'\ngrep x && y\n'@ | Set-Content a.txt"),
    ("powershell", "Get-Service | Where-Object { $_.Status -eq 'Running' -and $_.Name }"),
    ("powershell", "$x = @{ head = 1; source = 2 }; $x.head"), ("powershell", "function head($n) { $input }; ls | head 3"),
    ("powershell", "foreach ($f in ls) { rm $f -Recurse }  # like rm -rf && more"), ("powershell", "cat a.txt; ls; cp a b"),
])
def test_right_commands_are_left_alone(windows, tool, command):
    assert machine.right_terminal(tool, command) == ""


def test_it_depends_on_what_is_installed(windows, monkeypatch):
    windows |= {"grep", "pwsh"}
    assert machine.right_terminal("powershell", "ls | grep x && echo y") == ""       # a real grep, and PowerShell 7 has &&
    monkeypatch.setattr(machine, "terminals", lambda: {"cmd.exe": ""})
    assert machine.right_terminal("powershell", "ls | tail -3") == ""                # no Git Bash to send it to
    assert "$env:" not in machine.right_terminal("bash", "echo $env:A", "cmd")
    monkeypatch.setattr(machine, "os", SimpleNamespace(name="posix", environ=os.environ))
    assert machine.right_terminal("bash", "Get-Process") == "" and machine.which_one() == ""


def test_the_agent_is_told_the_rule(windows):
    assert "Which one: `bash` for git" in machine.which_one() and "registry" in machine.which_one()


def test_the_user_is_not_asked_and_nothing_runs(windows, tmp_path):
    asked, ran, events = [], [], []

    class Person:
        async def ask_permission(self, req):
            asked.append(req)

    async def handler(args):
        ran.append(args)
        return "ran"

    async def main():
        ce = ContextEngineering(base_prompt="x", listener=lambda k, d: events.append(k),
                                permissions=PermissionPolicy(mode="default", prompter=Person()))
        with workspace.use(Workspace(root=tmp_path)):
            return await ce.wrap_tool_execute(None, call=SimpleNamespace(tool_name="bash", tool_call_id="1"), tool_def=None,
                                              args={"command": "cd x; Get-Content a.txt"}, handler=handler)
    out = asyncio.run(main())
    assert out.startswith("Error: nothing was run") and "`powershell` tool" in out
    assert asked == ran == [] and "tool_start" in events


# ----------------------------------------------------------- pytest's temp folder ---

@pytest.fixture
def locked(monkeypatch, tmp_path):
    """pytest's temp folder exists, and this account can't open it."""
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)
    monkeypatch.setattr(machine.tempfile, "tempdir", str(tmp_path))
    real = os.scandir

    def scandir(path="."):
        if Path(path).name.startswith("pytest-of-"):
            raise PermissionError(13, "Access is denied", str(path))
        return real(path)
    monkeypatch.setattr(machine.os, "scandir", scandir)
    monkeypatch.setattr(local, "_told_about_pytest", False)
    return tmp_path


def test_a_locked_folder_gets_a_replacement(locked, monkeypatch):
    extra, note = machine.pytest_room()
    room = Path(extra["PYTEST_DEBUG_TEMPROOT"])
    assert room.is_dir() and room.parent == locked and "don't change code" in note
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", "mine")                              # the user's own choice stays
    assert machine.pytest_room() == ({}, "")


def test_nothing_changes_when_the_folder_is_fine(monkeypatch, tmp_path):
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)
    monkeypatch.setattr(machine.tempfile, "tempdir", str(tmp_path))
    assert machine.pytest_room() == ({}, "") and list(tmp_path.iterdir()) == []
    assert local._with_pytest_room(None) == (None, "")


def test_commands_get_it_and_the_agent_is_told_once(locked):
    show = f'"{sys.executable}" -c "import os; print(os.environ.get(\'PYTEST_DEBUG_TEMPROOT\'))"'
    with workspace.use(Workspace(root=locked)):
        plain = local.bash(show)
        first, second = local.bash(show + " pytest"), local.bash(show + " pytest")
    assert "swax-pytest-" in plain and "can't open" not in plain                     # not about tests: no note
    assert "can't open pytest's temp folder" in first and "can't open" not in second


def test_run_tests_works_and_says_why(locked, monkeypatch):
    (locked / "test_a.py").write_text("def test_a(tmp_path):\n    assert 'swax-pytest-' in str(tmp_path)\n")
    monkeypatch.setattr(test_runner, "detect_test_runner", lambda *a, **k: ("pytest", [sys.executable, "-m", "pytest"]))
    with workspace.use(Workspace(root=locked)):
        out = test_runner.run_tests("test_a.py")
    assert "PASS" in out and "can't open pytest's temp folder" in out
