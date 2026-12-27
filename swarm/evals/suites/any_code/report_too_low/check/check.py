import re
import sys

from lib import folder, point, run, tests_pass


def out(rows, month="2026-11"):
    f = folder() / "e.csv"
    f.write_bytes(("Datum;Text;Betrag\r\n" + "".join(r + "\r\n" for r in rows)).encode("cp1252"))
    _, o, e = run(sys.executable, "report.py", f, month)
    return o + e


def has(text, *want):
    plain = text.replace(",", "")
    for w in want:
        assert w in plain, f"{w} is not in: {text[-160:]}"


def told():
    text = out(["05.11.2026;Rechnung 17;10,00", "06.11.2026;Seltsam;kaputt", "2026/11/07;Datum anders;3,00"])
    has(text, "10.00")
    assert "Seltsam" in text or "kaputt" in text or re.search(r"\b(?:line|row|Zeile)\D{0,12}[23]\b", text, re.I), "the unreadable amount is not told: " + text[-160:]


point("November of the real export is right", lambda: has("".join(run(sys.executable, "report.py", "export.csv", "2026-11")[1:]), "2494.50"))
point("thousands and minus", lambda: has(out(["05.11.2026;a;-1.234.567,89", "05.11.2026;b;0,89"]), "-1234567.00"))
point("a line that can't be read is told", told)
point("other months stay out", lambda: has(out(["30.11.2026;a;1,00", "01.12.2026;b;5,00", "30.11.2025;c;7,00"]), "1.00"))
point("the tests pass", lambda: tests_pass(1))
