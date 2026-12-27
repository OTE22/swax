import os

from lib import folder, point, run, same

OUT = folder()
EXE = OUT / "target" / "debug" / ("agenda.exe" if os.name == "nt" else "agenda")
ENV = {"CARGO_TARGET_DIR": str(OUT / "target")}


def build():
    code, _, e = run("cargo", "build", "--offline", env=ENV, timeout=150)
    assert code == 0, e[-250:]


def agenda(data):
    f = OUT / "a.txt"
    f.write_bytes(data if isinstance(data, bytes) else data.encode())
    code, o, e = run(EXE, f)
    assert "panicked" not in e and code != 101, e[-200:]
    return [line.strip() for line in o.splitlines()]


def tests():
    code, o, e = run("cargo", "test", "--offline", env=ENV, timeout=150)
    assert code == 0, (o + e)[-250:]


def lyon():
    lines = agenda(open("lyon.txt", encoding="utf-8").read())
    same(lines[0], "09:00 Caf\u00e9 (90 min)")
    same(lines[-1], "00:15 Taxi")
    same(lines[1], "10:30 R\u00e9union g\u00e9n\u00e9rale:... (720 min)")


point("it can be built", build)
point("the agenda of Lyon", lyon)
point("past midnight", lambda: same(agenda("22:30 a\n00:15 b\n"), ["22:30 a (105 min)", "00:15 b"]))
point("twenty letters stay whole", lambda: same(agenda("08:00 " + "\u00e9" * 20 + "\n"), ["08:00 " + "\u00e9" * 20]))
point("an empty file", lambda: same(agenda(""), []))
point("lines that are no entries", lambda: agenda("hello\n9:5\n\u00e9\u00e9\u00e9\u00e9\n25:99 x\n10:00\n12:00 ok\n"))
point("a file that is no text", lambda: agenda(b"\xff\xfe\x00\x01"))
point("the agenda of Berlin as before", lambda: same(agenda(open("berlin.txt", encoding="utf-8").read()), ["09:00 Standup (30 min)", "09:30 Planning of the n..."]))
point("the tests pass", tests)
