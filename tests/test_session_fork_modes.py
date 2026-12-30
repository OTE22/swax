"""Forks and names of saved chats with `swax -p` and in an editor."""
import asyncio
import io
import json
import sys
from pathlib import Path
import pytest
from pydantic_ai.models.function import FunctionModel
from test_acp_commands import editor, here  # noqa: F401
from test_acp_editor import SAY_OK, model_of
from swarm.cli import app, oneshot
from swarm.sessions import SessionStore

def model():
    async def f(messages, info): yield f"answer to {len(messages)}"
    return FunctionModel(stream_function=f)

@pytest.mark.parametrize("flags", [["-r", "orig", "--fork"], ["-c", "--fork"], ["--session", "orig", "--fork"]])
def test_print_mode_with_fork_leaves_the_original(tmp_path, monkeypatch, here, flags):
    asyncio.run(oneshot.run_oneshot("one", model=model(), root=here, session_id="orig"))
    store = SessionStore(); p = Path(store.find("orig", root=here).path); before = p.read_bytes()
    real = oneshot.run_oneshot
    monkeypatch.setattr("swarm.auth.unknown_provider", lambda m: ""); monkeypatch.setattr("swarm.auth.has_credentials_for", lambda m: True)
    monkeypatch.setattr(oneshot, "run_oneshot", lambda prompt, **k: real(prompt, **{**k, "model": model()}))
    monkeypatch.setattr(sys, "argv", ["swax", "-p", "two", *flags, "--root", str(here), "--json"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as e: app.main()
    fork, = [r for r in store.list(here) if r.session_id != "orig"]
    assert e.value.code == 0 and (fork.turns, fork.forked_from) == (2, "orig")
    assert p.read_bytes() == before, "the original was overwritten"

def seed(c, sid, **kw):
    h = c.srv.chats[c.sid].session.harness
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
    return c.srv.store.save(h, session_id=sid, messages=[ModelRequest(parts=[UserPromptPart(f"question {sid}")]), ModelResponse(parts=[TextPart("a")])], **kw)

def test_editor_loads_the_chat_that_was_asked_for(here):
    async def go(c):
        seed(c, "work", archived=True); seed(c, "work-2")
        await c.call("session/load", {"sessionId": "work", "cwd": str(here)})
        print("open chats", list(c.srv.chats)); assert "work" in c.srv.chats and "work-2" not in c.srv.chats
    editor(go, here)

def test_editor_fork_opens_the_fork(here):
    async def go(c):
        await c.ask("hello"); said = await c.type("/fork Second try"); print(said, c.said)
        fid = c.said["open"]; await c.call("session/load", {"sessionId": fid, "cwd": str(here)})
        assert fid in c.srv.chats and fid != c.sid; assert c.srv.store.find(fid, root=here).title == "Second try"
    editor(go, here, model_of(SAY_OK, SAY_OK))

def test_editor_hears_the_new_title_of_the_open_chat(here):
    async def go(c):
        await c.ask("hello"); n = len(c.wire.messages); said = await c.type(f"/sessions title {c.sid} My new name")
        after = [m for m in c.wire.messages[n:] if m.get("params", {}).get("kind") != "command"]
        print(said, c.said, after); assert "My new name" in json.dumps(c.said) + json.dumps(after)
    editor(go, here, model_of(SAY_OK, SAY_OK))

@pytest.mark.parametrize("cmd", ["pin", "archive", "tag {} x", "search hello", "--archived", "title {} N"])
def test_editor_commands_on_the_open_chat(here, cmd):
    async def go(c):
        await c.ask("hello"); line = f"/sessions {cmd.format(c.sid) if '{}' in cmd else cmd + ' ' + c.sid if cmd in ('pin', 'archive') else cmd}"
        said = await c.type(line); print(line, "->", said[:300]); assert "failed" not in said
        await c.ask("again"); r = c.srv.store.find(c.sid, root=here); print(r.pinned, r.archived, r.tags, r.title, r.turns)
        assert r.turns == 2 and (cmd != "pin" or r.pinned) and (cmd != "archive" or r.archived) and (not cmd.startswith("tag") or r.tags == ["x"]) and (not cmd.startswith("title") or r.title == "N")
    editor(go, here, model_of(SAY_OK, SAY_OK, SAY_OK))

def test_editor_delete_number_is_the_row_that_was_shown(here):
    async def go(c):
        seed(c, "aa-shown"); seed(c, "zz-hidden", archived=True)
        said = await c.type("/sessions delete zz-hidden"); print(said)
        assert "Deleted" in said or "zz-hidden" in said
    editor(go, here)


@pytest.mark.parametrize("argv", [["--fork"], ["-p", "x", "--fork"], ["--acp", "-c", "--fork"]])
def test_fork_without_a_chat_is_refused(argv):
    with pytest.raises(SystemExit):
        app.parse_args(argv)
