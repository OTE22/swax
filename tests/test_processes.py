"""What swax starts, swax ends: also what a shell left behind with `&`, and when swax itself is ended."""

import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from swarm import workspace
from swarm.tools import local, processes
from swarm.workspace import Workspace

PY = f'"{Path(sys.executable).as_posix()}"'
ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(port: int) -> str:
    return f"{PY} -m http.server {port} --bind 127.0.0.1"


def up(port: int, want: bool = True, seconds: float = 15) -> bool:
    """Whether the port answers, after waiting for what is expected."""
    until = time.monotonic() + seconds
    while True:
        with socket.socket() as s:
            s.settimeout(1)
            now = s.connect_ex(("127.0.0.1", port)) == 0
        if now == want or time.monotonic() > until:
            return now
        time.sleep(0.05)


@pytest.fixture
def ws(tmp_path):
    here = Workspace(root=tmp_path)
    with workspace.use(here):
        yield here
    local.kill_all_background(here)


needs_bash = pytest.mark.skipif(os.name == "nt" and local._find_git_bash() is None, reason="no Git Bash here")


@needs_bash
def test_a_server_left_behind_with_an_ampersand_is_known_and_can_be_ended(ws):
    port = free_port()
    out = local.bash(f"{serve(port)} >/dev/null 2>&1 & sleep 1; echo started", timeout=30)
    assert "started" in out and "bash_background is the better way" in out and up(port)
    task = re.search(r"bg-\d+-left", out)[0]
    assert "running" in local.bash_list() and "running" in local.bash_status(task)
    assert local.bash_kill(task).startswith("Killed") and not up(port, False)
    assert "running" not in local.bash_list()


@needs_bash
def test_a_server_with_an_ampersand_at_the_end_keeps_nobody_waiting(ws):
    """cmd.exe reads `&` as "and then": it waited three minutes for a server that never ends."""
    port, began = free_port(), time.monotonic()
    assert "-left" in local.bash(f"{serve(port)} &", timeout=60) and time.monotonic() - began < 20 and up(port)


@needs_bash
def test_an_ampersand_that_left_nothing_running_is_not_mentioned(ws):
    assert "bg-" not in local.bash("echo a & wait; echo b", timeout=30) and not ws.bg_tasks
    assert "bg-" not in local.bash('echo "x?a=1&b=2" && echo done', timeout=30) and not ws.bg_tasks


@pytest.mark.parametrize("how", ["killed by name", "chat closed", "timed out"])
def test_the_server_ends_and_not_only_the_shell_that_started_it(ws, how):
    port = free_port()
    command = f"cd . && {serve(port)} && echo never"            # `&&`: the shell stays and has a child
    out = local.bash(command, timeout=2) if how == "timed out" else local.bash_background(command)
    assert up(port)
    if how == "chat closed":
        assert local.kill_all_background(ws) == 1
    else:
        assert local.bash_kill(re.search(r"bg-\d+[\w-]*", out)[0]).startswith("Killed")
    assert not up(port, False), "it says killed, and the server lives on"


@pytest.mark.parametrize("sign", ["KILL"] if os.name == "nt" else ["TERM", "HUP"])
def test_nothing_stays_behind_when_swax_itself_is_ended(tmp_path, sign):
    port = free_port()
    code = (f"import sys, time; sys.path.insert(0, {str(ROOT)!r})\nfrom swarm.tools import local, processes\nprocesses.end_with_swax()\n"
            f"local.bash_background({f'cd . && {serve(port)} && echo x'!r}); time.sleep(60)")
    swax = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path)
    try:
        assert up(port, seconds=30)
        swax.kill() if sign == "KILL" else swax.send_signal(getattr(signal, "SIG" + sign))
        swax.wait(20)
        assert not up(port, False)
    finally:
        swax.kill()


@pytest.mark.skipif(os.name == "nt", reason="on Windows Ctrl+C reaches the command by itself")
@pytest.mark.parametrize("late", [0, 2])
def test_ctrl_c_does_not_wait_for_the_command_to_end(tmp_path, late):
    """`late`: a busy computer, the command starts only after Ctrl+C was pressed."""
    code = (f"import asyncio, signal, sys, time; sys.path.insert(0, {str(ROOT)!r})\nfrom swarm.tools import local, processes\n"
            "signal.signal(signal.SIGINT, signal.default_int_handler)\n"      # as in a terminal: tests started with `&` inherit "ignore Ctrl+C"
            f"real = processes.start\ndef start(*a, **k):\n    time.sleep({late})\n    return real(*a, **k)\nprocesses.start = start\n"
            "async def work():\n    print('go', flush=True)\n    await asyncio.to_thread(local.bash, 'cd . && sleep 40 && echo x')\n"
            "asyncio.run(processes.with_ctrl_c(work()))")
    swax = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert swax.stdout.readline().strip() == b"go"
        time.sleep(1)
        began = time.monotonic()
        swax.send_signal(signal.SIGINT)
        swax.wait(20)
        assert time.monotonic() - began < 10
    finally:
        swax.kill()


def test_a_port_that_somebody_else_has_is_named_and_his_answer_is_not_taken_for_ours(ws):
    """An old server held the port: the model tried its own for five minutes and got the answers of the other one."""
    port, mine = free_port(), free_port()
    other = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert up(port)
        page = f"http://127.0.0.1:{port}/"
        assert local.who_answers(page, "HTTP 404") == "HTTP 404", "the user's own server is no surprise as long as we started none"
        assert "already in use" in local.bash_background(f"{serve(port)} --directory .") or os.name != "nt"
        local.kill_all_background(ws)
        started = local.bash_background(serve(mine))
        assert "already in use" not in started and up(mine)
        told = local.who_answers(page, "HTTP 404")
        assert told.startswith("HTTP 404\n[") and f"Port {port}" in told and "not your server" in told
        assert local.who_answers(f"http://localhost:{mine}/x", "HTTP 200") == "HTTP 200"
        assert local.who_answers("https://example.com/", "HTTP 200") == "HTTP 200"
        assert "not your server" in local.bash(f"echo http://127.0.0.1:{port}/api", timeout=20)
    finally:
        other.kill()
        other.wait()
    assert local.who_answers(page, "HTTP 404") == "HTTP 404", "he is gone"


def test_who_listens_is_seen():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        owner = processes.listening().get(port)
        if owner is None and sys.platform == "darwin":
            pytest.skip("lsof is not allowed to look here")
        assert owner and "PID" in processes.name_of(min(owner))
    assert port not in processes.listening()


@pytest.mark.parametrize("command, yes", [("npm start &", True), ("a & b", True), ("(server &)", True), ("a && b", False), ("a 2>&1", False), ("a &> f", False), ("a >& f", False), ("ls | cat", False)])
def test_what_counts_as_left_running(command, yes):
    assert local._spreads(command, ["/usr/bin/bash", "-c", command], False) == yes
    assert not local._spreads(command, ["powershell", "-NoProfile", "-NonInteractive"], False)
