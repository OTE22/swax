"""Text piped to `swax -p "question"`, through the real program."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

SAY = "import sys; from swarm.cli.oneshot import _read_piped_stdin as r; sys.stdout.write('ready\\n'); sys.stdout.flush(); print('got', repr(r(True)))"


def _start(**env):
    return subprocess.Popen([sys.executable, "-c", SAY], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, **env})


@pytest.mark.parametrize("pieces", [["late"], ["early", " and", " late"]])
def test_piped_text_that_takes_its_time_is_not_lost(pieces):
    import time
    p = _start()
    assert p.stdout.readline().strip() == "ready"
    for piece in pieces:
        time.sleep(0.6)
        p.stdin.write(piece)
        p.stdin.flush()
    p.stdin.close()
    assert p.stdout.read().strip() == f"got {''.join(pieces)!r}"
    p.wait(20)


def test_an_open_pipe_that_stays_empty_does_not_hang_and_is_said():
    p = _start(SWAX_STDIN_WAIT="1")
    assert p.stdout.readline().strip() == "ready"
    assert p.stdout.readline().strip() == "got ''"
    assert "nothing was piped in" in p.stderr.readline()
    p.kill()


def test_an_unknown_provider_is_said_as_such():
    from swarm import auth
    assert "no provider 'nosuch'" in auth.unknown_provider("nosuch:x") and not auth.unknown_provider("openai:gpt") and not auth.unknown_provider("a/b:free")


def test_the_version_is_the_one_of_the_project():
    import tomllib
    from swarm import updater
    with open(updater._package_root() / "pyproject.toml", "rb") as f:
        assert updater.package_version() == tomllib.load(f)["project"]["version"]


def test_json_names_the_model_that_answered(tmp_path, monkeypatch):
    """A free model that is down is replaced by another one. The result must not say that the first one answered."""
    import asyncio

    from swarm import harness
    from swarm.cli.oneshot import run_oneshot
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))

    async def turn(self, prompt):
        self._emit("done", {"usage": None, "model": answered or self.model_name})
        return "hello"
    monkeypatch.setattr(harness.Harness, "turn", turn)
    for answered in ("another/model:free", ""):
        got = asyncio.run(run_oneshot("hi", model="test", root=tmp_path))
        assert (got["model"], got.get("model_asked")) == (("another/model:free", "test:ok") if answered else ("test:ok", None))


def test_commands_say_what_they_do_not_know(monkeypatch):
    from swarm.cli import app
    said: list[str] = []
    monkeypatch.setattr(app.ui, "warn", said.append)
    monkeypatch.setattr(app.ui, "info", said.append)
    app.cmd_diff("--bogus")
    app.cmd_help("nothing-here")
    monkeypatch.setattr("swarm.adapters.ready", lambda p: False)
    app.cmd_provider("usage")
    assert "does not know --bogus" in said[0] and "no command /nothing-here" in said[1] and "No provider is connected" in said[2]
