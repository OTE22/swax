"""Ids that a page's scripts ask for and the page does not have (swarm/tools/page_ids.py)."""

from __future__ import annotations

import pytest

from swarm import workspace
from swarm.tools import local
from swarm.tools.page_ids import missing
from swarm.workspace import Workspace

PAGE = '<body><form id="form-user"><input id=u-name></form><script src="app.js"></script><script src="more.js?v=2"></script></body>'


def site(tmp_path, page=PAGE, **scripts):
    (tmp_path / "index.html").write_text(page, encoding="utf-8")
    for name, code in {"app": "", "more": "", **scripts}.items():
        (tmp_path / f"{name}.js").write_text(code, encoding="utf-8")
    return tmp_path


def test_a_button_whose_form_was_never_written(tmp_path):
    """Seen in a real job: "New absence" and "Add to waiting list" did nothing, 77 tests of the server passed, and it was called finished."""
    folder = site(tmp_path, app="function $id(id) { return document.getElementById(id); }",
                  more='function open() { $id("form-absence").reset(); $id("u-name").value = ""; document.querySelector("#ab-from").focus(); }')
    for name, who in (("more.js", "more.js asks"), ("index.html", "The scripts of this page ask")):
        told = missing(folder / name)
        assert who in told and "ab-from, form-absence." in told and "u-name" not in told
    assert missing(folder / "app.js") == ""                     # nothing wrong in this one


@pytest.mark.parametrize("code", [
    'document.getElementById("form-user").reset()', 'document.getElementById("maybe")?.focus()', 'document.getElementById("panel-" + name)', "document.getElementById(`tab-${x}`)",
    '// document.getElementById("old")\n/* getElementById("older") */', 'const d = document.createElement("div"); d.id = "made"; document.getElementById("made")',
    'box.innerHTML = `<p id="made"></p>`; document.getElementById("made")', 'el("div", { id: "made" }); document.getElementById("made")',
    'd.setAttribute("id", "made"); document.getElementById("made")', 'd.id = "row-" + n; document.getElementById("row-1")', "d.id = `row-${n}`; document.getElementById('row-1')",
    'box.innerHTML = `<p id="row-${n}"></p>`; document.getElementById("row-1")', 'import { x } from "./x.js";\ndocument.getElementById("there")', 'cache.getElementById2("x")'])
def test_nothing_is_said_when_it_is_right_or_not_sure(tmp_path, code):
    folder = site(tmp_path, more=code)
    assert missing(folder / "more.js") == "" == missing(folder / "index.html")


@pytest.mark.parametrize("page", [
    PAGE.replace("<body>", "<body>{{ form }}"), PAGE.replace("<body>", "<body>{% block x %}"), PAGE.replace('src="app.js"', 'src="not-there.js"'), "<body>no script</body>"])
def test_templates_and_pages_that_are_not_complete_are_left_alone(tmp_path, page):
    folder = site(tmp_path, page, more='document.getElementById("nope")')
    assert missing(folder / "more.js") == "" == missing(folder / "index.html")


def test_a_script_for_two_pages_and_a_folder_for_scripts(tmp_path):
    folder = site(tmp_path, more='document.getElementById("only-in-b"); document.getElementById("in-none")')
    (folder / "b.html").write_text(PAGE.replace("form-user", "only-in-b"), encoding="utf-8")
    told = missing(folder / "more.js")
    assert "index.html" in told and "b.html" in told and "in-none." in told and "only-in-b" not in told
    (folder / "js").mkdir()
    (folder / "js" / "x.js").write_text('document.getElementById("gone")')
    (folder / "c.html").write_text('<script src="/js/x.js"></script><script src="https://cdn.example.com/lib.js"></script>')
    assert "gone" in missing(folder / "js" / "x.js")


def test_the_edit_tools_say_it(tmp_path):
    folder = site(tmp_path)
    with workspace.use(Workspace(tmp_path)):
        assert "nope" in local.write_file(str(folder / "app.js"), 'document.getElementById("nope").click()')
        fixed = local.str_replace(str(folder / "index.html"), "<body>", '<body><b id="nope"></b>')
    assert "Replaced" in fixed and "⚠" not in fixed
