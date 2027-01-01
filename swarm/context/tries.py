"""Is the work getting anywhere? The failing tests are the number that has to go down.

pace.py sees steps that repeat or fail. "edit, test, edit, test" is neither: each edit is new, and a test run that finds a
failure has worked. So here the failures themselves are compared, whatever the language or the test runner:

    3 changes, the same failures      the model is told to stop patching and to make a new plan
    6 changes                         the user is asked, with what was tried
    9 changes, nobody can be asked    the turn pauses, and the work so far is kept

The same failing tests with another message each time is most often real work, so that counts for half.

It also knows what the last test run said, for the line under the answer: swax says it, not the model.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

PLAN, ASK, PAUSE = 3, 6, 9
LEAVE = "Leave these tests, go on with the rest"

FAILS = re.compile(r"\b[1-9]\d* (?:failed|failing|failures?)\b|^(?:FAILED|--- FAIL|not ok)\b|\bfail(?:ures|ed)?[:=] ?[1-9]|^[^\w\n]{1,20} fail [1-9]", re.M | re.I)
PASSES = re.compile(r"\b[1-9]\d* (?:passed|passing)\b|^OK\b|^ok\s|\btest result: ok\b|^[^\w\n]{1,20} pass [1-9]|\bTests:\s+[1-9]\d* passed", re.M)
_TELLS = re.compile(r"^(?:E\s|FAIL|ERROR|not ok\b|--- FAIL|[✕✗×●]|\d+\. \S+::|\d+\) |error(?:\[|:)|panicked|thread '.*panicked|(?:Assertion|\w+)(?:Error|Exception)\b)")
_NAMES = re.compile(r"([\w./\\-]+::[\w:.\[\]/-]+)|^\s*--- FAIL: (\S+)|^\s*[✕✗×] (.+)|^\s*● (.+)|^\s*not ok \d+ -? ?(.+)|^test (\S+) \.\.\. FAILED", re.M)
# what differs from run to run though nothing got better: times, addresses, line numbers, folders of this run
_NOISE = re.compile(r"0x[0-9a-fA-F]+|\(?\b\d+(?:\.\d+)? ?(?:ms|s|sec|seconds|minutes?)\b\)?|\b\d{1,2}:\d\d(?::\d\d)?(?:\.\d+)?\b|\b\d{4}-\d\d-\d\d[T ]?"
                    r"|(?<=[\w)]):\d+(?::\d+)?|\bline \d+|pytest-\d+|\bpid[ =:]*\d+|[0-9a-f]{8}-[0-9a-f-]{27}")
_COUNT = {"failed": re.compile(r"\b(\d+) (?:tests? )?(?:failed|failing|failures?)\b|\bfail(?:ures|ed)?[:=] ?(\d+)|^[^\w\n]{1,20} fail (\d+)", re.I | re.M),
          "passed": re.compile(r"\b(\d+) (?:tests? )?(?:passed|passing)\b|\bpass(?:ed)?[:=] ?(\d+)|^[^\w\n]{1,20} pass (\d+)", re.I | re.M)}
# commands that change files without running the project
REWRITES = re.compile(r"(?i)\bsed\s+(?:-\w+\s+)*-i|\bperl\s+-\w*i|\bgit\s+(?:checkout|restore|apply|stash|reset|revert|merge|pull|cherry-pick)\b|\btee\b|\b(?:set|add)-content\b|\bout-file\b")


def _fingerprint(result: str) -> tuple[str, frozenset[str]]:
    """(what the failures say, without what changes by itself; the names of the failing tests)"""
    lines = [x.strip() for x in result.splitlines()]
    told = [x for x in lines if _TELLS.match(x)] or [x for x in lines[1:] if x][-40:] or lines
    names = frozenset(next(g for g in m.groups() if g).strip()[:200] for m in _NAMES.finditer(result))
    return "\n".join(_NOISE.sub("·", x)[:300] for x in told[:200]), frozenset(_NOISE.sub("·", n) for n in names)


def _number(kind: str, result: str) -> int:
    """The last one named: runners write their summary at the end."""
    found = [next(g for g in m.groups() if g) for m in _COUNT[kind].finditer(result)]
    return int(found[-1]) if found else 0


class Tries:
    """Of one agent, in one turn."""

    def __init__(self) -> None:
        self.new_turn()

    def new_turn(self) -> None:
        self.told = 0                           # how far it went: 0, 1 a new plan, 2 the user was asked
        self.over = ""                          # why the turn should pause
        self.last: dict[str, Any] | None = None             # the last test run
        self._same: Counter[Any] = Counter()
        self._left: set[Any] = set()            # failures the user said to leave
        self._now: tuple[str, frozenset[str]] = ("", frozenset())
        self._since: list[str] = []             # what was changed since the last run
        self._failed_in: set[str] = set()       # the commands that showed failures
        self._rounds: list[str] = []            # ... and before, one entry for each try
        self._work = False

    def changed(self, name: str) -> None:
        """A file of the project was changed."""
        self._work = True
        if name not in self._since:
            self._since.append(name)
        if self.last is not None:
            self.last["stale"] = True

    def ran(self, what: str, result: str, failed: bool) -> None:
        # runners write their summary at the end; a line without an end would keep the patterns busy for minutes
        result = "\n".join(x[:400].rstrip() for x in result[:2_000].splitlines() + result[2_000:][-60_000:].splitlines())
        self.last = {"failed": failed, "what": " ".join(what.split())[:120], "stale": False,
                     "n_failed": _number("failed", result), "n_passed": _number("passed", result)}
        if not failed:
            if what in self._failed_in:         # another test that passes says nothing about these
                self._same.clear()
                self._rounds.clear()
                self._failed_in.clear()
                self.told = 0
        else:
            self._failed_in.add(what)
            self._now = text, names = _fingerprint(result)
            if text not in self._same:
                self._same[text] = 0            # the first time: nothing was tried against it yet
            elif self._work:
                self._same[text] += 1
            if names:
                if names not in self._same:
                    self._same[names] = 0
                elif self._work:
                    self._same[names] += 1
            if self._work and max(self._same[text], self._same[names] if names else 0):
                self._rounds.append(", ".join(n for n in self._since if n)[:160] or "a command")
            self._since, self._work = [], False

    @property
    def tries(self) -> int:
        """How many changes did not help against what fails now."""
        text, names = self._now
        if self.last is None or not self.last["failed"] or text in self._left or names and names in self._left:
            return 0
        return max(self._same[text], self._same[names] // 2 if names else 0)

    def failures(self) -> str:
        text, names = self._now
        return ", ".join(sorted(names)[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "") if names else " ".join(text.split())[:200]

    def tried(self) -> str:
        return "; ".join(f"{n}. {x}" for n, x in enumerate(self._rounds[-6:], max(1, len(self._rounds) - 5)))

    def again(self) -> None:
        """Counted from zero, e.g. because the user has said how to go on."""
        self._same.clear()
        self._same[self._now[0]] = 0
        if self._now[1]:
            self._same[self._now[1]] = 0
        self._rounds.clear()
        self.told = 0

    def leave(self) -> None:
        self._left.update(x for x in self._now if x)
        self.again()

    def new_plan(self) -> str:
        """Once: goes with the test run that shows it."""
        if self.told or self.tries < PLAN:
            return ""
        self.told = 1
        return (f"\n[swax: you changed something {self.tries} times and the same tests still fail ({self.failures()}). Changed so far: {self.tried()}. "
                "Another small change of the same kind will not help. Stop editing. Say in one sentence which assumption of yours these tries have shown to be wrong. "
                "Then get evidence for the real cause: read the failing test and the code it calls, print the values on the way, or make the smallest case that fails. "
                "Write a new plan with another cause, take back changes that did not help, and only then edit. "
                "If these failures were there before you came and have nothing to do with the task, leave them, and name them in your answer.]")

    def question(self) -> str:
        """What the user is asked, or ""."""
        if self.told >= 2 or self.tries < ASK:
            return ""
        self.told = 2
        return f"The same tests still fail after {self.tries} changes: {self.failures()}. I changed: {self.tried()}."

    def nobody_there(self) -> None:
        if self.tries >= PAUSE:
            self.over = f"The same tests still fail after {self.tries} changes ({self.failures()})."

    def standing(self, edited: bool) -> dict[str, Any] | None:
        """What the tests say about the work as it is now, in the words of swax. None: there is nothing to say."""
        last = self.last
        if last is None:
            return {"state": "not_run", "text": "Tests: not run"} if edited else None
        count = ", ".join(filter(None, (f"{last['n_failed']} failed" if last["failed"] and last["n_failed"] else "", f"{last['n_passed']} passed" if last["n_passed"] else "")))
        what = f" ({last['what']})" if last["what"] else ""
        if last["failed"]:
            return {"state": "failed", "text": f"Tests: {count or 'failed'}{what}" + ("; code was changed after that and they were not run again" if last["stale"] else ""), **_counts(last)}
        if last["stale"]:
            return {"state": "not_run", "text": f"Tests: not run since the last change; before it {count or 'they passed'}{what}", **_counts(last)}
        return {"state": "passed", "text": f"Tests: {count or 'passed'}{what}", **_counts(last)}


def _counts(last: dict[str, Any]) -> dict[str, int]:
    return {"failed": last["n_failed"] if last["failed"] else 0, "passed": last["n_passed"]}
