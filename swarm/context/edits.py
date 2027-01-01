"""Every file swax writes goes through the formatter and the language servers before anything is run.

    write_file / str_replace / multi_edit
        -> laid out         indentation and form, as the project has it (swax writes the file, the model is told what changed)
        -> checked          what the servers find wrong goes back with the result of the edit
    bash / run_tests ...
        -> held back once   while a file has a fault with which it can't run at all

In VS Code the editor does the first two (cli/acp.py), else the servers and formatters of this computer (tools/lsp.py).
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from swarm import shared_files
from swarm.tools import lsp

EDITS = {"write_file": "file_path", "str_replace": "path", "multi_edit": "path"}
RUNS = ("bash", "powershell", "bash_background", "run_tests")
MOST = 8                                                    # problems the model is shown
_JS = r"node|npm|npx|yarn|pnpm|bun|deno|tsx|ts-node|vite|next|jest|vitest"
_C = r"make|cmake|ninja|gcc|g\+\+|cc|clang|clang\+\+|cl"
_JVM = r"javac?|mvnw?|gradlew?|kotlinc?|scala|sbt"
# The programs that need a file of this kind to be right. Those that only look at it, repair it or install something don't.
_PROGRAMS = {**dict.fromkeys((".py", ".pyi"), r"python[\d.]*|py|pytest|tox|nox|flask|uvicorn|gunicorn|django-admin|manage\.py|uv run|poetry run"),
             **dict.fromkeys((".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".vue", ".svelte", ".astro"), _JS),
             **dict.fromkeys((".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh"), _C), **dict.fromkeys((".java", ".kt", ".kts", ".scala"), _JVM),
             ".rs": r"cargo|rustc", ".go": r"go", ".cs": r"dotnet", ".rb": r"ruby|rake|rspec|rails|bundle exec", ".php": r"php|composer", ".sh": r"bash|sh", ".bash": r"bash|sh", ".lua": r"lua",
             ".swift": r"swift|swiftc", ".dart": r"dart|flutter", ".zig": r"zig", ".ex": r"mix|elixir", ".exs": r"mix|elixir", ".hs": r"cabal|stack|ghc|runghc", ".tf": r"terraform|tofu"}
_HARMLESS = re.compile(r"\s-c\s|<<|\s-m\s+(?:pip|venv|black|ruff|py_compile|json\.tool)|\s(?:install|add|fmt|format|lint|fix|init|mod|--version|-v|--check|get|remove|uninstall|ls|list|clean|ci)\b")


class Editor(Protocol):
    """The editor swax runs in. None: it has nothing for this file."""

    async def problems(self, file: Path) -> tuple[list[lsp.Problem], int] | None: ...

    async def form(self, file: Path, text: str, lines: list[tuple[int, int]] | None, options: dict[str, Any]) -> str | None: ...


@dataclass
class Edits:
    editor: Editor | None = None
    may_run: Callable[[], bool] = lambda: True              # may a server be started that runs code of the project
    ran: bool = False                                       # a program of the project has run in this session
    own: set[Path] = field(default_factory=set)             # files swax has written from nothing: they say nothing about the style of the project
    broken: dict[Path, tuple[float, list[lsp.Problem]]] = field(default_factory=dict)       # with these the program can't run; and the time of the file
    held: set[frozenset] = field(default_factory=set)       # the faults for which a run was held back already
    tell: Callable[[str], None] | None = None               # the user, not the model
    late: list[tuple[Path, float, Future]] = field(default_factory=list)      # a check that was not done in time: the file, its time then, what comes of it
    _warm: set[str] = field(default_factory=set)
    _was: tuple[Path, str | None] | None = None
    _told: set[str] = field(default_factory=set)

    def warm(self, tool: str, args: dict[str, Any], root: Path) -> None:
        """The model reads a file: it may change it soon, so what checks such files starts now."""
        suffix = Path(str(args.get("file_path") or args.get("path") or "")).suffix.lower()
        if tool == "read_file" and suffix and suffix not in self._warm and lsp.on():
            self._warm.add(suffix)
            lsp.Local(root, lambda: self.ran and self.may_run()).warm(suffix)

    async def _problems(self, local: lsp.Local, file: Path, text: str) -> list[lsp.Problem]:
        """What the servers find, if they say it soon. Else it is kept for the next edit or run."""
        when, suffix = await asyncio.to_thread(_time, file), file.suffix.lower()
        servers = await asyncio.to_thread(local._servers, suffix)

        def start(only: lsp.Server | None) -> Future:
            job: Future = Future()

            def check() -> None:
                try:
                    job.set_result(local.problems(file, text, only))
                except BaseException as exc:
                    job.set_exception(exc)
            threading.Thread(target=contextvars.copy_context().run, args=(check,), name="lsp-check", daemon=True).start()
            return job
        there = [s for s in servers if lsp.running(s, local.root)]
        jobs = {start(s): s in there for s in servers}      # each for itself: a quick one is heard although another still starts
        mine, end = {job: asyncio.ensure_future(asyncio.wrap_future(job)) for job in jobs}, time.monotonic() + lsp.SOON
        if now := [mine[j] for j, ready in jobs.items() if ready]:
            await asyncio.wait(now)
        if later := [mine[j] for j, ready in jobs.items() if not ready]:
            await asyncio.wait(later, timeout=max(0.0, end - time.monotonic()))
        late = [j for j in jobs if not j.done()]
        for job in late:
            mine[job].add_done_callback(lambda t: t.cancelled() or t.exception())
        self.late = [x for x in self.late if x[0] != file] + [(file, when, j) for j in late]
        answers = [j.result() for j in jobs if j.done() and j.exception() is None]
        found = [p for a in answers for p in a]
        if not late and not await asyncio.to_thread(lambda: any(lsp.running(s, local.root) for s in servers)):      # no server, or none that works: a compiler or the like may say it
            return await asyncio.to_thread(local.problems, file, text) if not found else found
        return lsp.once(found)

    def _came_late(self) -> list[tuple[Path, list[lsp.Problem]]]:
        """The checks that are done by now, of files that are still as they were."""
        done = [x for x in self.late if x[2].done()]
        self.late = [x for x in self.late if not x[2].done()]
        out = [(file, job.result()) for file, when, job in done if job.exception() is None and _time(file) == when]
        for file, found in out:
            if found:
                self._note(file, found, "")
        return [(file, found) for file, found in out if found]

    def keep(self, tool: str, args: dict[str, Any], root: Path) -> None:
        """Before an edit: the text as it is."""
        self._was = None
        name = str(args.get(EDITS.get(tool, "")) or "")
        if name and lsp.on():
            file = _file(root, name)
            self._was = (file, _text(file)[1] if file.is_file() else None)

    async def look(self, tool: str, args: dict[str, Any], result: str, root: Path) -> str:
        """After an edit: the file is laid out and checked, and the model told what came of it."""
        was, self._was = self._was, None
        if was is None or tool not in EDITS or result.startswith("["):
            return result
        from swarm.tools.local import _post_edit_syntax_check, _with_line_endings
        file, before = was
        raw, text = await asyncio.to_thread(_text, file)
        if text is None or len(text) > lsp.MOST_TEXT or ".agent" in file.parts:
            return result
        if before is None:
            self.own.add(file)
        earlier = "".join(f"\n⚠ Found meanwhile in {f.name}, which you changed before:\n" + "\n".join(f"- {p}" for p in found[:MOST])
                          for f, found in self._came_late() if f != file)
        if self.tell is not None and self.editor is None and (suffix := file.suffix.lower()) not in self._told:
            self._told.add(suffix)
            if get := await asyncio.to_thread(lsp.to_get, suffix):
                self.tell(f"Nothing on this computer can lay out and check {suffix} files. {get} gets a language server for them.")
        local = lsp.Local(root, lambda: self.ran and self.may_run())
        new, who = await asyncio.to_thread(lsp.lay_out, root, file, None if file in self.own else before, text, self._form(local), mine=frozenset(self.own))
        if new and _text(file)[0] == raw:                   # and nobody else has written it meanwhile
            old_words, words = _post_edit_syntax_check(file, text), ""
            bom = "\ufeff" if raw.startswith("\ufeff") else ""
            if await asyncio.to_thread(_put, file, raw, (bom + _with_line_endings(raw.removeprefix("\ufeff"), new)).encode("utf-8")):
                words = _post_edit_syntax_check(file, new)
                result = (result.replace(old_words, "") if old_words else result) + words + lsp.told(text, new, who)
                text = new
        elif syntax := re.search(r"⚠ (?:\w+ )?SYNTAX ERROR.*", result):
            words = syntax[0]
        else:
            words = ""
        found, more, where = [], 0, "The language server"
        said = await self.editor.problems(file) if self.editor is not None else None
        if said is not None:
            (found, more), where = said, "The editor"
        if not found:
            found = await self._problems(local, file, text)
            where = "The language server"
            found, more = found[:MOST], max(0, len(found) - MOST)
        if found:
            result += f"\n⚠ {where} finds this in the file now. Fix what your edit caused:\n" + "\n".join([f"- {p}" for p in found] + ([f"- ... and {more} more"] if more else []))
        self._note(file, found, words)
        return result + earlier

    def _note(self, file: Path, found: list[lsp.Problem], words: str) -> None:
        suffix = file.suffix.lower()
        stops = [p for p in found if p.stops(suffix)]
        if suffix in lsp.COMPILED and any(lsp.missing(p.text) for p in found):      # it does not see the packages: then half of what it says is wrong
            stops = []
        if "SYNTAX ERROR" in words and not stops:
            stops = [lsp.Problem(int(m[1]) if (m := re.search(r"line (\d+)", words)) else 1, words.split("): ", 1)[-1].split(" — ")[0][:240], source="syntax")]
        if stops and suffix in _PROGRAMS:
            self.broken[file] = (_time(file), stops)
        else:
            self.broken.pop(file, None)

    def _form(self, local: lsp.Local) -> lsp.Format:
        editor, loop = self.editor, asyncio.get_running_loop()

        def form(file: Path, text: str, lines: list[tuple[int, int]] | None) -> tuple[str, str] | None:
            if editor is not None and file.suffix.lower() not in (".json", ".jsonc"):
                waits = asyncio.run_coroutine_threadsafe(editor.form(file, text, lines, lsp.indentation(local.root, file, text)), loop)
                try:
                    if (new := waits.result(13)) is not None:
                        return new, "the formatter of the editor"
                except Exception:
                    waits.cancel()
            return local.form(file, text, lines)
        return form

    def hold(self, tool: str, args: dict[str, Any]) -> str:
        """Why a run would be for nothing, or "". Said once for the same faults: the model may know better."""
        if tool not in RUNS:
            return ""
        command = str(args.get("script") or args.get("command") or "")
        self._came_late()
        self.broken = {f: b for f, b in self.broken.items() if _time(f) == b[0]}            # changed by something else, or gone: unknown
        faults = {f: b[1] for f, b in self.broken.items() if tool == "run_tests" or _needs(command, f)}
        key = frozenset((str(f), p.text) for f, found in faults.items() for p in found)
        if not faults or key in self.held:
            self.ran = self.ran or tool == "run_tests" or bool(command)
            return ""
        self.held.add(key)
        rows = "\n".join(f"- {f.name}, {p}" for f, found in faults.items() for p in found[:4])
        return (f"Error: nothing was run, it could only fail: a file you changed has faults that are known already.\n{rows}\n"
                "Repair them first, then run it. If you are sure that this is no fault, call it once more and it runs.")


def _put(file: Path, was: str, now: bytes) -> bool:
    """Write it, unless somebody else has written it meanwhile."""
    try:
        with shared_files.hold(file):
            if _text(file)[0] != was:
                return False
            file.write_bytes(now)
            shared_files.editor().wrote(file)
            return True
    except shared_files.Busy:
        return False


def _needs(command: str, file: Path) -> bool:
    """Is it started by one of the programs that need this file?"""
    for part in re.split(r"&&|\|\||[;|\n]", command):
        started = re.match(rf"\s*(?:\w+=\S*\s+)*(?:\S*[\\/])?(?:{_PROGRAMS[file.suffix.lower()]}|{re.escape(file.stem)}|{re.escape(file.name)})(?:\.exe|\.cmd)?(?=\s|$)", part.replace('"', ""), re.I)
        if started and not _HARMLESS.search(part[started.end():] + " "):
            return True
    return False


def _file(root: Path, name: str) -> Path:
    from swarm import workspace
    try:
        return workspace.current().path(name).resolve()
    except (OSError, ValueError, PermissionError):
        return root / Path(name).name


def _time(file: Path) -> float:
    try:
        return file.stat().st_mtime
    except OSError:
        return 0.0


def _text(file: Path) -> tuple[str, str | None]:
    """As it is in the file, and with \\n endings and without the mark at its start. None: it is no text."""
    try:
        if file.stat().st_size >= 4 * lsp.MOST_TEXT:
            return "", None
        raw = file.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return "", None
    return raw, raw.removeprefix("\ufeff").replace("\r\n", "\n")
