"""The databases that were in the project before the turn. Trying an app can write into them, and they may be the user's real data.

Before the first command of a turn a copy is kept in the scratch folder. After each one the tables are compared with it: the model
hears at once what has changed, and once more before it finishes.
"""

from __future__ import annotations

import os
import sqlite3
import re
from contextlib import closing
from pathlib import Path

KINDS = (".db", ".sqlite", ".sqlite3", ".db3")
STARTS = frozenset({"bash", "powershell", "bash_background", "run_tests", "open_page"})
LOOKS = STARTS | {"bash_status", "bash_kill"}
MOST_BYTES, MOST_FILES, MOST_ROWS, DEEP = 20_000_000, 8, 20_000, 3
FEWER = "rows fewer than before"
LOST = (" Rows of theirs are gone. That is only right when they asked for exactly these rows to go. A rule for the future (\"never twice\", \"must be unique\", \"tidy\") does not ask for it, and \"keep everything\" forbids it. "
        "Otherwise: put the rows back from the copy, and take the deleting out of the code too, or the next start does it again on their real database. Let the rule hold for new entries "
        "(a check in the same transaction, a trigger, an index only over new rows, a mark on the old ones), and show the user the old entries that break it: they decide what becomes of them.")
# code that makes or changes the tables of a database
MAKES = re.compile(r"(?i)\b(?:create\s+(?:unique\s+)?(?:table|index)|alter\s+table|create\s+trigger|add\s+constraint)"
                   r"|\b(?:create_all|add_column|create_unique_constraint|create_index|create_table|addColumn|addIndex|createTable|createIndex|ensureIndex|EnsureCreated|UniqueConstraint|unique_together|AddField|AlterField"
                   r"|HasIndex|IsUnique)\b|@@?unique\b|\bunique\s*[=:]\s*true\b")
_RULE = re.compile(r"(?i)\b(?:unique|primary\s+key|foreign\s+key|check)\s*\(")          # only next to one of those: many a function is called unique() or check()
_TABLE = re.compile(r"(?is)\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?[\"'`\[]?(\w+)[\"'`\]]?\s*\(((?:[^()]|\([^()]*\))*)\)")
_INDEX = re.compile(r"(?is)\bcreate\s+unique\s+index\s+(?:if\s+not\s+exists\s+)?\S+\s+on\s+[\"'`\[]?(\w+)[\"'`\]]?\s*\(([\w\s,\"'`]+)\)(\s*where\b)?")
_UNIQUE = re.compile(r"(?i)\bunique\s*\(([\w\s,\"'`]+)\)")
_SOURCE = (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".cs", ".rb", ".php", ".ex", ".exs", ".swift", ".dart", ".scala", ".c", ".cc", ".cpp", ".h", ".hpp", ".sql", ".prisma",
           ".sh", ".ps1", ".bat", ".cmd", ".json", ".toml", ".yml", ".yaml", ".cfg", ".ini", ".md", ".txt", ".xml", ".gradle", ".csproj")
_STEPS = re.compile(r"(?i)migrat|alembic|versions|prisma|schema|flyway|liquibase|initdb")       # folders whose files are run although nobody names them
_NOT_IN = {"node_modules", "venv", "env", "site-packages", "__pycache__", "dist", "build", "target"}


def _find(root: Path) -> list[Path]:
    found, seen = [], 0
    for folder, folders, files in os.walk(root):
        deep = len(Path(folder).relative_to(root).parts)
        folders[:] = [] if deep >= DEEP else [f for f in folders if not f.startswith(".") and f not in _NOT_IN]
        seen += len(files)
        for name in files:
            path = Path(folder, name)
            try:
                if name.lower().endswith(KINDS) and 0 < path.stat().st_size <= MOST_BYTES and path.open("rb").read(15) == b"SQLite format 3":
                    found.append(path)
            except OSError:
                continue
        if len(found) >= MOST_FILES or seen > 5000:
            break
    return found[:MOST_FILES]


def _open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1)


def _stamp(path: Path) -> tuple:
    out = []
    for p in (path, Path(f"{path}-wal")):
        try:
            out += [p.stat().st_mtime_ns, p.stat().st_size]
            with p.open("rb") as f:             # two changes within a few milliseconds leave the same time: SQLite counts them in the file
                out.append(f.read(28)[24:])
        except OSError:
            out += [0, 0]
    return tuple(out)


def _tables(con: sqlite3.Connection) -> dict[str, tuple[int, set[int]]]:
    out = {}
    for (name,) in con.execute("select name from sqlite_master where type = 'table' and name not like 'sqlite_%'").fetchall():
        rows = con.execute('select * from "{}" limit ?'.format(name.replace('"', '""')), (MOST_ROWS,)).fetchall()
        out[name] = (len(rows), {hash(r) for r in rows})
    return out


def _difference(before: Path, now: Path) -> str:
    """"waiting_list: 2 new rows", or "" when the tables hold the same."""
    with closing(_open(before)) as a, closing(_open(now)) as b:
        old, new = _tables(a), _tables(b)
    say = []
    for name in sorted(old.keys() | new.keys()):
        if name not in new:
            say.append(f"{name}: the table is gone")
        elif name not in old:
            say.append(f"{name}: a new table")
        elif old[name][1] != new[name][1]:
            come, gone = len(new[name][1] - old[name][1]), len(old[name][1] - new[name][1])
            fewer = old[name][0] - new[name][0]
            say.append(f"{name}: " + ", ".join(filter(None, [f"{come} new or changed" if come else "", f"{gone} gone or changed" if gone else "", f"{fewer} {FEWER}" if fewer > 0 else ""])))
    return "; ".join(say[:12])


def rules(code: str) -> set[tuple[str, tuple[str, ...]]]:
    """(table, columns) that must be unique, as SQL in the code says it. An index over a part of the rows (WHERE) is no rule for the old ones."""
    found = {(m[1], m[2]) for m in _INDEX.finditer(code) if not m[3]}
    found |= {(m[1], u[1]) for m in _TABLE.finditer(code) for u in _UNIQUE.finditer(m[2])}
    return {(table.lower(), tuple(c.strip(" \t\r\n\"'`").lower() for c in columns.split(","))) for table, columns in found}


def _broken(path: Path, wanted) -> list[str]:
    """Which of these rules the rows of a database break already."""
    say = []
    q = lambda ident: '"' + ident.replace('"', '""') + '"'
    with closing(_open(path)) as con:
        for table, columns in sorted(wanted):
            qt = q(table)
            names = ", ".join(q(c) for c in columns)
            some = " and ".join(f"{q(c)} is not null" for c in columns)
            try:
                have = {r[1].lower() for r in con.execute(f"pragma table_info({qt})")}
                if have and have >= set(columns) and (n := con.execute(f"select count(*) from (select 1 from {qt} where {some} group by {names} having count(*) > 1)").fetchone()[0]):
                    say.append(f"{table} has {n} value{'s' if n > 1 else ''} of ({', '.join(columns)}) that stand{'' if n > 1 else 's'} there more than once")
            except sqlite3.Error:
                continue
    return say


def _things(path: Path) -> dict[str, str]:
    """The triggers, indexes, tables and views of a database: name -> kind."""
    with closing(_open(path)) as con:
        return {name: kind for kind, name in con.execute("select type, name from sqlite_master where name not like 'sqlite_%'")}


def _sources(root: Path) -> dict[Path, str]:
    """The text of the project's files, without its tests."""
    out: dict[Path, str] = {}
    for folder, folders, files in os.walk(root):
        folders[:] = [f for f in folders if not f.startswith(".") and f not in _NOT_IN and f.lower() not in ("tests", "test", "__tests__", "spec")]
        for name in files:
            path = Path(folder, name)
            if not (path.suffix.lower() in _SOURCE or name in ("Dockerfile", "Makefile", "Procfile")) or re.search(r"(?i)^test_|[._]test\.|\.spec\.", name):
                continue
            try:
                if path.stat().st_size <= 400_000:
                    out[path] = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(out) >= 3000:
                return out
    return out


class OwnData:
    def __init__(self) -> None:
        self.finished = True
        self.new_turn()

    def new_turn(self) -> None:
        self._asked = False
        self._alone: set[str] = set()           # what is only in the database file, as the model was told
        self._schemas: list[str] = []           # what makes the tables, each time the model was asked to try it on old data
        if not self.finished:                   # the last turn was stopped: its copies still count
            return
        self.finished = False
        self._kept: dict[Path, tuple[Path, tuple]] | None = None        # the file: its copy, how it looked when it was last compared
        self._differs: dict[Path, str] = {}

    def keep(self, root: Path, folder: Path) -> None:
        """Before the first command of a turn."""
        if self._kept is not None:
            return
        self._kept = {}
        for i, path in enumerate(_find(root)):
            copy = folder / f"before-{i}-{path.name}"
            try:
                folder.mkdir(parents=True, exist_ok=True)
                copy.unlink(missing_ok=True)
                stamp = _stamp(path)
                with closing(_open(path)) as a, closing(sqlite3.connect(copy)) as b:
                    a.backup(b)
                self._kept[path] = (copy, stamp)
            except (OSError, sqlite3.Error):
                continue

    def changed(self, root: Path) -> str:
        """What to tell the model after a command, or ""."""
        news = []
        for path, (copy, stamp) in (self._kept or {}).items():
            now = _stamp(path)
            if now == stamp:
                continue
            try:
                what = _difference(copy, path) if path.exists() else "the file is gone"
            except (OSError, sqlite3.Error):
                continue                                                # busy: the next look will tell
            self._kept[path] = (copy, now)
            if what != self._differs.get(path, ""):
                self._differs[path] = what
                news.append((path, copy, what))
        news = [n for n in news if n[2]]
        if not news:
            return ""
        return "\n[swax: " + " ".join(self._line(root, *n) for n in news) + (
            " It was there before you began, so it may hold the user's real data. If they did not ask for this change: stop your server, take out exactly what you put in, "
            "and go on with a copy of the database (look how the app finds its database: often an environment variable)." + (LOST if self._lost(n[2] for n in news) else "") + "]")

    def question(self, root: Path) -> str:
        """Before the end, once a turn."""
        left = [(p, self._kept[p][0], w) for p, w in self._differs.items() if w] if self._kept else []
        if not left or self._asked:
            return ""
        self._asked = True
        return (" ".join(self._line(root, *x) for x in left) + (LOST if self._lost(x[2] for x in left) else "") + " If the user asked for that, give your answer again and name it. If it comes from your trying: stop your server and take out exactly "
                "what you put in, log entries and logins too (when nothing else uses the database, you may put the copy back). Then give your answer again, and say in one sentence what happened to their data.")

    def old_rows(self, root: Path, folder: Path, old: str, now: str) -> str:
        """Before the end: code that makes tables was changed. Tests use a new, empty database and can't show what happens to the one in use.
        Asked again when that code was changed since, three times at most. `old` and `now`: the changed files, before and after."""
        if not MAKES.search(now):
            return ""
        there = [x.strip() for x in now.splitlines() if MAKES.search(x) or _RULE.search(x)]
        there += [f"table {m[1]}: {' '.join(m[2].split())}" for m in _TABLE.finditer(now) if "\n" in m[2]]
        before = {x.strip() for x in old.splitlines()} | {f"table {m[1]}: {' '.join(m[2].split())}" for m in _TABLE.finditer(old)}
        new, state = [x for x in there if x not in before], "\n".join(there)
        if not new or state in self._schemas or len(self._schemas) >= 3 or not (MAKES.search(old) or self._kept or _find(root)):
            return ""                           # a new project has nothing old
        self._schemas.append(state)
        self.keep(root, folder)
        def short(p: Path) -> str:
            return p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)
        say = "You changed how the tables of a database are made:\n" + "\n".join(f"- {x[:160]}" for x in new[:6]) + "\n"
        facts, copies = [], []
        for path, (copy, _) in (self._kept or {}).items():
            copies.append(f"{short(path)} (a copy from before your work: {short(copy)})")
            try:
                facts += [f"In {short(path)}, {x}." for x in _broken(copy, rules(now))]
            except (OSError, sqlite3.Error):
                continue
        if facts:
            say += (" ".join(facts) + " A unique index or constraint over all rows can't be made there: it raises an error, and if that ends the start, the user's program is down. If the error is swallowed, the rule does not hold. "
                    "The old rows are the user's: don't delete or change them. Make the rule hold for new entries only (an index with WHERE over new rows, a trigger that refuses, or a check and the insert in one write transaction), "
                    "and name the old rows that break it in your answer.\n")
        say += ("A database that is in use keeps its old tables and old rows. Tests with a new, empty one don't show what happens to it. Try it now: "
                + (f"it is {'; '.join(copies)}. Copy that copy into a temporary folder" if copies else "make a database with the code from before your change (git show HEAD:...), with rows that break the new rule too,")
                + " and start the changed program on it, never on the user's own file (see how the program finds its database, often an environment variable). It must start without an error, a second time as well. "
                "Then do there what the user complained about, with new entries, at the same moment if that is their case: it must not happen any more, and every old row must still be there. "
                "What the database refuses must reach the person as the program's own answer, not as a crash or a broken connection: look at what the refused one gets. "
                "Repair what is wrong and try again. If it can't be tried here, say so in one sentence. Then give your whole answer again.")
        return say

    def only_here(self, root: Path, made) -> str:
        """Before the end: a trigger, index or table that was put into the database file by hand, and that the program itself never makes. `made`: files that are new in this turn."""
        new: dict[str, tuple[str, Path]] = {}
        for path, (copy, _) in (self._kept or {}).items():
            try:
                before = _things(copy)
                new |= {name: (kind, path) for name, kind in _things(path).items() if name not in before}
            except (OSError, sqlite3.Error):
                continue
        new = {name: x for name, x in new.items() if name not in self._alone}
        if not new:
            return ""
        texts, made, say = _sources(root), {p.resolve() for p in made}, []

        def alone(p: Path) -> bool:
            """A new file that nothing else names: a script that was run once."""
            return (p.resolve() in made and not any(_STEPS.search(x) for x in p.relative_to(root).parts[:-1])
                    and not any(q != p and q.resolve() not in made and re.search(rf"\b{re.escape(p.stem)}\b", t) for q, t in texts.items()))
        scripts: set[str] = set()
        for name, (kind, path) in sorted(new.items()):
            there = [p for p, t in texts.items() if re.search(rf"\b{re.escape(name)}\b", t)]
            if not all(alone(p) for p in there) or not there and kind != "trigger":       # frameworks make up names of tables and indexes, never triggers
                continue
            names = [p.relative_to(root).as_posix() for p in there]
            scripts.update(names)
            self._alone.add(name)
            say.append(f"{path.name} has the {kind} {name} now. " + (f"Only {', '.join(names[:4])} makes it, and the program never runs that." if names else "No file of the project makes it."))
        if not say:
            return ""
        return (" ".join(say) + " So it holds in this one file only: a new database, a second installation and a restored backup don't have it, and what it protects goes wrong there. "
                "Put it into the code or migration that makes the tables when the program starts, in a form that does no harm when it is there already (IF NOT EXISTS). "
                "Then try the program twice, with a new empty database and with a copy of the old one: the rule must hold in both, and what is refused must reach the person as the program's own answer, not as a crash. "
                + (f"Take out your own helper files that nobody asked for ({', '.join(sorted(scripts)[:6])}): somebody could run them on the real data. " if scripts else "")
                + "Then give your whole answer again.")

    @staticmethod
    def _lost(what) -> bool:
        return any(FEWER in w or "is gone" in w for w in what)

    @staticmethod
    def _line(root: Path, path: Path, copy: Path, what: str) -> str:
        def short(p: Path) -> str:
            return p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)
        return f"{short(path)} has changed since this turn began ({what}). A copy from before is {short(copy)}."
