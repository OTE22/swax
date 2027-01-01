"""Persistent cross-folder sessions stored in ~/.swax/sessions/ (just like Claude Code / Codex).

Every project folder gets its own subfolder under ~/.swax/sessions/<project-slug>-<hash>/ so:
  - Running `swax` in ANY folder on the PC auto-saves your conversation without cluttering the repo.
  - `swax --continue` (-c) resumes the latest session in the current folder.
  - `swax --resume <id>` (-r) or `/resume <id>` restores any saved session's full history + todos.
  - `/sessions` (and `/sessions --all`) lists saved sessions for this folder or across the entire PC.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from swarm import paths as _paths
from swarm.context.todos import Todo

if TYPE_CHECKING:
    from swarm.harness import Harness

_T = TypeVar("_T")
_SAFE_ID = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_TAG = re.compile(r"[^\w-]+")                   # letters of every language
SESSION_SCHEMA_VERSION = 1
MAX_TAGS_PER_SESSION = 20
MAX_TAG_LEN = 32
MAX_SEARCH_FILE_BYTES = 25 * 1024 * 1024
EVERY = 10**9                       # no limit
LOCK_WAIT = 5.0                     # seconds


def normalize_tag(raw: str) -> str:
    """Normalize a user-supplied session tag to lowercase letters, digits, "_" and "-"."""
    cleaned = _SAFE_TAG.sub("-", (raw or "").strip().lstrip("#").lower()).strip("-")[:MAX_TAG_LEN]
    if not cleaned.strip("_"):
        raise ValueError(f"Invalid tag {raw!r}: must contain letters or digits.")
    return cleaned


def normalize_tags(raw_tags: Any) -> list[str]:
    """Normalize and deduplicate a sequence of tags, preserving order."""
    if not isinstance(raw_tags, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        if not isinstance(item, str):
            continue
        try:
            tag = normalize_tag(item)
        except ValueError:
            continue
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
            if len(out) >= MAX_TAGS_PER_SESSION:
                break
    return out


_STEERS = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.?|[\u202a-\u202e\u2066-\u2069]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
MAX_TITLE_LEN = 120


def plain(text: str) -> str:
    """One line without what could colour, clear or rename the terminal it is shown in."""
    return _CONTROL.sub(" ", _STEERS.sub("", text)).strip()


class DamagedChat(FileNotFoundError):
    """The file of a chat is there and can't be read. Nobody may take its place."""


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
    tags: list[str] = field(default_factory=list)
    pinned: bool = False
    archived: bool = False
    forked_from: str = ""
    fork_turn: int = 0
    save_id: str = ""                   # of the last save of the messages: tells a window that another one went on with the chat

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
            "tags": list(self.tags),
            "pinned": bool(self.pinned),
            "archived": bool(self.archived),
            "forked_from": self.forked_from,
            "fork_turn": int(self.fork_turn),
        }


@dataclass
class SessionSearchMatch:
    session: SessionRecord
    turn: int
    role: str
    snippet: str
    match_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "session": self.session.to_dict(),
            "turn": self.turn,
            "role": self.role,
            "snippet": self.snippet,
            "match_count": self.match_count,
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
                first = plain(" ".join(text.strip().splitlines()[:1]))
                if first:
                    return first[:80]
    return UNTITLED


def _added_while_working(text: str) -> bool:
    """/steer and /btw: a part of the turn that was running, not a turn of its own."""
    from swarm.context.engineering import BTW_NOTE, STEER_NOTE
    return text.startswith((STEER_NOTE, BTW_NOTE))


def _starts_turn(msg: ModelMessage) -> bool:
    return any(isinstance(p, UserPromptPart) and not _added_while_working(user_text(p.content)) for p in getattr(msg, "parts", ()))


def _count_turns(messages: list[ModelMessage]) -> int:
    return sum(map(_starts_turn, messages))


def todos_at(sliced: list[ModelMessage], messages: list[ModelMessage], now: list[Todo]) -> list[Todo]:
    """The plan as it was where `sliced` ends. `now`: the one at the end of `messages`."""
    plans = any(isinstance(p, ToolCallPart) and p.tool_name == "write_todos" for m in messages for p in getattr(m, "parts", ()))
    if not plans or _count_turns(sliced) == _count_turns(messages):     # none is left after a summary: nobody can tell
        return list(now)
    for msg in reversed(sliced):
        for part in reversed(getattr(msg, "parts", ())):
            if isinstance(part, ToolCallPart) and part.tool_name == "write_todos":
                try:
                    return [Todo.model_validate(t) for t in part.args_as_dict()["todos"]]
                except (KeyError, TypeError, ValueError):       # a call that was refused
                    continue
    return []


def slice_messages_at_turn(messages: list[ModelMessage], at_turn: int | None) -> tuple[list[ModelMessage], int]:
    """Slice a conversation safely at 1-based user turn `at_turn`, keeping tool call/return pairs intact.

    Returns `(sliced_messages, effective_turn_count)`.
    If `at_turn` is None, returns all messages (trimming any dangling unanswered trailing tool-call
    response so a forked session is always valid to continue on any LLM provider).
    """
    turn_starts = [idx for idx, msg in enumerate(messages) if _starts_turn(msg)]
    total_turns = len(turn_starts)
    if at_turn is None:
        sliced = list(messages)
        effective_turn = total_turns
    else:
        if total_turns == 0:
            raise ValueError("Cannot fork at a specific turn: session has no user turns yet.")
        if not isinstance(at_turn, int) or at_turn < 1 or at_turn > total_turns:
            raise ValueError(f"Invalid fork turn {at_turn}: session has {total_turns} turn(s) (valid: 1..{total_turns}).")
        end_idx = turn_starts[at_turn] if at_turn < total_turns else len(messages)
        sliced = list(messages[:end_idx])
        effective_turn = at_turn

    # Ensure we never end on an unanswered ModelResponse containing ToolCallPart(s)
    while sliced:
        tail = sliced[-1]
        tail_parts = getattr(tail, "parts", ())
        has_tool_call = isinstance(tail, ModelResponse) and any(isinstance(p, ToolCallPart) for p in tail_parts)
        if has_tool_call:
            sliced.pop()
            continue
        # Ensure we don't end on a dangling ToolReturnPart without a preceding matching ToolCallPart
        if isinstance(tail, ModelRequest) and any(isinstance(p, ToolReturnPart) for p in tail_parts):
            if len(sliced) < 2 or not (
                isinstance(sliced[-2], ModelResponse)
                and any(isinstance(p, ToolCallPart) for p in getattr(sliced[-2], "parts", ()))
            ):
                sliced.pop()
                continue
        break
    return sliced, effective_turn


def _without_files(value: Any) -> Any:
    """A tool's result without the bytes of pictures and other files: nobody searches for those."""
    if isinstance(value, dict):
        file = value.get("kind") == "binary" or any(k in value for k in ("media_type", "mimeType", "mime_type"))
        return {k: _without_files(v) for k, v in value.items() if not (file and k in ("data", "blob"))}
    return [_without_files(v) for v in value] if isinstance(value, list) else value


def _extract_raw_part_text(part: dict[str, Any]) -> tuple[str, str]:
    """Extract `(role_hint, searchable_text)` from one serialized message part, skipping binary/base64 blobs."""
    kind = str(part.get("part_kind") or "")
    if kind == "user-prompt":
        content = part.get("content")
        if isinstance(content, str):
            return "user", for_people(content)
        if isinstance(content, list):
            texts = [item for item in content if isinstance(item, str)]
            return "user", for_people("\n".join(texts))
        return "user", ""
    if kind in ("text", "thinking"):
        content = part.get("content")
        return "assistant", content if isinstance(content, str) else ""
    if kind == "tool-call":
        name = str(part.get("tool_name") or "")
        args = part.get("args")
        args_s = args if isinstance(args, str) else (json.dumps(args, ensure_ascii=False) if args else "")
        return "tool", f"{name} {args_s}".strip()
    if kind == "tool-return" or kind.startswith("retry"):
        name = str(part.get("tool_name") or "")
        content = part.get("content")
        if isinstance(content, str):
            return "tool", f"{name} {content}".strip()
        if isinstance(content, (dict, list)):
            return "tool", f"{name} {json.dumps(_without_files(content), ensure_ascii=False)}".strip()
        return "tool", name
    return "", ""


def _make_snippet(text: str, terms: list[str], *, radius: int = 65, max_len: int = 180) -> str:
    flat = " ".join(plain(text).split())
    if not flat:
        return ""
    low = flat.lower()
    first_pos = -1
    for t in terms:
        idx = low.find(t)
        if idx >= 0 and (first_pos < 0 or idx < first_pos):
            first_pos = idx
    if first_pos < 0:
        return flat[:max_len] + ("…" if len(flat) > max_len else "")
    start = max(0, first_pos - radius)
    end = min(len(flat), start + max_len)
    if start > 0:
        sp = flat.find(" ", start, first_pos)
        if sp > 0 and sp - start < 20:
            start = sp + 1
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(flat) else ""
    return f"{prefix}{flat[start:end].strip()}{suffix}"


def last_exchange(messages: list[ModelMessage], max_chars: int = 120) -> tuple[str, str]:
    """Return `(last_user_text, last_assistant_text)` snippets for a concise resume recap."""
    last_user, last_assistant = "", ""
    for msg in reversed(messages):
        parts = getattr(msg, "parts", ())
        if not last_assistant:
            for p in reversed(parts):
                if isinstance(p, TextPart) and (p.content or "").strip():
                    last_assistant = " ".join(plain(p.content).split())[:max_chars]
                    break
        if not last_user:
            for p in reversed(parts):
                if isinstance(p, UserPromptPart):
                    txt = p.content if isinstance(p.content, str) else str(p.content)
                    if txt.strip():
                        last_user = " ".join(plain(txt).split())[:max_chars]
                        break
        if last_user and last_assistant:
            break
    return last_user, last_assistant


_HEAD = {"session_id", "title", "root", "model", "created_at", "updated_at", "turns", "message_count", "todos"}


def _patient(read: Callable[[], _T]) -> _T:
    """Windows refuses to open a file in the moment in which another one takes its place. A chat is not gone for that."""
    for wait in (0.01, 0.03, 0.1, 0.2):
        try:
            return read()
        except PermissionError:
            if os.name != "nt":
                raise
            time.sleep(wait)
    return read()


def _read_all(file_path: Path) -> Any:
    return json.loads(_patient(lambda: file_path.read_text(encoding="utf-8")))


def _read_head(file_path: Path) -> Any:
    """What a chat file says about the chat. Its messages come last and can be megabytes, so they stay unread."""
    with _patient(lambda: file_path.open("rb")) as f:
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
    return _read_all(file_path)


_held = threading.local()
_in_process: dict[str, threading.RLock] = {}


@contextlib.contextmanager
def _only_one(folder: Path):
    """One writer at a time for the chats of a folder, in this swax and in others. Without it, a pin could write back the
    messages from before a turn that was saved in the same moment. Gives up after LOCK_WAIT: yields whether it got it."""
    folder.mkdir(parents=True, exist_ok=True)
    key = str(folder)
    lock = _in_process.setdefault(key, threading.RLock())
    until = time.monotonic() + LOCK_WAIT
    if not lock.acquire(timeout=LOCK_WAIT):
        yield False
        return
    try:
        depth = getattr(_held, "depth", None)
        if depth is None:
            depth = _held.depth = {}
        if depth.get(key):                              # this thread has it already
            yield True
            return
        file, got = None, False
        try:
            file = open(folder / ".lock", "a+b")
            while not (got := _os_lock(file)) and time.monotonic() < until:
                time.sleep(0.02)
        except OSError:                                 # a disk without locks: as good as it gets
            got = True
        depth[key] = 1
        try:
            yield got
        finally:
            depth.pop(key, None)
            if file is not None:
                if got and os.name == "nt":             # elsewhere, closing it is enough
                    import msvcrt
                    with contextlib.suppress(OSError):
                        file.seek(0)
                        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
                file.close()
    finally:
        lock.release()


def _os_lock(file: Any) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (BlockingIOError, PermissionError):
        return False


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _read_meta(file_path: Path) -> SessionRecord | None:
    try:
        raw = _read_head(file_path)
        if not isinstance(raw, dict) or "session_id" not in raw:
            return None
        return SessionRecord(
            session_id=str(raw["session_id"]),
            title=plain(str(raw.get("title") or "")) or UNTITLED,
            root=str(raw.get("root") or ""),
            model=str(raw.get("model") or ""),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            turns=_safe_int(raw.get("turns"), 0),
            message_count=_safe_int(raw.get("message_count"), len(raw.get("messages") or [])),
            todo_count=len(raw.get("todos") or []) if isinstance(raw.get("todos"), list) else 0,
            path=str(file_path),
            tags=normalize_tags(raw.get("tags")),
            pinned=raw.get("pinned") is True,
            archived=raw.get("archived") is True,
            forked_from=str(raw.get("forked_from") or ""),
            fork_turn=_safe_int(raw.get("fork_turn"), 0),
            save_id=str(raw.get("save_id") or ""),
        )
    except (OSError, ValueError, TypeError):
        return None


def _build_payload(
    *,
    session_id: str,
    title: str,
    root: str,
    model: str,
    created_at: str,
    updated_at: str,
    turns: int,
    tags: list[str],
    pinned: bool,
    archived: bool,
    forked_from: str,
    fork_turn: int,
    todos: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    save_id: str = "",
) -> dict[str, Any]:
    """Build canonical session JSON payload with all metadata BEFORE `"messages"` for fast `_read_head()`."""
    return {
        "version": SESSION_SCHEMA_VERSION,
        "session_id": session_id,
        "title": title,
        "root": root,
        "model": model,
        "created_at": created_at,
        "updated_at": updated_at,
        "turns": turns,
        "message_count": len(messages),
        "tags": normalize_tags(tags),
        "pinned": bool(pinned),
        "archived": bool(archived),
        "forked_from": str(forked_from or ""),
        "fork_turn": int(fork_turn or 0),
        "save_id": save_id or uuid.uuid4().hex[:12],
        "todos": todos,
        "messages": messages,
    }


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

    def _unique_session_id(self, folder: Path, label: str = "", avoid: str = "") -> str:
        for _ in range(10):
            cand = new_session_id(label)
            if cand != avoid and not (folder / f"{cand}.json").exists():
                return cand
        return f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"

    def save(self, harness: "Harness", **how: Any) -> SessionRecord:
        """Persist a Harness's history + todos to ~/.swax/sessions/<project>/<id>.json. The options are those of `_save`."""
        with _only_one(self.project_dir(harness.workspace.root.resolve())):      # also without the lock: a turn must not be lost
            return self._save(harness, **how)

    def _save(
        self,
        harness: "Harness",
        *,
        session_id: str | None = None,
        title: str = "",
        messages: list[ModelMessage] | None = None,
        tags: list[str] | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
        forked_from: str | None = None,
        fork_turn: int | None = None,
        todos: list[Todo] | None = None,
    ) -> SessionRecord:
        ws_root = harness.workspace.root.resolve()
        folder = self.project_dir(ws_root)
        folder.mkdir(parents=True, exist_ok=True)

        history = harness.history if messages is None else messages
        dumped_messages = as_json(history)
        turns = _count_turns(history)
        todos_data = harness.ce.todos.to_dicts() if todos is None else [t.model_dump() for t in todos]
        sid = _SAFE_ID.sub("-", (session_id or "").strip()).strip("-") or self._unique_session_id(folder)
        seen: dict[str, str] = harness.__dict__.setdefault("seen_saves", {})       # file: the save_id this window knows
        moved: dict[str, str] = harness.__dict__.setdefault("moved_chats", {})
        sid = moved.get(str(folder / f"{sid}.json"), sid)
        target = folder / f"{sid}.json"

        existing_created = ""
        existing_title = ""
        existing_tags: list[str] = []
        existing_pinned = False
        existing_archived = False
        existing_forked_from = ""
        existing_fork_turn = 0
        if target.is_file():
            prev = _read_meta(target)
            if prev is not None:
                existing_created = prev.created_at
                existing_title = prev.title if prev.title != UNTITLED else ""
                existing_tags = list(prev.tags)
                existing_pinned = prev.pinned
                existing_archived = prev.archived
                existing_forked_from = prev.forked_from
                existing_fork_turn = prev.fork_turn
                if seen.get(str(target), prev.save_id) != prev.save_id:
                    # Another window went on with this chat. Both keep what was said in them: this one in a chat of its own.
                    own = self._unique_session_id(folder, label="fork", avoid=sid)
                    moved[str(target)] = own
                    existing_created, existing_pinned, existing_archived = "", False, False
                    existing_title = existing_title and self._fork_title(existing_title, "", None)
                    existing_forked_from, existing_fork_turn = sid, 0
                    sid, target = own, folder / f"{own}.json"
            else:
                with contextlib.suppress(OSError):          # damaged: kept beside, somebody may still get something out of it
                    os.replace(target, target.with_name(f"{target.name}.damaged"))
        elif (came := getattr(harness, "opened_chat", None)) is not None and came.session_id == sid and Path(came.path) != target:
            existing_created, existing_tags = came.created_at, list(came.tags)          # a chat of another folder goes on here
            existing_title = came.title if came.title != UNTITLED else ""
            existing_forked_from, existing_fork_turn = came.forked_from, came.fork_turn

        now = _now_iso()
        resolved_title = plain(title or "")[:MAX_TITLE_LEN].strip() or existing_title or _first_user_title(history)
        resolved_tags = normalize_tags(existing_tags if tags is None else tags)
        resolved_pinned = existing_pinned if pinned is None else bool(pinned)
        resolved_archived = existing_archived if archived is None else bool(archived)
        if archived is None and getattr(harness, "from_archive", ("", 0))[0] == sid and harness.from_archive[1] != len(dumped_messages):
            resolved_archived = False                   # gone on with: `swax -c` finds it again
            harness.from_archive = ("", 0)
        resolved_forked_from = existing_forked_from if forked_from is None else str(forked_from)
        resolved_fork_turn = existing_fork_turn if fork_turn is None else int(fork_turn)

        payload = _build_payload(
            session_id=sid,
            title=resolved_title,
            root=str(ws_root),
            model=harness.model_name,
            created_at=existing_created or now,
            updated_at=now,
            turns=turns,
            tags=resolved_tags,
            pinned=resolved_pinned,
            archived=resolved_archived,
            forked_from=resolved_forked_from,
            fork_turn=resolved_fork_turn,
            todos=todos_data,
            messages=dumped_messages,
        )

        _paths.write_private(target, json.dumps(payload, indent=2, ensure_ascii=False))
        seen[str(target)] = payload["save_id"]
        if getattr(harness, "journal", None) is not None:
            from swarm.actions import answered
            harness.journal.saved(answered(history), helpers_work=bool(getattr(harness, "_child_subagents", None)))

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
            tags=resolved_tags,
            pinned=resolved_pinned,
            archived=resolved_archived,
            forked_from=resolved_forked_from,
            fork_turn=resolved_fork_turn,
        )

    def list(
        self,
        root: str | Path | None = None,
        *,
        all_projects: bool = False,
        limit: int = 30,
        include_archived: bool = False,
        archived_only: bool = False,
        tag: str = "",
        pinned_only: bool = False,
        unreadable: list[Path] | None = None,
    ) -> list[SessionRecord]:
        """List saved sessions sorted pinned-first, then newest-first. Files that can't be read are added to `unreadable`."""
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

        norm_tag = ""
        if tag and tag.strip():
            try:
                norm_tag = normalize_tag(tag)
            except ValueError:
                return []

        for fp in files:
            rec = _read_meta(fp)
            if rec is None:
                if unreadable is not None and fp.exists():
                    unreadable.append(fp)
                continue
            if archived_only:
                if not rec.archived:
                    continue
            elif not include_archived and rec.archived:
                continue
            if pinned_only and not rec.pinned:
                continue
            if norm_tag and norm_tag not in rec.tags:
                continue
            records.append(rec)

        records.sort(key=lambda r: (r.pinned, r.updated_at, r.session_id), reverse=True)
        return records[: max(1, int(limit))]

    def find(
        self,
        query: str = "latest",
        *,
        root: str | Path | None = None,
        search_all: bool = True,
        include_archived: bool = False,
        guess: bool = True,
    ) -> SessionRecord:
        """Resolve 'latest', 1-based index, exact ID, ID prefix/suffix, or title substring to a SessionRecord.
        What fits several chats is a ValueError that names them. Without `guess` a piece of a title is not enough."""
        q = (query or "").strip()
        ql = q.lower()
        scopes = [False, True] if search_all else [False]
        pools: dict[tuple[bool, bool], list[SessionRecord]] = {}

        def pool(everywhere: bool, archived: bool = include_archived) -> list[SessionRecord]:
            if (everywhere, archived) not in pools:
                pools[everywhere, archived] = self.list(root=root, all_projects=everywhere, limit=EVERY, include_archived=archived)
            return pools[everywhere, archived]

        if ql in ("", "latest"):
            for everywhere in scopes:
                if found := pool(everywhere):
                    return max(found, key=lambda r: (r.updated_at, r.session_id))
            raise FileNotFoundError("No saved sessions found yet.")

        if q.endswith(".json") and Path(q).is_file() and self.root_dir in Path(q).resolve().parents:       # a row of the list
            if (rec := _read_meta(Path(q))) is not None:
                return rec
        # 0. 1-based numeric index from the /sessions or /resume list, which leaves archived chats out
        if q.isdigit():
            for everywhere in scopes:
                if 1 <= int(q) <= len(pool(everywhere)):
                    return pool(everywhere)[int(q) - 1]
        # 1. Exact ID, archived or not: no other chat may be taken for it
        if (exact := self.exact(q, root=root, search_all=search_all)) is not None:
            return exact
        if not (q.isdigit() and len(q) < 4):                # "7" is a row, not a piece of an ID
            for archived in dict.fromkeys((include_archived, True)):
                for everywhere in scopes:
                    found = pool(everywhere, archived)
                    # 2. Prefix or suffix match on ID (e.g. short hex suffix), 3. the whole title, 4. a piece of the ID or title
                    for fits in ([r for r in found if r.session_id.lower().startswith(ql) or r.session_id.lower().endswith(ql)],
                                 [r for r in found if r.title.lower() == ql],
                                 [r for r in found if ql in r.session_id.lower() or ql in r.title.lower()]):
                        if len(fits) == 1 and (guess or ql in fits[0].session_id.lower() or ql == fits[0].title.lower()):
                            return fits[0]
                        if fits:
                            names = "; ".join(f"{r.session_id} ({r.title[:50]})" for r in fits[:6]) + ("; …" if len(fits) > 6 else "")
                            raise ValueError(f"{query!r} fits {len(fits)} chats: {names}. Say which one by its ID." if len(fits) > 1
                                             else f"{query!r} is only a piece of a title. If you mean {names}, say its ID.")
        if not _SAFE_ID.search(q):
            for file in (self.project_dir(root if root is not None else Path.cwd()) / f"{q}.json", *(self.root_dir.glob(f"*/{q}.json") if search_all else ())):
                if file.is_file():
                    raise DamagedChat(f"The file of this chat can't be read, it is damaged: {file}")
        raise FileNotFoundError(f"No saved session matching {query!r}.")

    def exact(self, session_id: str, *, root: str | Path | None = None, search_all: bool = True) -> SessionRecord | None:
        """The chat with just this ID, or None. Archived ones too."""
        if not session_id or _SAFE_ID.search(session_id):
            return None
        files = [self.project_dir(root if root is not None else Path.cwd()) / f"{session_id}.json"]
        if search_all and self.root_dir.is_dir():
            files += self.root_dir.glob(f"*/{session_id}.json")
        for file in files:
            if (rec := _read_meta(file)) is not None and rec.session_id.lower() == session_id.lower():
                return rec
        return None

    def load(
        self,
        query: str = "latest",
        *,
        root: str | Path | None = None,
        search_all: bool = True,
        include_archived: bool = False,
    ) -> tuple[SessionRecord, list[ModelMessage], list[Todo]]:
        """Load a saved session's metadata, validated Pydantic AI messages, and todos."""
        rec = self.find(query, root=root, search_all=search_all, include_archived=include_archived)
        raw = _read_all(Path(rec.path))
        try:
            messages = list(ModelMessagesTypeAdapter.validate_python(raw.get("messages") or []))
        except ValueError:
            raise DamagedChat(f"The messages of this chat can't be read, its file is damaged: {rec.path}") from None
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
        include_archived: bool = False,
    ) -> SessionRecord:
        """Restore a saved session's history and todos into a Harness."""
        rec, messages, todos = self.load(
            query, root=harness.workspace.root, search_all=search_all, include_archived=include_archived
        )
        self._put(harness, messages, todos)
        self.opened(harness, rec)
        return rec

    @staticmethod
    def _put(harness: "Harness", messages: list[ModelMessage], todos: list[Todo]) -> None:
        if callable(forget := getattr(harness, "clear", None)):
            forget(keep_changes=True)               # wishes, proofs and errors of the chat before are not those of this one
        harness.history = messages
        harness.ce.freshness = type(harness.ce.freshness)()
        if hasattr(harness, "_warm_cache") and isinstance(harness._warm_cache, dict):
            harness._warm_cache.clear()
        if hasattr(harness, "_last_response_spec"):
            harness._last_response_spec = ""
        harness.ce.todos.items = todos
        harness.ce._emit("todos", harness.ce.todos.event())

    @staticmethod
    def opened(harness: "Harness", rec: SessionRecord) -> None:
        """An archived chat that is opened stays archived until something new is said in it: see `_save`."""
        harness.__dict__.setdefault("seen_saves", {})[rec.path] = rec.save_id
        harness.__dict__.setdefault("moved_chats", {}).pop(rec.path, None)
        harness.opened_chat = rec
        harness.from_archive = (rec.session_id, rec.message_count) if rec.archived else ("", 0)

    def fork_into(self, harness: "Harness", query: str, *, title: str = "", at_turn: int | None = None) -> SessionRecord:
        """Fork a saved session and go on with the fork in this Harness."""
        rec, messages, todos = self.fork(query, root=harness.workspace.root, title=title, at_turn=at_turn)
        self._put(harness, messages, todos)
        self.opened(harness, rec)
        return rec

    def update_meta(
        self,
        query: str,
        *,
        root: str | Path | None = None,
        title: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        set_tags: list[str] | None = None,
    ) -> SessionRecord:
        """Atomically update session metadata (title, pinned, archived, tags) without altering messages or timestamps."""
        fp = Path(self.find(query, root=root, search_all=True).path)
        with _only_one(fp.parent) as mine:
            if not mine:
                raise OSError("Another swax is writing to this folder's chats. Try again.")
            return self._update_meta(fp, title=title, pinned=pinned, archived=archived, add_tags=add_tags,
                                     remove_tags=remove_tags, set_tags=set_tags)

    def _update_meta(
        self,
        fp: Path,
        *,
        title: str | None,
        pinned: bool | None,
        archived: bool | None,
        add_tags: list[str] | None,
        remove_tags: list[str] | None,
        set_tags: list[str] | None,
    ) -> SessionRecord:
        rec = _read_meta(fp)
        if rec is None:
            raise FileNotFoundError(f"This session can't be read any more: {fp.stem}")
        raw = _read_all(fp)
        if not isinstance(raw, dict):
            raise ValueError(f"Corrupt session file: {fp}")

        new_title = rec.title
        if title is not None:
            cleaned_title = plain(title)
            if not cleaned_title:
                raise ValueError("Session title cannot be empty.")
            new_title = cleaned_title[:MAX_TITLE_LEN]

        new_pinned = rec.pinned if pinned is None else bool(pinned)
        new_archived = rec.archived if archived is None else bool(archived)

        cur_tags = normalize_tags(raw.get("tags"))
        if set_tags is not None:
            cur_tags = [normalize_tag(t) for t in set_tags]
            cur_tags = normalize_tags(cur_tags)
        if add_tags:
            for t in add_tags:
                nt = normalize_tag(t)
                if nt not in cur_tags:
                    if len(cur_tags) >= MAX_TAGS_PER_SESSION:
                        raise ValueError(f"Session already has the maximum of {MAX_TAGS_PER_SESSION} tags.")
                    cur_tags.append(nt)
        if remove_tags:
            drop = {normalize_tag(t) for t in remove_tags}
            cur_tags = [t for t in cur_tags if t not in drop]

        raw_messages = raw.get("messages") if isinstance(raw.get("messages"), list) else []
        raw_todos = raw.get("todos") if isinstance(raw.get("todos"), list) else []
        payload = _build_payload(
            session_id=str(raw.get("session_id") or rec.session_id),
            title=new_title,
            root=str(raw.get("root") or rec.root),
            model=str(raw.get("model") or rec.model),
            created_at=str(raw.get("created_at") or rec.created_at),
            updated_at=str(raw.get("updated_at") or rec.updated_at),
            turns=_safe_int(raw.get("turns"), rec.turns),
            tags=cur_tags,
            pinned=new_pinned,
            archived=new_archived,
            forked_from=str(raw.get("forked_from") or rec.forked_from),
            fork_turn=_safe_int(raw.get("fork_turn"), rec.fork_turn),
            todos=raw_todos,
            messages=raw_messages,
            save_id=rec.save_id,
        )
        _paths.write_private(fp, json.dumps(payload, indent=2, ensure_ascii=False))
        return SessionRecord(
            session_id=payload["session_id"],
            title=new_title,
            root=payload["root"],
            model=payload["model"],
            created_at=payload["created_at"],
            updated_at=payload["updated_at"],
            turns=payload["turns"],
            message_count=len(raw_messages),
            todo_count=len(raw_todos),
            path=str(fp),
            tags=list(cur_tags),
            pinned=new_pinned,
            archived=new_archived,
            forked_from=payload["forked_from"],
            fork_turn=payload["fork_turn"],
        )

    def set_pinned(self, query: str, pinned: bool, *, root: str | Path | None = None) -> SessionRecord:
        return self.update_meta(query, root=root, pinned=pinned)

    def set_archived(self, query: str, archived: bool, *, root: str | Path | None = None) -> SessionRecord:
        return self.update_meta(query, root=root, archived=archived)

    def add_tags(self, query: str, tags: list[str], *, root: str | Path | None = None) -> SessionRecord:
        if not tags:
            raise ValueError("Provide at least one tag.")
        return self.update_meta(query, root=root, add_tags=tags)

    def remove_tags(self, query: str, tags: list[str], *, root: str | Path | None = None) -> SessionRecord:
        if not tags:
            raise ValueError("Provide at least one tag to remove.")
        return self.update_meta(query, root=root, remove_tags=tags)

    def rename_title(self, query: str, title: str, *, root: str | Path | None = None) -> SessionRecord:
        return self.update_meta(query, root=root, title=title)

    def _fork_title(self, base_title: str, custom_title: str, at_turn: int | None) -> str:
        if custom_title and custom_title.strip():
            return plain(custom_title)[:MAX_TITLE_LEN]
        clean = re.sub(r"\s*\(fork(?:\s+@t\d+)?\)\s*$", "", (base_title or UNTITLED).strip()) or UNTITLED
        suffix = f" (fork @t{at_turn})" if at_turn is not None else " (fork)"
        return (clean[: max(1, 120 - len(suffix))] + suffix).strip()

    def fork(
        self,
        query: str = "latest",
        *,
        root: str | Path | None = None,
        title: str = "",
        at_turn: int | None = None,
        search_all: bool = True,
    ) -> tuple[SessionRecord, list[ModelMessage], list[Todo]]:
        """Fork a saved session (optionally at 1-based turn `at_turn`) into a new independent session file."""
        src, messages, todos = self.load(query, root=root, search_all=search_all)
        sliced, eff_turn = slice_messages_at_turn(messages, at_turn)
        if not sliced:
            raise ValueError("Cannot fork an empty session.")
        todos = todos_at(sliced, messages, todos)

        target_root = Path(root).resolve() if root is not None else Path(src.root).resolve()
        folder = self.project_dir(target_root)
        with _only_one(folder):
            new_id = self._unique_session_id(folder, label="fork", avoid=src.session_id)
            target = folder / f"{new_id}.json"

            now = _now_iso()
            new_title = self._fork_title(src.title, title, at_turn)
            dumped_messages = as_json(sliced)
            todos_data = [t.model_dump() for t in todos]
            turns = _count_turns(sliced)
            copied_tags = list(src.tags)

            payload = _build_payload(
                session_id=new_id,
                title=new_title,
                root=str(target_root),
                model=src.model,
                created_at=now,
                updated_at=now,
                turns=turns,
                tags=copied_tags,
                pinned=False,
                archived=False,
                forked_from=src.session_id,
                fork_turn=eff_turn,
                todos=todos_data,
                messages=dumped_messages,
            )
            _paths.write_private(target, json.dumps(payload, indent=2, ensure_ascii=False))
        rec = SessionRecord(
            session_id=new_id,
            title=new_title,
            root=str(target_root),
            model=src.model,
            created_at=now,
            updated_at=now,
            turns=turns,
            message_count=len(dumped_messages),
            todo_count=len(todos_data),
            path=str(target),
            tags=copied_tags,
            pinned=False,
            archived=False,
            forked_from=src.session_id,
            fork_turn=eff_turn,
            save_id=payload["save_id"],
        )
        return rec, sliced, todos

    def fork_from_harness(
        self,
        harness: "Harness",
        *,
        source_session_id: str = "",
        title: str = "",
        at_turn: int | None = None,
        messages: list[ModelMessage] | None = None,
    ) -> tuple[SessionRecord, list[ModelMessage]]:
        """Fork the active in-memory Harness (optionally at `at_turn`) without modifying the original session."""
        history = list(harness.history if messages is None else messages)
        if not history:
            raise ValueError("Nothing in conversation history to fork yet.")
        sliced, eff_turn = slice_messages_at_turn(history, at_turn)
        if not sliced:
            raise ValueError("Nothing left in conversation history after slicing to fork.")

        ws_root = harness.workspace.root.resolve()
        folder = self.project_dir(ws_root)
        folder.mkdir(parents=True, exist_ok=True)

        base_title = _first_user_title(sliced)
        copied_tags: list[str] = []
        if source_session_id:
            src_file = folder / f"{_SAFE_ID.sub('-', source_session_id.strip()).strip('-')}.json"
            if src_file.is_file():
                meta = _read_meta(src_file)
                if meta is not None:
                    if meta.title and meta.title != UNTITLED:
                        base_title = meta.title
                    copied_tags = list(meta.tags)

        with _only_one(folder):
            new_id = self._unique_session_id(folder, label="fork", avoid=source_session_id)
            new_title = self._fork_title(base_title, title, at_turn)
            rec = self.save(
                harness,
                session_id=new_id,
                title=new_title,
                messages=sliced,
                tags=copied_tags,
                pinned=False,
                archived=False,
                forked_from=source_session_id,
                fork_turn=eff_turn,
                todos=todos_at(sliced, history, harness.ce.todos.items),
            )
        return rec, sliced

    def search(
        self,
        query: str,
        *,
        root: str | Path | None = None,
        all_projects: bool = False,
        include_archived: bool = False,
        tag: str = "",
        limit: int = 20,
        max_file_bytes: int = MAX_SEARCH_FILE_BYTES,
        skipped: list[SessionRecord] | None = None,
    ) -> list[SessionSearchMatch]:
        """Full-text multi-term AND search across saved session titles and message transcripts. "Words in quotes" must
        stand next to each other. The chats that are too big to be read are added to `skipped`."""
        terms = list(dict.fromkeys(" ".join((phrase or word).lower().split())
                                   for phrase, word in re.findall(r'"([^"]*\S[^"]*)"|(\S+)', query or "")))
        phrases = any(" " in t for t in terms)
        if not terms:
            raise ValueError("Search query cannot be empty.")

        candidates = self.list(
            root=root,
            all_projects=all_projects,
            limit=EVERY,
            include_archived=include_archived,
            tag=tag,
        )
        ranked: list[tuple[tuple[int, int, bool, str], SessionSearchMatch]] = []

        for rec in candidates:
            fp = Path(rec.path)
            try:
                if fp.stat().st_size > max_file_bytes:
                    if skipped is not None:
                        skipped.append(rec)
                    continue
                raw = _read_all(fp)
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(raw, dict):
                continue

            found_terms: set[str] = set()
            total_hits = 0
            best_all_terms: tuple[int, str, str] | None = None   # (turn, role, text)
            best_partial: tuple[int, int, str, str] | None = None  # (distinct_terms, turn, role, text)

            title_low = rec.title.lower()
            title_matched = [t for t in terms if t in title_low]
            if title_matched:
                found_terms.update(title_matched)
                total_hits += len(title_matched)
                if len(title_matched) == len(terms):
                    best_all_terms = (0, "title", rec.title)
                else:
                    best_partial = (len(title_matched), 0, "title", rec.title)

            turn_num = 0
            raw_messages = raw.get("messages")
            if isinstance(raw_messages, list):
                for msg in raw_messages:
                    if not isinstance(msg, dict):
                        continue
                    parts = msg.get("parts")
                    if not isinstance(parts, list):
                        continue
                    if any(isinstance(p, dict) and p.get("part_kind") == "user-prompt"
                           and not _added_while_working(user_text(p.get("content") or "")) for p in parts):
                        turn_num += 1
                    for part in parts:
                        if not isinstance(part, dict):
                            continue
                        role, text = _extract_raw_part_text(part)
                        if not text:
                            continue
                        low = " ".join(text.lower().split()) if phrases else text.lower()       # a phrase may go over two lines
                        matched_here = [t for t in terms if t in low]
                        if not matched_here:
                            continue
                        found_terms.update(matched_here)
                        for t in matched_here:
                            total_hits += low.count(t)
                        if len(matched_here) == len(terms):
                            if best_all_terms is None or best_all_terms[1] == "title":
                                best_all_terms = (turn_num, role or "message", text)
                        elif best_partial is None or len(matched_here) > best_partial[0]:
                            best_partial = (len(matched_here), turn_num, role or "message", text)

            if len(found_terms) < len(terms):
                continue

            if best_all_terms is not None:
                m_turn, m_role, m_text = best_all_terms
                exact_block = 1
            else:
                assert best_partial is not None
                _, m_turn, m_role, m_text = best_partial
                exact_block = 0

            snippet = _make_snippet(m_text, terms)
            match = SessionSearchMatch(
                session=rec,
                turn=m_turn,
                role=m_role,
                snippet=snippet,
                match_count=total_hits,
            )
            ranked.append(((exact_block, total_hits, rec.pinned, rec.updated_at), match))

        ranked.sort(key=lambda item: item[0], reverse=True)
        return [m for _, m in ranked[: max(1, int(limit))]]

    def delete(self, query: str, *, root: str | Path | None = None) -> SessionRecord:
        rec = self.find(query, root=root, search_all=True, guess=False)
        with _only_one(Path(rec.path).parent):
            Path(rec.path).unlink(missing_ok=True)
        return rec
