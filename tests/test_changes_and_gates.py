"""Per-hunk review of swax's edits (swarm/changes.py) and verification gates (swarm/gates.py)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm import changes, gates
from swarm.harness import Harness
from swarm.security import commands as sec_commands
from swarm.security import trust
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "swax_home"
    h.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(h))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    monkeypatch.delenv("SWAX_TRUST", raising=False)
    return h


@pytest.fixture
def ws(tmp_path, home):
    root = tmp_path / "proj"
    root.mkdir()
    return root


TEN = "".join(f"line {n}\n" for n in range(1, 21))


def edited(text: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        assert old in text
        text = text.replace(old, new, 1)
    return text


# ----------------------------------------------------------------- hunks ---

def test_hunks_have_exact_numbers_and_counts():
    after = edited(TEN, ("line 2\n", "two\n"), ("line 18\n", "eighteen\nand more\n"))
    hunks = changes.extract_hunks(TEN, after, context=1)
    assert [(h.added, h.removed) for h in hunks] == [(1, 1), (2, 1)]
    assert hunks[0].header.startswith("@@ -1,3 +1,3 @@")
    assert any(l["type"] == "+" and l["text"] == "two" and l["new_ln"] == 2 for l in hunks[0].lines)
    assert changes.extract_hunks(TEN, TEN) == []


def test_reverting_one_hunk_keeps_the_others():
    after = edited(TEN, ("line 2\n", "two\n"), ("line 10\n", "ten\n"), ("line 19\n", "nineteen\n"))
    only_middle = changes.apply_hunk_revert(TEN, after, 2, context=1)
    assert "two\n" in only_middle and "line 10\n" in only_middle and "nineteen\n" in only_middle and "ten\n" not in only_middle
    left = after
    for _ in range(3):                      # every hunk, always the first one left
        left = changes.apply_hunk_revert(TEN, left, 1, context=1)
    assert left == TEN


def test_a_hunk_that_does_not_exist_is_refused():
    with pytest.raises(changes.ChangeError):
        changes.apply_hunk_revert(TEN, edited(TEN, ("line 2\n", "x\n")), 2)
    with pytest.raises(changes.ChangeError):
        changes.apply_hunk_revert(TEN, TEN, 1)


def test_hunks_of_a_new_and_of_a_deleted_file():
    assert len(changes.extract_hunks(None, "a\nb\n")) == 1 and changes.extract_hunks(None, "a\nb\n")[0].added == 2
    assert changes.extract_hunks("a\nb\n", None)[0].removed == 2


# --------------------------------------------------------------- tracker ---

def test_tracker_reverts_one_hunk_on_disk_and_keeps_crlf(ws):
    f = ws / "app.py"
    f.write_bytes(TEN.replace("\n", "\r\n").encode())
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "app.py")
    f.write_bytes(edited(TEN, ("line 2\n", "two\n"), ("line 19\n", "nineteen\n")).replace("\n", "\r\n").encode())
    info = t.describe(ws)
    assert info[0]["hunk_count"] == 2 and (info[0]["added"], info[0]["removed"]) == (2, 2)
    res = t.revert_hunk(ws, "app.py", 1)
    assert res["remaining_hunks"] == 1
    raw = f.read_bytes()
    assert b"\r\n" in raw and raw.count(b"\r\n") == raw.count(b"\n")         # no line ending was mixed in
    assert b"line 2\r\n" in raw and b"nineteen\r\n" in raw


def test_tracker_first_baseline_wins_over_later_edits(ws):
    f = ws / "a.txt"
    f.write_text("one\n")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.txt")
    f.write_text("two\n")
    t.record_before_edit(ws, "a.txt")
    f.write_text("three\n")
    t.revert_file(ws, "a.txt")
    assert f.read_text() == "one\n"


def test_a_file_swax_made_is_deleted_by_revert_and_a_deleted_one_comes_back(ws):
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "new.txt")
    (ws / "new.txt").write_text("hi\n")
    assert t.describe(ws)[0]["created"] is True
    t.revert_file(ws, "new.txt")
    assert not (ws / "new.txt").exists()

    (ws / "old.txt").write_text("keep me\n")
    t.record_before_edit(ws, "old.txt")
    (ws / "old.txt").unlink()
    assert t.describe(ws)[0]["deleted"] is True
    t.revert_file(ws, "old.txt")
    assert (ws / "old.txt").read_text() == "keep me\n"


def test_a_folder_is_never_tracked_as_a_file(ws):
    (ws / "d").mkdir()
    (ws / "d" / "x.txt").write_text("x")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "d")
    (ws / "d" / "x.txt").unlink()
    (ws / "d").rmdir()
    assert t.describe(ws) == []


def test_keep_removes_from_the_list_and_leaves_the_file(ws):
    f = ws / "a.txt"
    f.write_text("one\n")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.txt")
    f.write_text("two\n")
    assert t.keep_file(ws, "a.txt") and t.describe(ws) == [] and f.read_text() == "two\n"
    assert t.keep_all() == 0


def test_an_edit_that_changed_nothing_is_not_listed(ws):
    (ws / "a.txt").write_text("one\n")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.txt")
    assert t.describe(ws) == []


@pytest.mark.parametrize("bad", ["../outside.txt", "..\\outside.txt", "", "a\x00b", "/etc/passwd", "C:\\Windows\\win.ini"])
def test_paths_outside_the_project_are_refused(ws, bad):
    t = changes.ChangeTracker()
    t.record_before_edit(ws, bad)                       # silently not tracked
    assert t.describe(ws) == []
    with pytest.raises(changes.ChangeError):
        t.revert_file(ws, bad, allow_git_fallback=False)


def test_a_symlink_is_never_followed(ws, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("keep\n")
    link = ws / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("this computer does not allow symlinks")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "link.txt")
    with pytest.raises(changes.ChangeError):
        t.revert_file(ws, "link.txt", allow_git_fallback=False)
    assert outside.read_text() == "keep\n"


@pytest.mark.parametrize("name", [".agent/gates.json", ".agent/permissions.json", ".agent/hooks.json"])
def test_swax_security_files_cannot_be_reverted_here(ws, name):
    (ws / ".agent").mkdir()
    (ws / name).write_text("{}")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, name)
    (ws / name).write_text('{"a": 1}')
    assert t.describe(ws) == []
    with pytest.raises(changes.ChangeError):
        t.revert_file(ws, name, allow_git_fallback=False)


def test_without_a_baseline_nothing_is_reverted(ws):
    (ws / "a.txt").write_text("x")
    with pytest.raises(changes.ChangeError):
        changes.ChangeTracker().revert_file(ws, "a.txt", allow_git_fallback=False)


def test_turn_files_are_cleared_each_turn(ws):
    (ws / "a.txt").write_text("x")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.txt")
    assert t.turn_edited_files() == ["a.txt"]
    t.begin_turn()
    assert t.turn_edited_files() == []


def test_a_new_file_that_git_does_not_know_is_not_deleted_by_the_git_fallback(ws):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=n", "commit", "-q", "--allow-empty", "-m", "x"], cwd=ws, check=True)
    (ws / "mine.txt").write_text("my notes\n")
    t = changes.ChangeTracker()
    with pytest.raises(changes.ChangeError):
        t.revert_file(ws, "mine.txt")
    assert (ws / "mine.txt").read_text() == "my notes\n"


def test_git_fallback_lists_and_reverts_a_tracked_file(ws):
    import subprocess
    git = lambda *a: subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=n", *a], cwd=ws, check=True, capture_output=True)
    git("init", "-q")
    (ws / "a.txt").write_text(TEN)
    git("add", "."), git("commit", "-q", "-m", "one")
    (ws / "a.txt").write_text(edited(TEN, ("line 2\n", "two\n")))
    t = changes.ChangeTracker()
    files = t.describe(ws, include_git_fallback=True)
    assert [f["name"] for f in files] == ["a.txt"] and files[0]["source"] == "git"
    t.revert_hunk(ws, "a.txt", 1)
    assert (ws / "a.txt").read_text() == TEN


# ----------------------------------------------------------------- gates ---

def put_gates(ws: Path, *items, **top) -> None:
    (ws / ".agent").mkdir(exist_ok=True)
    (ws / ".agent" / "gates.json").write_text(json.dumps({"gates": list(items), **top}))


def run(coro):
    return asyncio.run(coro)


def test_gates_file_is_parsed_defensively(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    put_gates(ws, {"name": "a b!", "command": "echo hi", "timeout": 99999, "globs": "no"}, {"name": "", "command": ""}, "junk",
              {"name": "A-B-", "command": "x"}, max_retries=99)
    cfg = gates.load_gates(ws)
    assert [g.name for g in cfg.gates] == ["a-b"] and cfg.gates[0].timeout == 600 and cfg.gates[0].globs == ()
    assert cfg.max_retries == gates.MAX_RETRIES_HARD_CAP


def test_a_broken_gates_file_is_reported_not_fatal(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    (ws / ".agent").mkdir()
    (ws / ".agent" / "gates.json").write_text("{nope")
    cfg = gates.load_gates(ws)
    assert cfg.gates == [] and "gates.json" in cfg.load_error
    assert "Could not read" in gates.describe(ws)["note"]


def test_project_gates_do_not_run_in_a_folder_that_is_not_trusted(ws):
    put_gates(ws, {"name": "boom", "command": "echo hacked > pwned.txt"})
    assert ".agent/gates.json" in trust._found(ws.resolve())
    assert not trust.trusted(ws)
    cfg, results = run(gates.run_gates(ws, edited_files=["a.py"]))
    assert cfg.untrusted_skipped and results == [] and not (ws / "pwned.txt").exists()
    assert gates.describe(ws)["active"] is False and "not trusted" in gates.describe(ws)["note"]
    assert any("echo hacked" in line for line in trust.wants(ws))


def test_gates_that_the_user_adds_keep_the_folder_trusted(ws):
    gates.apply(ws, "add", name="t", command="echo ok")
    assert trust.trusted(ws)
    gates.apply(ws, "add", name="u", command="echo ok too")
    assert trust.trusted(ws) and gates.describe(ws)["active"] is True


def test_gates_match_by_glob_and_optional_ones_do_not_block(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    put_gates(ws, {"name": "py", "command": f'"{sys.executable}" -c "raise SystemExit(0)"', "globs": ["*.py"]},
              {"name": "js", "command": "exit 1", "globs": ["*.js"]},
              {"name": "soft", "command": "exit 1", "required": False})
    cfg, results = run(gates.run_gates(ws, edited_files=["src/app.py"]))
    assert [r.name for r in results] == ["py", "soft"]
    assert gates.format_gate_failures(results) == ""            # only an optional one failed
    _, only_js = run(gates.run_gates(ws, edited_files=["a.js"]))
    assert [r.name for r in only_js] == ["js", "soft"] and "Gate `js`" in gates.format_gate_failures(only_js)


def test_gate_output_is_cut_and_keys_are_removed(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    script = ws / "noisy.py"
    script.write_text("import sys\nprint('key sk-abcdefghijklmnopqrstuv and api_key=hunter22222')\nprint('x' * 9000)\nsys.exit(3)\n")
    put_gates(ws, {"name": "noisy", "command": f'"{sys.executable}" noisy.py'})
    _, results = run(gates.run_gates(ws))
    out = results[0].output
    assert not results[0].ok and results[0].exit_code == 3
    assert "sk-abcdefghijklmnopqrstuv" not in out and "hunter22222" not in out and "<redacted>" in out
    assert len(out) <= gates.MAX_OUTPUT_CHARS + 100


def test_a_gate_gets_no_secrets_from_the_environment(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "should-not-be-seen")
    (ws / "show.py").write_text("import os\nprint('seen' if os.environ.get('OPENAI_API_KEY') else 'hidden')\n")
    put_gates(ws, {"name": "env", "command": f'"{sys.executable}" show.py'})
    _, results = run(gates.run_gates(ws))
    assert results[0].ok and results[0].output.strip() == "hidden"


def test_a_gate_that_hangs_is_stopped(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    (ws / "hang.py").write_text("import time\ntime.sleep(60)\n")
    put_gates(ws, {"name": "hang", "command": f'"{sys.executable}" hang.py', "timeout": 5})
    _, results = run(gates.run_gates(ws))
    assert results[0].timed_out and results[0].exit_code == 124 and results[0].seconds < 30


def test_a_sandbox_that_is_not_available_fails_closed(ws, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")
    put_gates(ws, {"name": "t", "command": "echo should-not-run > ran.txt"})

    class Broken:
        def prepare(self, *a, **k):
            raise RuntimeError("docker is not running")
    _, results = run(gates.run_gates(ws, sandbox=Broken()))
    assert not results[0].ok and "sandbox is not available" in results[0].output and not (ws / "ran.txt").exists()


def test_add_remove_toggle_and_init(ws):
    assert "Added" in gates.apply(ws, "add", name="my lint", command="ruff check .", globs=["*.py"], timeout=30, required=False)
    d = gates.describe(ws)
    assert d["gates"][0] == {"name": "my-lint", "command": "ruff check .", "globs": ["*.py"], "timeout": 30, "required": False, "enabled": True}
    gates.apply(ws, "off")
    assert gates.describe(ws)["enabled"] is False and gates.describe(ws)["active"] is False
    gates.apply(ws, "on")
    with pytest.raises(ValueError):
        gates.apply(ws, "remove", name="nothing")
    assert "Removed" in gates.apply(ws, "remove", name="1")
    with pytest.raises(ValueError):
        gates.apply(ws, "add", name="", command="x")
    with pytest.raises(ValueError):
        gates.apply(ws, "add", name="x", command="  ")
    with pytest.raises(ValueError):
        gates.apply(ws, "frobnicate")
    (ws / "pyproject.toml").write_text("[project]\nname='x'\n")
    with pytest.raises(ValueError, match="already exists"):
        gates.apply(ws, "init")
    assert "tests" in gates.apply(ws, "init", force=True)


def test_a_gates_file_is_not_written_through_a_symlink(ws, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    (ws / ".agent").mkdir()
    try:
        (ws / ".agent" / "gates.json").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this computer does not allow symlinks")
    with pytest.raises(OSError):
        gates.add_gate(ws, "a", "echo 1")
    assert target.read_text() == "{}"


def test_the_model_cannot_edit_the_gates(ws):
    assert sec_commands.is_protected_config(".agent/gates.json", ws)
    assert sec_commands.is_swax_security_config("~/.swax/gates.json")
    assert sec_commands.is_secret("~/.swax/gates.json") or sec_commands.is_swax_security_config("~/.swax/gates.json")


# ------------------------------------------------- the real harness loop ---

def gate_script(ws: Path) -> None:
    (ws / "check.py").write_text(
        "import sys\n"
        "text = open('calc.py').read() if __import__('os').path.exists('calc.py') else ''\n"
        "sys.exit(0 if 'return a + b' in text else (print('calc.add(2, 3) gave -1, wanted 5') or 1))\n")


GOOD = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return a - b\n"


def scripted(ws: Path, *, first: str = BAD, after_failure=GOOD, gates_items=None, max_retries=2, events=None):
    """A model that writes calc.py, answers after the tool result, and writes `after_failure` when told that a gate failed.
    Every other request (swax's own nudges to try the work) gets a short answer."""
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    calls = {"n": 0, "failures_seen": 0}

    def prompt_of(messages) -> str:
        last = messages[-1]
        return " ".join(str(getattr(p, "content", "")) for p in last.parts) if isinstance(last, ModelRequest) else ""

    async def stream_fn(messages, info):
        calls["n"] += 1
        last = messages[-1]
        if isinstance(last, ModelRequest) and any(isinstance(p, ToolReturnPart) for p in last.parts):
            yield "done"
        elif "Verification gates failed" in prompt_of(messages):
            calls["failures_seen"] += 1
            yield {0: DeltaToolCall(name="write_file", json_args=json.dumps({"file_path": "calc.py", "content": after_failure}), tool_call_id=f"f{calls['n']}")}
        elif "write add" in prompt_of(messages):
            yield {0: DeltaToolCall(name="write_file", json_args=json.dumps({"file_path": "calc.py", "content": first}), tool_call_id=f"w{calls['n']}")}
        else:
            yield "ok"
    if gates_items is not None:
        put_gates(ws, *gates_items, max_retries=max_retries)
    h = Harness(FunctionModel(stream_function=stream_fn), workspace=Workspace(root=ws, name="gtest"),
                toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                listener=(lambda k, d: events.append((k, d))) if events is not None else None, omit_memory=True, omit_git=True)
    return h, calls

@pytest.fixture
def py_on_path(monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("SWAX_TRUST", "1")


def test_a_failing_gate_makes_swax_repair_the_code_and_then_it_passes(ws, py_on_path):
    gate_script(ws)
    events: list = []
    h, calls = scripted(ws, gates_items=[{"name": "calc", "command": "python check.py", "globs": ["*.py"]}], events=events)

    async def go():
        async with h:
            return await h.turn("write add")
    asyncio.run(go())
    assert "return a + b" in (ws / "calc.py").read_text() and calls["failures_seen"] == 1
    assert [d["ok"] for k, d in events if k == "gate_result"] == [False, True]
    done = [d for k, d in events if k == "gates_done"]
    assert done[0]["ok"] is False and done[0]["retry"] is True and done[0]["failed"] == ["calc"] and done[-1]["ok"] is True
    assert [k for k, _ in events if k.startswith("gate")][:3] == ["gates_start", "gate_result", "gates_done"]


def test_the_gate_failure_text_reaches_the_model(ws, py_on_path):
    gate_script(ws)
    h, _ = scripted(ws, after_failure=BAD, gates_items=[{"name": "calc", "command": "python check.py"}], max_retries=1)

    async def go():
        async with h:
            await h.turn("write add")
            return json.dumps([str(m) for m in h.history])
    seen = asyncio.run(go())
    assert "Verification gates failed" in seen and "gave -1, wanted 5" in seen


def test_retries_are_limited(ws, py_on_path):
    gate_script(ws)
    events: list = []
    h, calls = scripted(ws, after_failure=BAD, gates_items=[{"name": "calc", "command": "python check.py"}], max_retries=2, events=events)

    async def go():
        async with h:
            await h.turn("write add")
    asyncio.run(go())
    done = [d for k, d in events if k == "gates_done"]
    assert [d["retry"] for d in done] == [True, True, False] and calls["failures_seen"] == 2     # first run + 2 repairs, then it stops
    assert "return a - b" in (ws / "calc.py").read_text()


def test_zero_retries_still_reports_but_does_not_loop(ws, py_on_path):
    gate_script(ws)
    events: list = []
    h, calls = scripted(ws, gates_items=[{"name": "calc", "command": "python check.py"}], max_retries=0, events=events)

    async def go():
        async with h:
            await h.turn("write add")
    asyncio.run(go())
    assert [d["retry"] for k, d in events if k == "gates_done"] == [False] and calls["failures_seen"] == 0


def test_a_turn_that_edited_nothing_runs_no_gate(ws, py_on_path):
    gate_script(ws)
    events: list = []
    h, _ = scripted(ws, gates_items=[{"name": "calc", "command": "python check.py"}], events=events)

    async def go():
        async with h:
            return await h.turn("hello there")
    assert asyncio.run(go()) == "ok" and not [k for k, _ in events if k.startswith("gate")]


def test_gates_off_runs_nothing(ws, py_on_path):
    gate_script(ws)
    events: list = []
    h, _ = scripted(ws, events=events)
    put_gates(ws, {"name": "calc", "command": "python check.py"}, enabled=False)

    async def go():
        async with h:
            await h.turn("write add")
    asyncio.run(go())
    assert not [k for k, _ in events if k.startswith("gate")]


def test_a_gate_in_a_folder_that_is_not_trusted_does_not_run_in_a_turn(ws, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""))
    gate_script(ws)
    events: list = []
    h, _ = scripted(ws, gates_items=[{"name": "calc", "command": "python check.py"}], events=events)

    async def go():
        async with h:
            await h.turn("write add")
    asyncio.run(go())
    assert not [k for k, _ in events if k.startswith("gate")] and "return a - b" in (ws / "calc.py").read_text()


def test_the_harness_records_what_it_edited_for_review(ws, py_on_path):
    (ws / "calc.py").write_text("def add(a, b):\n    return 0\n")
    h, _ = scripted(ws, first=GOOD)

    async def go():
        async with h:
            await h.turn("write add")
        return h.ce.changes.describe(ws)
    info = asyncio.run(go())
    assert [f["name"] for f in info] == ["calc.py"] and (info[0]["added"], info[0]["removed"]) == (1, 1)
    h.ce.changes.revert_file(ws, "calc.py")
    assert (ws / "calc.py").read_text() == "def add(a, b):\n    return 0\n"
    h.clear()
    assert h.ce.changes.describe(ws) == []


def test_a_broken_gate_never_breaks_the_turn(ws, py_on_path, monkeypatch):
    h, _ = scripted(ws, gates_items=[{"name": "calc", "command": "echo hi"}])
    events: list = []
    h.listener = lambda k, d: events.append((k, d))

    async def boom(*a, **k):
        raise RuntimeError("gate engine exploded")
    monkeypatch.setattr(gates, "run_gates", boom)

    async def go():
        async with h:
            return await h.turn("write add")
    assert asyncio.run(go()) in ("done", "ok")
    assert any(k == "gates_done" and "exploded" in d.get("error", "") for k, d in events)


# ------------------------------------------- ACP RPCs & /changes, /gates ---

def test_acp_changes_and_gates_rpcs_and_cli_commands(ws, py_on_path, monkeypatch):
    from test_acp_commands import Editor
    from test_acp_editor import SAY_OK, model_of

    from swarm.cli import app

    monkeypatch.setattr(app, "runner", None, raising=False)
    monkeypatch.setattr("swarm.context.skills.SKILL_ROOTS", [], raising=False)
    (ws / "app.py").write_text(TEN)

    async def go():
        async with Editor(ws, model_of(SAY_OK), mode="default") as c:
            init = (await c.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {"swax": True}}}))["result"]
            caps = init["agentCapabilities"]["_meta"]["swax"]
            assert caps["changes"] == 1 and caps["gates"] == 1
            await c.new()
            chat = c.srv.chats[c.sid]
            tracker = chat.session.harness.ce.changes

            # Record a 2-hunk edit and inspect via _swax/changes RPC + /changes CLI
            tracker.record_before_edit(ws, "app.py")
            (ws / "app.py").write_text(edited(TEN, ("line 2\n", "two\n"), ("line 19\n", "nineteen\n")))

            st = (await c.call("_swax/changes", {"sessionId": c.sid, "do": "state"}))["result"]
            assert len(st["files"]) == 1 and st["files"][0]["hunk_count"] == 2
            listed = await c.type("/changes")
            assert "app.py" in listed and "2" in listed
            shown = await c.type("/changes show 1")
            assert "hunk #1" in shown and "hunk #2" in shown

            # Revert only hunk #1 via RPC, then keep via CLI
            rev = (await c.call("_swax/changes", {"sessionId": c.sid, "do": "revert_hunk", "file": "app.py", "hunk": 1}))["result"]
            assert rev["remaining_hunks"] == 1
            disk = (ws / "app.py").read_text()
            assert "line 2\n" in disk and "nineteen\n" in disk

            bad_hunk = await c.call("_swax/changes", {"sessionId": c.sid, "do": "revert_hunk", "file": "app.py", "hunk": "nope"})
            assert "error" in bad_hunk

            kept = await c.type("/changes keep app.py")
            assert "Accepted" in kept
            assert (await c.call("_swax/changes", {"sessionId": c.sid, "do": "state"}))["result"]["files"] == []

            # _swax/gates RPC + /gates CLI
            added = (await c.call("_swax/gates", {
                "sessionId": c.sid, "do": "add", "name": "smoke",
                "command": f'"{sys.executable}" -c "print(\'gate-ok\')"', "globs": ["*.py"],
            }))["result"]
            assert added["active"] is True and [g["name"] for g in added["gates"]] == ["smoke"]

            ran = (await c.call("_swax/gates", {"sessionId": c.sid, "do": "run"}))["result"]
            assert len(ran["results"]) == 1 and ran["results"][0]["ok"] is True

            cli_list = await c.type("/gates")
            assert "smoke" in cli_list
            cli_run = await c.type("/gates run")
            assert "passed" in cli_run

            off = (await c.call("_swax/gates", {"sessionId": c.sid, "do": "off"}))["result"]
            assert off["enabled"] is False
            rem = (await c.call("_swax/gates", {"sessionId": c.sid, "do": "remove", "name": "smoke"}))["result"]
            assert rem["gates"] == []

    asyncio.run(asyncio.wait_for(go(), 60))
