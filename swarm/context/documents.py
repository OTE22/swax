"""The text of Word, Excel, PowerPoint, PDF and SQLite files, for attachments, `read_file` and the masking.

    text(path)      everything as text. Tables keep their titles, so that data masking knows which columns are personal
    tables(path)    the tables of an Excel file or a database: (name, rows, CSV)

Nothing in a file is run: no macros, no formulas, no links. Pictures inside a file are not read.
"""

from __future__ import annotations

import csv
import datetime
import io
import re
import sqlite3
import unicodedata
import zipfile
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree
from xml.parsers import expat

DATABASES = (".db", ".sqlite", ".sqlite3", ".db3")
OFFICE = (".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm")
KINDS = (*OFFICE, ".pdf", *DATABASES)
OLD = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx", ".rtf": ".docx", ".odt": ".docx", ".ods": ".xlsx", ".odp": ".pptx", ".pages": ".docx", ".numbers": ".xlsx", ".xlsb": ".xlsx"}
ROWS, CHARS = 20_000, 5_000_000                         # read at most, per table and per file
PART = 60_000_000                                       # bytes of one unpacked part: a small file can unpack to gigabytes
SQLITE = b"SQLite format 3\x00"


def is_database(path: Path) -> bool:
    with path.open("rb") as f:
        return f.read(16) == SQLITE


def is_document(path: Path) -> bool:
    return path.suffix.lower() in (*OFFICE, ".pdf") or path.suffix.lower() in DATABASES and is_database(path)


# ------------------------------------------------------------------ Office files ---

class _Begun(Exception):
    pass


def _no_doctype(raw: bytes) -> None:
    """Office never writes one, and it can be used to fill the memory. The parser looks: it knows every encoding and comment."""
    def found(*_):
        raise ValueError("This file is damaged or not what its name says.")

    def root(*_):
        raise _Begun                    # it can only stand before the first element
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler, parser.StartElementHandler = found, root
    try:
        parser.Parse(raw, True)
    except _Begun:
        pass


class _Office:
    def __init__(self, path: Path):
        with path.open("rb") as f:
            if f.read(4) == b"\xd0\xcf\x11\xe0":        # the old format, or a file with a password
                raise ValueError("This file has a password or an old format. Open it and save it without a password as "
                                 f"{OLD.get(path.suffix.lower(), path.suffix.lower())}.")
        try:
            self.zip = zipfile.ZipFile(path)
        except zipfile.BadZipFile:
            raise ValueError("This file is damaged or not what its name says.") from None
        self.names = self.zip.namelist()

    def __enter__(self) -> _Office:
        return self

    def __exit__(self, *_: object) -> None:
        self.zip.close()

    def xml(self, name: str) -> ElementTree.Element | None:
        """A part with its names shortened: {http://...}p -> p."""
        if name not in self.names:
            return None
        with self.zip.open(name) as f:
            raw = f.read(PART + 1)
        if len(raw) > PART:
            raise ValueError("This file is too big to read.")
        try:
            _no_doctype(raw)
            tree = ElementTree.fromstring(raw)
        except (ElementTree.ParseError, expat.ExpatError):
            raise ValueError("This file is damaged or not what its name says.") from None
        for e in tree.iter():
            if isinstance(e.tag, str):
                e.tag = e.tag.rpartition("}")[2]
        return tree

    def like(self, pattern: str) -> list[str]:
        """Parts in the order of their numbers: slide2 before slide10."""
        return sorted((n for n in self.names if re.fullmatch(pattern, n)), key=lambda n: [int(d) for d in re.findall(r"\d+", n)] or [0])


def _attr(e: ElementTree.Element, name: str) -> str | None:
    return next((v for k, v in e.attrib.items() if k.rpartition("}")[2] == name), None)


def _said(p: ElementTree.Element) -> str:
    """A paragraph. Word cuts it into many pieces, also in the middle of a name. What was deleted while changes are tracked is left out."""
    out = []

    def walk(e: ElementTree.Element) -> None:
        for c in e:
            if c.tag == "t":
                out.append(c.text or "")
            elif c.tag == "tab":
                out.append("\t")
            elif c.tag in ("br", "cr"):
                out.append("\n")
            elif c.tag == "noBreakHyphen":
                out.append("-")
            elif c.tag not in ("del", "Fallback", "txbxContent", "pPr", "rPr"):
                walk(c)
    walk(p)
    return "".join(out)


def _grid(rows: list[list[str]]) -> str:
    """A table as Markdown."""
    clean = [[" ".join(c.split()).replace("|", "/") for c in r] for r in rows if any(c.strip() for c in r)]
    return "\n".join(f"| {' | '.join(r)} |" for r in clean)


def _blocks(parent: ElementTree.Element) -> Iterator[str]:
    """Paragraphs and tables, in their order."""
    for e in parent:
        if e.tag == "p":
            yield _said(e)
            for box in e.iter("txbxContent"):
                yield from _blocks(box)
        elif e.tag == "tbl":
            yield _grid([[" ".join(_blocks(cell)) for cell in row.iter("tc")] for row in e.iter("tr")])
        elif e.tag not in ("sectPr", "del", "tblPr", "tcPr"):
            yield from _blocks(e)


def _word(path: Path) -> str:
    with _Office(path) as office:
        if "word/document.xml" not in office.names:
            raise ValueError("This file is damaged or not what its name says.")
        out = []
        for title, pattern in (("", r"word/document\.xml"), ("Header", r"word/header\d*\.xml"), ("Footer", r"word/footer\d*\.xml"), ("Footnotes", r"word/footnotes\.xml"),
                               ("Endnotes", r"word/endnotes\.xml"), ("Comments", r"word/comments\.xml")):
            for part in office.like(pattern):
                tree = office.xml(part)
                text = re.sub(r"\n{3,}", "\n\n", "\n".join(_blocks(tree))).strip() if tree is not None else ""
                if text and f"[{title}]\n{text}" not in out:
                    out.append(f"[{title}]\n{text}" if title else text)
        return "\n\n".join(out)


def _slides(path: Path) -> str:
    out = []
    with _Office(path) as office:
        for i, part in enumerate(office.like(r"ppt/slides/slide\d+\.xml"), 1):
            notes = office.xml(part.replace("slides/slide", "notesSlides/notesSlide"))
            text = "\n".join(t for t in _blocks(office.xml(part)) if t.strip())
            said = "\n".join(t for t in _blocks(notes) if t.strip() and not t.strip().isdigit()) if notes is not None else ""
            out.append(f"[Slide {i}]\n{text}" + (f"\n[Notes]\n{said}" if said else ""))
        return "\n\n".join(out)


_DATES = {14, 15, 16, 17, 22, 27, 30, 36, 45, 46, 47, 50, 57}


def _sheets(path: Path) -> Iterator[tuple[str, int, str]]:
    with _Office(path) as office:
        book = office.xml("xl/workbook.xml")
        if book is None:
            raise ValueError("This file is damaged or not what its name says.")
        shared = office.xml("xl/sharedStrings.xml")
        strings = ["".join(t.text or "" for t in s.iter("t") if t is not None) for s in shared.iter("si")] if shared is not None else []
        styles, dated = office.xml("xl/styles.xml"), []
        if styles is not None:
            own = {f.get("numFmtId"): re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", f.get("formatCode") or "") for f in styles.iter("numFmt")}
            cells = styles.find("cellXfs")
            for x in cells if cells is not None else ():
                n = x.get("numFmtId") or "0"
                dated.append(int(n) in _DATES or bool(re.search(r"[ymdhs]", own.get(n, ""), re.I)))
        properties = book.find("workbookPr")
        start = datetime.datetime(1904, 1, 1) if properties is not None and properties.get("date1904") in ("1", "true") else datetime.datetime(1899, 12, 30)
        links = office.xml("xl/_rels/workbook.xml.rels")
        target = {r.get("Id"): (r.get("Target") or "").lstrip("/") for r in links} if links is not None else {}

        def value(c: ElementTree.Element) -> str:
            kind, v = c.get("t"), c.findtext("v")
            if kind == "inlineStr":
                return "".join(t.text or "" for t in c.iter("t"))
            if v is None:
                return ""
            if kind == "s":
                return strings[int(v)] if v.isdigit() and int(v) < len(strings) else ""
            if kind == "b":
                return "TRUE" if v == "1" else "FALSE"
            if kind in ("str", "e", "d"):
                return v
            try:
                number = float(v)
                style = int(c.get("s") or 0)
                if style < len(dated) and dated[style] and 0 <= number < 2_958_466:
                    when = start + datetime.timedelta(seconds=round(number * 86400))
                    return when.strftime("%H:%M:%S") if number < 1 else when.date().isoformat() if when.time() == datetime.time() else when.isoformat(" ")
                return str(int(number)) if number.is_integer() and abs(number) < 1e15 else repr(number) if len(v) > 15 else v       # 70123456.0, 7.0123456E7
            except (ValueError, OverflowError):
                return v

        for sheet in book.iter("sheet"):
            part = target.get(_attr(sheet, "id") or "", "")
            tree = office.xml(part if part.startswith("xl/") else f"xl/{part}")
            data = tree.find("sheetData") if tree is not None else None
            if data is None:
                continue
            rows, total = [], 0
            for row in data.iter("row"):
                line: list[str] = []
                for c in row.iter("c"):
                    letters = re.match(r"[A-Z]+", c.get("r") or "")
                    at = len(line)
                    if letters:
                        at = 0
                        for letter in letters[0]:
                            at = at * 26 + ord(letter) - 64
                        at -= 1
                    line += [""] * (min(at, 16_384) - len(line))
                    line.append(" ".join(value(c).split("\n")))
                if any(line):
                    total += 1
                    if len(rows) <= ROWS:
                        rows.append(line)
            while rows and len(rows) > 2 and sum(map(bool, rows[0])) < 2 <= sum(map(bool, rows[1])):       # a heading over the table
                rows.pop(0)
                total -= 1
            yield _attr(sheet, "name") or "Sheet", max(0, total - 1), _csv(rows)


def _csv(rows: list[list[object]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


# ----------------------------------------------------------------- PDF, databases ---

_SHAPES = re.compile("[\ufb00-\ufb06\ufb50-\ufdfc\ufe70-\ufefc]+")     # a PDF often holds the drawn shapes of Arabic letters, and "ﬁ" for "fi"


def _pdf(path: Path) -> str:
    try:
        import pypdf
    except ImportError:
        raise ValueError("Reading PDF files needs the pypdf package. Install swax again, or save the file as text.") from None
    import logging
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    try:
        book = pypdf.PdfReader(path)
        if book.is_encrypted and not book.decrypt(""):
            raise ValueError("This PDF has a password. Save a copy without it first.")
        pages, size = [], 0
        for i, page in enumerate(book.pages, 1):
            text = _SHAPES.sub(lambda m: unicodedata.normalize("NFKC", m[0]), page.extract_text() or "").strip()
            size += len(text)
            pages.append((i, text))
            if size > CHARS:
                break
        fields = {k: v for k, v in (book.get_form_text_fields() or {}).items() if v} if book.get_fields() else {}
    except ValueError:
        raise
    except Exception as exc:                            # a PDF can be broken in a thousand ways
        raise ValueError(f"This PDF can't be read: {type(exc).__name__}") from None
    if not size and not fields:
        raise ValueError("This PDF holds only pictures, probably a scan, so there is no text to read. Add its pages as pictures instead.")
    out = [f"[Page {i}]\n{text}" for i, text in pages if text]
    if fields:
        out.append("[Form]\n" + "\n".join(f"{k}: {v}" for k, v in fields.items()))
    return "\n\n".join(out)


def _records(path: Path) -> Iterator[tuple[str, int, str]]:
    """The database is opened for reading only."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        db.text_factory = lambda b: b.decode("utf-8", "replace")
        names = [n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            found = db.execute(f"SELECT * FROM {quoted} LIMIT {ROWS}")
            rows = [[d[0] for d in found.description]]
            rows += [[f"({len(v)} bytes)" if isinstance(v, bytes) else " ".join(v.split("\n")) if isinstance(v, str) else v for v in row] for row in found]
            yield name, db.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0], _csv(rows)
    except sqlite3.Error as exc:
        raise ValueError(f"This database can't be read: {exc}") from None
    finally:
        db.close()


# ------------------------------------------------------------------ for the others ---

def tables(path: Path) -> Iterator[tuple[str, int, str]] | None:
    """(name, how many rows, the first of them as CSV) of each table, or None for a file that is no table."""
    kind = path.suffix.lower()
    if is_database(path):
        return _records(path)
    return _sheets(path) if kind in (".xlsx", ".xlsm") else None


def text(path: Path, most: int = CHARS) -> str:
    """The file as text, at most `most` characters."""
    kind = path.suffix.lower()
    if (found := tables(path)) is not None:             # a title over each table
        out, room = [], most
        for name, total, table in found:
            kept = table if len(table) <= room else table[:table.rfind("\n", 0, max(room, 1)) + 1]
            shown = max(0, kept.count("\n") - 1)
            out.append(f"Table {name}: {total} rows{'' if shown >= total else f', the first {shown} of them here'}\n{kept}")
            room = max(0, room - len(kept))
        return "\n".join(out) or "This file has no tables."
    if kind in (".docx", ".docm"):
        said = _word(path)
    elif kind in (".pptx", ".pptm"):
        said = _slides(path)
    elif kind == ".pdf":
        said = _pdf(path)
    elif kind in OLD:
        raise ValueError(f"swax can't read {kind} files. Save it as {OLD[kind]} first.")
    else:
        raise ValueError("swax can't read this kind of file. It reads texts, code, CSV, JSON, Word (.docx), Excel (.xlsx), PowerPoint (.pptx), PDF and SQLite databases.")
    if not said.strip():
        raise ValueError("There is no text in this file.")
    return said if len(said) <= most else f"{said[:most]}\n[Cut here: {len(said) - most} more characters.]"
