"""What an editor shows: `swax --acp` sends thinking, real diffs, refusals, errors, modes, models and sessions."""

from __future__ import annotations

import asyncio
import io
import sys
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel
from test_acp import LiveWire

from swarm import auth, catalog, workspace
from swarm.cli.acp import AUTH_REQUIRED, ACPServer
from swarm.tools.local import multi_edit, planned_edit, str_replace


def model_of(*steps: ModelResponse, gate: asyncio.Event | None = None) -> FunctionModel:
    queue = list(steps)

    async def stream(messages, info):
        if gate is not None:
            await gate.wait()
        for i, p in enumerate(queue.pop(0).parts):
            if isinstance(p, ThinkingPart):
                yield {i: DeltaThinkingPart(content=p.content)}
            elif isinstance(p, TextPart):
                yield p.content
            else:
                yield {i: DeltaToolCall(name=p.tool_name, json_args=json.dumps(p.args), tool_call_id=p.tool_call_id)}

    return FunctionModel(stream_function=stream)


def call(tool: str, args: dict, id: str = "c1") -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id=id)])


SAY_OK = ModelResponse(parts=[TextPart("ok")])


class Client:
    """A small editor: starts a session, asks, and answers permission requests with `choice`."""

    def __init__(self, folder, model, mode="yolo", choice="allow_once", swax=True):
        self.wire = LiveWire(asyncio.get_running_loop())
        self.srv = ACPServer(io.StringIO(""), self.wire, model=model, permission_mode=mode)
        self.folder, self.choice, self.swax, self.n, self.sid = folder, choice, swax, 0, ""

    async def __aenter__(self):
        caps = {"_meta": {"swax": True}} if self.swax else {}
        await self.call("initialize", {"protocolVersion": 1, "clientCapabilities": caps})
        return self

    async def __aexit__(self, *exc):
        await self.srv.hub.close()

    async def call(self, method, params=None):
        self.n += 1
        mine = self.n
        await self.srv.handle_message({"id": mine, "method": method, "params": params or {}})
        while True:
            m = await self.wire.recv_until(lambda m: m.get("id") == mine or m.get("method") == "session/request_permission", 30)
            if m.get("method"):
                await self.srv.handle_message(
                    {"id": m["id"], "result": {"outcome": {"outcome": "selected", "optionId": self.choice}}})
                continue
            return m

    async def new(self):
        r = (await self.call("session/new", {"cwd": str(self.folder)}))["result"]
        self.sid = r["sessionId"]
        return r

    async def ask(self, text="go"):
        return await self.call("session/prompt", {"sessionId": self.sid, "prompt": [{"type": "text", "text": text}]})

    def updates(self, kind):
        return [m["params"]["update"] for m in self.wire.messages
                if m.get("method") == "session/update" and m["params"]["update"]["sessionUpdate"] == kind]

    def swax_events(self, kind):
        return [m["params"] for m in self.wire.messages if m.get("method") == "_swax/event" and m["params"]["kind"] == kind]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    return work


def diffs(update):
    return [c for c in update["content"] if c["type"] == "diff"]


def test_thinking_and_a_real_diff_are_sent(home):
    (home / "a.py").write_bytes(b"x = 1\r\ny = 2\r\n")

    async def run():
        think = ModelResponse(parts=[ThinkingPart("Let me look"), *call("str_replace", {"path": "a.py", "old": "x = 1", "new": "x = 5"}).parts])
        async with Client(home, model_of(think, SAY_OK, SAY_OK)) as c:
            await c.new()
            assert (await c.ask())["result"]["stopReason"] == "end_turn"
            assert "".join(u["content"]["text"] for u in c.updates("agent_thought_chunk")) == "Let me look"
            [start] = c.updates("tool_call")
            [end] = c.updates("tool_call_update")
            assert start["toolCallId"] == end["toolCallId"] and start["locations"][0]["path"].endswith("a.py")
            [d] = diffs(end)
            assert (d["oldText"], d["newText"]) == ("x = 1\ny = 2\n", "x = 5\ny = 2\n")
            assert c.updates("usage_update")[0]["size"] > 0
    asyncio.run(run())


def test_the_permission_question_shows_the_diff_and_a_refusal_is_reported(home):
    async def run():
        async with Client(home, model_of(call("write_file", {"file_path": "n.txt", "content": "hi"}), SAY_OK),
                          mode="default", choice="reject_once") as c:
            await c.new()
            await c.ask()
            [q] = [m["params"] for m in c.wire.messages if m.get("method") == "session/request_permission"]
            assert diffs(q["toolCall"]) and q["toolCall"]["content"][0]["oldText"] is None
            [refused] = c.updates("tool_call")
            assert refused["toolCallId"] == q["toolCall"]["toolCallId"] == "c1"
            assert refused["status"] == "failed" and "Permission denied" in refused["content"][0]["content"]["text"]
            assert not (home / "n.txt").exists()
    asyncio.run(run())


def test_a_failed_edit_has_no_diff_and_the_next_one_does(home):
    (home / "a.txt").write_text("one")

    async def run():
        async with Client(home, model_of(call("str_replace", {"path": "a.txt", "old": "zzz", "new": "y"}, "bad"),
                                         call("str_replace", {"path": "a.txt", "old": "one", "new": "two"}, "good"), SAY_OK)) as c:
            await c.new()
            await c.ask()
            bad, good = c.updates("tool_call_update")
            assert bad["status"] == "failed" and not diffs(bad)
            assert diffs(good)[0]["newText"] == "two"
    asyncio.run(run())


def test_a_model_error_reaches_the_editor(home):
    async def boom(messages, info):
        raise RuntimeError("the line is dead")
        yield ""

    async def run():
        async with Client(home, FunctionModel(stream_function=boom)) as c:
            await c.new()
            assert "the line is dead" in (await c.ask())["error"]["message"]
    asyncio.run(run())


def test_live_output_goes_only_to_clients_that_understand_it(home):
    async def run(swax):
        async with Client(home, model_of(call("bash", {"command": "echo hello-live"}), SAY_OK), swax=swax) as c:
            await c.new()
            await c.ask()
            assert all(m.get("method") != "_swax/event" for m in c.wire.messages) is not swax
            if swax:
                assert any("hello-live" in e["line"] and e["toolCallId"] == "c1" for e in c.swax_events("output"))
    asyncio.run(run(True))
    asyncio.run(run(False))


def test_modes_sessions_and_a_reopened_session(home):
    async def run():
        thought = ModelResponse(parts=[ThinkingPart("hmm"), *call("write_file", {"file_path": "n.txt", "content": "hi"}).parts])
        async with Client(home, model_of(thought, SAY_OK)) as c:
            first = await c.new()
            assert first["modes"]["currentModeId"] == "yolo" and len(first["modes"]["availableModes"]) == 4
            await c.call("session/set_mode", {"sessionId": c.sid, "modeId": "auto-edit"})
            assert c.updates("current_mode_update")[-1]["currentModeId"] == "auto-edit"
            assert c.srv.chats[c.sid].permissions.mode == "auto-edit"
            assert "error" in await c.call("session/set_mode", {"sessionId": c.sid, "modeId": "nonsense"})
            await c.ask("make a file")
            [listed] = (await c.call("session/list", {"cwd": str(home)}))["result"]["sessions"]
            assert listed["sessionId"] == c.sid and listed["title"] == "make a file"
        async with Client(home, model_of(SAY_OK)) as c:
            await c.call("session/load", {"sessionId": listed["sessionId"], "cwd": str(home)})
            assert c.updates("agent_thought_chunk")[0]["content"]["text"] == "hmm"
            assert diffs(c.updates("tool_call")[0])[0]["newText"] == "hi"
            assert "result" in await c.call("_swax/delete_session", {"sessionId": "make a file"})      # a title, not an id
            assert len((await c.call("session/list", {"cwd": str(home)}))["result"]["sessions"]) == 1
            await c.call("_swax/delete_session", {"sessionId": listed["sessionId"]})
            assert (await c.call("session/list", {"cwd": str(home)}))["result"]["sessions"] == []
    asyncio.run(run())


def test_steering_a_working_agent(home):
    async def run():
        gate = asyncio.Event()
        async with Client(home, model_of(call("list_dir", {}), SAY_OK, gate=gate)) as c:
            await c.new()
            assert "nothing is running" in (await c.call("_swax/steer", {"sessionId": c.sid, "text": "x"}))["error"]["message"]
            turn = asyncio.create_task(c.srv.handle_message({"id": 99, "method": "session/prompt", "params": {
                "sessionId": c.sid, "prompt": [{"type": "text", "text": "go"}]}}))
            await turn
            await asyncio.sleep(0.2)
            assert "result" in await c.call("_swax/steer", {"sessionId": c.sid, "text": "look in src"})
            gate.set()
            await c.wire.recv_until(lambda m: m.get("id") == 99, 30)
            assert any("look in src" in e["text"] for e in c.swax_events("delivered"))
    asyncio.run(run())


def test_choosing_a_model(home, monkeypatch):
    monkeypatch.setattr(catalog, "all_models", lambda **kw: ([catalog.Entry("test", "Test model", "test", "free")], ""))

    async def run():
        async with Client(home, "test") as c:
            await c.new()
            [m] = (await c.call("_swax/models"))["result"]["models"]
            assert m["id"] == "test" and m["free"]
            assert "result" in await c.call("session/set_model", {"sessionId": c.sid, "modelId": "test"})
            assert auth.load_default_model() == "test"
            monkeypatch.setattr(auth, "has_credentials_for", lambda spec: False)
            answer = await c.call("session/set_model", {"sessionId": c.sid, "modelId": "openrouter:x/y"})
            assert answer["error"]["code"] == AUTH_REQUIRED and auth.load_default_model() == "test"
            assert (await c.call("session/new", {"cwd": str(home)}))["error"]["code"] == AUTH_REQUIRED
    asyncio.run(run())


def test_the_ring_gets_the_size_of_the_chosen_model(home, monkeypatch):
    sizes = {"value": 32_768}
    monkeypatch.setattr(catalog, "window", lambda spec: sizes["value"])
    monkeypatch.delenv("CONTEXT_BUDGET", raising=False)
    monkeypatch.delenv("SWAX_MAX_OUTPUT_TOKENS", raising=False)

    async def run():
        async with Client(home, "test") as c:
            await c.new()
            for size in (32_768, 1_232_000):
                sizes["value"] = size
                assert "result" in await c.call("session/set_model", {"sessionId": c.sid, "modelId": "test"})
                told = [u["size"] for u in c.updates("usage_update")]
                view = (await c.call("_swax/context", {"sessionId": c.sid}))["result"]
                assert told and told[-1] == view["size"] == size - min(16_384, size // 4)
                assert view["window"] == size and view["limit"] is None
    asyncio.run(run())


@pytest.mark.parametrize("tool,args", [
    ("str_replace", {"path": "f.txt", "old": "b", "new": "B"}),
    ("str_replace", {"path": "f.txt", "old": "a", "new": "A"}),                                # twice: refused
    ("str_replace", {"path": "f.txt", "old": "a", "new": "A", "allow_multi_edit": True}),
    ("str_replace", {"path": "f.txt", "old": "nope", "new": "A"}),
    ("multi_edit", {"path": "f.txt", "edits": [{"old": "b", "new": "c"}, {"old": "c\na", "new": "d"}]}),
    ("multi_edit", {"path": "f.txt", "edits": [{"old": "b", "new": "c"}, {"old": "nope", "new": "d"}]}),
])
def test_the_preview_is_what_the_edit_does(home, tool, args):
    f = home / "f.txt"
    f.write_bytes(b"a\r\nb\r\na\r\n")
    ws = workspace.Workspace(root=home)
    plan = planned_edit(ws, tool, args)
    assert f.read_bytes() == b"a\r\nb\r\na\r\n"
    with workspace.use(ws):
        result = {"str_replace": str_replace, "multi_edit": multi_edit}[tool](**args)
    if result.startswith("Error"):
        assert plan is None
    else:
        assert plan[2] == f.read_bytes().decode().replace("\r\n", "\n")


# -------------------------------------------------------------- long tasks ---


def many_files(count):
    return [ModelResponse(parts=[p for i in range(count) for p in call("write_file", {"file_path": f"f{i}.txt", "content": str(i)}, f"c{i}").parts]), SAY_OK]


@pytest.mark.parametrize("choice, files, asked", [("allow_once", 35, 2), ("allow_always", 35, 1), ("reject_once", 15, 1)])
def test_a_task_with_many_files_asks_before_it_goes_on(home, choice, files, asked):
    async def run():
        async with Client(home, model_of(*many_files(35)), mode="auto-edit", choice=choice) as c:
            await c.new()
            assert (await c.ask())["result"]["stopReason"] == "end_turn"
            questions = [m["params"] for m in c.wire.messages if m.get("method") == "session/request_permission"]
            assert (len(list(home.glob("*.txt"))), len(questions)) == (files, asked)
            assert questions[0]["_meta"]["swax"]["tool"] == "more_files" and "f15.txt" in questions[0]["_meta"]["swax"]["reason"]
    asyncio.run(run())


def test_full_access_never_asks_about_many_files(home):
    async def run():
        async with Client(home, model_of(*many_files(35)), choice="reject_once") as c:
            await c.new()
            assert (await c.ask())["result"]["stopReason"] == "end_turn"
            assert len(list(home.glob("*.txt"))) == 35 and not [m for m in c.wire.messages if m.get("method") == "session/request_permission"]
    asyncio.run(run())


def test_edits_that_the_person_approves_one_by_one_need_no_extra_question(home):
    async def run():
        async with Client(home, model_of(*many_files(20)), mode="default") as c:
            await c.new()
            await c.ask()
            tools = [m["params"]["_meta"]["swax"]["tool"] for m in c.wire.messages if m.get("method") == "session/request_permission"]
            assert len(list(home.glob("*.txt"))) == 20 and tools == ["write_file"] * 20
    asyncio.run(run())


def test_an_endless_line_is_shortened_for_the_editor(home):
    (home / "p.py").write_text("print('z' * 900_000 + 'END')")

    async def run(swax):
        async with Client(home, model_of(call("bash", {"command": f'"{sys.executable}" p.py'.replace("\\", "/")}), SAY_OK), swax=swax) as c:
            await c.new()
            await c.ask()
            done = c.updates("tool_call_update")[-1]
            text = done["content"][-1]["content"]["text"]
            assert "characters left out" in text and "END" in text[-200:] and ("rawOutput" in done) is not swax
            assert max(len(str(m)) for m in c.wire.messages) < 250_000
    asyncio.run(run(True))
    asyncio.run(run(False))


def test_providers_and_the_model_in_use(home, monkeypatch):
    from swarm import adapters
    for var in ("GROQ_API_KEY", "NVIDIA_API_KEY"):
        monkeypatch.setenv(var, "")
    key = "sk-invented-9876543210"

    async def run():
        async with Client(home, "test") as c:
            await c.new()
            assert (await c.call("_swax/model", {"sessionId": c.sid}))["result"] == {"name": "Test model", "provider": "swax (offline)"}

            async def provider(**what):
                answer = await c.call("_swax/provider", what)
                assert key not in str(answer)                                   # a key only goes in
                return answer
            of = lambda answer, pid: next(p for p in answer["result"]["providers"] if p["id"] == pid)
            assert of(await provider(do="list"), "groq")["state"] == adapters.MISSING
            monkeypatch.setattr(adapters, "fetch", lambda *a, **k: {"data": [{"id": "llama-x"}]})
            now = of(await provider(do="connect", id="groq", key=key), "groq")
            assert now["state"] == adapters.CONNECTED and now["hasKey"] and now["saved"]
            assert "ask" in (await provider(do="connect", id="nvidia", key=key))["result"]          # not tested without a yes
            done = await provider(do="test", id="nvidia", agreed=True, model="meta/x")
            assert of(done, "nvidia")["state"] == adapters.CONNECTED
            assert (await provider(do="refresh", id="groq"))["result"]["count"] == 1
            assert of(await provider(do="disable", id="groq"), "groq")["state"] == adapters.DISABLED
            assert not of(await provider(do="disconnect", id="groq"), "groq")["hasKey"]
            assert "error" in await provider(do="test", id="nobody") and "error" in await provider(do="dance", id="groq")
    asyncio.run(run())


def test_a_reopened_chat_says_which_answer_was_cut_off(home):
    async def slow(messages, info):
        whole = "a whole answer" in str(messages[-1])
        for i in range(3 if whole else 2000):
            yield f"tick{i} "
            await asyncio.sleep(0.005)

    async def run():
        async with Client(home, FunctionModel(stream_function=slow)) as c:
            await c.new()
            await c.ask("a whole answer")
            asyncio.get_running_loop().call_later(0.6, lambda: asyncio.ensure_future(c.srv.handle_message({"method": "session/cancel", "params": {"sessionId": c.sid}})))
            assert (await c.ask("a long one"))["result"]["stopReason"] == "cancelled"
            sid = c.sid
        async with Client(home, model_of(SAY_OK)) as c:
            await c.call("session/load", {"sessionId": sid, "cwd": str(home)})
            notes = [e["text"] for e in c.swax_events("note")]
            assert len(notes) == 1 and "not complete" in notes[0] and "stopped" in notes[0]
    asyncio.run(run())


@pytest.mark.parametrize("swax", [True, False])
def test_a_folder_with_programs_of_its_own_in_an_editor(home, swax, monkeypatch):
    """VS Code starts swax only in folders that the user trusts. Another editor doesn't say, so such a folder's programs stay off."""
    from swarm.security import trust
    monkeypatch.setattr(trust, "_this_run", set())
    monkeypatch.delenv("SWAX_TRUST", raising=False)
    (home / ".agent").mkdir(exist_ok=True)
    (home / ".agent" / "hooks.json").write_text(json.dumps({"hooks": {"OnTurnDone": [{"command": "exit 0"}]}}), encoding="utf-8")

    async def run():
        async with Client(home, model_of(SAY_OK), swax=swax) as c:
            await c.new()
            assert len(c.srv.chats[c.sid].session.harness.hooks.describe()) == int(swax)
    asyncio.run(run())


def test_an_editor_hears_when_older_messages_are_being_summarized(tmp_path, monkeypatch):
    """/compact can take a while: the editor is told when it begins and when it ends, also when it failed."""
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    fails, heard = [], []

    async def said(messages, info):
        yield "word " * 1500

    def summary(messages, info):
        if fails:
            raise RuntimeError("no answer")
        return ModelResponse(parts=[TextPart("## Task\nwords")])

    async def go():
        async with Client(tmp_path, FunctionModel(summary, stream_function=said)) as c:
            await c.new()
            monkeypatch.setattr(c.srv, "_notify_swax", lambda sid, kind, **d: heard.append((kind, d.get("on"))) if kind.startswith("compact") else None)

            async def talk():
                for _ in range(3):
                    await c.call("session/prompt", {"sessionId": c.sid, "prompt": [{"type": "text", "text": "say words"}]})
            await talk()
            done = (await c.call("_swax/compact", {"sessionId": c.sid}))["result"]
            assert done["note"] == "" and done["queued"] is False
            assert heard == [("compacting", True), ("compacting", False), ("compacted", None)]
            await talk()
            heard.clear()
            fails.append(1)
            assert "no answer" in (await c.call("_swax/compact", {"sessionId": c.sid}))["result"]["note"]
            assert heard == [("compacting", True), ("compacting", False)]

    asyncio.run(asyncio.wait_for(go(), 60))


def test_an_editor_hears_why_a_long_turn_paused(home, monkeypatch):
    monkeypatch.delenv("SWAX_MAX_STEPS", raising=False)

    async def same(messages, info):                     # the same call for ever
        yield {0: DeltaToolCall(name="list_dir", json_args='{"path": "."}', tool_call_id=f"c{len(messages)}")}

    async def run():
        async with Client(home, FunctionModel(stream_function=same)) as c:
            await c.new()
            answer = (await c.ask("go"))["result"]
            assert answer["stopReason"] == "max_turn_requests" and "circles" in answer["_meta"]["swax"]["paused"]

    asyncio.run(run())


def test_the_editor_is_told_when_the_model_can_not_be_saved(home, monkeypatch):
    monkeypatch.setattr(catalog, "all_models", lambda **kw: ([catalog.Entry("test", "Test model", "test", "free")], ""))

    async def run():
        async with Client(home, "test") as c:
            await c.new()
            choose = lambda: c.call("session/set_model", {"sessionId": c.sid, "modelId": "test"})
            auth.config_path().parent.mkdir(parents=True, exist_ok=True)
            auth.config_path().write_text('{"mine": 1,,}', encoding="utf-8")
            assert "config.json.broken-" in (await choose())["result"]["_meta"]["swax"]["note"]
            assert "note" not in (await choose())["result"]["_meta"]["swax"]
            monkeypatch.setattr(auth, "_write_json_secure", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
            assert "Permission denied" in (await choose())["result"]["_meta"]["swax"]["note"]
    asyncio.run(run())
