"""The terminal's /commands in an editor: `_swax/commands` and `_swax/command` over `swax --acp`."""

from __future__ import annotations

import asyncio
import re
import subprocess
import threading
import time

import pytest
from pydantic_ai.models.function import FunctionModel
from rich.panel import Panel
from rich.table import Table
from test_acp_editor import SAY_OK, Client, model_of
from test_acp_net import befriend, net, until  # noqa: F401  (net is a fixture)

from swarm import checkpoints
from swarm.cli import app
from swarm.cli.acp_commands import MAX_OUTPUT, Screen
from swarm.cli.docs import COMMAND_DOCS

COLOURS = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;[^\x1b]*\x1b\\")


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "work"
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setattr(app, "runner", None, raising=False)
    monkeypatch.setattr("swarm.context.skills.SKILL_ROOTS", [], raising=False)
    work.mkdir()
    (work / "app.py").write_text("x = 1\n")
    git = lambda *a: subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)
    git("init", "-q", "-b", "main"), git("add", "."), git("commit", "-qm", "first")
    return work


class Editor(Client):
    """Types commands and reads what they print."""

    count = 0

    async def type(self, line, columns=100, **more):
        self.count += 1
        self.last = f"c{self.count}"
        r = await self.call("_swax/command", {"sessionId": self.sid, "id": self.last, "text": line, "columns": columns, **more})
        assert "result" in r, r
        self.said = r["result"]
        return self.out(self.last)

    def out(self, id):
        return COLOURS.sub("", "".join(e.get("text") or "" for e in self.swax_events("command") if e["id"] == id))


def editor(scenario, work, model=None, mode="default"):
    async def main():
        async with Editor(work, model or model_of(), mode=mode) as c:
            await c.new()
            await scenario(c)
    asyncio.run(asyncio.wait_for(main(), 60))


def test_the_editor_gets_every_command_of_the_terminal(here):
    async def go(c):
        listed = {x["name"]: x for x in (await c.call("_swax/commands"))["result"]["commands"]}
        assert set(listed) == set(COMMAND_DOCS)
        assert all(x["about"] and x["usage"].startswith(name) for name, x in listed.items())
        assert listed["/to"]["needs"] and not listed["/status"]["needs"]
        # brackets in brackets, as in /memory [add [--global] <rule>]: these run without more words, so one Enter is enough
        assert not any(listed[n]["needs"] for n in ("/memory", "/agents", "/bg", "/net", "/team", "/hooks", "/rewind", "/artifact"))
        assert all(listed[n]["needs"] for n in ("/steer", "/spawn", "/close", "/merge", "/swarm", "/subagent", "/autopilot"))
    editor(go, here)


def test_scratch_shows_the_files_of_this_chat_and_git_does_not(here):
    from swarm import workspace
    from swarm.context import scratch

    async def go(c):
        with workspace.use(c.srv.chats[c.sid].session.harness.workspace):
            saved = scratch.save("your_message", "x" * 5000)
        said = await c.type("/scratch")
        assert "your_message" in said and "is empty" not in said, said
        assert saved.rsplit("/", 2)[1] in said.replace("\n", "")
        status = subprocess.run(["git", "-C", str(here), "status", "--short", "-uall"], check=True, capture_output=True, text=True).stdout
        assert "scratch" not in status
    editor(go, here)


def test_a_replay_that_was_finished_is_not_listed_as_failed(here, monkeypatch):
    from types import SimpleNamespace as Tape
    tapes = [Tape(tape_id=f"tape-{o}", failed=f, outcome=o, failure_reason="", steps=[], prompt="p") for o, f in (("done", True), ("error", True), ("done", False), ("step_limit", True), ("stopped", True))]
    monkeypatch.setattr("swarm.evals.replay.ReplayStore.list", lambda self, **k: tapes)

    async def go(c):
        lines = [line for line in (await c.type("/replay list")).splitlines() if "tape-" in line]
        assert "finished, with a problem" in lines[0] and "fail" in lines[1] and "ok" in lines[2], lines
        assert "paused" in lines[3] and "stopped by you" in lines[4] and "fail" not in lines[3] + lines[4], lines
    editor(go, here)


def test_lists_show_the_time_of_this_computer_and_the_audit_says_what_happened(here):
    from swarm.sessions import local_time

    async def go(c):
        h = c.srv.chats[c.sid].session.harness
        for _ in range(4):
            h.guardrails.check_pre_tool("list_dir", {"path": "."})
        said = await c.type("/guardrails audit")
        assert "list_dir" in said and local_time(h.guardrails.recent_audit(1)[0]["ts"]) in said, said
        await c.type("/rewind save here")
        cp_out = await c.type("/rewind list")
        assert "here" in cp_out and re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d", cp_out), cp_out
    editor(go, here)


def test_commands_print_what_the_terminal_prints_with_its_colours(here):
    async def go(c):
        assert "Session Status" in await c.type("/status")
        assert "\x1b[" in "".join(e.get("text") or "" for e in c.swax_events("command"))
        assert "Did you mean /status" in await c.type("/statsu")
        assert "Usage" in await c.type("/tools --describe")
        (here / "app.py").write_text("x = 2\n")
        assert "+x = 2" in await c.type("/diff")
        await c.type("/permissions plan")
        assert c.said["modes"]["currentModeId"] == "plan"
    editor(go, here)


def test_a_narrow_chat_gets_no_line_that_is_too_long(here):
    async def go(c):
        for line in ("/status", "/tools", "/doctor", "/cost", "/context", "/permissions", "/guardrails", "/agents", "/sessions", "/mcp"):
            out = await c.type(line, columns=36)
            assert out.strip(), line
            assert max(map(len, out.splitlines())) <= 36, (line, out)
            assert "…" not in out or line in ("/sessions",), (line, out)
    editor(go, here)


def test_frames_are_left_out_and_wide_tables_are_stacked_only_when_narrow():
    def table():
        t = Table("name", "state", "note")
        t.add_row("[b]one[/]", "", "a [literal \\[x]] note")
        return Panel(t, title="[b]Title[/]")

    class Server:
        def _notify_swax(self, chat, kind, **data):
            self.got = data.get("text")
    server = Server()
    for width, expect in ((36, "Title\none\n  note: a note"), (100, None)):
        screen = Screen(server, "s", "c", width)  # type: ignore[arg-type]
        screen.console.print(table())
        screen.flush()
        lines = [x.rstrip() for x in COLOURS.sub("", server.got).splitlines()]
        assert "Title" in lines[0] and "╭" not in server.got
        if expect:
            assert lines[1] == "one" and lines[2].startswith("  note: a") and "state" not in server.got
        else:
            assert "state" in server.got


def test_too_much_output_is_cut_once():
    sent = []
    server = type("S", (), {"_notify_swax": lambda self, chat, kind, **d: sent.append(d["text"])})()
    screen = Screen(server, "s", "c", 80)  # type: ignore[arg-type]
    for _ in range(3):
        screen.write("x" * MAX_OUTPUT), screen.flush()
    assert len(sent) == 2 and "not shown" in sent[1]


def test_a_command_that_needs_the_model_comes_back_as_the_next_turn(here):
    async def go(c):
        await c.type("/plan add a test")
        assert "add a test" in c.said["prompt"] and c.said["modes"]["currentModeId"] == "plan"
        await c.type("/plan")
        assert "prompt" not in c.said and c.said["modes"]["currentModeId"] == "default"
        for words, mode, says in (("on", "plan", "ON"), ("on", "plan", "already"), ("off", "default", "OFF"), ("off", "default", "already")):
            assert says in await c.type(f"/plan {words}")                           # not a goal called "off"
            assert "prompt" not in c.said and c.srv.chats[c.sid].permissions.mode == mode
        await c.type("/followup go on")
        assert c.said["prompt"] == "go on"
    editor(go, here)


def test_while_swax_works_notes_reach_it_and_the_rest_waits(here):
    class Gate(asyncio.Event):
        reached = False

        async def wait(self):
            self.reached = True
            return await super().wait()

    gate = None

    async def go(c):
        turn = asyncio.create_task(c.srv.handle_message(
            {"id": 900, "method": "session/prompt", "params": {"sessionId": c.sid, "prompt": [{"type": "text", "text": "go"}]}}))
        await until(lambda: gate.reached)                       # a note that comes earlier goes out with the first request
        assert "queued" in await c.type("/btw use tabs")
        assert "queued" in await c.type("/followup then test")
        pending = await c.type("/pending")
        assert "use tabs" in pending and "then test" in pending
        for line in ("/resume latest", "/rewind latest"):
            assert "while the agent works" in (await c.type(line)).replace("\n", " "), line
        gate.set()
        await turn

    async def main():
        nonlocal gate
        gate = Gate()
        async with Editor(here, model_of(SAY_OK, SAY_OK, SAY_OK, gate=gate), mode="default") as c:
            await c.new()
            await go(c)
    asyncio.run(asyncio.wait_for(main(), 60))


def test_rewind_puts_files_and_chat_back_and_shows_the_chat_again(here):
    async def go(c):
        await c.ask("first question")
        await c.type("/rewind save before")
        (here / "app.py").write_text("x = 'broken'\n")
        await c.ask("second question")
        before = len(c.wire.messages)
        assert "Rewound" in await c.type("/rewind before")
        assert (here / "app.py").read_text() == "x = 1\n"
        again = [m["params"]["update"]["content"]["text"] for m in c.wire.messages[before:]
                 if m.get("method") == "session/update" and m["params"]["update"]["sessionUpdate"] == "user_message_chunk"]
        assert again == ["first question"]
        kinds = [m["params"]["kind"] for m in c.wire.messages[before:] if m.get("method") == "_swax/event"]
        assert kinds.index("replay") < kinds.index("replayed")
    editor(go, here, model_of(SAY_OK, SAY_OK))


def test_a_reopened_chat_shows_a_note_as_it_was_written(here):
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    from swarm.context.engineering import BTW_NOTE, STEER_NOTE

    async def go(c):
        chat = c.srv.chats[c.sid]
        chat.session.harness.history = [ModelRequest(parts=[UserPromptPart(n + "Use big buttons.")]) for n in ("", BTW_NOTE, STEER_NOTE)]
        c.srv.replay(chat)
        assert [u["content"]["text"] for u in c.updates("user_message_chunk")] == ["Use big buttons."] * 3
    editor(go, here)


def test_resume_tells_the_editor_which_chat_to_open(here):
    async def go(c):
        await c.ask("hello")
        await c.type("/sessions save mine")
        await c.type("/resume latest")
        assert c.said["open"] == c.sid
        await c.type("/resume nope")
        assert not c.said.get("open")
        assert "open" in (await c.type(f"/sessions delete {c.sid}")).lower()
    editor(go, here, model_of(SAY_OK))


def test_two_chats_do_not_see_each_others_output(here):
    async def go(c):
        first = c.sid
        await c.new()
        second = c.sid
        assert first != second
        both = [c.srv.chats[i].desk.do(i, "/status", 100, []) for i in (first, second)]
        await asyncio.gather(*both)
        for mine, other in ((first, second), (second, first)):
            assert mine in c.out(mine) and other not in c.out(mine)
    editor(go, here)


def test_two_commands_at_once_keep_their_own_answers(here, monkeypatch):
    def slow(arg):
        time.sleep(0.5)
        app.ui.info("done")

    async def go(c):
        monkeypatch.setitem(app.COMMANDS, "/docker", (slow, *app.COMMANDS["/docker"][1:]))
        desk = c.srv.chats[c.sid].desk
        first = asyncio.create_task(desk.do("a", "/docker", 80, []))
        await asyncio.sleep(0.1)
        assert await desk.do("b", "/followup go on", 80, []) == {"prompt": "go on"}
        assert await first == {} and "done" in c.out("a") and "done" not in c.out("b")
    editor(go, here)


def test_a_helper_works_in_its_own_block(here):
    async def stream(messages, info):
        yield "All good."

    async def go(c):
        assert "ready" in await c.type("/spawn bob")
        await c.type("/to bob say hi")
        helper = await until(lambda: next((e["id"] for e in c.swax_events("helper") if e["name"] == "bob"), None))
        await until(lambda: "All good." in c.out(helper))
        assert c.sid not in c.out(helper)
        assert "bob" in await c.type("/agents")
        await c.type("/close bob")
        assert "bob" not in c.srv.hub.sessions
    editor(go, here, FunctionModel(stream_function=stream))


def test_a_merge_that_cannot_happen_leaves_the_helper_alone(here):
    async def go(c):
        await c.type("/spawn ann --worktree")
        (here / "app.py").write_text("x = 3\n")
        assert "uncommitted" in await c.type("/merge ann")
        assert "ann" in c.srv.hub.sessions
        (here / "app.py").write_text("x = 1\n")
        (here / ".agent" / "worktrees" / "ann" / "new.py").write_text("y = 1\n")
        assert "Merged 1 commit" in await c.type("/merge ann")
        assert (here / "new.py").exists()
    editor(go, here)


def test_a_command_can_be_stopped(here, monkeypatch):
    async def go(c):
        slow = asyncio.create_task(c.type("/subagent look"))
        await until(lambda: c.srv.chats[c.sid].desk._running)
        await c.srv.handle_message({"id": 901, "method": "_swax/command", "params": {"sessionId": c.sid, "stop": "c1"}})
        await asyncio.wait_for(slow, 10)
        assert not c.srv.chats[c.sid].desk._running

    async def main():
        async with Editor(here, model_of(SAY_OK, gate=asyncio.Event()), mode="default") as c:
            await c.new()
            await go(c)
    asyncio.run(asyncio.wait_for(main(), 60))


def test_a_command_can_be_stopped_before_it_waits_for_anything(here, monkeypatch):
    """Stop in the first moment: it used to hide the output only, and the command went on."""
    reached, go_on = threading.Event(), threading.Event()
    real = app.handle_command

    def late(line):
        reached.set()
        go_on.wait(10)
        return real(line)
    monkeypatch.setattr(app, "handle_command", late)

    async def main():
        async with Editor(here, model_of(SAY_OK, gate=asyncio.Event()), mode="default") as c:
            await c.new()
            slow = asyncio.create_task(c.type("/subagent look"))
            await until(reached.is_set)
            await c.srv.handle_message({"id": 901, "method": "_swax/command", "params": {"sessionId": c.sid, "stop": "c1"}})
            go_on.set()
            await asyncio.wait_for(slow, 10)
            assert not c.srv.chats[c.sid].desk._running
    asyncio.run(asyncio.wait_for(main(), 60))


def test_the_network_commands_use_the_editors_own_connection(net, tmp_path):  # noqa: F811
    async def go(desk, walid):
        c = desk.c
        c.folder = tmp_path / "work"
        await c.new()
        run = Editor.type.__get__(c), Editor.out.__get__(c)
        c.count, c.out = 0, run[1]
        assert "omar" in await run[0]("/net status")
        address = await befriend(desk, walid)
        await run[0]("/chat @walid")
        assert c.said["page"] == address
        await run[0]("/chat @walid hello there")
        await until(lambda: any(m["text"] == "hello there" for m in desk.state["friends"][0]["log"]))
        assert "not your friend" in (await run[0]("/chat @nobody")).replace("\n", " ") or not c.said.get("page")

        # The question before anything is sent is on the Network page, so it opens. The answer comes into the command's box.
        for line, page, answer in (("/net ask @walid Tabs or spaces?", address, "Spaces"), ("/net council --friends Which day?", "", "Friday")):
            assert "before you press Send" in " ".join((await run[0](line)).split())
            assert (c.said["page"], c.said["keep"]) == (page, True)
            box = c.last
            await desk("decide", id=(await desk.request("outbound"))["id"], choice="accept")
            walid.confirm.decide(await until(lambda: next(iter(walid.confirm.pending), None)), {"action": "manual", "answer": answer})
            await until(lambda box=box, answer=answer: answer in c.out(box))
        assert [m["text"] for m in desk.state["friends"][0]["log"]][-2:] == ["Tabs or spaces?", "Spaces"]      # it is there too
        said = " ".join(c.out(box).split())
        assert "Not checked by enough people: 0 agree, 0 corrected it, 0 disagree. Answer of @walid" in said and "PoPV" not in said

        await run[0]("/net off")
        await until(lambda: desk.state["status"] == "off")
    net(go)


def test_checkpoints_of_one_second_stay_in_order_and_have_names_of_one_line(here, monkeypatch):
    monkeypatch.setattr(checkpoints.time, "time_ns", lambda: 1_700_000_000_000_000_000)      # a clock that stands still
    cp = checkpoints.CheckpointManager(here)
    made = [cp.create(label=f"number {n}\nsecond line") for n in range(3)]
    assert [r.cp_id for r in cp.list()] == [r.cp_id for r in reversed(made)]
    assert made[0].label == "number 0 second line"


# ------------------------------------------- what came from outside: channels, the web page, other terminals

def post(ch, sender, text):
    import json
    import urllib.request
    req = urllib.request.Request(f"{ch.endpoint}/send", method="POST", headers={"X-Swax-Channel-Secret": ch.secret, "Content-Type": "application/json"},
                                 data=json.dumps({"sender_id": sender, "chat_id": sender, "content": text}).encode())
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


async def pair(c, name="lena"):
    """Start a channel in the chat `c.sid`, and let `name` in."""
    out = await c.type("/channels start fakechat --port 0 --relay")
    ch = c.srv.hub.channels.channels["fakechat"]
    assert "live at" in out
    asked = await asyncio.to_thread(post, ch, name, "hello")
    assert "Paired" in await c.type(f"/channels pair fakechat {asked['code']}")
    return ch


def test_a_channel_writes_to_the_chat_that_started_it_and_never_to_another(here):
    async def scenario(c):
        other = c.sid
        await c.new()
        ch = await pair(c)
        assert any("/channels pair fakechat" in e["text"] and e["sessionId"] == c.sid for e in c.swax_events("note"))
        got = await asyncio.to_thread(post, ch, "lena", "Which port does it use?")
        assert got == {"ok": True, "accepted": True, "dispatched_as": "prompt"}
        await until(lambda: c.swax_events("turn_end"))
        assert [e["sessionId"] for e in c.swax_events("turn")] == [c.sid] and "Which port" in c.swax_events("turn")[0]["text"]
        assert not c.srv.chats[other].session.harness.history
        await c.call("_swax/delete_session", {"sessionId": c.sid})
        got = await asyncio.to_thread(post, ch, "lena", "Still there?")
        assert not got["accepted"] and "not running" in got["error"] and not c.srv.chats[other].session.harness.history
    editor(scenario, here)


@pytest.mark.parametrize("word, ran", [("allow", True), ("deny", False)])
def test_a_paired_person_or_the_web_page_can_answer_the_card(here, word, ran):
    from test_acp_editor import call

    async def scenario(c):
        ch = await pair(c)
        perms = c.srv.chats[c.sid].permissions
        turn = asyncio.ensure_future(c.srv.handle_message({"id": 900, "method": "session/prompt", "params": {
            "sessionId": c.sid, "prompt": [{"type": "text", "text": "go"}]}}))
        await until(lambda: perms.prompter.list_pending())
        [open_] = perms.prompter.list_pending()
        assert open_["tool"] == "write_file"
        got = await asyncio.to_thread(post, ch, "lena", f"{word} {open_['req_id']}")
        assert got["applied"] is True
        await c.wire.recv_until(lambda m: m.get("id") == 900, 30)
        await turn
        assert (here / "new.txt").exists() is ran and not perms.prompter.list_pending()
        assert len(c.swax_events("answered")) == 1
        assert not perms.prompter.decide(open_["req_id"], "allow_once"), "one answer is enough"
    editor(scenario, here, model_of(call("write_file", {"file_path": "new.txt", "content": "hi"}), SAY_OK))


def test_a_window_has_a_name_that_other_terminals_can_write_to(here):
    from swarm.cross_session import discover_local_sessions, send_cross_session_message

    async def scenario(c):
        first = c.sid
        assert [p.name for p in discover_local_sessions()] == ["work"]
        await c.new()
        assert "desk" in await c.type("/rename desk")
        [me] = discover_local_sessions()
        got = await send_cross_session_message(me, sender_name="other", sender_root="", text="The tests are green.")
        assert me.name == "desk" and got["ok"]
        await until(lambda: c.swax_events("turn_end"))
        [turn] = c.swax_events("turn")
        assert turn["sessionId"] == c.sid != first and "The tests are green." in turn["text"]
    editor(scenario, here)


def test_stop_says_that_waiting_messages_are_dropped(here, monkeypatch):
    async def scenario(c):
        ce = c.srv.chats[c.sid].session.harness.ce
        monkeypatch.setattr(ce, "pending", lambda: [("followup", "a"), ("btw", "b")])
        await c.srv.session_cancel({"sessionId": c.sid})
        [note] = c.swax_events("note")
        assert "2 messages" in note["text"] and "dropped" in note["text"]
        await c.srv.session_cancel({"sessionId": c.sid})
        assert len(c.swax_events("note")) == 1
    editor(scenario, here)


def test_tools_says_which_ones_are_off(here, monkeypatch):
    from swarm.tools import computer

    monkeypatch.setattr(computer, "supported", lambda: True)

    async def scenario(c):
        monkeypatch.setattr(computer, "on", lambda: False)
        out = await c.type("/tools")
        assert "/computer turns it on" in out and "computer_look" not in out and "/find turns it on" in " ".join(out.split())
    editor(scenario, here)


def test_a_helper_can_still_ask_after_the_chat_was_stopped(here):
    from test_acp_editor import call

    async def scenario(c):
        chat = c.srv.chats[c.sid]
        await c.type("/spawn scout")
        await c.srv.session_cancel({"sessionId": c.sid})
        assert chat.cancelled
        await c.type("/to scout write it")
        [card] = await until(lambda: [m["params"] for m in c.wire.messages if m.get("method") == "session/request_permission"])
        assert card["_meta"]["swax"]["helper"] == "scout"
        assert chat.permissions.prompter.decide(chat.permissions.prompter.list_pending()[0]["req_id"], "allow_once")
        await until(lambda: (here / "by_scout.txt").exists())
    editor(scenario, here, model_of(call("write_file", {"file_path": "by_scout.txt", "content": "hi"}), SAY_OK))
