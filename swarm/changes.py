"""Per-File & Per-Hunk Change Review and Selective Revert Engine (`swarm/changes.py`).

Lets developers review every file modified by swax (or in `git diff HEAD`), inspect each
individual hunk with exact line numbers, and selectively Keep or Revert a single hunk or
whole file — without losing good edits in the same file or turn.

Works in BOTH git repositories and plain non-git directories.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from swarm import shared_files
from swarm.security import commands as _sec_commands
from swarm.security import own_git

DEFAULT_CONTEXT = 3
MAX_HUNK_LINES_PREVIEW = 80
_EXACT_LINES = 4_000            # longer than this, after what is the same at both ends is off: compared the quick way


class ChangeError(ValueError):
    """Raised when a file or hunk cannot be safely reviewed or reverted."""


@dataclass(frozen=True)
class Hunk:
    """One contiguous diff hunk with exact 0-indexed line slices for lossless reverse-patching."""

    index: int                      # 1-based display index
    old_start: int                  # 0-indexed slice start in old_lines
    old_end: int                    # 0-indexed slice end (exclusive) in old_lines
    new_start: int                  # 0-indexed slice start in new_lines
    new_end: int                    # 0-indexed slice end (exclusive) in new_lines
    added: int
    removed: int
    header: str
    lines: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "old_start": self.old_start,
            "old_end": self.old_end,
            "new_start": self.new_start,
            "new_end": self.new_end,
            "added": self.added,
            "removed": self.removed,
            "header": self.header,
            "lines": [dict(l) for l in self.lines],
        }


def _norm_lines(text: str | None) -> list[str]:
    if not text:
        return []
    # not splitlines: that also cuts at form feeds and other signs inside a row
    return re.findall(r"[^\n]*\n|[^\n]+\Z", text.replace("\r\n", "\n").replace("\r", "\n"))


def extract_hunks(before: str | None, after: str | None, *, context: int = DEFAULT_CONTEXT) -> list[Hunk]:
    """Compute exact, independently revertible diff hunks between `before` and `after`."""
    old_lines = _norm_lines(before)
    new_lines = _norm_lines(after)
    if old_lines == new_lines:
        return []
    matcher = _compared(old_lines, new_lines)
    hunks: list[Hunk] = []
    for idx, group in enumerate(matcher.get_grouped_opcodes(max(0, int(context))), 1):
        i1, i2 = group[0][1], group[-1][2]
        j1, j2 = group[0][3], group[-1][4]
        old_count = i2 - i1
        new_count = j2 - j1
        old_disp = i1 + 1 if old_count else i1
        new_disp = j1 + 1 if new_count else j1
        header = f"@@ -{old_disp},{old_count} +{new_disp},{new_count} @@"
        added = 0
        removed = 0
        view_lines: list[dict[str, Any]] = []
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                for offset, line in enumerate(old_lines[a1:a2]):
                    view_lines.append({
                        "type": " ",
                        "old_ln": a1 + offset + 1,
                        "new_ln": b1 + offset + 1,
                        "text": line.rstrip("\n"),
                    })
            if tag in ("replace", "delete"):
                for offset, line in enumerate(old_lines[a1:a2]):
                    removed += 1
                    view_lines.append({
                        "type": "-",
                        "old_ln": a1 + offset + 1,
                        "new_ln": None,
                        "text": line.rstrip("\n"),
                    })
            if tag in ("replace", "insert"):
                for offset, line in enumerate(new_lines[b1:b2]):
                    added += 1
                    view_lines.append({
                        "type": "+",
                        "old_ln": None,
                        "new_ln": b1 + offset + 1,
                        "text": line.rstrip("\n"),
                    })
        hunks.append(Hunk(
            index=idx,
            old_start=i1,
            old_end=i2,
            new_start=j1,
            new_end=j2,
            added=added,
            removed=removed,
            header=header,
            lines=tuple(view_lines),
        ))
    return hunks


def _compared(old: list[str], new: list[str]) -> difflib.SequenceMatcher:
    """Both versions compared. What is the same at the start and at the end is left out first, and what is still very long is
    compared with the rows that come again and again as filling: otherwise a file with 30,000 rows takes minutes."""
    least = min(len(old), len(new))
    head = next((n for n in range(least) if old[n] != new[n]), least)
    tail = next((n for n in range(least - head) if old[-1 - n] != new[-1 - n]), least - head)
    a, b = old[head:len(old) - tail], new[head:len(new) - tail]
    if max(len(a), len(b)) > _EXACT_LINES:
        ops = _by_blocks(a, b)
    else:
        ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    out = [("equal", 0, head, 0, head)] if head else []
    out += [(tag, i1 + head, i2 + head, j1 + head, j2 + head) for tag, i1, i2, j1, j2 in ops]
    if tail:
        out.append(("equal", len(old) - tail, len(old), len(new) - tail, len(new)))
    joined: list[tuple[str, int, int, int, int]] = []
    for op in out:                              # two equal stretches side by side are one
        if joined and op[0] == joined[-1][0] == "equal":
            joined[-1] = ("equal", joined[-1][1], op[2], joined[-1][3], op[4])
        else:
            joined.append(op)
    done = difflib.SequenceMatcher(None, [], [])
    done.opcodes = joined
    return done


def _by_blocks(a: list[str], b: list[str], reach: int = 200) -> list[tuple[str, int, int, int, int]]:
    """A quick comparison of two very long versions: walks both at once and looks at most `reach` rows ahead for the place where
    they go on together (three rows in a row that are the same). Always right, if not always the shortest."""
    ops: list[tuple[str, int, int, int, int]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i0, j0 = i, j
            while i < len(a) and j < len(b) and a[i] == b[j]:
                i, j = i + 1, j + 1
            ops.append(("equal", i0, i, j0, j))
            continue
        meet = next(((i + k - d, j + d) for k in range(1, 2 * reach) for d in range(max(0, k - reach), min(k, reach) + 1)
                     if i + k - d < len(a) and j + d < len(b) and a[i + k - d:i + k - d + 3] == b[j + d:j + d + 3]), None)
        if meet is None:
            break
        ops.append(("replace" if meet[0] > i and meet[1] > j else "delete" if meet[0] > i else "insert", i, meet[0], j, meet[1]))
        i, j = meet
    if i < len(a) or j < len(b):
        ops.append(("replace" if i < len(a) and j < len(b) else "delete" if i < len(a) else "insert", i, len(a), j, len(b)))
    return ops


def apply_hunk_revert(before: str | None, after: str | None, hunk_index: int, *, context: int = DEFAULT_CONTEXT) -> str:
    """Return the updated text obtained by reverting ONLY 1-based `hunk_index` from `after` back to `before`."""
    hunks = extract_hunks(before, after, context=context)
    if not hunks:
        raise ChangeError("No differences remain to revert.")
    if not (1 <= hunk_index <= len(hunks)):
        raise ChangeError(f"Hunk #{hunk_index} out of range (1..{len(hunks)}).")
    h = hunks[hunk_index - 1]
    old_lines = _norm_lines(before)
    new_lines = _norm_lines(after)
    reverted = new_lines[:h.new_start] + old_lines[h.old_start:h.old_end] + new_lines[h.new_end:]
    return "".join(reverted)


def _safe_workspace_file(root: Path, rel_or_abs: str) -> tuple[Path, str]:
    """Validate that target path stays inside `root`, is not a symlink, and is not a protected security file."""
    r = root.resolve()
    raw = (rel_or_abs or "").strip()
    if not raw or "\x00" in raw:
        raise ChangeError("Invalid file path.")
    cand = Path(raw)
    target = cand if cand.is_absolute() else (r / cand)
    if target.is_symlink():
        raise ChangeError(f"Refusing to modify symlink: {raw}")
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise ChangeError(f"Cannot resolve path {raw}: {exc}") from None
    if not resolved.is_relative_to(r):
        raise ChangeError(f"Path escapes workspace root: {raw}")
    rel = resolved.relative_to(r).as_posix()
    if (_sec_commands.is_swax_security_config(str(resolved)) or _sec_commands.is_swax_security_config(rel)
            or _sec_commands.is_protected_config(rel, r)):
        raise ChangeError(f"Refusing to modify protected swax config file: {rel}")
    return resolved, rel


def _bytes_of(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _shown(raw: bytes | None) -> str | None:
    """The text a person is shown. Only for looking: what is written back are always the bytes themselves."""
    if raw is None:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")            # every byte is a letter there, so no two different rows look the same
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _mark(raw: bytes | None) -> str:
    return "" if raw is None else hashlib.sha256(raw).hexdigest()


def _rows(raw: bytes | None) -> list[bytes]:
    """The rows with their own line ends, cut at the same places as `_norm_lines` cuts the text that is shown."""
    return re.findall(rb"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+\Z", raw or b"")


def _line_end(raw: bytes | None) -> bytes | None:
    """The line end of a file that has only one kind. None: several kinds, or none at all."""
    crlf, lf = (raw or b"").count(b"\r\n"), (raw or b"").count(b"\n")
    return None if not lf or (b"\r" in (raw or b"").replace(b"\r\n", b"")) else b"\r\n" if crlf == lf else b"\n" if not crlf else None


def _with_line_end(rows: list[bytes], end: bytes | None) -> list[bytes]:
    return rows if end is None else [row.rstrip(b"\r\n") + end if row.endswith((b"\n", b"\r")) else row for row in rows]


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _without_hunk(before: bytes | None, after: bytes | None, hunk_index: int) -> bytes:
    """`after` with only this change taken back, as bytes: the letters and line ends of every other row stay as they are."""
    was, now = before or b"", after or b""
    if b"\x00" in was or b"\x00" in now:
        raise ChangeError("This is not a text file, so it can only be taken back as a whole.")
    if after is not None and was and _is_utf8(was) != _is_utf8(now):
        raise ChangeError("The file has another text encoding than before, so single changes can't be taken back. Take back the whole file.")
    hunks = extract_hunks(_shown(before), _shown(after))
    if not hunks:
        raise ChangeError("No differences remain to revert.")
    if not (1 <= hunk_index <= len(hunks)):
        raise ChangeError(f"Hunk #{hunk_index} out of range (1..{len(hunks)}).")
    h = hunks[hunk_index - 1]
    old, new = _rows(before), _rows(after)
    # swax wrote the whole file with other line ends: it gets the ones back that it had
    end = _line_end(before)
    if end is not None and _line_end(after) not in (None, end):
        new = _with_line_end(new, end)
    return b"".join(new[:h.new_start] + old[h.old_start:h.old_end] + new[h.new_end:])


def _write_bytes(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise ChangeError(f"Refusing to write through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _git_head_bytes(root: Path, rel: str) -> tuple[bool, bytes | None]:
    """Return `(is_git_repo, the file in the last commit or None)`. `root` may be a folder inside the repository."""
    try:
        check = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(root), capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
        )
        if check.returncode != 0:
            return False, None
        proc = subprocess.run(
            own_git.argv(root, "show", f"HEAD:./{rel}"),
            cwd=str(root), capture_output=True, timeout=8, stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            return True, None
        return True, proc.stdout
    except Exception:
        return False, None


def git_changed_files(root: Path) -> list[dict[str, Any]]:
    """Fallback change list from `git status --porcelain` when reviewing working-tree edits outside session tracking."""
    try:
        ask = {"cwd": str(root), "capture_output": True, "timeout": 10, "stdin": subprocess.DEVNULL}
        # git names every file from the top of the repository, which may be above this folder
        top = subprocess.run(["git", "rev-parse", "--show-prefix"], **ask)
        proc = subprocess.run(own_git.argv(root, "--no-optional-locks", "status", "--porcelain", "-z", "-uall", "--", "."), **ask)
        if proc.returncode != 0 or top.returncode != 0:
            return []
    except Exception:
        return []
    prefix = top.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
    out: list[dict[str, Any]] = []
    entries = iter(proc.stdout.decode("utf-8", errors="replace").split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        code, rel = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            next(entries, None)                 # the name it had before
        if not rel.startswith(prefix):
            continue
        try:
            resolved, clean_rel = _safe_workspace_file(root, rel[len(prefix):])
            _, was = _git_head_bytes(root, clean_rel)
            now = _bytes_of(resolved)
        except (ChangeError, OSError):
            continue
        before, after = _shown(was), _shown(now)
        if before == after:
            continue
        hunks = extract_hunks(before, after)
        added = sum(h.added for h in hunks)
        removed = sum(h.removed for h in hunks)
        out.append({
            "path": str(resolved),
            "name": clean_rel,
            "source": "git",
            "created": before is None or code == "??",
            "deleted": after is None,
            "added": added,
            "removed": removed,
            "hunk_count": len(hunks),
            "hunks": [h.to_dict() for h in hunks],
            "before": before,
            "after": after,
        })
    return out


@dataclass
class TrackedFile:
    path: Path
    rel: str
    raw: bytes | None               # as it was before swax changed it. None: swax made it
    written: str | None = None      # what it was right after the last edit of swax
    others: bool = False            # somebody else wrote in it between two edits of swax

    @property
    def before(self) -> str | None:
        return _shown(self.raw)


class ChangeTracker:
    """Thread-safe per-session tracker recording pre-edit baselines for selective file & hunk review."""

    def __init__(self) -> None:
        self.window: shared_files.Window | None = None
        self._lock = threading.Lock()
        self._files: dict[str, TrackedFile] = {}   # normalized rel -> TrackedFile
        self._turn_files: set[str] = set()         # rels touched in the current turn (for Verification Gates)
        self.listed: tuple[bool, list[str]] | None = None      # the list the user saw last (with git or not): its numbers count
        self._looked: dict[str, str] = {}          # what a file was when its changes were shown with their numbers

    def begin_turn(self) -> None:
        with self._lock:
            self._turn_files.clear()

    def turn_edited_files(self) -> list[str]:
        with self._lock:
            return sorted(self._turn_files)

    def record_before_edit(self, root: Path, raw_path: str, *, now: bool = False) -> None:
        """Snapshot original disk contents the FIRST time a file is edited in this session. `now`: the edit follows at once.
        What was there when the user was asked may be another text."""
        try:
            resolved, rel = _safe_workspace_file(root, raw_path)
        except ChangeError:
            return
        if resolved.is_dir():
            return
        with self._lock:
            self._turn_files.add(rel)
            raw = _bytes_of(resolved)
            if (known := self._files.get(rel)) is not None and raw != known.raw:
                if now and known.written is None:   # swax has not written it yet, only asked whether it may
                    known.raw = raw
                known.others = known.others or (known.written is not None and known.written != _mark(raw))
                return
            self._files[rel] = TrackedFile(path=resolved, rel=rel, raw=raw)

    def record_after_edit(self, root: Path, raw_path: str) -> None:
        """What swax has just written. Whatever differs from it later was written by somebody else."""
        try:
            resolved, rel = _safe_workspace_file(root, raw_path)
            raw = _bytes_of(resolved)
        except (ChangeError, OSError):
            return
        with self._lock:
            if (known := self._files.get(rel)) is not None:
                known.written = _mark(raw)

    def clear(self) -> None:
        with self._lock:
            self._files.clear()
            self._looked.clear()
            self._turn_files.clear()
            self.listed = None

    def keep_file(self, root: Path, file_ref: str) -> bool:
        """Mark one file as reviewed/accepted (removes it from pending changes without altering disk)."""
        rel = self._resolve_tracked_key(root, file_ref)
        with self._lock:
            return self._files.pop(rel, None) is not None

    def keep_all(self) -> int:
        with self._lock:
            kept = list(self._files.values())
            self._files.clear()
        return sum(map(self._differs, kept))

    @staticmethod
    def _differs(tf: TrackedFile) -> bool:
        try:
            return _bytes_of(tf.path) != tf.raw
        except OSError:
            return True

    def _resolve_tracked_key(self, root: Path, file_ref: str) -> str:
        raw = (file_ref or "").strip().replace("\\", "/").removeprefix("./")
        with self._lock:
            if raw in self._files:
                return raw
            exact_ci = [k for k in self._files if k.lower() == raw.lower()]
            if len(exact_ci) == 1:
                return exact_ci[0]
            suffix_hits = [k for k in self._files if k.lower().endswith("/" + raw.lower())]
            if len(suffix_hits) == 1:
                return suffix_hits[0]
            if len(suffix_hits) > 1:
                raise ChangeError(f"Ambiguous file reference `{file_ref}`: matches {', '.join(sorted(suffix_hits))}. Use the full relative path.")
        try:
            _, rel = _safe_workspace_file(root, file_ref)
            return rel
        except ChangeError:
            return raw

    def describe(self, root: Path, *, include_git_fallback: bool = False, include_hunks: bool = True,
                 looking: bool = True) -> list[dict[str, Any]]:
        """Build structured per-file + per-hunk diff summary against live disk contents. `looking`: somebody is shown the numbers
        of the changes, so they count for the file as it is now."""
        with self._lock:
            tracked = list(self._files.values())
        tracked = [tf for tf in tracked if self._differs(tf)]         # the others are not forgotten: swax may be about to write them
        if not tracked and include_git_fallback:
            items = git_changed_files(root)
            if not include_hunks:
                for it in items:
                    it.pop("hunks", None)
            for it in items:
                it.pop("before", None)
                it.pop("after", None)
                if looking and include_hunks:
                    self._looked[it["name"]] = _mark(_bytes_of(Path(it["path"])))
            return items

        out: list[dict[str, Any]] = []
        for tf in sorted(tracked, key=lambda x: x.rel):
            try:
                raw = _bytes_of(tf.path)
            except OSError:
                continue                        # somebody has it open: it is there again the next time
            if raw == tf.raw:
                continue
            if looking and include_hunks:
                self._looked[tf.rel] = _mark(raw)
            after = _shown(raw)
            hunks = extract_hunks(tf.before, after)
            entry: dict[str, Any] = {
                "path": str(tf.path),
                "name": tf.rel,
                "source": "session",
                "created": tf.raw is None,
                "deleted": after is None,
                "added": sum(h.added for h in hunks),
                "removed": sum(h.removed for h in hunks),
                "hunk_count": len(hunks),
            }
            if include_hunks:
                entry["hunks"] = [h.to_dict() for h in hunks]
            out.append(entry)
        return out

    def _baseline_for(self, root: Path, file_ref: str, *, allow_git_fallback: bool = True) -> tuple[Path, str, bytes | None, TrackedFile | None]:
        rel_key = self._resolve_tracked_key(root, file_ref)
        with self._lock:
            tf = self._files.get(rel_key)
        if tf is not None and self._differs(tf):
            return tf.path, tf.rel, tf.raw, tf
        resolved, rel = _safe_workspace_file(root, file_ref)
        if allow_git_fallback:
            in_git, head = _git_head_bytes(root, rel)
            if in_git:
                if head is None and resolved.is_file():
                    raise ChangeError(f"`{rel}` is new and git does not know it, so there is nothing to go back to. Delete it yourself if you want it gone.")
                if head is not None and b"\x00" not in head and _line_end(_bytes_of(resolved)) == b"\r\n" and _line_end(head) == b"\n":
                    head = b"".join(_with_line_end(_rows(head), b"\r\n"))      # git keeps them as \n and gives them out like this here
                return resolved, rel, head, None
        raise ChangeError(f"No tracked baseline for `{file_ref}`.")

    def _only_by_swax(self, tf: TrackedFile | None, now: bytes | None, rel: str) -> None:
        if tf is not None and (tf.others or (tf.written is not None and tf.written != _mark(now))):
            raise ChangeError(f"`{rel}` was also changed by somebody else (you, or a command) after swax wrote it, and that would be lost too. "
                              f"Take back single changes: /changes show {rel}. Or everything: /changes revert {rel} --force.")

    def revert_file(self, root: Path, file_ref: str, *, allow_git_fallback: bool = True, force: bool = False) -> dict[str, Any]:
        """Revert an entire file back to its pre-edit baseline (deletes newly created files). `force`: also when somebody
        else has written in it since."""
        resolved, rel, before, tf = self._baseline_for(root, file_ref, allow_git_fallback=allow_git_fallback)
        with self._held(resolved):
            if not force:
                self._only_by_swax(tf, _bytes_of(resolved), rel)
            if before is None:
                if resolved.is_file():
                    resolved.unlink()
                action = "deleted newly created file"
            else:
                _write_bytes(resolved, before)
                action = "restored original file"
        with self._lock:
            self._files.pop(rel, None)
            self._looked.pop(rel, None)
        return {"name": rel, "action": action, "remaining_hunks": 0}

    def revert_hunk(self, root: Path, file_ref: str, hunk_index: int, *, allow_git_fallback: bool = True) -> dict[str, Any]:
        """Surgically revert ONLY 1-based `hunk_index` in `file_ref`, preserving all other edits in the file."""
        resolved = self._baseline_for(root, file_ref, allow_git_fallback=allow_git_fallback)[0]
        with self._held(resolved):
            return self._revert_hunk(root, file_ref, hunk_index, allow_git_fallback)

    @contextmanager
    def _held(self, file: Path) -> Iterator[None]:
        """No other swax writes it meanwhile, and the others learn who did."""
        try:
            with shared_files.hold(file):
                yield
                if self.window is not None:
                    self.window.wrote(file)
        except shared_files.Busy as exc:
            raise ChangeError(str(exc)) from None

    def _revert_hunk(self, root: Path, file_ref: str, hunk_index: int, allow_git_fallback: bool) -> dict[str, Any]:
        resolved, rel, before, tf = self._baseline_for(root, file_ref, allow_git_fallback=allow_git_fallback)
        now = _bytes_of(resolved)
        looked = self._looked.get(rel)
        if looked is not None and looked != _mark(now):
            raise ChangeError(f"`{rel}` has changed since you looked at its changes, so the numbers are others now. Look again: /changes show {rel}")
        if before is None and now is not None:
            # a file that swax made is one change: taking it back deletes the file
            if hunk_index == 1:
                return self.revert_file(root, rel, allow_git_fallback=allow_git_fallback)
            raise ChangeError(f"Hunk #{hunk_index} out of range (1..1).")
        mine = tf is not None and tf.written is not None and not tf.others and tf.written == _mark(now)
        updated = _without_hunk(before, now, hunk_index)
        rem = extract_hunks(_shown(before), _shown(updated))
        if not rem and before is not None and mine:
            updated = before                    # the last one: exactly as it was
        _write_bytes(resolved, updated)
        with self._lock:
            if looked is not None:
                self._looked[rel] = _mark(updated)
            if mine:
                tf.written = _mark(updated)
            if not rem and updated == (before or b""):
                self._files.pop(rel, None)
                self._looked.pop(rel, None)
        return {
            "name": rel,
            "hunk": hunk_index,
            "action": f"reverted hunk #{hunk_index}",
            "remaining_hunks": len(rem),
        }
