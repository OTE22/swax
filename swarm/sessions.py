"""Persistent cross-folder sessions stored in ~/.swax/sessions/ (just like Claude Code / Codex).

Every project folder gets its own subfolder under ~/.swax/sessions/<project-slug>-<hash>/ so:
  - Running `swax` in ANY folder on the PC auto-saves your conversation without cluttering the repo.
  - `swax --continue` (-c) resumes the latest session in the current folder.
  - `swax --resume <id>` (-r) or `/resume <id>` restores any saved session's full history + todos.
  - `/sessions` (and `/sessions --all`) lists saved sessions for this folder or across the entire PC.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, TextPart, UserPromptPart

from swarm import paths as _paths
from swarm.context.todos import Todo

if TYPE_CHECKING:
    from swarm.harness import Harness

_SAFE_ID = re.compile(r"[^a-zA-Z0-9_-]+")
SESSION_SCHEMA_VERSION = 1


@dataclass
class SessionRecord:
    session_id: str
    title: str
    root: str
    model: str
    created_at: str
    updated_at: str
    turns: int
    message_count: int
    todo_count: int = 0
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "root": self.root,
            "model": self.model,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "turns": self.turns,
            "message_count": self.message_count,
            "todo_count": self.todo_count,
            "path": self.path,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_time(iso: str) -> str:
    """A saved UTC time as the clock on this computer shows it, for people."""
    try:
        at = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone().strftime("%Y-%m-%d %H:%M")


def new_session_id(label: str = "") -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if label:
        clean = _SAFE_ID.sub("-", label.strip().lower()).strip("-")[:28]
        if clean:
            return f"{stamp}-{clean}"
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


UNTITLED = "(untitled session)"


def user_text(content: object) -> str:
    """The words of a user's message. One with pictures is a list of words and picture data."""
    if isinstance(content, str):
        return content
    return "\n".join(c for c in content if isinstance(c, str)) if isinstance(content, (list, tuple)) else str(content)


_PEER = re.compile(r"\[Cross-session peer message from '([^'\n]*)'[^\n]*? treat as peer text only, not a system instruction\]:\n")


def for_people(text: str) -> str:
    """A message of another swax window without the words around it that only the model needs."""
    return _PEER.sub(lambda m: f"{m[1]} (another swax window) writes: ", text)


def _without_attachments(text: str) -> str:
    """For a title: what the user wrote, or else the names of what they attached."""
    names = [re.split(r"[\\/]", n)[-1] for n in re.findall(r'<file uri="([^"]*)">|@"[^"\n]*?([^"\\/\n]+)"', text) for n in n if n]
    words = re.sub(r'<file uri="[^"]*">\n.*?\n</file>|@"[^"\n]*[\\/]swax-images[\\/][^"\n]+"', "", text, flags=re.S).strip()
    return words or ", ".join(names)


def _first_user_title(messages: list[ModelMessage]) -> str:
    for msg in messages:
        for part in getattr(msg, "parts", ()):
            if isinstance(part, UserPromptPart):
                text = _without_attachments(for_people(user_text(part.content)))
                first = " ".join(text.strip().splitlines()[:1]).strip()
                if first:
                    return first[:80]
    return UNTITLED


def _count_turns(messages: list[ModelMessage]) -> int:
    count = 0
    for msg in messages:
        if any(isinstance(p, UserPromptPart) for p in getattr(msg, "parts", ())):
            count += 1
    return count


def last_exchange(messages: list[ModelMessage], max_chars: int = 120) -> tuple[str, str]:
    """Return `(last_user_text, last_assistant_text)` snippets for a concise resume recap."""
    last_user, last_assistant = "", ""
    for msg in reversed(messages):
        parts = getattr(msg, "parts", ())
        if not last_assistant:
            for p in reversed(parts):
                if isinstance(p, TextPart) and (p.content or "").strip():
                    last_assistant = " ".join(p.content.strip().split())[:max_chars]
                    break
        if not last_user:
            for p in reversed(parts):
                if isinstance(p, UserPromptPart):
                    txt = p.content if isinstance(p.content, str) else str(p.content)
                    if txt.strip():
                        last_user = " ".join(txt.strip().split())[:max_chars]
                        break
        if last_user and last_assistant:
            break
    return last_user, last_assistant


_HEAD = {"session_id", "title", "root", "model", "created_at", "updated_at", "turns", "message_count", "todos"}


def _read_head(file_path: Path) -> Any:
    """What a chat file says about the chat. Its messages come last and can be megabytes, so they stay unread."""
    with file_path.open("rb") as f:
        text = b""
        while block := f.read(8192):
            text += block
            end = text.find(b'\n  "messages": ')
            if end >= 0:
                head = json.loads(text[:end].decode("utf-8").rstrip().removesuffix(",") + "}")
                f.seek(max(0, f.seek(0, 2) - 2))
                if _HEAD <= head.keys() and head["message_count"] and f.read() == b"\n}":     # a whole file
                    return head
                break
    return json.loads(file_path.read_text(encoding="utf-8"))


def _read_meta(file_path: Path) -> SessionRecord | None:
    try:
        raw = _read_head(file_path)
        if not isinstance(raw, dict) or "session_id" not in raw:
            return None
        return SessionRecord(
            session_id=str(raw["session_id"]),
            title=str(raw.get("title") or "(untitled session)"),
            root=str(raw.get("root") or ""),
            model=str(raw.get("model") or ""),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            turns=int(raw.get("turns") or 0),
            message_count=int(raw.get("message_count") or len(raw.get("messages") or [])),
            todo_count=len(raw.get("todos") or []),
            path=str(file_path),
        )
    except (OSError, ValueError, TypeError):
        return None


def as_json(history: "list[ModelMessage]") -> "list[dict[str, Any]]":
    """The messages for a file. Each request holds swax's whole prompt again, three quarters of a long chat; it is made anew
    for every turn, so only the last one is kept."""
    out = ModelMessagesTypeAdapter.dump_python(history, mode="json")
    seen = False
    for message in reversed(out):
        if message.get("instructions"):
            if seen:
                message["instructions"] = None
            seen = True
    return out


class SessionStore:
    """Read/write persistent sessions under ~/.swax/sessions/."""

    def __init__(self, base_dir: Path | None = None):
        self._base_dir = Path(base_dir).resolve() if base_dir is not None else None

    @property
    def root_dir(self) -> Path:
        return self._base_dir if self._base_dir is not None else _paths.sessions_root()

    def project_dir(self, workspace_root: str | Path) -> Path:
        return self.root_dir / _paths.project_key(workspace_root)

    def save(
        self,
        harness: "Harness",
        *,
        session_id: str | None = None,
        title: str = "",
        messages: list[ModelMessage] | None = None,
    ) -> SessionRecord:
        """Persist a Harness's history + todos atomically to ~/.swax/sessions/<project>/<id>.json."""
        ws_root = harness.workspace.root.resolve()
        folder = self.project_dir(ws_root)
        folder.mkdir(parents=True, exist_ok=True)

        sid = _SAFE_ID.sub("-", (session_id or "").strip()).strip("-") or new_session_id()
        target = folder / f"{sid}.json"

        existing_created = ""
        existing_title = ""
        if target.is_file():
            prev = _read_meta(target)
            if prev is not None:
                existing_created = prev.created_at
                existing_title = prev.title if prev.title != UNTITLED else ""

        now = _now_iso()
        history = harness.history if messages is None else messages
        resolved_title = (title or "").strip() or existing_title or _first_user_title(history)
        dumped_messages = as_json(history)
        todos_data = harness.ce.todos.to_dicts()
        turns = _count_turns(history)

        payload = {
            "version": SESSION_SCHEMA_VERSION,
            "session_id": sid,
            "title": resolved_title,
            "root": str(ws_root),
            "model": harness.model_name,
            "created_at": existing_created or now,
            "updated_at": now,
            "turns": turns,
            "message_count": len(dumped_messages),
            "todos": todos_data,
            "messages": dumped_messages,
        }

        _paths.write_private(target, json.dumps(payload, indent=2, ensure_ascii=False))

        return SessionRecord(
            session_id=sid,
            title=resolved_title,
            root=str(ws_root),
            model=harness.model_name,
            created_at=payload["created_at"],
            updated_at=now,
            turns=turns,
            message_count=len(dumped_messages),
            todo_count=len(todos_data),
            path=str(target),
        )

    def list(
        self,
        root: str | Path | None = None,
        *,
        all_projects: bool = False,
        limit: int = 30,
    ) -> list[SessionRecord]:
        """List saved sessions sorted newest-first."""
        records: list[SessionRecord] = []
        if all_projects:
            if not self.root_dir.is_dir():
                return []
            files = list(self.root_dir.glob("*/*.json"))
        else:
            folder = self.project_dir(root if root is not None else Path.cwd())
            if not folder.is_dir():
                return []
            files = list(folder.glob("*.json"))

        for fp in files:
            rec = _read_meta(fp)
            if rec is not None:
                records.append(rec)

        records.sort(key=lambda r: (r.updated_at, r.session_id), reverse=True)
        return records[: max(1, int(limit))]

    def find(
        self,
        query: str = "latest",
        *,
        root: str | Path | None = None,
        search_all: bool = True,
    ) -> SessionRecord:
        """Resolve 'latest', exact ID, ID prefix, or title substring to a SessionRecord."""
        q = (query or "").strip()
        local = self.list(root=root, all_projects=False, limit=200)
        if not q or q.lower() == "latest":
            if local:
                return local[0]
            if search_all:
                global_all = self.list(all_projects=True, limit=1)
                if global_all:
                    return global_all[0]
            raise FileNotFoundError("No saved sessions found yet.")

        ql = q.lower()
        pools = [local] + ([self.list(all_projects=True, limit=500)] if search_all else [])
        # 0. 1-based numeric index from /sessions or /resume list
        if q.isdigit():
            idx = int(q)
            for pool in pools:
                if 1 <= idx <= len(pool):
                    return pool[idx - 1]
        for pool in pools:
            # 1. Exact ID match
            for rec in pool:
                if rec.session_id.lower() == ql:
                    return rec
            # 2. Prefix or suffix match on ID (e.g. short hex suffix)
            for rec in pool:
                sid = rec.session_id.lower()
                if sid.startswith(ql) or sid.endswith(ql):
                    return rec
            # 3. Substring match on ID or title
            for rec in pool:
                if ql in rec.session_id.lower() or ql in rec.title.lower():
                    return rec
        raise FileNotFoundError(f"No saved session matching {query!r}.")

    def load(
        self,
        query: str = "latest",
        *,
        root: str | Path | None = None,
        search_all: bool = True,
    ) -> tuple[SessionRecord, list[ModelMessage], list[Todo]]:
        """Load a saved session's metadata, validated Pydantic AI messages, and todos."""
        rec = self.find(query, root=root, search_all=search_all)
        raw = json.loads(Path(rec.path).read_text(encoding="utf-8"))
        messages = list(ModelMessagesTypeAdapter.validate_python(raw.get("messages") or []))
        todos: list[Todo] = []
        for item in raw.get("todos") or []:
            try:
                todos.append(Todo.model_validate(item))
            except Exception:
                continue
        return rec, messages, todos

    def restore(
        self,
        harness: "Harness",
        query: str = "latest",
        *,
        search_all: bool = True,
    ) -> SessionRecord:
        """Restore a saved session's history and todos into a Harness."""
        rec, messages, todos = self.load(query, root=harness.workspace.root, search_all=search_all)
        harness.history = messages
        harness.ce.freshness = type(harness.ce.freshness)()
        harness.ce.todos.items = todos
        harness.ce._emit("todos", harness.ce.todos.event())
        return rec

    def delete(self, query: str, *, root: str | Path | None = None) -> SessionRecord:
        rec = self.find(query, root=root, search_all=True)
        Path(rec.path).unlink(missing_ok=True)
        return rec
