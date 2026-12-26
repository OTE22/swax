"""Small faults that have no better place."""

from swarm.cli import headless
from swarm.context import skills


def test_headless_says_that_the_folder_is_wrong(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert headless.main("super-vl", str(tmp_path / "nowhere")) == 2
    err = capsys.readouterr().err
    assert "not a folder" in err and "nowhere" in err and "key" not in err.lower()


def test_skills_are_found_in_every_language():
    assert skills._words("كتابة تقارير شهرية") == {"كتابة", "تقارير", "شهرية"}
    assert skills._words("Prüfung der snake_case browsers") >= {"prüfung", "snake", "case", "browser"}
    assert "in English too" in skills.search_skills("زعفران قمري") and "English" not in skills.search_skills("zzqqxx")


def test_a_review_knows_new_and_staged_files_too(tmp_path):
    import subprocess

    from swarm.cli.power_cmds import build_review_prompt

    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)

    git("init", "-q")
    assert build_review_prompt(tmp_path)[0] is None
    (tmp_path / "new one.py").write_text("password_of_a_test = 'abc123xyz'\n")
    first, problem = build_review_prompt(tmp_path)          # before the first commit
    assert not problem and "- new one.py" in first and "abc123xyz" not in first
    (tmp_path / ".gitignore").write_text("*.log\n")
    git("add", "."), git("commit", "-qm", "first")
    assert build_review_prompt(tmp_path)[0] is None         # nothing to look at
    (tmp_path / "new one.py").write_text("x = 1\n")
    git("add", ".")
    (tmp_path / ".gitignore").write_text("*.log\n*.tmp\n")
    (tmp_path / "a.log").write_text("no")
    (tmp_path / "größe.py").write_text("y = 2\n")
    both = build_review_prompt(tmp_path)[0]
    assert "+x = 1" in both and "+*.tmp" in both and "- größe.py" in both and "a.log" not in both
    staged = build_review_prompt(tmp_path, staged=True)[0]
    assert "+x = 1" in staged and "größe" not in staged
