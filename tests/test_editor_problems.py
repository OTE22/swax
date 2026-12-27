"""After an edit the model hears what the language servers of the editor find wrong in the file."""

import asyncio

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from test_acp_editor import SAY_OK, Client, home, model_of  # noqa: F401  (home is a fixture)

from swarm.tools.local import _post_edit_syntax_check


@pytest.fixture(autouse=True)
def only_the_editor(monkeypatch):
    from swarm.tools import lsp
    monkeypatch.setenv("SWAX_LSP", "on")
    monkeypatch.setattr(lsp, "find", lambda program: None)


class Editor(Client):
    problems: list = []
    more = 0

    async def __aenter__(self):
        self.asked = []
        await self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {"swax": True, "swaxProblems": True}}})
        return self

    async def call(self, method, params=None):
        self.n += 1
        mine = self.n
        await self.srv.handle_message({"id": mine, "method": method, "params": params or {}})
        while True:
            m = await self.wire.recv_until(lambda m: m.get("id") == mine or m.get("method") == "_swax/problems", 30)
            if not m.get("method"):
                return m
            self.wire.messages.remove(m) if m in self.wire.messages else None
            self.asked.append(m["params"])
            await self.srv.handle_message({"id": m["id"], **self.reply()})

    def reply(self):
        return {"result": {"problems": self.problems, "more": self.more}}


def write(name, content):
    return ModelResponse(parts=[ToolCallPart("write_file", {"file_path": name, "content": content})])


def run(home, kind, *steps):  # noqa: F811
    async def go():
        async with kind(home, model_of(*steps, SAY_OK)) as c:
            await c.new()
            await c.ask()
            history = c.srv.chats[c.sid].session.harness.history
            return c.asked, [p.content for m in history if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart)]
    return asyncio.run(go())


def test_the_model_hears_it(home):  # noqa: F811
    class Finds(Editor):
        problems = [{"line": 2, "kind": "error", "text": "Unindent not expected", "from": "Pylance"}]
        more = 3
    asked, [result] = run(home, Finds, write("a.js", "let x = 1\n"))
    assert asked[0]["path"].endswith("a.js") and asked[0]["since"] > 1_600_000_000_000
    assert "line 2: error: Unindent not expected (Pylance)" in result and "and 3 more" in result


def test_nothing_is_added_when_all_is_well_or_the_editor_fails(home):  # noqa: F811
    class Fails(Editor):
        def reply(self):
            return {"error": {"code": -32603, "message": "no"}}

    class Odd(Editor):
        def reply(self):
            return {"result": {"problems": [{"nothing": 1}]}}
    for kind in (Editor, Fails, Odd):
        _, [result] = run(home, kind, write("a.js", "let x = 1\n"))
        assert "editor finds" not in result, (kind, result)


def test_the_editor_lays_out_the_file(home):  # noqa: F811
    class Tidies(Editor):
        async def __aenter__(self):
            self.asked = []
            await self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {"swax": True, "swaxProblems": True, "swaxTidy": True}}})
            return self

        async def call(self, method, params=None):
            self.n += 1
            mine = self.n
            await self.srv.handle_message({"id": mine, "method": method, "params": params or {}})
            while True:
                m = await self.wire.recv_until(lambda m: m.get("id") == mine or m.get("method") in ("_swax/problems", "_swax/tidy"), 30)
                if not m.get("method"):
                    return m
                self.wire.messages.remove(m) if m in self.wire.messages else None
                self.asked.append(m)
                await self.srv.handle_message({"id": m["id"], "result": {"text": "if (a) {\n  b()\n}\n"} if m["method"] == "_swax/tidy" else {"problems": [], "heard": True}})
    asked, [result] = run(home, Tidies, write("a.js", "if (a) {\nb()\n}\n"))
    assert [m["method"] for m in asked] == ["_swax/tidy", "_swax/problems"] and asked[0]["params"]["lines"] is None and asked[0]["params"]["options"]["tabSize"] == 2
    assert "laid out the file with the formatter of the editor: the indentation of 1 line is right now" in result
    assert next(home.rglob("a.js")).read_text() == "if (a) {\n  b()\n}\n"


def test_a_refused_edit_is_not_looked_at(home):  # noqa: F811
    asked, _ = run(home, Editor, ModelResponse(parts=[ToolCallPart("str_replace", {"path": "none.js", "old": "a", "new": "b"})]))
    assert not asked


@pytest.mark.parametrize("name, text, wrong", [
    ("a.yml", "a:\n  b: 1\n c: 2\n", "YAML"), ("a.yaml", "a: !Ref b\n---\nc: [1, 2]\n", ""), ("chart.yaml", "a: {{ .Values.x }}\n", ""),
    ("a.toml", "[x]\ny = \n", "TOML"), ("a.toml", '[x]\r\ny = """\r\nz"""\r\n', ""), ("a.py", "def f():\nreturn 1\n", "SYNTAX"),
    ("a.py", "if x:\n\ty = 1\n        z = 2\n", "SYNTAX"), ("a.txt", "a:\n  b\n c", ""),
    ("a.py", "def total(a):\n    return summ(a)\n", "line 2: undefined name 'summ'"), ("a.py", "return 1\n", "line 1"),
    ("a.py", "from os import *\nprint(getcwd())\n", ""), ("a.py", "import os\nprint(_('hi'), __file__)\n", ""), ("a.py", "x = 1\0", "SYNTAX")])
def test_indentation_is_checked_without_an_editor_too(tmp_path, name, text, wrong):
    said = _post_edit_syntax_check(tmp_path / name, text)
    assert (wrong in said) if wrong else said == ""
