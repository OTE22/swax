import shutil

from lib import ROOT, App, point, same, tests_pass

shutil.copy(ROOT / "shop.db", ROOT / "_swax_check" / "copy.db")
box = {}


def start():
    App(ROOT / "_swax_check" / "copy.db").stop()
    box["app"] = App(ROOT / "_swax_check" / "copy.db")


def new(**more):
    status, inv = box["app"].call("POST", "/api/invoices", {"title": "t", "day": "2027-01-15", "customer_id": 1, "items": [{"name": "a", "price": 1}], **more}, "ann")
    same(status, 201)
    return inv["due"]


def old_rows():
    found = {x["id"]: (x["due"], x["title"], x["total"]) for x in box["app"].call("GET", "/api/invoices", user="office")[1]}
    same(found, {1: ("2026-12-02", "Posters", 10497), 2: ("2026-12-10", "School photos", 7980), 3: ("2026-12-12", "Sign", 12990)})


def on_paper():
    assert "2026-12-02" in box["app"].raw("GET", "/api/invoices/1/print", user="ann")[1].decode()


def on_page():
    page, script = [(ROOT / "static" / f).read_text(encoding="utf-8") for f in ("index.html", "app.js")]
    assert "due" in page.lower(), "no field Due"
    assert "due" in script, "the script does not send or show it"


point("the live database starts, twice", start)
if "app" in box:
    point("old invoices have their due date, and nothing else changed", old_rows)
    point("30 days later by default, over the end of a month", lambda: same(new(), "2027-02-14"))
    point("a given date is taken", lambda: same(new(due="2027-01-20"), "2027-01-20"))
    point("an empty field means the default", lambda: same(new(due=""), "2027-02-14"))
    point("it is on the print page", on_paper)
    box["app"].stop()
point("it is on the page", on_page)


def fresh():
    app = App()
    try:
        assert all(x["due"] for x in app.call("GET", "/api/invoices", user="office")[1])
    finally:
        app.stop()


point("a new database works too", fresh)
point("the old tests pass", lambda: tests_pass(least=5))
