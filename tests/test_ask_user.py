"""ask_user: a model that is unsure asks, and the same turn goes on with the answer."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_acp_editor import SAY_OK, Client, call, home, model_of  # noqa: F401

from swarm.cli import popup
from swarm.security.permissions import PermissionPolicy
from swarm.tools import ask

WHICH = {"question": "Which mail should I use?", "options": ["Outlook in Chrome", "Gmail", "gmail ", "Other"]}


class Asked(Client):
    """An editor that answers questions with `reply`."""

    def __init__(self, folder, model, reply=None, caps=None, **more):
        super().__init__(folder, model, **more)
        self.reply, self.caps, self.questions = reply, caps or {"_meta": {"swax": True, "swaxAsk": True}}, []

    async def __aenter__(self):
        await self.call("initialize", {"protocolVersion": 1, "clientCapabilities": self.caps})
        return self

    async def turn(self, text="go"):
        self.n += 1
        mine = self.n
        await self.srv.handle_message({"id": mine, "method": "session/prompt", "params": {"sessionId": self.sid, "prompt": [{"type": "text", "text": text}]}})
        while True:
            m = await self.wire.recv_until(lambda m: m.get("id") == mine or m.get("method") in ("_swax/ask", "session/request_permission"), 30)
            if "method" not in m:
                return m
            self.questions.append(m)
            if self.reply == "stop":
                await self.srv.handle_message({"method": "session/cancel", "params": {"sessionId": self.sid}})
            else:
                await self.srv.handle_message({"id": m["id"], "result": self.reply})


def watched(*steps):
    """The model, and what it was offered and told."""
    model, seen = model_of(*steps), []
    stream = model.stream_function

    async def watch(messages, info):
        seen.append(({t.name for t in info.function_tools}, str(info.instructions), "".join(str(p.content) for p in messages[-1].parts if p.part_kind == "tool-return")))
        async for part in stream(messages, info):
            yield part
    model.stream_function = watch
    return model, seen


@pytest.mark.parametrize("mode, reply, told", [("default", {"answer": "the one from work"}, "The user answered: the one from work"), ("plan", {"answer": None}, "The user skipped"),
                                               ("yolo", {"outcome": {"outcome": "cancelled"}}, "The user skipped")])
def test_a_question_in_the_extension(home, mode, reply, told):  # noqa: F811
    model, seen = watched(call("ask_user", WHICH), SAY_OK)

    async def run():
        async with Asked(home, model, reply, mode=mode) as c:
            await c.new()
            assert (await c.turn())["result"]["stopReason"] == "end_turn"
            return c.questions, c.updates("tool_call"), c.updates("tool_call_update")
    [q], [start, *_], updates = asyncio.run(run())                  # asked once, and not whether it may ask
    assert q["method"] == "_swax/ask" and q["params"]["question"] == WHICH["question"] and q["params"]["options"] == ["Outlook in Chrome", "Gmail"]
    assert start["title"] == WHICH["question"] and start["toolCallId"] == q["params"]["toolCallId"]
    assert "ask_user" in seen[0][0] and "## Asking the user" in seen[0][1] and seen[1][2].startswith(told)
    assert updates[-1]["status"] == "completed" and told in json.dumps(updates[-1]["content"])


def test_stop_ends_a_question(home):  # noqa: F811
    model, seen = watched(call("ask_user", WHICH), SAY_OK)

    async def run():
        async with Asked(home, model, "stop") as c:
            await c.new()
            return await c.turn(), dict(c.srv.conn._waiting)
    done, waiting = asyncio.run(run())
    assert done["result"]["stopReason"] == "cancelled" and len(seen) == 1 and not waiting


def test_other_editors_and_an_older_extension(home):  # noqa: F811
    model, seen = watched(call("ask_user", WHICH, "a"), call("ask_user", {"question": "What is it called?"}, "b"), SAY_OK)

    async def run(caps, reply, turns):
        async with Asked(home, model, reply, caps) as c:
            await c.new()
            if turns:
                await c.turn()
            return c.questions, "ask" in c.srv.chats[c.sid].session.harness.toolbox.sources
    [q], _ = asyncio.run(run({"fs": {}}, {"outcome": {"outcome": "selected", "optionId": "answer-1"}}, True))
    assert q["method"] == "session/request_permission" and [o["name"] for o in q["params"]["options"]] == ["Outlook in Chrome", "Gmail", "Skip"]
    assert seen[1][2] == "The user answered: Gmail" and "End your turn with the question" in seen[2][2]
    assert asyncio.run(run({"_meta": {"swax": True}}, None, False)) == ([], False)


def test_the_choices():
    assert ask.choices(["a", "A ", "", "Something else…", "b\n c", *"defgh"]) == ("a", "b c", "d", "e", "f", "g")
    assert ask.choices(None) == ()


def test_it_needs_no_permission_and_one_question_comes_after_the_other(tmp_path):
    for mode in ("default", "plan", "auto-edit", "yolo"):
        assert PermissionPolicy(mode=mode, root=tmp_path).evaluate("ask_user", WHICH, tmp_path)[0] == "allow"
    open_now = []

    async def answer(q):
        assert not open_now
        open_now.append(q)
        await asyncio.sleep(0.02)
        open_now.pop()
        return q.text.upper()

    async def run():
        tool, ctx = ask.toolset(answer).tools["ask_user"].function, SimpleNamespace(tool_call_id="1")
        return await asyncio.gather(tool(ctx, "a?"), tool(ctx, "b?"), tool(ctx, "  "))
    assert asyncio.run(run()) == ["The user answered: A?", "The user answered: B?", "Error: the question is empty."]


def test_in_a_terminal_without_a_display_it_ends_the_turn(monkeypatch):
    prompter = popup.DesktopPermissionPrompter(SimpleNamespace(), allow_gui=False)

    async def run():
        return await ask.toolset(prompter.ask_user).tools["ask_user"].function(SimpleNamespace(tool_call_id="1"), "Which?", ["a", "b"])
    assert "End your turn with the question" in asyncio.run(run())
    shown = []
    prompter._gui_ok = True
    monkeypatch.setattr(popup, "_show", lambda dialog, q: shown.append((dialog.__name__, q.options)) or "a")
    assert asyncio.run(run()) == "The user answered: a" and shown == [("_dialog_question", ("a", "b"))]


# ------------------------------------------- swax asks when the model does not see that it is stuck ---

def stuck(home, reply, *steps):  # noqa: F811
    """The questions, what the model was told after each step, and the updates for the chat."""
    model, seen = watched(*steps, SAY_OK)

    async def run():
        async with Asked(home, model, reply) as c:
            await c.new()
            await c.turn()
            return c.questions, c.updates("tool_call"), c.updates("tool_call_update")
    questions, starts, updates = asyncio.run(run())
    return [q["params"] for q in questions], [s[2] for s in seen[1:]], starts, updates


def same(n):
    return [call("list_dir", {"path": "."}, f"s{i}") for i in range(n)]


def wrong(n, start=0):
    return [call("read_file", {"file_path": f"no-such-file-{i}.txt"}, f"w{i}") for i in range(start, start + n)]


def test_the_same_step_again_and_again_leads_to_a_question(home):  # noqa: F811
    [q], told, starts, updates = stuck(home, {"answer": "look in the folder docs"}, *same(5))
    assert q["question"].startswith("I seem to be stuck. I have done the same step again and again") and "list dir" in q["question"]
    assert q["options"] == [ask.ANOTHER_WAY, ask.STOP_HERE]
    assert "The user answered: look in the folder docs. Do that now" in told[3] and "ask_user if you have it" not in told[3]
    assert "Guardrail" not in told[4]                                           # it begins anew after the answer
    assert q["toolCallId"] in [s["toolCallId"] for s in starts] and q["toolCallId"] in [u["toolCallId"] for u in updates]


def test_steps_that_fail_in_a_row_lead_to_a_question_whatever_the_tool(home):  # noqa: F811
    [q], told, *_ = stuck(home, {"answer": ask.ANOTHER_WAY}, *wrong(2), call("str_replace", {"path": "gone.py", "old": "a", "new": "b"}, "x"), *wrong(1, 5))
    assert "The last 4 steps did not work" in q["question"] and "no-such-file-5" in q["question"]
    assert told[3].startswith("Error") and f"The user answered: {ask.ANOTHER_WAY}" in told[3]


def test_a_step_that_works_and_calls_that_fail_together_are_no_reason_to_ask(home):  # noqa: F811
    together = wrong(1, 20)[0]
    together.parts = [p for step in wrong(6, 20) for p in step.parts]
    questions, *_ = stuck(home, {"answer": "x"}, *wrong(3), *same(1), *wrong(2, 10), together)
    assert not questions


def test_stop_ends_the_use_of_tools(home):  # noqa: F811
    [q], told, *_ = stuck(home, {"answer": ask.STOP_HERE}, *wrong(4), call("write_file", {"file_path": "late.txt", "content": "x"}, "z"))
    assert "end your turn now" in told[3] and "end your turn now" in told[4] and not (home / "late.txt").exists()


def test_a_skipped_question_is_not_asked_again_in_the_turn(home):  # noqa: F811
    questions, told, *_ = stuck(home, {"answer": None}, *wrong(9))
    assert len(questions) == 1 and told[8].startswith("Error") and "The user" not in told[8]


def test_only_a_chat_with_a_person_asks(home):  # noqa: F811
    from swarm.harness import Harness
    from swarm.workspace import Workspace
    assert Harness(model_of(SAY_OK), workspace=Workspace(home)).ce.circles is None
