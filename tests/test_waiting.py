"""Nobody waits for nothing: a silent model can be changed in the middle of a turn, the copy for /rewind is made while the
model thinks, and a page that still loads has been opened all the same."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from test_computer import Chat, pretend  # noqa: F401
from test_reliability import Flaky, Slow, kinds, lab  # noqa: F401

from swarm import checkpoints
from swarm.checkpoints import CheckpointManager
from swarm.tools import computer


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr("swarm.catalog.fetch_window", lambda *a, **k: None)


class Nvidia(Slow):
    base_url = "https://integrate.api.nvidia.com/v1/"


def change_after(h, model, seconds, monkeypatch, until=None):
    """A turn, in which the person chooses another model after so many seconds."""
    monkeypatch.setattr("swarm.harness.make_model", lambda name: model)

    async def run():
        turn = asyncio.create_task(h.turn("hi"))
        await asyncio.sleep(seconds)
        while until and not until():
            await asyncio.sleep(0.05)
        h.set_model("other:model")
        return await asyncio.wait_for(turn, 10)
    return asyncio.run(run())


def test_a_newly_chosen_model_answers_at_once_when_the_old_one_is_silent(lab, monkeypatch):  # noqa: F811
    """Fourteen minutes of "Thinking": the person had chosen another model, and swax waited on for the first."""
    silent, other = Slow("silent", 60), Flaky("other")
    h, events = lab.make(silent, stand_ins=False)
    started = time.time()
    assert change_after(h, other, 0.2, monkeypatch, lambda: silent.asked) == "hello" and time.time() - started < 8
    assert silent.asked == 1 and other.requests == 1
    [said] = [d for k, d in events if k == "model_switched"]
    assert said["from"] == "silent" and said["to"] == "other" and said["chosen"]
    assert kinds(events) == ["model_switched", "done"]
    assert [d["model"] for k, d in events if k == "done"] == [h.model_name]
    assert asyncio.run(h.turn("again")) == "hello" and other.requests == 2


@pytest.mark.parametrize("seconds", [0.0, 0.05])
def test_a_model_chosen_while_the_turn_gets_ready_is_not_forgotten(lab, monkeypatch, seconds):  # noqa: F811
    silent, other = Slow("silent", 60), Flaky("other")
    h, events = lab.make(silent, stand_ins=False)
    assert change_after(h, other, seconds, monkeypatch) == "hello" and other.requests == 1


def test_a_model_chosen_while_a_tool_runs_is_asked_next(lab, monkeypatch):  # noqa: F811
    first = Flaky("first", reply=lambda m: ("bash", {"command": "sleep 2"}))
    other = Flaky("other")
    h, events = lab.make(first, stand_ins=False)
    monkeypatch.setattr("swarm.harness.make_model", lambda name: other)
    started = []
    inner = h.listener
    h.listener = lambda k, d: (started.append(1) or h.set_model("other:model") if k == "tool_start" and not started else None, inner(k, d))
    assert asyncio.run(h.turn("hi")) == "hello" and first.requests == 1 and other.requests == 1


def test_the_new_model_also_ends_a_wait_between_two_tries(lab, monkeypatch):  # noqa: F811
    from test_reliability import too_many
    busy, other = Flaky("busy", [too_many(40)]), Flaky("other")
    h, events = lab.make(busy, stand_ins=False)
    started = time.time()
    assert change_after(h, other, 0.2, monkeypatch, lambda: "model_wait" in dict(events)) == "hello" and time.time() - started < 8
    assert busy.requests == 1 and kinds(events) == ["model_wait", "model_switched", "done"]


def test_an_answer_that_is_coming_is_not_cut_off_by_another_choice(lab, monkeypatch):  # noqa: F811
    begun = []

    class Writing(Flaky):
        def __init__(self):
            super().__init__("writing")

            async def stream(messages, info):
                for word in "one two three four five six".split():
                    yield word + " "
                    begun.append(word)
                    await asyncio.sleep(0.2)
            self.stream_function = stream
    other = Flaky("other")
    h, events = lab.make(Writing(), stand_ins=False)
    assert change_after(h, other, 0.2, monkeypatch, lambda: len(begun) > 1).split()[-1] == "six"
    assert other.requests == 0 and kinds(events) == ["done"]


def test_a_free_service_that_hangs_is_asked_again_whatever_the_model_is_called(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.2, 30.0, 30.0))
    model = Nvidia("z-ai/glm", 60)
    h, events = lab.make(model, stand_ins=False)
    assert asyncio.run(h.turn("hi")) == "hello" and model.asked == 2 and kinds(events) == ["model_wait", "done"]


def test_it_ends_with_an_error_and_never_moves_to_another_company(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(lab.resilience, "RESEND_WAIT", 0.0)
    monkeypatch.setattr(lab.resilience, "SILENCES", (0.1, 0.1, 0.1))
    free = Flaky("up:free")
    monkeypatch.setattr(lab.resilience.PatientModel, "_free_models", lambda self: [free])
    model = Nvidia("z-ai/glm", 60, 60, 60, 60)
    h, events = lab.make(model)
    asyncio.run(h.turn("hi"))
    assert kinds(events)[-1] == "error" and model.asked == 3 and free.requests == 0


def test_the_person_is_told_about_any_other_silent_model(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(lab.resilience, "TELL_AFTER", 0.2)
    model = Slow("paid", 0.8)
    h, events = lab.make(model, stand_ins=False)
    assert asyncio.run(h.turn("hi")) == "hello" and model.asked == 1
    assert [k for k, _ in events].count("model_silent") == 1
    assert "/model" in lab.resilience.silent(dict(events)["model_silent"])
    events.clear()
    assert asyncio.run(h.turn("hi")) == "hello" and "model_silent" not in dict(events)


# ------------------------------------------------------------------ the copy for /rewind ---

def slow_copy(monkeypatch):
    go, real = threading.Event(), checkpoints._copy
    monkeypatch.setattr(checkpoints, "_copy", lambda a, b: go.wait(20) and real(a, b))
    return go


def test_the_model_is_asked_while_the_files_are_copied_and_the_first_change_waits(lab, monkeypatch):  # noqa: F811
    (lab.root / "a.txt").write_text("before", encoding="utf-8")
    go = slow_copy(monkeypatch)
    told = []

    def reply(messages):
        told.append(len(messages))
        if len(messages) == 1:
            return "read_file", {"file_path": "a.txt"}
        if len(messages) == 3:
            threading.Timer(0.7, go.set).start()
            return "write_file", {"file_path": "a.txt", "content": "after"}
        return "done"
    h, _ = lab.make(Flaky("m", reply=reply), stand_ins=False)
    cp = CheckpointManager(lab.root)
    started = time.time()
    cp.create_soon(h, label="one")
    assert time.time() - started < 0.5
    assert asyncio.run(h.turn("go")) == "done" and told == [1, 3, 5]
    assert (lab.root / "a.txt").read_text(encoding="utf-8") == "after"
    [rec] = cp.list()
    assert (rec.label, rec.file_count, rec.message_count) == ("one", 1, 0)
    cp.rewind("latest", h)
    assert (lab.root / "a.txt").read_text(encoding="utf-8") == "before"


def test_looking_for_checkpoints_waits_for_the_one_that_is_being_made(lab, monkeypatch):  # noqa: F811
    (lab.root / "a.txt").write_text("x", encoding="utf-8")
    go = slow_copy(monkeypatch)
    h, _ = lab.make(Flaky("m"), stand_ins=False)
    cp = CheckpointManager(lab.root)
    cp.create_soon(h, label="first")
    threading.Timer(0.4, go.set).start()
    assert [r.label for r in cp.list()] == ["first"]
    cp.create_soon(h, label="second")
    assert [r.label for r in cp.list()] == ["second", "first"]


def test_a_copy_that_fails_does_not_hold_the_turn_up(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(CheckpointManager, "_fill", lambda self, *a: 1 / 0)
    h, _ = lab.make(Flaky("m", reply=lambda m: ("write_file", {"file_path": "b.txt", "content": "b"}) if len(m) == 1 else "done"), stand_ins=False)
    cp = CheckpointManager(lab.root)
    cp.create_soon(h)
    assert asyncio.run(h.turn("go")) == "done" and (lab.root / "b.txt").exists() and cp.list() == []


# ------------------------------------------------------------------ a page that still loads ---

def opens(pretend, unread, monkeypatch):  # noqa: F811
    """A link opens a new browser window, which can't be read so many times."""
    from swarm.tools.screens import Window
    monkeypatch.setattr(computer, "OPEN_WAIT", 5.0)
    left = [unread]
    real = pretend.read

    def read(window, everything=False):
        if window.handle == 9 and left[0]:
            left[0] -= 1
            raise computer.ComputerError("Google Chrome can't be read. It may run as administrator, or be busy")
        return real(window, everything)

    def open_link(address):
        pretend.done.append(("open_link", address))
        pretend.open.append(Window(9, 30, "chrome.exe", "Google Chrome", "Mail - Google Chrome"))
        pretend.items[9] = [("button", "New mail")]
    pretend.read, pretend.open_link = read, open_link


def test_a_page_that_loads_for_a_moment_is_read_when_it_is_there(pretend, tmp_path, monkeypatch):  # noqa: F811
    opens(pretend, 2, monkeypatch)
    c = Chat(tmp_path)
    c.use("look", window="chrome")                          # the person lets swax use the browser
    said = c.use("open", name="https://example.com/mail")
    assert "done" in said and "New mail" in said and "Error" not in said


def test_a_page_that_can_not_be_read_has_been_opened_all_the_same(pretend, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(computer, "LOADING", 0.6)
    opens(pretend, 99, monkeypatch)
    c = Chat(tmp_path)
    c.use("look", window="chrome")                          # the person lets swax use the browser
    said = c.use("open", name="https://example.com/mail")
    assert "Error" not in said and "done" in said and "can't be read yet" in said and "computer_look" in said


# ------------------------------------------------------------------ what checks the files ---

def strange(monkeypatch, tmp_path, form):
    """Two servers for one language: a quick one that answers `form`, and one that must not be needed for the layout."""
    import json
    import sys

    from test_edits import CAN, STRANGE

    from swarm.tools import lsp
    file = tmp_path / "strange.py"
    file.write_text(STRANGE, encoding="utf-8")
    quick = lsp.Server("quick", (sys.executable, str(file), *map(json.dumps, (CAN, form, [], ["[]"]))), {".ts": "typescript"})
    slow = lsp.Server("slow", (sys.executable, "-c", "import time; time.sleep(60)"), {".ts": "typescript"})
    monkeypatch.setattr(lsp, "GROUPS", ((quick,), (slow,)))
    monkeypatch.setattr(lsp, "START", 4.0)
    return lsp


def test_nothing_to_lay_out_is_an_answer_and_no_other_server_is_waited_for(monkeypatch, tmp_path):
    from swarm import workspace
    lsp, here = strange(monkeypatch, tmp_path, None), tmp_path / "proj"
    here.mkdir()
    started = time.time()
    try:
        with workspace.use(workspace.Workspace(here)):
            assert lsp.Local(here).form(here / "a.ts", "let a = 1\n", None) == ("let a = 1\n", "quick")
        assert time.time() - started < 3.5
    finally:
        lsp.stop_all()


def test_what_checks_a_file_starts_when_the_file_is_read(lab, monkeypatch):  # noqa: F811
    from swarm.tools import lsp
    (lab.root / "a.py").write_text("x = 1\n", encoding="utf-8")
    warmed = []
    monkeypatch.setattr(lsp, "on", lambda: True)
    monkeypatch.setattr(lsp.Local, "warm", lambda self, suffix: warmed.append(suffix))
    h, _ = lab.make(Flaky("m", reply=lambda m: ("read_file", {"file_path": "a.py"}) if len(m) < 5 else "done"), stand_ins=False)
    assert asyncio.run(h.turn("go")) == "done" and warmed == [".py"]


# ------------------------------------------------------------------ fewer rounds to try a page ---

from test_open_page import look, needs_browser, proj, site  # noqa: E402,F401

from swarm.tools import browser  # noqa: E402

LIST = """<title>Tasks</title><input id="t"><button onclick="add()">Add</button><ul id="l"></ul>
<script>
function add(){ if(!t.value.trim()) return alert("Task cannot be empty");
  const li=document.createElement("li"); li.append(t.value+" "); const b=document.createElement("button"); b.textContent=CROSS; b.onclick=()=>li.remove(); li.append(b); l.append(li); t.value="" }
</script>"""
CROSS = "\u00d7"


@needs_browser
def test_field_and_value_the_wrong_way_round_cost_no_round(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text('<!doctype html><meta charset="utf-8">' + LIST.replace("CROSS", '"Remove"'), encoding="utf-8")
    out = look(proj, site, ['type "Buy milk" = t', 'click "Add"', 'expect "Buy milk"'])
    assert "FAILED" not in out and "3. expect" in out and 'type "t" = Buy milk' in out


@needs_browser
def test_what_neither_side_names_still_fails(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text('<!doctype html><meta charset="utf-8">' + LIST.replace("CROSS", '"Remove"'), encoding="utf-8")
    assert "no field has this name" in look(proj, site, ['type "Nobody" = nothing'])


@needs_browser
@pytest.mark.parametrize("step", ['expect "Task cannot be empty"', "expect alert message", "expect an alert"])
def test_an_alert_is_something_the_page_showed(proj, site, step):  # noqa: F811
    (proj.root / "index.html").write_text('<!doctype html><meta charset="utf-8">' + LIST.replace("CROSS", '"Remove"'), encoding="utf-8")
    assert "FAILED" not in look(proj, site, ['click "Add"', step])
    assert "FAILED" in look(proj, site, ['type "t" = x', 'click "Add"', step])


@needs_browser
def test_letters_that_come_out_garbled_are_named_with_their_cause(proj, site, monkeypatch):  # noqa: F811
    (proj.root / "index.html").write_text("<!doctype html>" + LIST.replace("CROSS", f'"{CROSS}"') + "<p>caf\u00e9 \u2013 5 \u20ac</p>", encoding="utf-8")
    out = look(proj, site, ['type "t" = Only task', "click Add", f"click {CROSS}", 'expect not "Only task"'])
    assert "FAILED" not in out and "charset" in out and "\u00c3\u00a9" in out and "\"\u00e9\"" in out
    (proj.root / "index.html").write_text('<!doctype html><meta charset="utf-8">' + LIST.replace("CROSS", f'"{CROSS}"') + "<p>caf\u00e9 \u2013 5 \u20ac \u00c3</p>", encoding="utf-8")
    assert "charset" not in look(proj, site, [])


def test_only_broken_letters_are_called_broken():
    for text in ("caf\u00e9 \u2013 5 \u20ac", "\u00c3", "na\u00efve \u00fcber \u00d7", "\u0645\u0631\u062d\u0628\u0627", "plain", "\u201cquoted\u201d"):
        assert browser.garbled(text) == ""
        assert browser.garbled(browser.misread(text)) == ("" if text in ("plain",) else next(x for x in [browser.garbled(browser.misread(text))] if x))
    assert browser.garbled("Only task \u00c3\u2014") == f'"\u00c3\u2014" should be "{CROSS}"'


def test_the_notes_of_swax_itself_are_no_change_by_somebody_else(tmp_path):
    import subprocess

    from swarm.context.engineering import Freshness
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    from swarm import workspace
    with workspace.use(workspace.Workspace(tmp_path)):
        fresh = Freshness()
        fresh.check()
        (tmp_path / ".agent" / "scratch" / "s1").mkdir(parents=True)
        (tmp_path / ".agent" / "scratch" / "s1" / "001-bash.txt").write_text("x", encoding="utf-8")
        assert fresh.check() == ""
        (tmp_path / "theirs").mkdir()
        (tmp_path / "theirs" / "a.txt").write_text("x", encoding="utf-8")
        assert "theirs" in fresh.check()


@needs_browser
def test_checks_after_a_failed_check_are_still_made_but_nothing_is_pressed(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text('<!doctype html><meta charset="utf-8"><p>Total 5</p><button onclick="document.title=\'pressed\'">Save</button>', encoding="utf-8")
    out = look(proj, site, ['expect "Total 6"', 'expect "Total 5"', 'expect not "Total"', 'click "Save"', 'expect "Save"'])
    assert '2. expect "Total 5" -> ok' in out and '3. expect not "Total" -> FAILED' in out
    assert "the other 2 steps were not done" in out and "pressed" not in out
    assert "the other" not in look(proj, site, ['expect "Total 6"', 'expect "Total 5"'])


FORM = """<!doctype html><meta charset="utf-8"><title>Costs</title><form id="f">
<label for="m">Member</label><select id="m" required><option value="">Select member</option><option value="7">Alice</option><option value="8">Bob</option></select>
<div><label>Amount</label><input id="a" type="number" required min="1"></div><button>Save</button></form><p id="out"></p>
<script>f.onsubmit=(e)=>{e.preventDefault(); out.textContent="Saved "+m.selectedOptions[0].text+" "+a.value}</script>"""


@needs_browser
def test_a_form_the_browser_refuses_says_which_field_is_missing(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text(FORM, encoding="utf-8")
    out = look(proj, site, ['click "Save"', 'type "Member" = Alice', 'type "#a" = 0', 'click "Save"', 'type "#a" = 5', 'click "Save"', 'expect "Saved Alice 5"'])
    lines = out.splitlines()[1:8]
    assert "the form was not sent" in lines[0] and '"Member"' in lines[0] and "nothing on the page changed" not in out
    assert "the form was not sent" in lines[3] and '"Member"' not in lines[3] and '"0"' in lines[3]
    assert "not sent" not in lines[5] and lines[6].endswith("ok")


@needs_browser
@pytest.mark.parametrize("step", ['select "Member" = Bob', 'select "Bob" in "Member"', 'choose "Bob" from "Member"', "click 'Bob' in 'Member'", 'type "Bob" into "Member"'])
def test_a_choice_from_a_list_in_the_words_people_use(proj, site, step):  # noqa: F811
    (proj.root / "index.html").write_text(FORM, encoding="utf-8")
    assert "FAILED" not in look(proj, site, [step, 'fill "Amount" = 5', 'click "Save"', 'expect "Saved Bob 5"'])


@needs_browser
def test_a_choice_that_is_clicked_by_its_name_alone_says_where_it_is(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text(FORM, encoding="utf-8")
    assert 'type "Member" = Bob' in look(proj, site, ['click "Bob"']) and "it has only: Select member | Alice | Bob" in look(proj, site, ["click 'Carol' in 'Member'"])


DIALOG = """<!doctype html><meta charset="utf-8"><title>Costs</title>
<button role="tab" aria-selected="true">Costs</button><label style="text-transform:uppercase">Member <select id="filter"><option>All</option><option>Alice</option></select></label><button onclick="out.textContent='wrong Save'">Save</button>
<div style="position:fixed;inset:0;background:#0008"><div style="background:#fff;margin:60px;padding:20px"><label>Member * <select id="m"><option value="">Select</option><option>Alice</option></select></label>
<button onclick="out.textContent='Saved '+m.value+' '+filter.value">Save</button><p id="out"></p></div></div>"""


@needs_browser
def test_of_two_with_the_same_name_the_one_in_the_open_dialog_is_meant(proj, site):  # noqa: F811
    """Fifteen rounds for one form: the filter behind the dialog got the value, and the dialog said that it was missing."""
    (proj.root / "index.html").write_text(DIALOG, encoding="utf-8")
    assert "FAILED" not in look(proj, site, ['type "Member" = Alice', 'click "Save"', 'expect "Saved Alice All"'])


@needs_browser
def test_what_lies_under_a_dialog_is_still_said_and_a_chosen_tab_is_no_fault(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text(DIALOG, encoding="utf-8")
    assert "lies over it" in look(proj, site, ['click "Costs"'])
    (proj.root / "index.html").write_text(DIALOG.split("<div")[0], encoding="utf-8")
    out = look(proj, site, ['click "Costs"', 'click "Save"'])
    assert "1. click \"Costs\" -> ok" in out and "chosen already" in out


@needs_browser
def test_a_dialog_that_is_hidden_only_by_its_attribute_is_named_with_the_cause(proj, site):  # noqa: F811
    (proj.root / "index.html").write_text('<!doctype html><meta charset="utf-8"><style>.o{display:flex;position:fixed;inset:0}</style><button>Members</button><p>Other</p><div id="o" class="o" hidden><p>x</p></div>', encoding="utf-8")
    out = look(proj, site, ["expect not Error", "expect not -100", "click Members"])
    assert "1. expect not Error -> ok" in out and "2. expect not -100 -> ok" in out
    assert "#o" in out and "lies over it" in out and "attribute hidden" in out and "display" in out


def test_words_without_quotes_after_not():
    assert browser._wanted("not Error") == (["Error"], False) and browser._wanted("not found") == (["not found"], True)
    assert browser._wanted("Not Found") == (["Not Found"], True) and browser._wanted("nothing") == (["nothing"], True)


@pytest.fixture
def mute():
    """A server that takes a request and never answers it."""
    import socket
    s = socket.create_server(("127.0.0.1", 0))
    yield s.getsockname()[1]
    s.close()


@pytest.mark.skipif(not __import__("shutil").which("curl"), reason="curl is not installed")
def test_a_server_of_this_computer_that_does_not_answer_is_not_waited_for_for_minutes(tmp_path, monkeypatch, mute):
    from swarm import workspace
    from swarm.tools import local
    monkeypatch.setattr(local, "LOCAL_ANSWER", 2)
    ws = workspace.Workspace(tmp_path)
    with workspace.use(ws):
        started = time.time()
        out = local.bash(f"curl -s -X POST http://127.0.0.1:{mute}/api -H \"Content-Type: application/json\" -d '{{\"a\": 1}}'", timeout=40)
        for task in ws.bg_tasks.values():
            local.bash_kill(task.task_id)
    assert time.time() - started < 25 and "does not answer" in out and "log" in out


@pytest.mark.parametrize("command, seconds", [
    ("curl http://localhost:8000/x", 30), ("curl -s 'http://127.0.0.1:8000/x?a=1&b=2' | python -m json.tool", 30), ("curl -s localhost:8000/a; echo; curl -s localhost:8000/b", 30),
    ("curl -m 90 http://localhost:8000/x", 180), ("curl --max-time 90 http://localhost:8000/x", 180), ("npm run build && curl http://localhost:8000/x", 180),
    ("curl https://example.com/big.zip -o big.zip", 180), ("curl http://localhost:8000/x https://example.com/y", 180), ("curl --retry 20 http://localhost:8000/x", 180), ("python app.py 8000", 180)])
def test_only_a_plain_question_to_an_own_server_gets_less_time(command, seconds):
    from swarm.tools import local
    assert local._patience(command, 180) == seconds and local._patience(command, 10) == 10
