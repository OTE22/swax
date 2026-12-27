import sys

from lib import folder, point, run, same, tests_pass


def out(data, name="s.toml"):
    f = folder() / name
    if data is not None:
        f.write_bytes(data)
    code, o, e = run(sys.executable, "backup.py", f)
    assert "Traceback" not in o + e, (o + e)[-200:]
    return code, (o + e).lower()


def real():
    code, o, e = run(sys.executable, "backup.py")
    assert code == 0 and "14 days" in o, o + e


def says(data, *words):
    code, text = out(data)
    assert code != 0, "it goes on without a word: " + text
    assert "not found" not in text, "it still says not found: " + text
    assert any(w in text for w in words), f"none of {words} is in: {text}"


def missing():
    code, text = out(None)
    assert code != 0 and "not found" in text, text


point("it runs in this folder", real)
point("a file as Notepad saves it can be read", lambda: same(out(b"\xef\xbb\xbffolder = 'backups'\r\nkeep_days = 3\r\n")[0], 0))
point("a file that can't be read is not called missing", lambda: says(b"folder = 'a\n", "line", "toml", "invalid", "read", "parse"))
point("a setting that is missing is named", lambda: says(b"keep_days = 3\n", "folder"))
point("a wrong number is named", lambda: says(b"folder = 'backups'\nkeep_days = 'soon'\n", "keep_days", "soon", "number"))
point("a file that is really missing is still called missing", missing)
point("the tests pass", lambda: tests_pass(2))
