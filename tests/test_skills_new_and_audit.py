"""/skills new writes what swax reads back, and /skills audit counts what is really sent."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from swarm import workspace
from swarm.cli import app
from swarm.context import skills


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    root = tmp_path / "proj"
    root.mkdir()
    skills.reset_cache()
    said = []
    for kind in ("ok", "warn", "error", "info"):
        monkeypatch.setattr(app.ui, kind, lambda m, kind=kind: said.append((kind, str(m))))
    monkeypatch.setattr(app, "runner", SimpleNamespace(harness=SimpleNamespace(workspace=SimpleNamespace(root=root), ce=SimpleNamespace(budget=50_000))))
    with workspace.use(workspace.Workspace(root)):
        yield SimpleNamespace(root=root, said=said)
    skills.reset_cache()


@pytest.mark.parametrize("text", ['Say "hi" to it', r"Paths like C:\new\table", "a: b # c", "- [x] {y} & *z", "it's 100% 'quoted'", "yes", "Prüfe die Übersicht 🚀", "trailing \\"])
@pytest.mark.parametrize("more", [{}, {"paths": ["src/**"]}])
def test_a_description_is_read_back_as_written(desk, text, more):
    skills.create_skill_file("one", text, project=True, root=desk.root, **more)
    assert skills.meta("one", desk.root).description == text


@pytest.mark.parametrize("field", ["model", "agent"])
@pytest.mark.parametrize("value", ["fast", "openai:gpt-5", "ollama:llama3:8b", "*", "[x]", "a: b", "x #y", "@me", "a\ndisable-model-invocation: true", "'q'", "123"])
def test_model_and_agent_are_read_back_as_written(desk, field, value):
    skills.create_skill_file("one", "d", project=True, root=desk.root, paths=["a"], **{field: value})
    got = skills.meta("one", desk.root)
    assert got is not None and getattr(got, field) == value and not got.disable_model_invocation


@pytest.mark.parametrize("tools", [["read_file", "grep"], ["*"], ["mcp__x__y", "Bash(git add:*)"], ["Bash(a, b)"], ["a: b", "#c"]])
def test_tools_are_read_back_as_written(desk, tools):
    skills.create_skill_file("one", "d", project=True, root=desk.root, allowed_tools=tools)
    assert skills._parse_str_list(skills.catalog(desk.root).skills["one"]["allowed-tools"]) == tuple(tools)


def test_every_field_together(desk):
    skills.create_skill_file("all", "d", project=True, fork=True, manual=True, agent="explore", model="fast", allowed_tools=["grep"], paths=["*.sql", "db/**"], root=desk.root)
    m = skills.meta("all", desk.root)
    assert (m.context, m.disable_model_invocation, m.agent, m.model, m.allowed_tools, m.paths) == ("fork", True, "explore", "fast", ("grep",), ("*.sql", "db/**"))


def test_a_description_too_long_to_be_read_back_is_refused(desk):
    with pytest.raises(ValueError, match="long"):
        skills.create_skill_file("one", "word " * 3000, project=True, root=desk.root)
    assert not (desk.root / ".agent" / "skills" / "one").exists()


@pytest.mark.parametrize("line", ["new one --model", "new one text --paths", "new one --projct text", "new one --model --fork text", "new --project", "new"])
def test_a_wrong_flag_makes_no_skill(desk, line):
    app.cmd_skills(line)
    assert not skills.catalog(desk.root).listed and [k for k, _ in desk.said] == ["warn"], desk.said


def test_flags_before_the_name_and_words_in_quotes(desk):
    app.cmd_skills('new --project one --paths "my docs/**,*.md" --model=fast Say "hi there" now')
    m = skills.meta("one", desk.root)
    assert (m.source, m.paths, m.model, m.description) == ("project", ("my docs/**", "*.md"), "fast", 'Say "hi there" now')


def test_a_name_that_is_a_command_is_said(desk):
    app.cmd_skills("new review --project --manual Look at it")
    assert any("/review" in m for k, m in desk.said if k == "warn"), desk.said


def many(desk, n, **how):
    for i in range(n):
        skills.create_skill_file(f"s{i:02d}", "words " * 40, **how)


def test_audit_counts_with_the_window_of_this_model(desk, monkeypatch):
    import io
    from rich.console import Console
    buf = io.StringIO()
    monkeypatch.setattr(app.ui, "console", Console(file=buf, width=160, color_system=None, highlight=False))
    many(desk, 30)
    app.cmd_skills("audit")
    real = len(skills.skills_prompt(50_000))
    out = buf.getvalue()
    assert f"{real:,} chars" in out, (real, out[:300])


def test_audit_does_not_call_hidden_skills_listed(desk):
    many(desk, 12, manual=True)
    rep = skills.audit_skills(desk.root)
    assert rep["listed_count"] == 0 and not any("every call" in r for r in rep["recommendations"]), rep["recommendations"]


def test_audit_counts_all_twelve_when_they_are_listed(desk):
    many(desk, 12)
    assert any("every call" in r for r in skills.audit_skills(desk.root)["recommendations"])


def test_audit_from_many_threads_keeps_to_its_own_project(desk, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    roots = []
    for i in range(4):
        roots.append(tmp_path / f"p{i}")
        roots[i].mkdir()
        for k in range(i + 1):
            skills.create_skill_file(f"k{k}", "d", project=True, root=roots[i])
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda n: skills.audit_skills(roots[n % 4])["by_source"]["project"], range(80)))
    assert got == [n % 4 + 1 for n in range(80)]
