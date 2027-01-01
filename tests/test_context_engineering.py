"""ContextEngineering + Toolbox, tested with FunctionModel: no real model calls.

uv run pytest -q
"""
import os
import sys
from pathlib import Path

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import RunCancelled
from pydantic_ai.messages import (
    CompactionPart,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from swarm.context import scratch
from swarm.context.engineering import (SKIPPED, STUB_PREFIX, ContextEngineering, LiveContextPart, Meter,
                                      OutsideChangesPart, trim)
from swarm.harness import Harness
from swarm.tools.toolbox import Toolbox

ECHO_SERVER = Path(__file__).with_name("mcp_echo_server.py")


# ----------------------------------------------------------------- helpers ---

class Script:
    """A fake model: answers with the given responses in order, and records what it was sent."""

    def __init__(self, *steps):
        self.steps, self.seen, self.infos = steps, [], []

    def __call__(self, messages, info):
        self.seen.append(list(messages))
        self.infos.append(info)
        step = self.steps[min(len(self.seen), len(self.steps)) - 1]
        return step(messages, info) if callable(step) else step


def fm(answer):
    """A FunctionModel that can also stream, built from a function that returns a ModelResponse."""
    from pydantic_ai.models.function import DeltaToolCall

    async def stream(messages, info):
        response = answer(messages, info)
        for p in response.parts:
            if isinstance(p, TextPart):
                yield p.content
        tool_calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        if tool_calls:
            yield {i: DeltaToolCall(name=p.tool_name, json_args=p.args_as_json_str(), tool_call_id=p.tool_call_id)
                   for i, p in enumerate(tool_calls)}

    return FunctionModel(answer, stream_function=stream)


def calls(*items):
    return ModelResponse(parts=[ToolCallPart(name, args) for name, args in items])


def text(t):
    return ModelResponse(parts=[TextPart(t)])


def parts(messages, kind):
    return [p for m in messages for p in m.parts if isinstance(p, kind)]


def assert_valid(messages):
    """Every tool call has its result in the next request, and every result has its call."""
    for i, m in enumerate(messages):
        if isinstance(m, ModelResponse):
            ids = {p.tool_call_id for p in m.parts if isinstance(p, ToolCallPart)}
            if ids:
                nxt = messages[i + 1]
                assert isinstance(nxt, ModelRequest)
                if not nxt.parts and i + 2 == len(messages):
                    continue                          # a stopped run: calls pending, a new run resumes them
                assert ids <= {p.tool_call_id for p in nxt.parts if isinstance(p, (ToolReturnPart, RetryPromptPart))}
        else:
            ids = {p.tool_call_id for p in m.parts if isinstance(p, ToolReturnPart)}
            if ids:
                prev = messages[i - 1]
                assert isinstance(prev, ModelResponse)
                assert ids <= {p.tool_call_id for p in prev.parts if isinstance(p, ToolCallPart)}


def summarizer(record=None):
    def answer(messages, info):
        if record is not None:
            record.append(parts(messages, UserPromptPart)[-1].content)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "task": "the task", "done": ["read files"], "key_facts": ["fact"], "next_steps": ["go on"]})])
    return fm(answer)


async def drive(agent, ce, prompt, history=None):
    async with agent.iter(prompt, message_history=history) as run:
        ce.attach(run)
        try:
            async for _ in run:
                pass
        finally:
            ce.detach()
    return run.result


# -------------------------------------------------------------- 1 assemble ---

def test_system_prompt_is_stable_and_live_block_rides_on_each_request():
    ce = ContextEngineering(base_prompt="You are a test agent.")
    script = Script(calls(("ping", {})), text("done"))
    tools = FunctionToolset()

    @tools.tool_plain
    def ping() -> str:
        return "pong"

    agent = Agent(fm(script), toolsets=[tools], capabilities=[ce])
    result = agent.run_sync("hello")

    assert "You are a test agent." in script.infos[0].instructions
    assert "Available skills" in script.infos[0].instructions
    assert script.infos[0].instructions == script.infos[1].instructions        # same bytes: cache friendly
    for seen in script.seen:                     # a fresh block on every request, rendered as a system frame
        last = parts(seen[-1:], UserPromptPart)[-1].content
        assert last.startswith("<system>") and "time:" in last and "context:" in last
    # The history keeps the typed parts, request-scoped: later requests no longer show them.
    live = parts(result.all_messages(), LiveContextPart)
    assert len(live) == 2 and all(p.scope == "request" for p in live)
    assert "time:" not in parts(script.seen[1][:1], UserPromptPart)[-1].content


# ---------------------------------------------------------------- 3 filter ---

def test_big_tool_output_is_offloaded_to_scratch():
    ce = ContextEngineering()
    tools = FunctionToolset()

    @tools.tool_plain
    def dump() -> str:
        return "\n".join(f"row {i} " + "y" * 80 for i in range(200))

    agent = Agent(fm(Script(calls(("dump", {})), text("ok"))), toolsets=[tools], capabilities=[ce])
    result = agent.run_sync("go")
    ret = parts(result.all_messages(), ToolReturnPart)[0].content
    assert ret.startswith("[Large output") and "… 170 lines omitted …" in ret
    path = ret.split("saved in full to ")[1].split(". Preview")[0]
    assert Path(path).read_text(encoding="utf-8").count("\n") == 199


def test_local_tools_return_errors_and_files_are_tracked(tmp_path):
    ce = ContextEngineering()
    target = tmp_path / "a.txt"
    script = Script(calls(("write_file", {"file_path": str(target), "content": "v1"}),
                          ("read_file", {"file_path": str(tmp_path / "missing.txt")})), text("ok"))
    agent = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce])
    result = agent.run_sync("go")
    returns = {p.tool_name: p.content for p in parts(result.all_messages(), ToolReturnPart)}
    assert returns["read_file"].startswith("Error: FileNotFoundError")
    assert ce.freshness.stale() == []
    target.write_text("changed by someone else")
    import os
    os.utime(target, (1, 1))
    assert ce.freshness.stale() == [scratch.rel(target)]
    assert "changed since you last read them" in ce.live_block()


def _outside_edit(path, text="changed by someone else"):
    import os
    path.write_text(text)
    os.utime(path, (1, 1))                 # a clearly different modification time


def test_grep_results_are_tracked_but_never_hide_an_older_change(tmp_path):
    ce = ContextEngineering()
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_text("def alpha(): pass\n")
    b.write_text("def beta(): pass\n")
    def edit_b_then_grep(messages, info):    # b changes outside after it was read, before the grep
        _outside_edit(b, "def beta(): return 1\n")
        return calls(("grep", {"pattern": "def ", "path": str(tmp_path)}))

    script = Script(calls(("read_file", {"file_path": str(b)})), edit_b_then_grep, text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")

    assert str(a.resolve()) in ce.freshness.seen           # seen through grep only
    notices = _notices(result.all_messages())              # the grep did not hide b's change:
    assert len(notices) == 1 and "+def beta(): return 1" in notices[0]   # it arrived as a diff
    _outside_edit(a)
    assert ce.freshness.stale() == [scratch.rel(a)]


def test_the_agents_own_bash_edits_are_not_stale_but_outside_edits_stay(tmp_path):
    ce = ContextEngineering()
    mine, theirs, gone = tmp_path / "mine.txt", tmp_path / "theirs.txt", tmp_path / "gone.txt"
    for f in (mine, theirs, gone):
        f.write_text("v1")
    reads = [calls(("read_file", {"file_path": str(f)})) for f in (mine, theirs, gone)]

    def outside_then_bash(messages, info):
        _outside_edit(theirs)
        remove = "del" if sys.platform == "win32" else "rm"       # bash runs cmd.exe on Windows, sh elsewhere
        return calls(("bash", {"command": f'echo more>> "{mine}" && {remove} "{gone}"'}))

    script = Script(*reads, outside_then_bash, text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")

    assert "more" in mine.read_text() and not gone.exists()
    notices = _notices(result.all_messages())              # theirs only: mine is the agent's edit
    assert len(notices) == 1 and "theirs.txt" in notices[0] and "mine.txt" not in notices[0]
    assert "gone.txt" not in notices[0] and str(gone.resolve()) not in ce.freshness.seen


def test_mcp_file_tools_are_tracked_by_their_arguments(tmp_path):
    ce = ContextEngineering()
    read, listed = tmp_path / "read.md", tmp_path / "listed.md"
    read.write_text("x")
    listed.write_text("y")
    ce.track_files("fs_read_text_file", {"path": str(read)}, "x")
    ce.track_files("fs_get_file_info", {"path": str(listed)}, "info")
    ce.track_files("fs_read_multiple_files", {"paths": [str(listed)]}, "y")
    ce.track_files("fs_read_text_file", {"path": str(tmp_path / "nope")}, "Error: missing")
    assert {str(read.resolve()), str(listed.resolve())} == set(ce.freshness.seen)
    _outside_edit(read)
    assert ce.freshness.stale() == [scratch.rel(read)]


def test_files_named_in_a_bash_command_are_tracked(tmp_path):
    ce = ContextEngineering()
    shown, spaced, out = tmp_path / "shown.py", tmp_path / "my notes.txt", tmp_path / "out.txt"
    shown.write_text("print(1)\n")
    spaced.write_text("note\n")
    show = "type" if sys.platform == "win32" else "cat"
    command = f'{show} "{shown}" && {show} "{spaced}" > "{out}"'
    script = Script(calls(("bash", {"command": command})), text("ok"))
    Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")

    assert {str(p.resolve()) for p in (shown, spaced, out)} <= set(ce.freshness.seen)
    assert ce.freshness.stale() == []                       # out.txt was written by the agent itself
    _outside_edit(spaced)
    assert ce.freshness.stale() == [scratch.rel(spaced)]


def test_mcp_paths_are_found_under_any_argument_name(tmp_path):
    ce = ContextEngineering()
    a, b, c = (tmp_path / n for n in ("a.md", "b.md", "c.md"))
    for f in (a, b, c):
        f.write_text("x")
    ce.track_files("docs_open", {"target_file": str(a), "content": "line1\nline2 " + str(c)}, "ok")
    ce.track_files("docs_index", {"options": {"items": [{"uri": f"file://{b}"}]}}, "ok")
    assert {str(a.resolve()), str(b.resolve())} == set(ce.freshness.seen)   # c is inside content: skipped


def _git_repo(path, monkeypatch, **files):
    """A small committed repo, made the working directory."""
    import subprocess
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=path, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    for name, content in files.items():
        (path / name).write_text(content)
    git("add", "-A")
    git("commit", "-q", "-m", "start")
    monkeypatch.chdir(path)
    return git


def _notices(messages):
    return [p.content for p in parts(messages, OutsideChangesPart)]


def _seen_text(request):
    return "\n".join(str(p.content) for p in parts(request, UserPromptPart))


def test_an_outside_edit_while_the_agent_works_arrives_once_as_a_diff(tmp_path, monkeypatch):
    _git_repo(tmp_path, monkeypatch, **{"app.py": "import os\nMAX = 40\nprint(MAX)\n"})
    app = tmp_path / "app.py"
    ce = ContextEngineering()

    def edit_then_wait(messages, info):
        _outside_edit(app, "import os\nMAX = 60\nprint(MAX)\n")
        return calls(("glob", {"pattern": "*.py"}))

    script = Script(calls(("read_file", {"file_path": str(app)})), edit_then_wait,
                    calls(("glob", {"pattern": "*.md"})), text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")

    notices = _notices(result.all_messages())
    assert len(notices) == 1                                   # once, not on every request after
    assert "app.py (changed" in notices[0] and "+1 -1" in notices[0]
    assert "-MAX = 40" in notices[0] and "+MAX = 60" in notices[0]
    assert "+MAX = 60" in _seen_text(script.seen[2]) and "+MAX = 60" in _seen_text(script.seen[3])
    assert ce.freshness.stale() == []                          # the diff told it everything


def test_a_new_untracked_file_is_reported(tmp_path, monkeypatch):
    _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    ce = ContextEngineering()

    def someone_adds_notes(messages, info):
        (tmp_path / "notes.md").write_text("# todo\n- one\n")
        return calls(("glob", {"pattern": "*"}))

    script = Script(someone_adds_notes, text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")
    notices = _notices(result.all_messages())
    assert len(notices) == 1 and "notes.md: new file, 2 lines" in notices[0]


def test_a_branch_switch_is_reported(tmp_path, monkeypatch):
    git = _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    git("checkout", "-q", "-b", "feature")
    (tmp_path / "app.py").write_text("x = 2\n")
    git("commit", "-q", "-am", "feature work")
    git("checkout", "-q", "main")
    ce = ContextEngineering()

    def switch_branch(messages, info):
        git("checkout", "-q", "feature")
        return calls(("glob", {"pattern": "*"}))

    script = Script(switch_branch, text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")
    notices = _notices(result.all_messages())
    assert len(notices) == 1 and "HEAD moved:" in notices[0] and "(branch feature)" in notices[0]


def test_the_agents_own_edits_are_never_reported(tmp_path, monkeypatch):
    _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    app, new, made = tmp_path / "app.py", tmp_path / "new.py", tmp_path / "made.txt"
    ce = ContextEngineering()
    script = Script(calls(("read_file", {"file_path": str(app)})),
                    calls(("str_replace", {"path": str(app), "old": "x = 1", "new": "x = 2"})),
                    calls(("write_file", {"file_path": str(new), "content": "y = 1\n"})),
                    calls(("bash", {"command": f'echo hi> "{made}"'})),
                    calls(("bash", {"command": f'echo more>> "{app}"'})),
                    text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")
    assert made.exists() and app.read_text().startswith("x = 2") and "more" in app.read_text()   # str_replace ran
    assert _notices(result.all_messages()) == []
    assert ce.freshness.stale() == []


def test_a_new_untracked_folder_is_one_line(tmp_path, monkeypatch):
    _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    ce = ContextEngineering()

    def someone_adds_a_folder(messages, info):
        (tmp_path / "docs").mkdir()
        for name in ("a.md", "b.md"):
            (tmp_path / "docs" / name).write_text("x\n")
        return calls(("glob", {"pattern": "*"}))

    result = Agent(fm(Script(someone_adds_a_folder, text("ok"))), toolsets=Toolbox(mcp_config=None).toolsets(),
                   capabilities=[ce]).run_sync("go")
    notices = _notices(result.all_messages())
    assert len(notices) == 1 and "docs/: new folder, 2 files" in notices[0]


@pytest.mark.parametrize("outside", [False, True])
def test_the_agents_own_new_file_in_a_new_folder_is_no_outside_change(tmp_path, monkeypatch, outside):
    """Seen in a real job: after its own write_file the model read "tests/: new folder, 25 files"."""
    _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_old.py").write_text("def test_old():\n    assert True\n")
    os.utime(tests, (1_700_000_000, 1_700_000_000))
    ce = ContextEngineering()

    def writes(messages, info):
        if outside:
            (tests / "from_a_friend.txt").write_text("hi")
        return calls(("write_file", {"file_path": str(tests / "test_new.py"), "content": "def test_new():\n    assert True\n"}))

    script = Script(calls(("read_file", {"file_path": str(tests / "test_old.py")})), writes, calls(("run_tests", {"target": "tests/test_new.py"})),
                    calls(("delete_path", {"path": str(tests / "test_new.py")})), text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")
    notices = _notices(result.all_messages())
    if outside:
        assert len(notices) == 1 and "tests/: something was added or removed in it, now" in notices[0]
    else:
        assert notices == []


def test_a_folder_the_agent_makes_itself_is_no_outside_change(tmp_path, monkeypatch):
    _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    ce = ContextEngineering()

    def a_friend_too(messages, info):
        (tmp_path / "src" / "friend.txt").write_text("hi")
        return calls(("glob", {"pattern": "*"}))

    script = Script(calls(("write_file", {"file_path": str(tmp_path / "src" / "a.txt"), "content": "a\n"})), calls(("write_file", {"file_path": str(tmp_path / "web" / "deep" / "b.txt"), "content": "b\n"})),
                    calls(("glob", {"pattern": "*"})), a_friend_too, text("ok"))
    result = Agent(fm(script), toolsets=Toolbox(mcp_config=None).toolsets(), capabilities=[ce]).run_sync("go")
    notices = _notices(result.all_messages())
    assert len(notices) == 1 and "src/" in notices[0] and "web" not in notices[0]


def test_git_state_comes_from_one_status_call_off_the_event_loop(tmp_path, monkeypatch):
    import threading
    _git_repo(tmp_path, monkeypatch, **{"app.py": "x = 1\n"})
    ce = ContextEngineering()
    git_calls, threads = [], []
    real_git, real_check = ce.freshness._git, ce.freshness.check
    monkeypatch.setattr(ce.freshness, "_git", lambda *a: git_calls.append(a[0]) or real_git(*a))
    monkeypatch.setattr(ce.freshness, "check", lambda: threads.append(threading.current_thread()) or real_check())
    Agent(fm(Script(calls(("glob", {"pattern": "*"})), text("ok"))), toolsets=Toolbox(mcp_config=None).toolsets(),
          capabilities=[ce]).run_sync("go")
    assert git_calls.count("rev-parse") == 1 and git_calls.count("branch") == 0   # top level once, nothing else
    assert git_calls.count("status") == 2                                         # one per request
    assert threads and all(t is not threading.main_thread() for t in threads)
    assert ce.freshness.git_branch() == "main"


def test_read_file_has_a_ceiling(tmp_path):
    from swarm.tools import local
    big = tmp_path / "big.txt"
    big.write_text("\n".join(f"line {i}" for i in range(1, 5001)))
    out = local.read_file(str(big))
    assert out.splitlines()[-2] == "line 2000" and "offset=2001" in out
    wide = tmp_path / "wide.txt"
    wide.write_text("\n".join("y" * 1500 for _ in range(200)))
    out = local.read_file(str(wide), 1, 200)                                    # an explicit limit is capped too
    assert len(out.encode()) < 105_000 and "stopped at" in out
    small = tmp_path / "small.txt"
    small.write_text("a\nb\n")
    assert local.read_file(str(small)) == "a\nb\n"                                # unchanged when it fits


def test_each_project_root_has_its_own_skills(tmp_path):
    from swarm import workspace
    from swarm.context import skills
    for name in ("one", "two"):
        folder = tmp_path / name / ".agent" / "skills" / f"{name}-skill"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"---\nname: {name}-skill\ndescription: the {name} skill\n---\nbody {name}")
    for name, other in (("one", "two"), ("two", "one")):
        with workspace.use(workspace.Workspace(tmp_path / name, name)):
            assert f"- {name}-skill: the {name} skill" in skills.skills_prompt()
            assert f"{other}-skill" not in skills.skills_prompt()
            assert skills.read_skill(f"{name}-skill").endswith(f"body {name}")


# ---------------------------------------------------------------- 5 inject ---

def _two_tool_agent(ce, first_tool_action, *later):
    tools = FunctionToolset(sequential=True)          # run in order, like the old harness
    ran = []

    @tools.tool_plain
    def first() -> str:
        first_tool_action()
        ran.append("first")
        return "first done"

    @tools.tool_plain
    def second() -> str:
        ran.append("second")
        return "second done"

    script = Script(calls(("first", {}), ("second", {})), *later)
    return Agent(fm(script), toolsets=[tools], capabilities=[ce]), script, ran


@pytest.mark.anyio
async def test_steer_skips_the_queued_tools_and_reaches_the_next_request():
    ce = ContextEngineering()
    agent, script, ran = _two_tool_agent(ce, lambda: ce.steer("use the other file"), text("ok, switching"))
    result = await drive(agent, ce, "start")

    assert ran == ["first"]
    returns = {p.tool_name: p.content for p in parts(result.all_messages(), ToolReturnPart)}
    assert returns == {"first": "first done", "second": SKIPPED}
    assert any("use the other file" in p.content for p in parts(script.seen[1], UserPromptPart))
    assert not ce.inbox.skip_tools and ce.pending() == []
    assert_valid(result.all_messages())


@pytest.mark.anyio
async def test_btw_skips_nothing():
    ce = ContextEngineering()
    agent, script, ran = _two_tool_agent(ce, lambda: ce.btw("the db is sqlite"), text("noted"))
    await drive(agent, ce, "start")
    assert ran == ["first", "second"]
    assert any("the db is sqlite" in p.content for p in parts(script.seen[1], UserPromptPart))


@pytest.mark.anyio
async def test_followup_waits_for_the_final_answer():
    ce = ContextEngineering()
    agent, script, _ = _two_tool_agent(ce, lambda: ce.followup("then write the README"),
                                       text("first answer"), text("README written"))
    result = await drive(agent, ce, "start")
    assert not any("README" in str(p.content) for p in parts(script.seen[1], UserPromptPart))
    assert any("then write the README" in p.content for p in parts(script.seen[2], UserPromptPart))
    assert result.output == "README written"


@pytest.mark.anyio
async def test_stop_keeps_a_valid_history():
    ce = ContextEngineering()
    agent, _, _ = _two_tool_agent(ce, lambda: ce.stop(), text("never"))
    with pytest.raises(RunCancelled) as stopped:
        await drive(agent, ce, "start")
    history = stopped.value.all_messages()
    assert_valid(history)
    assert not ce.busy
    # The history can be continued: a new turn on it works.
    agent2 = Agent(fm(Script(text("resumed"))), capabilities=[ContextEngineering()])
    assert (await agent2.run("go on", message_history=history)).output == "resumed"


def test_steering_while_idle_returns_false():
    ce = ContextEngineering()
    assert not ce.steer("x") and not ce.btw("x") and not ce.followup("x") and not ce.compact() and not ce.stop()


# -------------------------------------------------------------- 4 compress ---

def _history(steps, size=2000):
    msgs = [ModelRequest(parts=[UserPromptPart("do the task")])]
    for i in range(steps):
        call = ToolCallPart("bash", {"command": f"step {i}"}, tool_call_id=f"c{i}")
        msgs.append(ModelResponse(parts=[call]))
        msgs.append(ModelRequest(parts=[ToolReturnPart("bash", f"out {i} " + "z" * size, tool_call_id=f"c{i}")]))
    msgs.append(ModelResponse(parts=[TextPart("all done")]))
    return msgs


def test_trim_stubs_old_results_and_keeps_recent_steps():
    msgs = _history(8)
    out, count = trim(msgs, keep_steps=3)
    returns = parts(out, ToolReturnPart)
    assert count == 6                                                     # 9 responses, last 3 kept
    assert all(r.content.startswith(STUB_PREFIX) for r in returns[:6])
    assert all(r.content.startswith("out ") for r in returns[6:])
    assert "saved in .agent/scratch" in returns[0].content
    assert parts(msgs, ToolReturnPart)[0].content.startswith("out ")       # original not mutated
    assert trim(out, 3)[1] == 0                                           # stubs are not stubbed again
    assert_valid(out)


# FunctionModel reports fake usage (50 input tokens), so the meter runs at its 6 chars/token clamp here.

def test_auto_trim_in_a_run():
    events = []
    ce = ContextEngineering(budget=3000, listener=lambda k, d: events.append((k, d)))
    tools = FunctionToolset()

    @tools.tool_plain
    def look(n: int) -> str:
        return f"result {n} " + "q" * 1500

    steps = [calls(("look", {"n": i})) for i in range(10)] + [text("finished")]
    result = Agent(fm(Script(*steps)), toolsets=[tools], capabilities=[ce]).run_sync("look")
    trims = [d for k, d in events if k == "trimmed"]
    assert trims and all(d["after"] < d["before"] for d in trims)
    returns = parts(result.all_messages(), ToolReturnPart)
    assert returns[0].content.startswith(STUB_PREFIX) and returns[-1].content.startswith("result 9")
    assert_valid(result.all_messages())


@pytest.mark.anyio
async def test_auto_summary_when_trimming_is_not_enough(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                 # not the notes of the folder the tests are run from: they fill the small budget
    events = []
    ce = ContextEngineering(budget=2000, summary_model=summarizer(), listener=lambda k, d: events.append(k + str(d.get("on", ""))))
    tools = FunctionToolset()

    @tools.tool_plain
    def look(n: int) -> str:
        return f"result {n} " + "q" * 300            # under TRIM_MIN_CHARS: trimming can't help

    steps = [calls(("look", {"n": i})) for i in range(30)] + [text("finished")]
    result = await Agent(fm(Script(*steps)), toolsets=[tools], capabilities=[ce]).run("look 30 times")

    history = result.all_messages()
    assert "compacted" in events
    assert events.index("compactingTrue") < events.index("compactingFalse") < events.index("compacted")
    assert events.count("compactingTrue") == events.count("compactingFalse")
    summaries = parts(history, CompactionPart)
    assert summaries and "## Task" in summaries[-1].content
    assert ce.last_report["summarized"] > 0 and not ce.last_report.get("error")
    assert ce.tokens(history) < ce.budget
    assert result.output == "finished"
    assert_valid(history)


@pytest.mark.anyio
async def test_compact_while_busy_runs_at_the_next_request_with_focus():
    record = []
    ce = ContextEngineering(summary_model=summarizer(record))
    tools = FunctionToolset()

    @tools.tool_plain
    def look(n: int) -> str:
        if n == 5:
            ce.compact("keep the numbers")
        return f"result {n} " + "q" * 900

    steps = [calls(("look", {"n": i})) for i in range(6)] + [text("finished")]
    agent = Agent(fm(Script(*steps)), toolsets=[tools], capabilities=[ce])
    result = await drive(agent, ce, "look")
    assert ce.last_report["forced"] and ce.last_report["summarized"] > 0
    assert record and "Focus on: keep the numbers" in record[0]
    assert parts(result.all_messages(), CompactionPart)
    assert_valid(result.all_messages())


@pytest.mark.anyio
async def test_compact_while_idle_keeps_the_current_task_word_for_word():
    ce = ContextEngineering(summary_model=summarizer())
    agent = Agent(fm(Script(text("x"))), capabilities=[ce])
    history = _history(6, size=1500)
    new = await ce.compact_idle(agent, history, "names")
    summary = parts(new, CompactionPart)
    assert summary and ce.last_report["forced"]
    assert len(new) < len(history)
    assert_valid(new)


@pytest.mark.anyio
async def test_the_task_survives_several_summaries_word_for_word():
    from swarm.context.engineering import BTW_NOTE, current_task
    task = "Find the ERROR line and write notes/error.md. " + "It matters. " * 500      # more than a summary keeps
    ce = ContextEngineering(summary_model=summarizer())
    agent = Agent(fm(Script(text("x"))), capabilities=[ce])
    history = _history(6, size=1500)
    history[0] = ModelRequest(parts=[UserPromptPart(task)])
    for _ in range(3):
        history = await ce.compact_idle(agent, history)
        assert parts(history, CompactionPart)[-1].content.count(task.strip()) == 1
        history += _history(6, size=1500)[1:]
        history.insert(-2, ModelRequest(parts=[UserPromptPart(BTW_NOTE + "the shop is in Tyre")]))   # adds to it only
        assert current_task(history) == task.strip()
    history += [ModelRequest(parts=[UserPromptPart("something new")]), *_history(6, size=1500)[1:]]
    history = await ce.compact_idle(agent, history)
    assert current_task(history) == "something new"


def _long_session():
    """Three tasks one after the other, with files written and long outputs."""
    said = ["Build a tool library. A member's e-mail must be name@domain.tld", "Bookings: 14 days at most", "Which file holds the rules?"]
    out = []
    for n, prompt in enumerate(said):
        out.append(ModelRequest(parts=[UserPromptPart(prompt)]))
        for i in range(5):
            cid = f"c{n}{i}"
            out.append(ModelResponse(parts=[ToolCallPart("write_file", {"file_path": f"shop/f{n}.py", "content": "x"}, tool_call_id=cid)]))
            out.append(ModelRequest(parts=[ToolReturnPart("write_file", "w" * 3000, tool_call_id=cid)]))
        out.append(ModelResponse(parts=[TextPart(f"done {n}")]))
    return out


@pytest.mark.anyio
async def test_a_summary_keeps_what_the_user_asked_and_the_files_whatever_the_model_writes():
    from swarm.context.engineering import ASKED, split_summary
    record, ce = [], None
    ce = ContextEngineering(summary_model=summarizer(record))                 # it always writes the same few words
    agent = Agent(fm(Script(text("x"))), capabilities=[ce])
    history = await ce.compact_idle(agent, _long_session(), "the rules")
    summary = parts(history, CompactionPart)[-1].content
    story, asked, files, task = split_summary(summary)
    assert asked == ["Build a tool library. A member's e-mail must be name@domain.tld", "Bookings: 14 days at most"]
    assert task == "Which file holds the rules?" and files == ["shop/f0.py", "shop/f1.py", "shop/f2.py"]
    assert len(record) == 2                                                   # much too short for so much: asked once more
    assert record[0].rstrip().endswith("- Which file holds the rules?") and "Focus on: the rules" in record[0][-400:]

    history += [ModelRequest(parts=[UserPromptPart("Now add a report")]), *_history(6, size=1500)[1:]]
    summary = parts(await ce.compact_idle(agent, history), CompactionPart)[-1].content
    assert split_summary(summary)[1] == [*asked, "Which file holds the rules?"] and summary.count(ASKED) == 1
    assert split_summary(summary)[2] == files and split_summary(summary)[3] == "Now add a report"
    assert story.strip() in record[-1] and ASKED not in record[-1]            # the earlier summary is read whole, not as one shortened piece


def test_the_kept_requests_stay_small():
    from swarm.context.engineering import ASKED_FIRST, is_thin, kept_record
    history = [ModelRequest(parts=[UserPromptPart(f"{i}: " + "word " * 2000)]) for i in range(80)]
    kept = kept_record(history, "", 12_000)
    assert len(kept) < 12_500 and "- 0: word" in kept and "- 79: word" in kept
    assert len(kept_record(history, "", 1_000)) < 1_700 and ASKED_FIRST > 4_000
    assert not is_thin("short", 5_000) and is_thin("short", 50_000) and not is_thin("x" * 2_000, 5_000_000)


def _long_message(lines=9000):
    said = [f"[{i}] INFO order {i} paid" for i in range(lines)]
    said[lines // 2] = "[x] ERROR order 7741 refused"
    return "Find the ERROR line.\n" + "\n".join(said) + "\nNow say the order number."


@pytest.mark.parametrize("as_list", [False, True])
def test_a_message_too_long_for_the_model_goes_to_a_file(as_list):
    from swarm.tools.toolbox import grep, read_file
    message, events = _long_message(), []
    ce = ContextEngineering(budget=20_000, listener=lambda k, d: events.append((k, d)))
    script = Script(calls(("read_file", {"file_path": "pyproject.toml", "limit": 2})), text("7741"))
    agent = Agent(fm(script), tools=[read_file], capabilities=[ce])
    result = agent.run_sync([message, "short"] if as_list else message)
    [saved] = [d for k, d in events if k == "prompt_saved"]            # once, not again at every step
    assert "very long" in saved["text"] and saved["files"][0] in saved["text"]
    for seen in (*script.seen, result.all_messages()):
        prompt = parts(seen, UserPromptPart)[0]
        content = prompt.content[0] if as_list else prompt.content
        assert len(content) < 12_000 and saved["files"][0] in content
        assert content.startswith("Find the ERROR line.") and content.endswith("Now say the order number.")
        assert not as_list or prompt.content[1] == "short"
    assert "order 7741 refused" in grep("ERROR", saved["files"][0])


def test_a_message_stays_whole_when_it_fits_or_nothing_could_read_the_file():
    from swarm.tools.toolbox import read_file
    for budget, tools in ((1_000_000, [read_file]), (20_000, [])):
        script = Script(text("ok"))
        Agent(fm(script), tools=tools, capabilities=[ContextEngineering(budget=budget, summary_model=summarizer())]).run_sync(_long_message())
        assert any(_long_message() in p.content for p in parts(script.seen[-1], object) if isinstance(getattr(p, "content", None), str))


def test_nothing_of_a_huge_message_is_lost():
    from swarm import workspace
    from swarm.tools.toolbox import grep
    message = _long_message(120_000) + "é" * 500_000                    # one line longer than a file, too
    short, files = scratch.save_prompt(message)
    assert len(files) > 3 and all(f in short for f in files) and len(short) < 12_000
    paths = [workspace.current().path(f) for f in files]
    assert "".join(p.read_text(encoding="utf-8") for p in paths) == message
    assert any("order 7741 refused" in grep("ERROR", f) for f in files)


def test_a_saved_output_at_the_limit_can_still_be_searched():
    from swarm.tools.toolbox import grep
    path = scratch.save("big", "NEEDLE at the start\n" + "x" * 100 + "\n" + "line\n" * 600_000)
    assert "NEEDLE" in grep("NEEDLE", path)


@pytest.mark.anyio
async def test_a_stopped_summary_says_that_it_ended():
    import asyncio
    said, begun = [], asyncio.Event()

    async def slow(messages, info):
        begun.set()
        await asyncio.sleep(60)

    ce = ContextEngineering(summary_model=FunctionModel(slow), listener=lambda k, d: said.append((k, d.get("on"))))
    task = asyncio.ensure_future(ce.compact_idle(Agent(fm(Script(text("x"))), capabilities=[ce]), _history(6, size=1500)))
    await begun.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [s for s in said if s[0] != "usage"] == [("compacting", True), ("compacting", False)]


# ----------------------------------------------------------------- todos ---

PLAN = [{"content": "Read the test", "activeForm": "Reading the test", "status": "completed"},
        {"content": "Fix the parser", "activeForm": "Fixing the parser", "status": "in_progress"},
        {"content": "Run the tests", "activeForm": "Running the tests", "status": "later"}]


def _live(request_messages):
    return parts(request_messages[-1:], UserPromptPart)[-1].content


def test_write_todos_shows_in_the_next_request_and_emits_an_event():
    events = []
    ce = ContextEngineering(listener=lambda kind, data: events.append((kind, data)))
    script = Script(calls(("write_todos", {"todos": PLAN})), text("ok"))
    result = Agent(fm(script), capabilities=[ce]).run_sync("fix it")

    assert "write_todos" in {t.name for t in script.infos[0].function_tools}
    live = _live(script.seen[1])
    assert "[x] Read the test\n[~] Fix the parser\n[ ] Run the tests" in live    # completed -> done, unknown -> pending
    assert "todos" not in _live(script.seen[0])
    todos = [d for k, d in events if k == "todos"]
    assert todos == [{"todos": [{**PLAN[0], "status": "done"}, PLAN[1], {**PLAN[2], "status": "pending"}],
                      "active": "Fixing the parser", "done": 1, "total": 3}]
    assert parts(result.all_messages(), ToolReturnPart)[0].content.startswith("[x] Read the test")
    start = next(d for k, d in events if k == "tool_start")
    import json
    assert json.loads(json.dumps(start["args"]))["todos"][1]["activeForm"] == "Fixing the parser"   # plain JSON


def test_two_tasks_in_progress_get_a_retry_and_keep_the_old_list():
    ce = ContextEngineering()
    ce.set_todos([])
    two = [{**PLAN[1]}, {**PLAN[2], "status": "in_progress"}]
    script = Script(calls(("write_todos", {"todos": two})), calls(("write_todos", {"todos": PLAN})), text("ok"))
    result = Agent(fm(script), capabilities=[ce]).run_sync("go")
    retry = [p for p in parts(result.all_messages(), ToolReturnPart) if p.outcome == "retried"]   # 2.83: not RetryPromptPart
    assert len(retry) == 1 and "Only one may be" in str(retry[0].content)
    assert ce.todos.active_form() == "Fixing the parser" and len(ce.todos.items) == 3


@pytest.mark.anyio
async def test_todos_survive_compaction_and_clear_empties_them():
    ce = ContextEngineering(summary_model=summarizer())
    script = Script(text("x"))
    agent = Agent(fm(script), capabilities=[ce])
    ce.set_todos([__import__("swarm.context.todos", fromlist=["Todo"]).Todo(**t) for t in PLAN])
    history = await ce.compact_idle(agent, _history(6, size=1500), "names")
    assert parts(history, CompactionPart)
    await agent.run("next", message_history=history)
    assert "[~] Fix the parser" in _live(script.seen[-1])        # rebuilt from state, not from the history

    harness = Harness(fm(Script(text("x"))), toolbox=Toolbox(local=False, mcp_config=None))
    harness.ce.set_todos(ce.todos.items)
    harness.clear()
    assert not harness.ce.todos and "todos" not in harness.ce.live_block()


def test_meter_calibrates_from_reported_usage():
    from pydantic_ai.usage import RequestUsage
    m = Meter(fixed_chars=0)
    msgs = [ModelRequest(parts=[UserPromptPart("a" * 5000)]),
            ModelResponse(parts=[TextPart("b")], usage=RequestUsage(input_tokens=1000))]
    m.calibrate(msgs)
    assert m.chars_per_token == 5.0 and m.last_input_tokens == 1000


def test_breakdown_covers_every_category():
    ce = ContextEngineering()
    b = ce.breakdown(_history(3))
    assert b["tool results"] > b["agent replies + tool calls"] > 0 and b["your prompts"] > 0
    assert b["system prompt"] > 0 and b["trimmed stubs"] == 0
    b2 = ce.breakdown(trim(_history(6), 1)[0])
    assert b2["trimmed stubs"] > 0


# ----------------------------------------------------------------- harness ---

@pytest.mark.anyio
async def test_harness_turn_emits_the_events_the_cli_draws():
    events = []
    script = Script(calls(("glob", {"pattern": "*.toml"})), text("found it"), text("readme done"))
    harness = Harness(fm(script), listener=lambda k, d: events.append((k, d)))

    def queue_followup(kind, data):
        events.append((kind, data))
        if kind == "tool_start":
            harness.ce.followup("now the readme")
    harness.listener = queue_followup
    async with harness:
        out = await harness.turn("find the toml")
    kinds = [k for k, _ in events if k not in ("usage", "cache", "model_answer")]
    assert kinds[:4] == ["thinking", "step", "tool_start", "tool_result"]
    assert "answer" in kinds and kinds[-1] == "done" and out == "readme done"
    assert ("delivered", {"kind": "followup", "text": "now the readme"}) in events
    result = next(d for k, d in events if k == "tool_result")
    assert result["tool"] == "glob" and "pyproject.toml" in result["result"]
    assert harness.history and not harness.ce.busy


# ----------------------------------------------------------------- toolbox ---

@pytest.mark.anyio
async def test_local_mcp_server_over_stdio_gets_the_same_context_rules():
    toolbox = Toolbox(local=False, mcp_config=None)
    toolbox.add_stdio("echo", sys.executable, [str(ECHO_SERVER)], connect_timeout=60)     # a busy PC is not what we test
    ce = ContextEngineering()
    script = Script(calls(("echo_shout", {"text": "hi"})), calls(("echo_big", {"lines": 200})), text("ok"))
    agent = Agent(fm(script), toolsets=toolbox.toolsets(), capabilities=[ce])
    async with agent:
        result = await agent.run("use the echo server")
    names = {t.name for t in script.infos[0].function_tools}
    assert {"echo_shout", "echo_big", "search_skills", "read_skill"} <= names
    returns = {p.tool_name: p.content for p in parts(result.all_messages(), ToolReturnPart)}
    assert returns["echo_shout"] == "HI"
    assert returns["echo_big"].startswith("[Large output")          # offloaded like a local tool


def test_mcp_config_file_with_env_vars(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCS_TOKEN", "t0k")
    cfg = tmp_path / "mcp.json"
    cfg.write_text('{"mcpServers": {'
                   f'"echo": {{"command": {str(sys.executable)!r}, "args": [{str(ECHO_SERVER)!r}]}},'
                   '"docs": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}},'
                   '"off": {"url": "https://example.com/x", "disabled": true}}}'.replace("'", '"').replace("\\", "/"))
    box = Toolbox(mcp_config=cfg)
    assert [(s["name"], s["kind"]) for s in box.describe()] == [("local", "local"), ("echo", "stdio"),
                                                                 ("docs", "http")]
    with pytest.raises(ValueError):
        box.add_http("docs", "https://example.com/other")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_a_long_turn_is_saved_and_counted_while_it_runs(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from swarm.cli.power_cmds import cost_summary
    from swarm.sessions import SessionStore
    from swarm.workspace import Workspace
    store, seen = SessionStore(tmp_path / "sessions"), []
    h = Harness(fm(Script(calls(("list_dir", {"path": "."})), calls(("list_dir", {"path": "tests"})), text("done"))), workspace=Workspace(tmp_path))
    totals = dict.fromkeys(("prompt", "completion", "reasoning", "cached", "calls", "cost_usd", "unpriced", "cache_saved_usd"), 0)

    def listen(kind, data):
        if kind == "thinking":
            rec = store.save(h, session_id="s", messages=h.so_far())
            seen.append((rec.message_count, rec.title, cost_summary(SimpleNamespace(harness=h, ce=h.ce, totals=totals))["calls"]))
    monkeypatch.setattr(h, "_emit", listen)
    await h.turn("look around twice")
    assert h.run_now is None and h.so_far() is h.history
    counts = [n for n, _, _ in seen]
    assert len(seen) == 3 and counts == sorted(counts) and counts[-1] > counts[0], seen
    assert seen[-1][1] == "look around twice" and [c for *_, c in seen] == [0, 1, 2]
    again = store.restore(h, query="s")                  # what was saved in the middle can be gone on with
    assert again.message_count == counts[-1]
    assert_valid(h.history)
    h.agent.model = h.model = fm(Script(text("went on")))
    assert "went on" in str(await h.turn("continue"))


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["paused", "stopped", "failed"])
async def test_a_turn_that_did_not_finish_is_counted_too(how):
    events = []

    def second(messages, info):
        if how == "failed":
            raise RuntimeError("no network")
        return calls(("list_dir", {"path": "."}))

    h = Harness(fm(Script(calls(("list_dir", {"path": "."})), second, text("done"))), max_steps=1 if how == "paused" else 10,
                listener=lambda k, d: (events.append((k, d)), k == "tool_result" and how == "stopped" and h.stop()))
    await h.turn("look")
    kinds = [k for k, _ in events]
    assert {"paused": "step_limit", "stopped": "stopped", "failed": "error"}[how] in kinds and "done" not in kinds
    [spent] = [d for k, d in events if k == "spent"]
    assert spent["usage"].requests >= 1 and spent["usage"].output_tokens > 0 and spent["model"]


def test_a_trimmed_file_keeps_the_names_it_defines():
    from swarm.context.engineering import _trim_args
    code = ('"""Rules."""\n' + "# talk\n" * 200 + "class AuthError(Exception):\n    pass\n\n"
            + '@router.post("/api/login")\nasync def login(request: Request, body: Login) -> dict:\n    return {}\n\n'
            + "def add_user(\n    conn, name):\n    default = 1\n")
    part = _trim_args(ToolCallPart("write_file", {"file_path": "auth.py", "content": code}))
    kept = part.args["content"]
    assert len(kept) < 700 and "# talk\n" * 100 not in kept
    for name in ("class AuthError(Exception)", '@router.post("/api/login")', "async def login(request: Request, body: Login) -> dict", "def add_user("):
        assert name in kept, kept
    assert "default = 1" not in kept
    script = _trim_args(ToolCallPart("write_file", {"file_path": "a.js", "content": "x();\n" * 300 + "async function load(day) {\nconst draw = (a, b) => {\n"})).args["content"]
    assert "async function load(day)" in script and "const draw = (a, b) =>" in script
    many = _trim_args(ToolCallPart("write_file", {"file_path": "b.py", "content": "".join(f"def f{i}(): ...\n" for i in range(2000))})).args["content"]
    assert len(many) < 2000
    prose = _trim_args(ToolCallPart("write_file", {"file_path": "c.md", "content": "words " * 500})).args["content"]
    assert "It defines" not in prose
