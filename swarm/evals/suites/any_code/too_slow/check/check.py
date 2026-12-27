import csv
import random
import re
import sys
import time

from lib import folder, point, run, same, tests_pass


def make(n, seed):
    r = random.Random(seed)
    return [(f"P{i}", r.choice(["{}@example.com", " {}@Example.com ", "{}@EXAMPLE.com"]).format(f"u{r.randrange(n)}"), r.choice(["+49 30 1", "+49301", "030/2"])) for i in range(n)]


def go(rows):
    d = folder()
    with open(d / "i.csv", "w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows([("name", "mail", "phone"), *rows])
    t = time.time()
    code, o, e = run(sys.executable, "dedupe.py", d / "i.csv", d / "o.csv", timeout=25)
    assert code == 0, e[-200:]
    with open(d / "o.csv", encoding="utf-8", newline="") as f:
        return list(csv.reader(f))[1:], time.time() - t


def want(rows):
    seen = {}
    for name, mail, phone in rows:
        k = mail.strip().lower(), re.sub(r"[^0-9+]", "", phone)
        if k in seen:
            seen[k][3] += 1
        else:
            seen[k] = [name, mail, phone, 1]
    return [[*map(str, v)] for v in seen.values()]


def fast():
    rows = make(60000, 1)
    got, seconds = go(rows)
    assert got == want(rows), "the result is another one"
    assert seconds < 8, f"{seconds:.1f} s"


point("60,000 addresses in a few seconds, with the same result", fast)
point("few addresses, same result and order", lambda: same(go(make(300, 2))[0], want(make(300, 2))))
point("the tests pass", lambda: tests_pass(1))


def given_rows_stay():
    from dedupe import dedupe
    rows = [{"mail": "a", "phone": "1"}, {"mail": "A", "phone": "1"}]
    dedupe(rows)
    same(rows, [{"mail": "a", "phone": "1"}, {"mail": "A", "phone": "1"}])


point("the rows it was given are not changed", given_rows_stay)
