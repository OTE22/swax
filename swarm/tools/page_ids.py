"""After an edit of a web page or its script: ids the scripts ask for and the page does not have.

`document.getElementById("form-absence")` is null when no such form was written. Then the button does nothing, no test of the server
notices, and the work looks done. This reads the files only. It says nothing when it can't be sure: templates, frameworks, packed files.
"""

from __future__ import annotations

import re
from pathlib import Path

MOST_BYTES, MOST_PAGES, MOST_SHOWN = 600_000, 30, 20

_ID = r"[A-Za-z][\w-]*"
_IN_PAGE = re.compile(rf"""(?<![\w-])id\s*=\s*(?:\\?["']({_ID})\\?["']|({_ID})(?=[\s>/]))""")
_MADE = re.compile(rf"""(?:\.id\s*=|(?<![\w-])id\s*:|["']id["']\s*,)\s*["'`]({_ID})["'`]""")
_MADE_UP = re.compile(r"""(?:(?<!dataset)\.id\s*=(?!=)|setAttribute\(\s*["']id["']\s*,|(?<![\w-])id=\\?["']?)\s*(?:[`"']?[\w-]*\$\{|[A-Za-z_$][\w$.]*\s*[;,)}+]|["'][\w-]*["']\s*\+)""")
_SRC = re.compile(r"""<script\b[^>]*\bsrc\s*=\s*["']?([^"'\s>]+)""", re.I)
_INLINE = re.compile(r"<script\b(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>", re.I | re.S)
_HELPER = re.compile(r"""(?:function\s+([\w$]+)\s*\(\s*(\w+)\s*\)\s*\{\s*return\s+|(?:const|let|var)\s+([\w$]+)\s*=\s*\(?\s*(\w+)\s*\)?\s*=>\s*)document\.getElementById\(\s*(\w+)\s*\)""")
_COMMENT = re.compile(r"/\*.*?\*/|(?<![:\"'`\\])//[^\n]*", re.S)
_TEMPLATE = re.compile(r"\{\{|\{%|<%|<\?php|\bng-app\b|\bv-app\b|id=[\"'](?:root|app|__next)[\"']>\s*</div>")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.stat().st_size <= MOST_BYTES else ""
    except OSError:
        return ""


def _scripts(page: Path, text: str) -> list[Path] | None:
    """The page's own scripts; None if one of them can't be found, as it may make the ids."""
    out = []
    for src in _SRC.findall(text):
        src = src.split("?")[0].split("#")[0]
        if re.match(r"(?:[a-z]+:)?//", src, re.I):              # a library from elsewhere
            continue
        found = next((p for p in (page.parent / src.lstrip("/"), page.parent.parent / src.lstrip("/")) if p.is_file()), None)
        if found is None or found.stat().st_size > MOST_BYTES:
            return None
        out.append(found.resolve())
    return out


def _asked(code: str, helpers: set[str]) -> set[str]:
    names = "|".join(["getElementById", *map(re.escape, sorted(helpers))])
    calls = re.findall(rf"""(?<![\w$])(?:{names})\(\s*["'`]({_ID})["'`]\s*\)(?!\s*\?\.)""", code)
    return {*calls, *re.findall(rf"""\bquerySelector\(\s*["'`]#({_ID})["'`]\s*\)(?!\s*\?\.)""", code)}


def missing(edited: Path) -> str:
    """A note for the model about the pages that this file is part of, or ""."""
    edited, kind = edited.resolve(), edited.suffix.lower()
    if kind in (".html", ".htm"):
        pages = [edited]
    elif kind in (".js", ".mjs") and not edited.name.endswith(".min.js"):
        pages = [p for folder in (edited.parent, edited.parent.parent) for p in sorted(folder.glob("*.htm*"))[:MOST_PAGES]]
    else:
        return ""
    lacking: list[tuple[str, set[str]]] = []
    asked: set[str] = set()
    for page in pages:
        text = _read(page)
        if not text or _TEMPLATE.search(text) or (scripts := _scripts(page, text)) is None or (kind not in (".html", ".htm") and edited not in scripts):
            continue
        codes = {p: _COMMENT.sub(" ", _read(p)) for p in scripts}
        codes[page] = _COMMENT.sub(" ", "\n".join(_INLINE.findall(text)))
        everything = "\n".join(codes.values())
        if re.search(r"^\s*import\s", everything, re.M) or _MADE_UP.search(everything):     # more code than this, or ids put together
            continue
        helpers = {m[0] or m[2] for m in _HELPER.findall(everything) if (m[1] or m[3]) == m[4]}
        there = {a or b for a, b in _IN_PAGE.findall(text + everything)} | set(_MADE.findall(everything))
        wanted = _asked(everything if kind in (".html", ".htm") else codes[edited], helpers)
        asked |= wanted
        lacking.append((page.name, wanted - there))
    if not lacking:
        return ""
    nowhere = set.intersection(*(ids for _, ids in lacking))        # a script may serve several pages, each with a part of the ids
    if not nowhere:
        return ""
    shown = ", ".join(sorted(nowhere)[:MOST_SHOWN]) + (f" and {len(nowhere) - MOST_SHOWN} more" if len(nowhere) > MOST_SHOWN else "")
    whose = "The scripts of this page ask" if kind in (".html", ".htm") else f"{edited.name} asks"
    return (f"\n⚠ {whose} for ids that are not in {' or '.join(name for name, _ in lacking[:3])}: {shown}. "
            "Such a call gives null, so its button or form does nothing. Add the elements, or correct the names.")
