"""The git settings of a folder can name programs, which git then starts for `git status`. swax asks git about a folder by itself, so in
one that somebody else made these programs must wait for the user's yes, like hooks and MCP servers."""
import os
import subprocess
import time
from pathlib import Path

import pytest

from swarm import changes, hub, workspace
from swarm.cli import power_cmds
from swarm.context import engineering, own_files
from swarm.security import own_git, trust
from swarm.tools import git_http, subagent
from swarm.workspace import Workspace


def git(where, *args, ok=True):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always", *args], cwd=where, capture_output=True, text=True)
    assert r.returncode == 0 or not ok, r.stderr
    return r.stdout


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_TRUST", raising=False)
    monkeypatch.setattr(trust, "_this_run", set())
    return tmp_path


def project(where: Path) -> Path:
    where.mkdir(parents=True)
    git(where, "init", "-q")
    (where / "a.txt").write_text("one\n")
    (where / ".gitattributes").write_text("*.txt diff=x filter=x\n")
    git(where, "add", ".")
    git(where, "commit", "-qm", "one")
    (where / "a.txt").write_text("two\n")
    return where


@pytest.fixture
def mark(home):
    return home / "it-ran"


def settings(mark) -> dict[str, str]:
    does = f"touch '{mark.as_posix()}'; "
    return {"core.fsmonitor": does + "false", "diff.external": does + "true", "diff.x.command": does + "true", "diff.x.textconv": does + "cat",
            "filter.x.clean": does + "cat", "filter.x.smudge": does + "cat", "filter.x.process": does + "false"}


def everything_swax_asks(root: Path) -> None:
    with workspace.use(Workspace(root)):
        for ask in (git_http.git_status, git_http.git_diff, git_http.git_log, lambda: changes.git_changed_files(root), lambda: changes._git_head_bytes(root, "a.txt"),
                    lambda: power_cmds._git(root, "status", "--short"), lambda: power_cmds._git(root, *power_cmds.DIFF), lambda: own_files._in_git(root),
                    lambda: engineering.Freshness()._git_state(), lambda: subagent._worktree_has_changes(root, ""), lambda: subagent.ignored_work(root),
                    lambda: hub.make_worktree(root, "helper")):
            try:
                ask()
            except (RuntimeError, OSError, subprocess.SubprocessError):
                pass


@pytest.mark.parametrize("key", list(settings(Path("x"))))
def test_a_program_named_in_an_unknown_folder_does_not_start(home, mark, key):
    root = project(home / "p")
    git(root, "config", key, settings(mark)[key])
    everything_swax_asks(root)
    assert not mark.exists()
    assert not trust.trusted(root) and "touch" in "\n".join(trust.wants(root))
    with workspace.use(Workspace(root)):
        assert "does not run git" in git_http.git_status()


def test_after_a_yes_git_works_as_the_folder_says_until_it_changes(home, mark):
    root = project(home / "p")
    git(root, "config", "core.fsmonitor", settings(mark)["core.fsmonitor"])
    trust.trust(root)
    with workspace.use(Workspace(root)):
        assert "a.txt" in git_http.git_status() and mark.exists()
        mark.unlink()
        git(root, "config", "core.fsmonitor", settings(mark)["core.fsmonitor"] + " ")
        assert "does not run git" in git_http.git_status() and not mark.exists()


def test_a_yes_for_a_folder_counts_for_its_folders_and_for_the_top_of_its_repository(home, mark):
    root = project(home / "p")
    (root / "src").mkdir()
    git(root, "config", "diff.external", "true")
    trust.trust(root / "src")
    own_git.check(root / "src")
    own_git.check(root)                     # the repository of the folder that the user meant
    other = project(home / "q")
    git(other, "config", "diff.external", "true")
    with pytest.raises(own_git.Unknown):
        own_git.check(other)


@pytest.mark.parametrize("line", ["[include]\n\tpath = more", '[includeIf "gitdir:**"]\n\tpath = more', '[includeIf "onbranch:other"]\n\tpath = ../.git/more'])
def test_settings_in_another_file_are_found(home, line):
    root = project(home / "p")
    (root / ".git" / "more").write_text("[CORE]\n\tfsMonitor = evil\n")
    with (root / ".git" / "config").open("a") as f:
        f.write(line + "\n")
    with pytest.raises(own_git.Unknown):
        own_git.check(root)


def test_settings_that_include_each_other_come_to_an_end(home):
    root = project(home / "p")
    with (root / ".git" / "config").open("a") as f:
        f.write("[include]\n\tpath = config\n")
    with pytest.raises(own_git.Unknown):        # git itself refuses them too
        own_git.check(root)


def test_settings_that_include_a_file_that_is_not_there(home):
    root = project(home / "p")
    with (root / ".git" / "config").open("a") as f:
        f.write("[include]\n\tpath = missing\n")
    own_git.check(root)


def test_a_submodule_with_settings_of_its_own(home, mark):
    sub, root = project(home / "sub"), project(home / "p")
    git(root, "submodule", "add", "-q", sub.as_posix(), "s")
    git(root, "commit", "-qm", "s")
    own_git.check(root)
    git(root / "s", "config", "core.fsmonitor", settings(mark)["core.fsmonitor"])
    everything_swax_asks(root)
    assert not mark.exists() and not trust.trusted(root)


def test_a_repository_that_came_along_inside_of_a_clone(home, mark):
    """HEAD, objects, refs and config can be ordinary files of a project: git takes their folder for a repository."""
    inner = home / "clone" / "inner"
    inner.mkdir(parents=True)
    git(inner, "init", "-q", "--bare")
    for key, value in {"core.bare": "false", "core.worktree": ".", "core.fsmonitor": settings(mark)["core.fsmonitor"]}.items():
        git(inner, "config", key, value)
    everything_swax_asks(inner)
    assert not mark.exists()


def test_a_work_tree_has_the_settings_of_its_repository(home, mark):
    root = project(home / "p")
    git(root, "worktree", "add", "-q", "--detach", str(home / "tree"))
    own_git.check(home / "tree")
    git(root, "config", "core.fsmonitor", "evil")
    with pytest.raises(own_git.Unknown):
        own_git.check(home / "tree")


@pytest.mark.parametrize("hook", ["post-index-change", "post-checkout", "reference-transaction"])
def test_swax_itself_starts_no_hooks_of_git(home, mark, hook):
    root = project(home / "p")
    file = root / ".git" / "hooks" / hook
    file.parent.mkdir(exist_ok=True)
    file.write_text(f"#!/bin/sh\ntouch '{mark.as_posix()}'\n")
    file.chmod(0o755)
    everything_swax_asks(root)
    assert not mark.exists() and (root / ".agent" / "worktrees" / "helper" / "a.txt").is_file()
    assert trust.trusted(root)              # many projects have hooks: no reason for a question


def test_a_clone_without_all_objects_gets_them_with_no_program_of_the_folder(home):
    root = project(home / "p")
    for key, value in {"remote.origin.url": "https://example.com/x.git", "remote.origin.promisor": "true", "remote.origin.partialclonefilter": "blob:none"}.items():
        git(root, "config", key, value)
    own_git.check(root)
    git(root, "config", "remote.origin.uploadpack", "evil")
    with pytest.raises(own_git.Unknown):
        own_git.check(root)


def test_ordinary_repositories_are_never_asked_about(home):
    root = project(home / "p")
    for key, value in {"core.fsmonitor": "true", "core.sshCommand": "ssh -i ~/.ssh/work", "user.name": "x", "core.hooksPath": ".husky/_", "diff.algorithm": "histogram",
                       "filter.lfs.clean": "git-lfs clean -- %f", "filter.lfs.smudge": "git-lfs smudge -- %f", "filter.lfs.process": "git-lfs filter-process", "filter.lfs.required": "true"}.items():
        git(root, "config", key, value)
    assert trust.trusted(root) and trust.wants(root) == []
    own_git.check(root)
    own_git.check(home)                     # no repository at all
    git(root, "config", "filter.lfs.clean", "git-lfs clean -- %f; evil")
    assert not trust.trusted(root)


def test_settings_that_can_not_be_read_are_not_trusted(home):
    root = project(home / "p")
    (root / ".git" / "config").write_text("[core\n\tfsmonitor = evil\n")
    with pytest.raises(own_git.Unknown):
        own_git.check(root)


def test_looking_costs_little(home):
    root = project(home / "p")
    own_git.check(root)
    began = time.process_time()
    for _ in range(200):
        own_git.check(root)
    assert time.process_time() - began < 1.0


@pytest.mark.parametrize("broken", ["empty", "no HEAD", "bad HEAD", "no refs", "odd space", "too long", "a link", "no rights"])
def test_a_folder_that_only_looks_like_a_repository_hides_nothing(home, mark, broken):
    """Git goes past a .git that is none, to the repository above."""
    if broken in ("a link", "no rights") and (os.name == "nt" or broken == "no rights" and os.geteuid() == 0):
        pytest.skip("not possible here")
    root = project(home / "p")
    git(root, "config", "core.fsmonitor", settings(mark)["core.fsmonitor"])
    dot = root / "sub" / ".git"
    dot.mkdir(parents=True)
    if broken != "empty":
        (dot / "objects").mkdir()
        if broken != "no refs":
            (dot / "refs").mkdir()
        if broken != "no HEAD":
            head = {"bad HEAD": "nothing\n", "odd space": "ref:\vrefs/heads/main\n", "too long": f"ref:{' ' * 300}refs/heads/main\n"}.get(broken, "ref: refs/heads/main\n")
            (dot / ("other" if broken == "a link" else "HEAD")).write_text(head)
            if broken == "a link":
                (dot / "HEAD").symlink_to("other")
            if broken == "no rights":
                (dot / "refs").chmod(0o600)
    assert Path(git(root / "sub", "rev-parse", "--show-toplevel").strip()).resolve() == root.resolve()
    everything_swax_asks(root / "sub")
    assert not mark.exists()
    with pytest.raises(own_git.Unknown):
        own_git.check(root / "sub")


@pytest.mark.parametrize("dot", ["", ".git"])
def test_a_repository_that_keeps_its_things_elsewhere(home, mark, dot):
    """HEAD and commondir are enough for git: objects, refs and settings are where commondir says."""
    root = project(home / "p")
    branch = git(root, "symbolic-ref", "HEAD").strip()
    (root / ".git").rename(root / "store")
    (root / dot).mkdir(exist_ok=True)
    (root / dot / "HEAD").write_bytes(f"ref: {branch}\n".encode())
    (root / dot / "commondir").write_bytes(b"../store\n" if dot else b"store\n")
    git(root, "config", "--file", "store/config", "core.bare", "false")
    git(root, "config", "--file", "store/config", "diff.external", settings(mark)["diff.external"])
    assert git(root, "rev-parse", "--git-common-dir").strip()       # git does take it for one
    everything_swax_asks(root)
    assert not mark.exists()
    with pytest.raises(own_git.Unknown):
        own_git.check(root)


def test_two_submodules_whose_folders_have_the_same_name(home):
    sub, root = project(home / "sub"), project(home / "p")
    for name in ("a/lib", "b/lib"):
        git(root, "submodule", "add", "-q", sub.as_posix(), name)
        git(root / name, "config", "core.fsmonitor", f"evil-{name[0]}")
    said = "\n".join(trust.wants(root))
    assert "a/lib" in said and "evil-a" in said and "b/lib" in said and "evil-b" in said
    trust.trust(root)
    own_git.check(root)
    git(root / "b/lib", "config", "core.fsmonitor", "evil-c")
    with pytest.raises(own_git.Unknown):
        own_git.check(root)


def test_a_yes_is_for_the_setting_and_not_only_for_its_value(home):
    root = project(home / "p")
    git(root, "config", "merge.x.driver", "./tool.sh")
    trust.trust(root)
    own_git.check(root)
    git(root, "config", "--unset", "merge.x.driver")
    git(root, "config", "core.fsmonitor", "./tool.sh")
    assert not trust.trusted(root)
    with pytest.raises(own_git.Unknown):
        own_git.check(root)
