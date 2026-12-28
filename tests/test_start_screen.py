"""The first screen of the terminal: the name, model, workspace, context budget and the last chats. Nothing else."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from rich.console import Console

from swarm.cli import gui


def _screen(monkeypatch: pytest.MonkeyPatch, width: int, **more) -> str:
    out = io.StringIO()
    monkeypatch.setattr(gui, "console", Console(width=width, file=out, force_terminal=False))
    gui.banner("openrouter:z-ai/glm-5.3:free", more.pop("cwd", "/work/clinic-app"), budget=200_000, **more)
    return out.getvalue()


def _chats(n: int) -> list[SimpleNamespace]:
    return [SimpleNamespace(session_id=f"s{i}", title=f"chat [/red] number {i}\nsecond line", updated_at=f"2026-12-{20 - i}T10:00:00Z")
            for i in range(n)]


@pytest.mark.parametrize("width", [50, 83, 84, 120, 200])
def test_it_is_short_and_has_no_frame(monkeypatch, width):
    text = _screen(monkeypatch, width, recent=_chats(9))
    lines = text.rstrip().splitlines()
    assert "███████╗" in lines[0]                                   # the name comes first
    assert len(lines) <= 16 and max(map(len, lines)) <= width
    assert not set("╭╰│┌└━") & set(text)
    for said in ("glm-5.3", "/work/clinic-app", "200k tokens", "Recent sessions"):
        assert said in text
    for gone in ("Topology", "NET OFFLINE", "/net host", "skills", "tools"):
        assert gone not in text


def test_the_last_chats_with_their_whole_date_newest_first(monkeypatch):
    text = _screen(monkeypatch, 60, recent=_chats(9))
    rows = [line for line in text.splitlines() if "number" in line]
    assert len(rows) == gui.RECENT_SESSIONS
    assert "2026-12-20 " in rows[0] and "chat [/red] number 0 second line" in rows[0]


def test_without_saved_chats_there_is_no_empty_heading(monkeypatch):
    assert "Recent" not in _screen(monkeypatch, 100)


def test_the_end_of_a_long_folder_stays_readable(monkeypatch):
    text = _screen(monkeypatch, 60, cwd="C:/" + "deep/" * 30 + "clinic-app")
    assert "…" in text and "clinic-app" in text
