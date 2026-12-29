"""open_page (a real hidden browser), and the question before the model says that it is finished."""

from __future__ import annotations

import asyncio
import http.server
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic_ai.messages import RetryFeedbackPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm import workspace
from swarm.context.proof import Proof
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy, assess_tool
from swarm.security.sandbox import Sandbox
from swarm.tools import browser
from swarm.tools.browser import address, find_browser, open_page
from swarm.tools.local import _ports
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

PAGE = """<!doctype html><title>Desk</title>
<label>Name <input id="name"></label><label>Day <input type="date" id="day"></label>
<label>Room <select id="room"><option value="1">North</option><option value="2">South</option></select></label>
<label>Sure <input type="checkbox" id="sure"></label>
<button id="save">Save</button><button id="dead">New absence</button><button id="bad">Broken</button>
<form id="f"><input name="reason" value="Flu"><button>Send it</button></form><button id="gone">Get</button><button disabled>Later</button><button id="ask">Ask</button><button id="out">Leave</button>
<div style="position:relative;width:120px"><button id="covered">Covered</button><div id="veil" style="position:absolute;inset:0"></div></div>
<p id="said"></p>
<script>
const $ = (id) => document.getElementById(id);
$('save').onclick = () => { $('said').textContent = `Saved ${$('name').value} ${$('day').value} ${$('room').value} ${$('sure').checked}`; };
$('bad').onclick = () => { $('nothere').showModal(); };
$('gone').onclick = async () => { const r = await fetch('/none'); $('said').textContent = 'answer ' + r.status; };
$('ask').onclick = () => { $('said').textContent = confirm('Delete it?') ? 'yes' : 'no'; };
$('out').onclick = () => { location.href = 'http://example.com/x'; };
</script>"""

needs_browser = pytest.mark.skipif(not find_browser(), reason="no browser of the Chromium family here")


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / "index.html").write_text(PAGE, encoding="utf-8")
    return Workspace(root)


@pytest.fixture
def site(proj):
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a):
            super().__init__(*a, directory=str(proj.root))

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    server.server_close()


def look(ws, *args, **kw):
    with workspace.use(ws):
        return open_page(*args, **kw)


@needs_browser
def test_a_form_is_filled_in_and_sent(proj, site):
    out = look(proj, site, ['type "Name" = Ann Example', 'type "day" = 2027-03-15', 'type "#room" = South', 'click "Sure"', 'click "Save"',
                            'expect "saved ann example 2027-03-15 2 true"'])
    assert out.count("-> ok") == 6 and "ok, new on the page: Saved Ann" in out and "Saved Ann Example 2027-03-15 2 true" in out and "⚠" not in out
    picture = Path(out.rsplit("Picture: ", 1)[1].strip())
    assert picture.read_bytes()[:2] == b"\xff\xd8" and picture.is_relative_to(proj.root)


@needs_browser
def test_what_does_not_work_is_named(proj, site):
    out = look(proj, site, ['click "New absence"', 'click "Broken"', 'click "Get"', 'click "Ask"', 'click "Leave"'])
    lines = out.splitlines()
    assert lines[1].endswith("⚠ nothing on the page changed")
    assert "caused an error" in lines[2] and "TypeError" in lines[2]
    assert "sent GET /none -> 404" in out and "confirm: Delete it?" in out
    assert re.search(r"wanted to leave this computer for https?://example\.com/x", out)


@needs_browser
def test_it_waits_for_what_is_still_coming_like_a_person(proj, site):
    """Seen in the clinic app: a search waits for a pause in typing, the click came too early, and the model "repaired" the app."""
    (proj.root / "search.html").write_text("""<label for=q>Patient</label><input id=q><div id=list></div><button>Dead</button><p id=out></p><script>
let t; q.oninput = () => { clearTimeout(t); t = setTimeout(() => { const b = document.createElement('button'); b.textContent = 'Ann - 555'; b.onclick = () => setTimeout(() => out.textContent = 'Chosen', 700); list.append(b) }, 900) }
</script>""", encoding="utf-8")
    out = look(proj, site + "search.html", ['type "Patient" = Ann', 'click "Ann - 555"', 'expect "Chosen"', 'click "Dead"', 'click "Nobody"'])
    lines = out.splitlines()
    assert "FAILED" not in "".join(lines[1:4]) and lines[4].endswith("nothing on the page changed") and "nothing to click has this name" in lines[5]


@needs_browser
def test_a_form_without_its_script_is_not_called_saved(proj, site):
    out = look(proj, site, ['click "Send it"'])
    assert "-> ⚠ the browser itself sent the form" in out and "reason=Flu" in out


FAILS = [
    ('click "Covered"', "#veil lies over it"), ('click "Later"', "disabled"), ('click "Nowhere"', "nothing to click"), ('type "Nope" = 1', "no field"),
    ('type "Room" = West', "North | South"), ('type "Day" = 15.3.2027', "did not take"), ('expect "Paid"', "does not show"), ('dance', "a step is one of")]


@needs_browser
def test_a_button_that_sends_the_form_by_mistake(proj, site):
    page = """<title>Wait</title><form id="f"><input name="who"><button%s id="pick">Demo Patient</button><button type="submit">Save</button></form><p id="said"></p>
<script>document.getElementById('f').onsubmit = async (e) => { e.preventDefault(); const r = await fetch('/api/waiting', { method: 'POST' }); document.getElementById('said').textContent = 'answer ' + r.status; };
document.getElementById('pick').onclick = () => { document.getElementById('said').textContent = 'chosen'; };</script>"""
    (proj.root / "wait.html").write_text(page % "", encoding="utf-8")
    (proj.root / "right.html").write_text(page % ' type="button"', encoding="utf-8")
    with ThreadPoolExecutor(2) as pool:
        wrong, right = pool.map(lambda name: look(proj, site + name, ['click "Demo Patient"', 'click "Save"']), ("wait.html", "right.html"))
    assert re.search(r'1\. click "Demo Patient" -> ⚠ this button has no type="button", so pressing it also sent the form around it \(POST /api/waiting -> 501\)', wrong)
    assert re.search(r'2\. click "Save" -> ok', wrong)                  # the button that is there for it
    assert re.search(r'1\. click "Demo Patient" -> ok', right) and "no type=" not in right


def test_the_port_file_of_the_browser_is_read_again_while_it_is_written(tmp_path, monkeypatch):
    from swarm.tools import browser
    file = tmp_path / "DevToolsActivePort"
    assert browser._port(file) == ""
    file.write_text("5123")                             # the second line is not there yet
    assert browser._port(file) == ""
    file.write_text("51234\n/devtools/browser/x")
    assert browser._port(file) == "51234"

    def locked(*_, **__):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(type(file), "read_text", locked)
    assert browser._port(file) == ""


@needs_browser
def test_a_step_that_fails_stops_the_rest(proj):
    with ThreadPoolExecutor(4) as pool:         # also: several looks at the same time don't disturb each other
        for (step, why), out in zip(FAILS, pool.map(lambda f: look(proj, "index.html", [f[0], 'click "Save"']), FAILS)):
            assert "FAILED" in out and why in out and "the other 1 steps were not done" in out, (step, out)


@needs_browser
def test_a_server_that_is_off(proj):
    assert "Is the server running?" in look(proj, "http://127.0.0.1:9437")


@needs_browser
def test_nothing_is_left_behind(proj, monkeypatch, tmp_path):
    monkeypatch.setattr(browser.tempfile, "tempdir", str(tmp_path))
    look(proj, "index.html")
    assert not list(tmp_path.glob("swax-browser-*"))


def test_steps_written_as_one_text_are_taken_apart():
    from swarm.tools import toolbox
    tool = toolbox.FunctionToolset([toolbox.open_page]).tools["open_page"]
    read = lambda steps: tool.function_schema.validator.validate_python({"url": "x.html", "steps": steps})["steps"]      # noqa: E731
    assert read('type "User" = a | press Enter | click "Save"') == ['type "User" = a', "press Enter", 'click "Save"'] == read(['type "User" = a', "press Enter", 'click "Save"'])
    assert read(None) is None and "array" in str(tool.function_schema.json_schema["properties"]["steps"])


def test_only_pages_of_this_computer_and_project(proj, monkeypatch):
    with workspace.use(proj):
        assert address("localhost:8000/x") == "http://localhost:8000/x"
        assert address("index.html").startswith("file://")
        (proj.root.parent / "other.html").write_text("x")
        for bad in ("https://example.com", "http://127.0.0.1.example.com/", "http://169.254.169.254/", "../other.html", "file:///etc/passwd", "swax.toml", "none.html", ""):
            with pytest.raises(ValueError):
                address(bad)
    monkeypatch.setattr(browser, "find_browser", lambda: "")
    assert "was not tried in a browser" in look(proj, "index.html")


def test_the_user_is_asked_and_the_rule_is_for_this_address(proj):
    a = assess_tool("open_page", {"url": "http://127.0.0.1:8010/users", "steps": ['click "Delete"']}, proj.root)
    assert a.category == "exec" and 'click "Delete"' in a.target and a.suggested_rule == "open_page:http://127.0.0.1:8010*"


# ------------------------------------------------------------- before it says finished ---

def edits(proof, root, *names):
    for name in names:
        proof.saw("write_file", {"file_path": name}, f"Wrote {name}", root)


ALL = {"bash", "run_tests", "open_page"}


def test_a_page_that_did_not_work_is_not_finished(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "find_browser", lambda: "chrome")
    p = Proof()
    edits(p, tmp_path, "a.html")
    p.saw("open_page", {"url": "x"}, "http://x\n1. click \"Save\" -> ⚠ nothing on the page changed\nIt shows:\n⚠ a sign of the app itself", tmp_path)
    say = p.question(ALL)
    assert "nothing on the page changed" in say and "sign of the app" not in say and "never write that it works" in say
    assert not p.question(ALL)
    p.new_turn()
    p.saw("open_page", {"url": "x"}, "http://x\n1. click \"Save\" -> FAILED: x", tmp_path)
    p.saw("open_page", {"url": "x"}, "http://x\n1. click \"Save\" -> ok", tmp_path)
    assert not p.question(ALL)


def test_what_counts_as_tried(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "find_browser", lambda: "chrome")
    p = Proof()
    edits(p, tmp_path, "notes.md")
    assert not p.question(ALL)
    edits(p, tmp_path, "main.py")
    p.saw("bash", {"command": "cat main.py && git status"}, "x", tmp_path)
    p.saw("bash", {"command": "python main.py"}, "[Permission denied: no]", tmp_path)
    assert "main.py" in p.question(ALL) and not p.question(ALL)         # once a turn
    p.new_turn()
    edits(p, tmp_path, "main.py")
    p.saw("bash", {"command": "cd x && python main.py | tail -3"}, "x", tmp_path)
    assert not p.question(ALL)
    p.new_turn()
    edits(p, tmp_path, "cli.js")                                        # no page loads it
    p.saw("bash", {"command": "node cli.js"}, "x", tmp_path)
    assert not p.question(ALL)
    p.new_turn()
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "index.html").write_text('<script src="/static/app.js"></script>')
    edits(p, tmp_path, "static/app.js")                                 # tests are not enough for a page
    p.saw("run_tests", {}, "3 passed", tmp_path)
    assert "open_page" in p.question(ALL)
    p.new_turn()
    edits(p, tmp_path, "static/app.js")
    p.saw("open_page", {"url": "x"}, "Error: no", tmp_path)
    assert p.question(ALL)
    p.new_turn()
    edits(p, tmp_path, "static/app.js")
    p.saw("open_page", {"url": "x"}, "it shows", tmp_path)
    assert not p.question(ALL)
    p.new_turn()
    edits(p, tmp_path, "static/index.html")
    assert not p.question(set())
    monkeypatch.setattr(browser, "find_browser", lambda: "")
    assert "nothing was run" in p.question(ALL)


def test_a_wish_is_not_taken_out_for_an_old_test(tmp_path):
    """Seen in the clinic app: the wish was built, an old test failed, the wish was taken out again, and nobody was asked."""
    red, run = "FAILED tests/test_old.py::test_x - assert 409 == 200\n1 failed, 76 passed in 3s", {"command": "uv run pytest | tail"}
    p = Proof()
    p.saw("bash", run, red, tmp_path)                                   # it was red before anything was changed
    assert not p.failing("ask_user") and not p.question(ALL)
    edits(p, tmp_path, "main.py")
    p.saw("bash", run, "77 passed, 0 failed", tmp_path)
    assert not p.failing("ask_user")
    p.saw("bash", run, red, tmp_path)
    note = p.failing("ask_user")
    assert "ask the user now with ask_user" in note and "don't take the wish out" in note and not p.failing("ask_user")
    edits(p, tmp_path, "main.py")
    p.saw("bash", run, "77 passed", tmp_path)                           # green again: how?
    say = p.question(ALL | {"ask_user"})
    assert "point by point" in say and "ask_user" in say and not p.question(ALL | {"ask_user"})
    p.new_turn()                                                        # stopped in the middle: the next message goes on with it
    p.saw("bash", run, red, tmp_path)
    assert p.failing("ask_user")
    p.finished = True
    p.new_turn()
    p.saw("bash", run, red, tmp_path)
    assert not p.failing("ask_user")
    edits(p, tmp_path, "main.py")
    p.saw("run_tests", {}, red, tmp_path)
    assert "name it in your answer" in p.failing("")                    # nobody to ask
    p.new_turn()
    edits(p, tmp_path, "main.py")
    p.saw("bash_status", {"task_id": "bg-1"}, "[bg-1] exited (code 1)\n" + red, tmp_path)
    assert p.failing("ask_user")
    p.saw("ask_user", {"question": "which?"}, "The user chose: 409", tmp_path)
    assert "point by point" not in p.question(ALL)
    for text, fails in (("--- FAIL: TestX", True), ("Tests: 2 failed, 3 passed", True), ("not ok 3 - x", True), ("# fail 2", True), ("0 failed", False),
                        ("OK (failures=2)", True), ("\u2139 fail 0", False), ("all good", False)):
        p.finished = True
        p.new_turn()
        edits(p, tmp_path, "main.py")
        p.saw("run_tests", {}, text, tmp_path)
        assert bool(p.failing("ask_user")) is fails, text


@pytest.mark.parametrize("tries", [False, True])
def test_the_model_is_asked_before_it_finishes(proj, monkeypatch, tries):
    monkeypatch.setattr(browser, "find_browser", lambda: "chrome")
    monkeypatch.setattr(browser, "open_page", lambda url, steps, width: "It shows: hello")
    call = lambda name, args, id: {0: DeltaToolCall(name=name, json_args=args, tool_call_id=id)}      # noqa: E731
    write = call("write_file", '{"file_path": "page.html", "content": "<p>hello</p>"}', "1")
    see = call("open_page", '{"url": "page.html"}', "2")
    answers = [[write], *([[see]] if tries else [["Finished."], [see]]), ["Tried it, it shows hello."]]
    seen, events = [], []

    async def stream(messages, info):
        seen.append(messages)
        for piece in answers[len(seen) - 1]:
            yield piece

    async def main():
        async with Harness(FunctionModel(stream_function=stream), workspace=proj, toolbox=Toolbox(mcp_config=None, enable_mcp=False), prompt="x",
                           permissions=PermissionPolicy(mode="yolo", root=proj.root), listener=lambda kind, data: events.append((kind, data))) as h:
            return await h.turn("make a page"), h.history
    result, history = asyncio.run(main())
    assert len(seen) == len(answers) and "Tried it" in str(result)
    asked = [p for m in history for p in m.parts if isinstance(p, RetryFeedbackPart)]
    assert len(asked) == (0 if tries else 1) and sum(k == "went_on" for k, _ in events) == len(asked)
    assert ("the page was not opened" in str(seen[-1])) is not tries


# ------------------------------------------------------------- a server in a container ---

def docker_box(root, ready=True):
    return Sandbox(workspace_root=root, _probe={"os": "windows", "native_default": "win-job", "docker_ready": ready,
                                                "backends": {"docker": {"available": True, "path": "docker", "detail": "running" if ready else "unreachable"}}})


def test_a_server_in_docker_can_be_reached_only_from_here(tmp_path):
    assert _ports("uvicorn app:app --host 0.0.0.0 --port 8000") == (8000,)
    assert _ports("PORT=3000 npm start") == (3000,) and _ports("python -m http.server 8080") == (8080,) and _ports("npm test") == ()
    box = docker_box(tmp_path)
    box.choose("docker", tmp_path)
    assert "-p" not in box.prepare("x", tmp_path, ports=(8000,)).args       # no network: nothing to open
    box.allow_network = True
    args = box.prepare("x", tmp_path, ports=(8000,)).args
    assert args[args.index("-p") + 1] == "127.0.0.1:8000:8000" and args.index("-p") < args.index(box.docker_image)


def test_docker_chosen_in_the_menu(tmp_path, monkeypatch):
    monkeypatch.delenv("SWAX_DOCKER_IMAGE", raising=False)
    (tmp_path / "package.json").write_text("{}")
    box = docker_box(tmp_path)
    assert box.view(tmp_path)["container"] is False and box.view(tmp_path)["suggested"] == "node:22"
    box.choose("docker", tmp_path)
    v = box.view(tmp_path)
    assert v["container"] and v["image"] == "node:22" and v["network"] == "blocked"
    box.choose("auto", tmp_path)
    assert box.view(tmp_path)["active"] == "win-job"                        # really back on this computer
    off = docker_box(tmp_path, ready=False)
    off.choose("docker", tmp_path)
    assert off.view(tmp_path)["wants_docker"] and not off.view(tmp_path)["container"]
    with pytest.raises(ValueError):
        off.choose("moon", tmp_path)


def test_the_editor_can_ask_and_change_where_commands_run(proj, monkeypatch):
    from types import SimpleNamespace

    from swarm.cli.acp import ACPServer, ProtocolError

    monkeypatch.setattr(Sandbox, "refresh", lambda self, **kw: self._probe)
    box = docker_box(proj.root)
    chat = SimpleNamespace(sandbox=box, session=SimpleNamespace(harness=SimpleNamespace(workspace=proj)))
    server = SimpleNamespace(_chat=lambda params: chat)
    ask = lambda **kw: asyncio.run(ACPServer.sandbox(server, kw))       # noqa: E731
    assert ask(look=True)["container"] is False
    assert ask(where="docker", network=True)["network"] == "allowed" and box.mode == "docker"
    assert ask(where="auto")["container"] is False
    with pytest.raises(ProtocolError):
        ask(where="moon")


def test_long_thoughts_without_a_change_are_counted_and_said(proj):
    from pydantic_ai.messages import ModelRequest, ModelResponse, ThinkingPart, ToolCallPart, ToolReturnPart, UserPromptPart

    from swarm.context.engineering import ContextEngineering, long_thoughts

    def long(tool="read_file", size=20_000):
        return [ModelResponse(parts=[ThinkingPart("x" * size), ToolCallPart(tool, {}, tool_call_id="1")]), ModelRequest(parts=[ToolReturnPart(tool, "ok", tool_call_id="1")])]
    start = [ModelRequest(parts=[UserPromptPart("go")])]
    assert long_thoughts([*start, *long(), *long(size=100), *long()]) == 2
    assert long_thoughts([*long(), *long(), *start]) == 0
    assert long_thoughts([*start, *long(), *long("str_replace"), *long()]) == 1
    assert long_thoughts([*start, *long(), *long("ask_user")]) == 0
    ce = ContextEngineering()
    with workspace.use(proj):
        assert "thought for a long time" not in ce.live_block()
        ce._long_thoughts = 2
        assert "contradict" in ce.live_block() and "ask_user" not in ce.live_block()
        ce.circles = object()
        assert "ask_user" in ce.live_block()


def test_a_rule_never_starts_with_a_setting(proj):
    line = "cd . && DB=x.db uv run python seed.py 2>&1 | tail -20"
    assert assess_tool("bash", {"command": line}, proj.root).suggested_rule == f"bash:{line}"


@pytest.mark.parametrize("written, name", [
    ('"Save"', "Save"), ("Save invoice", "Save invoice"), ("'Log in' button", "Log in"), ('the "Log in" button', "Log in"), ("customer 'Demo Bakery'", "Demo Bakery"),
    ("#save", "#save"), ("[data-x='1']", "[data-x='1']"), ("Don't save", "Don't save"), ('"Ann\'s list"', "Ann's list")])
def test_a_button_is_found_however_it_is_written(written, name):
    from swarm.tools.browser import _name
    assert _name(written) == name


@pytest.mark.parametrize("written, names, there", [
    ('"Saved"', ["Saved"], True), ("Invoice saved", ["Invoice saved"], True), ("'Test Invoice' visible", ["Test Invoice"], True), ("Saved is visible", ["Saved"], True),
    ("'Name' and 'Password' fields visible", ["Name", "Password"], True), ('not "Error"', ["Error"], False), ('"Error" is gone', ["Error"], False),
    ('"No errors, nothing is hidden"', ["No errors, nothing is hidden"], True), ("Don't panic", ["Don't panic"], True)])
def test_what_should_be_on_the_page_however_it_is_written(written, names, there):
    from swarm.tools.browser import _wanted
    assert _wanted(written) == (names, there)


@pytest.mark.parametrize("written, pair", [
    ('"Username" = admin', ("Username", "admin")), ("From date = 2027-03-15", ("From date", "2027-03-15")), ("'Name' field = 'Ann B'", ("Name", "Ann B")),
    ('"ann@example.com" into "Mail"', ("Mail", "ann@example.com")), ("'x = 1' into the 'Rule' field", ("Rule", "x = 1")), ('"Due" = ', ("Due", "")), ('"Sum" = "a = b"', ("Sum", "a = b"))])
def test_a_field_and_its_value_however_they_are_written(written, pair):
    from swarm.tools.browser import _pair
    assert _pair(written) == pair


def test_the_closest_text_is_named():
    from swarm.tools.browser import _nearest
    assert _nearest("total 1,234.50", ["Menu", "Total 1.234,50", "Log out"]) == "Total 1.234,50"
    assert _nearest("saved", ["Menu", "Something else entirely"]) == "" == _nearest("x", [])


@needs_browser
def test_something_that_must_not_be_on_the_page(proj, site):
    out = look(proj, site, ['expect not "Bad news"', "expect 'Covered' button visible", 'expect not "Covered"'])
    assert '1. expect not "Bad news" -> ok' in out and "2. expect 'Covered' button visible -> ok" in out and 'still shows "Covered"' in out


@pytest.mark.parametrize("written, steps", [
    ('click "A" | type "B" = x', ['click "A"', 'type "B" = x']), ("[wait 1000]", ["wait 1000"]), ('["click A", "wait 5"]', ["click A", "wait 5"]),
    ("['click \"Log in\"', 'type \"Sum\" = 1, 2', wait 500]", ['click "Log in"', 'type "Sum" = 1, 2', "wait 500"]), (["wait 1"], ["wait 1"]), (None, None)])
def test_a_list_of_steps_however_it_is_written(written, steps):
    from swarm.tools.toolbox import _as_list
    assert _as_list(written) == steps
