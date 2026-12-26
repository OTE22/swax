"""Which pictures `@name.png` in a prompt may take along, and other findings of the third scan of 26 December 2026."""

from __future__ import annotations

import asyncio
import functools
import os
import stat
import subprocess
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import BinaryContent, ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from swarm.context import vision
from swarm.context.vision import parse_prompt_with_images
from swarm.harness import Harness
from swarm.hooks import _fill
from swarm.hub import Hub
from swarm.net.identity import Identity
from swarm.net.node import SwaxNode
from swarm.security.permissions import PermissionPolicy
from swarm.sessions import SessionStore
from swarm.tools.subagent import run_subagent
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40


def running(test):
    @functools.wraps(test)
    def run(*args, **kwargs):
        asyncio.run(test(*args, **kwargs))
    return run


def looking(seen: list) -> FunctionModel:
    """A model that notes the pictures it gets."""
    def note(messages):
        for m in messages:
            for p in m.parts:
                content = getattr(p, "content", None)
                seen.extend(i for i in content if isinstance(i, BinaryContent)) if isinstance(content, (list, tuple)) else None

    async def fn(messages, info):
        note(messages)
        return ModelResponse(parts=[TextPart("ok")])

    async def stream(messages, info):
        note(messages)
        yield "ok"
    return FunctionModel(fn, stream_function=stream)


@pytest.fixture
def places(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "mine.png").write_bytes(PNG)
    (tmp_path / "private.png").write_bytes(PNG)
    return SimpleNamespace(work=work, outside=tmp_path / "private.png")


def box():
    return Toolbox(local=False, mcp_config=None, enable_mcp=False)


@pytest.mark.parametrize("name", ["{outside}", "../private.png", "mine.png"])
@running
async def test_a_question_from_the_network_takes_no_picture_along(places, tmp_path, monkeypatch, name):
    monkeypatch.chdir(places.work)
    seen: list = []
    hub = Hub()
    node = SwaxNode(hub, Identity.generate("host"), consultant_model=looking(seen), shared_skills_dir=tmp_path / "shared",
                    friends_path=tmp_path / "f.json", audit_path=tmp_path / "a.jsonl", loans_path=tmp_path / "l.json")
    question = f"What is in @{name.format(outside=places.outside)} ?"
    answer = await node._draft_with_consultant("r1234567", SimpleNamespace(sender="@eve#1", question=question, tags=[]))
    assert answer == "ok" and seen == []
    await hub.close()


@running
async def test_what_a_person_types_takes_pictures_from_anywhere(places):
    for sender in ("user", "acp", "web"):
        seen: list = []
        hub = Hub()
        await hub.spawn("main", looking(seen), root=places.work, toolbox=box())
        await hub.ask("main", f"@{places.outside} and @mine.png", sender=sender)
        assert len(seen) == 2, sender
        await hub.close()


@running
async def test_what_an_agent_writes_takes_only_what_it_may_read(places):
    seen: list = []
    hub = Hub()
    policy = PermissionPolicy(root=places.work)
    await hub.spawn("main", looking(seen), root=places.work, toolbox=box(), permissions=policy)
    await hub.ask("main", f"@{places.outside} @../private.png", sender="scout")
    assert seen == []
    await hub.ask("main", "@mine.png", sender="scout")
    assert len(seen) == 1
    seen.clear()
    await asyncio.wrap_future(hub.send("main", "clear"))
    policy.add_deny("read_file:*mine.png")
    await hub.ask("main", "@mine.png", sender="scout")
    assert seen == []
    await hub.close()


@running
async def test_a_helper_takes_only_what_it_may_read(places):
    seen: list = []
    parent = Harness(looking(seen), workspace=Workspace(places.work), toolbox=box(), permissions=PermissionPolicy(root=places.work))
    await run_subagent(parent, f"look at @{places.outside}")
    assert seen == []
    await run_subagent(parent, "look at @mine.png")
    assert len(seen) == 1


def test_a_server_named_by_an_agent_is_not_even_looked_at(places):
    def never(path):
        raise AssertionError(path)
    for name in ("//evil.example.com/a/x.png", r"\\evil.example.com\a\x.png", r"\/evil.example.com/x.png"):
        assert parse_prompt_with_images(f"see @{name}", places.work, never)[1] == []


def test_names_inside_an_attached_file_are_only_text(places):
    text = f'<file uri="file:///x.css">\nurl(@{places.outside})\n</file>\n\nand @mine.png'
    assert parse_prompt_with_images(text, places.work)[1] == [str((places.work / "mine.png").resolve())]


def test_the_picture_itself_says_what_it_is(places):
    for name, data, kind in (("a.png", b"\xff\xd8\xff\xe0..", "image/jpeg"), ("b.jpg", b"RIFF1234WEBPVP8 ", "image/webp"), ("c.png", b"GIF89a..", "image/gif")):
        (places.work / name).write_bytes(data)
        assert parse_prompt_with_images(f"@{name}", places.work)[0][1].media_type == kind
    (places.work / "keys.png").write_text("API_KEY=1")
    payload, attached = parse_prompt_with_images("@keys.png", places.work)
    assert attached == [] and "not a PNG" in payload[1] and not any(isinstance(p, BinaryContent) for p in payload)


def test_too_big_and_too_many(places, monkeypatch):
    monkeypatch.setattr(vision, "MAX_IMAGE_BYTES", 100)
    monkeypatch.setattr(vision, "MAX_ALL_BYTES", 150)
    monkeypatch.setattr(vision, "MAX_IMAGES", 3)
    (places.work / "big.png").write_bytes(PNG + b"0" * 5000)
    payload, attached = parse_prompt_with_images("@big.png @mine.png", places.work)
    assert len(attached) == 1 and "big.png: larger" in payload[-1]
    for i in range(5):
        (places.work / f"{i}.png").write_bytes(PNG)
    payload, attached = parse_prompt_with_images(" ".join(f"@{i}.png" for i in range(5)), places.work)
    assert len(attached) == 3 and payload[-1].count("more than 3 pictures") == 2


def test_two_values_together_name_no_variable_of_windows():
    values = {"event": "e", "tool": "t", "root": "a%USER", "path": "NAME%"}
    with pytest.raises(ValueError):
        _fill('echo "{root}{path}"', values, windows=True)
    filled = _fill("echo {path}", {**values, "path": "100%.txt"}, windows=True)
    assert "100%.txt" in filled
    if os.name == "nt":
        assert "100%.txt" in subprocess.run(filled, shell=True, capture_output=True, text=True).stdout


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file modes")
@running
async def test_a_saved_chat_is_for_its_owner_only(places, tmp_path):
    h = Harness(looking([]), workspace=Workspace(places.work), toolbox=box())
    async with h:
        await h.turn("hi")
    record = SessionStore(base_dir=tmp_path / "chats").save(h, session_id="s1")
    assert stat.S_IMODE(os.stat(record.path).st_mode) == 0o600
