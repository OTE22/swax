"""What swax does with the search engine: which files belong to a project, what the user has added, and the agent's tool.

The engine is a program of its own (see engine.py). It is started with the first question, shared by all chats, and
ends by itself when nobody has asked for a while.
"""

from __future__ import annotations

import atexit
import hashlib
import itertools
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as TooSlow
from pathlib import Path
from typing import Any, Literal

from pydantic_ai import RunContext
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset

from swarm import paths, workspace
from swarm.meaning import setup

TOOL = "search_meaning"
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
SOUNDS = {".wav", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".aac", ".wma", ".amr"}
VIDEOS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp"}
WORDS = {".md", ".txt", ".rst", ".adoc", ".tex", ".org", ".srt", ".vtt"}
CODE = {".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte", ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".cs", ".fs", ".vb",
        ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".mm", ".swift", ".rb", ".php", ".pl", ".lua", ".r", ".jl", ".dart", ".ex", ".exs", ".erl", ".hs", ".clj",
        ".sql", ".sh", ".bash", ".ps1", ".bat", ".cmd", ".css", ".scss", ".less", ".html", ".htm", ".xml", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
        ".tf", ".proto", ".graphql", ".gradle", ".cmake"}
DATA = {".json", ".xml", ".yaml", ".yml", ".html", ".htm"}
MADE_BY_TOOLS = re.compile(r"(?i)(?:^|/)(?:package-lock\.json|[^/]*\.lock|[^/]*\.min\.(?:js|css)|[^/]*\.map|uv\.lock|pnpm-lock\.yaml)$")
MAX_TEXT, MAX_DATA, MAX_MEDIA = 500_000, 60_000, 2_000_000_000
KINDS = {"text": ["text"], "code": ["code"], "chats": ["chat"], "pictures": ["image"], "sound": ["sound"], "videos": ["video"]}
NAMES = {"code": "Code", "text": "Texts", "chat": "Earlier chats", "image": "Pictures", "sound": "Sound", "video": "Videos"}
FIRST_WAIT = 25.0                   # seconds a search waits for files that are still being read
Kind = Literal["text", "code", "chats", "pictures", "sound", "videos"]
ADDED = "added:"                    # the name of something the user has put in, before its file name


class SearchError(Exception):
    pass


def kind_of(name: str) -> str:
    end = Path(name).suffix.lower()
    for kind, ends in (("image", IMAGES), ("sound", SOUNDS), ("video", VIDEOS), ("text", WORDS), ("code", CODE)):
        if end in ends:
            return kind
    return "text" if Path(name).name.lower() in ("readme", "license", "makefile", "dockerfile") else ""


# ------------------------------------------------------------------- the engine ---

class Program:
    """One running engine. `ask` may be called from any thread."""

    name, again = "search engine", "Run /find setup again"

    def __init__(self, command: list[str] | None = None):
        self.command, self.lock, self.numbers = command, threading.Lock(), itertools.count(1)
        self.process: subprocess.Popen | None = None
        self.waiting: dict[int, Future] = {}
        self.complaints = ""

    def usual(self) -> list[str]:
        return [str(setup.python()), "-I", str(Path(__file__).with_name("engine.py")), str(setup.home() / setup.MODEL)]

    def _start(self) -> subprocess.Popen:
        command = self.command or self.usual()
        flags = {"creationflags": 0x08000000} if os.name == "nt" else {}
        env = {k: v for k, v in os.environ.items() if not re.search(r"(?i)key|token|secret|password", k)}        # it needs none of them
        p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             errors="replace", env=env, cwd=Path(command[0]).parent, **flags)
        threading.Thread(target=self._read, args=(p,), daemon=True, name="swax-search").start()
        threading.Thread(target=self._complaints, args=(p,), daemon=True, name="swax-search-errors").start()
        return p

    def _complaints(self, p: subprocess.Popen) -> None:
        for line in p.stderr:
            self.complaints = (self.complaints + line)[-2000:]

    def _read(self, p: subprocess.Popen) -> None:
        for line in p.stdout:
            try:
                answer = json.loads(line)
            except ValueError:
                continue
            number = answer.pop("id", 0) if isinstance(answer, dict) else 0        # a library may print what looks like an answer
            with self.lock:
                future = self.waiting.pop(number, None) if isinstance(number, int) else None
            if future is not None:
                future.set_result(answer)
        with self.lock:                                         # it has ended
            if self.process is p:
                self.process = None
                lost, self.waiting = list(self.waiting.values()), {}
            else:
                lost = []
        for future in lost:
            future.set_exception(SearchError(f"The {self.name} has stopped" + (f": {self.complaints.strip()[-300:]}" if self.complaints.strip() else "")))

    def ask(self, do: str, timeout: float = 300, **request: Any) -> dict[str, Any]:
        future: Future = Future()
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                try:
                    self.process, self.complaints = self._start(), ""
                except OSError as exc:
                    raise SearchError(f"The {self.name} does not start: {exc}. {self.again}") from None
            number = next(self.numbers)
            self.waiting[number] = future
            try:
                self.process.stdin.write(json.dumps({"id": number, "do": do, **request}) + "\n")
                self.process.stdin.flush()
            except OSError:
                self.waiting.pop(number, None)
                raise SearchError(f"The {self.name} has stopped. Try again") from None
        try:
            answer = future.result(timeout)
        except TooSlow:
            with self.lock:
                self.waiting.pop(number, None)
            raise SearchError(f"The {self.name} takes too long") from None
        if "error" in answer:
            raise SearchError(answer["error"])
        return answer

    def close(self) -> None:
        with self.lock:
            p, self.process = self.process, None
        if p is None or p.poll() is not None:
            return
        try:
            p.stdin.close()                                     # it ends by itself then. On Windows its python is a starter for the real
        except OSError:                                         # one, which would live on for a moment, with the index open
            pass
        for wait in (2, 5):
            try:
                p.wait(wait)
                return
            except subprocess.TimeoutExpired:
                p.kill()


program = Program()
atexit.register(lambda: program.close())


# ------------------------------------------------------------- what is searched ---

def _index(root: Path) -> str:
    return str(setup.home() / "index" / f"{paths.project_key(root)}.db")


def added_folder(root: Path) -> Path:
    return setup.home() / "added" / paths.project_key(root)


def _mark(path: Path) -> tuple[str, int, float]:
    s = path.stat()
    return f"{s.st_mtime_ns}-{s.st_size}", s.st_size, s.st_mtime


def files_of(root: Path) -> list[list[str]]:
    """[name, path, kind, mark] of all that is searched, newest first: files git would share, never keys or passwords,
    the earlier chats in this folder, and what the user has added."""
    from swarm.net.project_view import ProjectView
    out: list[tuple[float, list[str]]] = []
    try:
        names = ProjectView(root, MAX_MEDIA).files()
    except ValueError:                                          # the user's own folder is no project: only chats and what was added
        names = []
    for name in names:
        kind = kind_of(name)
        if not kind or MADE_BY_TOOLS.search(name):
            continue
        try:
            mark, size, when = _mark(root / name)
        except OSError:
            continue
        if size and size <= (MAX_MEDIA if kind in ("image", "sound", "video") else MAX_DATA if Path(name).suffix.lower() in DATA else MAX_TEXT):
            out.append((when, [name, str(root / name), kind, mark]))
    for folder, before, only in ((paths.sessions_root() / paths.project_key(root), "chat:", "chat"), (added_folder(root), ADDED, "")):
        for path in folder.glob("*.json") if only else folder.glob("*"):
            if (kind := only or kind_of(path.name)) and path.is_file():
                try:
                    mark, _, when = _mark(path)
                except OSError:                                 # deleted just now
                    continue
                out.append((when, [before + (path.stem if only else path.name), str(path), kind, mark]))
    out.sort(key=lambda x: -x[0])
    return [entry for _, entry in out]


def add(root: Path, source: str | Path, name: str = "") -> dict[str, Any]:
    """Keeps a copy of something the user gave, and reads it now. The same file twice is kept once."""
    source = Path(source)
    if source.is_dir():
        raise SearchError(f"{source.name or source} is a folder. Add its files one by one")
    kind = kind_of(name or source.name)
    if not kind:
        raise SearchError(f"{name or source.name} can't be searched. These can: texts and code, pictures, sound and video")
    digest = hashlib.sha256()
    with source.open("rb") as f:
        while piece := f.read(1 << 20):
            digest.update(piece)
    base = Path(name or source.name)
    stem = re.sub(r"[^\w.-]+", "-", base.stem).strip("-.")[:60] or "file"
    target = added_folder(root) / f"{stem}-{digest.hexdigest()[:8]}{base.suffix.lower()}"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        part = target.with_name(target.name + ".part")
        shutil.copyfile(source, part)
        part.replace(target)
    answer = program.ask("add", 900, db=_index(root), file=[ADDED + target.name, str(target), kind, _mark(target)[0]])
    if answer["problem"]:
        target.unlink(missing_ok=True)
        raise SearchError(f"{base.name} can't be read: {answer['problem']}")
    return {"name": base.name, "path": str(target), "kind": kind}


def _within(root: Path, file: str) -> Path:
    path = Path(file.removeprefix("@").strip("\"' "))
    path = (added_folder(root) / file.removeprefix(ADDED) if file.startswith(ADDED) else path if path.is_absolute() else root / path).resolve()
    if not any(path.is_relative_to(f.resolve()) for f in (root, added_folder(root))):
        raise SearchError(f"{file} is outside this project. The user can add it with + in the chat, or with /find add")
    if not path.is_file():
        raise SearchError(f"There is no file {file}")
    return path


def search(root: Path, text: str = "", file: str = "", kinds: list[str] | None = None, limit: int = 8, wait: float = FIRST_WAIT) -> dict[str, Any]:
    """{"hits": {kind: [{name, path, a, b, score, text}]}, "left": files not read yet, …}"""
    if not text.strip() and not file:
        raise SearchError("Say what to look for: some words, or a file")
    root, asked = Path(root).resolve(), {}
    if file:
        path = _within(root, file)
        kind = kind_of(path.name)
        if not kind:
            raise SearchError(f"Can't search with {path.name}")
        asked = {"file": str(path), "kind": kind, "skip": ADDED + path.name if path.parent == added_folder(root).resolve() else path.relative_to(root).as_posix()}
    db = _index(root)
    state = program.ask("sync", 120, db=db, files=files_of(root))
    until = time.monotonic() + wait
    while state["left"] and time.monotonic() < until:
        time.sleep(0.25)
        state = program.ask("state", 60, db=db)
    return program.ask("search", 300, db=db, text=text.strip()[:4000], kinds=kinds or [], limit=limit, **asked)


def state(root: Path) -> dict[str, Any]:
    return program.ask("state", 60, db=_index(Path(root).resolve()))


def forget(root: Path) -> None:
    """The index of this project and the copies of what was added. The project itself stays as it is."""
    program.close()
    for end in ("", "-wal", "-shm"):
        for wait in (0.1, 0.3, 0.6, 0):
            try:
                Path(_index(root) + end).unlink(missing_ok=True)
                break
            except OSError:
                if not wait:
                    raise SearchError("Not everything could be deleted: another program uses the index, perhaps another swax. Close it and try again") from None
                time.sleep(wait)
    shutil.rmtree(added_folder(root), ignore_errors=True)
    if added_folder(root).exists():
        raise SearchError(f"Not everything could be deleted: another program uses a file in {added_folder(root)}")


def rank(text: str, options: list[str]) -> list[float]:
    return program.ask("rank", 60, text=text, options=options)["scores"] if options else []


# ------------------------------------------------------------ for people and models ---

def clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


def where(hit: dict[str, Any]) -> str:
    name, kind = hit["name"], hit["kind"]
    if kind == "chat":
        return f"{name.removeprefix('chat:')}, message {hit['a']}"
    if kind in ("sound", "video"):
        return f"{name} at {clock(hit['a'])}"
    return name if kind == "image" else f"{name}:{hit['a']}-{hit['b']}"


def waiting(answer: dict[str, Any]) -> str:
    return f"{answer['left']} files are still being read; search again in a while for the rest." if answer.get("left") else ""


_CODES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|[\x80-\x9f]")


def as_text(answer: dict[str, Any], lines: int = 14) -> str:
    out = []
    for kind, hits in answer["hits"].items():       # nearest kind first
        for n, hit in enumerate(hits):
            if not n:
                out.append(f"## {NAMES[kind]}")
            at = hit["path"] if hit["name"].startswith(ADDED) and kind in ("image", "sound", "video") else ""
            out.append(f"{where(hit)}  (nearness {hit['score']:.2f}){f'  file: {at}' if at else ''}")
            if hit["text"]:
                body = hit["text"].split("\n")
                out += ["    " + line[:200] for line in body[:lines]] + ([f"    … {len(body) - lines} more lines"] if len(body) > lines else [])
    text = "\n".join([*(out or ["Nothing found."]), *filter(None, [waiting(answer)])])
    return "".join(c if c >= " " and c != "\x7f" or c in "\n\t" else " " for c in _CODES.sub("", text))       # a file can have codes for the terminal in it


_checked = (0.0, False)


def on() -> bool:
    """Set up and not turned off. Asked before every step of the model, so the answer is kept for a moment."""
    global _checked
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"):
        return False
    if time.monotonic() - _checked[0] > 3 or not _checked[0]:
        _checked = (time.monotonic(), setup.on())
    return _checked[1]


def look_again() -> None:
    """After setting it up or turning it off."""
    global _checked
    _checked = (0.0, False)


def search_meaning(ctx: RunContext[Any], query: str = "", file: str = "",
                   kinds: list[Kind] | Kind | None = None, limit: int = 6) -> str:
    """Search this project by meaning, in any language: code, texts, earlier chats, pictures, sound and video. Use it when you
    don't know the exact words, or look for a picture, a recording or an earlier chat. For an exact name use grep.
    The nearest things are listed even if nothing really fits, so check them.

    Args:
        query: What to look for, as a short description, for example "where a lost connection is opened again".
        file: Instead of a query: a picture, recording, video or text whose meaning to look for, such as one the user attached.
        kinds: Only these. Empty searches everything.
        limit: How many of each kind, at most 20.
    """
    try:
        return as_text(search(workspace.current().root, query, file, [k for name in ([kinds] if isinstance(kinds, str) else kinds or []) for k in KINDS[name]], max(1, min(20, limit))))
    except SearchError as exc:
        return f"Error: {exc}"


def toolset() -> AbstractToolset:
    return FunctionToolset([search_meaning], id="meaning").filtered(lambda ctx, tool: on())
