"""Before a turn ends: somebody else reads the change, failing tests and open points are named, edits fit the file's own indentation."""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm import workspace
from swarm.context.proof import Proof
from swarm.context.review import Review
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.tools import local
from swarm.tools.subagent import build_subagent_toolbox
from swarm.workspace import Workspace

OLD = "def take(con, number, user):\n    return con[number]\n\n\ndef drop(con, number, user):\n    del con[number]\n"
NEW = "def take(con, number, user):\n    if con[number].owner != user:\n        raise PermissionError\n    return con[number]\n\n\ndef drop(con, number, user):\n    del con[number]\n"


def run(tmp_path, monkeypatch, report, mode="yolo", new=NEW, prompt="Ben must not see or delete the invoices of Ann"):
    monkeypatch.setenv("SWAX_REVIEW", "on")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / "api.py").write_text(OLD, encoding="utf-8")
    seen = {"questions": [], "told": [], "events": [], "tools": []}

    async def stream(messages, info):
        part = answer(messages, info)
        if isinstance(part, str):
            yield part
        else:
            yield {0: DeltaToolCall(name=part.tool_name, json_args=json.dumps(part.args), tool_call_id=f"c{len(messages)}")}

    def answer(messages, info):
        first = "".join(str(getattr(p, "content", "")) for m in messages for p in m.parts)
        if "The user of a coding agent wrote:" in first:
            seen["questions"].append(first)
            seen["tools"].append({t.name for t in info.function_tools})
            if isinstance(report, Exception):
                raise report
            return report or " "
        seen["told"] = [first]
        calls = [p for m in messages if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, ToolCallPart)]
        if not calls:
            return ToolCallPart("write_file", {"file_path": "api.py", "content": new})
        if len(calls) == 1:
            return ToolCallPart("bash", {"command": "python api.py"})
        return "Done."

    async def go():
        h = Harness(FunctionModel(stream_function=stream), workspace=Workspace(root), permissions=PermissionPolicy(mode=mode, root=root),
                    listener=lambda k, d: seen["events"].append((k, d)))
        async with h:
            return await h.turn(prompt)
    seen["answer"] = asyncio.run(go())
    return seen


def test_what_the_second_look_finds_goes_back_to_the_model(tmp_path, monkeypatch):
    seen = run(tmp_path, monkeypatch, "PROBLEMS\napi.py:8 drop() deletes the invoice of anybody")
    assert len(seen["questions"]) == 1                                  # once a turn, and it is not asked again after the repair
    assert "must not see or delete" in seen["questions"][0] and "+    if con[number].owner != user:" in seen["questions"][0]
    assert seen["told"][0].count("drop() deletes the invoice of anybody") == 1
    assert any(k == "went_on" and "fresh eyes" in d["text"] for k, d in seen["events"])


@pytest.mark.parametrize("report", ["OK", "OK, all three points hold. There are no PROBLEMS", "", "(subagent timed out after 180s with nothing to report.)"])
def test_nothing_found_ends_the_turn(tmp_path, monkeypatch, report):
    seen = run(tmp_path, monkeypatch, report)
    assert len(seen["questions"]) == 1 and seen["answer"] == "Done." and not any("Somebody who" in t for t in seen["told"])


def test_a_review_that_breaks_never_breaks_the_work(tmp_path, monkeypatch):
    seen = run(tmp_path, monkeypatch, RuntimeError("the model is gone"))
    assert seen["answer"] == "Done." and any(k == "went_on" and "could not be read again" in d["text"] for k, d in seen["events"])


def test_a_word_changed_needs_no_second_look(tmp_path, monkeypatch):
    assert not run(tmp_path, monkeypatch, "PROBLEMS\nx", new=OLD.replace("del con[number]", "con.pop(number)"))["questions"]


def test_it_can_be_turned_off(tmp_path, monkeypatch):
    review = Review()
    review.reader, review.before = (lambda q: 1 / 0), {tmp_path / "a.py": "x"}
    monkeypatch.setenv("SWAX_REVIEW", "off")
    assert review.wanted(tmp_path) == ""


def test_the_reviewer_never_edits_and_never_asks_the_user(tmp_path, monkeypatch):
    for commands in (True, False):
        names = set(build_subagent_toolbox("review", commands).sources["subagent_local"].tool_names)
        assert not names & {"write_file", "str_replace", "multi_edit", "delete_path", "task", "write_todos"}
        assert ("bash" in names) == commands


def test_a_short_answer_keeps_the_wish_before_it():
    r = Review()
    r.asked("Export the invoices as CSV, staff only their own. " * 5, new=True)
    r.asked("yes, go on", new=True)
    r.asked("also the birth date", new=False)
    assert len(r.wishes) == 3 and "staff only" in r.wishes[0]
    r.asked("Something entirely different. " * 10, new=True)
    assert len(r.wishes) == 1


# ------------------------------------------------------------------ what the last tests said, and the plan

def saw(p, root, *steps):
    for tool, args, result in steps:
        p.saw(tool, args, result, root)


def edited(root):
    p = Proof()
    p.finished = True
    p.new_turn()
    saw(p, root, ("str_replace", {"path": "a.py"}, "Replaced"))
    return p


def test_tests_that_still_fail_are_named_before_the_end(tmp_path):
    p = edited(tmp_path)
    saw(p, tmp_path, ("bash", {"command": "python -m unittest"}, "FAIL: test_x (tests.T)\nRan 3 tests\nFAILED (failures=1)"))
    assert "FAIL: test_x" in p.open_ends([]) and p.open_ends([]) == ""      # once
    p = edited(tmp_path)
    saw(p, tmp_path, ("run_tests", {}, "[run_tests · FAIL (exit 1)]\n1 failed, 4 passed"), ("str_replace", {"path": "a.py"}, "Replaced"), ("run_tests", {}, "[run_tests · PASS]\n5 passed"))
    assert p.open_ends([]) == ""                                                # they pass by now
    p = Proof()
    p.new_turn()
    saw(p, tmp_path, ("run_tests", {}, "[run_tests · FAIL (exit 1)]\n1 failed"))
    assert p.open_ends([]) == ""                                                # nothing was changed: the user only asked how they are


def test_open_points_of_the_plan(tmp_path):
    p = edited(tmp_path)
    assert p.open_ends(["Look at the page"]) == ""                              # a plan of an earlier turn
    saw(p, tmp_path, ("write_todos", {"todos": []}, "[ ] Look at the page"))
    assert "- Look at the page" in p.open_ends(["Look at the page"])


def test_the_same_tests_again_without_a_change(tmp_path):
    p, bad = edited(tmp_path), "[run_tests · FAIL (exit 1)]\n1 failed, 4 passed in {}s"
    saw(p, tmp_path, ("run_tests", {"target": "t.py"}, bad.format(1.2)))
    assert p.again() == ""
    saw(p, tmp_path, ("read_file", {"file_path": "a.py"}, "x"), ("run_tests", {"target": "t.py"}, bad.format(3.4)))
    assert "nothing was changed since" in p.again() and p.again() == ""
    saw(p, tmp_path, ("str_replace", {"path": "a.py"}, "Replaced"), ("run_tests", {"target": "t.py"}, bad.format(1.1)))
    assert p.again() == ""
    saw(p, tmp_path, ("bash", {"command": "python seed.py"}, "ok"), ("run_tests", {"target": "t.py"}, bad.format(1.1)))
    assert p.again() == ""                                                      # a script may have changed the data


# ------------------------------------------------------------------ edits that are right but for the indentation

def replace(root, name, *args):
    with workspace.use(Workspace(root)):
        return local.str_replace(name, *args)


def test_an_edit_with_other_indentation_fits_the_file(tmp_path):
    (tmp_path / "a.py").write_text("class A:\n    def x(self):\n        if a:\n            return 1\n        return 2\n", encoding="utf-8")
    said = replace(tmp_path, "a.py", "def x(self):\n    if a:\n        return 1\n", "def x(self):\n    if a:\n        for i in b:\n            go()\n        return 1\n")
    assert "own indentation was kept" in said and "SYNTAX" not in said
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "class A:\n    def x(self):\n        if a:\n            for i in b:\n                go()\n            return 1\n        return 2\n"


def test_spaces_for_tabs_and_windows_lines(tmp_path):
    (tmp_path / "a.js").write_bytes(b"function r(x) {\r\n\tif (x) {\r\n\t\treturn 1;\r\n\t}\r\n}\r\n")
    replace(tmp_path, "a.js", "    if (x) {\n        return 1;\n    }", "    if (x) {\n        if (y) {\n            z();\n        }\n    }")
    assert (tmp_path / "a.js").read_bytes() == b"function r(x) {\r\n\tif (x) {\r\n\t\tif (y) {\r\n\t\t\tz();\r\n\t\t}\r\n\t}\r\n}\r\n"


@pytest.mark.parametrize("text, old, new", [
    ("a:\n  if x == 1:\n    go(1)\nb:\n  if x == 1:\n    go(1)\n", "if x == 1:\n  go(1)", "pass"),            # there twice
    ("if a:\n    first(1)\n    second(2)\n", "if a:\n    first(1)\nsecond(2)", "if a:\n    first(1)\nthird(2)"),   # in Python this is something else
    ("x:\n\tcall_me(1)\n\tcall_me(2)\n", "  call_me(1)\n  call_me(2)", "  call_me(1)\n     odd()"),              # no way to know
])
def test_it_does_not_guess(tmp_path, text, old, new):
    (tmp_path / "a.txt").write_text(text, encoding="utf-8")
    assert replace(tmp_path, "a.txt", old, new).startswith("Error:") and (tmp_path / "a.txt").read_text(encoding="utf-8") == text


def test_more_than_one_place_says_where(tmp_path):
    (tmp_path / "a.txt").write_text("go()\nstay()\ngo()\n", encoding="utf-8")
    assert "at lines 1, 3" in replace(tmp_path, "a.txt", "go()", "run()")


def test_code_behind_a_page_is_tried_in_the_page(tmp_path, monkeypatch):
    """Seen in a scenario: two faults were repaired, the server started, all tests passed, and the first page gave 404."""
    monkeypatch.setattr("swarm.tools.browser.find_browser", lambda: "chrome")
    tools = {"open_page", "bash", "run_tests"}
    p = edited(tmp_path)
    saw(p, tmp_path, ("run_tests", {}, "[run_tests \u00b7 PASS]\n5 passed"))
    assert not p.question(tools)                                                # no pages here
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "index.html").write_text("x", encoding="utf-8")
    (tmp_path / "static").mkdir()
    p = edited(tmp_path)
    saw(p, tmp_path, ("run_tests", {}, "[run_tests \u00b7 PASS]\n5 passed"))
    assert not p.question(tools)
    (tmp_path / "static" / "index.html").write_text("x", encoding="utf-8")
    p = edited(tmp_path)
    saw(p, tmp_path, ("run_tests", {}, "[run_tests \u00b7 PASS]\n5 passed"))
    assert "static/index.html" in p.question(tools) and not p.question(tools)
    p = edited(tmp_path)
    saw(p, tmp_path, ("open_page", {"url": "http://127.0.0.1:1"}, "It shows: hello"))
    assert not p.question(tools)
    p = Proof()
    p.new_turn()
    saw(p, tmp_path, ("write_file", {"file_path": "tests/test_a.py"}, "Wrote"), ("run_tests", {}, "5 passed"))
    assert not p.question(tools)


def _expected(tmp_path, name, old, new):
    file = tmp_path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(old, encoding="utf-8")
    review = Review()
    review.reader = lambda question: None
    review.keep("write_file", {"file_path": name}, tmp_path)
    file.write_text(new, encoding="utf-8")
    return review, review.expectations(tmp_path)


T = "import x\n\ndef test_a():\n    assert total(10) == 95\n"


@pytest.mark.parametrize("name, old, new, asks", [
    ("tests/test_app.py", T, T.replace("95", "100"), True),
    ("tests/test_app.py", T, T + "\ndef test_b():\n    assert total(1) == 10\n", False),
    ("tests/test_app.py", T, T.replace("import x", "import x, y").replace("    assert", "        assert"), False),      # moved, or something else
    ("app.py", "assert total > 1\n", "\n", False),
    ("src/cart.spec.ts", "it('adds', () => {\n  expect(sum).toBe(3);\n});\n", "it('adds', () => {\n  expect(sum).toBe(4);\n});\n", True),
    ("src/CartTest.java", "assertEquals(3, sum);\n", "assertEquals(4, sum);\n", True),
    ("latest.py", "assert a\n", "b\n", False),
])
def test_what_an_older_test_expected_is_not_changed_in_silence(tmp_path, name, old, new, asks):
    review, said = _expected(tmp_path, name, old, new)
    assert bool(said) is asks
    if asks:
        assert name in said and old.strip().splitlines()[-1].strip() in said or "expect(sum).toBe(3)" in said
        assert review.expectations(tmp_path) == ""              # once a turn


def test_the_model_is_asked_about_the_test_it_changed(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_app.py").write_text(T, encoding="utf-8")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    told = []

    async def stream(messages, info):
        n = sum(isinstance(p, ToolCallPart) for m in messages if isinstance(m, ModelResponse) for p in m.parts)
        told[:] = ["".join(str(getattr(p, "content", "")) for m in messages for p in m.parts)]
        if n == 0:
            yield {0: DeltaToolCall(name="str_replace", json_args=json.dumps({"path": "tests/test_app.py", "old": "95", "new": "100"}), tool_call_id="c1")}
        elif n == 1:
            yield {0: DeltaToolCall(name="bash", json_args=json.dumps({"command": "python -c 1"}), tool_call_id="c2")}
        else:
            yield "Done."

    async def go():
        async with Harness(FunctionModel(stream_function=stream), workspace=Workspace(root), permissions=PermissionPolicy(mode="yolo", root=root)) as h:
            return await h.turn("ten pieces cost 95, that is wrong")
    assert asyncio.run(go()) == "Done."
    assert "assert total(10) == 95" in told[0] and "ask which of the two holds" in told[0]


def test_a_test_that_goes_along_with_a_rename_is_no_lost_expectation():
    from swarm.context.review import _only_renamed
    old = "assert model.cust_total(rows) == 27"
    assert _only_renamed(old, ["assert model.customer_total(rows) == 27"])
    assert not _only_renamed(old, ["assert model.customer_total(rows) == 26.97"]), "another value"
    assert not _only_renamed("assertTrue(ok(x))", ["assertFalse(ok(x))"]) and not _only_renamed("assert a in b", ["assert a not in b"])
    assert not _only_renamed('assert state(x) == "paid"', ['assert state(x) == "open"']), "what is in quotes is a value"
    assert not _only_renamed("assert f(x) == full", ["assert f(x) == half", "full = 3"]), "the old name is still there: that is another check"
