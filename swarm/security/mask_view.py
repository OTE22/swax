"""Shows the user what data masking does (`swarm/security/mask_view.py`). It decides nothing about what is hidden.

    Journal        what went to the model and what came back, as the model saw it, with the real value of each placeholder
    preview(...)   the beginning of a file (CSV, Excel, a database, Word, PDF, a text): as it is, and as the model would get it

A text is given as pieces: "plain words", or [real value, placeholder, kind]. Joining the first of each gives the real text,
joining the second gives what the model has. This holds real values, so it goes to the user's own screen and nowhere else.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic_ai.messages import BaseToolCallPart, TextPart, ThinkingPart, ToolReturnPart, UserPromptPart

from swarm.context import documents

MOST_STEPS, MOST_TEXT = 60, 20_000
ROWS, READ = 50, 5_000_000                          # shown; bytes of a text that are looked through
FILE = re.compile(r'<file uri="([^"\n]*)">\n(.*?)\n?</file>', re.S)      # as cli/acp.py writes a file into a message
TITLED = re.compile(r"(?m)^Table (.+): (\d+) rows.*\n")                 # as documents.text() writes a database


def pieces(mask: Any, text: str) -> list[Any]:
    """`text` is as the model has it. Placeholders that a model wrote slightly wrong are found as well."""
    from dbcloak.parser import NEAR_MISS_RE, TOKEN_RE, near_miss_body

    found = [(m.start(), m.end(), m[0]) for m in TOKEN_RE.finditer(text)]
    found += [(m.start() + m[0].startswith("\\[["), m.end(), f"[[{near_miss_body(m)}]]") for m in NEAR_MISS_RE.finditer(text)]     # C:\Users\[[...]]
    out: list[Any] = []
    at = 0
    for start, end, token in sorted(found):
        if start < at or (real := mask.restore(token)) == token:
            continue
        if start > at:
            out.append(text[at:start])
        out.append([real, text[start:end], token[2:].split("-")[0]])
        at = end
    return [*out, text[at:]] if at < len(text) else out


def _words(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(_words(c) if isinstance(c, (str, dict, list)) else getattr(c, "content", None) if isinstance(getattr(c, "content", None), str)
                         else f"[{getattr(c, 'kind', 'file')}: sent as it is]" for c in content)
    return "" if content is None else json.dumps(content, ensure_ascii=False, indent=1, default=str)


class Journal:
    """The last steps between the user and the model, in memory only."""

    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self._seen: set[int] = set()

    def _add(self, way: str, what: str, text: str) -> None:
        if text.strip():
            self.steps.append({"way": way, "what": what, "text": text[:MOST_TEXT], "cut": len(text) > MOST_TEXT})
            del self.steps[:-MOST_STEPS]

    def sent(self, before: list[Any], after: list[Any]) -> None:
        """A request holds the whole chat again; only what is new in it is noted."""
        for real, masked in zip(before, after):
            for p, q in zip(real.parts, masked.parts):
                if not isinstance(p, (UserPromptPart, ToolReturnPart)):
                    continue
                key = hash((type(p), getattr(p, "tool_call_id", ""), _words(p.content)))
                if key not in self._seen:
                    self._seen.add(key)
                    if isinstance(p, ToolReturnPart):
                        self._add("out", p.tool_name, _words(q.content))
                    else:
                        self._message(_words(q.content))

    def _message(self, text: str) -> None:
        if re.match(r"\s*<system\b", text) and "[[" not in text:      # swax's own note on time and context
            return
        for uri, content in FILE.findall(text):
            self._add("file", re.split(r"[\\/]", uri)[-1], content)
        self._add("out", "", FILE.sub("", text).strip())

    def heard(self, parts: Any) -> None:
        for p in parts:
            if isinstance(p, BaseToolCallPart):
                try:
                    args = json.dumps(p.args_as_dict(), ensure_ascii=False, indent=1)
                except Exception:                   # cut off
                    args = str(p.args or "")
                self._add("call", p.tool_name, args)
            elif isinstance(p, TextPart) and not isinstance(p, ThinkingPart):
                self._add("in", "", p.content)


def view(mask: Any) -> dict[str, Any]:
    """Everything the page shows about one chat."""
    records = mask.records()
    return {"on": mask.on, "values": [{"real": str(r.raw_value), "token": r.token, "kind": r.namespace} for r in records],
            "steps": [{"way": s["way"], "what": s["what"], "cut": s["cut"], **_read(mask, s)} for s in mask.journal.steps]}


def _read(mask: Any, step: dict[str, Any]) -> dict[str, Any]:
    """The text of a step, or its tables if it is a CSV file or a database."""
    text = step["text"]
    if step["way"] == "file":
        lines = text if not step["cut"] else text[:text.rfind("\n") + 1]
        if delimiter := _delimiter(step["what"], lines.split("\n", 1)[0]):
            return {"tables": [_shown(mask, "", lines.strip().count("\n"), _first(lines, ROWS + 1), delimiter)]}
        if (titles := list(TITLED.finditer(lines))) and titles[0].start() == 0:
            ends = [t.start() for t in titles[1:]] + [len(lines)]
            return {"tables": [_shown(mask, t[1], int(t[2]), _first(lines[t.end():end].strip(), ROWS + 1), ",") for t, end in zip(titles, ends)]}
    return {"text": pieces(mask, text)}


# ------------------------------------------------------------- a file, before it is sent ---

def _old(raw: bytes) -> str:
    """Excel on Windows saves CSV in the old Arabic or Western letters."""
    arabic = raw.decode("cp1256", "replace")
    said = len(re.findall("[\u0621-\u064a]{2,}", arabic)) > len(re.findall(r"(?i)[a-z][^\x00-\x7f]|[^\x00-\x7f][a-z]", arabic))
    return arabic if said else raw.decode("cp1252", "replace")


def _text(path: Path) -> str:
    raw = path.read_bytes()[:READ]
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if b"\x00" in raw:
        raise ValueError("swax can't read this kind of file. It reads texts, code, CSV, JSON, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), PDF and SQLite databases.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return raw.decode("utf-8-sig", "ignore") if exc.start > len(raw) - 4 else _old(raw)


def _delimiter(name: str, first: str) -> str:
    """"" for a text that is not a table."""
    if name.lower().endswith((".tsv", ".tab")):
        return "\t"
    most = max(",;\t|", key=first.count)
    return most if name.lower().endswith(".csv") and most in first else ""


def _shown(mask: Any, name: str, total: int, table: str, delimiter: str) -> dict[str, Any]:
    """`table` is masked already."""
    head, *rows = [r for r in csv.reader(io.StringIO(table), delimiter=delimiter) if r] or [[]]
    return {"name": name, "total": total, "head": [pieces(mask, c) for c in head], "rows": [[pieces(mask, c) for c in r] for r in rows]}


def _first(text: str, lines: int) -> str:
    return "\n".join(text.split("\n", lines)[:lines])


def preview(mask: Any, path: Path) -> dict[str, Any]:
    """Names found here are known from now on, so the chat's masking also finds them where no title stands above them."""
    name = path.name
    if (found_tables := documents.tables(path)) is not None:
        tables = list(found_tables)
        found = mask.learn("\n".join(table for _, _, table in tables))
        whole = all(total <= documents.ROWS for _, total, _ in tables)
        out: dict[str, Any] = {"tables": [_shown(mask, n, total, mask.try_text(_first(table, ROWS + 1)), ",") for n, total, table in tables[:20]]}
    else:
        made = documents.is_document(path) or path.suffix.lower() in documents.OLD
        text = documents.text(path) if made else _text(path)
        found, whole = mask.learn(text), len(text) < READ if made else path.stat().st_size <= READ
        if delimiter := _delimiter(name, text.split("\n", 1)[0]):
            rows = sum(1 for line in text.split("\n") if line.strip()) - 1
            out = {"tables": [_shown(mask, "", max(0, rows), mask.try_text(_first(text, ROWS + 1)), delimiter)]}
        else:
            out = {"text": pieces(mask, mask.try_text(text[:MOST_TEXT])), "cut": len(text) > MOST_TEXT}
    return {"name": name, **out, "kinds": dict(Counter(kind for _, kind in found)), "hidden": len(found), "whole": whole}
