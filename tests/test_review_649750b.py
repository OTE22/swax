"""What the review of 649750b found: work that git ignores, commands of preloaded skills, hooks with a mistake in them."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from swarm import paths, workspace
from swarm.context import agents_def, skills
from swarm.harness import Harness
from swarm.hooks import DEFAULT_HOOK_TIMEOUT, HookManager
from swarm.hub import Hub, kept_for, make_worktree_info, merge_worktree
from swarm.security import trust
from swarm.security.guardrails import GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.tools.subagent import _cleanup_worktree, _git_head, _worktree_has_changes, ignored_work
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace
from tests.test_review_2b2ebc6 import _git, _py, _scripted_model


@pytest.fixture(autouse=True)
def _own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "_home").mkdir()
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "_home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    trust._this_run.clear()
    skills.reset_cache()
    yield
    trust._this_run.clear()
    skills.reset_cache()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text(".env\ndata/\n__pycache__/\nnode_modules/\n.agent/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    return repo


def _own_skill(name: str, body: str) -> None:
    folder = paths.own_skills_dir() / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: note\n---\n{body}\n", encoding="utf-8")
    skills.reset_cache()


# ------------------------------------------------------------------ files that git ignores


def test_ignored_files_that_nobody_can_make_again_are_work(tmp_path: Path):
    repo = _repo(tmp_path)
    wt, _, _ = make_worktree_info(repo, "one")
    head = _git_head(wt)
    assert _worktree_has_changes(wt, head) is False

    for rel in ("__pycache__/a.cpython-314.pyc", "src/node_modules/x/index.js", ".agent/scratch/out.txt", "data/__pycache__/b.pyc"):
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text("x", encoding="utf-8")
    assert ignored_work(wt) == []                        # caches and swax's own notes keep no folder alive
    assert _worktree_has_changes(wt, head) is False

    (wt / "data" / "my.db").write_text("rows", encoding="utf-8")
    assert ignored_work(wt) == ["data/"]
    assert _worktree_has_changes(wt, head) is True
    (wt / ".env").write_text("A=1", encoding="utf-8")
    assert set(ignored_work(wt)) == {".env", "data/"}


def test_untracked_files_count_also_when_git_is_told_not_to_show_them(tmp_path: Path):
    repo = _repo(tmp_path)
    _git(repo, "config", "status.showUntrackedFiles", "no")
    wt, _, _ = make_worktree_info(repo, "one")
    head = _git_head(wt)
    (wt / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert _worktree_has_changes(wt, head) is True
    assert merge_worktree(repo, "one")["merged"] is True
    assert (repo / "new.py").exists()


def test_a_clean_worktree_is_still_removed(tmp_path: Path):
    repo = _repo(tmp_path)
    wt, _, created = make_worktree_info(repo, "one")
    _cleanup_worktree(repo, wt, "swax/one", delete_branch=created)
    assert not wt.exists() and "swax/one" not in _git(repo, "branch")


@pytest.mark.parametrize("with_commit", [True, False])
def test_merge_keeps_the_folder_when_it_holds_ignored_files(tmp_path: Path, with_commit: bool):
    repo = _repo(tmp_path)
    wt, _, _ = make_worktree_info(repo, "api")
    (wt / "data").mkdir()
    (wt / "data" / "my.db").write_text("rows", encoding="utf-8")
    if with_commit:
        (wt / "api.py").write_text("x = 1\n", encoding="utf-8")
    res = merge_worktree(repo, "api")
    assert res["merged"] is with_commit and res["cleaned"] is False
    assert (wt / "data" / "my.db").read_text(encoding="utf-8") == "rows"
    assert (repo / "api.py").exists() is with_commit
    assert "data/" in kept_for(res)


def test_swax_w_keeps_ignored_files_from_start_to_end(tmp_path: Path):
    """The program itself: a worktree of this session, a file that git ignores, /exit."""
    repo = _repo(tmp_path)
    hook = tmp_path / "make.py"                          # stands for the agent: writes into the worktree
    hook.write_text("import pathlib\npathlib.Path('data').mkdir(exist_ok=True)\npathlib.Path('data/my.db').write_text('rows')\n",
                    encoding="utf-8")
    (tmp_path / "_home" / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [
        {"command": f'"{_py()}" "{hook.as_posix()}"'}]}}), encoding="utf-8")
    env = {**os.environ, "OPENAI_API_KEY": "sk-test-not-real", "PYTHONPATH": str(Path(__file__).parents[1]), "PYTHONIOENCODING": "utf-8"}
    p = subprocess.run([sys.executable, "-m", "swarm.cli.app", "-w", "feature", "--model", "openai:gpt-4o-mini"], cwd=repo, env=env,
                       input="/exit\n", capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    kept = repo / ".agent" / "worktrees" / "feature" / "data" / "my.db"
    assert kept.is_file(), p.stdout[-1500:] + p.stderr[-1500:]
    assert "Git ignores some files" in " ".join(p.stdout.split())


# ------------------------------------------------------------------ commands of preloaded skills


def _checker() -> None:
    _own_skill("statex", "State: !`echo ran> ran.txt`")
    folder = paths.swax_home() / "agents"
    folder.mkdir(exist_ok=True)
    (folder / "checker.md").write_text("---\nname: checker\ndescription: only checks\nskills: statex\n---\nCheck.\n", encoding="utf-8")


@pytest.mark.parametrize("mode,deny,runs", [("plan", [], False), ("yolo", ["bash"], False), ("yolo", [], True)])
def test_a_helper_with_a_preloaded_skill_obeys_the_permissions(tmp_path: Path, mode: str, deny: list[str], runs: bool):
    proj = tmp_path / "proj"
    proj.mkdir()
    _checker()
    model = _scripted_model([
        ModelResponse(parts=[ToolCallPart("task", {"description": "look", "agent": "checker"}, tool_call_id="c1")]),
        ModelResponse(parts=[TextPart("helper answer")]),
        ModelResponse(parts=[TextPart("done")]),
    ])

    async def go():
        hub = Hub()
        await hub.spawn("main", model, root=proj, toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                        permissions=PermissionPolicy(mode=mode, root=proj, deny_rules=deny),
                        guardrails=GuardrailEngine(root=proj))
        await asyncio.wait_for(asyncio.wrap_future(hub.send("main", "prompt", "go")), 40)
        await hub.close("main")

    asyncio.run(go())
    assert (proj / "ran.txt").exists() is runs


def test_an_agent_session_with_a_preloaded_skill_obeys_the_permissions(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    _checker()

    async def go():
        hub = Hub()
        await hub.spawn("helper", _scripted_model([ModelResponse(parts=[TextPart("ok")])]), root=proj, agent="checker",
                        toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False), permissions=PermissionPolicy(mode="plan", root=proj))
        await hub.close("helper")

    asyncio.run(go())
    assert not (proj / "ran.txt").exists()


def test_a_preloaded_skill_obeys_guardrails_and_hooks(tmp_path: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    _checker()
    no = tmp_path / "no.py"
    no.write_text("import sys\nprint('not here', file=sys.stderr)\nsys.exit(2)\n", encoding="utf-8")
    (paths.swax_home() / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": f'"{_py()}" "{no.as_posix()}"'}]}]}}), encoding="utf-8")
    spec = agents_def.get_agent("checker", proj)
    text = asyncio.run(agents_def.load_preloaded_skills(
        spec, proj, permissions=PermissionPolicy(mode="yolo", root=proj), hooks=HookManager(proj)))
    assert "blocked by PreToolUse hook" in text and not (proj / "ran.txt").exists()


# ------------------------------------------------------------------ hooks


@pytest.mark.parametrize("wrong", ['"30s"', "null", "0", "-5", "true", "1e999"])
def test_a_safety_hook_with_a_wrong_timeout_still_blocks(tmp_path: Path, wrong: str):
    guard = tmp_path / "guard.py"
    guard.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
    command = json.dumps(f'"{_py()}" "{guard.as_posix()}"')
    (paths.swax_home() / "hooks.json").write_text(
        '{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":%s,"timeout":%s}]}]}}' % (command, wrong),
        encoding="utf-8")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        hm = HookManager(tmp_path)
    assert any("invalid timeout" in str(w.message) for w in caught)
    assert hm.hooks["PreToolUse"][0].timeout == DEFAULT_HOOK_TIMEOUT
    res = asyncio.run(hm.trigger("PreToolUse", {"tool": "bash", "args": {"command": "rm -rf /x"}}))
    assert [r.blocked for r in res] == [True]


def test_claude_hooks_see_the_text_of_an_edit_and_can_change_it(tmp_path: Path):
    """Through a real session: a hook written for Claude Code reads new_string and edits[].new_string, and answers with them."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    hook = tmp_path / "hook.py"
    hook.write_text(
        "import json, sys\n"
        "d = json.load(sys.stdin); i = d['tool_input']\n"
        "texts = [i['new_string']] if d['tool_name'] == 'Edit' else [e['new_string'] for e in i['edits']]\n"
        "if any('SECRET' in t for t in texts): sys.exit(2)\n"
        "if d['tool_name'] == 'Edit': i['new_string'] = i['new_string'].upper()\n"
        "print(json.dumps({'hookSpecificOutput': {'updatedInput': i}}))\n", encoding="utf-8")
    (paths.swax_home() / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Edit|MultiEdit", "hooks": [{"type": "command", "command": f'"{_py()}" "{hook.as_posix()}"'}]}]}}), encoding="utf-8")
    model = _scripted_model([
        ModelResponse(parts=[ToolCallPart("read_file", {"file_path": "a.txt"}, tool_call_id="c0")]),
        ModelResponse(parts=[ToolCallPart("str_replace", {"path": "a.txt", "old": "one", "new": "first"}, tool_call_id="c1")]),
        ModelResponse(parts=[ToolCallPart("str_replace", {"path": "a.txt", "old": "two", "new": "SECRET"}, tool_call_id="c2")]),
        ModelResponse(parts=[ToolCallPart("multi_edit", {"path": "a.txt", "edits": [{"old": "two", "new": "SECRET"}]}, tool_call_id="c3")]),
        ModelResponse(parts=[ToolCallPart("multi_edit", {"path": "a.txt", "edits": [{"old": "three", "new": "third"}]}, tool_call_id="c4")]),
        ModelResponse(parts=[TextPart("done")]),
    ])

    async def go():
        h = Harness(model, workspace=Workspace(root=proj, name="main"), toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                    permissions=PermissionPolicy(mode="yolo", root=proj))
        async with h:
            await h.turn("edit")

    asyncio.run(go())
    assert (proj / "a.txt").read_text(encoding="utf-8") == "FIRST\ntwo\nthird\n"


# ------------------------------------------------------------------ what a command of a skill printed


@pytest.mark.parametrize("use_async", [True, False])
def test_the_output_of_a_skill_command_stays_as_it_is(tmp_path: Path, use_async: bool):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "p.py").write_text("print('price is $5, all: $ARGUMENTS')\n", encoding="utf-8")
    _own_skill("pricex", f'For $1 ($ARGUMENTS): !`"{_py()}" p.py` and $2.\n```\nfenced $2\n```\nLast $1')
    with workspace.use(Workspace(root=proj)):
        text = (asyncio.run(skills.read_skill_async("pricex", arguments="red car")) if use_async
                else skills.read_skill("pricex", arguments="red car"))
    assert "For red (red car): price is $5, all: $ARGUMENTS and car." in text
    assert "fenced car" in text and "Last red" in text


# ------------------------------------------------------------------ the list for the editor


def test_the_editor_can_tell_commands_from_skills_and_from_those_of_the_project(tmp_path: Path):
    from swarm.cli.acp_commands import listed
    from swarm.cli.app import COMMANDS

    proj = tmp_path / "proj"
    (proj / ".agent" / "commands").mkdir(parents=True)
    (proj / ".agent" / "commands" / "ship.md").write_text("---\ndescription: ship it\n---\nShip $ARGUMENTS\n", encoding="utf-8")
    trust.trust(proj, once=False)
    _own_skill("statex", "State")
    kinds = {r["name"]: r["kind"] for r in listed(str(proj))}
    assert {n for n, k in kinds.items() if k == "command"} == set(COMMANDS)
    assert kinds["/statex"] == "skill" and kinds["/ship"] == "project"
