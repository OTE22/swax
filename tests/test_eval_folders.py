"""Eval cases that are folders: a small app with a fault, checks that use it like a person, and a reference solution."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from rich.console import Console

from swarm.cli import gui
from swarm.evals import runner as R



def writes(id, path, content):
    return {"text": "", "calls": [{"id": id, "name": "write_file", "args": {"file_path": path, "content": content}}]}


STEPS = [writes("c1", "add.py", "def add(a, b):\n    return a + b\n"), {"text": "Repaired add.py.", "calls": []}]


@pytest.fixture
def suite(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    case = tmp_path / "mine" / "adds_wrong"
    for name, text in {"app/add.py": "def add(a, b):\n    return a - b\n", "app/data.txt": "keep me\n", "app/test_add.py": "one\ntwo\n",
                       "check/check.py": "import sys\nsys.path.insert(0, '.')\nfrom add import add\nprint('PASS' if add(2, 3) == 5 else 'FAIL', 'two and three')\nprint('PASS' if add(0, 0) == 0 else 'FAIL', 'nothing')\n"}.items():
        (case / name).parent.mkdir(parents=True, exist_ok=True)
        (case / name).write_text(text, encoding="utf-8")

    def write(**more):
        (case / "case.json").write_text(json.dumps({"prompt": "add is wrong", "git": True, "graders": [
            {"type": "checks", "command": "{python} _swax_check/check.py"}, {"type": "unchanged", "paths": ["data.txt"]}, {"type": "only_added", "paths": ["test_add.py"]},
            {"type": "output_mentions", "any": ["add.py"]}], "offline_script": STEPS, **more}), encoding="utf-8")
        return case.parent
    return write


def run(path, **how):
    return asyncio.run(R.EvalRunner(reports_dir=path.parent / "reports", keep=path.parent / "kept").run_suite(path, offline=True, **how))


def test_a_repaired_app_passes_every_point_and_is_kept(suite):
    report = run(suite(setup="{python} -c \"open('made.txt', 'w').write('x')\""))
    result = report["results"][0]
    assert result["passed"] and len(result["grader_results"]) == 5 and result["score"] == 1
    kept = next((suite().parent / "kept").iterdir())
    assert "a + b" in (kept / "add.py").read_text() and (kept / "made.txt").exists() and "Repaired" in (kept / "_answer.md").read_text()
    assert not (kept / R.CHECKS).exists()                       # the agent never sees the checks


def test_each_point_that_is_wrong_is_named(suite):
    bad = [writes("c1", "data.txt", "gone"), writes("c2", "test_add.py", "two\none\n"), {"text": "All good!", "calls": []}]
    result = run(suite(offline_script=bad))["results"][0]
    wrong = " | ".join(g["detail"] for g in result["grader_results"] if not g["passed"])
    assert not result["passed"] and "two and three" in wrong and "data.txt" in wrong and "test_add.py" in wrong and "answer mentions" in wrong


def test_a_check_that_breaks_off_is_no_success(suite):
    path = suite()
    (path / "adds_wrong" / "check" / "check.py").write_text("print('PASS one')\nraise SystemExit(3)\n", encoding="utf-8")
    assert not run(path)["results"][0]["passed"]


def test_without_the_programs_it_needs_a_case_counts_for_nothing(suite):
    report = run(suite(needs=["no-such-program-here"]))
    assert (report["summary"]["total"], report["summary"]["not_run"], report["summary"]["passed"]) == (0, 1, 0)
    assert "no-such-program-here" in report["results"][0]["error"]


def test_several_runs_say_how_often_a_case_passed(suite, monkeypatch):
    report = run(suite(), trials=2, only=["adds_wrong"])
    row = report["leaderboard"][0]
    assert (row["cases"], row["passed_once"], row["passed_always"], row["by_case"]) == (1, 1, 1, {"adds_wrong": "2/2"})
    row.update(by_case={"adds_wrong": "1/2"}, passed_always=0)
    out = io.StringIO()
    monkeypatch.setattr(gui, "console", Console(file=out, width=160))
    gui.show_eval_report(report)
    assert "0 of 1 cases passed every time" in out.getvalue() and "adds_wrong 1/2" in out.getvalue()
    with pytest.raises(ValueError, match="No case nope"):
        run(suite(), only=["nope"])


def test_a_foreign_suite_shows_the_commands_of_its_checks_first(suite):
    assert "_swax_check/check.py" in R.unknown_suite(suite()) and "rm things" in R.unknown_suite(suite(setup="rm things"))


FAIR = [("web_apps", "one_cent"), ("web_apps", "booked_twice"), ("web_apps", "someone_elses_invoice"), ("any_code", "fails_now_and_then"), ("any_code", "error_that_lies"), ("any_code", "rename_everywhere")]


@pytest.mark.parametrize("name, case", FAIR)
def test_a_case_of_swax_fails_before_and_passes_with_its_solution(name, case, tmp_path):
    """A case nobody can pass, or everybody, says nothing. (All of them: see testing-report.)"""
    c = next(x for x in R.load_suite(name)[1] if x.id == case)
    for solved in (False, True):
        root = tmp_path / str(solved)
        R._put(root, c.setup_files, case)
        assert not c.setup or R._run(c.setup, root, 60).returncode == 0
        if solved:
            R._put(root, R._files_of(R.BUNDLED_SUITES / name / case / "solution"), case)
        R._put(root, {f"{R.CHECKS}/{k}": v for k, v in c.check_files.items()}, case)
        graded = R._checked(next(g for g in c.graders if g["type"] == "checks"), root)
        assert all(g["passed"] for g in graded) is solved, [g for g in graded if not g["passed"]]


def test_an_import_with_one_more_name_is_no_weaker_test(tmp_path):
    from swarm.evals.runner import _kept_lines
    old = 'import { mkdtemp, writeFile } from "node:fs/promises";\nfrom a import b\nassert b == 1\n'
    new = tmp_path / "t.js"
    new.write_text('import { mkdtemp, writeFile, readFile } from "node:fs/promises";\nfrom a import c\n')
    assert _kept_lines(old, new) == ["from a import b", "assert b == 1"]


def test_two_runs_in_the_same_second_get_a_folder_each(tmp_path):
    from swarm.evals.runner import _new_folder
    assert [_new_folder(tmp_path / "kept", "case-120000").name for _ in range(3)] == ["case-120000", "case-120000_2", "case-120000_3"]
