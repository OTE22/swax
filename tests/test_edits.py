"""What swax writes is laid out and checked before anything is run (context/edits.py, tools/lsp.py)."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from swarm import workspace
from swarm.context.edits import Edits, _needs
from swarm.tools import local, lsp

FAKE = Path(__file__).with_name("fake_lsp.py")


@pytest.fixture
def here(tmp_path, monkeypatch):
    """A project, and one server on this computer: the one for TypeScript."""
    monkeypatch.setenv("SWAX_LSP", "on")
    root = tmp_path / "project"
    root.mkdir()
    server = lsp.Server("fake", (sys.executable, str(FAKE)), {".ts": "typescript", ".js": "javascript"})
    monkeypatch.setattr(lsp, "GROUPS", ((server,),))
    monkeypatch.setattr(lsp, "_FORMATTERS", {})
    monkeypatch.setattr(lsp, "_READERS", {})
    with workspace.use(workspace.Workspace(root)):
        yield root
    lsp.stop_all()


def edit(edits, root, tool, **args):
    async def go():
        edits.keep(tool, args, root)
        return await edits.look(tool, args, getattr(local, tool)(**args), root)
    return asyncio.run(go())


GOOD = "function a() {\n  if (x) {\n    y()\n  }\n}\n"
CROOKED = "function a() {\nif (x) {\n        y()\n   }\n}\n"


def test_a_new_file_is_laid_out_and_the_model_told(here):
    said = edit(Edits(), here, "write_file", file_path="a.ts", content=CROOKED)
    assert (here / "a.ts").read_text() == GOOD
    assert "laid out the file with fake: the indentation of 3 lines is right now" in said


def test_more_than_indentation_is_shown():
    assert "+a = 1" in lsp.told("a=1\n", "a = 1\n", "x") and "+" not in lsp.told("if a:\nb\n", "if a:\n  b\n", "x")


def test_the_last_line_break_stays(here):
    assert lsp.lay_out(here, here / "a.ts", None, "a {\nb\n}\n", lambda f, t, lines: ("a {\n  b\n}", "x")) == ("a {\n  b\n}\n", "x")
    assert lsp.lay_out(here, here / "a.ts", None, "a\n", lambda f, t, lines: ("a", "x")) == ("", "")


def test_nothing_is_said_when_all_is_well(here):
    assert edit(Edits(), here, "write_file", file_path="a.ts", content=GOOD) == f"Wrote {len(GOOD)} characters to a.ts"


def test_of_an_old_file_only_the_changed_lines_are_touched(here):
    (here / "a.ts").write_bytes(b"\xef\xbb\xbf" + "// ünï 😀\r\nfunction a() {\r\n  b()\r\n}\r\nfunction c() {\r\n  d()\r\n}\r\n".encode())
    edit(Edits(), here, "str_replace", path="a.ts", old="  d()", new="if (x) {\ne()\n}")
    assert (here / "a.ts").read_bytes().decode() == "\ufeff// ünï 😀\r\nfunction a() {\r\n  b()\r\n}\r\nfunction c() {\r\n  if (x) {\r\n    e()\r\n  }\r\n}\r\n"


def test_a_file_of_its_own_is_laid_out_as_a_whole_each_time(here):
    """The bracket that was missing moves lines the edit did not touch."""
    e = Edits()
    edit(e, here, "write_file", file_path="a.ts", content="class A {\n  b() {\n    c()\n  }\n")
    edit(e, here, "str_replace", path="a.ts", old="    c()\n  }\n", new="    c()\n  }\n  }\n")
    assert (here / "a.ts").read_text() == "class A {\n  b() {\n    c()\n  }\n}\n"


def test_swax_brings_no_style_of_its_own_into_a_project(here, monkeypatch):
    """The files of the project are not as this formatter writes them: then only wrong indentation is repaired."""
    real = lsp.Local._program
    monkeypatch.setattr(lsp, "GROUPS", ())
    monkeypatch.setattr(lsp.Local, "_program", lambda self, file, text: (text.replace("'", '"'), "quotes") if file.suffix == ".ts" else real(self, file, text))
    for n in range(3):
        (here / f"old{n}.ts").write_text("const a = 'one'\nconst b = 'two'\nconst c = 'three'\n")
    edit(Edits(), here, "write_file", file_path="new.ts", content="const x = 'y'\n")
    assert (here / "new.ts").read_text() == "const x = 'y'\n"
    for n in range(3):
        (here / f"old{n}.ts").write_text('const a = "one"\nconst b = "two"\nconst c = "three"\n')
    edit(Edits(), here, "write_file", file_path="new2.ts", content="const x = 'y'\n")
    assert (here / "new2.ts").read_text() == 'const x = "y"\n'


def test_what_swax_wrote_itself_says_nothing_about_the_style(here):
    e = Edits()
    edit(e, here, "write_file", file_path="a.ts", content=GOOD)
    assert e.own == {(here / "a.ts").resolve()}


def test_problems_are_told_and_a_run_is_held_back_once(here):
    e = Edits()
    said = edit(e, here, "write_file", file_path="a.ts", content="BAD\nSTYLE\n")
    assert "line 1: error: '}' expected. (fake)" in said and "Prefer const" not in said
    assert e.hold("bash", {"script": "ls && git status"}) == "" == e.hold("bash", {"script": "npm install"}) == e.hold("grep", {"pattern": "x"})
    first = e.hold("bash", {"script": "cd app && npm test"})
    assert first.startswith("Error: nothing was run") and "a.ts, line 1" in first
    assert e.hold("bash", {"script": "npm test"}) == "", "the model may know better"
    edit(e, here, "write_file", file_path="a.ts", content="ok()\n")
    assert not e.broken and e.hold("run_tests", {}) == ""


def test_a_wrong_type_or_a_package_that_is_not_there_yet_stops_nothing(here):
    e = Edits()
    said = edit(e, here, "write_file", file_path="a.ts", content="TYPE\nMISS\n")
    assert "not assignable" in said and "Cannot find module" in said and e.hold("run_tests", {}) == ""


def test_a_file_that_was_changed_by_something_else_holds_nothing_back(here):
    e = Edits()
    edit(e, here, "write_file", file_path="a.py", content="def f():\nreturn 1\n")
    assert e.broken
    import os
    os.utime(here / "a.py", (1, 1))
    assert e.hold("run_tests", {}) == ""


def test_python_needs_no_server_for_that(here):
    e = Edits()
    edit(e, here, "write_file", file_path="a.py", content="def f():\nreturn 1\n")
    assert "a.py, line 2: error: expected an indented block" in e.hold("bash", {"script": "python main.py"})


def test_a_server_that_dies_is_no_hindrance(here, monkeypatch):
    monkeypatch.setattr(lsp, "GROUPS", ((lsp.Server("dead", (sys.executable, str(FAKE), "--dies"), {".ts": "typescript"}),),))
    assert edit(Edits(), here, "write_file", file_path="a.ts", content=CROOKED).startswith("Wrote")
    assert (here / "a.ts").read_text() == CROOKED


def test_a_server_in_the_project_is_never_started(here):
    name = "sneaky.cmd" if sys.platform == "win32" else "sneaky"
    folder = here / "node_modules" / ".bin"
    folder.mkdir(parents=True)
    (folder / name).write_text("echo")
    (folder / name).chmod(0o755)
    import os
    old = os.environ["PATH"]
    os.environ["PATH"] = str(folder) + os.pathsep + old
    try:
        assert lsp.find("sneaky") is None
    finally:
        os.environ["PATH"] = old


def test_off_means_off(here, monkeypatch):
    monkeypatch.setenv("SWAX_LSP", "off")
    edit(Edits(), here, "write_file", file_path="a.ts", content=CROOKED)
    assert (here / "a.ts").read_text() == CROOKED


def test_the_editor_comes_first_and_the_computer_after_it(here):
    class Editor:
        async def problems(self, file):
            return [lsp.Problem(3, "Expression expected.", True, "ts", "1109")], 2

        async def form(self, file, text, lines, options):
            return text.replace("  ", "    ") if lines is None else None
    e = Edits(editor=Editor())
    said = edit(e, here, "write_file", file_path="a.ts", content=GOOD)
    assert "the formatter of the editor" in said and "The editor finds this" in said and "and 2 more" in said and e.hold("run_tests", {})


@pytest.mark.parametrize("before, after", [
    ('{\n"a": [1, 2],\n      "b": {\n"c": "x { [ // y"\n}\n}\n', '{\n  "a": [1, 2],\n  "b": {\n    "c": "x { [ // y"\n  }\n}\n'),
    ('[{\n"a": 1\n}, {\n"b": 2\n}]\n', '[{\n  "a": 1\n}, {\n  "b": 2\n}]\n'), ('{"a":1}\n', '{"a":1}\n')])
def test_json_keeps_its_lines(before, after):
    assert lsp.json_lines(before, {"tabSize": 2, "insertSpaces": True}, None) == after == lsp.json_lines(after, {"tabSize": 2, "insertSpaces": True}, None)


def test_the_layout_follows_the_project(tmp_path):
    (tmp_path / ".editorconfig").write_text("root = true\n[*]\nindent_size = 2\n[*.{js,ts}]\nindent_style = tab\n[Makefile]\nindent_size = 9\n")
    assert lsp.indentation(tmp_path, tmp_path / "a.ts", "")["insertSpaces"] is False
    assert lsp.indentation(tmp_path, tmp_path / "a.py", "")["tabSize"] == 2
    (tmp_path / ".editorconfig").unlink()
    (tmp_path / "b.css").write_text("a {\n    color: red;\n}\nb {\n    color: red;\n    c: d;\n}\n")
    assert lsp.indentation(tmp_path, tmp_path / "a.css", "")["tabSize"] == 4


@pytest.mark.parametrize("command, file, needs", [
    ("python app.py", "a.py", True), (".venv/Scripts/python.exe -m pytest -q", "a.py", True), ("PORT=1 python3 app.py", "a.py", True), ("python -m pip install x", "a.py", False),
    ("python -c \"print(1)\"", "a.py", False), ("node a.js", "a.py", False), ("cat a.py", "a.py", False), ("cargo fmt", "a.rs", False), ("cargo test", "a.rs", True), ("npm ci", "a.ts", False),
    ("npm run build", "a.ts", True), ("go vet ./...", "a.go", True), ("gcc a.c -o a", "a.c", True), ("./run.sh", "run.sh", True), ("echo python", "a.py", False)])
def test_which_commands_need_the_file(command, file, needs):
    assert _needs(command, Path(file)) is needs


def test_the_lsp_command(here, monkeypatch, capsys, tmp_path):
    from types import SimpleNamespace

    from swarm.cli import app
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(app, "runner", SimpleNamespace(busy=False, harness=SimpleNamespace(workspace=workspace.Workspace(here), ce=SimpleNamespace(edits=Edits()))))
    (here / "a.ts").write_text("x\n")
    app.handle_command("/lsp")
    app.handle_command("/lsp install")
    app.handle_command("/lsp install nonsense")
    out = " ".join(capsys.readouterr().out.split())
    for words in ("typescript, javascript", "✓ fake", "Which one?", "No language server named nonsense"):
        assert words in out, words
    monkeypatch.setenv("SWAX_LSP", "off")
    app.handle_command("/lsp")
    assert "Off: SWAX_LSP=off" in capsys.readouterr().out


def test_a_server_is_installed_into_the_folder_of_swax_only(here, monkeypatch, tmp_path):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(lsp.shutil, "which", lambda name, path=None: "npm" if name == "npm" and path is None else str(tmp_path / "typescript-language-server") if path else None)
    ran = []
    monkeypatch.setattr(lsp.subprocess, "run", lambda step, **how: ran.append((step, how["cwd"])) or lsp.subprocess.CompletedProcess(step, 0, "", ""))
    assert lsp.install("typescript") == "typescript"
    assert "--ignore-scripts" in ran[0][0] and ran[0][1] == tmp_path / "home" / "servers" / "npm"
    with pytest.raises(ValueError, match="rustup component add rust-analyzer"):
        lsp.install("rust-analyzer")


def test_the_user_hears_once_which_server_is_missing(here, monkeypatch):
    heard = []
    monkeypatch.setattr(lsp, "GROUPS", ((lsp.Server("css", ("no-such-program-xyz",), {".css": "css"}, "npm:x"),),))
    e = Edits(tell=heard.append)
    for name in ("a.css", "b.css", "c.txt"):
        edit(e, here, "write_file", file_path=name, content="a {}\n")
    assert heard == ["Nothing on this computer can lay out and check .css files. /lsp install css gets a language server for them."]


def test_the_stand_in_of_rustup_is_no_server(here, monkeypatch, tmp_path):
    fake = tmp_path / ".cargo" / "bin" / "rust-analyzer"
    fake.parent.mkdir(parents=True)
    fake.write_text("")
    monkeypatch.setattr(lsp.shutil, "which", lambda name, path=None: None if path else str(fake))
    monkeypatch.setattr(lsp.Path, "home", lambda: tmp_path)
    assert lsp.find("rust-analyzer") is None
    (tmp_path / ".rustup" / "toolchains" / "stable" / "bin").mkdir(parents=True)
    (tmp_path / ".rustup" / "toolchains" / "stable" / "bin" / "rust-analyzer.exe").write_text("")
    assert lsp.find("rust-analyzer") == str(fake)


# --------------------------------------------- servers that answer something else ---

STRANGE = """import json, re, sys
start, form, told, raw = (json.loads(x) for x in sys.argv[1:5])
def send(m):
    data = json.dumps({"jsonrpc": "2.0", **m}).encode() if isinstance(m, dict) else m.encode()
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(data) + data); sys.stdout.buffer.flush()
while True:
    size = 0
    while (line := sys.stdin.buffer.readline()) not in (b"\\r\\n", b""):
        size = int(line.split(b":")[1]) if line.lower().startswith(b"content-length") else size
    if not size: break
    m = json.loads(sys.stdin.buffer.read(size)); method = m.get("method")
    if method == "initialize": send({"id": m["id"], "result": start})
    elif method in ("textDocument/didOpen", "textDocument/didChange"):
        for r in raw: send(r if isinstance(r, str) else json.dumps({"jsonrpc": "2.0", **r}))
        send({"method": "textDocument/publishDiagnostics", "params": {"uri": m["params"]["textDocument"]["uri"], "diagnostics": told}})
    elif "Formatting" in str(method) or "formatting" in str(method): send({"id": m["id"], "result": form})
"""
CAN = {"capabilities": {"documentFormattingProvider": True}}


@pytest.mark.parametrize("start, form, told, raw", [
    (CAN, [{"newText": "x"}], [{"message": "no range", "severity": 1}], []),
    (CAN, [{"range": {"start": {"line": -5, "character": -1}, "end": {"line": 9999, "character": 9999}}, "newText": None}], [{"range": None, "message": None}], []),
    (CAN, "text", "text", []),
    (CAN, {"a": 1}, {"a": 1}, []),
    (CAN, [None, 5], [None, 5, "x"], []),
    ([], None, None, []),
    ({"capabilities": []}, [], [], []),
    ({"capabilities": {"diagnosticProvider": True, "documentFormattingProvider": True}}, [], [], []),
    (CAN, [], [], ["[]", "5", "null", '"x"']),
    (CAN, [], [], [{"method": "textDocument/publishDiagnostics"}, {"method": "textDocument/publishDiagnostics", "params": {}}, {"id": 5, "method": "workspace/configuration"},
                   {"id": 6, "method": "workspace/configuration", "params": {"items": [None]}}, {"id": 7, "method": "client/registerCapability", "params": {"registrations": None}}]),
    (CAN, [], [], ["{broken"]),
])
def test_a_server_that_answers_nonsense_stops_no_edit(here, monkeypatch, tmp_path, capfd, start, form, told, raw):
    file = tmp_path / "strange.py"
    file.write_text(STRANGE, encoding="utf-8")
    monkeypatch.setattr(lsp, "GROUPS", ((lsp.Server("strange", (sys.executable, str(file), *map(json.dumps, (start, form, told, raw))), {".ts": "typescript"}),),))
    out = edit(Edits(), here, "write_file", file_path="a.ts", content="let a = 1\n")
    assert (here / "a.ts").read_text() == "let a = 1\n" and "Error" not in str(out)
    assert "Traceback" not in capfd.readouterr().err


def test_the_good_part_of_an_answer_is_used(here, monkeypatch, tmp_path):
    file = tmp_path / "strange.py"
    file.write_text(STRANGE, encoding="utf-8")
    good = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "message": "'}' expected.", "severity": 1, "code": 1005}
    monkeypatch.setattr(lsp, "GROUPS", ((lsp.Server("strange", (sys.executable, str(file), *map(json.dumps, (CAN, [], [None, {"message": "x"}, good], ["[]"]))), {".ts": "typescript"}),),))
    [p] = lsp.Local(here).problems(here / "a.ts", "let a = {\n")
    assert p.line == 1 and p.stops(".ts")
