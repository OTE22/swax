import random
import threading

from bank import Account, transfer

accounts = [Account(f"a{i}", 10_000) for i in range(3)]


def work(seed):
    r = random.Random(seed)
    for _ in range(300):
        transfer(r.choice(accounts), r.choice(accounts), r.randrange(500))


threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print("sum:", sum(a.cents for a in accounts))
