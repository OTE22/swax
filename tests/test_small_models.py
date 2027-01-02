"""A model with little room: it is given enough, asked in Ollama's own language, and gets short rules and few tools."""

from __future__ import annotations

import json
from datetime import date

import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models.function import FunctionModel

from swarm import adapters, catalog, local_ai, providers, resilience
from swarm.adapters import ADAPTERS
from swarm.context import size, small
from swarm.harness import Harness
from swarm.ollama_native import to_ollama
from swarm.workspace import Workspace
from tests.test_local_models import CHAT, TOOLS, at, ollama, own_home, serve  # noqa: F401 - fixtures

pytestmark = pytest.mark.anyio


def lines(*parts):
    return "\n".join(json.dumps(p) for p in parts) + "\n"


def talks(model, *answers, **more):
    """An Ollama with one model that gives these answers, one after the other."""
    left = list(answers)
    return {**ollama(**{model: (TOOLS, 131072)}), "/api/chat": lambda _: left.pop(0), **more}


SAYS = lines({"message": {"role": "assistant", "content": "Hel"}, "done": False}, {"message": {"content": "lo ü"}, "done": False},
             {"message": {"content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 7, "eval_count": 3})
CALLS = lines({"message": {"role": "assistant", "content": "", "thinking": "hm", "tool_calls": [{"function": {"name": "look", "arguments": {"at": "a.txt"}}},
                                                                                              {"function": {"name": "look", "arguments": {"at": "b.txt"}}}]}, "done": False},
              {"message": {"content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 2})


async def stream(model, prompt="hi", **how):
    agent, seen = Agent(providers.make_model(model), model_settings={"max_tokens": 50}), []

    @agent.tool_plain
    def look(at: str) -> str:
        seen.append(at)
        return f"<{at}>"
    async with agent.run_stream(prompt, **how) as r:
        return await r.get_output(), r.usage, seen


# ------------------------------------------------------------------- room ---

async def test_ollama_is_asked_for_enough_room(serve, monkeypatch):  # noqa: F811
    s = serve(talks("m", CALLS, SAYS))
    at(monkeypatch, "ollama", s)
    text, usage, seen = await stream("ollama:m")
    assert text == "Hello ü" and seen == ["a.txt", "b.txt"] and usage.input_tokens == 12 and usage.output_tokens == 5
    first, second = [b for p, b in s.asked if p == "/api/chat"]
    assert first["options"] == {"num_ctx": 16384, "num_predict": 50} and first["stream"] is True
    assert first["tools"][0]["function"]["name"] == "look" and not [p for p, _ in s.asked if p == "/v1/chat/completions"]
    *_, said, one, two = second["messages"]
    assert [c["function"]["arguments"] for c in said["tool_calls"]] == [{"at": "a.txt"}, {"at": "b.txt"}] and said["thinking"] == "hm"
    assert (one["role"], one["content"], one["tool_name"]) == ("tool", "<a.txt>", "look") and two["content"] == "<b.txt>"


async def test_an_answer_in_one_piece(serve, monkeypatch):  # noqa: F811
    at(monkeypatch, "ollama", serve(talks("m", {"message": {"role": "assistant", "content": "ok"}, "done": True, "done_reason": "length", "prompt_eval_count": 1, "eval_count": 1})))
    r = await Agent(providers.make_model("ollama:m")).run("hi")
    assert r.output == "ok" and r.response.finish_reason == "length"


async def test_with_too_little_memory_it_asks_for_less(serve, monkeypatch):  # noqa: F811
    full = (500, {"error": "model requires more system memory (5.6 GiB) than is available (2.5 GiB)"})
    s = serve(talks("m", full, SAYS, SAYS))
    at(monkeypatch, "ollama", s)
    assert (await stream("ollama:m"))[0] == "Hello ü" and catalog.window("ollama:m") == 8192
    await stream("ollama:m")
    assert [b["options"]["num_ctx"] for p, b in s.asked if p == "/api/chat"] == [16384, 8192, 8192]


async def test_when_even_the_least_is_too_much_the_reason_is_told(serve, monkeypatch):  # noqa: F811
    s = serve({**talks("m"), "/api/chat": (500, {"error": "model requires more system memory"})})
    at(monkeypatch, "ollama", s)
    with pytest.raises(ModelAPIError, match="more system memory"):
        await Agent(providers.make_model("ollama:m"), model_settings={"timeout": 20}).run("hi")
    assert min(b["options"]["num_ctx"] for p, b in s.asked if p == "/api/chat") == 4096


async def test_errors_of_ollama_arrive(serve, monkeypatch):  # noqa: F811
    at(monkeypatch, "ollama", serve(talks("m", (404, {"error": "model 'm' not found"}), lines({"message": {"content": "a"}, "done": False}, {"error": "it broke"}))))
    with pytest.raises(ModelAPIError, match="not found"):
        await stream("ollama:m")
    with pytest.raises(ModelAPIError, match="it broke"):
        await stream("ollama:m")


def test_how_much_room(serve, monkeypatch):  # noqa: F811
    s = serve(ollama(big=(TOOLS, 131072), little=(CHAT, 2048)))
    at(monkeypatch, "ollama", s)
    room = ADAPTERS["ollama"].room
    assert room("big") == 16384 and room("little") == 2048
    size.choose("ollama:big", 32_000)
    assert room("big") == 32_000 and catalog.window("ollama:big") == 32_000
    size.choose("ollama:big", None)
    monkeypatch.setenv("OLLAMA_CONTEXT_LENGTH", "65536")
    assert room("big") == 65536
    monkeypatch.delenv("OLLAMA_CONTEXT_LENGTH")
    s.answers["/api/ps"] = {"models": [{"name": "big", "context_length": 40000}]}
    adapters.forget_local()
    assert room("big") == 40000                     # another program uses it with more: loading it anew would throw that away


def test_with_little_free_memory_it_asks_for_less_from_the_start(serve, monkeypatch):  # noqa: F811
    s = serve(ollama(big=(TOOLS, 131072)))
    at(monkeypatch, "ollama", s)
    room = ADAPTERS["ollama"].room
    monkeypatch.setattr(local_ai, "free_memory", lambda: 1.2)
    assert room("big") == 8192
    monkeypatch.setattr(local_ai, "free_memory", lambda: 30.0)
    assert room("big") == 8192                      # not another size in the middle of a chat: Ollama would load the model anew
    adapters.forget_local()
    assert room("big") == 16384
    adapters.forget_local()
    monkeypatch.setattr(local_ai, "free_memory", lambda: None)
    assert room("big") == 16384                     # nobody knows
    adapters.forget_local()
    monkeypatch.setattr(local_ai, "free_memory", lambda: 1.2)
    monkeypatch.setattr(local_ai, "on_this_computer", lambda: False)
    assert room("big") == 16384                     # the memory of this computer says nothing about another one
    size.choose("ollama:big", 32_000)
    assert room("big") == 32_000                    # the person's word counts


FREE_MEMORY = local_ai.free_memory


def test_the_free_memory_is_known_here():
    assert 0 < FREE_MEMORY() < 10_000


async def test_a_model_in_ollamas_cloud_is_asked_as_before(serve, monkeypatch):  # noqa: F811
    s = serve({**ollama(**{"x-cloud": (TOOLS, 262144)}), "/v1/chat/completions": {"id": "1", "object": "chat.completion", "created": 1, "model": "x", "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "far"}}]}})
    at(monkeypatch, "ollama", s)
    assert (await Agent(providers.make_model("ollama:x-cloud")).run("hi")).output == "far"
    assert catalog.window("ollama:x-cloud") == 262144


def test_what_is_translated():
    body = {"model": "m", "stream": False, "temperature": 0, "stop": "END", "reasoning_effort": "none", "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}},
            "messages": [{"role": "developer", "content": "be kind"}, {"role": "user", "content": [{"type": "text", "text": "what is it"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}]}]}
    got = to_ollama(body, 8192)
    assert got["messages"] == [{"role": "system", "content": "be kind"}, {"role": "user", "content": "what is it", "images": ["QUJD"]}]
    assert got["options"] == {"temperature": 0, "stop": ["END"], "num_ctx": 8192} and got["think"] is False and got["format"] == {"type": "object"}
    assert "think" not in to_ollama(body, 8192, thinks=False)
    with pytest.raises(ValueError):
        to_ollama({"model": "m", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]}, 8192)


# ---------------------------------------------------- short rules, few tools ---

async def ask(tmp_path, monkeypatch, window, name="ollama:m", **how):
    """(what the model was sent, what the person was told)"""
    class Seen(list):
        last = ()
    seen, told = Seen(), []

    async def answer(messages, info):
        seen.append(info)
        seen.last = messages[-1].parts
        yield "ok"
    (tmp_path / "SWAX.md").write_text("Use tabs.\n" + "long " * 4000, encoding="utf-8")
    monkeypatch.setattr(catalog, "window", lambda spec: window)
    monkeypatch.setattr(catalog, "fetch_window", lambda spec: window)
    h = Harness(FunctionModel(stream_function=answer, model_name=name), workspace=Workspace(tmp_path), listener=lambda k, d: told.append((k, d)), **how)
    h.model_name = name
    await h.turn("hi")
    await h.turn("hi again")
    return seen, [d["text"] for k, d in told if k == "went_on"], h


def weight(info):
    return len(info.instructions or "") + sum(len(t.description or "") + len(json.dumps(t.parameters_json_schema)) for t in info.function_tools)


async def test_a_small_model_gets_short_rules_and_few_tools(tmp_path, monkeypatch):
    seen, told, h = await ask(tmp_path, monkeypatch, 16384)
    names = {t.name for t in seen[0].function_tools}
    assert {"read_file", "write_file", "str_replace", "grep", "bash"} <= names <= small.TOOLS and len(names) <= 10
    assert "Use tabs." in seen[0].instructions and "permission was denied" in seen[0].instructions
    assert [p.content for p in seen.last] == ["hi again"]           # the question is the last thing it reads, and the only thing in it
    assert str(date.today()) in seen[0].instructions
    assert weight(seen[0]) / 4 < small.FIXED
    assert weight(seen[0]) < 10_500                 # about 2,500 tokens, 3,000 characters of them SWAX.md
    assert len(told) == 1 and "16,384" in told[0] and "/context 32k" in told[0]         # said once, not at every message
    assert h.ce.meter.fixed_chars < 11_500          # the meter counts what is really sent
    from swarm.context import window
    tools, rules = await window._sent(h)
    assert set(tools) == names and rules == 0


async def test_a_model_with_room_gets_everything(tmp_path, monkeypatch):
    for size_ in (32_000, 1_000_000, None):
        seen, told, _ = await ask(tmp_path, monkeypatch, size_)
        assert {"task", "multi_edit", "run_tests", "read_skill"} & {t.name for t in seen[0].function_tools} >= {"multi_edit", "run_tests", "read_skill"}
        assert weight(seen[0]) > 20_000 and not told


async def test_a_model_without_tools_is_not_given_any(tmp_path, monkeypatch):
    monkeypatch.setitem(adapters.Ollama._facts, "m", {"tools": False})
    seen, told, _ = await ask(tmp_path, monkeypatch, 131072)
    assert not seen[0].function_tools and "You have no tools" in seen[0].instructions
    assert len(told) == 1 and "can't use tools" in told[0]


@pytest.mark.parametrize("own_set", ["local", "mine"])
async def test_a_small_model_keeps_the_tools_that_a_program_gave_it(tmp_path, monkeypatch, own_set):
    from pydantic_ai.toolsets import FunctionToolset

    from swarm.context import window
    from swarm.tools.toolbox import Toolbox, read_file, repo_map

    def check() -> str:
        return "fine"
    box = Toolbox(local=own_set != "local", mcp_config=None)
    fns = [check, read_file, repo_map] if own_set == "local" else [check]
    box.add_toolset(own_set, FunctionToolset(fns, id="mine"), [f.__name__ for f in fns])
    seen, _, h = await ask(tmp_path, monkeypatch, 16384, toolbox=box)
    names = {t.name for t in seen[0].function_tools}
    assert {"check", "read_file"} <= names <= small.TOOLS | {"check"}             # its own tools, but not all of swax's
    assert set((await window._sent(h))[0]) == names
    monkeypatch.setitem(ADAPTERS["ollama"].__dict__, "facts", lambda id: {"tools": False})
    h._refit()
    assert h.ce.small == "talk" and not h.ce.sends(names)


async def test_what_was_read_once_is_not_read_again(serve, monkeypatch, tmp_path):  # noqa: F811
    """A reminder ("nothing was run") put a paragraph before everything else, and Ollama read the whole chat again: up to a minute without a word."""
    def calls(name, **args):
        return lines({"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}, "done": False},
                     {"message": {"content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 2})
    s = serve(talks("m", calls("write_file", file_path="calc.py", content="x = 1\n"), SAYS, SAYS, SAYS))
    at(monkeypatch, "ollama", s)
    h = Harness("ollama:m", workspace=Workspace(tmp_path))
    await h.turn("write calc.py")
    sent = [b["messages"] for p, b in s.asked if p == "/api/chat"]
    assert h.ce.small == "few" and len(sent) >= 3 and "nothing was run" in sent[-1][-1]["content"]
    for before, after in zip(sent, sent[1:]):
        assert after[:len(before)] == before
    assert "automated feedback" in sent[0][0]["content"]                # its short rules say what such a message is


async def test_what_a_small_model_has_to_know_is_still_told(tmp_path, monkeypatch):
    from swarm.security.permissions import PermissionPolicy
    seen, _, _ = await ask(tmp_path, monkeypatch, 8192, permissions=PermissionPolicy(mode="plan"))
    assert "Plan Mode is on" in str(seen.last[-1].content)


async def test_changing_the_model_changes_the_rules(tmp_path, monkeypatch):
    _, _, h = await ask(tmp_path, monkeypatch, 8192)
    assert h.ce.small == "few" and "`open_page`" not in h.ce.system_prompt()
    h._fit(4096, 200_000, model_name="anthropic:claude-x")
    assert h.ce.small == "" and "`open_page`" in h.ce.system_prompt()


async def test_permissions_still_hold_for_a_small_model(tmp_path, monkeypatch):
    """The rules are short, the locks are the same: they are not in the prompt."""
    from pydantic_ai.models.function import DeltaToolCall

    from swarm.security.permissions import PermissionPolicy
    step = []

    async def answer(messages, info):
        step.append(messages)
        if len(step) == 1:
            yield {0: DeltaToolCall(name="write_file", json_args=json.dumps({"file_path": "x.txt", "content": "no"}), tool_call_id="1")}
        elif len(step) == 2:
            yield {0: DeltaToolCall(name="delete_path", json_args=json.dumps({"path": "keep.txt"}), tool_call_id="2")}
        else:
            yield "done"
    (tmp_path / "keep.txt").write_text("mine")
    monkeypatch.setattr(catalog, "fetch_window", lambda spec: 8192)
    h = Harness(FunctionModel(stream_function=answer, model_name="ollama:m"), workspace=Workspace(tmp_path), permissions=PermissionPolicy(mode="plan"))
    await h.turn("write it")
    assert not (tmp_path / "x.txt").exists() and (tmp_path / "keep.txt").exists()       # refused, and a tool it was not given can't be called


def test_a_small_model_of_the_pool_is_measured_with_its_short_rules(monkeypatch):
    """Counting the full rules, a local model was passed over and a paid one took its place."""
    from swarm import budget
    monkeypatch.setattr(budget, "is_model_available", lambda _: True)
    pool = [budget.PoolEntry("ollama:m", cost="local", tier="fast", max_context=8192)]
    assert budget._eligible_pool(pool, context_tokens=7_000, small_tokens=2_600) == pool
    assert not budget._eligible_pool(pool, context_tokens=12_000, small_tokens=7_600)        # the chat itself is too long
    assert not budget._eligible_pool(pool, context_tokens=7_000)
    big = [budget.PoolEntry("openai:x", cost="paid", tier="fast", max_context=40_000)]
    assert not budget._eligible_pool(big, context_tokens=39_000, small_tokens=1_000)         # it gets everything, so everything counts


def test_a_cloud_model_with_little_room_gets_them_too():
    assert small.reach("openai:gpt-4", 8192) == "few" and "/context" not in small.note("openai:gpt-4", "few", 8192)
    assert small.reach("", None) == small.reach("nonsense:::", None) == ""


# -------------------------------------------------------- why no answer came ---

def test_an_error_names_the_program_that_is_not_running(monkeypatch):
    from pydantic_ai.exceptions import ModelConnectionError
    monkeypatch.setattr(local_ai, "runs", {})
    monkeypatch.setattr(local_ai, "program", lambda: "ollama")
    monkeypatch.setattr(local_ai, "as_a_service", lambda: False)
    providers.make_model("ollama:m")
    providers.make_model("lmstudio:q")
    assert "/provider start ollama" in resilience.explain(ModelConnectionError("m", "x"))
    assert "LM Studio does not answer at" in resilience.explain(ModelConnectionError("q", "x"))
    assert "internet connection" in resilience.explain(ModelConnectionError("gpt-9", "x"))


def test_a_wrong_folder_is_answered_with_the_right_one(tmp_path):
    from swarm import workspace
    from swarm.tools.toolbox import LOCAL_TOOLS
    read = next(f for f in LOCAL_TOOLS if f.__name__ == "read_file")
    for at_ in ("lib/calc.py", "node_modules/x/calc.py", ".hidden/calc.py"):
        (tmp_path / at_).parent.mkdir(parents=True)
        (tmp_path / at_).write_text("x = 1")
    with workspace.use(Workspace(tmp_path)):
        assert read("lib/calc.py").endswith("x = 1")
        said = read("src/Calc.py")
        assert "FileNotFoundError" in said and said.endswith("Use one that exists in this project: lib/calc.py")
        assert "in this project" not in read("nothing.py")
