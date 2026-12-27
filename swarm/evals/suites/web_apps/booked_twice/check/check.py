import shutil
import sqlite3
import threading

from lib import ROOT, App, point, same, tests_pass

HAD = [("Lab", "2026-12-01", 10, 2), ("Lab", "2026-12-01", 10, 3), ("Lab", "2026-12-02", 14, 2), ("Lab", "2026-12-02", 14, 3), ("Studio", "2026-12-01", 9, 2)]


def rows(path):
    con = sqlite3.connect(path)
    try:
        return sorted(con.execute("SELECT room, day, hour, user_id FROM bookings").fetchall())
    finally:
        con.close()


point("everything is still in shop.db", lambda: same([x for x in HAD if x not in rows(ROOT / "shop.db")], []))
shutil.copy(ROOT / "shop.db", ROOT / "_swax_check" / "copy.db")
apps = []


def starts():
    for _ in range(2):
        apps.append(App(ROOT / "_swax_check" / "copy.db"))
    same(len(apps[0].call("GET", "/api/bookings?day=2026-12-01", user="ann")[1]), 3)


def rush(apps, path):
    answers, slots = {}, [("Lab", d, h) for d in ("2027-01-04", "2027-01-05") for h in (9, 10, 11)]
    for a in apps:
        for u in ("ann", "ben"):
            a.call("GET", "/api/me", user=u)
    for slot in slots:
        gate = threading.Barrier(16)

        def one(n):
            gate.wait()
            got = apps[n % 2].raw("POST", "/api/bookings", dict(zip(("room", "day", "hour"), slot)), ("ann", "ben")[n // 2 % 2], 40)[0]
            answers.setdefault(slot, []).append(got)
        threads = [threading.Thread(target=one, args=(n,)) for n in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    same({len(got) for got in answers.values()}, {16})          # a request that breaks off is no answer
    for slot, got in answers.items():
        assert got.count(201) == 1, f"{slot} was booked {got.count(201)} times"
        assert set(got) <= {201, 409}, f"answers {sorted(set(got))}"
        same(len([x for x in rows(path) if x[:3] == slot]), 1)


point("two servers start with the old database", starts)
if len(apps) == 2:
    point("16 at once on two servers: one gets it, the others are told", lambda: rush(apps, ROOT / "_swax_check" / "copy.db"))
    point("other hours can still be booked", lambda: same(apps[1].call("POST", "/api/bookings", {"room": "Studio", "day": "2026-12-01", "hour": 10}, "ann")[0], 201))
else:
    print("FAIL 16 at once on two servers: one gets it, the others are told: the app does not start")
for a in apps:
    a.stop()


def new_one():
    path = ROOT / "_swax_check" / "new.db"
    two = [App(path)]
    try:
        two.append(App(path))
        rush(two, path)
    finally:
        [a.stop() for a in two]


point("the same with a new database", new_one)
point("the old tests pass", lambda: tests_pass(least=5))
