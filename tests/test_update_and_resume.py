"""Tests for `/update` (`swax --update`) and full session resume (`swax -p -c/-r/--session`, `/resume 1`)."""

from __future__ import annotations

import asyncio
import subprocess

from pydantic_ai.models.function import FunctionModel

from swarm import sessions, updater, workspace
from swarm.cli import app as cli_app
from swarm.cli import oneshot
from swarm.harness import Harness


def _fake_proc(rc: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_updater_detects_install_method_and_builds_commands(tmp_path):
    # Git clone detection
    (tmp_path / ".git").mkdir()
    assert updater.detect_install_method(tmp_path) == "git"
    cmds_git = updater.build_update_commands("git", which_fn=lambda n: "/usr/bin/uv" if n == "uv" else None)
    assert cmds_git == [["git", "pull", "--ff-only", "origin", "main"], ["uv", "sync"]]

    # Non-git fallback to npm when only npm is available
    plain_dir = tmp_path / "no-git"
    plain_dir.mkdir()
    assert updater.detect_install_method(plain_dir, which_fn=lambda n: "/usr/bin/npm" if n == "npm" else None) == "npm"
    assert updater.build_update_commands("npm") == [["npm", "install", "-g", "@ote22/swax@latest"]]
    assert updater.build_update_commands("uv") == [["uv", "tool", "install", "--force", "--upgrade", "git+https://github.com/OTE22/swax.git"]]


def test_updater_check_and_run_update_with_mocked_git(tmp_path):
    (tmp_path / ".git").mkdir()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "rev-parse"] and "HEAD" in cmd:
            return _fake_proc(0, "abc1234\n")
        if cmd[:2] == ["git", "rev-parse"] and "origin/main" in cmd:
            return _fake_proc(0, "def5678\n")
        if cmd[:2] == ["git", "rev-list"]:
            return _fake_proc(0, "2\n")
        if cmd[:2] == ["git", "log"]:
            return _fake_proc(0, "def5678 feat: faster\n9999999 fix: typo\n")
        return _fake_proc(0, "Already up to date.\n")

    chk = updater.run_update(check_only=True, repo_root=tmp_path, run_fn=fake_run)
    assert chk["ok"] is True
    assert chk["behind"] == 2
    assert chk["up_to_date"] is False
    assert len(chk["commits"]) == 2

    upd = updater.run_update(method="git", repo_root=tmp_path, which_fn=lambda _: None, run_fn=fake_run)
    assert upd["ok"] is True
    assert upd["restart_required"] is True
    assert any(c[:3] == ["git", "pull", "--ff-only"] for c in calls)

    bad = updater.run_update(method="invalid-tool")
    assert bad["ok"] is False


def test_oneshot_resume_and_named_session_persists_history(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")

    seen_counts: list[int] = []

    async def stream_fn(messages, info):
        seen_counts.append(len(messages))
        if len(seen_counts) == 1:
            yield "Remembered **alpha**."
        else:
            yield f"Resumed with {len(messages)} messages."

    # Turn 1: create named session "auth-work"
    res1 = asyncio.run(oneshot.run_oneshot(
        "Remember the code word alpha",
        model=FunctionModel(stream_function=stream_fn),
        root=tmp_path,
        session_id="auth-work",
    ))
    assert res1["session_id"] == "auth-work"
    assert res1["answer"] == "Remembered alpha."

    # Turn 2: resume via `-c` ("latest") — model receives prior conversation history!
    res2 = asyncio.run(oneshot.run_oneshot(
        "What was the code word?",
        model=FunctionModel(stream_function=stream_fn),
        root=tmp_path,
        resume="latest",
    ))
    assert res2["resumed"] == "auth-work"
    assert res2["session_id"] == "auth-work"
    assert seen_counts[1] > seen_counts[0]


def test_session_numeric_index_lookup_and_last_exchange(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    store = sessions.SessionStore()

    async def _make(prompt_txt: str, answer_txt: str, sid: str):
        async def sfn(messages, info):
            yield answer_txt
        ws = workspace.Workspace(root=tmp_path, name="sess")
        h = Harness(FunctionModel(stream_function=sfn), workspace=ws)
        async with h:
            await h.turn(prompt_txt)
        return store.save(h, session_id=sid), h.history

    rec1, _ = asyncio.run(_make("first prompt", "first answer", "sess-a"))
    rec2, hist2 = asyncio.run(_make("second prompt", "second answer", "sess-b"))

    found_1 = store.find("1", root=tmp_path)
    found_2 = store.find("2", root=tmp_path)
    assert {found_1.session_id, found_2.session_id} == {rec1.session_id, rec2.session_id}

    u_txt, a_txt = sessions.last_exchange(hist2)
    assert "second prompt" in u_txt
    assert "second answer" in a_txt


def test_cli_flags_for_update_and_session():
    a1 = cli_app.parse_args(["--update", "--update-method", "npm"])
    assert a1.run_update is True and a1.update_method == "npm"

    a2 = cli_app.parse_args(["-p", "keep going", "-c"])
    assert a2.print_prompt == "keep going" and a2.continue_last is True

    a3 = cli_app.parse_args(["-p", "next step", "--session", "feat-auth"])
    assert a3.print_prompt == "next step" and a3.session_id == "feat-auth"
