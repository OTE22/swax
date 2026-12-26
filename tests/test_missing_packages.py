"""swax installed from its folder keeps the packages of the day it was installed. It must notice, and say how to repair that."""

from __future__ import annotations

import subprocess

import pytest

from swarm import providers, updater


def test_nothing_is_missing_here():
    assert updater.missing_packages() == [] and updater.repair_hint() == ""


def _project(tmp_path, monkeypatch, *needed):
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "swax"\nversion = "9.9.9"\ndependencies = {list(needed)}\n')
    monkeypatch.setattr(updater, "_package_root", lambda: tmp_path)


def test_missing_packages_and_extras_are_named(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, "rich>=1", "no-such-package-x>=2", "only-elsewhere ; sys_platform == 'plan9'")
    assert updater.missing_packages() == ["no-such-package-x"]
    hint = updater.repair_hint()
    assert "no-such-package-x is missing" in hint and "swax --update" in hint and "uv pip install" in hint
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("swarm.auth.key_for", lambda *a: "")
    with pytest.raises(ValueError, match="no-such-package-x"):          # not "no key": a saved key could not be read
        providers._key("openai", "OPENAI_API_KEY")


def test_a_normal_installation_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, "_package_root", lambda: tmp_path)
    assert updater.missing_packages() == []


def test_an_update_also_brings_the_packages_of_a_tool_installation(monkeypatch):
    ran = []

    def run(cmd, **_):
        ran.append(" ".join(map(str, cmd)))
        return subprocess.CompletedProcess(cmd, 0, "main\n", "")
    monkeypatch.setattr(updater.sys, "prefix", "C:/somewhere/else")
    result = updater.run_update(method="git", which_fn=lambda name: name, run_fn=run)
    assert result["ok"] and any("pip install --python" in line and " -e " in line for line in ran)
