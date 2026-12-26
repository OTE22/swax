"""What swax keeps on disk: how large, for whom, and which of two keys counts."""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from swarm import auth, paths
from swarm.checkpoints import CheckpointManager
from swarm.cli import models_ui
from swarm.harness import Harness
from swarm.net.social import AuditLog, FriendStore
from swarm.security import trust
from swarm.security.guardrails import GuardrailEngine
from swarm.sessions import SessionStore, as_json
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def test_the_prompt_is_kept_once_and_the_chat_goes_on(tmp_path):
    seen = []

    async def stream(messages, info):
        seen.append((messages, info.instructions))
        yield f"answer {len(seen)}"

    async def fn(messages, info):
        return ModelResponse(parts=[TextPart("x")])

    def fresh():
        return Harness(FunctionModel(fn, stream_function=stream), workspace=Workspace(tmp_path), prompt="RULES OF SWAX " * 50,
                       toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False))
    store = SessionStore(base_dir=tmp_path / "chats")

    async def run():
        h = fresh()
        async with h:
            for n in range(4):
                await h.turn(f"question {n}")
        before = [getattr(m, "instructions", None) for m in h.history]
        record = store.save(h, session_id="s1")
        assert [getattr(m, "instructions", None) for m in h.history] == before and sum(map(bool, before)) >= 4      # the open chat is not touched
        text = open(record.path, encoding="utf-8").read()
        assert sum("RULES OF SWAX" in str(m.get("instructions")) for m in json.loads(text)["messages"]) == 1
        CheckpointManager(tmp_path, base_dir=tmp_path / "cp").create(h)
        meta = next((tmp_path / "cp").rglob("meta.json")).read_text(encoding="utf-8")
        assert sum(bool(m.get("instructions")) for m in json.loads(meta)["messages"]) == 1
        later = fresh()
        later.history = store.load("s1", root=tmp_path)[1]
        async with later:
            assert await later.turn("and now?") == "answer 5"
        messages, prompt = seen[-1]
        said = [p.content for m in messages for p in m.parts if isinstance(p, (UserPromptPart, TextPart))]
        assert [s for s in said if str(s).startswith(("question", "answer"))] == [x for n in range(4) for x in (f"question {n}", f"answer {n + 1}")]
        assert "RULES OF SWAX" in prompt
    asyncio.run(run())
    assert as_json([]) == []


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def test_logs_get_a_line_more(home):
    log = AuditLog()
    log.record("one", {}), log.record("two", {"text": "أهلا"})
    assert [json.loads(line)["event"] for line in log.path.read_text(encoding="utf-8").splitlines()] == ["one", "two"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
def test_what_is_kept_is_for_its_owner_only(home, tmp_path):
    home.mkdir(mode=0o755)
    old = home / "net_audit.jsonl"
    old.write_text("{}\n")
    old.chmod(0o644)
    AuditLog().record("x", {})
    FriendStore().save()
    trust.trust(tmp_path)
    GuardrailEngine(root=tmp_path)._audit("dlp", "x", {})
    files = [f for f in home.rglob("*") if f.is_file()]
    assert {"net_audit.jsonl", "friends.json", "trusted.json", "guardrails_audit.jsonl"} <= {f.name for f in files}
    assert {f.name: oct(stat.S_IMODE(f.stat().st_mode)) for f in files if stat.S_IMODE(f.stat().st_mode) != 0o600} == {}


def test_two_different_keys_are_pointed_out(home, monkeypatch):
    monkeypatch.setattr(auth, "load_auth", lambda: {"openai": {"api_key": "new-key"}})
    monkeypatch.setattr(auth, "_new_here", set())
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert auth.two_keys("openai") == ""
    monkeypatch.setenv("OPENAI_API_KEY", "new-key")
    assert auth.two_keys("openai") == ""
    monkeypatch.setenv("OPENAI_API_KEY", "old-key")
    assert auth.key_for("openai", "OPENAI_API_KEY") == "old-key"
    from swarm import adapters
    line = models_ui.status_line("openai", adapters.Status(adapters.CONNECTED))
    assert "OPENAI_API_KEY from the environment or .env is used" in line and "old-key" not in line and "new-key" not in line
    monkeypatch.setattr(auth, "_new_here", {"openai"})
    assert auth.key_for("openai", "OPENAI_API_KEY") == "new-key" and auth.two_keys("openai").startswith("from the next start on")
    assert auth.two_keys("ollama") == auth.two_keys("nobody") == ""


def test_a_line_is_added_whole(tmp_path):
    paths.add_private(tmp_path / "new" / "a.log", "one")
    paths.add_private(tmp_path / "new" / "a.log", "two")
    assert (tmp_path / "new" / "a.log").read_text().split() == ["one", "two"]
