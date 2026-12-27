"""Trying an app must not leave test entries in the user's own database without a word."""

import asyncio
import json
import sqlite3
from contextlib import closing

from pydantic_ai.models.function import DeltaToolCall, FunctionModel

import pytest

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


OLD = "SCHEMA = 'CREATE TABLE IF NOT EXISTS b (id INTEGER PRIMARY KEY, room TEXT, hour INT);'\n"
RULE = OLD.replace("hour INT)", "hour INT, UNIQUE(room, hour))")


def test_a_new_rule_for_old_rows_is_checked_and_has_to_be_tried_on_a_copy(tmp_path):
    """The rule was put into the code, the tests with an empty database passed, and the program did not start any more on the shop's own data."""
    sql(tmp_path / "shop.db", "create table b (id integer primary key, room text, hour int)", "insert into b (room, hour) values ('Lab', 9), ('Lab', 9), ('Hall', 9), (null, 1), (null, 1)")
    own, was = own_data.OwnData(), (tmp_path / "shop.db").read_bytes()
    told = own.old_rows(tmp_path, tmp_path / ".agent", OLD, RULE)
    assert "b has 1 value of (room, hour) that stands there more than once" in told and "UNIQUE(room, hour)" in told and "don't delete" in told
    copy = tmp_path / ".agent" / "before-0-shop.db"
    assert ".agent/before-0-shop.db" in told and copy.is_file() and (tmp_path / "shop.db").read_bytes() == was
    assert own.old_rows(tmp_path, tmp_path / ".agent", OLD, RULE) == "", "asked once for one state of the code"
    index = RULE + "con.execute('CREATE UNIQUE INDEX IF NOT EXISTS i ON b(room, hour)')\n"
    assert "CREATE UNIQUE INDEX" in own.old_rows(tmp_path, tmp_path / ".agent", OLD, index), "a repair of it is tried again"
    part = OLD + "con.execute('CREATE UNIQUE INDEX IF NOT EXISTS i ON b(room, hour) WHERE id > 5')\n"
    last = own.old_rows(tmp_path, tmp_path / ".agent", OLD, part)
    assert last and "more than once" not in last, "this one can be made"
    assert own.old_rows(tmp_path, tmp_path / ".agent", OLD, OLD + "ALTER TABLE b ADD COLUMN n INT") == "", "three times at most"


@pytest.mark.parametrize("old, now, asks", [
    (OLD, RULE, True), (OLD, OLD + "x = 1\n", False), ("", OLD, False), ("class B(Base): room = Column(String)\nBase.metadata.create_all(e)", "class B(Base): room = Column(String, unique=True)\nBase.metadata.create_all(e)", True),
    ("model B {\n room String\n @@index([room])\n @@unique([id])\n}", "model B {\n room String\n @@unique([room])\n}", True), ("def unique(xs): return set(xs)", "def unique(xs): return sorted(set(xs))", False),
    ("CREATE TABLE b (\n  id INT\n);", "CREATE TABLE b (\n  id INT,\n  phone TEXT\n);", True), ("CREATE TABLE b (\n  id INT\n);", "CREATE TABLE b (\n    id INT\n);", False),
])
def test_old_data_is_only_spoken_of_when_tables_change(tmp_path, old, now, asks):
    told = own_data.OwnData().old_rows(tmp_path, tmp_path / ".agent", old, now)
    assert bool(told) == asks and (not asks or "code from before your change" in told)


def test_rules_are_read_from_sql():
    assert own_data.rules("CREATE TABLE a (id INT, x TEXT CHECK(x > 1), UNIQUE (id, \"X\"));\ncreate unique index i on c (d)") == {("a", ("id", "x")), ("c", ("d",))}
    assert own_data.rules("create unique index i on c (d) where e = 1; CREATE TABLE a (id INT)") == set()


def test_the_answer_waits_until_the_new_rule_was_tried_on_old_data(tmp_path, monkeypatch):
    """Through the whole harness: the model says "done" right after its edit, and is sent back with what the old rows say."""
    monkeypatch.setenv("SWAX_REVIEW", "off")
    root, seen = tmp_path / "proj", []
    root.mkdir()
    (root / "db.py").write_text(OLD, encoding="utf-8")
    sql(root / "shop.db", "create table b (id integer primary key, room text, hour int)", "insert into b (room, hour) values ('Lab', 9), ('Lab', 9)")
    was = (root / "shop.db").read_bytes()

    async def model(messages, info):
        seen.append(str(messages[-1]))
        if len(seen) == 1:
            yield {0: DeltaToolCall(name="read_file", json_args=json.dumps({"file_path": "db.py"}), tool_call_id="r")}
        elif len(seen) == 2:
            yield {0: DeltaToolCall(name="str_replace", json_args=json.dumps({"path": "db.py", "old": "hour INT)", "new": "hour INT, UNIQUE(room, hour))"}), tool_call_id="e")}
        else:
            yield "Done." if len(seen) == 3 else "Tried on a copy: the start fails, so the rule holds for new entries only."

    async def go():
        h = Harness(FunctionModel(stream_function=model), workspace=Workspace(root=root), toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                    permissions=PermissionPolicy(mode="yolo", root=root))
        async with h:
            return await h.turn("a room must never be booked twice")
    answer = asyncio.run(go())
    assert (root / "db.py").read_text(encoding="utf-8").strip() == RULE.strip()
    assert sum("more than once" in x and "before-0-shop.db" in x for x in seen) == 1, seen
    assert "Tried on a copy" in str(answer) and (root / "shop.db").read_bytes() == was


def test_a_rule_that_is_only_in_the_database_file_is_named(tmp_path):
    """The model put a trigger into shop.db with a script of its own. The shop was safe, each new database was not, and the grader said "pass"."""
    root, keep = tmp_path / "proj", tmp_path / "keep"
    (root / "migrations").mkdir(parents=True)
    sql(root / "shop.db", "create table b (id integer primary key, room text, hour int)")
    (root / "db.py").write_text(OLD)
    own = own_data.OwnData()
    own.keep(root, keep)
    assert own.only_here(root, []) == ""
    trigger = "create trigger no_twice before insert on b begin select raise(abort, 'taken'); end"
    sql(root / "shop.db", trigger)
    script, step = root / "add_rule.py", root / "migrations" / "002.sql"
    script.write_text(f"con.execute({trigger!r})")
    told = own.only_here(root, [script])
    assert "shop.db has the trigger no_twice" in told and "Only add_rule.py makes it" in told and "new empty database" in told and "Take out your own helper files" in told
    assert own.only_here(root, [script]) == "", "said once"

    def again(*made):
        own._alone.clear()
        return own.only_here(root, list(made))
    (root / "start.sh").write_text("python add_rule.py && python app.py")
    assert again(script) == "", "the program runs it"
    (root / "start.sh").unlink()
    script.unlink()
    assert "No file of the project makes it" in again()
    step.write_text(trigger)
    assert again(step) == "", "a migration"
    step.unlink()
    (root / "db.py").write_text(OLD + trigger)
    assert again() == ""
    sql(root / "shop.db", "create table shop_booking (id int)")
    assert again() == "", "Django makes up this name: no file has it"
