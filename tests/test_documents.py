"""Word, Excel, PowerPoint and PDF files as text, and through the masking. The files are built here, the way Office writes them."""

from __future__ import annotations

import sqlite3
import zipfile

import pytest

from swarm import workspace
from swarm.context import documents
from swarm.security import mask_view, masking
from swarm.tools import local

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'


def packed(path, **parts):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(name.replace("__", "/"), text)
    return path


def runs(*texts):
    return "<w:p>" + "".join(f'<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{t}</w:t></w:r>' for t in texts) + "</w:p>"


@pytest.fixture
def word(tmp_path):
    row = lambda *cells: "<w:tr>" + "".join(f"<w:tc><w:tcPr/>{runs(c)}</w:tc>" for c in cells) + "</w:tr>"         # noqa: E731
    body = (runs("Hello, my na", "me is Zyf", "ta Qor", "vel and my id is 8182", "72636.") + runs("سارة خوري ", "رقمي ٧٠١٢٣٤٥٦")
            + f"<w:tbl><w:tblPr/>{row('Name', 'Phone', 'City')}{row('Karim Haddad', '70 123 456', 'Beirut')}</w:tbl>"
            + "<w:p><w:del><w:r><w:delText>old words</w:delText></w:r></w:del><w:ins><w:r><w:t>new words</w:t></w:r></w:ins></w:p>")
    return packed(tmp_path / "letter.docx", **{"word/document.xml": f"<w:document {W}><w:body>{body}<w:sectPr/></w:body></w:document>",
                                               "word/header1.xml": f"<w:hdr {W}>{runs('Call Leila Khoury at 03 456 789')}</w:hdr>"})


@pytest.fixture
def excel(tmp_path):
    cells = ('<row r="1"><c r="A1" t="inlineStr"><is><t>Customers 2026</t></is></c></row>'
             '<row r="2"><c r="A2" t="s"><v>0</v></c><c r="B2" t="s"><v>1</v></c><c r="C2" t="s"><v>2</v></c><c r="E2" t="s"><v>3</v></c></row>'
             '<row r="3"><c r="A3" t="s"><v>4</v></c><c r="B3"><v>7.0123456E7</v></c><c r="C3" s="1"><v>32944</v></c><c r="E3"><f>1+1</f><v>2</v></c></row>')
    strings = "".join(f"<si>{s}</si>" for s in ("<t>name</t>", "<t>phone</t>", "<t>date of birth</t>", "<t>orders</t>", "<r><t>Zyfta </t></r><r><t>Qorvel</t></r>"))
    return packed(tmp_path / "people.xlsx", **{
        "xl/workbook.xml": f'<workbook {S}><sheets><sheet name="My people" sheetId="1" r:id="rId1"/><sheet name="Empty" sheetId="2" r:id="rId2"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="x"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="/xl/worksheets/sheet2.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f"<worksheet {S}><sheetData>{cells}</sheetData></worksheet>", "xl/worksheets/sheet2.xml": f"<worksheet {S}><sheetData/></worksheet>",
        "xl/sharedStrings.xml": f"<sst {S}>{strings}</sst>", "xl/styles.xml": f'<styleSheet {S}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>'})


@pytest.fixture
def slides(tmp_path):
    slide = lambda t: f"<p:sld {A}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"       # noqa: E731
    return packed(tmp_path / "talk.pptx", **{"ppt/slides/slide10.xml": slide("the end"), "ppt/slides/slide2.xml": slide("my name is zyfta qorvel"),
                                             "ppt/notesSlides/notesSlide2.xml": slide("mail zyfta@example.com")})


@pytest.fixture
def pdf(tmp_path):
    said = b"BT /F1 12 Tf 72 720 Td (my name is zyfta qorvel, id 818272636) Tj 0 -20 Td (Phone: 70123456) Tj ET"
    parts = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>", b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
             b"<</Length %d>>stream\n%s\nendstream" % (len(said), said), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, places = b"%PDF-1.4\n", []
    for i, part in enumerate(parts, 1):
        places.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (i, part)
    end = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % p for p in places) + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % end
    (tmp_path / "paper.pdf").write_bytes(out)
    return tmp_path / "paper.pdf"


SECRETS = ("zyfta", "qorvel", "karim", "haddad", "leila", "khoury", "818272636", "70123456", "70 123 456", "456 789", "٧٠١٢٣٤٥٦", "1990-03-12")


def test_word(word):
    text = documents.text(word)
    assert "my name is Zyfta Qorvel and my id is 818272636." in text                # one sentence, however Word has cut it
    assert "| Karim Haddad | 70 123 456 | Beirut |" in text and "[Header]\nCall Leila" in text and "new words" in text and "old words" not in text


def test_excel(excel):
    (name, total, table), empty = documents.tables(excel)
    assert (name, total) == ("My people", 1) and table == "name,phone,date of birth,,orders\nZyfta Qorvel,70123456,1990-03-12,,2\n"       # no 7.0123456E7
    assert empty[1] == 0 and documents.text(excel).startswith("Table My people: 1 rows\n")


def test_slides_and_pdf(slides, pdf):
    assert documents.text(slides) == "[Slide 1]\nmy name is zyfta qorvel\n[Notes]\nmail zyfta@example.com\n\n[Slide 2]\nthe end"
    pytest.importorskip("pypdf")
    assert "id 818272636" in documents.text(pdf) and "Phone: 70123456" in documents.text(pdf)


@pytest.mark.parametrize("kind", ["word", "excel", "slides", "pdf"])
def test_nothing_personal_leaves_in_a_document(kind, request):
    if kind == "pdf":
        pytest.importorskip("pypdf")
    path = request.getfixturevalue(kind)
    masking.configure(True)
    try:
        mask = masking.Mask()
        text = documents.text(path)
        masked = mask.try_text(text)
        assert not [s for s in SECRETS if s in masked.casefold()] and mask.restore(masked) == text
        seen = mask_view.preview(masking.Mask(), path)
        assert seen["hidden"] >= 2 and ("tables" in seen) == (kind == "excel")
        with workspace.use(workspace.Workspace(path.parent)):
            assert local.read_file(path.name) == text                               # the agent can read it, too
    finally:
        masking.configure(False)


def test_what_it_cannot_read_is_explained(tmp_path):
    def why(name, data):
        (tmp_path / name).write_bytes(data)
        with pytest.raises(ValueError) as said:
            documents.text(tmp_path / name)
        return str(said.value)
    assert "Save it as .docx" in why("a.doc", b"x") and "Save it as .xlsx" in why("a.xls", b"x")
    assert "password or an old format" in why("a.docx", b"\xd0\xcf\x11\xe0" + b"0" * 90)
    assert "damaged" in why("b.docx", b"no zip") and "damaged" in why("c.xlsx", b"PK\x03\x04")
    assert "Word (.docx)" in why("a.exe", b"MZ")
    bomb = '<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]>'
    packed(tmp_path / "bomb.docx", **{"word/document.xml": f"{bomb}<w:document {W}><w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body></w:document>"})
    with pytest.raises(ValueError, match="damaged"):
        documents.text(tmp_path / "bomb.docx")


def test_a_small_file_that_unpacks_to_a_giant_one(tmp_path, monkeypatch):
    monkeypatch.setattr(documents, "PART", 100_000)
    packed(tmp_path / "big.docx", **{"word/document.xml": f"<w:document {W}><w:body>{runs('a' * 200_000)}</w:body></w:document>"})
    with pytest.raises(ValueError, match="too big"):
        documents.text(tmp_path / "big.docx")


def test_a_database_that_is_none(tmp_path):
    (tmp_path / "x.db").write_text("just words", encoding="utf-8")
    assert not documents.is_document(tmp_path / "x.db")
    sqlite3.connect(tmp_path / "y.db").close()
    assert not documents.is_document(tmp_path / "y.db")                             # empty


def test_a_document_is_closed_after_reading_also_when_it_is_damaged(tmp_path, monkeypatch):
    opened = []

    class Kept(documents.zipfile.ZipFile):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            opened.append(self)
    path = packed(tmp_path / "bad.docx", **{"word/document.xml": "<broken"})
    monkeypatch.setattr(documents.zipfile, "ZipFile", Kept)
    with pytest.raises(ValueError):
        documents._word(path)
    assert opened and all(z.fp is None for z in opened)
