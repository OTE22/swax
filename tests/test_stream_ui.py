"""An answer appears while the model writes it, and nothing of it is lost."""

import os
import subprocess

import pytest

from swarm import paths
from swarm.cli import gui


def test_above_an_input_line_only_whole_lines_are_printed(monkeypatch, capsys):
    """Regression: the input line was drawn over every piece without a line break, so most of an answer was never seen."""
    monkeypatch.setattr(gui, "INTERACTIVE", True)
    printed, bar = [], []
    for piece in ("One ", "two", " three.\nSec", "ond\n\n", "last"):
        gui.stream_delta(piece)
        printed.append(capsys.readouterr().out)
        gui.set_status("Thinking…")
        bar.append("".join(text for _, text in gui._toolbar(lambda: (0, 0, 0))).split("\n")[0].strip())
    assert printed == ["\n", "", "One two three.\n", "Second\n\n", ""]
    assert [b if "Thinking" not in b else "" for b in bar] == ["One", "One two", "Sec", "", "last"]
    assert gui.stream_end() and capsys.readouterr().out == "last\n"
    assert not gui.stream_end() and capsys.readouterr().out == ""
    gui.set_status(None)


def test_a_long_unfinished_line_takes_one_row(monkeypatch):
    from rich.cells import cell_len
    monkeypatch.setattr(gui.shutil, "get_terminal_size", lambda *a, **kw: os.terminal_size((60, 20)))
    for text in ("word " * 40, "漢字" * 80, "مرحبا " * 40):
        monkeypatch.setattr(gui, "_unfinished", text)
        assert 50 < cell_len(gui._writing()) <= 57 and gui._writing().endswith(text[-10:])


def test_without_an_input_line_every_piece_is_written_at_once(monkeypatch, capsys):
    monkeypatch.setattr(gui, "INTERACTIVE", False)
    for piece in ("a", "b\nc"):
        gui.stream_delta(piece)
    assert capsys.readouterr().out == "\nab\nc" and gui.stream_end()


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the user's folder private by itself")
def test_other_users_cannot_read_the_chats(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "new"))
    assert paths.ensure_home_dirs().stat().st_mode & 0o777 == 0o700
    (tmp_path / "shared").mkdir(mode=0o755)                     # a folder somebody made and shares on purpose stays as it is
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "shared"))
    assert paths.ensure_home_dirs().stat().st_mode & 0o777 == 0o755
    monkeypatch.setattr(paths, "default_home", lambda: (tmp_path / "shared").resolve())
    assert paths.ensure_home_dirs().stat().st_mode & 0o777 == 0o700


def test_doctor_knows_a_repository_without_commits(tmp_path):
    from swarm.cli import power_cmds
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(tmp_path)], check=True)
    found = next(c for c in power_cmds.run_doctor(runner=None, root=tmp_path) if c["check"] == "Git workspace")
    assert found["status"] == "ok" and "trunk" in found["detail"]
