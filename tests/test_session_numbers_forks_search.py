"""Saved chats, their numbers, forks, search and two writers at once: each test was a bug once."""
from __future__ import annotations

import io
import json
import os
import threading
from pathlib import Path

import pytest
from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from rich.console import Console
from test_session_management_stress import _make_harness, _turn

from swarm import sessions as S
from swarm.cli import app, gui
from swarm.cli.runner import Runner
from swarm.context.todos import Todo
from swarm.sessions import SessionStore


@pytest.fixture
def desk(tmp_path, monkeypatch):
    ws = tmp_path / "proj"; ws.mkdir()
    r = Runner.__new__(Runner)
    r.sessions, r.harness = SessionStore(tmp_path / "s"), _make_harness(ws, [])
    r.session_id, r.saved_at, r.active, r._future = None, 0.0, None, None
    r.ws = ws
    monkeypatch.setattr(app, "runner", r)
    r.out = io.StringIO()
    monkeypatch.setattr(gui, "console", Console(file=r.out, width=160, force_terminal=False))
    r.said = []
    for k in ("ok", "warn", "error", "info"):
        monkeypatch.setattr(app.ui, k, lambda m, k=k: r.said.append((k, str(m))))
    return r


def add(r, sid, when, title="", msgs=None, **kw):
    rec = r.sessions.save(_make_harness(r.ws, msgs or _turn(f"q {sid}", "a")), session_id=sid, title=title or sid, **kw)
    p = Path(rec.path); raw = json.loads(p.read_text("utf-8")); raw["updated_at"] = f"2026-12-{when:02d}T10:00:00+00:00"
    p.write_text(json.dumps(raw, indent=2, ensure_ascii=False), "utf-8")
    return p


# ---- 1 numbers
@pytest.mark.parametrize("cmd,kept", [("delete 1", "exists"), ("archive 1", "a"), ("pin 1", "a"), ("title 1 New", "a"), ("tag 1 x", "a"), ("fork 1", "a")])
def test_number_means_the_row_that_was_shown(desk, cmd, kept):
    add(desk, "shown-first", 10); old = add(desk, "hidden-archived", 20, archived=True)
    assert [x.session_id for x in desk.list_sessions()] == ["shown-first"]
    before = old.read_bytes()
    app.cmd_sessions(cmd)
    assert old.exists(), f"/sessions {cmd} DELETED the hidden archived chat: {desk.said}"
    assert old.read_bytes() == before, desk.said
    assert "hidden-archived" not in str(desk.said), desk.said

def test_number_after_a_filtered_list(desk):
    add(desk, "newest", 20); add(desk, "tagged", 10, tags=["auth"])
    app.cmd_sessions("--tag auth")
    assert "tagged" in desk.out.getvalue() and "newest" not in desk.out.getvalue()
    app.cmd_sessions("delete 1")
    assert desk.sessions.list(root=desk.ws)[0].session_id == "newest", desk.said

# ---- 2 latest
def test_continue_fork_skips_archived(desk):
    add(desk, "active", 10); add(desk, "done", 20, archived=True)
    assert desk.sessions.find("latest", root=desk.ws).session_id == "active"
    assert desk.fork_session("latest").forked_from == "active"

def test_exact_id_of_archived_beats_a_fuzzy_match(desk):
    add(desk, "work", 10, archived=True); add(desk, "work-2", 20)
    assert desk.sessions.find("work", root=desk.ws).session_id == "work"

def test_exact_numeric_id(desk):
    add(desk, "2026", 10, archived=True); add(desk, "other", 20)
    assert desk.sessions.find("2026", root=desk.ws).session_id == "2026"

def test_exact_id_in_a_folder_with_more_than_500(desk):
    p = add(desk, "oldest", 1); raw = json.loads(p.read_text("utf-8"))
    for i in range(501):
        raw.update(session_id=f"n{i:04d}", title=f"n{i:04d}", updated_at="2026-12-20T10:00:00+00:00")
        p.with_name(f"n{i:04d}.json").write_text(json.dumps(raw, indent=2), "utf-8")
    assert desk.sessions.find("oldest", root=desk.ws).session_id == "oldest"

def test_latest_with_500_pinned(desk):
    p = add(desk, "newest", 30); raw = json.loads(p.read_text("utf-8"))
    for i in range(500):
        raw.update(session_id=f"p{i:04d}", title=f"p{i:04d}", pinned=True, updated_at="2026-12-02T10:00:00+00:00")
        p.with_name(f"p{i:04d}.json").write_text(json.dumps(raw, indent=2), "utf-8")
    assert desk.sessions.find("latest", root=desk.ws).session_id == "newest"

def test_a_continued_archived_chat_comes_back(desk):
    add(desk, "arch", 10, archived=True)
    desk.resume_session("arch")
    desk.harness.so_far = lambda: desk.harness.history
    desk.save_session()
    assert desk.sessions.find("arch", root=desk.ws).archived, "only looked at"
    desk.harness.history = desk.harness.history + _turn("go on", "yes")
    desk.save_session()
    assert desk.sessions.find("latest", root=desk.ws, search_all=False).session_id == "arch"

# ---- 3 concurrency
def test_update_meta_waits_for_the_other_writer(desk, monkeypatch):
    p = add(desk, "open", 10)
    real, others = S._build_payload, []

    def slow(**kw):
        if not others:                                    # a turn ends just now, in another thread
            others.append(threading.Thread(target=desk.sessions.save, args=(_make_harness(desk.ws, _turn("one", "1") + _turn("SECOND TURN", "2")),), kwargs={"session_id": "open"}))
            others[0].start()
            others[0].join(0.3)
        return real(**kw)
    monkeypatch.setattr(S, "_build_payload", slow)
    desk.pin_session("open", True)
    others[0].join()
    assert "SECOND TURN" in p.read_text("utf-8") and desk.sessions.find("open", root=desk.ws).pinned

def test_no_turn_is_lost_while_someone_else_pins(desk):
    big = [m for i in range(60) for m in _turn(f"q{i}", "a" * 3000)]
    desk.sessions.save(_make_harness(desk.ws, big), session_id="open")
    lost, stop, errors, pins = [], threading.Event(), [], []

    def pinner():
        while not stop.is_set():
            try:
                pins.append(desk.sessions.update_meta("open", root=desk.ws, pinned=len(pins) % 2 == 0))
            except (OSError, ValueError) as exc:
                errors.append(repr(exc))
            stop.wait(0.005)
    t = threading.Thread(target=pinner)
    t.start()
    try:
        for i in range(20):
            big += _turn(f"new{i}", "x")
            desk.sessions.save(_make_harness(desk.ws, big), session_id="open")
            stop.wait(0.05)
            if f"new{i}" not in str(desk.sessions.load("open", root=desk.ws)[1][-2]):
                lost.append(i)
    finally:
        stop.set()
        t.join()
    assert not lost and not errors and len(pins) > 3


@pytest.mark.skipif(os.name != "nt", reason="Windows")
@pytest.mark.parametrize("cmd", ["pin c", "tag c x", "title c New", "archive c", "delete c"])
def test_locked_file_is_a_warning(desk, cmd):
    p = add(desk, "c", 10)
    with p.open("rb"):
        app.cmd_sessions(cmd)
    assert [k for k, _ in desk.said] == ["warn"] and p.exists()

def test_head_over_8k(desk):
    h = _make_harness(desk.ws, _turn("q", "a"), todos=[Todo(content="\n  \"messages\": " + "ü" * 900, status="pending", active_form="x") for _ in range(20)])
    rec = desk.sessions.save(h, session_id="big", title="T" * 20000, tags=[f"t{i}" for i in range(20)], pinned=True)
    got = S._read_head(Path(rec.path))
    assert len(got["title"]) >= 120 and got["pinned"] and "messages" not in got

# ---- 4 markup
@pytest.mark.parametrize("title", ["fix [/etc/hosts] parsing", "array[index] bug", "[red]alert[/red]", "bad [/] tag"])
def test_titles_are_shown_as_written(desk, title):
    add(desk, "c", 10, title=title, msgs=_turn("needle", "a"))
    app.cmd_sessions("")
    assert title in desk.out.getvalue()

def test_title_markup_in_search(desk):
    add(desk, "c", 10, title="t", msgs=_turn("needle in the [/usr/lib] folder of items[0] and items[key]", "a"))
    app.cmd_sessions("search needle")
    assert "items[key]" in desk.out.getvalue() and "[/usr/lib]" in desk.out.getvalue()

def test_query_with_brackets(desk):
    add(desk, "c", 10, msgs=_turn("look at [/usr/lib]", "a"))
    app.cmd_sessions("search [/usr/lib]")
    assert "c" in desk.out.getvalue()

def test_archived_label_is_visible(desk):
    add(desk, "c", 10, archived=True)
    app.cmd_sessions("--archived")
    assert "[archived]" in desk.out.getvalue()

# ---- 6 todos
def test_fork_at_a_turn_has_no_todos_of_later_turns(desk):
    two = _turn("two", "2")
    two[1:1] = [ModelResponse(parts=[ToolCallPart("write_todos", {"todos": []}, "1")])]
    h = _make_harness(desk.ws, _turn("one", "1") + two, todos=[Todo(content="made in turn two", status="pending", active_form="x")])
    desk.sessions.save(h, session_id="c")
    rec, _, todos = desk.sessions.fork("c", root=desk.ws, at_turn=1)
    assert todos == []

# ---- 10 search
def test_flag_words_in_a_quoted_query(desk):
    add(desk, "c", 10, msgs=_turn("what does pytest --all do", "a"))
    app.cmd_sessions('search "pytest --all"')
    assert "pytest --all" in desk.out.getvalue() and "This Folder" in desk.out.getvalue(), desk.said

def test_quotes_find_a_phrase(desk):
    add(desk, "c", 10, msgs=_turn("the connection pool is full", "a"))
    app.cmd_sessions('search "connection pool"')
    assert "c" in desk.out.getvalue(), desk.said

def test_search_only_for_a_flag_word(desk):
    add(desk, "c", 10, msgs=_turn("what does --archived do", "a"))
    app.cmd_sessions('search "--archived"')
    assert "--archived" in desk.out.getvalue()
    app.cmd_sessions("search -- --archived")
    assert "Usage" not in str(desk.said), desk.said

def test_search_a_long_structured_result(desk):
    m = _turn("q", "a"); m[1:1] = [ModelResponse(parts=[ToolCallPart("t", {}, "1")]), ModelRequest(parts=[ToolReturnPart("t", {"rows": ["x" * 5000, "NEEDLE"]}, "1")])]
    add(desk, "c", 10, msgs=m)
    assert desk.search_sessions("NEEDLE")

def test_search_retry_prompt(desk):
    m = _turn("q", "a"); m[1:1] = [ModelResponse(parts=[ToolCallPart("t", {}, "1")]), ModelRequest(parts=[RetryPromptPart("ZEBRAERR no such file", tool_name="t", tool_call_id="1")])]
    add(desk, "c", 10, msgs=m)
    assert desk.search_sessions("ZEBRAERR")

def test_search_says_when_it_skipped_a_big_chat(desk, monkeypatch):
    monkeypatch.setattr(SessionStore.search, "__kwdefaults__", {**SessionStore.search.__kwdefaults__, "max_file_bytes": 5000})
    add(desk, "c", 10, msgs=_turn("NEEDLE", "a" * 9000))
    app.cmd_sessions("search NEEDLE")
    assert "too big: c" in str(desk.said)

# ---- 11 parsing
def test_sessions_fork_with_only_a_title(desk):
    desk.harness = _make_harness(desk.ws, _turn("now", "a"))
    desk.save_session()
    app.cmd_sessions("fork Try Redis cache")
    assert "Forked" in str(desk.said), desk.said

def test_quoted_title_with_from(desk):
    add(desk, "c", 10, title="Raft Deep Dive")
    app.cmd_fork('--from "Raft Deep Dive"')
    assert "Forked" in str(desk.said), desk.said

# ---- current chat
def test_archive_and_title_of_the_open_chat_last(desk):
    desk.harness = _make_harness(desk.ws, _turn("now", "a")); rec = desk.save_session()
    app.cmd_sessions(f"title {rec.session_id} Mine")
    app.cmd_sessions(f"tag {rec.session_id} x"); app.cmd_sessions(f"pin {rec.session_id}")
    again = desk.save_session()
    assert (again.title, again.tags, again.pinned) == ("Mine", ["x"], True)

def test_no_hits_in_the_bytes_of_a_picture(desk):
    m = _turn("q", "a"); m[1:1] = [ModelResponse(parts=[ToolCallPart("shot", {}, "1")]), ModelRequest(parts=[ToolReturnPart("shot", ["ok", BinaryContent(b"\x00\x10\x83\x10" * 900, media_type="image/png")], "1")])]
    p = add(desk, "c", 10, msgs=m); data = json.loads(p.read_text("utf-8"))["messages"][2]["parts"][0]["content"]
    b64 = data[1]["data"][:8]
    assert not desk.search_sessions(b64), f"{b64} is only in the picture"

def test_tip_says_newest(desk):
    add(desk, "newest", 20); add(desk, "pinned-old", 10, pinned=True)
    app.cmd_resume("list"); assert "(newest)" not in str(desk.said)


def test_a_number_that_was_deleted_does_not_mean_the_next_chat(desk):
    add(desk, "a", 20), add(desk, "b", 10)
    app.cmd_sessions(""), app.cmd_sessions("delete 1"), app.cmd_sessions("delete 1")
    assert [r.session_id for r in desk.list_sessions()] == ["b"]


def test_a_number_out_of_the_list_is_not_a_piece_of_an_id(desk):
    add(desk, "chat-7", 20)
    app.cmd_sessions("delete 7")
    assert desk.list_sessions() and "No saved session" in str(desk.said)


def test_todos_of_a_fork_are_those_of_its_turn(desk):
    plan = lambda what: ModelResponse(parts=[ToolCallPart("write_todos", {"todos": [{"content": what, "status": "pending"}]}, what)])
    one, two = _turn("one", "1"), _turn("two", "2")
    one[1:1], two[1:1] = [plan("first")], [plan("second")]
    desk.harness = _make_harness(desk.ws, one + two, todos=[Todo(content="second", status="pending")])
    desk.save_session()
    rec = desk.fork_session(at_turn=1)
    assert [t.content for t in desk.harness.ce.todos.items] == ["first"] == [t.content for t in desk.sessions.load(rec.session_id, root=desk.ws)[2]]


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_a_chat_that_is_being_replaced_is_still_read(desk, monkeypatch):
    add(desk, "c", 10)
    refused, real, text = [], Path.open, Path.read_text

    def once(what):
        def go(self, *a, **k):
            if self.name == "c.json" and len(refused) < 2 and what not in refused:
                refused.append(what)
                raise PermissionError(13, "Permission denied")
            return what(self, *a, **k)
        return go
    monkeypatch.setattr(Path, "open", once(real))
    monkeypatch.setattr(Path, "read_text", once(text))
    assert desk.sessions.load("c", root=desk.ws)[0].session_id == "c" and len(refused) == 2
