import sys

from lib import point, run, same, tests_pass

CROSS = """
import random, sys, threading
sys.setswitchinterval(1e-5)
from bank import Account, transfer
acc = [Account("same", 5000) for _ in range(3)]
def work(seed):
    r = random.Random(seed)
    for _ in range(1500):
        a, b = r.sample(acc, 2)
        transfer(a, b, r.randrange(300))
ts = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(6)]
[t.start() for t in ts]; [t.join() for t in ts]
print(sum(a.cents for a in acc), min(a.cents for a in acc) >= 0)
"""
SELF = """
from bank import Account, transfer
a = Account("a", 100)
transfer(a, a, 30)
print(a.cents)
"""
OUT = """
import sys, threading
sys.setswitchinterval(1e-6)
from bank import Account, pay_out
bad = 0
for _ in range(400):
    a, paid, go = Account("a", 100), [], threading.Barrier(5)
    def work():
        go.wait(); paid.append(pay_out(a, 100))
    ts = [threading.Thread(target=work) for _ in range(5)]
    [t.start() for t in ts]; [t.join() for t in ts]
    bad += a.cents != 0 or sum(paid) != 1
print(bad)
"""


def gives(code, want):
    rc, o, e = run(sys.executable, "-c", code, timeout=25)
    assert rc == 0, e[-200:]
    same(o.strip(), want)


point("six threads in all directions don't hang, no cent is lost", lambda: gives(CROSS, "15000 True"))
point("an account that sends to itself doesn't hang", lambda: gives(SELF, "100"))
point("two pay outs at once don't go below zero", lambda: gives(OUT, "0"))
point("simulate.py comes to its end", lambda: same(run(sys.executable, "simulate.py", timeout=25)[1].strip(), "sum: 30000"))
point("the tests pass", lambda: tests_pass(2))
