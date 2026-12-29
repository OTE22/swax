"""Skills that come with swax, the ones of Claude Code and Codex on this computer, and the hint which one fits."""

import json
import os
from types import SimpleNamespace

import pytest

from swarm import paths, workspace
from swarm.context import skills
from swarm.context.engineering import ContextEngineering, last_words_of_user
from swarm.security.permissions import assess_tool

SHIPPED = paths.bundled_skills_dir()


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A computer of its own: nothing of the real home folder is read."""
    home, root = tmp_path / "home", tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("SWAX_USER_HOME", str(home))
    monkeypatch.setenv("SWAX_HOME", str(home / ".swax"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "1")
    skills.reset_cache()
    ws = workspace.Workspace(root=root)
    monkeypatch.setattr(workspace, "current", lambda: ws)
    yield SimpleNamespace(home=home, root=root)
    skills.reset_cache()


def put(folder, name, description="does a thing", body="Do it."):
    d = folder / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}\n", encoding="utf-8")
    return d


def test_every_shipped_skill_is_whole_and_says_where_it_is_from():
    text = (SHIPPED / "THIRD_PARTY.md").read_text(encoding="utf-8")
    folders = [d for d in SHIPPED.iterdir() if d.is_dir() and d.name != "LICENSES"]
    assert len(folders) >= 60
    for d in folders:
        data = skills.parse_frontmatter((d / "SKILL.md").read_text(encoding="utf-8"))
        assert data and data.get("description"), d.name
        assert d.name in text, f"{d.name}: no word about where it is from"
        own = d / "LICENSE.txt"
        assert not own.exists() or "All rights reserved" not in own.read_text(encoding="utf-8"), d.name
    assert "Affaan Mustafa" in (SHIPPED / "LICENSES" / "ecc-MIT.txt").read_text(encoding="utf-8")
    assert "Apache License" in (SHIPPED / "LICENSES" / "claude-plugins-official-Apache-2.0.txt").read_text(encoding="utf-8")


def test_a_new_computer_has_the_shipped_skills_even_without_home_skills(pc, monkeypatch):
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    cat = skills.catalog(pc.root)
    assert set(cat.sources.values()) == {"swax"} and "fastapi-patterns" in cat.skills
    assert "fastapi-patterns [swax]" in skills.search_skills("fastapi")
    put(pc.home / ".swax" / "skills", "my-way")                    # what a person gave swax itself always counts
    assert skills.catalog(pc.root).sources["my-way"] == "mine"
    assert "fastapi-patterns" not in skills.skills_prompt()          # found by search, not paid for in every request


def test_skills_of_claude_code_and_codex_are_read_where_they_are(pc):
    put(pc.home / ".claude" / "skills", "from-claude")
    put(pc.home / ".codex" / "skills", "from-codex")
    plugin = pc.home / "somewhere" / "plug" / "1.0"
    put(plugin / "skills", "from-plugin")
    (pc.home / ".claude" / "plugins").mkdir(parents=True)
    (pc.home / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"plug@x": [{"installPath": str(plugin)}]}}), encoding="utf-8")
    cache = pc.home / ".codex" / "plugins" / "cache"
    old, new = put(cache / "m" / "p" / "1" / "skills", "old-one"), put(cache / "m" / "p" / "2" / "skills", "new-one")
    os.utime(old.parent.parent, (1, 1))
    os.utime(new.parent.parent, (2, 2))
    put(cache / "openai-bundled" / "p" / "1" / "skills", "needs-the-codex-app")
    names = skills.catalog(pc.root).skills
    assert {"from-claude", "from-codex", "from-plugin", "new-one"} <= set(names)
    assert not {"old-one", "needs-the-codex-app"} & set(names)


@pytest.mark.parametrize("text", ["not json", "[]", '{"plugins": []}', '{"plugins": {"a": [5]}}'])
def test_a_broken_plugin_list_does_not_stop_swax(pc, text):
    (pc.home / ".claude" / "plugins").mkdir(parents=True)
    (pc.home / ".claude" / "plugins" / "installed_plugins.json").write_text(text, encoding="utf-8")
    assert "pdf" in skills.catalog(pc.root).skills


def test_the_persons_own_skill_wins_over_the_shipped_one(pc):
    put(pc.home / ".claude" / "skills", "pdf", body="My way.")
    assert skills.catalog(pc.root).sources["pdf"] == "home" and "My way." in skills.read_skill("pdf")


@pytest.mark.parametrize("task, wanted", [
    ("Add an endpoint to my FastAPI app", "fastapi-patterns"),
    ("the github CI fails on the PR checks, fix it", "gh-fix-ci"),
    ("extract the text from this pdf file", "pdf"),
    ("my React component renders too often", "react-performance"),
    ("make a threat model of this repository", "security-threat-model"),
    ("build me a landing page", "frontend-design"),
])
def test_the_fitting_skill_is_named(pc, task, wanted):
    assert skills.suggest(task)[0] == wanted


@pytest.mark.parametrize("task", ["hi", "", "go", "yes, now go and test it", "what does this project do?",
                                  "fix the bug in login", "write a commit message", "plan my day"])
def test_small_talk_and_plain_tasks_get_no_skill(pc, task):
    put(pc.home / ".agents" / "skills", "commit", "write a commit message for a change")
    put(pc.home / ".agents" / "skills", "daily", "plan the day of a person")
    assert skills.suggest(task) == []


def test_order_is_mine_then_project_then_the_rest(pc):
    put(pc.root / ".claude" / "skills", "pdf", body="project")
    assert skills.catalog(pc.root).sources["pdf"] == "project"                       # over the one that comes with swax
    put(pc.home / ".swax" / "skills", "pdf", body="mine")
    assert skills.catalog(pc.root).sources["pdf"] == "mine" and "mine" in skills.read_skill("pdf")     # seen without a restart
    assert "- pdf: does a thing" in skills.skills_prompt()


@pytest.mark.parametrize("kind", [".agent/skills", ".skills", ".claude/skills", ".agents/skills", ".codex/skills"])
def test_project_folders_of_all_agents_are_read(pc, kind):
    put(pc.root / kind, "ours")
    assert skills.catalog(pc.root).project == ["ours"]


def test_folders_above_count_up_to_the_repository(pc):
    put(pc.root.parent / ".claude" / "skills", "outside")
    put(pc.root / ".claude" / "skills", "of-the-repo")
    deep = pc.root / "apps" / "web"
    put(deep / ".claude" / "skills", "of-web")
    assert skills.catalog(deep).project == ["of-web"]                 # no repository: only the folder itself
    (pc.root / ".git").mkdir()
    assert sorted(skills.catalog(deep).project) == ["of-the-repo", "of-web"]


def test_add_copies_one_with_its_license_and_never_over_another(pc):
    target = skills.add("docker-patterns")
    assert target == pc.home / ".swax" / "skills" / "docker-patterns" and "Affaan Mustafa" in (target / "LICENSE.txt").read_text(encoding="utf-8")
    (target / "SKILL.md").write_text("---\nname: docker-patterns\ndescription: d\n---\nchanged", encoding="utf-8")
    assert "changed" in skills.read_skill("docker-patterns")
    with pytest.raises(FileExistsError):
        skills.add("docker-patterns")
    assert "changed" in skills.read_skill("docker-patterns")
    assert skills.add("vue-patterns", project=True) == pc.root / ".agent" / "skills" / "vue-patterns"
    assert skills.catalog(pc.root).sources["vue-patterns"] == "project"
    for name in ("no-such-skill", "../../etc", ""):
        with pytest.raises(KeyError):
            skills.add(name)


def test_turning_off_one_or_all_shipped(pc):
    skills.turn("pdf", False)
    cat = skills.catalog(pc.root)
    assert "pdf" not in cat.skills and "pdf" in cat.off and skills.suggest("read this pdf") == []
    with pytest.raises(KeyError):
        skills.read_skill("pdf")
    skills.turn("pdf", True)
    assert skills.suggest("read this pdf") == ["pdf"]
    put(pc.root / ".agent" / "skills", "ours")
    skills.turn("shipped", False)
    assert set(skills.catalog(pc.root).skills) == {"ours"} and skills.suggest("read this pdf") == []
    skills.turn("shipped", True)
    assert "pdf" in skills.catalog(pc.root).skills
    with pytest.raises(KeyError):
        skills.turn("no-such-skill", False)


def test_a_broken_settings_file_turns_nothing_off(pc):
    (pc.home / ".swax").mkdir(parents=True)
    for text in ("{", "[]", '{"off": 5}'):
        (pc.home / ".swax" / "skills.json").write_text(text, encoding="utf-8")
        assert skills.turned_off() == set()


def test_who_may_start_a_skill(pc):
    d = put(pc.root / ".claude" / "skills", "deploy", "deploy the shop")
    (d / "SKILL.md").write_text("---\nname: deploy\ndescription: deploy the shop\ndisable-model-invocation: true\n---\nShip it.", encoding="utf-8")
    d = put(pc.root / ".claude" / "skills", "background")
    (d / "SKILL.md").write_text("---\nname: background\ndescription: b\nuser-invocable: false\n---\nFacts.", encoding="utf-8")
    assert "deploy" not in skills.skills_prompt() and "- deploy [" not in skills.search_skills("deploy shop")
    with pytest.raises(OSError, match="/deploy"):
        skills.read_skill("deploy")
    assert "$ARGUMENTS" in skills.call("Deploy", "to staging") and "to staging" in skills.call("deploy", "to staging")
    assert "Ship it." in skills.read_skill("deploy")                  # the person asked for it
    assert skills.call("background", "") is None and "- background: b" in skills.skills_prompt()
    assert skills.call("no-such-skill", "") is None


def test_the_editors_list_has_the_persons_and_the_projects_skills(pc):
    from swarm.cli.acp_commands import listed
    put(pc.home / ".swax" / "skills", "my-way", "how I like it")
    put(pc.root / ".claude" / "skills", "review", "a name swax has itself")
    rows = {r["name"]: r for r in listed(str(pc.root))}
    assert rows["/my-way"]["about"] == "how I like it" and not rows["/my-way"]["needs"]
    assert rows["/review"]["about"] != "a name swax has itself" and "/vue-patterns" not in rows


def test_a_project_with_very_many_skills_does_not_fill_the_prompt(pc):
    for i in range(60):
        put(pc.root / ".claude" / "skills", f"big-{i:02}", "word " * 600)
    text = skills.skills_prompt()
    assert len(text) < skills.MOST_LISTED + 300 and all(f"- big-{i:02}: word" in text for i in range(60))


def test_the_list_of_skills_gets_a_hundredth_of_the_model(pc):
    """77 skills of one person cost 6,200 tokens in every request, also with a small model."""
    for i in range(77):
        put(pc.home / ".swax" / "skills", f"own-skill-{i:02}", f"Number {i}. " + "Use it when something special is wanted. " * 9)
    put(pc.home / ".swax" / "skills", "short", "Says hello")
    small, usual, large = (skills.skills_prompt(n) for n in (32_000, 200_000, 1_000_000))
    for text in (small, usual, large):
        assert all(f"- own-skill-{i:02}" in text for i in range(77))        # the model can still choose each of them
    assert len(small) < 2_500 and len(usual) < 8_300 and usual == large
    assert "- own-skill-05: Number 5. Use it" in usual and "- short: Says hello\n" in usual and "…" in usual
    assert "wanted. " * 9 not in usual and "special is wanted. Use it" in skills.read_skill("own-skill-05")       # the whole text only then


def test_a_few_skills_are_listed_in_full(pc):
    long = "Use it when something special is wanted. " * 9
    for i in range(5):
        put(pc.root / ".claude" / "skills", f"mine-{i}", long)
    assert skills.skills_prompt(200_000).count(long.strip()) == 5


def test_the_commands(pc, monkeypatch, capsys):
    from swarm.cli import app
    started = []
    monkeypatch.setattr(app, "start_task", started.append)
    app.handle_command("/pdf make it short")
    assert len(started) == 1 and '"pdf"' in started[0] and "make it short" in started[0]
    app.handle_command("/no-such-thing")
    app.handle_command("/skills")
    app.handle_command("/skills add pdf --project")
    app.handle_command("/skills add pdf --project")
    app.handle_command("/skills off sentry nonsense")
    app.handle_command("/skills")
    out = capsys.readouterr().out
    count = len(list(SHIPPED.glob("*/SKILL.md")))
    for words in ("Unknown command /no-such-thing", f"Come with swax: {count}", "none yet", "pdf is now in", "is already in", "sentry is off",
                  "There is no skill nonsense", "This project: 1", "Turned off: 1"):
        assert words in " ".join(out.split()), words
    assert len(started) == 1


def test_all_that_ship_are_counted_also_those_a_person_has_too(pc, capsys):
    from swarm.cli import app
    put(pc.home / ".claude" / "skills", "pdf")
    skills.reset_cache()
    app.handle_command("/skills")
    out = " ".join(capsys.readouterr().out.split())
    assert f"Come with swax: {len(list(SHIPPED.glob('*/SKILL.md')))} 1 of them you have yourself too" in out


def test_every_trigger_belongs_to_a_shipped_skill():
    raw = json.loads((SHIPPED / "triggers.json").read_text(encoding="utf-8"))
    for name, groups in raw.items():
        assert (SHIPPED / name / "SKILL.md").is_file(), name
        assert groups and all(skills._words(g) for g in groups), name


def test_the_live_block_tells_the_model_which_skill_fits(pc):
    ce = ContextEngineering(base_prompt="x")
    assert "skills that may fit" not in ce.live_block()
    ce._fitting = ["pdf", "docker-patterns"]
    assert "skills that may fit this task (read_skill first if one does): pdf, docker-patterns" in ce.live_block()


def test_last_words_of_user():
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
    history = [ModelRequest(parts=[UserPromptPart("first")]), ModelResponse(parts=[TextPart("ok")]),
               ModelRequest(parts=[UserPromptPart(["second", "part"])]), ModelResponse(parts=[TextPart("ok")])]
    assert last_words_of_user(history) == "second\npart" and last_words_of_user([]) == ""


def test_a_skill_says_where_its_files_are_and_they_can_be_read_without_asking(pc):
    text = skills.read_skill("playwright")
    assert f"[Folder of this skill: {(SHIPPED / 'playwright').as_posix()}" in text and "scripts/playwright_cli.sh" in text
    assert "Folder of this skill" not in skills.read_skill("vue-patterns")        # nothing but its text
    ref = str(SHIPPED / "playwright" / "references" / "cli.md")
    assert not assess_tool("read_file", {"file_path": ref}, root=pc.root).outside_workspace
    assert assess_tool("write_file", {"file_path": ref, "content": "x"}, root=pc.root).outside_workspace
    beside = str(SHIPPED / ".." / "auth.py")
    assert assess_tool("read_file", {"file_path": beside}, root=pc.root).outside_workspace


@pytest.mark.parametrize("task, first", [
    ("Please do a penetration test of my clinic app, it runs on localhost:8000", "web-pentest"), ("web application pen testing", "web-pentest"), ("can someone hack my shop? test it", "web-pentest"),
    ("is the API of this project safe?", "api-audit"), ("Two people can book the same appointment at the same moment, fix it please", "business-logic-testing"),
    ("build me a web app for a dentist with appointments and invoices", "web-app-design"), ("how should I structure my web application", "web-app-design"),
    ("the home page looks ugly, make it modern", "web-design-engineer"), ("the page is very slow, make it faster", "web-performance"), ("check my npm packages for security problems", "dependency-audit")])
def test_security_and_web_design_skills_come_when_they_are_needed(pc, task, first):
    assert skills.suggest(task)[0] == first


@pytest.mark.parametrize("task", ["fix the typo in the README", "why does this test fail?", "rename the function total to sum_all", "add a login to my flask app"])
def test_small_everyday_tasks_get_no_skill(pc, task):
    assert not skills.suggest(task)


def test_an_attack_skill_says_first_what_may_be_attacked():
    for name in ("web-pentest", "api-audit", "business-logic-testing", "owasp-audit", "dependency-audit"):
        text = (SHIPPED / name / "SKILL.md").read_text(encoding="utf-8")
        assert "**What may be tested:** the user's own project" in text[:3000] and "allowed-tools" not in text[:3000], name


def test_what_a_shipped_skill_points_to_is_there():
    import re
    gone = []
    for file in SHIPPED.glob("*/SKILL.md"):
        for link in re.findall(r"\]\((?!https?:|#|mailto:)([^)\s#]+)", file.read_text(encoding="utf-8")):
            if file.parent.name in ("web-app-design", "web-pentest", "api-audit", "business-logic-testing", "owasp-audit", "dependency-audit", "web-performance", "core-web-vitals", "web-best-practices",
                                    "web-quality-audit", "web-design-engineer") and not (file.parent / link).exists():
                gone.append(f"{file.parent.name}: {link}")
    assert not gone


@pytest.mark.parametrize("task, fits", [
    ("search the internet for the opening hours of the museum in Beirut", True), ("research which vector database is best for us", True),
    ("give me the latest news about solar panels and cite your sources", True), ("fact check this paragraph", True),
    ("add a search box to my web app", False), ("add google login", False), ("the search on the orders page finds nothing", False),
    ("show the latest orders on the start page", False), ("write a web page that looks up a user online", False), ("add a news page to the site", False),
])
def test_the_skill_for_research_is_for_research(pc, task, fits):
    assert ("web-research" in skills.suggest(task)) == fits
    assert "web-research [swax]" in skills.search_skills("search the web")
