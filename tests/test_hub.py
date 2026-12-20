"""Hub, buses, workspaces and providers: several headless sessions on one loop, no real model calls."""
import asyncio
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from swarm import providers, workspace
from swarm.bus import Command, Event, EventBus
from swarm.hub import Hub, SessionBusy
from swarm.tools.toolbox import Toolbox, ToolSource

TIMEOUT = 20


def model(*steps):
    """A fake model that plays `steps` in order. A step is a ModelResponse or an async fn(messages)."""
    seen = []

    async def answer(messages, info):
        seen.append(list(messages))
        step = steps[min(len(seen), len(steps)) - 1]
        return await step(messages) if callable(step) else step

    async def stream(messages, info):
        response = await answer(messages, info)
        for p in response.parts:
            if isinstance(p, TextPart):
                yield p.content
        tool_calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        if tool_calls:
            yield {i: DeltaToolCall(name=p.tool_name, json_args=p.args_as_json_str(), tool_call_id=p.tool_call_id)
                   for i, p in enumerate(tool_calls)}

    fm = FunctionModel(answer, stream_function=stream)
    fm.seen = seen
    return fm


def calls(*items):
    return ModelResponse(parts=[ToolCallPart(name, args) for name, args in items])


def text(t):
    return ModelResponse(parts=[TextPart(t)])


def prompts(messages):
    return "\n".join(str(p.content) for m in messages for p in m.parts if isinstance(p, UserPromptPart))


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, TIMEOUT))


def toolbox_with(*fns, local=True):
    box = Toolbox(local=local, mcp_config=None)
    box.sources["test"] = ToolSource("test", "local", "test tools", FunctionToolset(list(fns)), [f.__name__ for f in fns])
    return box


# -------------------------------------------------------------- parallel ---

def test_two_sessions_run_at_the_same_time_each_in_its_own_folder(tmp_path):
    a_root, b_root = tmp_path / "a", tmp_path / "b"
    a_root.mkdir()
    b_root.mkdir()
    called = {"a": asyncio.Event(), "b": asyncio.Event()}

    def waits_for(me, other):
        async def step(messages):
            called[me].set()
            await called[other].wait()          # deadlocks unless both models are in flight at once
            return calls(("write_file", {"file_path": "out.txt", "content": me}), ("bash", {"command": "cd"}))
        return step

    async def main():
        hub = Hub()
        events = []
        hub.events.subscribe(events.append)
        await hub.spawn("a", model(waits_for("a", "b"), text("a done")), root=a_root, toolbox=Toolbox(mcp_config=None))
        await hub.spawn("b", model(waits_for("b", "a"), text("b done")), root=b_root, toolbox=Toolbox(mcp_config=None))
        answers = await asyncio.gather(hub.ask("a", "go"), hub.ask("b", "go"))
        await hub.close()
        return answers, events

    answers, events = run(main())
    assert answers == ["a done", "b done"]
    assert (a_root / "out.txt").read_text() == "a" and (b_root / "out.txt").read_text() == "b"
    output = {s: " ".join(e.data["line"] for e in events if e.session == s and e.kind == "tool_output") for s in "ab"}
    assert str(a_root) in output["a"] and str(b_root) not in output["a"]       # bash ran in each root
    assert str(b_root) in output["b"] and str(a_root) not in output["b"]
    for s in "ab":
        kinds = [e.kind for e in events if e.session == s]
        assert kinds[0] == "spawned" and "turn_start" in kinds and "done" in kinds and kinds[-1] == "closed"
    seqs = [e.seq for e in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


def test_a_steer_reaches_only_its_target(tmp_path):
    started = asyncio.Event()

    async def slow() -> str:
        """Takes a moment."""
        if workspace.current().name == "a":      # tools see their own session's workspace
            started.set()
        await asyncio.sleep(0.3)
        return "slow result"

    a = model(calls(("slow", {}), ("slow", {})), text("a done"))
    b = model(calls(("slow", {})), text("b done"))

    async def main():
        hub = Hub()
        events = []
        hub.events.subscribe(events.append, kinds={"skipped", "delivered"})
        await hub.spawn("a", a, root=tmp_path, toolbox=toolbox_with(slow, local=False))
        await hub.spawn("b", b, root=tmp_path, toolbox=toolbox_with(slow, local=False))
        turns = [asyncio.create_task(hub.ask("a", "go")), asyncio.create_task(hub.ask("b", "go"))]
        await started.wait()
        queued = await asyncio.wrap_future(hub.send("a", "steer", "use the other plan"))
        await asyncio.gather(*turns)
        await hub.close()
        return queued, events

    queued, events = run(main())
    assert queued is True
    assert [(e.session, e.kind) for e in events] == [("a", "skipped"), ("a", "delivered")]
    assert "use the other plan" in prompts(a.seen[-1])
    assert all("use the other plan" not in prompts(m) for m in b.seen)


def test_prompt_while_busy_is_rejected_and_unknown_sessions_fail(tmp_path):
    gate = asyncio.Event()

    async def held(messages):
        await gate.wait()
        return text("finally")

    async def main():
        hub = Hub()
        rejected = []
        hub.events.subscribe(rejected.append, kinds={"rejected"})
        await hub.spawn("a", model(held), root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None))
        first = hub.send("a", "prompt", "one")
        await asyncio.sleep(0.05)
        with pytest.raises(SessionBusy):
            await asyncio.wrap_future(hub.send("a", "prompt", "two"))
        with pytest.raises(KeyError):
            await asyncio.wrap_future(hub.send("nobody", "prompt", "hi"))
        gate.set()
        answer = await asyncio.wrap_future(first)
        await hub.close()
        return answer, rejected

    answer, rejected = run(main())
    assert answer == "finally"
    assert [e.data["reason"] for e in rejected] == ["busy"]


def test_each_session_offloads_to_its_own_scratch_folder(tmp_path):
    def dump() -> str:
        """Big output."""
        return "\n".join(f"row {i} " + "x" * 80 for i in range(200))

    async def main():
        hub = Hub()
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            await hub.spawn(name, model(calls(("dump", {})), text("ok")), root=tmp_path / name,
                            toolbox=toolbox_with(dump, local=False))
        await asyncio.gather(hub.ask("a", "go"), hub.ask("b", "go"))
        dirs = {n: s.workspace.scratch_dir for n, s in hub.sessions.items()}
        await hub.close()
        return dirs

    dirs = run(main())
    assert dirs["a"] != dirs["b"]
    for name, folder in dirs.items():
        assert folder.is_relative_to(tmp_path / name) and folder.name.endswith("-" + name)
        assert len(list(folder.glob("*-dump.txt"))) == 1


# ------------------------------------------------------------------ buses ---

def test_event_bus_filters_survives_bad_subscribers_and_serializes():
    bus = EventBus()
    got = []
    bus.subscribe(lambda e: 1 / 0)
    stop = bus.subscribe(got.append, session="a", kinds={"done"})
    bus.publish("a", "done", {"usage": providers_usage(), "exc": ValueError("boom")})
    bus.publish("b", "done", {})
    bus.publish("a", "step", {})
    stop()
    bus.publish("a", "done", {})
    assert len(got) == 1
    plain = json.loads(got[0].to_json())
    assert plain["session"] == "a" and plain["data"]["exc"] == "ValueError: boom"
    assert plain["data"]["usage"]["input_tokens"] == 7


def providers_usage():
    from pydantic_ai.usage import RunUsage
    return RunUsage(input_tokens=7, output_tokens=3)


def test_commands_are_checked():
    with pytest.raises(ValueError):
        Command("a", "explode")
    assert Command("a", "steer", "x").sender == "user"


def test_workspace_resolves_paths_against_its_root(tmp_path):
    ws = workspace.Workspace(tmp_path, "Coder-1")
    assert ws.name == "coder_1"
    assert ws.path("x/y.txt") == tmp_path.resolve() / "x" / "y.txt"
    assert ws.rel(tmp_path / "x" / "y.txt") == "x/y.txt"
    with workspace.use(ws):
        assert workspace.current() is ws
    assert workspace.current() is not ws


# -------------------------------------------------------------- providers ---

def test_provider_specs():
    assert providers.resolve("ultra") == ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free")
    assert providers.resolve("nvidia/nemotron-3.5-super-vl:free") == ("openrouter", "nvidia/nemotron-3.5-super-vl:free")
    assert providers.resolve("ollama:qwen3:8b") == ("ollama", "qwen3:8b")
    assert providers.resolve("openai:gpt-4.1-mini") == ("openai", "gpt-4.1-mini")
    assert providers.display_name("ollama:qwen3:8b") == "ollama:qwen3:8b"
    assert providers.make_model("ollama:qwen3:8b").model_name == "qwen3:8b"     # no network needed


def test_a_missing_key_names_the_variable(monkeypatch):
    monkeypatch.setattr(providers, "load_dotenv", lambda: None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        providers.make_model("openai:gpt-4.1-mini")


def test_each_session_keeps_its_own_todo_list(tmp_path):
    plan = lambda who: {"todos": [{"content": f"{who} task", "activeForm": f"Doing {who}", "status": "in_progress"}]}

    async def main():
        hub = Hub()
        events = []
        hub.events.subscribe(events.append, kinds={"todos"})
        for who in ("a", "b"):
            await hub.spawn(who, model(calls(("write_todos", plan(who))), text("ok")), root=tmp_path,
                            toolbox=Toolbox(local=False, mcp_config=None))
        await asyncio.gather(hub.ask("a", "go"), hub.ask("b", "go"))
        lists = {n: s.harness.ce.todos.prompt() for n, s in hub.sessions.items()}
        await hub.close()
        return lists, events

    lists, events = run(main())
    assert lists == {"a": "[~] a task", "b": "[~] b task"}
    assert {(e.session, e.data["active"]) for e in events} == {("a", "Doing a"), ("b", "Doing b")}
