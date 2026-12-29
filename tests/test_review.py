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


def run(tmp_path, monkeypatch, report, mode="yolo", new=NEW, prompt="Ben must not see or delete the invoices of Ann", prompter=None):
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
            if callable(report):
                return report(messages)
            return report or " "
        seen["told"] = [first]
        calls = [p for m in messages if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, ToolCallPart)]
        if not calls:
            return ToolCallPart("write_file", {"file_path": "api.py", "content": new})
        if len(calls) == 1:
            return ToolCallPart("bash", {"command": "python api.py"})
        return "Done."

    async def go():
        h = Harness(FunctionModel(stream_function=stream), workspace=Workspace(root), permissions=PermissionPolicy(mode=mode, root=root, prompter=prompter),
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
    assert len(seen["questions"]) == (2 if report[:2] == "OK" else 1) and seen["answer"] == "Done." and not any("Somebody who" in t for t in seen["told"])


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


def test_the_check_that_nobody_asked_for_asks_nobody(tmp_path, monkeypatch):
    from swarm.security.permissions import PermissionDecision

    class Person:
        asked = []

        async def ask_permission(self, req):
            self.asked.append((req.tool, req.assessment.target))
            return PermissionDecision(action="allow_once")

    heard = []

    def look_elsewhere(messages):
        back = [str(p.content) for m in messages for p in m.parts if getattr(p, "tool_name", "") == "read_file" and hasattr(p, "content")]
        heard.extend(back)
        return "OK. I read api.py and the change does what was asked." if back else ToolCallPart("read_file", {"file_path": str(tmp_path / "pro j" / "api.py")})
    seen = run(tmp_path, monkeypatch, look_elsewhere, mode="auto-edit", prompter=Person())
    assert seen["answer"] == "Done." and [t for t, _ in Person.asked] == ["bash"], "only the command of the turn itself"
    assert heard and "nobody can be asked" in heard[0]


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


def changed(root, files, edits):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    r = Review()
    r.reader = lambda q: None
    r.asked("Repair it", new=True)
    for name, text in edits.items():
        r.keep("write_file", {"file_path": name}, root)
        (root / name).write_text(text, encoding="utf-8")
    return r.wanted(root)


def test_the_reader_sees_the_sister_function_and_the_file_that_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_REVIEW", "on")
    count = "\n" * 12 + "def count(text):\n    return {t: 1 for t in set(text.split())}\n"
    shown = changed(tmp_path / "a", {"tags.py": "def tags(text):\n    return list(set(text.split()))\n" + count},
                    {"tags.py": "def tags(text):\n    seen = dict.fromkeys(text.split())\n    return list(seen)\n" + count})
    assert "def count(text)" in shown and "Not changed, but used" not in shown

    store = "export async function load(file) {\n  try { return read(file) } catch { return [] }\n}\n"
    shown = changed(tmp_path / "b", {"src/store.js": store, "src/other.js": "let secretly = 1\n", "src/import.js": "import { add } from './store.js'\nrows.forEach(add)\n"},
                    {"src/import.js": "import { add } from './store.js'\nfor (const r of rows) {\n  await add(r)\n}\n"})
    assert "used by the changed code: src/store.js" in shown and "catch { return [] }" in shown and "secretly" not in shown


@pytest.mark.parametrize("line, told", [
    ('con.execute("DELETE FROM bookings WHERE id NOT IN (SELECT MIN(id) FROM bookings)")', True), ("await prisma.booking.deleteMany({})", True), ("shutil.rmtree(folder)", True),
    ('con.execute("SELECT id FROM bookings")', False), ("deleted = True", False),
])
def test_code_that_deletes_what_is_stored_is_pointed_out(tmp_path, monkeypatch, line, told):
    monkeypatch.setenv("SWAX_REVIEW", "on")
    shown = changed(tmp_path, {"db.py": "def start():\n    pass\n"}, {"db.py": f"def start():\n    x = 1\n    {line}\n"})
    assert ("deletes something stored" in shown) == told
    again = changed(tmp_path / "t", {"tests/test_db.py": "x = 1\n"}, {"tests/test_db.py": f"x = 2\ny = 3\n{line}\n"})
    assert "deletes something stored" not in again, "a test cleans up behind itself"


@pytest.mark.parametrize("report, has, not_has", [
    ('ASKED\n"rows are missing" -> import.js:7\n"once the whole stock was gone" -> MISSING\nSAME\nno await: add -> fine\nOK', ["once the whole stock was gone"], ["rows are missing"]),
    ("ASKED\nx -> a.py:1\nSAME\nset order: tags → fine\nset order: count → **SAME FAULT**\nPROBLEMS\na.py:9 count gives another order", ["count → **SAME FAULT**", "a.py:9"], ["tags"]),
    ("ASKED\nx -> a.py:1\nSAME\nnone\n**OK**", [], []), ("## PROBLEMS\n- a.py:1 wrong", ["a.py:1 wrong"], []),
])
def test_what_the_reader_lists_as_missing_counts_even_when_it_ends_with_ok(report, has, not_has):
    async def reader(question):
        assert "ASKED" in question and "SAME" in question
        return report
    r = Review()
    r.reader, r.wishes = reader, ["Rows are missing. Once the whole stock was gone."]
    told = asyncio.run(r.look("+ x"))
    assert bool(told) == bool(has) and all(w in told for w in has) and not any(w in told for w in not_has) and r.report == report


@pytest.mark.parametrize("answers, asked, told", [
    (["PROBLEMS\n\nPROBLEMS", "ASKED\nx -> a.py:1\nPROBLEMS\na.py:4 wrong"], 2, "a.py:4 wrong"), (["OK", "ASKED\nrows -> MISSING\nOK"], 2, "rows -> MISSING"),
    (["OK", "OK"], 2, ""), ([""], 1, ""), (["ASKED\nevery row is there -> import.js:7\nSAME\nnot awaited: add -> fine\nOK"], 1, ""), (["PROBLEMS: a.py:1 wrong"], 1, "a.py:1 wrong"),
    (["ASKED\nx -> a.py:1\nSAME\ncount -> fine\nPROBLEMS\nOK", "ASKED\nx -> a.py:1\nPROBLEMS\na.py:9 the order"], 2, "a.py:9 the order"),       # both at once: which one?
])
def test_an_answer_without_a_word_of_what_was_checked_is_asked_again_once(answers, asked, told):
    questions, left = [], list(answers)

    async def reader(question):
        questions.append(question)
        return left.pop(0)
    r = Review()
    r.reader, r.wishes = reader, ["Rows are missing."]
    said = asyncio.run(r.look("+ x"))
    assert len(questions) == asked and told in said and bool(said) == bool(told) and "reports:\n\nPROBLEMS" not in said


@pytest.mark.parametrize("name, code, seen", [
    ("a.js", "try { return JSON.parse(x) } catch { return [] }", True), ("a.js", "try {\n  a()\n} catch (e) {\n  // ignore\n}", True), ("a.js", "read(f).catch(() => ({}))", True),
    ("a.js", "try { a() } catch (e) { throw new Error('no', { cause: e }) }", False), ("a.py", "try:\n    a()\nexcept OSError:\n    return []", True),
    ("a.py", "try:\n    a()\nexcept Exception:  # never mind\n    pass", True), ("a.py", "try:\n    a()\nexcept OSError as e:\n    raise Broken from e", False),
    ("a.py", "try:\n    a()\nexcept OSError:\n    return retry(a)", False), ("a.rs", "let x = read(p).unwrap_or_default();", True), ("a.cs", "try { A(); } catch (Exception) { return null; }", True),
    ("a.rb", "begin\n  a\nrescue StandardError\n  nil\nend", True),
])
def test_an_error_that_turns_into_nothing_is_pointed_out(tmp_path, monkeypatch, name, code, seen):
    monkeypatch.setenv("SWAX_REVIEW", "on")
    shown = changed(tmp_path, {name: "one\n" + code + "\n"}, {name: "two\nthree\n" + code + "\n"})
    assert ("an error is swallowed" in shown) == seen


@pytest.mark.parametrize("name, was, now, line", [
    ("a.py", "return list({t for t in x})", "return sorted(x)", "for n in set(names):"), ("a.py", "return list(set(x))", "return sorted(x)", "for f in os.listdir(p):"),
    ("a.go.java", "var m = new HashMap<String, Integer>();", "var m = new TreeMap<String, Integer>();", "for (var x : new HashSet<>(names)) out.add(x);"),
    ("a.rs", "let m = HashMap::new();", "let m = BTreeMap::new();", "let s: HashSet<_> = names.collect::<HashSet<_>>();"), ("a.js", "for (const f of readdirSync(p)) {}", "f()", "const all = await readdir(p)"),
])
def test_other_things_without_a_fixed_order_are_pointed_out(tmp_path, monkeypatch, name, was, now, line):
    """The test that failed now and then was repaired, the function under it had the same set in it and was called fine."""
    monkeypatch.setenv("SWAX_REVIEW", "on")
    shown = changed(tmp_path / "a", {name: f"{was}\none\n{line}\n"}, {name: f"{now}\ntwo\n{line}\n"})
    assert "no fixed order" in shown and f"{name}:3: {line}" in shown
    for before, after in ((f"{was}\none\n", f"{now}\ntwo\n"), (f"a\nb\n{line}\n", f"c\nd\n{line}\n"), (f"{was}\none\nseen = set()\n", f"{now}\ntwo\nseen = set()\n")):
        assert "no fixed order" not in changed(tmp_path / str(len(before) + len(after)), {name: before}, {name: after})


@pytest.mark.parametrize("name, was, now, told", [
    ("db.py", "CREATE TABLE IF NOT EXISTS b (id INT);", "CREATE TABLE IF NOT EXISTS b (id INT, UNIQUE(room, hour));", True),
    ("db.py", "Base = 1", "Base.metadata.create_all(engine)", True), ("Db.cs", "x();", "db.Database.EnsureCreated();", True),
    ("db.py", "CREATE TABLE IF NOT EXISTS b (id INT);", "CREATE TABLE IF NOT EXISTS b (id INT, n INT);\nALTER TABLE b ADD COLUMN n INT;", False),
    ("db.py", "CREATE TABLE IF NOT EXISTS b (id INT);\nx = 1", "CREATE TABLE IF NOT EXISTS b (id INT);\nx = 2\ny = 3", False),
])
def test_a_rule_that_never_reaches_the_database_in_use_is_pointed_out(tmp_path, monkeypatch, name, was, now, told):
    """UNIQUE was added to CREATE TABLE IF NOT EXISTS. The shop's real database had the table already, and went on taking double bookings."""
    monkeypatch.setenv("SWAX_REVIEW", "on")
    assert ("keeps the old one" in changed(tmp_path, {name: was + "\n"}, {name: "import a\n" + now + "\n"})) == told
    assert "keeps the old one" not in changed(tmp_path / "new", {"other.py": "x = 1\n"}, {"other.py": "x = 2\ny = 3\n"})
