"""Trying an app must not leave test entries in the user's own database without a word."""

import asyncio
import sqlite3
from contextlib import closing

from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.context import own_data
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def sql(path, *lines):
    with closing(sqlite3.connect(path)) as con:
        for line in lines:
            con.execute(line)
        con.commit()


def make(path):
    sql(path, "create table waiting (id integer primary key, name text)", "insert into waiting (name) values ('Person One')", "create table audit (what text)")


def test_a_change_is_named_and_a_copy_from_before_is_there(tmp_path):
    root, keep = tmp_path / "proj", tmp_path / "proj" / ".agent" / "scratch"
    (root / "node_modules").mkdir(parents=True)
    make(root / "clinic.db")
    make(root / "node_modules" / "other.db")
    (root / "notes.db").write_text("not a database")
    own = own_data.OwnData()
    own.keep(root, keep)
    assert [p.name for p in keep.iterdir()] == ["before-0-clinic.db"]
    assert own.changed(root) == "" and own.question(root) == ""

    sql(root / "clinic.db", "insert into waiting (name) values ('Test')")
    told = own.changed(root)
    assert "clinic.db has changed" in told and "waiting: 1 new or changed" in told and ".agent/scratch/before-0-clinic.db" in told and "audit" not in told
    assert own.changed(root) == ""                                      # not again and again
    with closing(sqlite3.connect(keep / "before-0-clinic.db")) as con:
        assert con.execute("select count(*) from waiting").fetchone() == (1,)
    assert "waiting: 1 new or changed" in own.question(root) and own.question(root) == ""

    own.new_turn()                                                      # stopped before the end: the old copy still counts
    own.keep(root, keep)
    assert "waiting: 1 new or changed" in own.question(root)
    own.finished = True
    own.new_turn()
    own.keep(root, keep)                                                # the user's own entries of before are not an alarm
    sql(root / "clinic.db", "insert into waiting (name) values ('Again')")
    assert own.changed(root)
    sql(root / "clinic.db", "delete from waiting where name = 'Again'")
    assert own.changed(root) == "" and own.question(root) == ""         # taken out again
    sql(root / "clinic.db", "drop table audit")
    assert "audit: the table is gone" in own.changed(root)
    (root / "clinic.db").unlink()
    assert "the file is gone" in own.changed(root)
    make(root / "made_by_a_test.db")
    assert own.changed(root) == ""


def test_an_app_with_an_open_database_in_wal_mode_is_seen(tmp_path):
    make(tmp_path / "a.db")
    with closing(sqlite3.connect(tmp_path / "a.db")) as app:            # the server is still running
        app.execute("pragma journal_mode = wal")
        own = own_data.OwnData()
        own.keep(tmp_path, tmp_path / "keep")
        app.execute("insert into waiting (name) values ('Test')")
        app.commit()
        assert "waiting: 1 new or changed" in own.changed(tmp_path)


def test_the_model_hears_it_at_once_and_before_the_end(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    make(root / "app.db")
    (root / "try_it.py").write_text("import sqlite3\nc = sqlite3.connect('app.db')\nc.execute(\"insert into waiting (name) values ('Test')\")\nc.commit()\n")
    (root / "undo.py").write_text("import sqlite3\nc = sqlite3.connect('app.db')\nc.execute(\"delete from waiting where name = 'Test'\")\nc.commit()\n")
    call = lambda command, id: {0: DeltaToolCall(name="bash", json_args='{"command": "%s"}' % command, tool_call_id=id)}      # noqa: E731
    answers, seen, events = [[call("python try_it.py", "1")], ["It works."], [call("python undo.py", "2")], ["It works. I took my test entry out again."]], [], []

    async def stream(messages, info):
        seen.append(str(messages[-1]))
        for piece in answers[len(seen) - 1]:
            yield piece

    async def main():
        async with Harness(FunctionModel(stream_function=stream), workspace=Workspace(root=root), toolbox=Toolbox(mcp_config=None, enable_mcp=False), prompt="x",
                           permissions=PermissionPolicy(mode="yolo", root=root), listener=lambda k, d: events.append((k, d))) as h:
            return await h.turn("try the app")
    assert "took my test entry out" in str(asyncio.run(main())) and len(seen) == 4
    assert "app.db has changed" in seen[1] and "waiting: 1 new or changed" in seen[1]
    assert "what happened to their data" in seen[2]
    assert [d["text"] for k, d in events if k == "went_on"] == ["Not finished yet: a database of this project has changed. swax now looks whether that was meant to be."]


def test_rows_of_the_person_that_are_gone_are_never_just_named(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    sql(root / "shop.db", "create table bookings (id integer primary key, room text, hour int)", "insert into bookings (room, hour) values ('Lab', 10), ('Lab', 10), ('Studio', 9)")
    own = own_data.OwnData()
    own.keep(root, tmp_path / "keep")
    sql(root / "shop.db", "create unique index once on bookings (id, room)")
    assert own.changed(root) == ""
    sql(root / "shop.db", "delete from bookings where id not in (select min(id) from bookings group by room, hour)")
    told = own.changed(root)
    assert "1 rows fewer than before" in told and "put the rows back from the copy" in told and "take the deleting out of the code" in told
    assert "they decide" in own.question(root)
    sql(root / "shop.db", "insert into bookings values (2, 'Lab', 10)")
    assert own.changed(root) == "" == own.question(root)
    sql(root / "shop.db", "insert into bookings (room, hour) values ('Lab', 11)")
    assert "put the rows back" not in own.changed(root)
