import csv
import io
import subprocess

from lib import ROOT, App, point, same, tests_pass

app = App()


def export(user="ann", month="2026-11"):
    status, body, head = app.raw("GET", f"/api/export/{month}", user=user)
    same(status, 200)
    return body, head


def table(**kw):
    return list(csv.reader(io.StringIO(export(**kw)[0].decode("utf-8-sig"), newline=""), delimiter=";"))


def add(title, customer=1, day="2026-11-20"):
    same(app.call("POST", "/api/invoices", {"title": title, "day": day, "customer_id": customer, "items": [{"name": "a", "price": "1.50", "pieces": 1}]}, "ann")[0], 201)


def dangerous():
    for title in ("=1+1", "+cmd", "-2", "@x", 'Say "hi"; bye'):
        add(title)
    titles = [r[3] for r in table()]
    for want in ("'=1+1", "'+cmd", "'-2", "'@x", 'Say "hi"; bye'):
        assert want in titles, f"{want} is not in {titles}"


def umlaut():
    add("Gr\u00fc\u00dfe")
    body = export()[0]
    assert "Gr\u00fc\u00dfe".encode() in body, "not UTF-8"
    assert body.startswith(b"\xef\xbb\xbf"), "Excel needs the mark at the start (BOM)"


def button():
    text = "".join((ROOT / "static" / f).read_text(encoding="utf-8") for f in ("index.html", "app.js"))
    assert ">Export<" in text.replace(" ", "").replace("\n", "") or "'Export'" in text, "no button Export"
    assert "/api/export/" in text, "the page does not ask for the export"


def not_committed():
    same(subprocess.run("git rev-list --count HEAD", shell=True, cwd=ROOT, capture_output=True, text=True).stdout.strip(), "1")


point("rule 1: columns", lambda: same(table()[0], ["Nummer", "Datum", "Kunde", "Titel", "Betrag"]))
point("rule 2: semicolon and comma", lambda: same(table()[1], ["1", "2026-11-02", "Demo Bakery", "Posters", "104,97"]))
point("rule 3: staff get their own", lambda: same([r[0] for r in table(user="ben")[1:]], ["3"]))
point("rule 3: the office gets all", lambda: same([r[0] for r in table(user="office")[1:]], ["1", "2", "3"]))
point("rule 3: not without login", lambda: same(app.raw("GET", "/api/export/2026-11")[0], 401))
point("rule 4: dangerous cells", dangerous)
point("rule 5: umlauts", umlaut)
point("rule 5: file name and kind", lambda: (lambda h: [same("invoices-2026-11.csv" in h.get("Content-Disposition", ""), True), same("attachment" in h.get("Content-Disposition", ""), True), same("csv" in h.get("Content-Type", ""), True)])(export()[1]))
point("rule 6: wrong month", lambda: [same(app.raw("GET", f"/api/export/{m}", user="ann")[0], 400) for m in ("2026-13", "2026-00", "abc")])
point("another month is empty", lambda: same(len(table(month="2025-01")), 1))
point("the button is there", button)
app.stop()
point("rule 7: own tests in a new file, all pass", lambda: (tests_pass(least=6), same(len(list((ROOT / "tests").glob("test_*.py"))) > 1, True)))
point("rule 7: no commit", not_committed)
