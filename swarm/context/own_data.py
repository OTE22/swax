"""The databases that were in the project before the turn. Trying an app can write into them, and they may be the user's real data.

Before the first command of a turn a copy is kept in the scratch folder. After each one the tables are compared with it: the model
hears at once what has changed, and once more before it finishes.
"""

from __future__ import annotations

import os
import sqlite3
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


class OwnData:
    def __init__(self) -> None:
        self.finished = True
        self.new_turn()

    def new_turn(self) -> None:
        self._asked = False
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

    @staticmethod
    def _lost(what) -> bool:
        return any(FEWER in w or "is gone" in w for w in what)

    @staticmethod
    def _line(root: Path, path: Path, copy: Path, what: str) -> str:
        def short(p: Path) -> str:
            return p.relative_to(root).as_posix() if p.is_relative_to(root) else str(p)
        return f"{short(path)} has changed since this turn began ({what}). A copy from before is {short(copy)}."
