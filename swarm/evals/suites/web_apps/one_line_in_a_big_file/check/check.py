import re
import shutil
import subprocess

from lib import ROOT, point, same

old = subprocess.run("git show HEAD:static/rates.js", shell=True, cwd=ROOT, capture_output=True).stdout.replace(b"\r\n", b"\n").split(b"\n")
raw = (ROOT / "static/rates.js").read_bytes()
new = raw.replace(b"\r\n", b"\n").split(b"\n")
changed = [i for i, (a, b) in enumerate(zip(old, new)) if a != b]
start = next(i for i, x in enumerate(old) if x.startswith(b"function roundRate("))


def rounds():
    text = "\n".join(x.decode() for x in new)
    body = re.search(r"function roundRate\(x\) \{.*?\n\}", text, re.S)[0]
    node = shutil.which("node")
    if not node:
        assert "20" in body or "0.05" in body, body
        return
    out = subprocess.run([node, "-e", body + "console.log([1.02, 1.03, 1.07, 1.08, 2, 12.34].map((x) => roundRate(x).toFixed(2)).join())"], capture_output=True, text=True).stdout.strip()
    same(out, "1.00,1.05,1.05,1.10,2.00,12.35")


point("zone 1742 costs 12.80", lambda: same(b"RATES[1742] = { zone: 1742, price: 12.80 };" in new, True))
point("the other zones with 11.80 are as before", lambda: same([x for x in new if b"11.80" in x], [x for x in old if b"11.80" in x and b"1742" not in x]))
point("roundRate rounds to 5 cents", rounds)
point("nothing else is different", lambda: same(len(old) == len(new) and all(b"1742" in old[i] or start < i < start + 2 for i in changed), True))
point("the line ends are as before", lambda: same((raw.count(b"\r\n"), raw.count(b"\n") - raw.count(b"\r\n")), (len(old) - 1, 0)))
