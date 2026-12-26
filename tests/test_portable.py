"""swax must not depend on the machine or folder it is installed in."""

from __future__ import annotations

import os

from swarm import paths, updater


def _clean(monkeypatch, *names):
    for n in names:
        monkeypatch.delenv(n, raising=False)


def test_load_env_reads_project_env_from_the_current_folder_upward(tmp_path, monkeypatch):
    _clean(monkeypatch, "SWAX_T_PROJECT", "SWAX_T_SHARED", "SWAX_T_GLOBAL")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("SWAX_T_GLOBAL=global\nSWAX_T_SHARED=global\n", encoding="utf-8")
    project = tmp_path / "project"
    (project / "src" / "deep").mkdir(parents=True)
    (project / ".env").write_text("SWAX_T_PROJECT=project\nSWAX_T_SHARED=project\n", encoding="utf-8")
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("SWAX_TRUST", "1")                 # without a yes: tests/test_trust.py
    monkeypatch.chdir(project / "src" / "deep")

    paths.load_env()

    assert os.environ["SWAX_T_PROJECT"] == "project"     # found from a subfolder
    assert os.environ["SWAX_T_GLOBAL"] == "global"       # ~/.swax/.env applies everywhere
    assert os.environ["SWAX_T_SHARED"] == "project"      # the project beats the global file


def test_load_env_never_overrides_real_environment(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SWAX_T_REAL=from-file\n", encoding="utf-8")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("SWAX_T_REAL", "from-shell")
    monkeypatch.chdir(tmp_path)
    paths.load_env()
    assert os.environ["SWAX_T_REAL"] == "from-shell"


def test_load_env_without_any_env_file_is_fine(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "nohome"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("dotenv.find_dotenv", lambda **k: "")   # no .env anywhere above
    paths.load_env()                                            # no error


def test_swax_home_is_per_user_and_overridable(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "x"))
    assert paths.swax_home() == (tmp_path / "x").resolve()
    monkeypatch.delenv("SWAX_HOME")
    assert paths.swax_home().name == ".swax"


def test_version_comes_from_the_installed_distribution():
    from importlib import metadata
    assert updater.package_version() == metadata.version("swax")


def test_glob_fallback_matches_full_match_semantics():
    """Python < 3.13 has no PurePath.full_match; the glob tool's fallback must behave the same."""
    import itertools
    from pathlib import PurePosixPath
    from swarm.tools.search import _glob_regex

    expected = {
        ("*.py", "a.py"): True, ("*.py", "a/b.py"): False, ("**/*.py", "a.py"): True,
        ("**/*.py", "swarm/a/b/c.py"): True, ("swarm/**/*.py", "swarm/x.py"): True,
        ("a/**/b", "a/b"): True, ("a/**/b", "a/x/y/b"): True, ("[!a].py", "a.py"): False,
        ("?.py", "ab.py"): False, ("**/test_*.py", "tests/test_a.py"): True,
    }
    for (pattern, path), want in expected.items():
        assert (_glob_regex(pattern).fullmatch(path) is not None) is want, (pattern, path)

    native = getattr(PurePosixPath, "full_match", None)
    if native is not None:                                # 3.13+: compare against the real thing
        pats = ["*.py", "**/*.py", "a/**", "**", "a/*/c.py", "[ab].py", "**/*", "x/**/**/y", "a/**/*.txt"]
        paths = ["a.py", "ab.py", "a/b.py", "a", "a/b/c.py", "a/r/q.txt", "x/1/2/y", "q.txt"]
        for p, s in itertools.product(pats, paths):
            assert native(PurePosixPath(s), p) == (_glob_regex(p).fullmatch(s) is not None), (p, s)


def test_npm_and_python_packages_share_name_and_version():
    import json
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    py = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert pkg["name"] == "@ote22/swax" and pkg["publishConfig"]["access"] == "public"
    assert pkg["version"] == py["version"]
    assert pkg["bin"]["swax"] == "bin/swax.js"


def test_npm_install_is_detected_for_update(tmp_path):
    root = tmp_path / "lib" / "node_modules" / "@ote22" / "swax"
    root.mkdir(parents=True)
    assert updater.detect_install_method(root, which_fn=lambda n: "/usr/bin/" + n) == "npm"
