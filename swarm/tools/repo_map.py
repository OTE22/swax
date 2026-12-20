"""Fast AST & Symbol Repo Map (`repo_map` tool).

Extracts classes, methods, functions, interfaces, structs, and signatures across the workspace
using Python's stdlib `ast` (for .py) and fast regex extractors (for TS/JS, Go, Rust, Java, C#),
cached incrementally by `(path, mtime)` so repeat lookups are near-instant.
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

from swarm import paths as _paths
from swarm import workspace

SKIP_DIRS = {
    ".git", ".agent", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", ".next", "target",
}

_SYMBOL_CACHE: dict[tuple[str, int, int], list[str]] = {}
_DISK_LOADED = False
_DISK_CACHE: dict[str, dict] = {}
_DISK_DIRTY = False


def _repo_cache_path() -> Path:
    return _paths.swax_home() / "cache" / "repo_map.json"


def _ensure_disk_loaded() -> None:
    global _DISK_LOADED, _DISK_CACHE
    if _DISK_LOADED:
        return
    _DISK_LOADED = True
    try:
        p = _repo_cache_path()
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _DISK_CACHE = raw
    except Exception:
        _DISK_CACHE = {}


def _flush_disk_cache() -> None:
    global _DISK_DIRTY
    if not _DISK_DIRTY:
        return
    _DISK_DIRTY = False
    try:
        p = _repo_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        # Cap disk cache size to 5,000 files so it stays tiny and fast to load
        if len(_DISK_CACHE) > 5000:
            for k in list(_DISK_CACHE.keys())[:-4000]:
                _DISK_CACHE.pop(k, None)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(_DISK_CACHE, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        pass


def reset_cache() -> None:
    """Clear in-memory symbol caches (used in benchmarks/tests)."""
    global _DISK_LOADED, _DISK_DIRTY
    _SYMBOL_CACHE.clear()
    _DISK_CACHE.clear()
    _DISK_LOADED = False
    _DISK_DIRTY = False

_TS_JS_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:(class|interface|type|enum|function)\s+([A-Za-z_][A-Za-z0-9_]*)"
    r"|(?:const|let)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)"
)
_GO_RE = re.compile(
    r"^\s*(?:func\s+(?:\([^)]+\)\s*)?([A-Za-z_][A-Za-z0-9_]*\([^)]*\))"
    r"|type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface))"
)
_RUST_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?"
    r"(fn|struct|enum|trait|impl)\s+([A-Za-z_][A-Za-z0-9_:<>, ]*)"
)
_JAVA_CS_RE = re.compile(
    r"^\s*(?:public|private|protected|internal)\s+(?:static\s+)?(?:async\s+)?"
    r"(class|interface|record|enum)\s+([A-Za-z_][A-Za-z0-9_]*)"
)

SUPPORTED_EXTS = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs", ".java", ".cs"}


def _py_args(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = [a.arg for a in fn.args.args if a.arg != "self"]
    if fn.args.vararg:
        args.append("*" + fn.args.vararg.arg)
    if fn.args.kwarg:
        args.append("**" + fn.args.kwarg.arg)
    if len(args) > 5:
        return ", ".join(args[:5]) + ", …"
    return ", ".join(args)


def _extract_python(text: str) -> list[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases[:2]] if node.bases else []
            b_str = f"({', '.join(bases)})" if bases else ""
            out.append(f"L{node.lineno}: class {node.name}{b_str}")
            methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and not n.name.startswith("__")]
            for m in methods[:12]:
                prefix = "async " if isinstance(m, ast.AsyncFunctionDef) else ""
                out.append(f"  L{m.lineno}: {prefix}def {m.name}({_py_args(m)})")
            if len(methods) > 12:
                out.append(f"  … (+{len(methods) - 12} methods)")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            out.append(f"L{node.lineno}: {prefix}def {node.name}({_py_args(node)})")
    return out


def _extract_regex(text: str, ext: str) -> list[str]:
    pattern = {
        ".go": _GO_RE,
        ".rs": _RUST_RE,
        ".java": _JAVA_CS_RE,
        ".cs": _JAVA_CS_RE,
    }.get(ext, _TS_JS_RE)
    out: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        m = pattern.match(line)
        if not m:
            continue
        groups = [g.strip() for g in m.groups() if g]
        if groups:
            out.append(f"L{lineno}: {' '.join(groups)[:90]}")
            if len(out) >= 25:
                out.append("… (more symbols)")
                break
    return out


def extract_symbols(file_path: Path) -> list[str]:
    global _DISK_DIRTY
    try:
        st = file_path.stat()
    except OSError:
        return []
    if st.st_size > 512_000:
        return []
    resolved = str(file_path.resolve())
    key = (resolved, st.st_mtime_ns, st.st_size)
    if key in _SYMBOL_CACHE:
        return _SYMBOL_CACHE[key]
    _ensure_disk_loaded()
    cached = _DISK_CACHE.get(resolved)
    if (
        cached
        and cached.get("mtime_ns") == st.st_mtime_ns
        and cached.get("size") == st.st_size
        and isinstance(cached.get("syms"), list)
    ):
        syms = cached["syms"]
        _SYMBOL_CACHE[key] = syms
        return syms
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    ext = file_path.suffix.lower()
    syms = _extract_python(text) if ext == ".py" else _extract_regex(text, ext)
    _SYMBOL_CACHE[key] = syms
    _DISK_CACHE[resolved] = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "syms": syms}
    _DISK_DIRTY = True
    return syms


def repo_map(path: str = ".", max_files: int = 60, max_chars: int = 12_000) -> str:
    """Return a compact AST/symbol map of classes, functions, and signatures across the workspace."""
    ws = workspace.current()
    root = ws.path(path).resolve()
    if not root.exists():
        return f"Error: path not found: {path}"

    files: list[Path] = []
    if root.is_file():
        files = [root]
    else:
        def walk(folder: Path) -> None:
            if len(files) >= max_files * 3:
                return
            try:
                entries = sorted(folder.iterdir(), key=lambda p: (p.is_dir(), p.name.lower()))
            except OSError:
                return
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if entry.name in SKIP_DIRS:
                        continue
                    walk(entry)
                elif entry.is_file() and entry.suffix.lower() in SUPPORTED_EXTS:
                    files.append(entry)

        walk(root)

    lines: list[str] = [f"# Repo Symbol Map ({ws.rel(root) or '.'})"]
    total_chars = len(lines[0])
    shown_files = 0
    for fp in files:
        if shown_files >= max(1, int(max_files)):
            lines.append(f"… (stopped at max_files={max_files}; pass a narrower `path` to inspect more)")
            break
        syms = extract_symbols(fp)
        if not syms:
            continue
        rel = ws.rel(fp)
        block = f"\n{rel}\n" + "\n".join(f"  {s}" for s in syms)
        if total_chars + len(block) > max_chars:
            lines.append(f"\n… (truncated at {max_chars} chars; pass a subdirectory `path` for details)")
            break
        lines.append(block)
        total_chars += len(block)
        shown_files += 1

    _flush_disk_cache()
    if shown_files == 0:
        return f"No supported source symbols found in {path}."
    return "\n".join(lines)
