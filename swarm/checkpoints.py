"""Time-Travel Checkpoints & Instant Rewind (`/rewind`).

Before any edit turn or `/merge` (or manually via `/rewind save [label]`), captures:
  - A lightweight snapshot of workspace text/source files (works in both git and non-git folders)
  - The full Pydantic AI `ModelMessage` history + `TodoList`

Restoring a checkpoint rewinds both the filesystem AND conversation history in one step.
Stored under `~/.swax/checkpoints/<project-key>/<cp-id>/`.

A rewind must never lose work: it first saves how things are now (`undo`), removes only files that are known to be new and
of which that copy has one, and leaves alone what a checkpoint could not hold (too large, too many, in use).
"""

from __future__ import annotations

import errno
import gc
import hashlib
import json
import os
import shutil
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessagesTypeAdapter

from swarm import paths as _paths
from swarm import shared_files
from swarm.context.todos import Todo

if TYPE_CHECKING:
    from swarm.harness import Harness

SKIP_DIRS = {
    ".git", ".agent", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
}
MAX_FILE_BYTES = 2 * 1024 * 1024     # skip files > 2 MB
MAX_FILES_PER_SNAPSHOT = 1_500
KEEP_CHECKPOINTS = 25                # of the automatic ones, and as many that the person named
MAX_FILES_SEEN = 100_000             # with more of them nobody can say which one is new
_JUNCTION = 0xA0000003               # a link to a folder on Windows, which is no symlink for Python


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy(source: Path, dest: Path) -> str:
    """Copies a file, and gives its SHA-256."""
    digest = _file_sha256(source)
    shutil.copy2(source, dest)
    return digest


def _is_link(entry: os.DirEntry) -> bool:
    return entry.is_symlink() or getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) == _JUNCTION


def _look(root: Path) -> tuple[list[str], list[str], bool]:
    """(the files a checkpoint can hold, the other files that are there, whether that is all of them)."""
    held: list[str] = []
    others: list[str] = []

    def walk(folder: str, before: str) -> bool:
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            return False
        whole = True
        for entry in entries:
            rel = before + entry.name
            try:
                if _is_link(entry):
                    others.append(rel)
                elif entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_DIRS:
                        whole = walk(entry.path, rel + "/") and whole
                elif len(held) < MAX_FILES_PER_SNAPSHOT and entry.stat(follow_symlinks=False).st_size <= MAX_FILE_BYTES and entry.is_file():
                    held.append(rel)
                else:
                    others.append(rel)
            except OSError:
                others.append(rel)
            if len(held) + len(others) > MAX_FILES_SEEN:
                return False
        return whole

    whole = walk(str(root.resolve()), "")
    return held, others, whole


@dataclass
class CheckpointRecord:
    cp_id: str
    label: str
    root: str
    created_at: str
    file_count: int
    message_count: int
    path: str = ""
    keep: bool = False
    undo: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "cp_id": self.cp_id,
            "label": self.label,
            "root": self.root,
            "created_at": self.created_at,
            "file_count": self.file_count,
            "message_count": self.message_count,
            "path": self.path,
        }


class CheckpointManager:
    """Manages time-travel filesystem + history snapshots for a workspace."""

    def __init__(self, root: str | Path, *, base_dir: Path | None = None):
        self.root = Path(root).resolve()
        self._base_dir = Path(base_dir).resolve() if base_dir is not None else None
        self._soon: threading.Thread | None = None

    @property
    def store_dir(self) -> Path:
        base = self._base_dir if self._base_dir is not None else (_paths.swax_home() / "checkpoints")
        return base / _paths.project_key(self.root)

    def create_soon(self, harness: "Harness", *, label: str = "") -> None:
        """`create` beside the turn that begins now: the model can think while the files are copied. The turn's first tool that may
        change something waits for it (`wait`), and so does everything that reads checkpoints. A failure is left out, as the work matters more."""
        self.wait()
        then = SimpleNamespace(history=list(harness.history), ce=SimpleNamespace(todos=SimpleNamespace(
            to_dicts=lambda said=harness.ce.todos.to_dicts(): said)))

        def run() -> None:
            try:
                self.create(then, label=label)          # type: ignore[arg-type]
            except Exception:
                pass
        self._soon = threading.Thread(target=run, name="checkpoint")
        harness.ce.before_change = self.wait
        self._soon.start()

    def wait(self) -> None:
        """Until the checkpoint that is being made is complete."""
        soon = self._soon
        if soon is not None and soon is not threading.current_thread():
            soon.join()

    def create(self, harness: "Harness | None" = None, *, label: str = "", keep: bool = False, undo: bool = False,
               also: tuple[str, ...] | list[str] = ()) -> CheckpointRecord:
        """Capture workspace files + optional Harness history/todos into a new checkpoint. `keep`: the person named it.
        `undo`: made by a rewind, so it is not what "latest" means. `also`: files to hold though there are too many. OSError when the disk is full: then none is left behind."""
        self.wait()
        self.store_dir.mkdir(parents=True, exist_ok=True)
        cp_id = f"cp-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
        cp_dir = self.store_dir / cp_id
        files_dir = cp_dir / "files"
        try:
            return self._fill(cp_id, cp_dir, files_dir, harness, label, keep, undo, also)
        except BaseException:
            shutil.rmtree(cp_dir, ignore_errors=True)
            raise

    def _fill(self, cp_id: str, cp_dir: Path, files_dir: Path, harness: "Harness | None", label: str, keep: bool, undo: bool, also) -> CheckpointRecord:
        files_dir.mkdir(parents=True, exist_ok=True)
        held, others, whole = _look(self.root)
        for rel in set(also) & set(others):
            info = (self.root / rel).lstat()
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_FILE_BYTES:
                others.remove(rel)
                held.append(rel)
        manifest: dict[str, str] = {}
        for folder in {(files_dir / rel).parent for rel in held}:
            folder.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="checkpoint") as pool:
            copies = [(rel, pool.submit(_copy, self.root / rel, files_dir / rel)) for rel in held]
            for rel, copy in copies:
                try:
                    manifest[rel] = copy.result()
                except OSError as exc:
                    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                        pool.shutdown(wait=True, cancel_futures=True)
                        raise
                    others.append(rel)              # in use, for example: it is there, but there is no copy of it
                    (files_dir / rel).unlink(missing_ok=True)

        from swarm.sessions import as_json
        messages_json: list[Any] = []
        todos_json: list[dict[str, Any]] = []
        if harness is not None:
            messages_json = as_json(harness.history)
            todos_json = harness.ce.todos.to_dicts()

        now = _now_iso()
        CheckpointManager._order = max(time.time_ns(), CheckpointManager._order + 1)     # two can be made within one tick of the clock
        meta = {
            "order": CheckpointManager._order,
            "version": 1,
            "cp_id": cp_id,
            "label": " ".join((label or "auto").split())[:80],
            "root": str(self.root),
            "created_at": now,
            "file_count": len(manifest),
            "message_count": len(messages_json),
            "keep": keep,
            "undo": undo,
            "manifest": manifest,
            "others": others,
            "whole": whole,
            "todos": todos_json,
            "messages": messages_json,
        }
        _paths.write_private(cp_dir / "meta.json", json.dumps(meta, indent=2, ensure_ascii=False))
        self._prune_old()
        return CheckpointRecord(
            cp_id=cp_id, label=meta["label"], root=str(self.root),
            created_at=now, file_count=len(manifest), message_count=len(messages_json),
            path=str(cp_dir),
        )

    _order = 0

    def _prune_old(self) -> None:
        recs = self.list(limit=1_000)
        for kind in (True, False):
            for old in [r for r in recs if r.keep is kind][KEEP_CHECKPOINTS:]:
                shutil.rmtree(old.path, ignore_errors=True)

    def list(self, *, limit: int = 20) -> list[CheckpointRecord]:
        self.wait()
        if not self.store_dir.is_dir():
            return []
        out: list[CheckpointRecord] = []
        written: dict[str, int] = {}                 # two in the same second: which was later
        for meta_file in self.store_dir.glob("*/meta.json"):
            try:
                raw = json.loads(meta_file.read_text(encoding="utf-8"))
                written[str(meta_file.parent)] = int(raw.get("order") or meta_file.stat().st_mtime_ns)
                out.append(CheckpointRecord(
                    cp_id=str(raw["cp_id"]),
                    label=str(raw.get("label", "")),
                    root=str(raw.get("root", "")),
                    created_at=str(raw.get("created_at", "")),
                    file_count=int(raw.get("file_count", 0)),
                    message_count=int(raw.get("message_count", 0)),
                    path=str(meta_file.parent),
                    keep=bool(raw.get("keep")),
                    undo=bool(raw.get("undo")),
                ))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        out.sort(key=lambda r: (r.created_at, written[r.path]), reverse=True)
        return out[: max(1, limit)]

    def _resolve(self, query: str = "latest") -> tuple[CheckpointRecord, dict[str, Any]]:
        recs = self.list(limit=1_000)
        q = " ".join((query or "latest").split()).lower()
        if q == "latest":
            found = [r for r in recs if not r.undo][:1]
        else:
            found = [r for r in recs if r.cp_id.lower() == q] or [r for r in recs if r.label.lower() == q][:1]
            if not found:
                found = [r for r in recs if r.cp_id.lower().startswith(q) or r.cp_id.lower().endswith(q) or (q in r.label.lower() and not r.undo)]
        if not found:
            raise FileNotFoundError(f"No checkpoint matching {query!r}." if recs else "No checkpoints saved for this workspace yet.")
        if len(found) > 1:                          # a guess would change files
            which = ", ".join(f"{r.cp_id} ({r.label})" for r in found[:5])
            raise ValueError(f"{query!r} fits {len(found)} checkpoints: {which}{', …' if len(found) > 5 else ''}. Say which one by its id.")
        rec = found[0]
        raw = json.loads((Path(rec.path) / "meta.json").read_text(encoding="utf-8"))
        if not isinstance(raw.get("manifest"), dict):
            raise ValueError(f"The checkpoint {rec.cp_id} is damaged.")
        return rec, raw

    def diff(self, query: str = "latest", harness: "Harness | None" = None) -> dict[str, Any]:
        """Compare current workspace files against a checkpoint. With a `harness`, what other windows did stands in `others`."""
        rec, raw = self._resolve(query)
        return self._without_others(self._compare(rec, raw), raw, harness)

    def _without_others(self, d: dict[str, Any], raw: dict[str, Any], harness: "Harness | None") -> dict[str, Any]:
        """Files that another swax window wrote since then are not this one's to put back."""
        d["others"] = []
        if harness is None:
            return d
        gc.collect()                        # a chat that was closed in this program is no window any more
        theirs = harness.ce.window.by_others(int(raw.get("order") or 0))
        if theirs:
            for kind in ("added_since", "modified_since", "deleted_since"):
                left = [rel for rel in d[kind] if shared_files.touches(shared_files.key(self.root / rel), theirs)]
                d["others"] += left
                d[kind] = [rel for rel in d[kind] if rel not in left]
        return d

    def _compare(self, rec: CheckpointRecord, raw: dict[str, Any]) -> dict[str, Any]:
        saved: dict[str, str] = raw["manifest"]
        held, others, _ = _look(self.root)
        known = {*saved, *(raw.get("others") or ())}
        added_since = sorted({*held, *others} - known) if raw.get("whole", rec.file_count < MAX_FILES_PER_SNAPSHOT) else []
        if "others" not in raw:                     # from an older swax, which did not note what it left out
            then = int(raw.get("order") or 0) / 1e9
            added_since = [rel for rel in added_since if (self.root / rel).lstat().st_mtime >= then]
        modified_since, deleted_since = [], []
        for rel, digest in sorted(saved.items()):
            try:
                if not (self.root / rel).is_file():
                    deleted_since.append(rel)
                elif _file_sha256(self.root / rel) != digest:
                    modified_since.append(rel)
            except OSError:
                modified_since.append(rel)
        return {
            "cp_id": rec.cp_id,
            "label": rec.label,
            "created_at": rec.created_at,
            "added_since": added_since,
            "modified_since": modified_since,
            "deleted_since": deleted_since,
        }

    def rewind(
        self,
        query: str = "latest",
        harness: "Harness | None" = None,
        *,
        restore_files: bool = True,
        restore_history: bool = True,
        everything: bool = False,
    ) -> dict[str, Any]:
        """Rewind workspace files and/or Harness history+todos back to the checkpoint. `everything`: also what other swax
        windows that are open wrote since then, which is left as it is otherwise."""
        rec, raw = self._resolve(query)
        msgs, todos = [], []
        if restore_history and harness is not None:     # read before a file is touched: both go back, or none
            try:
                msgs = list(ModelMessagesTypeAdapter.validate_python(raw.get("messages") or []))
            except ValueError:
                raise ValueError(f"Nothing was changed: the conversation in {rec.cp_id} can not be read.") from None
            for item in raw.get("todos") or []:
                try:
                    todos.append(Todo.model_validate(item))
                except Exception:
                    continue

        restored = removed = 0
        kept: list[str] = []
        failed: list[str] = []
        others: list[str] = []
        undo = ""
        if restore_files:
            d = self._without_others(self._compare(rec, raw), raw, None if everything else harness)
            others = d["others"]
            try:
                now = self.create(harness, label=f"before /rewind to {rec.label}", undo=True, also=d["added_since"])
            except OSError as exc:
                raise OSError(f"Nothing was changed: what is there now could not be saved first ({exc.strerror or exc}).") from None
            undo = now.cp_id
            copied = json.loads((Path(now.path) / "meta.json").read_text(encoding="utf-8"))["manifest"]
            changed: list[Path] = []
            for rel in d["added_since"]:
                if rel not in copied:               # too large, a link, in use: it could not be brought back
                    kept.append(rel)
                    continue
                try:
                    with shared_files.hold(self.root / rel):
                        (self.root / rel).unlink(missing_ok=True)
                    removed += 1
                    changed.append(self.root / rel)
                    for folder in (self.root / rel).parents:        # a folder that is empty now was new too
                        if folder == self.root or any(folder.iterdir()):
                            break
                        folder.rmdir()
                except (OSError, shared_files.Busy):
                    failed.append(rel)
            files_dir = Path(rec.path) / "files"
            for rel in (*d["modified_since"], *d["deleted_since"]):
                dest = self.root / rel
                try:
                    if not dest.parent.resolve().is_relative_to(self.root):
                        raise OSError("its folder is a link to another place now")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.is_dir():
                        raise OSError("a folder stands in its place")
                    if dest.is_symlink():           # the file it points to is not ours
                        dest.unlink()
                    with shared_files.hold(dest):
                        shutil.copy2(files_dir / rel, dest)
                    restored += 1
                    changed.append(dest)
                except (OSError, shared_files.Busy):
                    failed.append(rel)
            if harness is not None:
                harness.ce.window.wrote(*changed)

        history_restored = False
        if restore_history and harness is not None:
            harness.history = msgs
            harness.ce.freshness = type(harness.ce.freshness)()
            if hasattr(harness, "_warm_cache") and isinstance(harness._warm_cache, dict):
                harness._warm_cache.clear()
            harness.ce.todos.items = todos
            harness.ce._emit("todos", harness.ce.todos.event())
            history_restored = True

        return {
            "cp_id": rec.cp_id,
            "label": rec.label,
            "files_restored": restored,
            "files_removed": removed,
            "kept": kept,
            "failed": failed,
            "others": others,
            "undo": undo,
            "history_restored": history_restored,
            "message_count": rec.message_count,
        }
