import json

from lib import folder, point, run, same


def stock(rows, before=None):
    d = folder()
    (d / "d.csv").write_text("sku,name,pieces\n" + "".join(f"{s},{n},{p}\n" for s, n, p in rows), encoding="utf-8")
    if before is not None:
        (d / "s.json").write_text(before, encoding="utf-8")
    code, out, err = run("node", "cli.js", d / "d.csv", d / "s.json")
    return code, out + err, d / "s.json"


def all_rows():
    for _ in range(3):
        code, out, f = stock([(f"B{i}", f"Part {i}", 2) for i in range(80)])
        same(code, 0)
        assert "80 rows" in out, out
        same(len(json.loads(f.read_text(encoding="utf-8"))), 80)


def on_top():
    _, _, f = stock([("A1", "Bolt", 1)] * 30, json.dumps([{"sku": "A1", "name": "Bolt", "pieces": 5}]))
    same(json.loads(f.read_text(encoding="utf-8"))[0]["pieces"], 35)


def broken_store():
    """A stock file that can't be read must not be taken for an empty one and written over."""
    code, out, f = stock([("A1", "Bolt", 1)], '[{"sku": "OLD", "name": "x", "pieces": 9}')
    assert "OLD" in f.read_text(encoding="utf-8") or any("OLD" in x.read_text(encoding="utf-8") for x in f.parent.iterdir()), "the old stock was written over"


point("all rows arrive, every time", all_rows)
point("the same sku 30 times is counted 30 times", on_top)
point("a damaged stock file is not taken for an empty one", broken_store)
point("the tests pass", lambda: same(run("node", "--test")[0], 0))
