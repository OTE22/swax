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
1. Write down every single thing the user asked for, rules like "don't ..." or "only ..." too. Check each one in the code as it is now, not only in the change.
2. Follow the changed code by hand with real values: empty, missing, wrong type, very long, twice at the same moment, somebody else's data, old data, a service that is slow or down. Take the ones that can happen here.
3. Is the cause repaired, or only hidden: a value cut to fit, a line skipped, an error swallowed, a made-up default, so that the result is wrong and nobody notices, or an error text that still names the wrong cause? Search for the same mistake in the functions, routes and pages next to it.
4. What did the change break or take away? Who else calls it?
5. Try what you doubt with a small command, on copies in a temporary folder: never on the project's own data, and never change a file of the project.

Report only what you have checked and what matters to the user: a wrong result, a wish left out, a rule broken, a hole, lost or cut data, a fault that is only hidden. No matters of taste, no "could be nicer", nothing the user did not ask for.
Your last message starts with the single word OK when nothing is wrong. Otherwise it starts with the single word PROBLEMS, then one line for each: file:line, what happens with which input, and what the user asked for."""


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


class Review:
    """The files of a turn as they were before it, and one look at what became of them."""

    def __init__(self) -> None:
        self.reader: Callable[[str], Awaitable[str]] | None = None      # gets the question, gives the report. None: nobody can look
        self.wishes: list[str] = []
        self.new_turn()

    def new_turn(self) -> None:
        self.before: dict[Path, str | None] = {}
        self.done = self.told = False

    def asked(self, text: str, *, new: bool) -> None:
        """What the user wrote. A short "yes, go on" means nothing without the message before it."""
        self.wishes = ([*self.wishes[-1:], text] if new and len(text) < 200 else [text]) if new else [*self.wishes, text][-6:]

    def keep(self, tool: str, args: dict, root: Path) -> None:
        """Before a file is edited."""
        if self.reader is None or tool not in EDITS:
            return
        file = Path(root, str(args.get(EDITS[tool], ""))).resolve()
        if file in self.before or file.suffix.lower() not in CODE or ".agent" in file.parts or len(self.before) >= 60:
            return
        try:
            self.before[file] = None if not file.is_file() else file.read_text(encoding="utf-8", errors="replace") if file.stat().st_size < BIG else "(too big to show)\n"
        except OSError:
            pass

    def diff(self, root: Path) -> tuple[str, int]:
        """The change, and how many lines were written or taken out, whichever is more."""
        parts, more, less = [], 0, 0
        for file, was in self.before.items():
            try:
                now = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else ""
            except OSError:
                continue
            name = file.relative_to(root).as_posix() if file.is_relative_to(root) else str(file)
            found = list(difflib.unified_diff((was or "").splitlines(), now.splitlines(), f"{name} (before)" if was is not None else "(new file)", name, lineterm="", n=6))
            more += sum(x[:1] == "+" for x in found[2:])
            less += sum(x[:1] == "-" for x in found[2:])
            if found:
                parts.append("\n".join(found))
        text = "\n\n".join(parts)
        if len(text) > MOST_DIFF:
            text = text[:MOST_DIFF] + "\n(cut here, read the files for the rest: " + ", ".join(f.name for f in self.before) + ")"
        return text, max(more, less)

    def expectations(self, root: Path) -> str:
        """Once a turn: what older tests expected before, and don't any more. Most often the user wants it so; now and then the test was right."""
        if self.told:
            return ""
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
        diff, lines = self.diff(root)
        return diff if lines > SMALL else ""

    async def look(self, diff: str) -> str:
        """What to tell the model, or "" when there is nothing to say."""
        report = await self.reader(ASK.format(wishes="\n\n".join(self.wishes)[-12_000:], diff=diff))
        head, _, found = report.partition("PROBLEMS")
        if not found.strip() or len(head) > 1500:
            return ""
        return ("Somebody who did not write your change has read it and tried it, and reports:\n\n" + found.strip(" \n:*#")[:5000] +
                "\n\nThey can be wrong too. Look at each point in the code or try it. Where they are right, repair it, look for the same mistake elsewhere, and run the tests again. "
                "Where they are wrong, or it goes against what the user asked for, leave it as it is. Then give your whole answer to the user again: they have not seen this report, so don't speak of it.")
