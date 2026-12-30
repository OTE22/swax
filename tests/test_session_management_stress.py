"""Heavy stress & edge-case tests for Swax session management:
- Conversation branching / forking (`/fork`, `/sessions fork`, `--at N`, tool-call boundary safety)
- Full-text transcript search (`/sessions search`, multi-term AND, base64 skip, corrupt files, 120-session scale)
- Session metadata: tagging, pinning, archiving, retitling, backward compat, and ACP integration.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from swarm.cli import app as cli_app
from swarm.context.todos import Todo, TodoList
from swarm.sessions import (
    MAX_TAGS_PER_SESSION,
    SessionStore,
    _read_head,
    normalize_tag,
    slice_messages_at_turn,
)


def _make_harness(root: Path, messages: list, *, model: str = "test:model", todos: list[Todo] | None = None):
    tl = TodoList()
    if todos:
        tl.items = list(todos)
    ce = SimpleNamespace(todos=tl, freshness=MagicMock, _emit=lambda *a, **kw: None)
    ce.freshness = type("Freshness", (), {})()
    ws = SimpleNamespace(root=root)
    return SimpleNamespace(
        workspace=ws,
        history=list(messages),
        model_name=model,
        ce=ce,
        so_far=lambda: list(messages),
    )


def _turn(user_text: str, assistant_text: str, *, tool_name: str = "", tool_args: dict | None = None, tool_out: str = "") -> list:
    msgs: list = [ModelRequest(parts=[UserPromptPart(content=user_text)], instructions="sys-prompt")]
    if tool_name:
        cid = f"call-{tool_name}-{abs(hash(user_text)) % 10000}"
        msgs.append(ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=tool_args or {}, tool_call_id=cid)]))
        msgs.append(ModelRequest(parts=[ToolReturnPart(tool_name=tool_name, content=tool_out or "ok", tool_call_id=cid)]))
    msgs.append(ModelResponse(parts=[TextPart(content=assistant_text)]))
    return msgs


# =========================================================================
# 1. Backward Compatibility, Corrupt Files & Metadata Resilience
# =========================================================================


def test_legacy_v1_session_loads_searches_and_upgrades_cleanly(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()
    folder = store.project_dir(ws)
    folder.mkdir(parents=True)
    legacy_file = folder / "legacy-001.json"
    msgs = _turn("Explain MVCC snapshot isolation", "MVCC keeps versioned rows.")
    from swarm.sessions import as_json

    legacy_payload = {
        "version": 1,
        "session_id": "legacy-001",
        "title": "Legacy MVCC Chat",
        "root": str(ws.resolve()),
        "model": "test:legacy",
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T01:00:00Z",
        "turns": 1,
        "message_count": len(msgs),
        "todos": [],
        "messages": as_json(msgs),
    }
    legacy_file.write_text(json.dumps(legacy_payload, indent=2), encoding="utf-8")

    # Fast header read works on legacy v1
    head = _read_head(legacy_file)
    assert head["session_id"] == "legacy-001"
    assert "messages" not in head

    listed = store.list(ws)
    assert len(listed) == 1
    r = listed[0]
    assert r.tags == [] and r.pinned is False and r.archived is False
    assert r.forked_from == "" and r.fork_turn == 0

    # Search works on legacy v1
    hits = store.search("mvcc versioned", root=ws)
    assert len(hits) == 1 and hits[0].session.session_id == "legacy-001"

    # Pin + tag upgrades header while keeping metadata before "messages" for fast _read_head
    updated = store.update_meta("legacy-001", root=ws, pinned=True, add_tags=["#DB", "mvcc"])
    assert updated.pinned is True and updated.tags == ["db", "mvcc"]
    assert updated.updated_at == "2025-01-01T01:00:00Z"  # metadata edit does not falsify updated_at
    head2 = _read_head(legacy_file)
    assert head2["pinned"] is True and head2["tags"] == ["db", "mvcc"]
    assert "messages" not in head2


def test_corrupt_metadata_types_and_broken_json_files_never_crash(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()
    folder = store.project_dir(ws)
    folder.mkdir(parents=True)

    # Corrupt files that must be skipped gracefully
    (folder / "empty.json").write_text("", encoding="utf-8")
    (folder / "truncated.json").write_text('{"session_id": "bad", "title": ', encoding="utf-8")
    (folder / "array.json").write_text("[1, 2, 3]", encoding="utf-8")
    (folder / "binary.json").write_bytes(b"\xff\xfe\x00\x01corrupt")
    (folder / "no_id.json").write_text('{"title": "missing id"}', encoding="utf-8")

    # Weird metadata types in an otherwise readable session
    (folder / "weird-meta.json").write_text(json.dumps({
        "version": 1,
        "session_id": "weird-meta",
        "title": "Weird Meta",
        "root": str(ws.resolve()),
        "model": "test:m",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "turns": "not-an-int",
        "message_count": 0,
        "pinned": "false",          # string "false" must NOT become True!
        "archived": "true",         # string "true" must NOT become True!
        "tags": [123, "", "###", "Valid_Tag!", "valid_tag"],
        "fork_turn": "oops",
        "todos": "not-a-list",
        "messages": [],
    }, indent=2), encoding="utf-8")

    listed = store.list(ws)
    assert len(listed) == 1
    r = listed[0]
    assert r.session_id == "weird-meta"
    assert r.pinned is False
    assert r.archived is False
    assert r.tags == ["valid_tag"]
    assert r.turns == 0 and r.fork_turn == 0 and r.todo_count == 0

    # Search also skips broken files cleanly
    hits = store.search("weird", root=ws)
    assert len(hits) == 1 and hits[0].session.session_id == "weird-meta"


def test_resave_preserves_pin_archive_tags_and_fork_lineage(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()
    h = _make_harness(ws, _turn("turn 1", "reply 1"))
    rec = store.save(h, session_id="sess-keep", title="Original")
    store.update_meta(rec.session_id, root=ws, pinned=True, archived=True, add_tags=["prod", "auth"])
    # Simulate another turn auto-saving the same session_id
    h2 = _make_harness(ws, _turn("turn 1", "reply 1") + _turn("turn 2", "reply 2"))
    resaved = store.save(h2, session_id="sess-keep")
    assert resaved.turns == 2
    assert resaved.pinned is True
    assert resaved.archived is True
    assert resaved.tags == ["prod", "auth"]
    assert resaved.created_at == rec.created_at


# =========================================================================
# 2. Forking / Branching Stress & Turn-Boundary Edge Cases
# =========================================================================


def test_fork_at_turn_preserves_tool_pairs_and_leaves_original_byte_identical(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()

    msgs = (
        _turn("Step 1: inspect wal", "Read wal.py", tool_name="read_file", tool_args={"path": "wal.py"}, tool_out="def wal(): pass")
        + _turn("Step 2: add crc32", "Added crc32", tool_name="str_replace", tool_args={"path": "wal.py"}, tool_out="updated")
        + _turn("Step 3: final docs", "Docs done")
    )
    h = _make_harness(ws, msgs, todos=[Todo(content="Verify WAL", status="in_progress", activeForm="Verifying WAL")])
    orig = store.save(h, session_id="orig-chat", title="WAL Implementation", tags=["storage"])
    orig_bytes_before = Path(orig.path).read_bytes()

    # Fork at turn 1: must keep turn 1's ToolCallPart + ToolReturnPart + AssistantText, drop turns 2 & 3
    f1, f1_msgs, f1_todos = store.fork("orig-chat", root=ws, at_turn=1)
    assert f1.session_id != orig.session_id
    assert f1.forked_from == "orig-chat"
    assert f1.fork_turn == 1
    assert f1.turns == 1
    assert f1.tags == ["storage"]
    assert "(fork @t1)" in f1.title
    assert len(f1_todos) == 1
    # Verify tool call / return pair intact and no turn 2 leak
    tool_calls = [p for m in f1_msgs for p in m.parts if isinstance(p, ToolCallPart)]
    tool_returns = [p for m in f1_msgs for p in m.parts if isinstance(p, ToolReturnPart)]
    assert len(tool_calls) == 1 and len(tool_returns) == 1
    assert tool_calls[0].tool_call_id == tool_returns[0].tool_call_id
    assert "crc32" not in json.dumps([str(m) for m in f1_msgs])

    # Fork at turn 2: keeps 2 tool pairs, drops turn 3
    f2, f2_msgs, _ = store.fork("orig-chat", root=ws, at_turn=2, title="Branch Before Docs")
    assert f2.turns == 2 and f2.fork_turn == 2 and f2.title == "Branch Before Docs"
    assert len([p for m in f2_msgs for p in m.parts if isinstance(p, ToolCallPart)]) == 2
    assert len([p for m in f2_msgs for p in m.parts if isinstance(p, ToolReturnPart)]) == 2

    # Original file is untouched byte-for-byte!
    assert Path(orig.path).read_bytes() == orig_bytes_before


def test_slice_trims_dangling_unanswered_tool_call_from_crashed_turn():
    msgs = _turn("hello", "hi") + [
        ModelRequest(parts=[UserPromptPart(content="run tool")]),
        ModelResponse(parts=[ToolCallPart(tool_name="bash", args={"command": "ls"}, tool_call_id="c1")]),
    ]
    sliced, eff = slice_messages_at_turn(msgs, None)
    assert eff == 2
    # The unanswered ToolCallPart response must be trimmed so LLM APIs don't reject the forked history
    assert not any(isinstance(p, ToolCallPart) for p in sliced[-1].parts)
    assert isinstance(sliced[-1], ModelRequest)


def test_fork_validation_errors_and_archived_source_becomes_active_fork(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()

    h = _make_harness(ws, _turn("only one turn", "done"))
    orig = store.save(h, session_id="arch-src", title="Archived Branch")
    store.update_meta("arch-src", root=ws, pinned=True, archived=True, add_tags=["legacy"])

    # Invalid turn bounds must raise ValueError and create no stray files
    files_before = set(store.project_dir(ws).glob("*.json"))
    for bad in (0, -3, 2, 99):
        with pytest.raises(ValueError):
            store.fork("arch-src", root=ws, at_turn=bad)
    assert set(store.project_dir(ws).glob("*.json")) == files_before

    # Forking an archived+pinned session succeeds and yields an ACTIVE, UNPINNED fork with copied tags
    forked, _, _ = store.fork("arch-src", root=ws)
    assert forked.archived is False
    assert forked.pinned is False
    assert forked.tags == ["legacy"]
    assert forked.forked_from == "arch-src"
    # Original remains archived & pinned
    orig_meta = store.find("arch-src", root=ws, include_archived=True)
    assert orig_meta.archived is True and orig_meta.pinned is True


def test_fork_of_fork_chain_titles_and_rapid_20_way_collision_stress(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()
    h = _make_harness(ws, _turn("t1", "a1") + _turn("t2", "a2"))
    root_rec = store.save(h, session_id="root-1", title="Base Design")

    # Fork of fork of fork: title must NOT accumulate "(fork) (fork) (fork)"
    f1, _, _ = store.fork(root_rec.session_id, root=ws)
    f2, _, _ = store.fork(f1.session_id, root=ws, at_turn=1)
    assert f1.title == "Base Design (fork)"
    assert f2.title == "Base Design (fork @t1)"
    assert f2.forked_from == f1.session_id

    # 20 rapid forks in tight loop within the same second -> 20 distinct IDs & files
    ids = set()
    for _ in range(20):
        rec, _, _ = store.fork(root_rec.session_id, root=ws)
        ids.add(rec.session_id)
    assert len(ids) == 20
    assert root_rec.session_id not in ids


def test_fork_from_harness_unsaved_and_cross_project_fork(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()

    # Empty harness cannot be forked
    empty_h = _make_harness(proj_a, [])
    with pytest.raises(ValueError):
        store.fork_from_harness(empty_h)

    # Unsaved in-memory harness with 2 turns -> fork at turn 1 works without touching source
    live_h = _make_harness(proj_a, _turn("first q", "first a") + _turn("second q", "second a"))
    rec, sliced = store.fork_from_harness(live_h, title="From Unsaved", at_turn=1)
    assert rec.turns == 1 and len(sliced) == 2 and rec.title == "From Unsaved"

    # Cross-project fork from proj_a into proj_b
    fork_b, _, _ = store.fork(rec.session_id, root=proj_b, title="Carried Over")
    assert Path(fork_b.root).resolve() == proj_b.resolve()
    assert len(store.list(proj_b)) == 1
    assert store.list(proj_b)[0].forked_from == rec.session_id


# =========================================================================
# 3. Pinning, Archiving, Tagging & `latest` vs Numeric Index Semantics
# =========================================================================


def test_pinned_sorts_first_but_latest_picks_newest_updated_and_skips_archived(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()

    s_old = store.save(_make_harness(ws, _turn("old", "a")), session_id="s-old", title="Old Important")
    # Manually backdate s-old so ordering is deterministic
    p_old = Path(s_old.path)
    d_old = json.loads(p_old.read_text(encoding="utf-8"))
    d_old["updated_at"] = "2026-01-01T10:00:00Z"
    p_old.write_text(json.dumps(d_old, indent=2), encoding="utf-8")

    s_mid = store.save(_make_harness(ws, _turn("mid", "b")), session_id="s-mid", title="Mid Chat")
    p_mid = Path(s_mid.path)
    d_mid = json.loads(p_mid.read_text(encoding="utf-8"))
    d_mid["updated_at"] = "2026-01-02T10:00:00Z"
    p_mid.write_text(json.dumps(d_mid, indent=2), encoding="utf-8")

    s_new = store.save(_make_harness(ws, _turn("new", "c")), session_id="s-new", title="Newest Chat")
    p_new = Path(s_new.path)
    d_new = json.loads(p_new.read_text(encoding="utf-8"))
    d_new["updated_at"] = "2026-01-03T10:00:00Z"
    p_new.write_text(json.dumps(d_new, indent=2), encoding="utf-8")

    # Pin the oldest session
    store.set_pinned("s-old", True, root=ws)

    # list() puts pinned first: [s-old, s-new, s-mid]
    listed = store.list(ws)
    assert [r.session_id for r in listed] == ["s-old", "s-new", "s-mid"]
    # Numeric index "1" matches row #1 of /sessions (pinned s-old)
    assert store.find("1", root=ws).session_id == "s-old"
    # "latest" (used by swax -c / /resume latest) picks newest updated_at (s-new), NOT old pinned s-old!
    assert store.find("latest", root=ws).session_id == "s-new"

    # Archive the newest session -> hidden from list() and skipped by "latest"
    store.set_archived("s-new", True, root=ws)
    assert [r.session_id for r in store.list(ws)] == ["s-old", "s-mid"]
    assert [r.session_id for r in store.list(ws, archived_only=True)] == ["s-new"]
    assert [r.session_id for r in store.list(ws, include_archived=True)] == ["s-old", "s-new", "s-mid"]
    assert store.find("latest", root=ws).session_id == "s-mid"

    # Explicit ID still resolves archived session for unarchive/delete
    assert store.find("s-new", root=ws).archived is True
    store.set_archived("s-old", True, root=ws)
    store.set_archived("s-mid", True, root=ws)
    # When ALL sessions are archived, "latest" raises FileNotFoundError instead of resurrecting archived chats
    with pytest.raises(FileNotFoundError):
        store.find("latest", root=ws, search_all=False)
    # Unarchive works on exact ID
    restored = store.set_archived("s-new", False, root=ws)
    assert restored.archived is False
    assert store.find("latest", root=ws).session_id == "s-new"


def test_tag_normalization_limits_and_filtering(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()
    store.save(_make_harness(ws, _turn("hi", "there")), session_id="t-sess", title="Tag Target")

    assert normalize_tag("#Auth_V2!") == "auth_v2"
    with pytest.raises(ValueError):
        normalize_tag("###")

    rec = store.add_tags("t-sess", ["#Auth", "AUTH", "Bug-Fix", "db"], root=ws)
    assert rec.tags == ["auth", "bug-fix", "db"]
    assert len(store.list(ws, tag="#AUTH")) == 1
    assert len(store.list(ws, tag="nonexistent")) == 0
    assert len(store.list(ws, tag="###")) == 0

    rec2 = store.remove_tags("t-sess", ["BUG-FIX"], root=ws)
    assert rec2.tags == ["auth", "db"]

    # Fill up to MAX_TAGS_PER_SESSION (20) then assert 21st raises ValueError
    more = [f"t{i}" for i in range(MAX_TAGS_PER_SESSION - len(rec2.tags))]
    rec3 = store.add_tags("t-sess", more, root=ws)
    assert len(rec3.tags) == MAX_TAGS_PER_SESSION
    with pytest.raises(ValueError, match="maximum"):
        store.add_tags("t-sess", ["overflow-tag"], root=ws)

    # Empty title rejected, Unicode title accepted
    with pytest.raises(ValueError):
        store.rename_title("t-sess", "   ", root=ws)
    renamed = store.rename_title("t-sess", "日本語 & العربية Session 🚀", root=ws)
    assert renamed.title == "日本語 & العربية Session 🚀"


# =========================================================================
# 4. Full-Text Transcript Search Stress, Base64 Immunity & Scale Test
# =========================================================================


def test_search_multi_term_ranking_tool_output_and_base64_immunity(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "proj"
    ws.mkdir()

    # Session 1: both terms in the SAME assistant message (should rank #1)
    s1 = store.save(
        _make_harness(ws, _turn("Check durability", "The WAL uses CRC32 checksums on every commit.")),
        session_id="s-same-msg",
        title="Durability",
        tags=["storage"],
    )
    # Session 2: terms split across two different turns (matches, ranks below s1)
    s2 = store.save(
        _make_harness(ws, _turn("Tell me about WAL", "Appends records.") + _turn("Checksums?", "Uses CRC32.")),
        session_id="s-split-turns",
        title="Split Notes",
        tags=["storage"],
    )
    # Session 3: match inside tool-return output
    s3 = store.save(
        _make_harness(ws, _turn("Run check", "All green", tool_name="bash", tool_out="WAL verified with CRC32 ok")),
        session_id="s-tool-hit",
        title="Tool Check",
        tags=["ops"],
    )
    # Session 4: archived session with match (must be hidden unless include_archived=True)
    s4 = store.save(
        _make_harness(ws, _turn("Old WAL CRC32 note", "Archived answer")),
        session_id="s-archived-hit",
        title="Archived WAL",
        archived=True,
    )
    # Session 5: multimodal base64 image payload containing a secret needle in binary data
    img_msg = [
        ModelRequest(parts=[UserPromptPart(content="Check the chart")]),
        ModelResponse(parts=[TextPart(content="Chart looks clean")]),
    ]
    s5 = store.save(_make_harness(ws, img_msg), session_id="s-img", title="Image Chat")
    raw_img = json.loads(Path(s5.path).read_text(encoding="utf-8"))
    raw_img["messages"][0]["parts"][0]["content"] = [
        "Check the revenue chart",
        {"data": "iVBORw0KGgoAAAANSUhEUgSecretBase64NeedleXYZ==", "media_type": "image/png"},
    ]
    Path(s5.path).write_text(json.dumps(raw_img, indent=2), encoding="utf-8")

    # Multi-term AND search ranks same-message match above cross-turn split match and hides archived
    hits = store.search("wal crc32", root=ws)
    hit_ids = [m.session.session_id for m in hits]
    assert "s-archived-hit" not in hit_ids
    assert set(hit_ids) == {s1.session_id, s2.session_id, s3.session_id}
    assert hit_ids.index(s1.session_id) < hit_ids.index(s2.session_id)

    # Tag filter narrows search
    ops_hits = store.search("wal crc32", root=ws, tag="ops")
    assert [m.session.session_id for m in ops_hits] == [s3.session_id]
    assert ops_hits[0].role == "tool" and ops_hits[0].turn == 1

    # include_archived=True finds s4
    all_hits = store.search("wal crc32", root=ws, include_archived=True)
    assert s4.session_id in [m.session.session_id for m in all_hits]

    # Image text matches, base64 payload does NOT match
    assert [m.session.session_id for m in store.search("revenue chart", root=ws)] == [s5.session_id]
    assert store.search("SecretBase64NeedleXYZ", root=ws) == []

    # Oversized file cap skips large files safely without crashing
    assert store.search("wal crc32", root=ws, max_file_bytes=10) == []

    # Empty query raises ValueError
    with pytest.raises(ValueError):
        store.search("   ", root=ws)


def test_scale_stress_120_sessions_list_and_search_fast(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "scale-proj"
    ws.mkdir()

    for i in range(120):
        needle = "QuantumNeedleToken" if i in (17, 63, 109) else f"regular-topic-{i}"
        msgs = _turn(f"Question {i} about {needle}", f"Detailed answer {i} " + ("x" * 200))
        store.save(
            _make_harness(ws, msgs),
            session_id=f"scale-{i:03d}",
            title=f"Session {i}",
            tags=["needle"] if i == 63 else ["bulk"],
            pinned=(i == 17),
            archived=(i == 109),
        )

    t0 = time.perf_counter()
    listed = store.list(ws, limit=200)
    list_sec = time.perf_counter() - t0
    assert len(listed) == 119  # 109 is archived
    assert listed[0].session_id == "scale-017"  # pinned first
    assert list_sec < 3.0

    t1 = time.perf_counter()
    hits = store.search("quantumneedletoken", root=ws)
    search_sec = time.perf_counter() - t1
    assert [m.session.session_id for m in hits] == ["scale-017", "scale-063"]
    assert search_sec < 4.0

    # With include_archived=True all 3 match
    hits_arch = store.search("quantumneedletoken", root=ws, include_archived=True)
    assert len(hits_arch) == 3


# =========================================================================
# 5. CLI Command Handlers (`/fork`, `/sessions ...`) & ACP Integration
# =========================================================================


def test_cli_sessions_and_fork_commands_end_to_end(tmp_path: Path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "cli-proj"
    ws.mkdir()

    h = _make_harness(ws, _turn("Alpha question about Raft", "Raft consensus reply") + _turn("Beta follow-up", "Beta reply"))

    class FakeRunner:
        def __init__(self):
            self.harness = h
            self.sessions = store
            self.session_id = None
            self.saved_at = 0.0
            self.active = ""

        def save_session(self, title=""):
            rec = self.sessions.save(self.harness, session_id=self.session_id, title=title, messages=self.harness.so_far())
            self.session_id = rec.session_id
            return rec

        def list_sessions(self, **kw):
            return self.sessions.list(root=ws, **kw)

        def fork_session(self, source="", *, title="", at_turn=None):
            if source:
                rec, msgs, todos = self.sessions.fork(source, root=ws, title=title, at_turn=at_turn)
                self.harness.history = msgs
                self.harness.ce.todos.items = todos
            else:
                rec, sliced = self.sessions.fork_from_harness(self.harness, source_session_id=self.session_id or "", title=title, at_turn=at_turn)
                self.harness.history = sliced
            self.session_id = rec.session_id
            return rec

        def search_sessions(self, query, **kw):
            return self.sessions.search(query, root=ws, **kw)

        def pin_session(self, q, pinned):
            return self.sessions.set_pinned(q, pinned, root=ws)

        def archive_session(self, q, archived):
            return self.sessions.set_archived(q, archived, root=ws)

        def tag_session(self, q, tags, *, remove=False):
            return self.sessions.remove_tags(q, tags, root=ws) if remove else self.sessions.add_tags(q, tags, root=ws)

        def retitle_session(self, q, title):
            return self.sessions.rename_title(q, title, root=ws)

        def delete_session(self, q):
            return self.sessions.delete(q, root=ws)

    fake = FakeRunner()
    monkeypatch.setattr(cli_app, "runner", fake)
    logs: list[tuple[str, str]] = []
    monkeypatch.setattr(cli_app.ui, "ok", lambda msg: logs.append(("ok", str(msg))))
    monkeypatch.setattr(cli_app.ui, "warn", lambda msg: logs.append(("warn", str(msg))))
    monkeypatch.setattr(cli_app.ui, "info", lambda msg: logs.append(("info", str(msg))))
    shown_sessions: list = []
    shown_search: list = []
    monkeypatch.setattr(cli_app.ui, "show_sessions", lambda recs, **kw: shown_sessions.append((recs, kw)))
    monkeypatch.setattr(cli_app.ui, "show_session_search", lambda q, matches, **kw: shown_search.append((q, matches, kw)))

    # Save -> Pin -> Tag -> Title -> Search -> Fork at turn 1 -> Archive -> Filter -> Unarchive
    cli_app.cmd_sessions("save Raft Deep Dive")
    orig_id = fake.session_id
    assert orig_id

    cli_app.cmd_sessions(f"pin {orig_id}")
    cli_app.cmd_sessions(f"tag {orig_id} distributed consensus")
    cli_app.cmd_sessions(f"title {orig_id} Raft Consensus v2")
    cli_app.cmd_sessions("search raft consensus")
    assert len(shown_search) == 1 and len(shown_search[0][1]) == 1

    # /fork at turn 1
    cli_app.cmd_fork("--at 1 Raft Alternative")
    fork_id = fake.session_id
    assert fork_id != orig_id
    assert len(fake.harness.history) == 2  # only turn 1

    # Invalid /fork --at
    cli_app.cmd_fork("--at 0")
    assert any(k == "warn" and ">= 1" in m for k, m in logs)

    # Archive original, list --archived, list --pinned, list --tag
    cli_app.cmd_sessions(f"archive {orig_id}")
    cli_app.cmd_sessions("--archived")
    assert [r.session_id for r in shown_sessions[-1][0]] == [orig_id]
    cli_app.cmd_sessions("--tag distributed")
    assert [r.session_id for r in shown_sessions[-1][0]] == [fork_id]  # orig is archived, fork copied tag!
    cli_app.cmd_sessions(f"unarchive {orig_id}")
    cli_app.cmd_sessions("--pinned")
    assert [r.session_id for r in shown_sessions[-1][0]] == [orig_id]


def test_acp_session_list_metadata_and_delete_archived_session(tmp_path: Path):
    from swarm.cli.acp import ACPServer

    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "acp-proj"
    ws.mkdir()

    s1 = store.save(_make_harness(ws, _turn("hello", "world")), session_id="acp-s1", title="Pinned Active", tags=["api"], pinned=True)
    s2 = store.save(_make_harness(ws, _turn("old", "bye")), session_id="acp-s2", title="Archived Chat", archived=True)
    f1, _, _ = store.fork("acp-s1", root=ws, title="Forked Active")

    srv = ACPServer.__new__(ACPServer)
    srv.store = store
    srv.chats = {}
    srv._by_hub_name = {}
    srv.hub = MagicMock()

    # session/list hides archived by default, puts pinned first, and exposes metadata in _meta.swax
    res = asyncio.run(srv.session_list({"cwd": str(ws)}))
    ids = [s["sessionId"] for s in res["sessions"]]
    assert ids == [s1.session_id, f1.session_id]
    assert res["sessions"][0]["_meta"]["swax"]["pinned"] is True
    assert res["sessions"][0]["_meta"]["swax"]["tags"] == ["api"]
    assert res["sessions"][1]["_meta"]["swax"]["forked_from"] == "acp-s1"

    # includeArchived=True shows s2 too
    res_all = asyncio.run(srv.session_list({"cwd": str(ws), "includeArchived": True}))
    assert s2.session_id in [s["sessionId"] for s in res_all["sessions"]]

    # _swax/delete_session MUST still delete an archived session!
    asyncio.run(srv.delete_session({"sessionId": s2.session_id}))
    assert not Path(s2.path).exists()


def test_skill_audit_and_lean_scaffolding_flags(tmp_path: Path, monkeypatch):
    from swarm.context import skills

    ws = tmp_path / "skill-proj"
    ws.mkdir()
    fake_home = tmp_path / "swax-home"
    monkeypatch.setenv("SWAX_HOME", str(fake_home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    skills.reset_cache()

    created = skills.create_skill_file(
        "lean-audit",
        "Audit HTTP routes for security bugs",
        project=True,
        fork=True,
        manual=True,
        model="fast",
        allowed_tools=["read_file", "grep"],
        paths=["server.py", "routes/**"],
        root=ws,
    )
    text = created.read_text(encoding="utf-8")
    assert "context: fork" in text
    assert "disable-model-invocation: true" in text
    assert "model: fast" in text
    assert "allowed-tools: read_file, grep" in text
    assert 'paths: ["server.py", "routes/**"]' in text

    # Also add an oversized always-listed skill to verify audit flags it
    bloated = skills.create_skill_file("huge-skill", "Oversized", body="x" * 12000, project=True, root=ws)
    assert bloated.is_file()

    rep = skills.audit_skills(ws)
    assert rep["manual_only"] >= 1
    assert rep["path_scoped"] >= 1
    assert any(o["name"] == "huge-skill" for o in rep["oversized"])
    assert any("exceed 8 KB" in r for r in rep["recommendations"])
    skills.reset_cache()
