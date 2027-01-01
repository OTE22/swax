"""A second pair of eyes: before a turn ends that changed code, somebody who did not write it reads the change.

Who wrote a change believes in it. A fresh reader with nothing but the user's words and the change finds the point that was left out,
the same mistake in the next function, and the case nobody thought of ("Rethinking Verification in Agent Harnesses", arXiv 2610.34577:
the best gain for its price). It reads and tries, and changes nothing. SWAX_REVIEW=off turns it off.
"""

from __future__ import annotations

import difflib
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from swarm.context.proof import CODE, EDITS

MOST_DIFF = 24_000              # characters of the change that are shown
BIG = 400_000                   # a file larger than this is not kept
_TEST_FILE = re.compile(r"(?:^|[/_.-])(?:tests?|specs?|__tests__)(?:[/_.-]|$)|[a-z]Tests?\.\w+$")
_EXPECTS = re.compile(r"\bassert|\bexpect|\bshould\b|\braises\b|\bthrows\b|\bdef test|\b(?:it|test|describe)\(|#\[test\]|\[(?:Fact|Test|Theory)\]|@Test\b|\bfunc Test|\b[Ee]qual")
SMALL = 1                       # lines written or taken out: up to here nobody else has to look

ASK = """The user of a coding agent wrote:

<user_message>
{wishes}
</user_message>

The agent says that it is done. These are its changes:

{diff}

Find out whether the work does what the user asked for. Don't trust the change, and don't be polite.
0. Before checking the user's message, state from the diff alone in one sentence what behavior changed and for what inputs; then compare that against <user_message>.
1. Write down every single thing the user asked for, rules like "don't ..." or "only ..." too. Check each one in the code as it is now, not only in the change.
2. Follow the changed code by hand with real values: empty, missing, wrong type, very long, twice at the same moment, somebody else's data, old data, a service that is slow or down. Take the ones that can happen here.
3. Is the cause repaired, or only hidden: a value cut to fit, a line skipped, an error swallowed, a made-up default, so that the result is wrong and nobody notices, or an error text that still names the wrong cause? Search for the same mistake in the functions, routes and pages next to it.
4. What did the change break or take away? Who else calls it?
5. Try what you doubt with a small command, on copies in a temporary folder: never on the project's own data, and never change a file of the project.

Report only what you have checked and what matters to the user: a wrong result, a wish left out, a rule broken, a hole, lost or cut data, a fault that is only hidden. No matters of taste, no "could be nicer", nothing the user did not ask for.
Your last message has three parts:
ASKED
one line for each thing the user wrote. Every complaint is one of its own, also one said in passing ("once it was all gone"): their words -> the file:line that settles it, or MISSING
SAME
the fault that was repaired, in a few words. Then every other function, query and page in the changed files and in the files they use: its name -> fine, or SAME FAULT
Last a line with the single word OK when nothing is wrong, or the single word PROBLEMS and then one line for each: file:line, what happens with which input, and what the user asked for."""

_DELETES = re.compile(r"(?i)\bdelete\s+from\b|\bdrop\s+(?:table|column|database)\b|\btruncate\s+(?:table\s+)?\w|\.delete_?(?:many|all|one)?\(|\brmtree\(|\bunlink(?:sync)?\(|\.drop(?:collection|_all|_table)?\(")
# an error that turns into "nothing there": the next save writes over what could not be read
_SWALLOWS = re.compile(r"""(?x)
    \bexcept\b[^\n]*:\s*(?:\#[^\n]*)?\n?\s*(?:pass|continue|return(?:\s+(?:None|False|0|""|\'\'|\[\s*\]|\{\s*\}|\w+\(\)))?)\s*(?:\#[^\n]*)?(?=\n|$)
  | \bcatch\s*(?:\([^)]*\))?\s*\{\s*(?://[^\n]*\s*)*(?:return(?:\s+(?:null|undefined|false|0|""|\'\'|\[\s*\]|\{\s*\}|nil|new\s+[\w<>]+\(\)))?\s*;?\s*)?\}
  | \.catch\(\s*(?:\(\s*\w*\s*\)|\w+)\s*=>\s*(?:null|undefined|\[\s*\]|\{\s*\}|\(\{\s*\}\))\s*\)
  | \bunwrap_or_default\(\)
  | \brescue\b[^\n]*\n?\s*(?:nil|\[\s*\]|\{\s*\})(?=\s)""")
# what gives its things in no fixed order: right today, wrong tomorrow or on another computer
_NO_ORDER = re.compile(r"\b(?:frozen)?set\((?!\s*\))|\{[^{}:]*\bfor\b[^{}:]*\}|\bnew\s+Hash(?:Map|Set)\b|\bHash(?:Map|Set)::|\bcollect::<Hash(?:Map|Set)|\bunordered_(?:map|set)\b"
                       r"|\b(?:listdir|scandir|iterdir|i?glob|rglob|readdir(?:Sync)?)\(")
# a table that is only made when it is missing: a rule or column added here never reaches a database that has the table
_ONLY_NEW = re.compile(r"(?i)\bcreate\s+table\s+if\s+not\s+exists\b|\bcreate_all\(|\bensurecreated(?:async)?\(|\.createtableifnotexists\(|\bsync\(\s*\)")
_MOVES = re.compile(r"(?i)\balter\s+table\b|\bcreate\s+unique\s+index\b|\brename\s+to\b|\bpragma\s+user_version\b|\bop\.\w+\(|\baddcolumn\(|\badd_column\b")
_USES = re.compile(r"(?i)^\s*(?:import|from|use|using|mod|require|include|#\s*include|(?:const|let|var)\b.*\brequire\()|\bfrom\s+['\"]")
_VERDICT = re.compile(r"(?m)^[\W_]*PROBLEMS\b")
_NONE = re.compile(r"(?im)^[\W_]*(?:none|nothing|no (?:problems?|issues?|faults?)|n/?a|keine?)(?: (?:at all|found|here|to report|were found))*[\W_]*$")      # "PROBLEMS", and under it "none"
_LEFT_OUT = re.compile(r"(?m)^.*(?:->|→)[\W_]*(?:MISSING|SAME FAULT)\b.*$")
WHOLE, NEAR = 160, 9_000        # a file of so many lines is shown whole; characters of unchanged files that are shown


_WORDS = re.compile(r"[A-Za-z_$][\w$]*")
_TOKENS = re.compile(r"""'[^']*'|"[^"]*"|[A-Za-z_$][\w$]*""")          # what stands in quotes is a value, not a name
_JUDGES = re.compile(r"(?i:assert|expect|should|raises|throws|require|check|verify)\w*|to[A-Z]\w*|not|is|in|and|or|if|else|true|false|none|null|nil|undefined|True|False|None|equals?|ok|fail")


def _only_renamed(line: str, now: list[str]) -> bool:
    """The same check with other names: the user wanted something renamed, and its tests go along with it."""
    def split(text: str) -> tuple[str, list[str]]:
        names = [w for w in _TOKENS.findall(text) if w[0] not in "'\"" and not _JUDGES.fullmatch(w)]
        return _TOKENS.sub(lambda m: m[0] if m[0][0] in "'\"" or _JUDGES.fullmatch(m[0]) else "·", text), names
    shape, names = split(line)
    still = set(_WORDS.findall("\n".join(now)))
    return any(s == shape and all(a == b or a not in still for a, b in zip(names, others, strict=True)) for s, others in map(split, now) if len(others) == len(names))


def _with_theirs(was: str, old: str, new: str) -> tuple[str, bool]:
    """`was`, with what somebody else did in it (from `old` to `new`), and whether that was missing there. So their lines don't
    look like the agent's. What they changed in lines that are not in `was` can't be put in."""
    before, after, lines = old.splitlines(), new.splitlines(), was.splitlines()
    place = {a + k: b + k for a, b, size in difflib.SequenceMatcher(None, before, lines, autojunk=False).get_matching_blocks() for k in range(size)}
    edits, missing = [], False
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        there = [place.get(i) for i in range(i1, i2)]
        if i1 == i2:
            start = end = place[i1 - 1] + 1 if i1 - 1 in place else place.get(i1, len(lines) if not before else None)
            if start is not None and lines[start:start + j2 - j1] == after[j1:j2]:
                continue                            # it was there already when the agent began
        elif None not in there and there[-1] - there[0] == i2 - i1 - 1:
            start, end = there[0], there[-1] + 1
        else:
            start = end = None
            if any(lines[k:k + j2 - j1] == after[j1:j2] for k in range(len(lines))) and j2 > j1:
                continue
        missing = True
        if start is not None:
            edits.append((start, end, after[j1:j2]))
    for start, end, text in sorted(edits, key=lambda e: e[:2], reverse=True):
        lines[start:end] = text
    return ("\n".join(lines) + ("\n" if was.endswith("\n") or not was else "") if edits else was), missing


class Review:
    """The files of a turn as they were before it, and one look at what became of them."""

    def __init__(self) -> None:
        self.reader: Callable[[str], Awaitable[str]] | None = None      # gets the question, gives the report. None: nobody can look
        self.wishes: list[str] = []
        self.new_turn()

    def new_turn(self) -> None:
        self.before: dict[Path, str | None] = {}
        self.theirs: list[tuple[str, str, str]] = []            # (file, before, after): what the user or another swax window did meanwhile
        self.done = self.told = False
        self.told_theirs = ""
        self.report = ""

    def asked(self, text: str, *, new: bool) -> None:
        """What the user wrote. A short "yes, go on" means nothing without the message before it."""
        self.wishes = ([*self.wishes[-1:], text] if new and len(text) < 200 else [text]) if new else [*self.wishes, text][-6:]

    def keep(self, tool: str, args: dict, root: Path) -> None:
        """Before a file is edited."""
        if self.reader is None or tool not in EDITS:
            return
        file = Path(root, str(args.get(EDITS[tool], ""))).resolve()
        if file in self.before or file.suffix.lower() not in CODE | {".sql", ".prisma"} or ".agent" in file.parts or len(self.before) >= 60:
            return
        try:
            self.before[file] = None if not file.is_file() else file.read_text(encoding="utf-8", errors="replace") if file.stat().st_size < BIG else "(too big to show)\n"
        except OSError:
            pass

    def made(self) -> list[Path]:
        """The files that were not there before."""
        return [file for file, was in self.before.items() if was is None and file.is_file()]

    def _take_out_theirs(self, root: Path) -> str:
        """From here on `before` has what somebody else did in these files. In words for the one who reads the change; "" for nothing."""
        told: list[str] = []
        for name, old, new in self.theirs:
            file = Path(name)
            if file not in self.before:
                continue
            was = self.before[file]
            merged, missing = _with_theirs(was or "", old, new)
            if was is not None:
                self.before[file] = merged
            if missing:
                shown = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "before", file.relative_to(root).as_posix() if file.is_relative_to(root) else name, lineterm="", n=1))
                told.append("\n".join(shown[:60] + (["(cut here)"] if len(shown) > 60 else [])))
        self.theirs = []
        if told:
            self.told_theirs = ("\n\nAt the same time somebody else, the user or another swax window, worked on these files too. What they did is not the agent's change. "
                                "It must stay, so never report that it is there:\n\n" + "\n\n".join(told))
        return self.told_theirs

    def files(self) -> tuple[str, str]:
        """The text of the changed files, before and now, without tests."""
        old, now = [], []
        for file, was in self.before.items():
            if _TEST_FILE.search(file.name) or {"tests", "test"} & set(file.parts[-3:-1]):
                continue
            try:
                now.append(file.read_text(encoding="utf-8", errors="replace") if file.is_file() else "")
                old.append(was or "")
            except OSError:
                continue
        return "\n".join(old), "\n".join(now)

    def diff(self, root: Path) -> tuple[str, int]:
        """The change, and how many lines were written or taken out, whichever is more."""
        parts, more, less = [], 0, 0
        for file, was in self.before.items():
            try:
                now = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else ""
            except OSError:
                continue
            name = file.relative_to(root).as_posix() if file.is_relative_to(root) else str(file)
            found = list(difflib.unified_diff((was or "").splitlines(), now.splitlines(), f"{name} (before)" if was is not None else "(new file)", name, lineterm="",
                                              n=WHOLE if now.count("\n") <= WHOLE else 6))
            more += sum(x[:1] == "+" for x in found[2:])
            less += sum(x[:1] == "-" for x in found[2:])
            if found:
                parts.append("\n".join(found))
        text = "\n\n".join(parts)
        if len(text) > MOST_DIFF:
            text = text[:MOST_DIFF] + "\n(cut here, read the files for the rest: " + ", ".join(f.name for f in self.before) + ")"
        return text, max(more, less)

    def around(self, root: Path) -> str:
        """What the reader would have to look for: the unchanged files that the changed ones use, and new code that deletes stored data."""
        used, deletes, swallows, orders, one_went = {}, [], [], [], False
        tables, moves = [], False

        def silent(name: str, text: str) -> None:
            swallows.extend(f"{name}:{text.count(chr(10), 0, m.start()) + 1}: {' '.join(m[0].split())[:120]}" for m in _SWALLOWS.finditer(text))
        for file, was in self.before.items():
            try:
                now = file.read_text(encoding="utf-8", errors="replace").splitlines() if file.is_file() else []
            except OSError:
                continue
            if _TEST_FILE.search(file.name):
                continue
            old = set((was or "").splitlines())
            silent(file.name, "\n".join(now))
            tables += [f"{file.name}:{n}: {x.strip()[:200]}" for n, x in enumerate(now, 1) if was is not None and x not in old and _ONLY_NEW.search(x)]
            moves |= any(_MOVES.search(x) for x in now if x not in old)
            one_went |= any(_NO_ORDER.search(x) for x in old - set(now))
            orders += [f"{file.name}:{n}: {x.strip()[:160]}" for n, x in enumerate(now, 1) if _NO_ORDER.search(x)]
            deletes += [f"{file.name}: {x.strip()[:200]}" for x in now if x not in old and _DELETES.search(x)]
            words = {w for x in now if _USES.search(x) for w in _WORDS.findall(x)}
            try:
                near = [p for folder in dict.fromkeys((file.parent, *(p for p in file.parent.iterdir() if p.is_dir() and p.name in words))) for p in folder.iterdir()][:400]
            except OSError:
                continue
            used |= {p: None for p in near if p.stem in words and p.suffix.lower() in CODE and p.resolve() not in self.before and p.is_file()}
        out, room = "", NEAR
        for p in used:
            try:
                text = p.read_text(encoding="utf-8", errors="replace") if p.stat().st_size <= room else ""
            except OSError:
                continue
            if text:
                room -= len(text)
                name = p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)
                silent(name, text)
                out += f"\n\nNot changed, but used by the changed code: {name}\n{text.rstrip()}"
        if swallows:
            out += ("\n\nHere an error is swallowed and turns into \"nothing there\":\n" + "\n".join(f"- {x}" for x in swallows[:8]) +
                    "\nWhat happens when the file, answer or value is there, but damaged, locked or cut off, and the program goes on with nothing and saves? "
                    "If that can lose something of the user's, or explains one of their complaints, it is a PROBLEM.")
        if orders and one_went:                 # the change took one of them out: was it the only one?
            out += ("\n\nThe change took out something that has no fixed order (a set, a hash map, a folder listing). These are still there:\n" + "\n".join(f"- {x}" for x in orders[:8]) +
                    "\nFollow each one to what comes out of it: a list, a text, the first few, a sort with equal keys (they stay in the order they came in). "
                    "Where a person, a test or another program can see the order, it is the SAME FAULT.")
        if tables and not moves:
            out += ("\n\nThe change is in a table that is only made when it is missing:\n" + "\n".join(f"- {x}" for x in tables[:8]) +
                    "\nA database that is already in use has this table, so it keeps the old one: the new rule or column never gets there. Try it: copy the project's own database (or make one with the code "
                    "from before the change), start the changed program on the copy, and do what the user complained about. If the old fault is still there, that is a PROBLEM: "
                    "existing tables need a step of their own, which keeps every row.")
        if deletes:
            out += ("\n\nThe change brings code that deletes something stored:\n" + "\n".join(f"- {x}" for x in deletes[:8]) +
                    "\nDid the user ask for exactly these things to go? A rule for the future (\"never twice\", \"must be unique\") does not ask for it, and code that runs at the start or in a migration "
                    "meets their real data. If it can take away anything they did not name, that is a PROBLEM.")
        return out

    def expectations(self, root: Path) -> str:
        """Once a turn: what older tests expected before, and don't any more. Most often the user wants it so; now and then the test was right."""
        if self.told:
            return ""
        self._take_out_theirs(root)
        gone = []
        for file, was in self.before.items():
            name = file.relative_to(root).as_posix() if file.is_relative_to(root) else file.name
            if not was or not _TEST_FILE.search(name):
                continue
            try:
                now = [x.strip() for x in file.read_text(encoding="utf-8", errors="replace").splitlines()] if file.is_file() else []
            except OSError:
                continue
            gone += [f"{name}: {x.strip()[:200]}" for x in was.splitlines() if _EXPECTS.search(x) and x.strip() not in now and not _only_renamed(x.strip(), now)]
        if not gone:
            return ""
        self.told = True
        return ("You changed or took out what older tests of this project expect. These lines are gone:\n" + "\n".join(f"- {x}" for x in gone[:8]) +
                (f"\n(and {len(gone) - 8} more)" if len(gone) > 8 else "") +
                "\nSomebody wrote them on purpose. Read the user's message again. Did they ask for exactly this new behaviour, or for new names? Then it is right: give your answer again and say in it which test you changed and why. "
                "Did they only say that something looks wrong, or did a test stand in the way? Then the test, the README or a comment may be right and the user or your change wrong: "
                "put the code, the test and the text about it back as they were, show the user the place where the rule is written, and ask which of the two holds.")

    def wanted(self, root: Path) -> str:
        """The change somebody else should read, once a turn, or ""."""
        if self.done or self.reader is None or not self.before or os.environ.get("SWAX_REVIEW", "").strip().lower() in ("0", "off", "no"):
            return ""
        self.done = True
        theirs = self._take_out_theirs(root)
        diff, lines = self.diff(root)
        try:
            min_lines = int(os.environ.get("SWAX_REVIEW_MIN_LINES", "").strip() or SMALL)
        except ValueError:
            min_lines = SMALL
        return diff + theirs + self.around(root) if lines > max(0, min_lines) else ""

    @staticmethod
    def _points(report: str) -> tuple[str, bool]:
        """What was found, and whether the report says what was checked."""
        verdict = _VERDICT.search(report)
        lists = report[:verdict.start()] if verdict else report
        left_out = [x.strip() for x in _LEFT_OUT.findall(lists)]        # it may say so and still end with OK
        after = re.sub(r"(?m)^[\W_]*(?:PROBLEMS|OK)?[\W_]*$", "", report[verdict.end():]).strip(" \n:*#") if verdict else ""
        said, after = bool(after), _NONE.sub("", after).strip()
        whole = bool(re.search(r"\bASKED\b|->|→", lists)) and not (verdict and not said)       # "PROBLEMS" and none named, or "OK" right after it
        return "\n".join(filter(None, [*left_out, after])), whole or report.lstrip().startswith("(")      # "(it took too long)"

    async def look(self, diff: str) -> str:
        """What to tell the model, or "" when there is nothing to say."""
        question = ASK.format(wishes="\n\n".join(self.wishes)[-12_000:], diff=diff)
        report = await self.reader(question)
        found, whole = self._points(report)
        if not found and not whole and report.strip():                  # "OK" or "PROBLEMS" and not a word more: nothing was checked
            again = await self.reader(question + "\n\nSomebody read this before you and ended with \"" + " ".join(report.split())[-80:] + "\". That helps nobody. "
                                      "Write all three parts, and at the end either OK alone, or PROBLEMS and each one of them.")
            report += "\n\n(asked again)\n" + again
            found, _ = self._points(again)
        self.report = report
        if not found:
            return ""
        keep = "\n\nWhat somebody else wrote in these files meanwhile is not your change: leave it, whatever the report says." if self.told_theirs else ""
        return ("Somebody who did not write your change has read it and tried it, and reports:\n\n" + found[:5000] + keep +
                "\n\nThey can be wrong too. Look at each point in the code or try it. Where they are right, repair it, look for the same mistake elsewhere, and run the tests again. "
                "Where they are wrong, or it goes against what the user asked for, leave it as it is. Then give your whole answer to the user again: they have not seen this report, so don't speak of it.")
