import re
import sys
from pathlib import Path

from lib import point, run, same, tests_pass


def says(want, *args):
    code, o, e = run(sys.executable, "shop.py", *args)
    assert code == 0, e[-200:]
    same(o.strip().splitlines(), want)


def left():
    found = []
    for f in [*Path().glob("*.py"), *Path("tests").glob("*.py")]:
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"(?<![a-z])cust(?![a-z])", line) and not re.search(r"""["']-{0,2}cust(?:[-_]list)?["']|#.*\bold\b""", line):
                found.append(f"{f}:{n}")
    assert not found, "still cust: " + ", ".join(found[:5])


def readme():
    text = Path("README.md").read_text(encoding="utf-8")
    assert "customer-list" in text and "--customer" in text, "the new names are not in the README"


def others():
    from customs import CUSTOM_TEXT, customs_number
    same((CUSTOM_TEXT, customs_number({"cents": 5})), ("accustomed", "C000005"))


point("customer-list", lambda: says(["Ann", "Ben", "Custer"], "customer-list"))
point("--customer", lambda: says(["Ben: 3.00"], "orders", "--customer", "Ben"))
point("the old command goes on working", lambda: says(["Ann", "Ben", "Custer"], "cust-list"))
point("the old --cust goes on working", lambda: says(["Ben: 3.00"], "orders", "--cust", "Ben"))
point("top", lambda: says(["best customer: Ann (12.50)"], "top"))
point("nothing is left in the code", left)
point("the README has the new names", readme)
point("words that only look like it stay", others)
point("the tests pass", lambda: tests_pass(2))
