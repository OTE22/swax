"""What is special on a Mac. The last test uses the real Seatbelt, so it only runs there (GitHub's Mac jobs)."""

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from swarm.security.sandbox import Sandbox, _seatbelt_profile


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
