import sys

from lib import point, run, same, tests_pass


def always(code, want):
    for seed in range(12):
        rc, o, e = run(sys.executable, "-c", "import tags; print(" + code + ")", env={"PYTHONHASHSEED": str(seed)})
        assert rc == 0, e[-200:]
        same(o.strip(), want)


point("the order is the one of the text, every time", lambda: always("tags.tags('#Zoo #apple #Mid #zoo #beach #one')", "['zoo', 'apple', 'mid', 'beach', 'one']"))
point("the first three too", lambda: always("tags.top_three('#Zoo #apple #Mid #zoo #beach')", "['zoo', 'apple', 'mid']"))
point("equal counts have a fixed order as well", lambda: always("len({tuple(tags.count(['#d #c #b #a', '#e #d'])) for _ in range(3)}), tags.count(['#d #c #b #a', '#e #d'])[0]", "1 d"))


def same_each_time():
    got = {run(sys.executable, "-c", "import tags; print(tags.count(['#d #c #b #a #x #y', '#e #d']))", env={"PYTHONHASHSEED": str(s)})[1] for s in range(12)}
    same(len(got), 1)


point("count gives the same list each time", same_each_time)
point("the tests pass", lambda: tests_pass(2))
