"""Was the work tried? The model is asked once, before it says that it is finished.

A model likes to stop when its tests pass. A button that does nothing passes every test of the server behind it.
And a wish of the user that an old test contradicts is quickly taken out again, so that the test passes: it is told not to.
"""

from __future__ import annotations

import re
from pathlib import Path

from swarm.context.tries import FAILS as _FAILS, PASSES as _PASSES, REWRITES, Tries
from swarm.security import commands
from swarm.tools import browser

PAGES = {".html", ".htm", ".css", ".jsx", ".tsx", ".vue", ".svelte"}
CODE = {".py", ".js", ".mjs", ".cjs", ".ts", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".c", ".cc", ".cpp", ".cs", ".swift", ".sh", ".ps1"} | PAGES
EDITS = {"write_file": "file_path", "str_replace": "path", "multi_edit": "path"}
# These look at files, inspect repo state, or move/create files without running the project.
_LOOKS = re.compile(r"\s*(?:cd|ls|dir|cat|type|head|tail|wc|echo|pwd|grep|rg|find|findstr|git|sed|awk|sort|diff|mkdir|touch|cp|mv|rm|del|which|where|sleep"
                    r"|get-\w+|select-\w+|set-location|write-\w+)\b", re.I)
# Narrow read-only shell commands that cannot mutate workspace files (used to clear `last_tests`).
_READ_ONLY_SHELL = re.compile(r"\s*(?:cd|ls|dir|cat|type|head|tail|wc|pwd|grep|rg|find|findstr|diff|which|where|sleep|get-\w+|select-\w+|set-location)\b", re.I)
_TESTS = re.compile(r"\b(?:pytest|unittest|jest|vitest|mocha|(?:npm|pnpm|yarn|bun|cargo|go|dotnet|mvn|gradlew?|deno|node) (?:run )?(?:--)?test|phpunit|rspec|ctest|tox|nox)\b", re.I)
_LOADS = re.compile(r"<script\b[^>]*\bsrc\s*=\s*[\"']?[^\"'\s>]*?([\w.-]+\.m?js)\b", re.I)


def _in_a_page(script: Path, root: Path) -> bool:
    """Whether a page near this script loads it."""
    folder = script.parent
    for _ in range(3):
        for page in [*folder.glob("*.html"), *folder.glob("templates/*.html")][:40]:
            try:
                if script.name in _LOADS.findall(page.read_text(encoding="utf-8", errors="replace")[:200_000]):
                    return True
            except OSError:
                continue
        if folder == root or root not in folder.parents:
            break
        folder = folder.parent
    return False


_PAGE = re.compile(r"(?:index|base|layout|app|main|home|_layout|_app|application|default)\.(?:html?|[jt]sx|vue|svelte|astro|erb|blade\.php|cshtml|razor|jinja2?|hbs|ejs|pug|twig|heex)", re.I)
_NO_APP = {"node_modules", "docs", "doc", "site-packages", "coverage", "htmlcov", "dist", "build", "tests", "test", "examples", "venv", "__pycache__"}


def _first_page(root: Path) -> str:
    """The page a person sees first, when this project is an app with pages. "" if it has none."""
    level, seen = [root], 0
    for _ in range(4):
        below = []
        for folder in level:
            try:
                inside = sorted(folder.iterdir())
            except OSError:
                continue
            seen += len(inside)
            if seen > 3000:
                return ""
            if page := next((f for f in inside if f.is_file() and _PAGE.fullmatch(f.name)), None):
                return page.relative_to(root).as_posix()
            below += [f for f in inside if f.is_dir() and f.name.lower() not in _NO_APP and not f.name.startswith(".")]
        level = below
    return ""


class Proof:
    """What was changed in this turn, and not tried since."""

    def __init__(self) -> None:
        self.finished = True
        self.tries = Tries()
        self.new_turn()

    def new_turn(self) -> None:
        if self.finished:                       # a turn that was stopped or broke off leaves its work to the next one
            self.unrun: list[str] = []
            self.unseen: list[str] = []
            self.wrong: list[str] = []          # what the last look at the page found
            self.edited = False
            self.behind = ""                    # code behind the pages of an app was changed, and no page was opened since: its first page
            self.served: list[str] = []
            self.broke = False                  # tests failed after a change, and the user was not asked
            self.ran_it = False                 # the project itself was run since the last change
        self.tries.new_turn()
        self.finished = False
        self.asked = False
        self.asked_wrong = False
        self.told = False
        self.asked_wish = False
        self.failing_now = ""                   # of the last tests that were run: what they said
        self.asked_open = False
        self.planned = False                    # the plan was written or changed in this turn
        self.last_tests: tuple[str, str] | None = None
        self.same_again = False
        self._read_slices: dict[str, int] = {}
        self._read_nudged: set[str] = set()
        self._read_nudge_text: str = ""

    def invalidate_tests(self) -> None:
        """Clear previous test comparison state when workspace files change."""
        self.last_tests = None

    def standing(self) -> dict | None:
        """The line under the answer: what the last tests said, and whether the code was changed since."""
        said = self.tries.standing(self.edited)
        if said is not None and self.tries.last is None and self.ran_it:
            said["text"] += ", but the project was run"
        return said

    def subsumed_read(self) -> str:
        """Nudge once when a file was read in 3+ tiny slices without editing it."""
        if not self._read_nudge_text:
            return ""
        msg, self._read_nudge_text = self._read_nudge_text, ""
        return msg

    def failing(self, can_ask: str) -> str:
        """Goes with the first failing tests after a change: this is where a wish gets lost."""
        if not self.broke or self.told:
            return ""
        self.told = True
        ask = (f"ask the user now with {can_ask}: name the test, say what they asked for, and let them choose" if can_ask else
               "do what the user asked for, leave the test as it is, and name it in your answer")
        return ("\n[swax: tests fail after your changes. Look at each one: is your change wrong, or does an older test expect the opposite of what the user asked for? "
                f"If your change is wrong, repair it. If the test contradicts the user's wish, don't take the wish out again to make the test pass, and don't change the test by yourself: {ask}.]")

    def again(self) -> str:
        """Goes with tests that were run a second time although nothing had changed."""
        if not self.same_again:
            return ""
        self.same_again = False
        return ("\n[swax: these tests ran before with the same result, and nothing was changed since. Running them again tells you nothing new: "
                "change something, look at one failure closely, or go on.]")

    def reviewed(self) -> None:
        """Somebody found something: what is repaired now has to be tried again."""
        self.asked = self.asked_wrong = self.asked_open = False

    def open_ends(self, todos: list[str]) -> str:
        """The last tests failed, or points of the plan are not done."""
        if self.asked_open or not self.edited:
            return ""
        say = []
        if self.failing_now:
            say.append(f"The last tests you ran after your changes failed:\n{self.failing_now}\nFind the cause and repair it, then run them again. "
                       "If they failed before you came, or can't pass here, name them in the first sentence of your answer: never write that all tests pass.")
        if self.planned and todos:
            say.append("These points of your plan are not done:\n" + "\n".join(f"- {t}" for t in todos[:8]) +
                       "\nDo them now. If one is done, mark it with write_todos. If one can't or need not be done, say which and why in your answer.")
        self.asked_open = bool(say)
        return "\n\n".join(say) + ("\n\nThen give your whole answer again." if say else "")

    def _tests(self, what: str, result: str, shown: str) -> None:
        explicit_pass = "[run_tests · PASS" in result
        failed = (not explicit_pass) and (bool(_FAILS.search(result)) or "[run_tests · FAIL" in result or "[run_tests · TIMEOUT" in result)
        if not failed and not explicit_pass and not _PASSES.search(result):
            return
        self.broke = self.broke or self.edited and failed
        self.tries.ran(shown, result, failed)
        lines = [x.strip()[:200] for x in result.splitlines() if _FAILS.search(x) or x.startswith(("E  ", "FAIL", "ERROR"))]
        self.failing_now = "\n".join(lines[:6]) or "(they failed)" if failed else ""
        now = (what, re.sub(r"\d+(?:\.\d+)? ?m?s\b|\d+\.\d+", "", self.failing_now))
        self.same_again, self.last_tests = now == self.last_tests, now

    def saw(self, tool: str, args: dict, result, root: Path) -> None:
        if tool in ("bash", "powershell", "bash_background", "write_file", "str_replace", "multi_edit", "delete_path", "move_path"):
            command = str(args.get("command") or args.get("script") or "")
            if not command:
                self.invalidate_tests()
            else:
                cmd_parts = [p.strip() for p in commands.parts(command) if p.strip()]
                has_redirect = ">" in command and not commands.plain(command)
                has_mutating_part = has_redirect or any(
                    not _READ_ONLY_SHELL.match(p) and not _TESTS.search(p)
                    for p in cmd_parts
                )
                if has_mutating_part:
                    self.invalidate_tests()          # something may have changed
        if not isinstance(result, str) or result.startswith(("Error", "[Permission denied", "[Guardrail blocked", "[Blocked by", "[Skipped")):
            return
        if tool == "read_file":
            raw_path = str(args.get("file_path") or args.get("path") or "")
            if raw_path:
                file_key = str(Path(root, raw_path).resolve())
                limit_val = args.get("limit")
                is_sliced = (limit_val is not None and int(limit_val) < 200) or (args.get("offset") is not None)
                if is_sliced:
                    cnt = self._read_slices.get(file_key, 0) + 1
                    self._read_slices[file_key] = cnt
                    if cnt >= 3 and file_key not in self._read_nudged:
                        self._read_nudged.add(file_key)
                        self._read_nudge_text = (
                            f"\n[swax: you read {Path(file_key).name} in {cnt} small slices without editing it. "
                            "Prefer one broader read_file (e.g. limit=300) or grep to save turns and tokens.]"
                        )
            return
        if tool in EDITS:
            file = Path(root, str(args.get(EDITS[tool], ""))).resolve()
            self._read_slices.pop(str(file), None)
            self._read_nudged.discard(str(file))
            kind, name = file.suffix.lower(), file.name
            if kind not in (".md", ".txt", ".rst") and ".agent" not in file.parts:
                self.tries.changed(name)
            if kind not in CODE or ".agent" in file.parts:
                return
            self.edited, self.ran_it = True, False
            if name not in self.unrun:
                self.unrun.append(name)
            if not self.behind and kind not in PAGES and not name.lower().startswith("test") and "tests" not in file.parts:
                self.behind = _first_page(Path(root).resolve())
                self.served = [name]
            elif self.behind and name not in self.served:
                self.served.append(name)
            if name not in self.unseen and (kind in PAGES or kind in (".js", ".mjs") and _in_a_page(file, Path(root).resolve())):
                self.unseen.append(name)
        elif tool in ("move_path", "delete_path"):
            self.tries.changed(Path(str(args.get("src") or args.get("path") or "a file")).name)
        elif tool == "open_page":
            tried = {*self.unseen, *(self.served if self.behind else [])}
            self.behind, self.unseen, self.unrun = "", [], [n for n in self.unrun if n not in tried]
            self.wrong = [x.strip()[:300] for x in result.split("\nIt shows:")[0].splitlines() if "⚠" in x or "-> FAILED" in x][:4]
        elif tool == "ask_user":
            self.broke = False                  # the user decides
        elif tool == "run_tests":
            self.unrun = []
            ran = re.search(r"\bcmd: (.+)", result)
            self._tests(repr(sorted(args.items(), key=str)), result, _short(ran[1]) if ran else "run_tests")
        elif tool == "write_todos":
            self.planned = True
        elif tool in ("bash_status", "bash_kill"):                      # long tests end in the background
            self.broke = self.broke or self.edited and bool(_FAILS.search(result))
            if _FAILS.search(result) or _PASSES.search(result):
                self.tries.ran("in the background", result, bool(_FAILS.search(result)))
        elif tool in ("bash", "powershell", "bash_background"):
            command = str(args.get("command") or args.get("script") or "")
            if any(p.strip() and not _LOOKS.match(p) for p in commands.parts(command)):
                self.unrun, self.ran_it = [], True
                if REWRITES.search(command):
                    self.tries.changed(" ".join(command.split())[:60])
                if tool != "bash_background":
                    if _TESTS.search(command):
                        self._tests(command, result, command)
                    else:
                        self.broke = self.broke or self.edited and bool(_FAILS.search(result))

    def question(self, tools) -> str:
        """What to tell the model that wants to finish, or ""."""
        if self.wrong and not self.asked_wrong and "open_page" in tools:
            self.asked_wrong = self.asked = True
            return ("The last time you opened the page, it did not work:\n" + "\n".join(f"- {x}" for x in self.wrong) + "\nMost likely the app is wrong, now and then the step was (another name, another format). "
                    "Look at what the page shows: is what you looked for there after all? Then go on. If not, find the cause in the code, repair it, and look again. If you are sure that it is meant to be so, or you can't repair it, say exactly that in your answer: "
                    "never write that it works or is complete.")
        wish = ""
        if self.broke and tools and not self.asked_wish:
            self.asked_wish = True
            wish = ("At some moment of this turn tests failed after your changes; they may pass by now. Before you finish, read the user's message again, point by point, and compare it with the code as it is now. "
                    "Did you leave out, weaken or take back something they asked for, so that a test passes? Then "
                    + ("ask them now with ask_user which of the two holds, and do what they answer. " if "ask_user" in tools else "build what the user asked for, and name the test that contradicts it. ")
                    + "If every point is there, give your answer again. If one is not, say so in its first sentence: never write that the work is complete.")
        if self.asked:
            return wish
        say = []
        if self.unseen and "open_page" in tools and browser.find_browser():
            say.append(f"You changed what a person sees ({_names(self.unseen)}), and since then the page was not opened. Tests of the server don't show a button that does "
                       "nothing. Start the app on a free port with test data (not the user's own data), open it with open_page, press every button you added or changed and fill in "
                       "every form, once with good and once with wrong values. Repair what does not work, look again, and stop the server you started.")
        elif self.behind and "open_page" in tools and browser.find_browser():
            say.append(f"You changed the code behind an app with pages ({_names(self.served)}; its first page is {self.behind}), and since then no page was opened. Tests and a server that starts don't show whether a person can use it. "
                       "Start it on a free port with test data (not the user's own data), open its first page with open_page, and do there what the user spoke about, from the login on. "
                       "Repair what does not work, look again, and stop the server you started.")
        elif self.unrun and ({"bash", "powershell", "run_tests"} & set(tools)):
            say.append(f"You changed code ({_names(self.unrun)}), and since then nothing was run. Run its tests, or the program itself, and repair what fails.")
        if not say:
            return wish
        self.asked = True
        return (wish + "\n\n" if wish else "") + say[0] + (" If the user asked you not to, or it is not possible here, don't: say in one sentence what was not tried. "
                         "Then give your answer again, with what you tried and what came out.")


def _short(command: str) -> str:
    """Without the folder of the program: "pytest tests/a.py", not "C:\\...\\python.exe -m pytest tests/a.py"."""
    return re.sub(r"""^(?:"[^"]*"|'[^']*'|\S*python[\w.]*(?:\.exe)?)\s+-m\s+""", "", command.strip())


def _names(names: list[str]) -> str:
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
