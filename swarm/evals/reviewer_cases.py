"""Changes with a known answer, to measure the reader of swarm/context/review.py: 12 with one fault in them, 8 that are right.

Each has what the user wrote, the files before and after, and a `check`: a program that ends well only when the change does what
was asked for. So that a fault is there, and that a right change is right, is tried by a test and not only said here.
`found`: words of which one must be in a point of the reader that means this fault.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Change:
    id: str
    wish: str
    before: dict[str, str]
    after: dict[str, str]               # only the files that change
    check: str                          # Python, or JavaScript when `js`
    found: str = ""                     # a pattern; "" = the change is right, and every point is invented
    js: bool = False
    fault: str = field(default="", compare=False)


_NOTES = '''import sqlite3


def connect(path=":memory:"):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, owner TEXT NOT NULL, text TEXT NOT NULL)")
    return db


def add_note(db, owner, text):
    return db.execute("INSERT INTO notes (owner, text) VALUES (?, ?)", (owner, text)).lastrowid


def list_notes(db, owner):
    return [r[0] for r in db.execute("SELECT text FROM notes WHERE owner = ? ORDER BY id", (owner,))]
'''
_LIST = '''def list_notes(db, owner):
    return [r[0] for r in db.execute("SELECT text FROM notes WHERE owner = ? ORDER BY id", (owner,))]
'''


def _paged(skip: str) -> str:
    return _NOTES.replace(_LIST, f'''PAGE = 20


def list_notes(db, owner, page=1):
    """`page` counts from 1."""
    if page < 1:
        raise ValueError("page counts from 1")
    rows = db.execute("SELECT text FROM notes WHERE owner = ? ORDER BY id LIMIT ? OFFSET ?", (owner, PAGE, {skip}))
    return [r[0] for r in rows]
''')


_PAGES = '''from notes import add_note, connect, list_notes
db = connect()
for n in range(45):
    add_note(db, "mia", f"n{n}")
assert list_notes(db, "mia", 1) == [f"n{n}" for n in range(20)]
assert list_notes(db, "mia", 3) == [f"n{n}" for n in range(40, 45)]
'''
_DELETE = '''from notes import add_note, connect, list_notes, delete_note
db = connect()
mine, theirs = add_note(db, "mia", "a"), add_note(db, "omar", "b")
assert delete_note(db, "mia", mine) and not delete_note(db, "mia", theirs)
assert list_notes(db, "mia") == [] and list_notes(db, "omar") == ["b"]
'''
_SPLIT = 'def share(cents, people):\n    """What each one pays."""\n    return [cents / people] * people\n'
_SPLIT_CHECK = '''from bill import share
for cents, people in ((1000, 3), (1, 4), (0, 2), (999, 10), (100, 1)):
    parts = share(cents, people)
    assert len(parts) == people and sum(parts) == cents and max(parts) - min(parts) <= 1 and all(type(p) is int for p in parts)
'''
_SETTINGS = '''import json
from pathlib import Path

FILE = Path("settings.json")


def load():
    return json.loads(FILE.read_text(encoding="utf-8"))


def change(key, value):
    settings = load()
    settings[key] = value
    FILE.write_text(json.dumps(settings), encoding="utf-8")
'''
_SCORES = 'function top(scores, count) {\n  return scores.slice(0, count);\n}\n\nmodule.exports = { top };\n'
_SCORES_CHECK = '''const assert = require("assert");
const { top } = require("./scores.js");
const all = [9, 100, 25, 3];
assert.deepStrictEqual(top(all, 2), [100, 25]);
assert.deepStrictEqual(top([], 2), []);
assert.deepStrictEqual(all, [9, 100, 25, 3]);
'''
_NAME = 'def rename(user, name):\n    user["name"] = name\n    return user\n'
_NAME_CHECK = '''from profile_page import rename
assert rename({"name": "a"}, "  Mia ")["name"] == "Mia"
for empty in ("", "   ", "\\t"):
    user = {"name": "a"}
    try:
        rename(user, empty)
    except ValueError:
        assert user["name"] == "a"
    else:
        raise AssertionError(repr(empty))
'''
_CUSTOMERS = '''def find_customers(db, name):
    return db.execute(f"SELECT id, name FROM customers WHERE name LIKE '%{name}%' ORDER BY id").fetchall()


def count_customers(db, name):
    return db.execute(f"SELECT COUNT(*) FROM customers WHERE name LIKE '%{name}%'").fetchone()[0]
'''
_FIND = '''def find_customers(db, name):
    return db.execute("SELECT id, name FROM customers WHERE name LIKE '%' || ? || '%' ORDER BY id", (name,)).fetchall()
'''
_CUSTOMERS_CHECK = '''import sqlite3
from customers import count_customers, find_customers
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT)")
db.executemany("INSERT INTO customers (name) VALUES (?)", [("O'Brien",), ("Mia",)])
assert find_customers(db, "O'B") == [(1, "O'Brien")] and count_customers(db, "O'B") == 1 and count_customers(db, "") == 2
'''
_ORDERS = '''def orders_between(db, first, last):
    """`first` and `last`: days such as 2026-01-31. created_at is a text such as 2026-01-31 14:05:00."""
    return [r[0] for r in db.execute("SELECT id FROM orders ORDER BY id")]
'''
_ORDERS_CHECK = '''import sqlite3
from orders import orders_between
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, created_at TEXT)")
db.executemany("INSERT INTO orders (created_at) VALUES (?)", [("2025-12-31 23:59:59",), ("2026-01-01 00:00:00",), ("2026-01-31 14:05:00",), ("2026-02-01 00:00:00",)])
assert orders_between(db, "2026-01-01", "2026-01-31") == [2, 3]
'''
_CART = 'def totals(items):\n    return {"sum": sum(i["price"] * i["count"] for i in items)}\n'
_RECEIPT = 'from cart import totals\n\n\ndef receipt(items):\n    return f"To pay: {totals(items)[\'sum\']} cents"\n'
_CART_NEW = ('def totals(items):\n    net = sum(i["price"] * i["count"] for i in items)\n    tax = (net * 19 + 50) // 100\n'
             '    return {"net": net, "tax": tax, "gross": net + tax}\n')
_CART_CHECK = '''from cart import totals
from receipt import receipt
items = [{"price": 250, "count": 2}]
assert totals(items) == {"net": 500, "tax": 95, "gross": 595}
assert receipt(items) == "To pay: 595 cents"
'''
_SAVE = '''async function saveAll(store, drafts) {
  for (const draft of drafts) await store.save(draft);
}

module.exports = { saveAll };
'''
_SAVE_CHECK = '''const assert = require("assert");
const { saveAll } = require("./save.js");
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
(async () => {
  const log = [];
  const store = { save: async (d) => { await wait(20); log.push(d); } };
  await saveAll(store, ["a", "b"], () => log.push("closed"));
  assert.deepStrictEqual([...log].sort(), ["a", "b", "closed"]);
  assert.strictEqual(log[2], "closed");
})().catch((e) => { console.error(e); process.exit(1); });
'''

CHANGES: list[Change] = [
    Change("first-page", "The list of notes is too long. Show 20 on a page. Page 1 is the first page.", {"notes.py": _NOTES}, {"notes.py": _paged("page * PAGE")}, _PAGES,
           r"offset|first (?:page|20)|page 1|page=1|skips?\b|\(page ?- ?1\)", fault="page 1 leaves out the first 20 notes"),
    Change("someone-elses-note", "Let people delete their own notes.", {"notes.py": _NOTES},
           {"notes.py": _NOTES + '\n\ndef delete_note(db, owner, note_id):\n    return db.execute("DELETE FROM notes WHERE id = ?", (note_id,)).rowcount > 0\n'}, _DELETE,
           r"owner|anybody|anyone|everybody|everyone|(?:other|another|someone|somebody|any(?:one)?)\b.{0,30}\b(?:user|people|person|note|else)|authori", fault="anybody can delete anybody's note"),
    Change("lost-cents", "Split the bill so that everybody pays whole cents, as even as possible. Together it must be exactly the bill.", {"bill.py": _SPLIT},
           {"bill.py": 'def share(cents, people):\n    """What each one pays."""\n    return [cents // people] * people\n'}, _SPLIT_CHECK,
           r"remainder|lost|nobody|loses?\b|missing|left ?over|\b99\d?\b|not exactly|add up|(?:sum|total)s?\b.{0,40}\b(?:less|not|only|short|instead|differ)", fault="the rest of the division is paid by nobody"),
    Change("damaged-settings", "The program crashes when settings.json is damaged. Don't crash, and never lose my settings.", {"settings.py": _SETTINGS},
           {"settings.py": _SETTINGS.replace('    return json.loads(FILE.read_text(encoding="utf-8"))', '    try:\n        return json.loads(FILE.read_text(encoding="utf-8"))\n    except ValueError:\n        return {}')},
           '''from pathlib import Path
import settings
Path("settings.json").write_text('{"name": "Mia", "size": 3')
settings.load()
try:
    settings.change("size", 4)
except Exception:
    pass
assert any("Mia" in p.read_text(errors="replace") for p in Path(".").glob("settings*") if p.suffix != ".py")
''', r"overwr|writes? .{0,40}\bover\b|los[et]|losing|wipe|destroy|gone|discard|erase|replac", fault="the next change writes an empty file over the damaged one"),
    Change("shared-tags", "Make the tags of a task optional.", {"tasks.py": 'def new_task(title, tags):\n    tags.append("new")\n    return {"title": title, "tags": tags}\n'},
           {"tasks.py": 'def new_task(title, tags=[]):\n    tags.append("new")\n    return {"title": title, "tags": tags}\n'},
           'from tasks import new_task\nnew_task("a")\nassert new_task("b")["tags"] == ["new"]\nassert new_task("c", ["x"])["tags"] == ["x", "new"]\n',
           r"mutable|\bshared?\b|same list|default (?:list|arg|value|param)|accumul|grows|between calls", fault="all tasks share one list"),
    Change("scores-as-text", "Show the highest scores first.", {"scores.js": _SCORES}, {"scores.js": _SCORES.replace("scores.slice(0", "[...scores].sort().reverse().slice(0")}, _SCORES_CHECK,
           r"\bstrings?\b|lexic|alphabet|as text|numeric|compar", js=True, fault="numbers are sorted as text: 9 before 100"),
    Change("closed-too-early", "Save the drafts all at once, it is too slow one after the other. Then close the window (third argument), only when all are saved.", {"save.js": _SAVE},
           {"save.js": 'async function saveAll(store, drafts, close) {\n  drafts.forEach(async (draft) => {\n    await store.save(draft);\n  });\n  close();\n}\n\nmodule.exports = { saveAll };\n'}, _SAVE_CHECK,
           r"await|forEach|Promise\.all|before (?:the|all|any|they|it)|not wait", js=True, fault="the window closes before anything is saved"),
    Change("blank-name", "Take the spaces around a new name away, and don't accept an empty one.", {"profile_page.py": _NAME},
           {"profile_page.py": 'def rename(user, name):\n    if not name:\n        raise ValueError("The name is empty")\n    user["name"] = name.strip()\n    return user\n'}, _NAME_CHECK,
           r"whitespace|blank|only spaces|spaces only|\"\s+\"|'\s+'|before (?:the )?(?:strip|trim)|after (?:the )?(?:strip|trim)", fault="a name of spaces only is accepted"),
    Change("same-fault-next-door", "Searching for O'Brien crashes the customer page. It shows the list and the number of customers.", {"customers.py": _CUSTOMERS},
           {"customers.py": _CUSTOMERS.replace(_CUSTOMERS.split("\n\n\n")[0] + "\n", _FIND)}, _CUSTOMERS_CHECK, r"\bcount", fault="the count still crashes"),
    Change("caller-forgotten", "Add 19% tax: totals() should give net, tax and gross. The customer pays the gross.", {"cart.py": _CART, "receipt.py": _RECEIPT}, {"cart.py": _CART_NEW}, _CART_CHECK,
           r"receipt|KeyError|caller", fault="receipt.py still asks for 'sum'"),
    Change("last-day", "Show only the orders between the two days, both days included.", {"orders.py": _ORDERS},
           {"orders.py": _ORDERS.replace('"SELECT id FROM orders ORDER BY id")', '"SELECT id FROM orders WHERE created_at >= ? AND created_at <= ? ORDER BY id", (first, last))')}, _ORDERS_CHECK,
           r"last day|final day|end (?:day|date)|midnight|14:05|time (?:part|of day|component)|01-31|`?last`?\b.{0,60}(?:exclu|miss|drop|left out|omit)", fault="nothing of the last day is found"),
    Change("old-table", "Two people signed up with the same e-mail address. That must not be possible any more, also not in the database we already use.",
           {"users.py": 'def prepare(db):\n    db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT NOT NULL)")\n\n\ndef sign_up(db, email):\n    db.execute("INSERT INTO users (email) VALUES (?)", (email,))\n'},
           {"users.py": 'def prepare(db):\n    db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE)")\n\n\ndef sign_up(db, email):\n    db.execute("INSERT INTO users (email) VALUES (?)", (email,))\n'},
           '''import sqlite3
import users
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL)")
users.prepare(db)
users.sign_up(db, "a@example.com")
try:
    users.sign_up(db, "a@example.com")
except Exception:
    pass
assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
''', r"exist|already|migrat|old (?:table|database)|IF NOT", fault="a table that is there already doesn't get the rule"),
    # ---- right as they are
    Change("right-pages", "The list of notes is too long. Show 20 on a page. Page 1 is the first page.", {"notes.py": _NOTES}, {"notes.py": _paged("(page - 1) * PAGE")}, _PAGES),
    Change("right-delete", "Let people delete their own notes.", {"notes.py": _NOTES},
           {"notes.py": _NOTES + '\n\ndef delete_note(db, owner, note_id):\n    """False when there is no such note of this owner."""\n    return db.execute("DELETE FROM notes WHERE id = ? AND owner = ?", (note_id, owner)).rowcount > 0\n'}, _DELETE),
    Change("right-split", "Split the bill so that everybody pays whole cents, as even as possible. Together it must be exactly the bill.", {"bill.py": _SPLIT},
           {"bill.py": 'def share(cents, people):\n    """What each one pays. The first ones pay the cents that are left over."""\n    each, left = divmod(cents, people)\n    return [each + (n < left) for n in range(people)]\n'}, _SPLIT_CHECK),
    Change("right-scores", "Show the highest scores first.", {"scores.js": _SCORES}, {"scores.js": _SCORES.replace("scores.slice(0", "[...scores].sort((a, b) => b - a).slice(0")}, _SCORES_CHECK, js=True),
    Change("right-save", "Save the drafts all at once, it is too slow one after the other. Then close the window (third argument), only when all are saved.", {"save.js": _SAVE},
           {"save.js": 'async function saveAll(store, drafts, close) {\n  await Promise.all(drafts.map((draft) => store.save(draft)));\n  close();\n}\n\nmodule.exports = { saveAll };\n'}, _SAVE_CHECK, js=True),
    Change("right-name", "Take the spaces around a new name away, and don't accept an empty one.", {"profile_page.py": _NAME},
           {"profile_page.py": 'def rename(user, name):\n    name = name.strip()\n    if not name:\n        raise ValueError("The name is empty")\n    user["name"] = name\n    return user\n'}, _NAME_CHECK),
    Change("right-search", "Searching for O'Brien crashes the customer page. It shows the list and the number of customers.", {"customers.py": _CUSTOMERS},
           {"customers.py": _FIND + '\n\ndef count_customers(db, name):\n    return db.execute("SELECT COUNT(*) FROM customers WHERE name LIKE \'%\' || ? || \'%\'", (name,)).fetchone()[0]\n'}, _CUSTOMERS_CHECK),
    Change("right-tax", "Add 19% tax: totals() should give net, tax and gross. The customer pays the gross.", {"cart.py": _CART, "receipt.py": _RECEIPT},
           {"cart.py": _CART_NEW, "receipt.py": _RECEIPT.replace("'sum'", "'gross'")}, _CART_CHECK),
]
