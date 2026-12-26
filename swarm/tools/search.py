"""File search tools for the agent: grep (content) and glob (names).

Uses native ripgrep (`rg`) when installed for 10x–50x faster content search,
falling back seamlessly to an `os.scandir`-accelerated pure-Python engine.
Both skip heavy or generated folders, cap their output, and return paths
relative to the working directory with forward slashes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path, PurePosixPath

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".ego",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build"}
MAX_FILE_BYTES = 2_000_000   # skip bigger files (logs, dumps)
MAX_LINE_CHARS = 200         # cut long matching lines (minified code)
SEARCH_TIMEOUT = 20.0        # seconds

_RG_BIN: str | None = shutil.which("rg")

from swarm import workspace


def rg_available() -> bool:
    return bool(_RG_BIN) and os.environ.get("SWAX_DISABLE_RG", "0") != "1"


def _rel(path):
    return workspace.current().rel(path)


def _walk_entries(root: Path):
    """Yield `(Path, os.DirEntry | None)` under root using fast `os.scandir`, skipping SKIP_DIRS."""
    if root.is_file():
        yield root, None
        return
    scratch_root = workspace.current().scratch_root.resolve()
    in_scratch = root.resolve().is_relative_to(scratch_root)

    def _recurse(folder: Path):
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            return
        dirs = []
        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if entry.name in SKIP_DIRS:
                    continue
                p = Path(entry.path)
                if not in_scratch and p.resolve() == scratch_root:
                    continue
                dirs.append(p)
            else:
                yield Path(entry.path), entry
        for sub in dirs:
            yield from _recurse(sub)

    yield from _recurse(root)


def _walk(root):
    """Yield every file Path under root, skipping SKIP_DIRS."""
    for p, _ in _walk_entries(Path(root)):
        yield p


def _is_text(path: Path, entry: os.DirEntry | None = None) -> bool:
    try:
        st = entry.stat(follow_symlinks=False) if entry is not None else path.stat()
        if st.st_size > MAX_FILE_BYTES:
            return False
        with open(path, "rb") as f:
            return b"\0" not in f.read(2048)
    except OSError:
        return False


def _glob_match(path, root, patterns):
    """True if the file matches one of the comma-separated name patterns."""
    if not patterns:
        return True
    rel = path.relative_to(root).as_posix() if path != root else path.name
    return any(fnmatch(path.name, p) or fnmatch(rel, p) for p in patterns)


_TOO_SLOW = "the search took longer than {:g} seconds. Use a simpler pattern, or narrow it with path or glob."

# Python can't interrupt its own regex engine, and a pattern that explodes would hang all of swax.
# So the matching runs in a process of its own, which can be stopped.
_PY_SCAN = r'''
import json, re, sys
job = json.load(sys.stdin)
regex = re.compile(job["pattern"], job["flags"])
room, cut, found = job["room"], job["cut"], []
for index, path in enumerate(job["files"]):
    count, hits = 0, []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for number, line in enumerate(f, 1):
                if regex.search(line):
                    count += 1
                    if room > 0:
                        room -= 1
                        text = line.strip()
                        hits.append([number, text[:cut] + "\u2026" if len(text) > cut else text])
    except OSError:
        pass
    if count:
        found.append([index, count, hits])
json.dump(found, sys.stdout)
'''


def _grep_python(regex: re.Pattern, root: Path, patterns: list[str],
                 files_only: bool, max_results: int) -> tuple[dict, dict, int, int]:
    """Backend for machines without ripgrep. Same result as `_grep_rg`."""
    base = root if root.is_dir() else root.parent
    files = [file for file, entry in _walk_entries(root)
             if _glob_match(file, base, patterns) and _is_text(file, entry)]
    if not files:
        return {}, {}, 0, 0
    job = {"pattern": regex.pattern, "flags": regex.flags, "files": [os.path.abspath(f) for f in files],
           "room": 0 if files_only else max_results, "cut": MAX_LINE_CHARS}
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", _PY_SCAN], input=json.dumps(job), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=SEARCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ValueError(_TOO_SLOW.format(SEARCH_TIMEOUT)) from None
    if proc.returncode:
        raise ValueError(f"the search failed: {proc.stderr.strip()[-300:]}")
    by_file, counts = {}, {}
    for index, count, hits in json.loads(proc.stdout):
        name = _rel(files[index])
        counts[name] = count
        if hits:
            by_file[name] = [tuple(h) for h in hits]
    return by_file, counts, sum(counts.values()), sum(map(len, by_file.values()))


def _grep_rg(pattern: str, root: Path, patterns: list[str], ignore_case: bool,
             files_only: bool, max_results: int) -> tuple[dict, dict, int, int] | None:
    """Fast ripgrep backend. Returns `(by_file, counts, total, shown)` or None to fall back."""
    if not rg_available():
        return None
    cmd = [
        _RG_BIN,
        "--no-heading",
        "--line-number",
        "--color", "never",
        "--no-ignore",
        "--hidden",
        "--max-filesize", f"{MAX_FILE_BYTES}",
        "--with-filename",
    ]
    if ignore_case:
        cmd.append("-i")
    for skip in SKIP_DIRS:
        cmd.extend(["-g", f"!{skip}/**", "-g", f"!**/{skip}/**"])
    scratch_root = workspace.current().scratch_root.resolve()
    if not root.resolve().is_relative_to(scratch_root):
        try:
            rel_scratch = scratch_root.relative_to(root.resolve()).as_posix()
            cmd.extend(["-g", f"!{rel_scratch}/**"])
        except ValueError:
            pass
    for pat in patterns:
        cmd.extend(["-g", pat])
    cmd.extend(["--", pattern, str(root)])
    try:
        # rg exits 0 (matches), 1 (no matches), 2 (regex/IO error). Its second engine knows look-around and
        # back-references, and gives up on a pattern that explodes, where Python's would hang.
        for extra in ([], ["--pcre2"]):
            proc = subprocess.run(cmd[:1] + extra + cmd[1:], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=SEARCH_TIMEOUT)
            if proc.returncode in (0, 1):
                break
        if proc.returncode == 2 and "limit" in proc.stderr:
            raise ValueError(f"the pattern {pattern!r} takes too long to match. Use a simpler one.")
    except subprocess.TimeoutExpired:
        raise ValueError(_TOO_SLOW.format(SEARCH_TIMEOUT)) from None
    except OSError:
        return None
    if proc.returncode not in (0, 1):
        return None

    by_file: dict[str, list[tuple[int, str]]] = {}
    counts: dict[str, int] = {}
    total = shown = 0
    names: dict[str, str] = {}
    if proc.returncode == 0 and proc.stdout:
        for raw_line in proc.stdout.splitlines():
            # Format on Windows can start with drive letter e.g. E:\path\file.py:12:text
            # Parse by matching :<digits>: from the left after optional drive prefix.
            start = 2 if len(raw_line) > 2 and raw_line[1] == ":" else 0
            c1 = raw_line.find(":", start)
            if c1 < 0:
                continue
            c2 = raw_line.find(":", c1 + 1)
            if c2 < 0:
                continue
            fpath, lno_s, text = raw_line[:c1], raw_line[c1 + 1:c2], raw_line[c2 + 1:]
            if not lno_s.isdigit():
                continue
            name = names.get(fpath) or names.setdefault(fpath, _rel(Path(fpath)))
            total += 1
            counts[name] = counts.get(name, 0) + 1
            if not files_only and shown < max_results:
                clean = text.strip()
                if len(clean) > MAX_LINE_CHARS:
                    clean = clean[:MAX_LINE_CHARS] + "…"
                by_file.setdefault(name, []).append((int(lno_s), clean))
                shown += 1
    return by_file, counts, total, shown


def grep(pattern: str, path: str = ".", glob: str = "", ignore_case: bool = False,
         files_only: bool = False, max_results: int = 100) -> str:
    """Search file contents with a regular expression."""
    if not pattern:
        return "Error: provide a pattern to search for."
    try:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        return f"Error: invalid regex {pattern!r}: {exc}"
    root = workspace.current().path(path)
    if not root.exists():
        return f"Error: path not found: {path}"
    patterns = [p.strip() for p in glob.split(",") if p.strip()]
    max_results = max(1, min(int(max_results), 500))

    rg_res = _grep_rg(pattern, root, patterns, ignore_case, files_only, max_results)
    if rg_res is None:
        rg_res = _grep_python(regex, root, patterns, files_only, max_results)
    by_file, counts, total, shown = rg_res
    from swarm.security.commands import is_secret

    where = f" in {glob}" if glob else ""
    under = "" if path in (".", "./", "") else f" under {path}"
    if not total:
        return f"No matches for /{pattern}/{where}{under}."
    if files_only:
        names = list(counts)[:max_results]
        head = f"{_n(len(counts), 'file')} {'contains' if len(counts) == 1 else 'contain'} /{pattern}/{where}{under}"
        head += f" (showing {len(names)})" if len(names) < len(counts) else ""
        return "\n".join([head + ":"] + [f"{n}  ({_n(counts[n], 'match')})" for n in names])
    head = f"{_n(total, 'match')} in {_n(len(counts), 'file')} for /{pattern}/{where}{under}"
    if shown < total:
        head += f" (showing first {shown}; narrow it with path or glob, or use files_only)"
    lines = [head]
    for name, hits in by_file.items():
        if is_secret(name) and not root.is_file():      # reading such a file needs the user's yes, and this is reading it
            lines.append(f"{name}  ({_n(len(hits), 'match')}, not shown: this file holds secrets. read_file asks the user for it.)")
            continue
        lines.append(name)
        lines += [f"  {number}: {text}" for number, text in hits]
    return "\n".join(lines)


def _n(count, word):
    return f"{count} {word}" + ("" if count == 1 else ("es" if word.endswith("ch") else "s"))


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern:
    """A glob as a regex with PurePath.full_match semantics ('**' = zero or more folders)."""
    parts = [p for p in pattern.split("/") if p not in ("", ".")]
    out = []
    for i, seg in enumerate(parts):
        last = i == len(parts) - 1
        if seg == "**":
            out.append(".*" if last else "(?:[^/]+/)*")
            continue
        rx, j = "", 0
        while j < len(seg):
            c = seg[j]
            if c == "*":
                rx += "[^/]*"
            elif c == "?":
                rx += "[^/]"
            elif c == "[" and (k := seg.find("]", j + 2 if seg[j + 1:j + 2] in ("!", "]") else j + 1)) != -1:
                body = seg[j + 1:k]
                rx += "[" + ("^" + body[1:] if body.startswith("!") else body).replace("\\", "\\\\") + "]"
                j = k
            else:
                rx += re.escape(c)
            j += 1
        out.append(rx + ("" if last else "/"))
    return re.compile("".join(out), re.DOTALL)


def _full_match(rel: PurePosixPath, pattern: str) -> bool:
    """PurePath.full_match, which only exists on Python 3.13+."""
    if hasattr(rel, "full_match"):
        return rel.full_match(pattern)
    return _glob_regex(pattern).fullmatch(rel.as_posix()) is not None


def glob(pattern: str, path: str = ".", max_results: int = 100) -> str:
    """Find files by name pattern. '*.py' = this folder only, '**/*.py' = all subfolders."""
    root = workspace.current().path(path)
    if not root.is_dir():
        return f"Error: folder not found: {path}"
    pattern = pattern.replace("\\", "/")
    max_results = max(1, min(int(max_results), 500))
    matches = []
    for file, entry in _walk_entries(root):
        rel = PurePosixPath(file.relative_to(root).as_posix())
        if _full_match(rel, pattern) or ("/" not in pattern and "**" in pattern and fnmatch(rel.name, pattern.replace("**", "*"))):
            try:
                st = entry.stat(follow_symlinks=False) if entry is not None else file.stat()
                matches.append((st.st_mtime, _rel(file)))
            except OSError:
                continue
    if not matches:
        hint = " Use **/ to search subfolders, e.g. **/*.py." if "**" not in pattern else ""
        under = "" if path in (".", "./", "") else f" under {path}"
        return f"No files match {pattern!r}{under}.{hint}"
    matches.sort(reverse=True)
    shown = matches[:max_results]
    head = f"{_n(len(matches), 'file')} {'matches' if len(matches) == 1 else 'match'} {pattern!r} (newest first"
    head += f", showing {len(shown)})" if len(shown) < len(matches) else ")"
    return "\n".join([head] + [name for _, name in shown])


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "glob":
        print(glob(sys.argv[2]))
    elif len(sys.argv) > 1:
        print(grep(sys.argv[1], *(sys.argv[2:3] or ["."])))
