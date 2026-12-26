import pytest


@pytest.mark.parametrize("typed, sent", [
    (r"cd E:\shop\app && ls | head", "cd E:/shop/app && ls | head"),
    (r"cat C:\Users\me\a.txt", "cat C:/Users/me/a.txt"),
    (r'cd "E:\my shop" && ls', r'cd "E:\my shop" && ls'),
    (r"grep '\d+:\w' a.txt", r"grep '\d+:\w' a.txt"),
    (r"echo a\ b http://x/y", r"echo a\ b http://x/y"),
    ("cat <<'E'\nC:\\a\\b\nE", "cat <<'E'\nC:\\a\\b\nE"),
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
