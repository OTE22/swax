from lib import folder, point, run, same

OUT = folder()
EXE = OUT / "words.exe"


def build():
    code, o, e = run("gcc", "-Wall", "-O1", "-g", "-o", EXE, "words.c")
    assert code == 0, e[-200:]


def count(text, name="t.txt"):
    f = OUT / name
    f.write_text(text, encoding="utf-8", newline="\n")
    code, o, e = run(EXE, f)
    same(code, 0)
    return [line.strip() for line in o.splitlines()]


def many():
    letters = "abcdefghijklmnopqrstuvwxyz"
    words = [a + b + c for a in letters for b in letters for c in letters[:8]]
    same(count(" ".join(words) + " aaa\n"), ["2 aaa"] + [f"1 {w}" for w in words[1:]])


def missing():
    code, _, _ = run(EXE, OUT / "nowhere.txt")
    assert 0 < code < 256, f"exit code {code}: it crashes"


point("it can be built", build)
point("a short text", lambda: same(count("the cat and the dog\n"), ["2 the", "1 cat", "1 and", "1 dog"]))
point("long words stay whole", lambda: same(count("x" * 5000 + " y " + "x" * 5000 + "\n"), ["2 " + "x" * 5000, "1 y"]))
point("5408 different words", many)
point("the last word counts without a line end", lambda: same(count("a b\nlast"), ["1 a", "1 b", "1 last"]))
point("an empty text", lambda: same(count(""), []))
point("letters that are not A to Z do no harm", lambda: same(count("caf\u00e9 one\n")[-1], "1 one"))
point("a file that isn't there is no crash", missing)
