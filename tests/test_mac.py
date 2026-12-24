"""What is special on a Mac. The last test uses the real Seatbelt, so it only runs there (GitHub's Mac jobs)."""

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from swarm.cli import popup
from swarm.hub import Hub
from swarm.security.sandbox import Sandbox, _seatbelt_profile


def test_no_popup_window_on_a_mac(monkeypatch):
    """macOS ends the program when a window opens outside the main thread, so the question goes to the chat."""
    import builtins
    real = builtins.__import__

    def no_tkinter(name, *args, **kw):
        if name == "tkinter":
            pytest.fail("a window was about to open")
        return real(name, *args, **kw)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(builtins, "__import__", no_tkinter)

    async def scenario():
        prompter = popup.DesktopPermissionPrompter(Hub(), allow_gui=True)

        async def in_chat(req):
            return "asked in the chat"
        prompter.fallback.ask_permission = in_chat
        return prompter.uses_popup, await prompter.ask_permission(None)
    assert asyncio.run(scenario()) == (False, "asked in the chat")


def test_the_mac_sandbox_may_write_to_the_temp_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "var-folders"))
    writable = _seatbelt_profile(tmp_path / "project", False).split("(allow file-write*")[1].splitlines()[0]
    assert "var-folders" in writable and "project" in writable


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
def test_the_real_mac_sandbox():
    outside = Path.home() / "swax-sandbox-check.txt"
    # not under the temp folder, which is writable anyway
    with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
        sandbox = Sandbox(mode="seatbelt", workspace_root=folder)
        assert sandbox.active_backend == "sandbox-exec"

        def run(command):
            p = sandbox.prepare(command, Path(folder))
            return subprocess.run(p.args, shell=p.shell, cwd=p.cwd, env=p.env, capture_output=True, text=True, timeout=60)
        try:
            ok = run('echo hi > inside.txt && cat inside.txt && f=$(mktemp) && echo temp > "$f" && cat "$f" && rm "$f"')
            assert ok.returncode == 0 and ok.stdout.split() == ["hi", "temp"], ok.stderr
            git = run("git init -q . && git status --short")
            assert git.returncode == 0 and "inside.txt" in git.stdout, git.stderr
            assert run(f'echo no > "{outside}"').returncode != 0 and not outside.exists()
            assert run("curl -sS -m 10 https://example.com").returncode != 0         # the network is blocked
        finally:
            outside.unlink(missing_ok=True)
