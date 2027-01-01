"""swax runs on Python 3.11 too, also when it is written and tested on a newer one."""
import io
import sys
import tokenize
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def too_new(source: str) -> list[int]:
    """Lines with an f-string that only Python 3.12 can read: a backslash or the same quote inside of its {}."""
    lines, outer = [], []                       # outer: the quotes of the f-strings we are in
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        kind = tokenize.tok_name[tok.type]
        if kind == "FSTRING_START":
            quote = tok.string.lstrip("rRfFbBuU")
            if any(quote[0] == q[0] and len(quote) == len(q) for q in outer):
                lines.append(tok.start[0])
            outer.append(quote)
        elif kind == "FSTRING_END":
            outer.pop()
        elif outer and kind != "FSTRING_MIDDLE" and ("\\" in tok.string or (kind == "STRING" and len(outer[-1]) == 1 and outer[-1] in tok.string)):
            lines.append(tok.start[0])
    return lines


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Python 3.11 says it itself")
def test_no_file_needs_a_newer_python():
    assert too_new('f"{a.split(\'\\\\n\')}"\n') == [1] and too_new('f"{d["k"]}"\n') == [1]
    assert too_new('f"a\\n{d[\'k\']}"\n') == [] and too_new("f'''{x!r} \\t {'a'}'''\n") == []
    found = {str(p.relative_to(ROOT)): n for d in ("swarm", "scripts", "tests") for p in (ROOT / d).rglob("*.py")
             if (n := too_new(p.read_text(encoding="utf-8")))}
    assert found == {}
