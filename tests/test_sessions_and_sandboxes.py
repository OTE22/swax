"""Deep tests for gVisor/microVM/Bubblewrap/Seatbelt sandboxes, global PC home (~/.swax/.agent/.skills),
and persistent cross-folder sessions."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from swarm import paths
from swarm.cli.app import parse_args
from swarm.cli.runner import Runner
from swarm.context import skills
from swarm.context.todos import Todo
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.security.sandbox import Sandbox, detect_backends
from swarm.sessions import SessionStore
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

PROJECT = Path(__file__).resolve().parents[1]


def _model(reply: str = "hello back") -> FunctionModel:
    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(reply)])

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        yield reply

    return FunctionModel(fn, stream_function=stream_fn)


# ------------------------------------ 1. gVisor, microVM, Bubblewrap, Seatbelt


def test_gvisor_auto_and_explicit_mode(tmp_path):
    """When Docker has the `runsc` runtime, `auto` selects gVisor and wraps with `--runtime runsc`."""
    def fake_which(name):
        return f"/usr/bin/{name}" if name in ("docker", "runsc") else None

    def fake_run(cmd, **kw):
        if "{{json .Runtimes}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"runc":{},"runsc":{"path":"/usr/bin/runsc"}}\n', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="27.3.1\n", stderr="")

    probe = detect_backends(platform_name="linux", workspace_root=tmp_path, which_fn=fake_which, run_fn=fake_run)
    assert probe["gvisor_ready"] is True
    assert probe["backends"]["gvisor"]["executable"] is True

    sb = Sandbox(mode="auto", platform_name="linux", workspace_root=tmp_path, _probe=probe)
    assert sb.active_backend == "gvisor"
    prep = sb.prepare("pytest -q", tmp_path)
    assert prep.backend == "gvisor"
    assert "--runtime" in prep.args and "runsc" in prep.args
    assert "--network" in prep.args and "none" in prep.args
    assert "--cap-drop" in prep.args and "ALL" in prep.args

    # Explicit mode="gvisor" works and refuses when unavailable
    sb.set_mode("gvisor")
    assert sb.active_backend == "gvisor"

    no_gv = Sandbox(mode="auto", platform_name="linux", workspace_root=tmp_path,
                    _probe=detect_backends(platform_name="linux", workspace_root=tmp_path,
                                           which_fn=lambda _: None, check_docker=False))
    with pytest.raises(RuntimeError, match="gVisor sandbox unavailable"):
        no_gv.set_mode("gvisor")


def test_microvm_kata_lima_wsl_custom_and_workspace_firecracker(tmp_path, monkeypatch):
    """microVM supports Kata runtime, Lima, WSL2, custom SWAX_MICROVM_CMD, and workspace Firecracker detection."""
    monkeypatch.setenv("SWAX_TRUST", "1")        # its own programs and rules count only with a yes: tests/test_trust.py
    # 1. Kata runtime via Docker -> auto selects microvm
    def kata_run(cmd, **kw):
        if "{{json .Runtimes}}" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"runc":{},"kata":{}}\n', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="27.3.1\n", stderr="")

    kata_probe = detect_backends(
        platform_name="linux", workspace_root=tmp_path,
        which_fn=lambda n: "/usr/bin/docker" if n == "docker" else None,
        run_fn=kata_run,
    )
    sb_kata = Sandbox(mode="auto", platform_name="linux", workspace_root=tmp_path, _probe=kata_probe)
    assert sb_kata.active_backend == "microvm"
    prep_kata = sb_kata.prepare("echo hi", tmp_path)
    assert prep_kata.backend == "microvm" and "--runtime" in prep_kata.args and "kata" in prep_kata.args

    # 2. Lima microVM on macOS
    lima_probe = detect_backends(
        platform_name="darwin", workspace_root=tmp_path,
        which_fn=lambda n: "/opt/homebrew/bin/limactl" if n == "limactl" else None,
        check_docker=False,
    )
    sb_lima = Sandbox(mode="microvm", platform_name="darwin", workspace_root=tmp_path, _probe=lima_probe)
    assert sb_lima.active_backend == "microvm"
    prep_lima = sb_lima.prepare("ls", tmp_path)
    assert prep_lima.args[0] == "limactl" and "shell" in prep_lima.args

    # 3. Windows WSL2 microVM (explicit microvm mode; auto stays win-job)
    wsl_probe = detect_backends(
        platform_name="win32", workspace_root=tmp_path,
        which_fn=lambda n: "C:\\Windows\\System32\\wsl.exe" if n == "wsl" else None,
        check_docker=False,
    )
    sb_win = Sandbox(mode="auto", platform_name="win32", workspace_root=tmp_path, _probe=wsl_probe)
    assert sb_win.active_backend == "win-job"
    sb_win.set_mode("microvm")
    assert sb_win.active_backend == "microvm"
    prep_wsl = sb_win.prepare("echo hi", tmp_path)
    assert prep_wsl.args[0] == "wsl" and "--cd" in prep_wsl.args

    # 4. Workspace-local firecracker binary detection (<root>/bin/firecracker)
    fc_bin = tmp_path / "bin" / ("firecracker.exe" if os.name == "nt" else "firecracker")
    fc_bin.parent.mkdir(parents=True, exist_ok=True)
    fc_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fc_probe = detect_backends(
        platform_name="linux", workspace_root=tmp_path,
        which_fn=lambda _: None, check_docker=False,
    )
    assert fc_probe["backends"]["microvm"]["available"] is True
    assert fc_probe["backends"]["microvm"]["source"] == "workspace"
    assert fc_probe["backends"]["microvm"]["engine"] == "firecracker"

    # 5. Custom SWAX_MICROVM_CMD template
    monkeypatch.setenv("SWAX_MICROVM_CMD", "fc-runner --root {root} -- {cmd}")
    cust_probe = detect_backends(platform_name="linux", workspace_root=tmp_path, which_fn=lambda _: None, check_docker=False)
    sb_cust = Sandbox(mode="auto", platform_name="linux", workspace_root=tmp_path, _probe=cust_probe)
    assert sb_cust.active_backend == "microvm"
    assert sb_cust.prepare("pytest", tmp_path).args[0] == "fc-runner"


def test_workspace_local_bubblewrap_and_seatbelt_modes(tmp_path, monkeypatch):
    """Bubblewrap and Seatbelt are selectable explicitly and detect binaries inside the user's workspace."""
    monkeypatch.setenv("SWAX_TRUST", "1")        # its own programs and rules count only with a yes: tests/test_trust.py
    bw_bin = tmp_path / ".agent" / "bin" / ("bwrap.exe" if os.name == "nt" else "bwrap")
    bw_bin.parent.mkdir(parents=True, exist_ok=True)
    bw_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    probe = detect_backends(platform_name="linux", workspace_root=tmp_path, which_fn=lambda _: None, check_docker=False)
    assert probe["backends"]["bwrap"]["available"] is True
    assert probe["backends"]["bwrap"]["source"] == "workspace"

    sb = Sandbox(mode="bwrap", platform_name="linux", workspace_root=tmp_path, _probe=probe)
    assert sb.mode == "bubblewrap"
    assert sb.active_backend == "bwrap"
    prep = sb.prepare("echo hi", tmp_path)
    assert prep.args[0] == str(bw_bin)
    assert "--ro-bind" in prep.args and "--unshare-net" in prep.args

    # Seatbelt unavailable on Linux raises clear error
    with pytest.raises(RuntimeError, match="Apple Seatbelt"):
        sb.refresh = lambda **kw: None          # keep the simulated Linux probe (a real Mac has sandbox-exec)
        sb.set_mode("seatbelt")

    # Seatbelt available on macOS via explicit `seatbelt` mode
    mac_probe = detect_backends(
        platform_name="darwin", workspace_root=tmp_path,
        which_fn=lambda n: "/usr/bin/sandbox-exec" if n == "sandbox-exec" else None,
        check_docker=False,
    )
    sb_mac = Sandbox(mode="seatbelt", platform_name="darwin", workspace_root=tmp_path, _probe=mac_probe)
    assert sb_mac.mode == "seatbelt" and sb_mac.active_backend == "sandbox-exec"
    assert "(deny network*)" in sb_mac.prepare("ls", tmp_path).args[2]


# ------------------------------------ 2. Global System-PC Home (~/.swax, ~/.agent, ~/.skills)


def test_global_pc_skills_mcp_and_permissions_work_from_any_folder(tmp_path, monkeypatch):
    """Global skills (~/.swax/skills, ~/.agent/skills, ~/.skills), MCP, and permissions work from any folder."""
    monkeypatch.setenv("SWAX_TRUST", "1")        # its own programs and rules count only with a yes: tests/test_trust.py
    fake_user_home = tmp_path / "pc_user"
    fake_swax_home = fake_user_home / ".swax"
    monkeypatch.setenv("SWAX_USER_HOME", str(fake_user_home))
    monkeypatch.setenv("SWAX_HOME", str(fake_swax_home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "1")
    skills.reset_cache()

    def write_skill(base: Path, name: str, desc: str):
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nBody of {name}: {desc}\n",
                                    encoding="utf-8")

    # Global PC skills across all three global locations
    write_skill(fake_swax_home / "skills", "global-swax-skill", "from ~/.swax/skills")
    write_skill(fake_user_home / ".agent" / "skills", "global-agent-skill", "from ~/.agent/skills")
    write_skill(fake_user_home / ".skills", "global-dot-skill", "from ~/.skills")
    write_skill(fake_swax_home / "skills", "shared-name", "global version")

    # Global MCP + global permissions
    fake_swax_home.mkdir(parents=True, exist_ok=True)
    (fake_swax_home / "mcp.json").write_text(json.dumps({
        "mcpServers": {
            "global_docs": {"url": "https://global.example/mcp"},
            "shared_srv": {"url": "https://global-shared.example/mcp"},
        }
    }), encoding="utf-8")
    (fake_swax_home / "permissions.json").write_text(json.dumps({
        "allow": ["bash:pytest*"],
        "deny": ["bash:rm -rf /*"],
    }), encoding="utf-8")

    # Any random project folder on the PC (no .agent/ folder at all!)
    random_folder = tmp_path / "any_random_repo"
    random_folder.mkdir()

    cat_random = skills.catalog(random_folder)
    assert "global-swax-skill" in cat_random.skills
    assert "global-agent-skill" in cat_random.skills
    assert "global-dot-skill" in cat_random.skills
    assert cat_random.skills["shared-name"]["description"] == "global version"

    # Global permissions apply inside random_folder automatically
    pol = PermissionPolicy(mode="default", root=random_folder)
    assert "bash:pytest*" in pol.allow_rules
    assert "bash:rm -rf /*" in pol.deny_rules
    assert pol.evaluate("bash", {"command": "pytest -q"}, random_folder)[0] == "allow"

    # Global MCP servers load in random_folder automatically
    tb_random = Toolbox(local=False, mcp_config=random_folder / ".agent" / "mcp.json", enable_mcp=True)
    assert "global_docs" in tb_random.mcp.clients
    assert "shared_srv" in tb_random.mcp.clients
    assert tb_random.mcp.clients["shared_srv"].spec.url == "https://global-shared.example/mcp"

    # Now create a second project with project-local .skills/ and .agent/mcp.json overrides
    proj2 = tmp_path / "project_with_overrides"
    write_skill(proj2 / ".skills", "shared-name", "the project's version")
    write_skill(proj2 / ".skills", "global-dot-skill", "the project's version")
    (proj2 / ".agent").mkdir(parents=True, exist_ok=True)
    (proj2 / ".agent" / "mcp.json").write_text(json.dumps({
        "mcpServers": {"shared_srv": {"url": "https://project-override.example/mcp"}}
    }), encoding="utf-8")

    cat_proj2 = skills.catalog(proj2)
    # as in Claude Code: the person's own (~/.swax/skills), then the project's, then the rest of the computer
    assert cat_proj2.skills["shared-name"]["description"] == "global version"
    assert cat_proj2.sources["shared-name"] == "mine"
    assert cat_proj2.sources["global-dot-skill"] == "project"

    tb_proj2 = Toolbox(local=False, mcp_config=proj2 / ".agent" / "mcp.json", enable_mcp=True)
    assert tb_proj2.mcp.clients["shared_srv"].spec.url == "https://project-override.example/mcp"
    assert "global_docs" in tb_proj2.mcp.clients

    skills.reset_cache()


# ------------------------------------ 3. Persistent Cross-Folder Sessions


def test_session_store_save_list_resume_delete_across_folders(tmp_path, monkeypatch):
    """Sessions persist under ~/.swax/sessions/<project>/ with full ModelMessages + Todos and resume cleanly."""
    swax_home = tmp_path / "swax_home"
    monkeypatch.setenv("SWAX_HOME", str(swax_home))
    store = SessionStore()

    proj_a = tmp_path / "repo_alpha"
    proj_b = tmp_path / "repo_beta"
    proj_a.mkdir()
    proj_b.mkdir()

    async def run():
        h_a = Harness(_model("Alpha answer"), workspace=Workspace(root=proj_a, name="main"),
                      toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
        async with h_a:
            await h_a.turn("Fix auth bug in alpha")
        h_a.ce.todos.items = [
            Todo(content="Inspect auth", activeForm="Inspecting auth", status="done"),
            Todo(content="Write test", activeForm="Writing test", status="in_progress"),
        ]
        rec_a = store.save(h_a, title="Auth Bug Fix")
        assert rec_a.turns == 1
        assert rec_a.todo_count == 2
        assert Path(rec_a.path).is_file()
        assert str(swax_home) in rec_a.path

        h_b = Harness(_model("Beta answer"), workspace=Workspace(root=proj_b, name="main"),
                      toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
        async with h_b:
            await h_b.turn("Refactor beta parser")
        rec_b = store.save(h_b)

        # Project-scoped listing vs global --all listing
        assert [r.session_id for r in store.list(root=proj_a)] == [rec_a.session_id]
        assert {r.session_id for r in store.list(all_projects=True)} == {rec_a.session_id, rec_b.session_id}

        # Restore into a fresh Harness in repo_alpha by "latest" (and verify history + todos survived!)
        h_fresh = Harness(_model("Continued"), workspace=Workspace(root=proj_a, name="main"),
                          toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
        restored = store.restore(h_fresh, "latest")
        assert restored.session_id == rec_a.session_id
        assert len(h_fresh.history) == len(h_a.history)
        assert [t.content for t in h_fresh.ce.todos.items] == ["Inspect auth", "Write test"]
        assert h_fresh.ce.todos.active_form() == "Writing test"

        # Delete session cleanly
        deleted = store.delete(rec_a.session_id, root=proj_a)
        assert deleted.session_id == rec_a.session_id
        assert store.list(root=proj_a) == []

    asyncio.run(run())


def test_runner_autosave_and_cli_flags(tmp_path, monkeypatch):
    """Runner auto-saves after each turn and resumes cleanly; CLI parses new sandbox & resume flags."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    proj = tmp_path / "work"
    proj.mkdir()
    monkeypatch.chdir(proj)

    r1 = Runner(_model("first reply"))
    try:
        r1.run("Remember the secret code 9942")
        assert r1.session_id is not None
        saved = r1.list_sessions()
        assert len(saved) == 1
        assert saved[0].session_id == r1.session_id
    finally:
        r1.close()

    r2 = Runner(_model("second reply"))
    try:
        rec = r2.resume_session("latest")
        assert rec.turns == 1
        assert "9942" in str(r2.harness.history)
    finally:
        r2.close()

    # Verify CLI argument parser supports new sandbox modes + --continue + --resume
    a1 = parse_args(["--sandbox", "gvisor", "-c"])
    assert a1.sandbox == "gvisor" and a1.continue_last is True
    a2 = parse_args(["--sandbox", "microvm", "--resume", "abc123"])
    assert a2.sandbox == "microvm" and a2.resume == "abc123"
    a3 = parse_args(["--sandbox", "bubblewrap", "-r"])
    assert a3.sandbox == "bubblewrap" and a3.resume == "latest"
    a4 = parse_args(["--sandbox", "seatbelt"])
    assert a4.sandbox == "seatbelt"


def test_headless_session_ops(tmp_path):
    """`swax --headless` supports session_save, session_list, session_resume, and session_delete."""
    swax_home = tmp_path / "headless_swax_home"
    proj = tmp_path / "proj"
    proj.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": str(PROJECT),
        "PYTHONIOENCODING": "utf-8",
        "INCLUDE_HOME_SKILLS": "0",
        "SWAX_HOME": str(swax_home),
    }
    lines = [
        {"id": "p1", "kind": "prompt", "text": "hello headless"},
        {"id": "sv", "kind": "session_save", "title": "Headless Check"},
        {"id": "ls", "kind": "session_list"},
        {"id": "cl", "kind": "clear"},
        {"id": "rs", "kind": "session_resume", "query": "Headless Check"},
        {"id": "rm", "kind": "session_delete", "query": "Headless Check"},
        {"id": "ls2", "kind": "session_list"},
        {"id": "bye", "kind": "shutdown"},
    ]
    stdin = "\n".join(json.dumps(l) for l in lines) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "swarm", "--headless", "test:ok"],
        input=stdin, cwd=proj, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    out = [json.loads(line) for line in proc.stdout.splitlines()]
    rep = {m["id"]: m for m in out if m["type"] == "reply"}
    assert rep["sv"]["ok"] and rep["sv"]["result"]["title"] == "Headless Check"
    assert rep["ls"]["ok"] and len(rep["ls"]["result"]) == 1
    assert rep["rs"]["ok"] and rep["rs"]["result"]["turns"] == 1
    assert rep["rm"]["ok"]
    assert rep["ls2"]["ok"] and rep["ls2"]["result"] == []


def test_the_title_of_a_chat_that_starts_with_attachments():
    from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart

    from swarm.sessions import _first_user_title, user_text
    image, file, shot = BinaryContent(b"\x89PNG", media_type="image/png"), '<file uri="c:\\a\\letter.txt">\nDear team\n</file>', '@"C:\\s\\swax-images\\shot-1a.png"'

    def title(*content):
        return _first_user_title([ModelRequest(parts=[UserPromptPart(content[0] if len(content) == 1 else list(content))])])
    assert title(f"{file}\n\nWhat do they want?\n\n{shot}", image) == "What do they want?"
    assert title(f"{file}\n\n{shot}", image) == "letter.txt, shot-1a.png"
    assert title('Explain @"my notes.md"') == 'Explain @"my notes.md"'
    assert user_text(["a", image, "b"]) == "a\nb" and "PNG" not in user_text(["a", image])


@pytest.mark.parametrize("mode", ["auto", "os", "workspace", "off", "bubblewrap", "seatbelt"])
def test_sandbox_can_be_shown_in_every_mode_it_can_start_in(tmp_path, monkeypatch, mode):
    import io

    from rich.console import Console

    from swarm.cli import gui

    out = io.StringIO()
    monkeypatch.setattr(gui, "console", Console(file=out, width=200, no_color=True))
    box = Sandbox(mode=mode, workspace_root=tmp_path, lazy=True)
    info = box.describe()
    gui.show_sandbox(info)
    assert info["mode"] == mode and {"docker", "gvisor", "microvm", "bwrap", "sandbox-exec"} <= set(info["backends"])
    assert "skipped" not in out.getvalue()


@pytest.mark.parametrize("mode", ["auto", "os", "workspace", "off"])
def test_docker_can_be_chosen_from_every_mode_when_it_is_installed(tmp_path, monkeypatch, mode):
    from swarm.security import sandbox as sb

    monkeypatch.setattr(sb, "_docker_daemon_info", lambda **k: (False, "installed (daemon not running)", set(), "/bin/docker"))
    box = Sandbox(mode=mode, workspace_root=tmp_path, lazy=True)
    assert box.view(tmp_path)["docker"]["installed"]
    box = Sandbox(mode=mode, workspace_root=tmp_path, lazy=True)
    box.choose("docker", tmp_path)
    assert box.mode == "docker"
