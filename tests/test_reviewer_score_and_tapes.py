"""The reader of a change is measured on changes with a known answer, and the record of a turn survives a crash."""
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from swarm import updater
from swarm.bus import EventBus
from swarm.context.review import Review
from swarm.evals import reviewer
from swarm.evals.replay import ReplayRecorder, ReplayStore, SessionTape
from swarm.evals.reviewer_cases import CHANGES
from swarm.evals.runner import EvalRunner, unknown_suite

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_REVIEW", raising=False)
    return tmp_path / "home"


# ---- the known changes

def works(change, files, folder):
    folder.mkdir()
    for name, text in {**change.before, **files}.items():
        (folder / name).write_text(text, encoding="utf-8")
    check = folder / ("_check.js" if change.js else "_check.py")
    check.write_text(change.check, encoding="utf-8")
    return subprocess.run(["node" if change.js else sys.executable, check.name], cwd=folder, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("change", CHANGES, ids=lambda c: c.id)
def test_the_known_answer_is_true(change, tmp_path):
    """A change with a fault does not do what was asked for. A right one does, and the code from before did not."""
    import shutil
    if change.js and not shutil.which("node"):
        pytest.skip("no node here")
    after = works(change, change.after, tmp_path / "after")
    assert (after.returncode == 0) == (not change.found), after.stderr
    assert "SyntaxError" not in after.stderr
    assert works(change, {}, tmp_path / "before").returncode != 0
    assert bool(change.found) == bool(change.fault)


def test_there_are_enough_of_both_and_no_name_twice():
    assert sum(bool(c.found) for c in CHANGES) >= 12 and sum(not c.found for c in CHANGES) >= 8 and len({c.id for c in CHANGES}) == len(CHANGES)


@pytest.mark.parametrize("change", [c for c in CHANGES if c.found], ids=lambda c: c.id)
def test_its_own_fault_counts_and_idle_talk_does_not(change):
    assert reviewer.judge(change, f"x.py:3: {change.fault}")[0]
    for other in ("The function has no docstring.", "x.py:1: a type hint would be nicer", ""):
        assert not reviewer.judge(change, other)[0], other


def test_any_point_about_a_right_change_is_invented():
    right = next(c for c in CHANGES if not c.found)
    assert reviewer.judge(right, "")[0] and not reviewer.judge(right, "notes.py:9: page 1 is skipped")[0]


# ---- a run of it

def reader_model(answer):
    """`answer(question)`: what the reader says."""
    def text(messages):
        return answer("\n".join(str(getattr(p, "content", "")) for m in messages for p in m.parts))

    async def stream(messages, info):
        yield text(messages)
    return FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart(text(messages))]), stream_function=stream)


OK = "ASKED\nall of it -> here:1\nSAME\nnothing -> fine\nOK"


async def test_a_reader_that_always_says_ok_misses_every_fault(tmp_path):
    report = await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", models=[reader_model(lambda q: OK)])
    (row,) = report["reviewer"]
    assert (row["found"], row["faults"], row["invented"], row["right"], row["not_asked"]) == (0, 12, 0, 8, 0)
    assert report["version"] and report["summary"]["passed"] == 8


async def test_a_reader_that_always_complains_invents(tmp_path):
    report = await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", models=[reader_model(lambda q: OK[:-2] + "PROBLEMS\nx.py:1: I don't like the names")])
    (row,) = report["reviewer"]
    assert (row["found"], row["invented"]) == (0, 8)


async def test_a_good_reader_gets_all_of_it_and_sees_only_what_a_real_turn_shows(tmp_path):
    asked = []

    def answer(question):
        asked.append(question)
        plain = "".join("".join(line[1:].split()) for line in question.splitlines() if line[:1] in ("+", " "))      # the files as they are now
        seen = [c for c in CHANGES if c.wish in question and all("".join(text.split()) in plain for text in c.after.values())]
        case = max(seen, key=lambda c: len(c.after))            # the right change may hold all of the wrong one, and more
        case = case if case.found else None
        return OK[:-2] + f"PROBLEMS\n{next(iter(case.after))}:1: {case.fault}" if case else OK
    report = await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", models=[reader_model(answer)])
    (row,) = report["reviewer"]
    assert (row["found"], row["invented"]) == (12, 0), [(r["case_id"], r["error"]) for r in report["results"] if not r["passed"]]
    assert all(not any(c.fault in q or c.check in q for c in CHANGES if c.fault) for q in asked)         # the answer is not in the question


async def test_a_model_that_does_not_answer_is_not_counted_as_wrong(tmp_path):
    def broken(question):
        raise RuntimeError("no such model")
    report = await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", models=[reader_model(broken)], only=["first-page", "right-pages"])
    assert report["reviewer"][0] == {"model": report["reviewer"][0]["model"], "faults": 0, "found": 0, "right": 0, "invented": 0, "not_asked": 2}
    assert report["summary"]["not_run"] == 2


async def test_without_a_model_it_says_so_and_runs_nothing(tmp_path):
    report = await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", offline=True, limit=3)
    assert report["summary"]["not_run"] == 3 and "needs a model" in report["results"][0]["error"]
    assert unknown_suite("reviewer") == ""
    with pytest.raises(ValueError, match="first-page"):
        await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", only=["nope"])


async def test_the_report_says_it_in_one_line(tmp_path, capsys):
    from swarm.cli import gui
    report = await EvalRunner(reports_dir=tmp_path / "r").run_suite("reviewer", models=[reader_model(lambda q: OK)], only=["first-page", "right-pages"])
    gui.show_eval_report(report)
    text = " ".join(capsys.readouterr().out.split())
    assert "found 0 of 1 faults, missed 1" in text and "0 of 1 right changes" in text


# ---- records of turns

def recorder(tmp_path):
    hub = SimpleNamespace(events=EventBus(), sessions={})
    return hub.events, ReplayRecorder(hub, base_dir=tmp_path / "tapes"), ReplayStore(tmp_path / "tapes")


def test_a_tape_says_which_swax_it_was(tmp_path):
    events, _, store = recorder(tmp_path)
    events.publish("main", "turn_start", {"prompt": "hi"})
    events.publish("main", "done", {"tokens": 5})
    events.publish("main", "idle", {})
    tape = store.load()
    assert tape.version == updater.build_version() and tape.version.startswith(updater.package_version()) and tape.outcome == "done" and not tape.pid
    assert store.inspect()["version"] == tape.version


def test_an_old_tape_without_a_version_can_still_be_read(tmp_path):
    store = ReplayStore(tmp_path)
    (tmp_path / "old.json").write_text(json.dumps({"tape_id": "old", "outcome": "done", "prompt": "x"}), encoding="utf-8")
    assert store.load("old").version == "" and not store.load("old").failed


def test_the_version_names_the_commit_of_a_git_folder(tmp_path, monkeypatch):
    sha = "0123456789abcdef0123456789abcdef01234567"
    package = tmp_path / "swarm"
    package.mkdir()
    monkeypatch.setattr(updater, "__file__", str(package / "updater.py"))
    of = updater.build_version.__wrapped__
    plain = of()
    assert "+" not in plain
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    assert of() == plain                                            # no commit yet
    (git / "packed-refs").write_text(f"# pack-refs with: peeled\n{sha} refs/heads/main\n")
    assert of() == f"{plain}+0123456"
    (git / "refs" / "heads" / "main").write_text("f" * 40 + "\n")
    assert of() == f"{plain}+fffffff"
    (git / "HEAD").write_text(sha)
    assert of() == f"{plain}+0123456"


def test_a_turn_is_on_the_disk_while_it_runs(tmp_path):
    events, rec, store = recorder(tmp_path)
    events.publish("main", "turn_start", {"prompt": "fix it"})
    assert store.load().outcome == "running" and not store.load().failed and not store.list(failed_only=True)
    events.publish("main", "step", {"step": 1, "text": "I look", "calls": [{"id": "a", "name": "bash", "args": {"command": "ls"}}]})
    assert store.load().steps[0]["calls"][0]["name"] == "bash"
    events.publish("main", "done", {})
    events.publish("main", "idle", {})
    assert len(store.list()) == 1 and store.load().outcome == "done" and rec.last_tape.outcome == "done"


def test_a_turn_of_a_swax_that_was_killed_is_kept(tmp_path, capsys):
    script = tmp_path / "run.py"
    script.write_text(textwrap.dedent(f"""
        import sys, time; sys.path[:0] = [{str(Path(__file__).parents[1])!r}]
        from types import SimpleNamespace
        from pathlib import Path
        from swarm.bus import EventBus
        from swarm.evals.replay import ReplayRecorder
        hub = SimpleNamespace(events=EventBus(), sessions={{}})
        ReplayRecorder(hub, base_dir=Path({str(tmp_path / 'tapes')!r}))
        hub.events.publish("main", "turn_start", {{"prompt": "deploy it"}})
        hub.events.publish("main", "step", {{"step": 1, "text": "", "calls": [{{"id": "a", "name": "bash", "args": {{"command": "deploy"}}}}]}})
        print("there", flush=True)
        time.sleep(60)
    """), encoding="utf-8")
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, env=dict(os.environ))
    store = ReplayStore(tmp_path / "tapes")
    try:
        assert p.stdout.readline().strip() == b"there"
        assert store.load().outcome == "running"
    finally:
        p.kill()
        p.wait(10)
    tape = store.load("latest-failed")
    assert tape.outcome == "cut_off" and "middle of this turn" in tape.failure_reason and tape.steps[0]["calls"][0]["args"] == {"command": "deploy"}
    from swarm.cli import gui
    gui.show_replay_list(store.list())
    gui.show_replay_timeline(store.inspect())
    assert "cut off" in capsys.readouterr().out


def test_a_number_of_a_process_that_is_somebody_else_now(tmp_path):
    raw = {"tape_id": "t", "outcome": "running", "pid": os.getpid(), "pid_started": "another time"}
    assert SessionTape.from_dict(raw).outcome == "cut_off"


def test_keys_are_not_in_a_tape(tmp_path):
    key = "sk-ant-api03-" + "Ab3dEf6hIj" * 9
    events, _, store = recorder(tmp_path)
    events.publish("main", "turn_start", {"prompt": f"use {key}"})
    events.publish("main", "step", {"step": 1, "text": f"I use {key}", "calls": [{"id": "a", "name": "bash", "args": {"command": f"export K={key}"}}]})
    events.publish("main", "answer", {"text": f"it is {key}"})
    events.publish("main", "idle", {})
    assert key not in (tmp_path / "tapes" / f"{store.load().tape_id}.json").read_text(encoding="utf-8")


def test_a_disk_that_is_full_ends_no_turn(tmp_path, monkeypatch):
    events, rec, store = recorder(tmp_path)

    def full(*_):
        raise OSError("No space left on device")
    with monkeypatch.context() as m:
        m.setattr(rec.store, "save", full)
        events.publish("main", "turn_start", {"prompt": "x"})
        events.publish("main", "step", {"step": 1, "calls": []})
        assert "No space" in rec.save_error
    events.publish("main", "idle", {})
    assert rec.save_error == "" and len(store.list()) == 1


def test_a_long_turn_does_not_spend_its_time_on_the_tape(tmp_path):
    events, rec, store = recorder(tmp_path)
    saves = []
    real = rec.store.save
    rec.store.save = lambda tape: saves.append(1) or real(tape)
    events.publish("main", "turn_start", {"prompt": "x"})
    began = time.perf_counter()
    for n in range(300):
        events.publish("main", "tool_result", {"tool": "read_file", "result": "x" * 1400})
    assert time.perf_counter() - began < 10 and len(saves) < 150


def test_the_reader_is_the_one_of_a_real_turn():
    assert Review._points(OK) == ("", True)


@pytest.mark.parametrize("end", ["PROBLEMS\nnone\n\nOK", "PROBLEMS\nNone.", "**PROBLEMS**\n- no problems found", "PROBLEMS: none", "PROBLEMS\nNothing to report"])
def test_problems_and_then_none_is_no_problem(end):
    """The free model of a live run wrote it so, and the agent was sent back to work for the word "none"."""
    assert Review._points("ASKED\nall of it -> here:1\nSAME\nnothing -> fine\n" + end) == ("", True)


def test_a_real_problem_beside_a_none_is_kept():
    found, _ = Review._points("ASKED\na -> b:1\nPROBLEMS\na.py:3: none of the rows is shown\nnone")
    assert "none of the rows is shown" in found
