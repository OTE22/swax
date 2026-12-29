"""Tests for Claude Code & Codex CLI power commands:
  /init, /doctor, /status, /diff, /review, /plan, /cost, /export
and their --describe documentation coverage.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest
from pydantic_ai.models.function import FunctionModel

from swarm import workspace
from swarm.cli import app as cli_app
from swarm.cli import docs as cli_docs
from swarm.cli import power_cmds as pc
from swarm.harness import Harness


def _init_git_repo(root):
    subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@swax.dev"], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Swax Test"], cwd=str(root), check=True, capture_output=True)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(root), check=True, capture_output=True)


def test_init_generates_swax_md_and_respects_force(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (tmp_path / "src").mkdir()

    r1 = pc.generate_swax_md(tmp_path)
    assert r1["ok"] is True
    content = (tmp_path / "SWAX.md").read_text(encoding="utf-8")
    assert "Python (`pyproject.toml`)" in content
    assert "`src/`" in content

    # Second call without --force refuses to overwrite
    r2 = pc.generate_swax_md(tmp_path, force=False)
    assert r2["ok"] is False and r2["exists"] is True

    # With --force regenerates cleanly
    r3 = pc.generate_swax_md(tmp_path, force=True)
    assert r3["ok"] is True


def test_init_knows_a_project_without_a_manifest_and_leaves_out_what_git_ignores(tmp_path):
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "db.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_db.py").write_text("import unittest\n", encoding="utf-8")
    (tmp_path / "page.html").write_text("<p>", encoding="utf-8")
    (tmp_path / "shop.db").write_text("", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("*.db\ntmp/\n", encoding="utf-8")
    (tmp_path / "tmp").mkdir()
    (tmp_path / "tmp" / "x.txt").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True, capture_output=True)
    pc.generate_swax_md(tmp_path)
    said = (tmp_path / "SWAX.md").read_text(encoding="utf-8")
    assert "- Python (2 files)" in said and "- HTML (1 file)" in said and "General workspace" not in said
    assert "`python -m unittest discover -s tests`" in said
    assert "`page.html`" in said and "shop.db" not in said and "`tmp/`" not in said


@pytest.mark.parametrize("name, text, stack, command", [
    ("pom.xml", "<project/>", "Java (Maven)", "mvn test"),
    ("shop.sln", "", ".NET", "dotnet test"),
    ("CMakeLists.txt", "", "C / C++ (CMake)", "ctest"),
    ("composer.json", "{}", "PHP", "composer test"),
    ("go.mod", "module x", "Go (`go.mod`)", "go test ./..."),
    ("Makefile", "test:\n\ttrue\nCC := gcc\n", "General workspace", "make test"),
    ("pyproject.toml", "[tool.poetry]", "Python", "poetry run pytest"),
])
def test_init_knows_the_usual_kinds_of_project(tmp_path, name, text, stack, command):
    (tmp_path / name).write_text(text, encoding="utf-8")
    pc.generate_swax_md(tmp_path)
    said = (tmp_path / "SWAX.md").read_text(encoding="utf-8")
    assert stack in said and command in said


def test_doctor_returns_structured_health_checks(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    checks = pc.run_doctor(runner=None, root=tmp_path)
    names = {c["check"] for c in checks}
    assert {"Python runtime", "Model API keys", "Git workspace", "Search engine (rg)", "Global swax home"} <= names
    assert all(c["status"] in ("ok", "warn", "fail", "info") for c in checks)


def test_the_doctor_knows_a_saved_key(tmp_path, monkeypatch):
    from swarm import auth
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    for name in [n for n in os.environ if n.endswith("API_KEY")]:
        monkeypatch.delenv(name)
    said = lambda: next(c for c in pc.run_doctor(runner=None, root=tmp_path) if c["check"] == "Model API keys")
    assert said()["status"] == "warn" and "/setup" in said()["fix"]
    monkeypatch.setattr(auth, "key_source", lambda provider: "saved" if provider == "openrouter" else "")
    assert said()["status"] == "ok" and "OpenRouter" in said()["detail"] and "saved" in said()["detail"]


def test_diff_and_review_prompt_on_git_changes(tmp_path):
    _init_git_repo(tmp_path)
    # Clean tree -> review reports nothing to review
    prompt_clean, err_clean = pc.build_review_prompt(tmp_path)
    assert prompt_clean is None and "clean" in err_clean.lower()

    # Modify file -> /diff and /review pick it up
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a - b  # bug!\n", encoding="utf-8")
    d = pc.get_git_diff(tmp_path)
    assert d["ok"] is True
    assert "return a - b" in d["diff"]

    prompt, err = pc.build_review_prompt(tmp_path)
    assert err == "" and prompt is not None
    assert "return a - b" in prompt
    assert "Critical / High / Medium / Low" in prompt


def test_export_writes_markdown_and_json_transcripts(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")

    async def sfn(messages, info):
        yield "Here is your answer."

    async def _run():
        ws = workspace.Workspace(root=tmp_path, name="exp")
        h = Harness(FunctionModel(stream_function=sfn), workspace=ws)
        async with h:
            await h.turn("Hello export")
        return h

    h = asyncio.run(_run())
    md_path = pc.export_conversation(h, "chat.md", as_json=False)
    assert md_path.is_file()
    md = md_path.read_text(encoding="utf-8")
    assert "Hello export" in md and "Here is your answer." in md

    json_path = pc.export_conversation(h, "chat.json", as_json=True)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(data["messages"]) >= 2


def test_all_8_power_commands_registered_with_describe_docs():
    expected = {"/init", "/doctor", "/status", "/diff", "/review", "/plan", "/cost", "/export"}
    assert expected <= set(cli_app.COMMANDS)
    for cmd in expected:
        doc = cli_docs.get_command_doc(cmd, aliases=cli_app.ALIASES)
        assert doc is not None, f"Missing --describe doc for {cmd}"
        assert doc["summary"] and doc["usage"] and doc["examples"]


def test_the_model_hears_that_plan_mode_is_over(tmp_path):
    from swarm.security.permissions import PermissionPolicy

    rules = PermissionPolicy(mode="auto-edit", root=tmp_path)
    h = Harness(FunctionModel(lambda m, i: None), workspace=workspace.Workspace(tmp_path), permissions=rules)
    with workspace.use(h.workspace):
        assert "Plan Mode" not in h.ce.live_block()
        rules.set_mode("plan")
        assert "permissions=plan [READ-ONLY]" in h.ce.live_block() and "is over" not in h.ce.live_block()
        rules.set_mode("auto-edit")
        assert "Plan Mode is over" in h.ce.live_block()
        h.clear()
        assert "Plan Mode" not in h.ce.live_block()
