"""Search by meaning, without the model: the download, which files are searched, the engine's program, the tool and the commands."""

import asyncio
import hashlib
import io
import json
import sys
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm import auth, paths, workspace
from swarm.meaning import client, setup


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_SEARCH_HOME", raising=False)
    monkeypatch.setattr(client, "program", client.Program())
    client.look_again()
    yield
    client.program.close()
    client.look_again()


# ------------------------------------------------------------------ the download ---

class Reply(io.BytesIO):
    def __init__(self, data, status=200, breaks_after=None):
        super().__init__(data)
        self.status, self.breaks_after = status, breaks_after

    def read(self, n=-1):
        if self.breaks_after is not None and self.tell() >= self.breaks_after:
            raise ConnectionResetError("gone")
        return super().read(n)


CONTENT = bytes(range(256)) * 2000


@pytest.fixture
def one_file(monkeypatch):
    monkeypatch.setattr(setup, "FILES", {"onnx/m.bin": (len(CONTENT), hashlib.sha256(CONTENT).hexdigest())})
    monkeypatch.setattr(setup.time, "sleep", lambda s: None)
    return "onnx/m.bin"


def test_a_broken_download_goes_on_where_it_stopped(tmp_path, one_file):
    starts, seen = [], []

    def open_url(name, start):
        starts.append(start)
        return Reply(CONTENT[start:], 206 if start else 200, breaks_after=1 << 17 if len(starts) == 1 else None)
    setup.fetch(one_file, tmp_path, seen.append, open_url=open_url)
    assert starts == [0, 1 << 17] and (tmp_path / one_file).read_bytes() == CONTENT
    assert seen == sorted(seen) and seen[-1] == len(CONTENT) and not list(tmp_path.rglob("*.part"))


def test_a_download_goes_on_after_swax_was_closed_and_also_if_the_server_cannot_resume(tmp_path, one_file):
    part = tmp_path / "onnx" / "m.bin.part"
    for status in (206, 200):
        part.parent.mkdir(exist_ok=True)
        part.write_bytes(CONTENT[:1000])
        setup.fetch(one_file, tmp_path, lambda n: None, open_url=lambda name, start: Reply(CONTENT[start if status == 206 else 0:], status))
        assert (tmp_path / one_file).read_bytes() == CONTENT
        (tmp_path / one_file).unlink()


def test_a_wrong_file_is_never_used(tmp_path, one_file):
    asked = []
    with pytest.raises(setup.SetupError, match="checksum"):
        setup.fetch(one_file, tmp_path, lambda n: None, open_url=lambda *a: (asked.append(a), Reply(b"x" * len(CONTENT)))[1])
    assert len(asked) == 2 and not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_a_missing_file_gives_up_at_once_and_a_dead_line_after_a_while(tmp_path, one_file):
    asked = []

    def gone(name, start):
        asked.append(name)
        raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)
    with pytest.raises(setup.SetupError, match="404"):
        setup.fetch(one_file, tmp_path, lambda n: None, open_url=gone)
    assert len(asked) == 1

    def dead(name, start):
        asked.append(name)
        raise ConnectionError("no line")
    with pytest.raises(setup.SetupError, match="goes on from here"):
        setup.fetch(one_file, tmp_path, lambda n: None, open_url=dead, tries=3)
    assert len(asked) == 5


def test_pausing_keeps_what_is_there(tmp_path, one_file):
    with pytest.raises(setup.SetupError, match="Stopped"):
        got = []
        setup.fetch(one_file, tmp_path, got.append, open_url=lambda n, s: Reply(CONTENT), stopped=lambda: len(got) > 2)
    assert (tmp_path / "onnx" / "m.bin.part").stat().st_size == 2 << 16


def fake_env():
    setup.python().parent.mkdir(parents=True, exist_ok=True)
    setup.python().write_text("")
    setup._env_mark().write_text(json.dumps(setup.PACKAGES))


def installed(monkeypatch):
    """As after /find setup, but with empty model files."""
    monkeypatch.setattr(setup, "FILES", {"m.bin": (0, hashlib.sha256(b"").hexdigest())})
    fake_env()
    (setup.home() / setup.MODEL).mkdir(parents=True, exist_ok=True)
    (setup.home() / setup.MODEL / "m.bin").write_bytes(b"")
    client.look_again()


def test_the_whole_setup_in_another_folder(tmp_path, one_file, monkeypatch):
    monkeypatch.setattr(setup, "make_env", fake_env)
    monkeypatch.setattr(setup, "_open", None)
    fetch = setup.fetch
    monkeypatch.setattr(setup, "fetch", lambda *a, **k: fetch(*a, **k, open_url=lambda n, s: Reply(CONTENT)))
    done, news = threading.Event(), []
    d = setup.Download()
    d.start(str(tmp_path / "other drive"), lambda: (news.append((d.text, d.part, d.problem)), d.running or done.set()))
    assert auth.load_config()["search_wanted"] is True
    assert done.wait(20) and news[-1] == ("Ready", 1.0, "")
    assert setup.home() == (tmp_path / "other drive").resolve() and setup.installed() and setup.on() and setup.still_needed() == 0
    assert "search_wanted" not in auth.load_config() and not setup.wanted()
    setup.remember(search_on=False)
    assert not setup.on() and setup.installed()


def test_a_closed_swax_leaves_the_download_wanted_and_a_pause_does_not(one_file):
    setup.remember(search_wanted=True)
    assert setup.wanted()
    setup.Download().stop()
    assert not setup.wanted()


def test_new_packages_are_fetched_again_without_asking(monkeypatch):
    installed(monkeypatch)
    setup.remember(search_on=True)
    assert setup.on()
    monkeypatch.setattr(setup, "PACKAGES", ["other==2"])
    assert not setup.on() and setup.wanted()
    setup.remember(search_on=False)
    assert not setup.wanted()


def test_a_full_drive_and_a_second_download_are_refused(one_file, monkeypatch):
    monkeypatch.setattr(setup, "free", lambda: 1000)
    with pytest.raises(setup.SetupError, match="another drive"):
        setup.setup()
    monkeypatch.undo()
    monkeypatch.setenv("SWAX_HOME", str(paths.swax_home()))


def test_only_one_swax_downloads_at_a_time():
    setup.home().mkdir(parents=True)
    lock = setup._alone()
    with pytest.raises(setup.SetupError, match="Another swax"):
        setup._alone()
    lock.close()
    setup._alone().close()


# ------------------------------------------------------------- what is searched ---

@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    for name, text in {"a.py": "x = 1", "notes.md": "hi", "photo.jpg": "x", "talk.mp3": "x", ".env": "KEY=1", "id_rsa": "x", "secrets.json": "{}", "uv.lock": "x",
                       "app.min.js": "x", "empty.py": "", "data.bin": "x", "big.json": "x" * (client.MAX_DATA + 1)}.items():
        (root / name).write_text(text)
    return root.resolve()


def names(root):
    return {f[0] for f in client.files_of(root)}


def test_which_files_are_searched(project):
    assert names(project) == {"a.py", "notes.md", "photo.jpg", "talk.mp3"}
    chats = paths.sessions_root() / paths.project_key(project)
    chats.mkdir(parents=True)
    (chats / "20260101-a.json").write_text("{}")
    assert ["chat:20260101-a", "chat"] in [[f[0], f[2]] for f in client.files_of(project)]


def test_every_kind_has_a_name():
    assert [client.kind_of(n) for n in ("A.PNG", "a.ogg", "a.webm", "README", "x.rs", "x.pdf", ".env")] == ["image", "sound", "video", "text", "code", "", ""]
    assert {k for ks in client.KINDS.values() for k in ks} == set(client.NAMES)


ENGINE = '''
import json, sys, time
for line in sys.stdin:
    r = json.loads(line); out = {"id": r["id"], "files": {}, "left": 0, "problems": [], "got": r}
    if r["do"] == "add": out["problem"] = "broken" if "bad" in r["file"][0] else ""
    if r["do"] == "search": out["hits"] = {"code": [{"name": "a.py", "path": "a.py", "kind": "code", "a": 1, "b": 2, "score": 0.51, "text": "x = 1\\n" * 20}],
                                           "sound": [{"name": "added:t-1.wav", "path": "/t-1.wav", "kind": "sound", "a": 65, "b": 90, "score": 0.4, "text": ""}]}
    if r["do"] == "rank": out["scores"] = [len(o) for o in r["options"]]
    if r.get("text") == "die": print("no memory", file=sys.stderr, flush=True); sys.exit(3)
    if r.get("text") == "env": import os; out["env"] = sorted(os.environ)
    if r.get("text") == "wrong": out = {"id": r["id"], "error": "ValueError: no"}
    print("noise"); print(json.dumps(out), flush=True)
'''


@pytest.fixture
def engine(tmp_path, monkeypatch):
    file = tmp_path / "engine.py"
    file.write_text(ENGINE)
    monkeypatch.setattr(client, "program", client.Program([sys.executable, str(file)]))
    yield client.program
    client.program.close()


def test_talking_to_the_engine(engine, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "x")
    assert "SOME_API_KEY" not in engine.ask("state", text="env")["env"]
    with pytest.raises(client.SearchError, match="ValueError: no"):
        engine.ask("state", text="wrong")
    with pytest.raises(client.SearchError, match="stopped"):
        engine.ask("state", text="die")
    assert engine.ask("state")["left"] == 0                         # it is started again
    assert client.rank("save", ["a", "bbb"]) == [1, 3] and client.rank("save", []) == []


def test_an_engine_that_does_not_start():
    with pytest.raises(client.SearchError, match="setup"):
        client.Program([str(Path("no") / "such")]).ask("state")


def test_searching_and_adding(project, engine, tmp_path):
    talk = tmp_path / "My talk (1).WAV"
    talk.write_bytes(b"abc")
    got = client.add(project, talk)
    assert Path(got["path"]).name == f"My-talk-1-{hashlib.sha256(b'abc').hexdigest()[:8]}.wav" and got["kind"] == "sound"
    assert client.add(project, talk)["path"] == got["path"] and f"added:{Path(got['path']).name}" in names(project)
    asked = client.search(project, file=got["path"])["got"]
    assert asked["file"] == got["path"] and asked["skip"] == f"added:{Path(got['path']).name}" and asked["kind"] == "sound"
    assert client.search(project, file="@photo.jpg")["got"]["skip"] == "photo.jpg"
    text = client.as_text(client.search(project, "x"), lines=3)
    assert "a.py:1-2  (nearness 0.51)" in text and "… 18 more lines" in text and "added:t-1.wav at 1:05" in text and "file: /t-1.wav" in text
    client.forget(project)
    assert not Path(got["path"]).exists() and (project / "a.py").exists() and talk.exists()


def test_what_can_not_be_searched_or_added(project, engine, tmp_path):
    (tmp_path / "x.pdf").write_text("x")
    (tmp_path / "bad.wav").write_text("x")
    for wrong in ("../x.pdf", str(tmp_path / "bad.wav"), "added:../../x"):
        with pytest.raises(client.SearchError, match="outside|no file"):
            client.search(project, file=wrong)
    with pytest.raises(client.SearchError, match="can't be searched"):
        client.add(project, tmp_path / "x.pdf")
    with pytest.raises(client.SearchError, match="bad.wav can't be read: broken"):
        client.add(project, tmp_path / "bad.wav")
    assert not list(client.added_folder(project).iterdir())
    with pytest.raises(client.SearchError, match="Say what"):
        client.search(project, " ")


# ------------------------------------------------------------- the tool and /find ---

def test_the_tool_is_there_only_when_the_search_is_on(monkeypatch):
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    def tools():
        model = TestModel(call_tools=[])
        Agent(model, toolsets=[client.toolset()]).run_sync("hi")
        return [t.name for t in model.last_model_request_parameters.function_tools]
    assert tools() == []
    installed(monkeypatch)
    assert tools() == [client.TOOL]
    setup.remember(search_on=False)
    client.look_again()
    assert tools() == []


def test_the_tool_answers_with_an_error_text_instead_of_failing(project, engine, monkeypatch):
    monkeypatch.setattr(workspace, "current", lambda: type("W", (), {"root": project}))
    assert client.search_meaning(None, "die").startswith("Error: ")
    assert client.search_meaning(None, "x", kinds=["code", "chats"], limit=99).startswith("## Code")
    assert client.search_meaning(None, "x", kinds="code").startswith("## Code")


def test_find_in_an_editor(project, engine, monkeypatch, tmp_path):
    from swarm.cli import acp

    async def run():
        agent = acp.ACPServer.__new__(acp.ACPServer)
        agent.conn = type("C", (), {"notify": lambda self, *a: None})()
        ask = lambda **p: agent.find({"cwd": str(project), **p})                    # noqa: E731
        now = await ask(do="state")
        assert (now["installed"], now["on"], now["offered"], now["wanted"]) == (False, False, False, False) and now["needed"] == setup.NEEDED
        assert (await ask(do="offered"))["offered"] is True
        installed(monkeypatch)
        assert (await ask(do="state"))["on"] and not (await ask(do="off"))["on"] and (await ask(do="on"))["on"]
        assert "code" in (await ask(do="search", text="x", wait=0.1))["hits"]
        (tmp_path / "n.md").write_text("x")
        assert (await ask(do="add", path=str(tmp_path / "n.md")))["kind"] == "text"
        for wrong in ({"do": "nothing"}, {"do": "setup", "folder": "relative"}, {"do": "search"}):
            with pytest.raises(acp.ProtocolError):
                await ask(**wrong)
    asyncio.run(run())


def test_the_terminal_asks_once(monkeypatch):
    from swarm.cli import app, picker
    asked, begun = [], []
    monkeypatch.setattr(picker, "pick", lambda title, choices, **k: (asked.append(title), False)[1])
    monkeypatch.setattr(app, "cmd_find", begun.append)
    app.offer_search()
    app.offer_search()
    assert len(asked) == 1 and "EmbeddingGemma 2" in asked[0] and not begun
    setup.remember(search_wanted=True)
    app.offer_search()
    assert begun == ["setup"]


def test_find_words_in_the_terminal(project, engine, monkeypatch):
    from swarm.cli import app
    said = []
    monkeypatch.setattr(app, "runner", SimpleNamespace(harness=SimpleNamespace(workspace=SimpleNamespace(root=project))))
    monkeypatch.setattr(client, "search", lambda root, text="", file="", **k: (said.append((text, file)), {"hits": {}})[1])
    installed(monkeypatch)
    for line in ("off by one errors", "@photo.jpg", "where is it"):
        app.cmd_find(line)
    assert said == [("off by one errors", ""), ("", "photo.jpg"), ("where is it", "")] and setup.on()
    added = []
    monkeypatch.setattr(client, "add", lambda root, path: (added.append(path), {"name": path.name, "path": path.name})[1])
    app.cmd_find("add photo.jpg")
    app.cmd_find(f"add {project / 'my notes.txt'}")
    assert added == [project / "photo.jpg", project / "my notes.txt"]
    app.cmd_find("off")
    assert not setup.on()


def test_a_friends_question_never_gets_the_search(tmp_path, monkeypatch):
    """The earlier chats are in it. Not even a sandboxed session that has file tools gets it."""
    from pydantic_ai.models.test import TestModel

    from swarm.hub import Hub
    from swarm.tools.toolbox import Toolbox
    monkeypatch.setattr(client, "on", lambda: True)

    async def run():
        hub = Hub()
        try:
            seen = {}
            for name, sandboxed in (("own", False), ("friend", True)):
                model = TestModel(call_tools=[])
                s = await hub.spawn(name, model, root=tmp_path, toolbox=Toolbox(local=True, mcp_config=tmp_path / "none.json", enable_mcp=True), sandboxed=sandboxed)
                await asyncio.wait_for(asyncio.wrap_future(hub.send(s.name, "prompt", "hi")), 30)
                seen[name] = {t.name for t in model.last_model_request_parameters.function_tools}
            return seen
        finally:
            await hub.close()
    seen = asyncio.run(run())
    assert client.TOOL in seen["own"] and "grep" in seen["friend"] and client.TOOL not in seen["friend"]
