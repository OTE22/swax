"""The files of a person: papers, lists, notes, pictures. Nobody can make them again, so none is lost by tidying up.

Seen in a scenario: "This folder is a mess. Tidy it up", and a signed contract, a list of customers and the notes were deleted.
Before the first command of a turn it is written down which of them are there, and what git does not have is copied to the scratch folder.
When one is gone, the model hears it at once, and once more before it finishes. A file that was only moved is not gone.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from swarm.context import own_data
from swarm.security import own_git

PAPERS = frozenset(""".txt .md .rst .rtf .csv .tsv .xls .xlsx .xlsm .ods .doc .docx .odt .ppt .pptx .odp .pdf .epub .png .jpg .jpeg .gif .webp .heic .svg .psd .ai .fig .sketch .drawio
.mp3 .wav .m4a .ogg .mp4 .mov .mkv .zip .7z .rar .gz .bak .sql .dump .json .jsonl .xml .yaml .yml .ini .toml .cfg .conf .ipynb .parquet .eml .msg .ics .vcf .kdbx""".split())
SECRETS = (".env", ".pem", ".key", ".p12", ".pfx", ".kdbx")            # looked after, never copied
STARTS = own_data.STARTS | {"delete_path", "move_path"}
LOOKS = own_data.LOOKS | {"delete_path", "move_path"}
_NO = re.compile(r"(?i)\W*(?:no|not|none|non|nein|nicht|ne|don['’]?t|do not|never|keep|leave|skip|cancel|stop|wait|i don|لا|ليس)(?!\w)")
_KEEPS = re.compile(r"(?i)\b(?:keep|leave|restore|put back)\b")
_A_FILE = re.compile(r"\w\.\w{1,8}(?!\w)")
MOST_FILES, MOST_SEEN, MOST_BYTES, ALL_BYTES, DEEP = 600, 8000, 10_000_000, 60_000_000, 5
_NOT_IN = own_data._NOT_IN | {"coverage", "htmlcov", "out", "bin", "obj", "tmp", "temp", "logs", "vendor", "bower_components", "test-results"}


def _find(root: Path) -> dict[Path, int]:
    """Each file of a person, and its size."""
    found, seen = {}, 0
    for folder, folders, files in os.walk(root):
        deep = len(Path(folder).relative_to(root).parts)
        folders[:] = [] if deep >= DEEP else sorted(f for f in folders if not f.startswith(".") and f.lower() not in _NOT_IN)
        seen += len(files)
        for name in sorted(files):
            if Path(name).suffix.lower() in PAPERS or name.lower().endswith(SECRETS) or name.lower().startswith(".env"):
                try:
                    if size := Path(folder, name).stat().st_size:
                        found[Path(folder, name)] = size
                except OSError:
                    continue
        if len(found) >= MOST_FILES or seen > MOST_SEEN:
            break
    return found


def _in_git(root: Path) -> tuple[str, set[Path]]:
    """The last commit, and the files it has exactly as they are now."""
    def ask(*args: str) -> list[str]:
        r = subprocess.run(own_git.argv(root, "-c", "core.fsmonitor=false", *args), cwd=root, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                           check=True, **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        return [x for x in r.stdout.decode("utf-8", "replace").split("\0") if x]
    try:
        commit = ask("rev-parse", "--short=12", "HEAD")[0].strip()
        have = {*ask("ls-files", "-z")} - {*ask("ls-files", "-z", "-m")} - {*ask("diff", "--cached", "--name-only", "--relative", "-z")}
        return commit, {root / x for x in have}
    except (OSError, subprocess.SubprocessError, IndexError):       # no git, or no commit yet
        return "", set()


class OwnFiles:
    def __init__(self) -> None:
        self.finished = True
        self.new_turn()

    def new_turn(self) -> None:
        self._asked = False
        if not self.finished:                   # the last turn was stopped: what it lost is still lost
            return
        self.finished = False
        self._had: dict[Path, tuple[int, str]] | None = None            # the file: its size, how to get it back
        self._told: set[Path] = set()
        self._answers = ""

    def answered(self, question: str, answer: str) -> None:
        """The user was asked in the middle of the turn. What they answer they have said, and with a "yes" also what was asked."""
        if not _NO.match(answer):
            self._answers += f"\n{answer}" if _A_FILE.search(answer) or _KEEPS.search(question) else f"\n{question}\n{answer}"

    def keep(self, root: Path, folder: Path) -> None:
        """Before the first command of a turn."""
        if self._had is not None:
            return
        self._had, left = {}, ALL_BYTES
        found = _find(root)
        commit, safe = _in_git(root) if found else ("", set())
        for path, size in found.items():
            name = path.relative_to(root)
            back = f"git restore --source={commit} -- \"{name.as_posix()}\"" if path in safe else ""
            if not back and size <= min(MOST_BYTES, left) and not (path.name.lower().endswith(SECRETS) or path.name.lower().startswith(".env")):
                copy = folder / "before" / name
                try:
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, copy)
                    left -= size
                    back = f"a copy is {copy.relative_to(root).as_posix() if copy.is_relative_to(root) else copy}"
                except OSError:
                    pass
            self._had[path] = (size, back)

    def _gone(self, root: Path, wishes: str) -> list[Path]:
        """What is neither there nor somewhere else, and was not named by the user."""
        gone = [p for p in self._had or {} if not p.exists()]
        if not gone:
            return []
        now = {(p.suffix.lower(), size) for p, size in _find(root).items() if p not in self._had}
        words = (wishes + self._answers).lower()
        return [p for p in gone if (p.suffix.lower(), self._had[p][0]) not in now and p.name.lower() not in words]

    def _list(self, root: Path, files: list[Path]) -> str:
        lines = [f"- {p.relative_to(root).as_posix()} ({self._had[p][1] or 'there is NO copy'})" for p in files[:15]]
        return "\n".join(lines) + (f"\n- and {len(files) - 15} more" if len(files) > 15 else "")

    def changed(self, root: Path, wishes: str = "") -> str:
        """What to tell the model after a command, or ""."""
        news = [p for p in self._gone(root, wishes) if p not in self._told]
        if not news:
            return ""
        self._told.update(news)
        return (f"\n[swax: these files are gone now, and the user did not name them:\n{self._list(root, news)}\nThey can be somebody's papers, lists, notes or settings, and nobody can make "
                "those again. Unless you made them yourself or they were asked for, put them back at once. For tidying up, move such files into a folder or leave them, and ask which can go.]")

    def question(self, root: Path, wishes: str = "") -> str:
        """Before the end, once a turn."""
        gone = [] if self._asked else self._gone(root, wishes)
        if not gone:
            return ""
        self._asked = True
        return (f"These files were there when the user wrote to you, and are gone:\n{self._list(root, gone)}\nThe user did not name them. Put back each one that could be a person's own "
                "(papers, lists, notes, data, pictures, settings), also when it looks old or out of place. Then give your answer again: say which files you took away, and ask about the ones you were not sure of.")
