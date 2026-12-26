"""run_tests keeps to the sandbox the user chose, and really stops."""

from __future__ import annotations

import os
import shlex
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm import workspace
from swarm.security.sandbox import Sandbox, detect_backends
from swarm.tools import local, test_runner
from swarm.workspace import Workspace


def sandbox(mode, up=True, plat="linux", **kw):
    probe = detect_backends(platform_name=plat, which_fn=lambda n: f"/usr/bin/{n}" if n in ("docker", "bwrap") else None,
                            run_fn=lambda cmd, **k: SimpleNamespace(returncode=0 if up else 1, stdout="29.0\n" if up else ""))
    return Sandbox(mode=mode, platform_name=plat, _probe=probe, **kw)


@pytest.fixture
def started(monkeypatch):
    """Catch what would be started; answer like pytest."""
    seen = SimpleNamespace(args=[], out="1 passed", code=0)

    class Proc:
        pid, stdin, returncode = 1, None, 0

        def __init__(self, args, **kw):
            seen.args.append(args)
            seen.env = kw.get("env")
            self.returncode = seen.code

        def communicate(self, timeout=None):
            return seen.out, ""
    monkeypatch.setattr(test_runner.subprocess, "Popen", Proc)
    monkeypatch.setattr(local, "_make_win_job", lambda proc: None)
    return seen


def run(root, box, **kw):
    with workspace.use(Workspace(root=root, sandbox=box)):
        return test_runner.run_tests(**kw)


@pytest.fixture
def project(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text("")
    for name in ("Scripts/pytest.exe", "bin/pytest"):           # this PC's own environment
        (tmp_path / ".venv" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / ".venv" / name).write_text("")
    return tmp_path


@pytest.mark.parametrize("box", [sandbox("docker"), sandbox("auto", image_chosen=True, plat="win32")])
def test_a_container_sandbox_holds_for_tests(project, started, box):
    assert "PASS" in run(project, box, target="tests/a b.py", keyword="x; rm -rf /")
    [args] = started.args
    assert args[:2] == ["docker", "run"] and "none" in args[args.index("--network") + 1]
    inside = shlex.split(args[-1])
    assert inside[0] == "env" and inside[3:6] == ["python", "-m", "pytest"]            # not .venv, not uv
    assert inside[-3:] == ["-k", "x; rm -rf /", "tests/a b.py"]                        # one argument each: nothing to run


def test_bubblewrap_chosen_by_name_holds_and_auto_stays_as_it_was(project, started):
    run(project, sandbox("bubblewrap"))
    assert started.args[0][0].endswith("bwrap") and ".venv" in started.args[0][-1]
    for mode in ("auto", "os", "workspace", "off"):
        started.args.clear()
        run(project, sandbox(mode))
        assert ".venv" in started.args[0][0]


def test_tests_never_run_on_the_pc_instead(project, started, monkeypatch):
    monkeypatch.setattr(Sandbox, "refresh", lambda self, **k: self._probe)
    assert "was not run" in run(project, sandbox("docker", up=False))
    assert started.args == []


def test_an_image_without_pytest_is_explained(project, started):
    started.out, started.code = "/usr/local/bin/python: No module named pytest", 1
    out = run(project, sandbox("docker"))
    assert out.startswith("Error: the tests did not run") and "python:3.12-slim" in out and "/sandbox os" in out
    assert "FAIL" not in run(project, sandbox("docker"))


def sleeper(root, monkeypatch):
    """A runner that starts the real tests as a child, like `uv run pytest`; the child writes a file if it survives."""
    import sys
    child = "import time; open('up','w').close(); time.sleep(8); open('survived','w').close()"
    code = f"import subprocess,sys; subprocess.run([sys.executable,'-c',{child!r}])"
    monkeypatch.setattr(test_runner, "detect_test_runner", lambda *a, **k: ("npm", [sys.executable, "-c", code]))
    return Workspace(root=root)


def test_stop_ends_the_tests(tmp_path, monkeypatch):
    ws, out = sleeper(tmp_path, monkeypatch), []

    def work():
        with workspace.use(ws):
            out.append(test_runner.run_tests(timeout=60))
    thread = threading.Thread(target=work)
    began = time.time()
    thread.start()
    while not (tmp_path / "up").exists() and time.time() - began < 15:
        time.sleep(0.05)
    stopped = time.time()
    assert local.kill_running(ws)
    thread.join(15)
    assert out and "STOPPED" in out[0]
    if os.name == "nt":
        assert time.time() - stopped < 6                        # did not wait for the child to finish by itself


@pytest.mark.skipif(os.name != "nt", reason="the whole tree is ended by a Windows job")
def test_a_timeout_ends_the_whole_tree(tmp_path, monkeypatch):
    ws = sleeper(tmp_path, monkeypatch)
    began = time.time()
    with workspace.use(ws):
        assert "TIMEOUT" in test_runner.run_tests(timeout=5)
    assert (tmp_path / "up").exists()
    time.sleep(max(0, 10.5 - (time.time() - began)))
    assert not (tmp_path / "survived").exists()


def test_a_system_that_has_only_python3(tmp_path):
    for there, used in (({"python3"}, "python3"), ({"python", "python3"}, "python"), (set(), "python")):
        assert test_runner.detect_test_runner(tmp_path, which_fn=lambda n: n if n in there else None)[1] == [used, "-m", "pytest"]


def test_tests_find_the_projects_own_package(tmp_path, monkeypatch):
    """`pytest` alone does not look in the project's folder, `python -m pytest` does."""
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "__init__.py").write_text("PRICE = 4\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_shop.py").write_text("from shop import PRICE\nimport extra\n\n\ndef test_price():\n    assert PRICE == extra.PRICE\n")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "extra.py").write_text("PRICE = 4\n")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "lib"))              # what the user has set stays
    program = Path(sys.executable).with_name("pytest.exe" if os.name == "nt" else "pytest")
    monkeypatch.setattr(test_runner, "detect_test_runner", lambda root, **k: ("pytest", [str(program)]))
    with workspace.use(workspace.Workspace(root=tmp_path)):
        assert "1 passed" in test_runner.run_tests()
