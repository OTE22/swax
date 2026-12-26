"""The page that shows what data masking does: real data, what the model got, what it answered, and what the user sees."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import sqlite3
import time

import pytest
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel

from swarm.context import documents
from swarm.harness import Harness
from swarm.security import mask_view, masking
from swarm.workspace import Workspace

PEOPLE = [("Ada Lovelace", "ada.lovelace@example.com", "+44 20 7946 0958", "London"), ("Omar Khayyam", "omar@example.org", "+98 21 5555 0199", "Nishapur"),
          ("ليلى حداد", "leila@example.net", "+961 1 555 0142", "Beirut")]
REAL = [v for row in PEOPLE for v in row[:3]]


@pytest.fixture(autouse=True)
def on():
    masking.configure(True)
    yield
    masking.configure(False)


@pytest.fixture
def table(tmp_path):
    out = io.StringIO()
    csv.writer(out).writerows([("name", "email", "phone", "city"), *PEOPLE])
    (tmp_path / "people.csv").write_text(out.getvalue(), encoding="utf-8")
    return tmp_path / "people.csv"


@pytest.fixture
def database(tmp_path):
    db = sqlite3.connect(tmp_path / "shop.db")
    db.execute('CREATE TABLE "my people" (name TEXT, email TEXT, phone TEXT, city TEXT, photo BLOB)')
    db.executemany('INSERT INTO "my people" VALUES (?,?,?,?,?)', [(*p, b"\x00\x01") for p in PEOPLE])
    db.execute("CREATE TABLE orders (id INTEGER, note TEXT)")
    db.execute("INSERT INTO orders VALUES (1, 'two\nlines')")
    db.commit(); db.close()
    return tmp_path / "shop.db"


def real(pieces):
    return "".join(p if isinstance(p, str) else p[0] for p in pieces)


def sent(pieces):
    return "".join(p if isinstance(p, str) else p[1] for p in pieces)


def test_a_csv_is_shown_as_it_is_and_as_the_model_gets_it(table):
    mask = masking.Mask()
    seen = mask_view.preview(mask, table)
    (t,) = seen["tables"]
    assert [real(c) for c in t["head"]] == ["name", "email", "phone", "city"] and t["total"] == 3
    assert [tuple(real(c) for c in row) for row in t["rows"]] == PEOPLE
    model = json.dumps([[sent(c) for c in row] for row in t["rows"]], ensure_ascii=False)
    assert not any(v in model for v in REAL) and "London" in model
    assert seen["hidden"] == 9 and seen["kinds"] == {"name": 3, "email": 3, "phone": 3}
    assert mask.count == 0 and mask.records() == []                                 # looked at, not sent


def test_the_placeholders_shown_are_the_ones_the_model_gets(table):
    mask = masking.Mask()
    cell = mask_view.preview(mask, table)["tables"][0]["rows"][0][1][0]
    assert mask.text("write to ada.lovelace@example.com") == f"write to {cell[1]}"


def test_a_database_is_only_read(database):
    before = database.read_bytes()
    seen = mask_view.preview(masking.Mask(), database)
    people, orders = seen["tables"]
    assert (people["name"], people["total"], orders["name"]) == ("my people", 3, "orders")
    assert [real(c) for c in people["rows"][0]] == [*PEOPLE[0], "(2 bytes)"] and [real(c) for c in orders["rows"][0]] == ["1", "two lines"]
    assert not any(v in sent(c) for r in people["rows"] for c in r for v in REAL)
    text = documents.text(database)
    assert "Table my people: 3 rows\nname,email,phone,city,photo\nAda Lovelace," in text
    masked = masking.Mask().try_text(text)
    assert not any(v in masked for v in REAL)
    assert "the first 0 of them here" in documents.text(database, most=10)
    assert database.read_bytes() == before and sorted(p.name for p in database.parent.iterdir()) == ["shop.db"]


def test_other_files(tmp_path):
    mask = masking.Mask()
    (tmp_path / "a.txt").write_text("Mail ada@example.com, please", encoding="utf-8")
    seen = mask_view.preview(mask, tmp_path / "a.txt")
    assert real(seen["text"]) == "Mail ada@example.com, please" and seen["hidden"] == 1 and "ada@" not in sent(seen["text"])
    (tmp_path / "semi.csv").write_text('name;email\n"Haddad; Leila";leila@example.net\n', encoding="utf-8-sig")
    row = mask_view.preview(mask, tmp_path / "semi.csv")["tables"][0]["rows"][0]
    assert [real(c) for c in row] == ["Haddad; Leila", "leila@example.net"]
    (tmp_path / "empty.csv").write_text("", encoding="utf-8")
    assert mask_view.preview(mask, tmp_path / "empty.csv")["hidden"] == 0
    (tmp_path / "x.xlsx").write_bytes(b"PK\x03\x04\x00\x00")
    with pytest.raises(ValueError, match="damaged"):
        mask_view.preview(mask, tmp_path / "x.xlsx")
    (tmp_path / "bad.db").write_bytes(documents.SQLITE + b"nonsense" * 200)
    with pytest.raises(ValueError, match="can't be read"):
        mask_view.preview(mask, tmp_path / "bad.db")


def test_a_name_from_the_file_is_hidden_where_no_title_stands_above_it(tmp_path):
    (tmp_path / "people.csv").write_text("name,email\nZyfta Qorvel,z@example.com", encoding="utf-8")
    mask = masking.Mask()
    rows = "[(1, 'Zyfta Qorvel', 'two books'), (2, 'Zyfta Qorvels', 'x')]"
    assert mask.try_text(rows) == rows                                              # nobody can know that this is a person
    mask_view.preview(mask, tmp_path / "people.csv")
    masked = mask.try_text(rows)
    assert "'Zyfta Qorvel'" not in masked and "'Zyfta Qorvels'" in masked and mask.restore(masked) == rows


def test_thousands_of_names_stay_fast():
    mask = masking.Mask()
    mask.learn("name,email\n" + "\n".join(f"Name{i} Family{i},n{i}@example.com" for i in range(20_000)))
    began = time.perf_counter()
    masked = mask.try_text("\n".join(f"call Name{i} Family{i} about order {i}" for i in range(0, 20_000, 20)))
    assert "Family" not in masked and time.perf_counter() - began < 5


def test_the_whole_way_there_and_back(table, tmp_path):
    asked = []

    async def model(messages, info):
        text = "".join(str(getattr(p, "content", "")) for m in messages for p in m.parts)
        asked.append(text)
        tool = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if not tool:
            yield {0: DeltaToolCall(name="read_file", json_args='{"file_path": "people.csv"}', tool_call_id="c1")}
        else:
            found = re.findall(r"\[\[email-\w+-\d+\]\]", str(tool[-1].content))
            assert found, str(tool[-1].content)
            token = found[0]
            yield "Write to "
            yield token[:6]                                                         # cut in two on the way
            yield token[6:] + " first."
    events = []

    async def go():
        h = Harness(FunctionModel(stream_function=model), workspace=Workspace(tmp_path), stand_ins=False, listener=lambda k, d: events.append((k, d)))
        answer = await h.turn("Whom should I write to? I am boss@example.com")
        return h, answer
    h, answer = asyncio.run(go())
    assert not [d for k, d in events if k == "error"]
    assert answer == "Write to ada.lovelace@example.com first."
    seen = mask_view.view(h.mask)
    assert [(s["way"], s["what"]) for s in seen["steps"]] == [("out", ""), ("call", "read_file"), ("out", "read_file"), ("in", "")]
    you, _, file, said = (s["text"] for s in seen["steps"])
    assert real(you) == "Whom should I write to? I am boss@example.com" and "boss@" not in sent(you)
    assert "Ada Lovelace" in real(file) and not any(v in sent(file) for v in REAL)
    assert real(said) == answer and "ada.lovelace" not in sent(said) and sent(said) in "".join(["Write to ", next(p[1] for p in said if isinstance(p, list)), " first."])
    values = {v["real"]: v["token"] for v in seen["values"]}
    assert {"boss@example.com", *REAL} <= set(values) and len(values) == h.mask.count
    news = [d for k, d in events if k == "masked"]
    assert news[0]["new"].get("email", 0) >= 1 and news[-1]["count"] == h.mask.count and sum(sum(n["new"].values()) for n in news) == h.mask.count
    assert not any(v in a for a in asked for v in REAL)
    json.dumps(seen)

    asyncio.run(h.turn("And then?"))                                                # the chat is sent again; only what is new is noted
    assert [s["way"] for s in mask_view.view(h.mask)["steps"]] == ["out", "call", "out", "in", "out", "in"]


def test_files_in_a_message_are_shown_as_tables(table, database):
    mask = masking.Mask()
    message = (f'<file uri="C:/x/people.csv">\n{table.read_text(encoding="utf-8")}\n</file>\n<file uri="shop.db">\n{documents.text(database)}\n</file>\n'
               "Who is Ada Lovelace?")
    mask._begin()
    for text in (message, "<system verified>time: 12:00</system>"):
        mask.journal._message(mask.try_text(text))
    people, shop, you = mask_view.view(mask)["steps"]
    assert (people["way"], people["what"], shop["what"], you["way"], you["what"]) == ("file", "people.csv", "shop.db", "out", "")
    assert [tuple(real(c) for c in r) for r in people["tables"][0]["rows"]] == PEOPLE
    assert [t["name"] for t in shop["tables"]] == ["my people", "orders"] and [len(t["rows"]) for t in shop["tables"]] == [3, 1]
    assert real(you["text"]) == "Who is Ada Lovelace?" and "Ada" not in sent(you["text"])


def test_the_count_is_of_the_whole_file(tmp_path):
    (tmp_path / "many.csv").write_text("name,email\n" + "\n".join(f"Ada{i} Lovelace{i},a{i}@example.com" for i in range(300)), encoding="utf-8")
    seen = mask_view.preview(masking.Mask(), tmp_path / "many.csv")
    assert len(seen["tables"][0]["rows"]) == mask_view.ROWS and seen["kinds"] == {"name": 300, "email": 300} and seen["whole"]


def test_the_editor_asks_for_it(table, database, tmp_path, monkeypatch):
    from swarm.cli.acp import ACPServer

    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    out = io.StringIO()

    async def go():
        async def nothing(messages, info):
            yield "ok"
        server = ACPServer(io.StringIO(), out, model=FunctionModel(stream_function=nothing))
        hello = await server.initialize({})
        assert hello["agentCapabilities"]["_meta"]["swax"]["maskView"] == 1
        made = await server.session_new({"cwd": str(tmp_path), "mcpServers": []})
        ask = lambda **more: server.mask_view({"sessionId": made["sessionId"], **more})
        assert (await ask())["steps"] == [] and (await ask(path="people.csv"))["hidden"] == 9 and (await ask(path=str(database)))["hidden"] == 9
        assert "Table orders" in (await ask(path="shop.db", read=True))["text"]
        masking.configure(False)
        assert (await ask(path="people.csv"))["hidden"] == 9 and (await ask())["on"] is False       # off: how it would look
        with pytest.raises(Exception, match="nothing.csv|No such file"):
            await ask(path="nothing.csv")
        await server.hub.close()
    asyncio.run(go())


def test_a_path_keeps_its_backslash_on_the_page():
    mask = masking.Mask()
    masked = mask.try_text("my name is nadia, C:\\Users\\nadia\\a.txt")
    shown = mask_view.pieces(mask, masked)
    assert real(shown) == "my name is nadia, C:\\Users\\nadia\\a.txt" and sent(shown) == masked


def test_a_csv_in_the_old_arabic_letters(tmp_path):
    (tmp_path / "a.csv").write_bytes("name,phone\r\nسامر خوري,03456789\r\n".encode("cp1256"))
    (tmp_path / "b.csv").write_bytes("Prénom,Tél\r\nRené,03456789\r\n".encode("cp1252"))
    assert "سامر خوري" in mask_view._text(tmp_path / "a.csv") and "René" in mask_view._text(tmp_path / "b.csv")


@pytest.mark.parametrize("between", ["", None])
def test_an_answer_in_pieces_with_empty_thinking_between_them(tmp_path, between):
    """Free models at OpenRouter send an empty piece of thinking with every piece of text. "[[", "name-k7q2", "-1]]" must still be put together."""
    masking.configure(True)
    seen: list[str] = []

    async def model(messages, info):
        token = re.search(r"\[\[(name-\w+)-(\d+)\]\]", str(messages))
        yield {0: DeltaThinkingPart(content="A greeting.")}
        for piece in ("Hello ", "[[", token[1], f"-{token[2]}]]!", " Nice", " to meet", " you."):
            yield piece
            yield {0: DeltaThinkingPart(content=between, signature=None if between == "" else "s")}

    async def run():
        h = Harness(FunctionModel(stream_function=model), workspace=Workspace(tmp_path), stand_ins=False,
                    listener=lambda kind, data: seen.append(data.get("delta", "")) if kind == "text_delta" else None)
        return await h.turn("hi i am karim haddad")
    answer = asyncio.run(run())
    assert "".join(seen) == "Hello karim haddad! Nice to meet you." == answer


def test_the_prompt_says_that_a_greeting_needs_no_tools():
    from swarm.harness import base_prompt
    rules = base_prompt("x")
    assert rules.index("Use no tools") < rules.index("## Tools & Best Practices") and "Explore first" not in rules
