"""Two swax in one folder. The other one is a real second program here.

Before: a file written whole undid what the other window had just changed, edits at the same moment were lost,
and /rewind took the other window's work back too."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from test_context_engineering import Script, calls, fm, text

from swarm import shared_files, workspace
from swarm.checkpoints import CheckpointManager
from swarm.context.engineering import ContextEngineering, _Edit
from swarm.harness import Harness
from swarm.tools import local
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

ROOT = Path(__file__).parent.parent
OTHER = r'''
import json, sys
from pathlib import Path
from swarm import shared_files, workspace
from swarm.context.engineering import ContextEngineering, _Edit
from swarm.tools import local
root = Path(sys.argv[1])
ce = ContextEngineering()
with workspace.use(workspace.Workspace(root)), shared_files.edits_by(_Edit(ce, root)):
    print("ready", flush=True)
    for line in sys.stdin:
        name, *args = json.loads(line)
        if name == "count":
            me, n = args
            said = sum("Replaced" in local.str_replace("f.txt", f"{me}={i}\n", f"{me}={i + 1}\n") for i in range(n))
        elif name == "hold":
            kept = shared_files.hold(root / args[0])
            kept.__enter__()
            said = "held"
        elif name == "bash":
            import time
            began, before = time.time_ns(), ce.freshness.snapshot()
            ce.freshness.check()
            said = local.bash(args[0])
            ce._take_in(before, began)
        else:
            said = getattr(local, name)(*args)
        print(json.dumps(said), flush=True)
'''


class Other:
    def __init__(self, root: Path):
        self.p = subprocess.Popen([sys.executable, "-c", OTHER, str(root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=ROOT)
        assert self.p.stdout.readline().strip() == "ready"

    def start(self, *what) -> None:
        self.p.stdin.write(json.dumps(what) + "\n")
        self.p.stdin.flush()

    def end(self):
        return json.loads(self.p.stdout.readline())

    def __call__(self, *what):
        self.start(*what)
        return self.end()

    def close(self) -> None:
        self.p.kill()
        self.p.wait()


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text("A = 1\nB = 1\nC = 1\n")
    (root / "b.py").write_text("b = 1\n")
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def other(here):
    o = Other(here)
    yield o
    o.close()


def _git(root: Path) -> None:
    for c in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
        subprocess.run(["git", *c], cwd=root, check=True)


def _run(root: Path, *steps) -> list[str]:
    """A whole turn of this window. What its edit tools said."""
    with workspace.use(Workspace(root)):
        r = Agent(fm(Script(*steps, text("ok"))), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ContextEngineering()]).run_sync("go")
    return [str(p.content) for m in r.all_messages() for p in m.parts if p.part_kind == "tool-return" and p.tool_name != "read_file"]


def _while_thinking(do, *call):
    def step(messages, info):
        do()
        return calls(call)
    return step


READ = ("read_file", {"file_path": "app.py"})


# ------------------------------------------------- never over the other's work ---

def test_a_whole_file_does_not_undo_what_the_other_wrote(here, other):
    said = _run(here, calls(READ),
                _while_thinking(lambda: other("str_replace", "app.py", "A = 1", "A = 2"), "write_file", {"file_path": "app.py", "content": "A = 1\nB = 1\nC = 3\n"}),
                calls(("write_file", {"file_path": "app.py", "content": "A = 2\nB = 1\nC = 3\n"})))
    assert said[0].startswith("Error") and "-A = 1" in said[0] and "+A = 2" in said[0]
    assert said[1].startswith("Wrote")                      # the second time it knows
    assert (here / "app.py").read_text() == "A = 2\nB = 1\nC = 3\n"


def test_a_change_too_long_to_show_must_be_read_first(here, other):
    (here / "app.py").write_text("".join(f"x{i} = 1\n" for i in range(300)))
    new = "".join(f"x{i} = 2\n" for i in range(300))
    write = ("write_file", {"file_path": "app.py", "content": "mine = 1\n"})
    said = _run(here, calls(READ), _while_thinking(lambda: other("write_file", "app.py", new), *write), calls(write), calls(READ), calls(write))
    assert [s.split()[0] for s in said] == ["Error:", "Error:", "Wrote"]


def test_a_file_the_other_made_and_this_one_never_read(here, other):
    write = ("write_file", {"file_path": "new.py", "content": "mine = 1\n"})
    said = _run(here, _while_thinking(lambda: other("write_file", "new.py", "theirs = 1\n"), *write))
    assert said[0].startswith("Error") and "another swax window" in said[0] and (here / "new.py").read_text() == "theirs = 1\n"


def test_an_edit_in_another_line_keeps_both_and_says_so(here, other):
    edit = ("str_replace", {"path": "app.py", "old": "C = 1", "new": "C = 3"})
    said = _run(here, calls(READ), _while_thinking(lambda: other("str_replace", "app.py", "A = 1", "A = 2"), *edit))
    assert said[0].startswith("Replaced") and "+A = 2" in said[0]
    assert (here / "app.py").read_text() == "A = 2\nB = 1\nC = 3\n"


@pytest.mark.parametrize("call", [("delete_path", {"path": "app.py"}), ("delete_path", {"path": "sub", "recursive": True})])
def test_deleting_what_the_other_works_on(here, other, call):
    (here / "sub").mkdir()
    (here / "sub" / "old.py").write_text("x = 1\n")

    def work():
        other("str_replace", "app.py", "A = 1", "A = 2")
        other("write_file", "sub/new.py", "theirs = 1\n")
    said = _run(here, calls(READ), _while_thinking(work, *call))
    assert said[0].startswith("Error") and "not deleted" in said[0]
    assert (here / "app.py").is_file() and (here / "sub" / "new.py").is_file()


def test_ones_own_work_is_never_in_the_way(here):
    said = _run(here, calls(READ), calls(("write_file", {"file_path": "app.py", "content": "A = 5\n"}), ("write_file", {"file_path": "app.py", "content": "A = 6\n"})),
                calls(("str_replace", {"path": "app.py", "old": "A = 6", "new": "A = 7"}), ("move_path", {"src": "app.py", "dst": "sub/main.py"})),
                calls(("write_file", {"file_path": "sub/main.py", "content": "A = 8\n"}), ("bash", {"command": "echo B = 9 >> sub/main.py"})),
                calls(("write_file", {"file_path": "sub/main.py", "content": "A = 10\n"}), ("delete_path", {"path": "sub", "recursive": True})))
    assert not [s for s in said if s.startswith("Error") or "omebody else" in s], said
    assert not (here / "sub").exists()


def test_what_the_other_wrote_while_a_command_ran_is_not_taken_for_ones_own(here, other):
    wait = ("bash", {"command": f'"{Path(sys.executable).as_posix()}" -c "import time; time.sleep(2)"'})

    def soon(messages, info):
        import threading
        threading.Timer(0.8, lambda: other("str_replace", "app.py", "A = 1", "A = 2")).start()
        return calls(wait, ("write_file", {"file_path": "app.py", "content": "A = 1\nmine\n"}))
    said = _run(here, calls(READ), soon)
    assert said[1].startswith("Error") and "+A = 2" in said[1] and "A = 2" in (here / "app.py").read_text()


# ------------------------------------------------- one at a time ---

def test_edits_at_the_same_moment_are_all_kept(here):
    (here / "f.txt").write_text("".join(f"{m}=0\n" + "pad\n" * 40 for m in "abc"))
    windows = [Other(here) for _ in "abc"]
    try:
        for w, me in zip(windows, "abc"):
            w.start("count", me, 60)
        assert [w.end() for w in windows] == [60, 60, 60]
    finally:
        for w in windows:
            w.close()
    assert [s for s in (here / "f.txt").read_text().split("\n") if "=" in s] == ["a=60", "b=60", "c=60"]


def test_a_file_the_other_is_writing_is_waited_for_and_a_dead_one_holds_nothing(here, other, monkeypatch):
    monkeypatch.setattr(shared_files, "WAIT", 0.3)
    assert other("hold", "app.py") == "held"
    with workspace.use(Workspace(here)):
        for do in (lambda: local.write_file("app.py", "x"), lambda: local.str_replace("app.py", "A = 1", "A = 2"), lambda: local.delete_path("app.py"),
                   lambda: local.move_path("app.py", "c.py")):
            with pytest.raises(ValueError, match="another swax window"):
                do()
        assert (here / "app.py").read_text() == "A = 1\nB = 1\nC = 1\n"
        other.close()
        assert local.write_file("app.py", "x = 1\n").startswith("Wrote")


def test_one_file_under_two_names_has_one_lock(here):
    assert shared_files.key(here / "app.py") == shared_files.key(here / "sub" / ".." / "app.py")
    if os.name == "nt":
        assert shared_files.key(here / "APP.py") == shared_files.key(here / "app.py")


def test_a_home_that_can_not_be_written_stops_no_work(here, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "file"))
    with workspace.use(Workspace(here)), shared_files.edits_by(_Edit(ContextEngineering(), here)):
        assert local.write_file("app.py", "x = 1\n").startswith("Wrote")


def test_nothing_is_left_in_the_project_and_no_text_in_the_list(here, other, tmp_path):
    other("write_file", "new.py", "secret_word = 1\n")
    assert sorted(p.name for p in here.iterdir()) == ["app.py", "b.py", "new.py"]
    kept = (tmp_path / "home" / "locks" / "changes.jsonl").read_text("utf-8")
    assert "new.py" in kept and "secret_word" not in kept


def test_the_list_stays_small(here, monkeypatch, tmp_path):
    monkeypatch.setattr(shared_files, "MOST_BYTES", 5_000)
    me, you = shared_files.Window(), shared_files.Window()
    you.wrote(here / "b.py")
    for _ in range(100):
        me.wrote(here / "app.py")
    assert (tmp_path / "home" / "locks" / "changes.jsonl").stat().st_size < 6_000
    assert me.other_wrote(here / "b.py") and not me.other_wrote(here / "app.py") and you.other_wrote(here / "app.py")


# ------------------------------------------------- /rewind ---

@pytest.fixture
def chat(here):
    h = Harness(TestModel(), workspace=Workspace(here), toolbox=Toolbox(mcp_config=None))
    return h, CheckpointManager(here)


def _mine(h: Harness, here: Path, name: str, *args) -> None:
    with workspace.use(Workspace(here)), shared_files.edits_by(_Edit(h.ce, here)):
        assert not getattr(local, name)(*args).startswith("Error")


def test_rewind_leaves_the_others_work(here, chat, other):
    h, cp = chat
    cp.create(h, label="before")
    _mine(h, here, "str_replace", "app.py", "A = 1", "A = 9")
    _mine(h, here, "write_file", "mine.py", "x = 1\n")
    other("str_replace", "b.py", "b = 1", "b = 2")
    other("write_file", "theirs.py", "y = 1\n")
    assert cp.diff("latest", h)["others"] == ["theirs.py", "b.py"]
    r = cp.rewind("latest", h)
    assert (here / "app.py").read_text().startswith("A = 1") and not (here / "mine.py").exists()
    assert (here / "b.py").read_text() == "b = 2\n" and (here / "theirs.py").is_file()
    assert sorted(r["others"]) == ["b.py", "theirs.py"]
    cp.rewind(r["undo"], h)                                 # and back
    assert (here / "app.py").read_text().startswith("A = 9") and (here / "mine.py").is_file() and (here / "b.py").read_text() == "b = 2\n"
    cp.rewind("latest", h, everything=True)
    assert (here / "b.py").read_text() == "b = 1\n" and not (here / "theirs.py").exists()


def test_rewind_leaves_a_file_that_both_changed(here, chat, other):
    h, cp = chat
    cp.create(h, label="before")
    _mine(h, here, "str_replace", "app.py", "A = 1", "A = 9")
    other("str_replace", "app.py", "C = 1", "C = 2")
    assert cp.rewind("latest", h)["others"] == ["app.py"] and (here / "app.py").read_text() == "A = 9\nB = 1\nC = 2\n"


def test_rewind_leaves_what_a_command_of_the_other_made(here, chat, other):
    _git(here)
    h, cp = chat
    cp.create(h, label="before")
    other("bash", "mkdir made && echo 1 > made/one.txt && echo 2 > b.py")
    (here / "by_hand.txt").write_text("the user's own, in no window")
    r = cp.rewind("latest", h)
    assert sorted(r["others"]) == ["b.py", "made/one.txt"] and (here / "made" / "one.txt").is_file()
    assert not (here / "by_hand.txt").exists()              # as before: and it can be taken back


def test_rewind_takes_back_an_earlier_chat_that_is_closed(here):
    """One after the other is no second window: that must work as it always did."""
    cp = CheckpointManager(here)
    cp.create(label="before")
    o = Other(here)
    o("str_replace", "b.py", "b = 1", "b = 2")
    o.close()
    h = Harness(TestModel(), workspace=Workspace(here), toolbox=Toolbox(mcp_config=None))
    assert cp.rewind("latest", h)["others"] == [] and (here / "b.py").read_text() == "b = 1\n"


def test_two_chats_in_one_editor_are_two_windows_until_one_is_closed(here, chat):
    h, cp = chat
    second = Harness(TestModel(), workspace=Workspace(here), toolbox=Toolbox(mcp_config=None))
    first_opened = h.ce.window.opened
    cp.create(h, label="before")
    _mine(second, here, "str_replace", "b.py", "b = 1", "b = 2")
    assert cp.rewind("latest", h)["others"] == ["b.py"]
    assert h.ce.window.opened == first_opened
    late = Harness(TestModel(), workspace=Workspace(here), toolbox=Toolbox(mcp_config=None))
    assert cp.diff("latest", late)["others"] == ["b.py"]
    del second
    assert cp.diff("latest", late)["others"] == []


def test_a_helper_works_for_the_window_that_started_it(here, chat):
    h, cp = chat
    helper = Harness(TestModel(call_tools=[]), workspace=Workspace(here), toolbox=Toolbox(mcp_config=None), is_helper=True)
    helper.leader = h
    seen = []
    helper.listener = lambda kind, data: seen.append(helper.ce.own_window.id)
    import asyncio
    asyncio.run(helper._run("hello"))
    assert set(seen) == {h.ce.window.id}


# ------------------------------------------------- whose change is it ---

OLD = "def add(a, b):\n    return a + b\n\n\nTITLE = 1\n"
MULTIPLY = "def multiply(a, b):\n    return a * b\n\n\n"


def test_the_second_look_does_not_take_the_others_lines_for_ours(tmp_path, monkeypatch):
    """Seen with two real swax: the reader said "multiply was not asked for", and the model took the other window's function out."""
    import test_review
    monkeypatch.setattr(test_review, "OLD", OLD)
    monkeypatch.setenv("SWAX_REVIEW_MIN_LINES", "1")
    mine = "def divide(a, b):\n    if b == 0:\n        raise ValueError('no')\n    return a / b\n\n\n"
    real = local.bash

    def bash(*args, **kw):
        window = Other(tmp_path / "proj")
        assert "Replaced" in window("str_replace", "api.py", "TITLE", MULTIPLY + "TITLE")
        window.close()
        return real(*args, **kw)
    monkeypatch.setattr(local, "bash", bash)
    seen = test_review.run(tmp_path, monkeypatch, "PROBLEMS\napi.py:9 something", new=OLD.replace("TITLE", mine + "TITLE"), prompt="add divide, nothing else")
    change, theirs = seen["questions"][0].split("At the same time somebody else")
    assert "+def divide(a, b):" in change and "+def multiply" not in change
    assert "+def multiply(a, b):" in theirs and "never report" in theirs
    assert "leave it, whatever the report says" in seen["told"][0]


def _theirs(was, old, new):
    from swarm.context.review import _with_theirs
    return _with_theirs(was, old, new)


def test_their_lines_are_put_into_what_was_before():
    mine = OLD.replace("TITLE", "def divide(a, b): ...\n\n\nTITLE")
    assert _theirs(OLD, mine, mine.replace("TITLE", MULTIPLY + "TITLE")) == (OLD.replace("TITLE", MULTIPLY + "TITLE"), True)
    assert _theirs(OLD, OLD, OLD.replace("TITLE = 1", "TITLE = 2")) == (OLD.replace("TITLE = 1", "TITLE = 2"), True)
    now = OLD.replace("TITLE = 1", "TITLE = 2")
    assert _theirs(now, OLD, now) == (now, False)                               # was there when the agent began
    assert _theirs(OLD, mine, mine.replace("def divide(a, b): ...", "def divide(a, b): return 1")) == (OLD, True)        # in lines of the agent
    assert _theirs(OLD, OLD, OLD.replace("    return a + b\n", "")) == (OLD.replace("    return a + b\n", ""), True)
    assert _theirs("", "", "x\n") == ("x\n", True)


# ------------------------------------------------- the rest that writes ---

def test_taking_a_change_back_knows_the_text_from_just_before_the_edit(here, chat, other):
    """The user thought about the question for a while, and the other window wrote meanwhile."""
    h, _ = chat
    h.ce.changes.record_before_edit(here, "app.py")
    other("str_replace", "app.py", "A = 1", "A = 2")
    _mine(h, here, "str_replace", "app.py", "C = 1", "C = 3")
    h.ce.changes.revert_file(here, "app.py")
    assert (here / "app.py").read_text() == "A = 2\nB = 1\nC = 1\n"


def test_the_formatter_does_not_write_over_the_other(here, other):
    from swarm.context.edits import _put
    was = (here / "app.py").read_bytes().decode()
    other("str_replace", "app.py", "A = 1", "A = 2")
    assert not _put(here / "app.py", was, b"formatted") and "A = 2" in (here / "app.py").read_text()


def test_the_lock_costs_nothing_to_speak_of(here):
    """The work of it. Not the pause in which one that takes the same file again at once lets others go first: a busy computer makes that longer."""
    began = time.process_time()
    for _ in range(100):
        with shared_files.hold(here / "app.py"):
            pass
    assert time.process_time() - began < 1
