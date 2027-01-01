"""Time-Travel Checkpoints & Instant Rewind (`/rewind`).

Before any edit turn or `/merge` (or manually via `/rewind save [label]`), captures:
  - A lightweight snapshot of workspace text/source files (works in both git and non-git folders)
  - The full Pydantic AI `ModelMessage` history + `TodoList`

Restoring a checkpoint rewinds both the filesystem AND conversation history in one step.
Stored under `~/.swax/checkpoints/<project-key>/<cp-id>/`.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessagesTypeAdapter

from swarm import paths as _paths
from swarm.context.todos import Todo

if TYPE_CHECKING:
    from swarm.harness import Harness

SKIP_DIRS = {
    ".git", ".agent", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next",
}
MAX_FILE_BYTES = 2 * 1024 * 1024     # skip files > 2 MB
MAX_FILES_PER_SNAPSHOT = 1_500
KEEP_CHECKPOINTS = 25


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_workspace_files(root: Path) -> list[Path]:
    root = root.resolve()
    found: list[Path] = []

    def walk(folder: Path) -> None:
        if len(found) >= MAX_FILES_PER_SNAPSHOT:
            return
        try:
            entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if len(found) >= MAX_FILES_PER_SNAPSHOT:
                return
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name in SKIP_DIRS:
                    continue
                walk(entry)
            elif entry.is_file():
                try:
                    if entry.stat().st_size <= MAX_FILE_BYTES:
                        found.append(entry)
                except OSError:
                    continue

    walk(root)
    return found


@dataclass
class CheckpointRecord:
    cp_id: str
    label: str
    root: str
    created_at: str
    file_count: int
    message_count: int
    path: str = ""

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

    @property
    def store_dir(self) -> Path:
        base = self._base_dir if self._base_dir is not None else (_paths.swax_home() / "checkpoints")
        return base / _paths.project_key(self.root)

    def create(self, harness: "Harness | None" = None, *, label: str = "") -> CheckpointRecord:
        """Capture workspace files + optional Harness history/todos into a new checkpoint."""
        self.store_dir.mkdir(parents=True, exist_ok=True)
        cp_id = f"cp-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
        cp_dir = self.store_dir / cp_id
        files_dir = cp_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)

        manifest: dict[str, str] = {}
        for fp in _iter_workspace_files(self.root):
            rel = fp.relative_to(self.root).as_posix()
            try:
                manifest[rel] = _file_sha256(fp)
                dest = files_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dest)
            except OSError:
                continue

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
            "manifest": manifest,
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
        recs = self.list(limit=200)
        for old in recs[KEEP_CHECKPOINTS:]:
            shutil.rmtree(old.path, ignore_errors=True)

    def list(self, *, limit: int = 20) -> list[CheckpointRecord]:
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
                ))
            except (OSError, ValueError, KeyError):
                continue
        out.sort(key=lambda r: (r.created_at, written[r.path]), reverse=True)
        return out[: max(1, limit)]

    def _resolve(self, query: str = "latest") -> tuple[CheckpointRecord, dict[str, Any]]:
        recs = self.list(limit=200)
        if not recs:
            raise FileNotFoundError("No checkpoints saved for this workspace yet.")
        q = (query or "").strip().lower()
        if not q or q == "latest":
            rec = recs[0]
        else:
            rec = next((r for r in recs if r.cp_id.lower() == q or r.cp_id.lower().startswith(q)
                        or r.cp_id.lower().endswith(q) or q in r.label.lower()), None)
            if rec is None:
                raise FileNotFoundError(f"No checkpoint matching {query!r}.")
        raw = json.loads((Path(rec.path) / "meta.json").read_text(encoding="utf-8"))
        return rec, raw

    def diff(self, query: str = "latest") -> dict[str, Any]:
        """Compare current workspace files against a checkpoint."""
        rec, raw = self._resolve(query)
        snap_manifest: dict[str, str] = raw.get("manifest") or {}
        cur_manifest: dict[str, str] = {}
        for fp in _iter_workspace_files(self.root):
            rel = fp.relative_to(self.root).as_posix()
            try:
                cur_manifest[rel] = _file_sha256(fp)
            except OSError:
                continue

        added_since = sorted(set(cur_manifest) - set(snap_manifest))
        deleted_since = sorted(set(snap_manifest) - set(cur_manifest))
        modified_since = sorted(
            k for k in (set(cur_manifest) & set(snap_manifest)) if cur_manifest[k] != snap_manifest[k]
        )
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
    ) -> dict[str, Any]:
        """Rewind workspace files and/or Harness history+todos back to the checkpoint."""
        rec, raw = self._resolve(query)
        d = self.diff(rec.cp_id)
        files_dir = Path(rec.path) / "files"

        restored_count = 0
        removed_count = 0
        if restore_files:
            # Remove files created after the checkpoint
            for rel in d["added_since"]:
                target = self.root / rel
                try:
                    target.unlink(missing_ok=True)
                    removed_count += 1
                except OSError:
                    pass
            # Restore modified and deleted files from the snapshot
            for rel in (*d["modified_since"], *d["deleted_since"]):
                src = files_dir / rel
                dest = self.root / rel
                if src.is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
                    restored_count += 1

        history_restored = False
        if restore_history and harness is not None:
            msgs = list(ModelMessagesTypeAdapter.validate_python(raw.get("messages") or []))
            todos = []
            for item in raw.get("todos") or []:
                try:
                    todos.append(Todo.model_validate(item))
                except Exception:
                    continue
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
            "files_restored": restored_count,
            "files_removed": removed_count,
            "history_restored": history_restored,
            "message_count": rec.message_count,
        }
