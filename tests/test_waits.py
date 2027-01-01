"""swax does not let a person wait for work that can be done before or behind: code checkers, the model list, the first turn."""

import asyncio
import json
import threading
import time

import pytest

from swarm import catalog, workspace
from swarm.context.edits import Edits
from swarm.tools import lsp
from swarm.workspace import Workspace


@pytest.fixture
def slow(tmp_path, monkeypatch):
    """A code checker that needs as long to start as `gate` says, and then finds one fault."""
    gate, started = threading.Event(), []
    server = next(s for s in lsp.SERVERS.values() if not s.runs_project)
    monkeypatch.setenv("SWAX_LSP", "1")

    class Client:
        using = threading.RLock()

        def problems(self, file, text, limit):
            return [lsp.Problem(1, "late fault", True, "slow")]

    def client(server, root, limit):
        started.append(server.name)
        gate.wait(20)
        return Client()
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(lsp, "_client", client)
    monkeypatch.setattr(lsp, "servers_for", lambda suffix: [server] if suffix == ".py" else [])
    monkeypatch.setattr(lsp, "SOON", 0.3)
    monkeypatch.setattr(lsp, "lay_out", lambda *a, **k: ("", ""))
    yield gate, started
    gate.set()


def change(edits, root, name="a.py", text="x = 1\n"):
    args = {"file_path": name, "content": text}
    with workspace.use(Workspace(root)):
        edits.keep("write_file", args, root)
        (root / name).write_text(text)
        return asyncio.run(edits.look("write_file", args, "ok", root))


def test_an_edit_does_not_wait_for_a_checker_that_is_still_starting(slow, tmp_path):
    t = time.monotonic()
    assert "late fault" not in change(Edits(), tmp_path)
    assert time.monotonic() - t < 3


def test_what_it_finds_later_is_told_with_the_next_edit(slow, tmp_path):
    gate, _ = slow
    edits = Edits()
    change(edits, tmp_path)
    gate.set()
    edits.late[0][2].result(5)
    said = change(edits, tmp_path, "b.py")
    assert "a.py" in said and "late fault" in said and not [x for x in edits.late if x[0].name == "a.py"]


def test_a_late_finding_of_a_file_that_was_changed_since_is_dropped(slow, tmp_path):
    gate, _ = slow
    edits = Edits()
    change(edits, tmp_path)
    gate.set()
    edits.late[0][2].result(5)
    time.sleep(0.02)
    (tmp_path / "a.py").write_text("x = 22\n")
    assert "a.py" not in change(edits, tmp_path, "b.py")


def test_a_late_fault_still_holds_back_a_run(slow, tmp_path, monkeypatch):
    gate, _ = slow
    edits = Edits()
    monkeypatch.setattr(lsp.Problem, "stops", lambda self, suffix: True)
    change(edits, tmp_path)
    gate.set()
    edits.late[0][2].result(5)
    assert "late fault" in edits.hold("run_tests", {})


def test_reading_a_file_starts_its_checker_once(slow, tmp_path):
    gate, started = slow
    gate.set()
    edits = Edits()
    (tmp_path / "a.py").write_text("x = 1\n")
    for _ in range(3):
        edits.warm("read_file", {"file_path": "a.py"}, tmp_path)
    edits.warm("read_file", {"file_path": "picture.png"}, tmp_path)
    edits.warm("bash", {"command": "echo"}, tmp_path)
    for _ in range(100):
        if started:
            break
        time.sleep(0.02)
    time.sleep(0.05)
    assert len(started) == 1


def test_a_quick_checker_is_heard_while_a_slow_one_starts(slow, tmp_path, monkeypatch):
    quick, other = [s for s in lsp.SERVERS.values() if not s.runs_project][:2]
    waits = lsp._client

    class Quick:
        using = threading.RLock()

        def problems(self, file, text, limit):
            return [lsp.Problem(1, "quick fault", True, "quick")]
    monkeypatch.setattr(lsp, "servers_for", lambda suffix: [quick, other])
    monkeypatch.setattr(lsp, "_client", lambda s, root, limit: Quick() if s is quick else waits(s, root, limit))
    edits = Edits()
    assert "quick fault" in change(edits, tmp_path) and len(edits.late) == 1


def test_only_the_language_of_the_file_is_looked_for(monkeypatch):
    asked = []
    monkeypatch.setattr(lsp, "find", lambda name: asked.append(name))
    got = lsp.to_get(".rs")
    few = len(asked)
    everything = {row.get for row in lsp.state() if ".rs" in row.suffixes and row.get.startswith("/lsp install") and not row.programs}
    assert got == next(iter(everything), "") and few * 3 < len(asked) - few


# ------------------------------------------------------------------ the model list

def old_list(tmp_path, monkeypatch, hours):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    monkeypatch.setattr(catalog, "_openrouter_mem", None)
    place = tmp_path / "cache" / "openrouter_models.json"
    place.parent.mkdir(parents=True)
    place.write_text(json.dumps({"fetched_at": time.time() - hours * 3600, "data": {"data": [{"id": "a/old", "name": "Old", "pricing": {}}]}}))


def test_an_old_model_list_is_shown_at_once_and_renewed_behind(tmp_path, monkeypatch):
    old_list(tmp_path, monkeypatch, 30)
    gate, asked = threading.Event(), []

    def get(url, timeout, **k):
        asked.append(url)
        gate.wait(10)
        return {"data": [{"id": "a/new", "name": "New", "pricing": {}}]}
    monkeypatch.setattr(catalog, "_get_json", get)
    t = time.monotonic()
    for _ in range(3):
        found, _ = catalog.openrouter_models(wait=False)
    assert [e.label for e in found] == ["Old"] and time.monotonic() - t < 2
    gate.set()
    for _ in range(200):
        if [e.label for e in catalog.openrouter_models(wait=False)[0]] == ["New"]:
            break
        time.sleep(0.02)
    assert [e.label for e in catalog.openrouter_models(wait=False)[0]] == ["New"] and len(asked) == 1


def test_who_asks_to_refresh_still_waits_for_the_new_one(tmp_path, monkeypatch):
    old_list(tmp_path, monkeypatch, 30)
    monkeypatch.setattr(catalog, "_get_json", lambda *a, **k: {"data": [{"id": "a/new", "name": "New", "pricing": {}}]})
    assert [e.label for e in catalog.openrouter_models(refresh=True, wait=False)[0]] == ["New"]


@pytest.mark.parametrize("suffix", [".svelte", ".dart", ".rs", ".go"])
def test_a_server_that_runs_code_of_the_project_waits_until_that_is_allowed(monkeypatch, tmp_path, suffix):
    """svelteserver loads svelte.config.js of the project as soon as it opens a file."""
    monkeypatch.setattr(lsp, "find", lambda program: program)
    assert lsp.Local(tmp_path, lambda: False)._servers(suffix) == []
    assert len(lsp.Local(tmp_path, lambda: True)._servers(suffix)) == 1
