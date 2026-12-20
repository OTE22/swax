"""File search tools for the agent: grep (content) and glob (names).

Written in Python because the agent's shell is cmd.exe, which has no grep/find.
Both skip heavy or generated folders, cap their output, and return paths
relative to the working directory with forward slashes.
"""

import os
import re
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".ego",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "dist", "build"}
MAX_FILE_BYTES = 2_000_000   # skip bigger files (logs, dumps)
MAX_LINE_CHARS = 200         # cut long matching lines (minified code)


def _rel(path):
    try:
        return Path(path).resolve().relative_to(Path.cwd()).as_posix()
    except ValueError:
        return Path(path).as_posix()


SCRATCH_ROOT = (Path.cwd() / ".agent" / "scratch").resolve()


def _walk(root):
    """Yield every file under root, skipping SKIP_DIRS.

    The scratch folder (saved tool outputs) is skipped too, unless the search
    starts inside it, so old outputs don't show up as matches in the code.
    """
    root = Path(root)
    if root.is_file():
        yield root
        return
    in_scratch = root.resolve().is_relative_to(SCRATCH_ROOT)
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and
                         (in_scratch or (Path(folder) / d).resolve() != SCRATCH_ROOT))
        for name in sorted(files):
            yield Path(folder) / name


def _is_text(path):
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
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


def grep(pattern: str, path: str = ".", glob: str = "", ignore_case: bool = False,
         files_only: bool = False, max_results: int = 100) -> str:
    """Search file contents with a regular expression."""
    try:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        return f"Error: invalid regex {pattern!r}: {exc}"
    root = Path(path)
    if not root.exists():
        return f"Error: path not found: {path}"
    patterns = [p.strip() for p in glob.split(",") if p.strip()]
    max_results = max(1, min(int(max_results), 500))

    by_file = {}          # rel path -> [(line no, text)]
    counts = {}           # rel path -> number of matching lines
    total = shown = 0
    for file in _walk(root):
        if not _glob_match(file, root if root.is_dir() else file, patterns) or not _is_text(file):
            continue
        name = _rel(file)
        try:
            with open(file, encoding="utf-8", errors="replace") as f:
                for number, line in enumerate(f, 1):
                    if not regex.search(line):
                        continue
                    total += 1
                    counts[name] = counts.get(name, 0) + 1
                    if not files_only and shown < max_results:
                        text = line.rstrip("\r\n").strip()
                        if len(text) > MAX_LINE_CHARS:
                            text = text[:MAX_LINE_CHARS] + "…"
                        by_file.setdefault(name, []).append((number, text))
                        shown += 1
        except OSError:
            continue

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
        lines.append(name)
        lines += [f"  {number}: {text}" for number, text in hits]
    return "\n".join(lines)


def _n(count, word):
    return f"{count} {word}" + ("" if count == 1 else ("es" if word.endswith("ch") else "s"))


def glob(pattern: str, path: str = ".", max_results: int = 100) -> str:
    """Find files by name pattern. '*.py' = this folder only, '**/*.py' = all subfolders."""
    root = Path(path)
    if not root.is_dir():
        return f"Error: folder not found: {path}"
    pattern = pattern.replace("\\", "/")
    max_results = max(1, min(int(max_results), 500))
    matches = []
    for file in _walk(root):
        rel = PurePosixPath(file.relative_to(root).as_posix())
        if rel.full_match(pattern) or ("/" not in pattern and "**" in pattern and fnmatch(rel.name, pattern.replace("**", "*"))):
            try:
                matches.append((file.stat().st_mtime, _rel(file)))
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
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "glob":
        print(glob(sys.argv[2]))
    elif len(sys.argv) > 1:
        print(grep(sys.argv[1], *(sys.argv[2:3] or ["."])))
