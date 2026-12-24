"""swax starts quickly: heavy libraries load when they are needed, and the skills cache is really used."""

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from swarm import late_model
from swarm.context import skills
from swarm.harness import Harness

REPO = Path(__file__).parent.parent


def python(code, tmp_path, **env):
    env = {**os.environ, "PYTHONPATH": str(REPO), "SWAX_HOME": str(tmp_path / "home"), "PYTHONIOENCODING": "utf-8", **env}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8",
                         env=env, cwd=tmp_path, stdin=subprocess.DEVNULL, timeout=120)
    assert out.returncode == 0, out.stderr[-1500:]
    return out.stdout


def test_version_does_not_load_the_agent(tmp_path):
    out = python("import sys\nfrom swarm.cli import app\n"
                 "try: app.main(['--version'])\nexcept SystemExit: pass\n"
                 "print('loaded:', 'pydantic_ai' in sys.modules)", tmp_path)
    assert out.startswith("swax ") and "loaded: False" in out


def test_the_prompt_does_not_wait_for_the_openai_library(tmp_path):
    out = python("import sys\nfrom swarm import late_model\nfrom swarm.cli.runner import Runner\n"
                 "r = Runner('super-vl')\nprint('before:', 'openai' in sys.modules, r.harness.model.model_name)\n"
                 "late_model.warm_up(r.harness.own_model).join(60)\n"
                 "m = r.harness.model.wrapped\nprint('after:', 'openai' in sys.modules, m.model_name, type(m).__name__)\n"
                 "r.close()", tmp_path, OPENROUTER_API_KEY="sk-test", INCLUDE_HOME_SKILLS="0")
    name = "nvidia/nemotron-3.5-super-vl:free"
    assert f"before: False {name}" in out
    assert f"after: True {name} OpenAIChatModel" in out


def test_a_missing_key_is_still_reported_at_once(tmp_path):
    out = python("import os\nfrom swarm import providers\nproviders.load_dotenv = lambda *a, **k: None\n"
                 "os.environ.pop('OPENAI_API_KEY', None)\n"
                 "try: providers.make_model('openai:gpt-4.1-mini')\nexcept ValueError as e: print('told:', e)", tmp_path)
    assert "told: openai needs OPENAI_API_KEY" in out


def test_a_late_model_is_built_once_and_answers():
    from pydantic_ai.models.test import TestModel
    built = []

    def build():
        built.append(threading.current_thread())
        return TestModel(call_tools=[], custom_output_text="hello")
    model = late_model.LateModel("late", build)

    async def main():
        async with Harness(model) as h:
            assert built == [] and h.model_name == "late"
            late_model.warm_up(model)                       # the turn asks at the same time
            return await h.turn("hi")
    assert asyncio.run(main()) == "hello"
    assert len(built) == 1 and built[0] is not threading.main_thread()


def test_a_model_that_cannot_be_built_fails_in_the_turn_not_at_start():
    def build():
        raise ImportError("openai is broken")
    model = late_model.LateModel("late", build)
    late_model.warm_up(model).join(10)

    events = []

    async def main():
        async with Harness(model, listener=lambda kind, data: events.append((kind, data))) as h:
            assert not events
            assert await h.turn("hi") is None
    asyncio.run(main())
    assert any(kind == "error" and "openai is broken" in str(data) for kind, data in events)


def test_skills_with_a_date_are_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    folder = tmp_path / "skills" / "dated"
    folder.mkdir(parents=True)
    file = folder / "SKILL.md"
    file.write_text("---\nname: dated\ndescription: Has a date\ndate_added: 2026-01-31\ntags:\n  - a\n---\n", encoding="utf-8")
    first = skills._scan_dirs([tmp_path / "skills"])
    assert skills._disk_cache_path().is_file()

    parse = skills.parse_frontmatter
    monkeypatch.setattr(skills, "parse_frontmatter", lambda text: pytest.fail("read again"))
    again = skills._scan_dirs([tmp_path / "skills"])
    assert again["dated"][0]["description"] == first["dated"][0]["description"] == "Has a date"

    monkeypatch.setattr(skills, "parse_frontmatter", parse)
    file.write_text("---\nname: dated\ndescription: Changed since\n---\n", encoding="utf-8")
    assert skills._scan_dirs([tmp_path / "skills"])["dated"][0]["description"] == "Changed since"
