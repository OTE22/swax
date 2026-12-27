import pytest


@pytest.mark.parametrize("typed, sent", [
    (r"cd E:\shop\app && ls | head", "cd E:/shop/app && ls | head"),
    (r"cat C:\Users\me\a.txt", "cat C:/Users/me/a.txt"),
    (r'cd "E:\my shop" && ls', r'cd "E:\my shop" && ls'),
    (r"grep '\d+:\w' a.txt", r"grep '\d+:\w' a.txt"),
    (r"echo a\ b http://x/y", r"echo a\ b http://x/y"),
    ("cat <<'E'\nC:\\a\\b\nE", "cat <<'E'\nC:\\a\\b\nE"),
    ("mkdir a 2>nul; ls", "mkdir a 2>/dev/null; ls"),               # bash would make a file named nul
    ("ls > NUL 2>&1", "ls > /dev/null 2>&1"),
    ("ls > nul.txt; echo '>nul' >nulls", "ls > nul.txt; echo '>nul' >nulls"),
])
def test_windows_paths_reach_git_bash_with_slashes(typed, sent):
    from swarm.tools.local import _bash_paths
    assert _bash_paths(typed) == sent


def test_saved_times_are_shown_as_the_clock_here_shows_them():
    from datetime import datetime, timezone

    from swarm.sessions import local_time
    here = datetime(2026, 12, 26, 14, 32, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    assert local_time("2026-12-26T14:32:55Z") == here
    assert local_time("") == "" and local_time("long ago") == "long ago"


def test_a_bash_command_never_leaves_a_file_named_nul(tmp_path):
    from swarm import workspace
    from swarm.tools.local import bash
    with workspace.use(workspace.Workspace(root=tmp_path)):
        assert "hello" in bash("ls nothing-here 2>nul; echo hello", shell="bash")
    import os
    assert os.listdir(tmp_path) == []
