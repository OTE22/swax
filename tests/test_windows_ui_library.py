"""The description of Windows' accessibility system is a file that comtypes writes on first use, straight to its place.
Two swax programs that began at the same moment read each other's half-written file, and computer use did not start."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

KID = r'''
import sys
import comtypes, comtypes.client, comtypes.gen as g
from swarm.tools import windows_ui
g.__path__[:] = [sys.argv[1]]
comtypes.client.gen_dir = sys.argv[1]
print("ready", flush=True)
sys.stdin.readline()
try:
    api = windows_ui.automation()
    comtypes.client.CreateObject(api.CUIAutomation8, interface=api.IUIAutomation2)
    print("ok", api.UIA_IsScrollPatternAvailablePropertyId)
except BaseException as e:
    print(type(e).__name__, str(e)[:200])
'''


def _start(folder: Path, many: int = 1) -> list[str]:
    kids = [subprocess.Popen([sys.executable, "-c", KID, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             cwd=Path(__file__).parent.parent) for _ in range(many)]
    try:
        for k in kids:
            assert k.stdout.readline().strip() == "ready"
        for k in kids:
            k.stdin.write("\n")
            k.stdin.flush()
        return [k.communicate(timeout=60)[0].strip() for k in kids]
    finally:
        for k in kids:
            k.kill()


def test_many_programs_that_start_together_for_the_first_time(tmp_path):
    assert _start(tmp_path, 6) == ["ok 30034"] * 6


@pytest.mark.parametrize("left", [0, 0.3, 0.9, 0.999])
@pytest.mark.parametrize("which", ["UIAutomationClient.py", "_944DE083*.py", "_00020430*.py", "stdole.py"])
def test_a_file_that_was_left_half_written_is_written_again(tmp_path, which, left):
    """As after a PC that was switched off, or another program that is still writing. Cut at the end of a line, so that it may even load."""
    assert _start(tmp_path) == ["ok 30034"]
    [file] = tmp_path.glob(which)
    lines = file.read_text("utf-8").splitlines(keepends=True)
    file.write_text("".join(lines[:int(len(lines) * left)]), "utf-8")
    assert _start(tmp_path) == ["ok 30034"]
    assert _start(tmp_path) == ["ok 30034"]


def test_files_that_are_not_ours_stay(tmp_path):
    (tmp_path / "UIAutomationClient.py").write_text("x = 'cut", "utf-8")
    (tmp_path / "_MINE.py").write_text("mine = 1", "utf-8")
    assert _start(tmp_path) == ["ok 30034"]
    assert (tmp_path / "_MINE.py").read_text("utf-8") == "mine = 1"


def test_a_place_that_cannot_be_written(tmp_path):
    """The file is then made in memory only."""
    assert _start(tmp_path / "not" / "there") == ["ok 30034"]
