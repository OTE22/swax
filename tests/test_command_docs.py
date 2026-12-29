"""docs/commands.md is written by scripts/make_command_docs.py. This says when it was not run again."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not (ROOT / "vscode" / "media" / "lib.js").is_file(), reason="only in the repository")
def test_the_page_with_every_command_is_up_to_date():
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "make_command_docs.py"), "--check"],
                          capture_output=True, text=True, encoding="utf-8", timeout=60, stdin=subprocess.DEVNULL, cwd=ROOT)
    assert done.returncode == 0, f"run: python scripts/make_command_docs.py\n{done.stdout}{done.stderr}"
    page = (ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
    for name in ("/help", "/plan", "/swarm", "/channels", "/find", "/voice"):
        assert f"`{name}`" in page
