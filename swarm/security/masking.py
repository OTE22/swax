"""Data masking: the model gets placeholders instead of personal data; you and your tools keep the real values.

    you, files, tools ──▶ MaskedModel ──▶ "mail [[email-k7q2-1]]" ──▶ the provider
    real values again ◀── MaskedModel ◀── "sent to [[email-k7q2-1]]" ◀──┘

Every request of an agent goes through its MaskedModel: prompts, instructions, tool results, summaries,
subagents, and requests that run on a friend's account (/borrow). If masking fails, the request is not sent.

The placeholders come from dbcloak (https://github.com/Pythondeveloper6/dbcloak); what to look for is decided here:

    by its form     e-mail, phone, bank card, IBAN, US social security number, API keys and passwords
    by its label    names, phones, addresses, ID numbers and birth dates in JSON, XML, code, `Label: value` and tables
    as it is said   "my name is ...", "my id is ...", "رقمي ...", and common names anywhere (said.py)
    by your list    names, words and kinds of data (ip, salary) you add yourself

Not found: an unusual name that nothing introduces, and anything inside a picture.
The placeholders are kept in memory only, one set per agent.
"""

from __future__ import annotations

import bisect
import dataclasses
import json
import re
import threading
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai.messages import (
    BaseToolCallPart,
    FinalResultEvent,
    InstructionPart,
    ModelMessage,
    ModelResponse,
    PartDeltaEvent,
    PartEndEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
)
from pydantic_ai.models import ModelRequestParameters, StreamedResponse
from pydantic_ai.models.wrapper import WrapperModel

from swarm.security import said
from swarm.security.mask_view import Journal
from swarm.security.people import COMMON, GIVEN

HINT = ("Some values in this conversation are replaced by placeholders in double square brackets, with a type, a "
        "code and a number inside, to keep personal data private. Each one stands for one real value; the same "
        "placeholder is always the same value. Use it exactly as written wherever you need the value: in answers, "
        "tool arguments, code and files. The real value is put back before a tool runs and before the user reads "
        "it, so never ask for it, guess it, change a placeholder or invent one. When a task depends on what is inside a value "
        "(its first digits, its domain, its length, sorting, comparing, adding up), don't say that you can't see it: let a command or a short "
        "script read the file or get the placeholders, and print only the result (yes or no, a count, a name). Tools work with the real values.")


@dataclass(frozen=True)
class Settings:
    on: bool = False
    words: tuple[str, ...] = ()
    kinds: frozenset[str] = frozenset()                 # kinds of data the user's list asks for, such as ip


_settings = Settings()


def settings() -> Settings:
    return _settings


def configure(on: bool, words: Sequence[str] = ()) -> Settings:
    """For all agents of this process, from their next request on."""
    global _settings
    if on:
        import dbcloak  # noqa: F401 - say now that it is missing, not in the middle of a turn
    _settings = Settings(bool(on), *said.understood(words))
    return _settings


# ------------------------------------------------------- what to look for ---

_FILES = frozenset("png jpg jpeg gif svg webp ico js jsx ts tsx css scss json md html xml".split())


def _email(text: str) -> bool:
    return not text.startswith("git@") and text.rpartition(".")[2].lower() not in _FILES        # logo@2x.png


def _card(text: str) -> bool:
    digits = [int(c) for c in text if c.isdigit()][::-1]
    return len(set(digits)) > 1 and sum(d if i % 2 == 0 else sum(divmod(2 * d, 10)) for i, d in enumerate(digits)) % 10 == 0


_BANKS = frozenset("AD AE AL AT AZ BA BE BG BH BR BY CH CR CY CZ DE DK DO EE EG ES FI FO FR GB GE GI GL GR GT HR HU IE IL IQ IS IT JO KW KZ LB LC LI LT LU "
                   "LV LY MC MD ME MK MR MT MU NL NO OM PK PL PS PT QA RO RS SA SC SD SE SI SK SM SO ST SV TL TN TR UA VA VG XK".split())


def _iban(text: str) -> bool:
    text = text.replace(" ", "")
    return text[:2].upper() in _BANKS and int("".join(str(int(c, 36)) for c in text[4:] + text[:4])) % 97 == 1


def _secret(text: str) -> bool:
    return not text.isdigit() and not re.fullmatch(r"[A-Za-z_]+(?:\.[A-Za-z_]+)+", text)       # MAX_TOKENS=100000, KEY=settings.key


def _any(_: str) -> bool:
    return True


# A group named v is the value, or the whole match when there is none.
_FORMS: list[tuple[str, re.Pattern[str], Callable[[str], bool]]] = [
    ("email", re.compile(r"(?<![\w.%+-])[\w.%+-]{1,64}@(?:[\w-]{1,63}\.){1,8}[^\W\d_]{2,63}(?![\w-])"), _email),
    ("card", re.compile(r"(?<![\w.-])(?=[3-6]|2[2-7])(?:\d{13,19}|\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}|\d{4}([ -])\d{6}\2\d{5})(?![\w-]|\.\d)"), _card),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}(?: [A-Z0-9]{1,4})?)\b", re.I), _iban),
    ("ssn", re.compile(r"(?<![\w-])(?!000|666|9)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])"), _any),
    # Not every long number: in code those are times, sizes and ids.
    ("phone", re.compile(r"(?<![\w+.-])(?:\+[1-9](?:[ .()-]{0,2}\d){7,14}|00[1-9](?:[ .()-]{0,2}\d){9,13})(?![\w-])"), _any),
    ("phone", re.compile(r"(?<![\w+.-])(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])"), _any),
    ("phone", re.compile(r"(?<![\w+.-])(?!\d\d[ -]\d\d[ -]\d{4}(?!\d))0[1-9](?:[ -]?\d){7,9}(?![\w-]|\.\d)"), _any),
    ("secret", re.compile(r"(?m)^[ \t]*(?:export[ \t]+)?[A-Z0-9_]*(?:API_?KEY|SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE_KEY)[A-Z0-9_]*"
                          r"""=["']?(?P<v>[^\s"'`$(){}<>\[\]]{6,})(?![^\s"'`])"""), _secret),
    ("secret", re.compile(r"""\b[a-z][a-z0-9+]{2,15}://[^:\s/@"']*:(?P<v>[^@\s/"'$(){}<>]{3,})@"""), _any),
]


def _forms() -> list[tuple[str, re.Pattern[str], Callable[[str], bool]]]:
    from swarm.security.guardrails import _SECRET_PATTERNS
    return [("secret", pattern, _any) for name, pattern in _SECRET_PATTERNS if name != "DB_URL_PASSWORD"] + _FORMS


# Labels; "_" stands for an optional space, "_" or "-", and case does not matter, so full_name covers fullName too.
_LABELS = {
    "name": "(?:full|first|last|middle|given|family|maiden|customer|client|patient|employee|contact|recipient|"
            "beneficiary|card_?holder|account_?holder|passenger|guest)_name|surname|card_?holder|account_?holder",
    "phone": "(?:(?:home|work|cell|mobile|contact)_)?(?:phone|mobile|telephone|tel|cell_?phone|whatsapp)(?:_(?:number|no|num))?",
    "address": "(?:(?:home|street|billing|shipping|delivery|postal|mailing|residential)_)?address(?:_line)?(?:_?[12])?",
    "id": "(?:national|resident|tax|citizen)_id(?:_(?:number|no))?|iqama(?:_(?:number|no))?|"
          "passport(?:_(?:number|no|id))?|ssn|social_security(?:_(?:number|no))?|"
          "driver'?s?_licen[sc]e(?:_(?:number|no))?|(?:bank_)?account_(?:number|no)|iban",
    "born": "(?:date_of_birth|birth_?date|birth_?day|dob)",
}
_LABEL = "|".join(f"(?P<{kind}>{words})" for kind, words in _LABELS.items()).replace("_", "[ _-]?")
_CONTACT = "(?:e[ _-]?mail|phone|mobile|tel)(?:[ _-]?(?:address|number|no))?"
_IS_LABEL = re.compile(_LABEL, re.I)
_QUOTED = re.compile(rf"""(?<!\w)(?:{_LABEL})(?P<q>["']?)\s*(?:=>|[:=])\s*(?:"(?P<v1>[^"\\\n]{{2,120}})"|'(?P<v2>[^'\\\n]{{2,120}})'|(?P<v3>\d{{6,18}})\b)""", re.I)
_PLAIN = re.compile(rf"(?im)^[ \t>*-]*(?:{_LABEL})[* \t]*:[* \t]*(?P<v1>[^\n|\"'{{}}<>\[\]()=;]{{2,120}}?)[ \t,.]*$")
# {"name": "Ada Lovelace", "email": ...}: a plain "name" is a person's when contact details stand beside it.
_NAME_FIRST = re.compile(rf"""["']name["']\s*:\s*["']([^"'\\\n]{{2,80}})["'](?=[^{{}}]{{0,400}}?["']{_CONTACT}["']\s*:)""", re.I)
_NAME_LATER = re.compile(rf"""["']{_CONTACT}["']\s*:[^{{}}]{{0,400}}?["']name["']\s*:\s*["']([^"'\\\n]{{2,80}})["']""", re.I)
_NOT_NAMES = frozenset("string str text varchar char none null nil true false optional any undefined required unknown "
                       "n/a tbd todo object number integer".split())


# One object, such as {"name": "karim haddad", "id": 818272636, "phone": ...}: contact details say that it is about a person.
_OBJECT_CONTACT = re.compile(rf"""["']{_CONTACT}["']\s*:""", re.I)
_OBJECT_INSIDE = re.compile(r"""["'](?:\w+[_ -]?)?(?:contacts?|details|info|address(?:es)?|phones?|emails?|communication)["']\s*:\s*\[?\s*$""", re.I)
_OBJECT_NAME = re.compile(r"""["'](?:name|customer|client|patient|nom|الاسم)["']\s*:\s*["']([^"'\\\n]{2,80})["']""", re.I)
_OBJECT_ID = re.compile(r"""["'](?:\w+[_ -]?)?id["']\s*:\s*["']?([A-Z]{0,3}\d{5,18})(?=["']?\s*[,}\n])""", re.I)
_ELEMENT = re.compile(rf"<(?:\w+:)?(?:{_LABEL}|(?P<plain>name|customer|client|patient)|(?P<number>(?:\w+[_-]?)?id))(?:\s[^<>]{{0,200}})?>\s*(?P<v1>[^<>\n]{{2,120}}?)\s*</", re.I)
_CONTACT_ELEMENT = re.compile(rf"<(?:\w+:)?{_CONTACT}[\s>]", re.I)
_BEGINS = r"(?:^[ \t>*#-]*|(?<=[\"'(\[])|(?<=[,.;:!?] ))"        # a line, also one inside quotes or after other words
_LINE_NAME = re.compile(rf"(?im){_BEGINS}" r"(?:name|customer|client|patient|nom|الاسم)[* \t]*[:=][* \t\"']*(?P<v1>[^\n|\"'{}<>\[\]()=;:]{2,80}?)[ \t,.\"'*)\]]*$")
_CONTACT_LINE = re.compile(rf"(?im){_BEGINS}(?:{_CONTACT}|{_LABELS['born']}|born(?:_on)?|الهاتف)[* \t]*[:=]"
                           rf"|{_BEGINS}(?:{_LABELS['address']})[* \t]*[:=](?=[^\n]*\d)[^\n]*[^\W\d]{{2}}[^\n]* ".replace("_", "[ _-]?"))
_INSERT = re.compile(r"insert\s+into\s+[^\s(]+\s*\((?P<titles>[^()]{3,2000})\)\s*values\s*", re.I)
_ROW = re.compile(r"\s*,?\s*\((?P<row>(?:[^()']|'(?:[^']|'')*')*)\)")
_ROW_CELL = re.compile(r"\s*(?:'((?:[^']|'')*)'|([^,']*))\s*(?:,|$)")

# Titles of columns that say it in another word or language.
_TITLES = {kind: re.compile(words, re.I) for kind, words in {
    "name": r"الاسم(?: الكامل)?|اسم (?:الزبون|العميل|الموظف|المريض)|nom(?: complet)?|pr[ée]nom|nombre|contact|person|user",
    "phone": r"(?:رقم )?(?:الهاتف|الجوال|الموبايل|التلفون)|t[ée]l(?:[ée]phone)?|gsm|(?:phone|mobile|cell) ?\d", "address": "العنوان|adresse",
    "born": "تاريخ (?:الميلاد|الولادة)|date de naissance|birth|born(?: on)?|n[ée]e? le", "id": r"رقم (?:الهوية|الجواز)|الهوية|cin|(?:\w+[_ -]?)?id(?:[_ -]?(?:number|no))?"}.items()}
_ASKED = {"ip": re.compile(r"(?:\w+[_ -])?ip(?:[_ -]?address)?", re.I), "money": re.compile(r"(?:\w+[_ -])?(?:salary|wage|income|pay)|الراتب|salaire", re.I)}


def _person(value: str) -> bool:
    """Whether what stands under "name", beside contact details, is a person's name; also in small letters."""
    low = value.casefold().strip()
    return (sum(c.isalpha() for c in low) > 1 and low[0].isalpha() and low not in _NOT_NAMES and not re.search(r"[_()\[\]{}=/\\:;@#*<>$%\x00\ue000\d]", value)
            and not _IS_LABEL.fullmatch(low) and (low in GIVEN or any(w not in COMMON for w in low.split())))


def _digits(text: str) -> int:
    return sum(c.isdigit() for c in text)


def _fits(kind: str, value: str, label: str = "") -> bool:
    """Whether a labelled value is real data and not code, a type or a caption."""
    if any(c in value for c in "{}<>$%\x00\ue000"):
        return False
    if kind == "phone":
        return _digits(value) >= 6
    if kind == "address":
        return " " in value and re.search(r"(?<![^\W\d_]{2})\d", value) is not None and any(c.isalpha() for c in value)
    if kind == "id":
        return _digits(value) >= 5 and re.fullmatch(r"[\w ./-]{5,40}", value) is not None
    if kind == "born":
        return 4 <= _digits(value) <= 8
    if kind in ("ip", "money"):
        return _digits(value) > 0
    letters = "".join(c for c in value.casefold() if c.isalpha())
    return (len(letters) > 1 and not value[0].islower() and value[0].isalpha() and value.casefold() not in _NOT_NAMES
            and letters != "".join(c for c in label.casefold() if c.isalpha())
            and not re.search(r"[_()\[\]=/\\:;@#*]", value))


Span = tuple[int, int, str]


def _objects(text: str) -> Iterator[list[tuple[int, int]]]:
    """The JSON objects with contact details in them, or in an object inside such as "contact": {"phone": ...}. Each as the parts of the
    text that are its own, without the objects inside. The end may be missing: a long file is cut."""
    if not _OBJECT_CONTACT.search(text):
        return
    contacts = [m.start() for m in _OBJECT_CONTACT.finditer(text)]

    def about(parts: list[tuple[int, int]]) -> bool:
        return any((i := bisect.bisect_left(contacts, a)) < len(contacts) and contacts[i] < b for a, b in parts)
    open_: list[list[Any]] = []                     # where its last part begins, its parts, whether contact details are inside
    for m in _BRACE.finditer(text):
        if m[0] == "{":
            if open_:
                open_[-1][1].append((open_[-1][0], m.start()))
            open_.append([m.end(), [], False])
        elif open_:
            begin, parts, inside = open_.pop()
            parts.append((begin, m.start()))
            person = inside or about(parts)
            if person:
                yield parts
            if open_:
                last = open_[-1]
                if person and not last[2]:
                    a, b = last[1][-1]
                    last[2] = _OBJECT_INSIDE.search(text, max(a, b - 80), b) is not None
                last[0] = m.end()
    for begin, parts, inside in open_[-50:]:
        parts.append((begin, len(text)))
        if inside or about(parts):
            yield parts


_BRACE = re.compile(r"[{}]")


def _labelled(text: str) -> Iterator[Span]:
    for pattern in (_QUOTED, _PLAIN):
        for m in pattern.finditer(text):
            kind = next(k for k in _LABELS if m[k])
            group = next(g for g in ("v1", "v2", "v3") if g in m.re.groupindex and m[g])
            value = m[group]
            if pattern is _PLAIN and kind == "name" and " " not in value:
                if value.casefold() not in GIVEN:       # `first_name: String` is a type
                    continue
                yield *m.span(group), kind
                continue
            if _fits(kind, value, m[kind]):
                yield *m.span(group), kind
    for pattern in (_NAME_FIRST, _NAME_LATER):
        for m in pattern.finditer(text):
            if _fits("name", m[1], "name"):
                yield *m.span(1), "name"
    for parts in _objects(text):
        for a, b in parts:
            for found in _OBJECT_NAME.finditer(text, a, b):
                if _person(found[1]):
                    yield *found.span(1), "name"
            for found in _OBJECT_ID.finditer(text, a, min(b + 1, len(text))):
                yield *found.span(1), "id"
    if "</" in text:
        for m in _ELEMENT.finditer(text):
            kind = "name" if m["plain"] else "id" if m["number"] else next(k for k in _LABELS if m[k])
            if (m["plain"] or m["number"]) and not _CONTACT_ELEMENT.search(text, max(0, m.start() - 600), m.end() + 600):
                continue
            if _person(m["v1"]) if m["plain"] else _fits(kind, m["v1"], m[kind] if not m["number"] else ""):
                yield *m.span("v1"), kind
    for m in _LINE_NAME.finditer(text):
        near = text[max(0, text.rfind("\n", 0, max(0, m.start() - 160))):m.end() + 160]
        if _person(m["v1"]) and _CONTACT_LINE.search(near):
            yield *m.span("v1"), "name"


_CELLS = {d: re.compile(rf'[ ]*(?:"((?:[^"]|"")*)"(?=[ ]*(?:{re.escape(d)}|$))|([^{re.escape(d)}]*))[ ]*(?:{re.escape(d)}|$)') for d in ",\t;|"}
_HEADER = re.compile(rf"(?im)^.*(?:(?<![^\W_])(?:{_LABEL})|{_CONTACT}|الهاتف|الجوال|الموبايل|الهوية|العنوان|الراتب|t[ée]l|gsm|salary|wage|income|\bip\b|_ip\b).*$")


def _cells(line: str, delimiter: str) -> list[tuple[int, int]]:
    """Where each value of a table row stands, without its quotes and the spaces around it."""
    out, at = [], 0
    while at <= len(line) and (m := _CELLS[delimiter].match(line, at)):
        start, end = m.span(1) if m[1] is not None else m.span(2)
        while end > start and line[end - 1] == " ":
            end -= 1
        out.append((start, end))
        if m.end() == at or m.end() == len(line) and not m[0].endswith(delimiter):
            break
        at = m.end()
    return out


def _columns(titles: list[str], wanted: frozenset[str]) -> dict[int, str]:
    """Which columns hold personal data."""
    kinds = {}
    for i, title in enumerate(titles):
        if m := _IS_LABEL.fullmatch(title):
            kinds[i] = next(k for k in _LABELS if m[k])
        else:
            for kind, words in _TITLES.items():
                if kind != "id" and not (kind == "name" and title.casefold() in ("contact", "person", "user")) and words.fullmatch(title):
                    kinds[i] = kind
        if i not in kinds:
            for kind in wanted & _ASKED.keys():
                if _ASKED[kind].fullmatch(title):
                    kinds[i] = kind
    if kinds or any(re.fullmatch(_CONTACT, t, re.I) for t in titles):       # it is about people: then "name" and "id" are theirs
        for i, title in enumerate(titles):
            if i not in kinds:
                if title.casefold() in ("name", "customer", "client", "patient") or _TITLES["name"].fullmatch(title):
                    kinds[i] = "name"
                elif _TITLES["id"].fullmatch(title):
                    kinds[i] = "id"
    return kinds


def _inserts(text: str, wanted: frozenset[str]) -> Iterator[Span]:
    """INSERT INTO customers (name, phone) VALUES ('Karim Haddad', '70123456'), (...)"""
    for m in _INSERT.finditer(text):
        titles = [t.strip(" `\"[]\n\t") for t in m["titles"].split(",")]
        kinds, at = _columns(titles, wanted), m.end()
        while kinds and (row := _ROW.match(text, at)):
            place, i = row.start("row"), 0
            while place < row.end("row") and (cell := _ROW_CELL.match(text, place, row.end("row"))) and cell.end() > place:
                a, b = cell.span(1) if cell[1] is not None else cell.span(2)
                b -= len(text[a:b]) - len(text[a:b].rstrip())
                if i in kinds and b > a and (_fits(kinds[i], text[a:b], titles[i]) or kinds[i] == "name" and _person(text[a:b])):
                    yield a, b, kinds[i]
                place, i = cell.end(), i + 1
            at = row.end()


def _tables(text: str, wanted: frozenset[str] = frozenset()) -> Iterator[Span]:
    """Columns of CSV, TSV, Markdown, SQL inserts and database output, known by the words in the first line."""
    done = 0
    for header in _HEADER.finditer(text):
        if header.start() < done or len(header[0]) > 2000:
            continue
        for delimiter in "\t|;,":
            if delimiter not in header[0]:
                continue
            titles = [re.sub(r"^.*\(|\).*$|[`\"'\[\]]|^[ \t>*#-]+", "", header[0][a:b]).strip() for a, b in _cells(header[0], delimiter)]
            at = header.end() + 1
            stop = text.find("\n", at)
            first = text[at:len(text) if stop < 0 else stop].rstrip("\r")
            if delimiter == "\t" and titles[0] == "" and not first.startswith("\t"):         # only the first line is indented
                titles.pop(0)
            titles[0] = re.sub(r"^.*[,:] ", "", titles[0])                                  # "look at this: name,phone"
            extra = len(titles) - len(_cells(first, delimiter))
            if 0 < extra < len(titles) - 1 and " " in " ".join(titles[:extra]) and not _columns(titles[:extra], wanted):
                del titles[:extra]                  # "please help me, name,phone"
            kinds = _columns(titles, wanted)
            if not kinds or len(titles) < 2:
                continue
            contact = any(re.fullmatch(_CONTACT, t, re.I) for t in titles) or len(kinds) > 1
            while at < len(text):
                end = text.find("\n", at)
                end = len(text) if end < 0 else end
                if quoted := re.match(r"[ ]*(?:>[ ]?)+", text[at:end]):        # a table in a quoted message
                    at += quoted.end()
                line = text[at:end].rstrip("\r")
                cells = _cells(line, delimiter)
                if not line.strip():                # a gap in the table (\r\r\n, a habit of Windows programs), or its end
                    following = re.compile(r"[^\S\n]*\n").match(text, end + 1)
                    at = end + 1 if not following else following.end()
                    stop = text.find("\n", at)
                    following = text[at:len(text) if stop < 0 else stop].rstrip("\r")
                    if len(_cells(following, delimiter)) != len(titles) or _HEADER.fullmatch(following) and _columns(
                            [following[a:b].strip(" \t\"'`>*#-") for a, b in _cells(following, delimiter)], wanted):
                        break                       # another table, with columns of its own
                    continue
                if len(cells) < 2:
                    if not re.fullmatch(r"[\s|+:-]+", line) or not line.strip():      # not the line under a header
                        break
                else:
                    for i, kind in kinds.items():
                        a, b = cells[i] if i < len(cells) else (0, 0)
                        while b > a and line[a] in " ('\"":
                            a += 1
                        while b > a and line[b - 1] in " )'\";":
                            b -= 1
                        if b > a and (_fits(kind, line[a:b], titles[i]) or kind == "name" and _person(line[a:b]) and (contact or " " in line[a:b] or line[a:b].casefold() in GIVEN)):
                            yield at + a, at + b, kind
                at = end + 1
            done = at
            break


# "Name ID Phone", a line above "Karim Haddad 818272636 70 123 456": the table of a PDF or of a terminal, with spaces between the columns.
_OTHER_TITLE = (r"#|n[o°]\.?|e-?mail(?: address)?|city|country|age|gender|sex|status|amount|date|total|balance|role|department|title|job|type|notes?|company|"
                r"region|state|zip|code|salary|wage|income|ip|المدينة|البريد|البريد الإلكتروني|العمر|ville|pays")
_TITLE_WORDS = "|".join(["(?:" + re.sub(r"\(\?P<\w+>", "(?:", _LABEL) + ")", "name|customer|client|patient|address", *(p.pattern for p in _TITLES.values()), _OTHER_TITLE])
_TITLE = re.compile(rf"(?:{_TITLE_WORDS})(?=[ \t]|$)", re.I)
_TITLE_LINE = re.compile(rf"(?im)^[ \t>]*(?:{_TITLE_WORDS})(?:[ \t]+(?:{_TITLE_WORDS}))*[ \t\r]*$")
_DIGIT_TITLE = re.compile(r"#|n[o°]\.?|e-?mail.*|age|amount|total|balance|date|salary|wage|income|ip|zip|code", re.I)
_SPACED = re.compile(r"(?P<mail>\S+@\S+)|(?P<date>(?<!\d)\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}(?!\d))|(?P<number>\+?\d{6,}|\+?\(?\d{1,4}\)?(?:[ ./-]?\d{2,4}){2,4}|\d[\d.,]*)|"
                     r"(?P<words>[^\W\d_][^\W\d_.'’-]*(?:[.'’-]*[ ]?[^\W\d_]+)*)")


def _spaced(text: str, wanted: frozenset[str]) -> Iterator[Span]:
    done = 0
    for header in _TITLE_LINE.finditer(text):
        if header.start() < done or len(header[0]) > 300:
            continue
        titles, at = [], header.start()
        while at < header.end():
            if m := _TITLE.match(text, at, header.end()):
                titles.append(m[0].strip())
                at = m.end()
            else:
                at += 1
        at = header.end() + 1
        if len(titles) == 1:                        # every cell on a line of its own
            while (m := _TITLE_LINE.match(text, at)) and len(titles) < 30:
                titles.append(m[0].strip())
                at = m.end() + 1
            kinds = _columns(titles, wanted)
            i = missed = 0
            while len(titles) > 1 and kinds and at < len(text) and missed < len(titles):
                end = text.find("\n", at)
                end = len(text) if end < 0 else end
                a, b, kind = at, end, kinds.get(i % len(titles))
                while b > a and text[b - 1].isspace():
                    b -= 1
                while a < b and text[a].isspace():
                    a += 1
                if a == b:
                    break
                if kind and (_fits(kind, text[a:b], titles[i % len(titles)]) or kind == "name" and _person(text[a:b])):
                    yield a, b, kind
                    missed = 0
                else:
                    missed += 1
                at, i = end + 1, i + 1
            done = at
            continue
        kinds = _columns(titles, wanted)
        if not kinds:
            continue
        in_digits = [kinds.get(i) in ("id", "phone", "money", "born") or _DIGIT_TITLE.fullmatch(t) is not None for i, t in enumerate(titles)]
        numbers = [kinds.get(i, "") for i, t in enumerate(titles) if in_digits[i] and kinds.get(i) != "born" and not re.match("e-?mail|date", t, re.I)]
        usual = next(filter(None, numbers), "")
        place = None                                # which group of words in a line is the name
        if "name" in kinds.values():
            first = next(i for i, kind in kinds.items() if kind == "name")
            place = sum(not in_digits[i] and (i == 0 or in_digits[i - 1]) for i in range(first + 1)) - 1
        while at < len(text):
            end = text.find("\n", at)
            end = len(text) if end < 0 else end
            if not text[at:end].strip():
                break
            cells = list(_SPACED.finditer(text, at, min(end, at + 2000)))
            if any(m["words"] is None for m in cells):
                n = 0
                words = [m for m in cells if m["words"]]
                for m in cells:
                    if m["number"]:
                        kind = numbers[min(n, len(numbers) - 1)] if numbers else ""
                        kind = kind or usual if _digits(m[0]) > 6 else kind
                        n += 1
                        if kind and (_digits(m[0]) >= 5 or kind == "money"):
                            yield *m.span(), kind
                    elif m["date"] and "born" in kinds.values():
                        yield *m.span(), "born"
                if place is not None and words and _person((m := words[min(place, len(words) - 1)])[0]):
                    yield *m.span(), "name"
            elif not re.fullmatch(r"[\s|+:=-]+", text[at:end]):
                break
            at = end + 1
        done = at


_WORD = re.compile(r"\w+")


_NUMBER = re.compile(r"(?<![\w.])\+?\(?\d(?:[ ./()-]{0,2}\d){6,18}(?!\w)")


def _merge(spans: Sequence[Span]) -> list[Span]:
    """The longest of those that overlap, and what is left of the others: half a name must not stay in the text."""
    from dbcloak.recognizers import merge_spans

    kept = merge_spans(spans)
    starts = [a for a, _, _ in kept]
    rest = []
    for a, b, kind in set(spans):
        i = max(bisect.bisect_right(starts, a) - 1, 0)
        while a < b and i < len(kept) and kept[i][0] < b:
            if a < kept[i][0]:
                rest.append((a, kept[i][0], kind))
            a, i = max(a, kept[i][1]), i + 1
        if a < b:
            rest.append((a, b, kind))
    return merge_spans([*kept, *rest]) if rest else kept


class Finder:
    """A dbcloak recognizer. What it has hidden once it finds again wherever it stands: a number in an answer of the model, which
    comes back with the next message, has no label any more."""

    def __init__(self, words: Sequence[str] = ()):
        self.words = tuple(words)
        self.wanted: frozenset[str] = frozenset()   # kinds from the user's list
        self.names: set[str] = set()                # full names, and parts of introduced ones, such as Karim: hidden alone, too
        self.values: dict[str, str] = {}            # everything else -> its kind
        self.digits: dict[str, str] = {}            # 70123456 is also 70 123 456
        self.learned: list[str] = []                # the first word of each, in the order they came
        self._forms, self._pattern = _forms(), None
        self._for: tuple | None = None
        self._by_word: dict[str, list[tuple[list[str] | None, str, int, str]]] = {}     # first word -> (words of a name, value, where the word stands in it, kind)

    def _remember(self, value: str, kind: str) -> None:
        low = value.casefold()
        words = _WORD.findall(low)
        if not words:
            return
        if kind == "name":
            low = " ".join(words)
            if low in self.names or len(low) < 3 or len(words) == 1 and low in COMMON:
                return
            self.names.add(low)
            self._by_word.setdefault(words[0], []).append((words, low, 0, kind))
        else:
            if low in self.values or len(low) < 4:
                return
            self.values[low] = kind
            digits = "".join(c for c in low if c.isdigit())
            if len(digits) > 6 and len(digits) > len(low) / 2 and kind != "born":
                self.digits[digits] = kind
            self._by_word.setdefault(words[0], []).append((None, low, low.index(words[0]), kind))
        self.learned.append(words[0])

    def _known(self, text: str) -> Iterator[Span]:
        """Words of the user's list, and what was hidden before. A big table brings thousands of values, too many for one pattern."""
        if self._for != self.words:
            terms = "|".join(r"\s+".join(map(re.escape, said.plain(t)[0].split())) for t in sorted(self.words, key=lambda t: (-len(t), t)))
            self._pattern = re.compile(rf"(?<!\w)(?:{terms})(?!\w)", re.I) if terms else None
            self._for = self.words
        if self._pattern:
            yield from ((*m.span(), "name") for m in self._pattern.finditer(text))
        if not self._by_word:
            return
        found = list(_WORD.finditer(text))
        low = [m[0].casefold() for m in found]
        for i, word in enumerate(low):              # however it is written: "KARIM  Haddad" is "karim haddad"
            for words, value, before, kind in self._by_word.get(word, ()):
                if words is None:
                    start = found[i].start() - before
                    end = start + len(value)
                    if start >= 0 and text[start:end].casefold() == value and not (value[-1].isalnum() and end < len(text) and _WORD.match(text, end)):
                        yield start, end, kind
                    continue
                last = i + len(words) - 1
                if last < len(low) and all(low[i + k] == w and re.fullmatch(r"[\s'’.-]{1,3}", text[found[i + k - 1].end():found[i + k].start()])
                                           for k, w in enumerate(words) if k):
                    yield found[i].start(), found[last].end(), kind
        if self.digits:
            for m in _NUMBER.finditer(text):
                if kind := self.digits.get("".join(c for c in m[0] if c.isdigit())):
                    yield *m.span(), kind

    def find(self, text: str) -> list[Span]:
        spans: list[Span] = []
        for view in (said.plain(text), said.read(text) if "\\" in text else None):         # C:\\nadia, and "name\\nkarim" in JSON
            if view is not None:
                clear, begin, end = view
                spans += self._find(clear) if begin is None else [(begin[a], end[b - 1], kind) for a, b, kind in self._find(clear)]
        return _merge(spans)

    def _find(self, text: str) -> list[Span]:
        spans: list[Span] = []
        for kind, pattern, real in self._forms:
            for m in pattern.finditer(text):
                group = "v" if "v" in m.re.groupindex else 0
                if kind == "iban":                  # "LB62 0999 ... 9114 and then": the words after it are not a part of it
                    value = m[0]
                    while len(value) > 14 and not _iban(value):
                        value = value.rpartition(" ")[0]
                    if len(value) > 14:
                        spans.append((m.start(), m.start() + len(value), kind))
                elif real(m[group]):
                    spans.append((*m.span(group), kind))
        for start, end, kind in [*said.find(text, self.wanted), *_labelled(text), *_inserts(text, self.wanted), *_tables(text, self.wanted), *_spaced(text, self.wanted)]:
            if kind == "person":                    # somebody introduced in a sentence
                kind = "name"
                for part in said.alone(text[start:end]):
                    self._remember(part, kind)
            spans.append((start, end, kind))
        for start, end, kind in _merge(spans):
            self._remember(text[start:end], kind)
        return _merge([*spans, *self._known(text)])


# ------------------------------------------------- masking and restoring ---

_GAP = "\ue002"


def _apart(text: str) -> str:
    """C:\\Users\\[[name-k7q2-1]]: dbcloak would take that backslash for a part of the placeholder and drop it."""
    return text.replace("\\[[", f"\\{_GAP}[[")


class Mask:
    """The placeholders of one agent: the same value always gets the same one."""

    def __init__(self, emit: Callable[[str, dict], None] | None = None):
        self._emit = emit or (lambda kind, data: None)
        self._masker: Any = None
        self._session: Any = None
        self._finder = Finder()
        self._done: dict[str, str] = {}             # the texts of the last request, masked
        self._now: dict[str, str] = {}              # and of this one
        self._thoughts: dict[str, str] = {}         # restored thinking -> as the model wrote it (it is signed)
        self.count = 0                              # different values hidden so far
        self._sent: dict[str, str] = {}             # their placeholders -> what kind of value it is
        self.journal = Journal()                    # for the page that shows the user what masking does
        self._lock = threading.RLock()              # the user may look at that page while a request is being masked

    @property
    def on(self) -> bool:
        return _settings.on

    @property
    def used(self) -> bool:
        """Whether an answer can hold placeholders; also true just after masking was turned off."""
        return self._session is not None

    # --- to the model

    def _once(self, text: str) -> str:
        """Look-alikes of placeholders in the user's own text, such as [CVE-2024-12345], stay as they are:
        dbcloak would rewrite them, and an edit of that line would no longer match the file."""
        from dbcloak.parser import NEAR_MISS_RE, TOKEN_RE, near_miss_body

        s, kept = self._session, []

        def keep(m: re.Match[str]) -> str:
            token = f"[[{near_miss_body(m) if m.re is NEAR_MISS_RE else m[0][2:-2]}]]"
            if s.unmask(token) != token:            # a real one, written by somebody else: must not be resolved
                return m[0]
            kept.append(m[0])
            return f"\ue000{len(kept) - 1}\ue001"

        text = NEAR_MISS_RE.sub(keep, TOKEN_RE.sub(keep, text))
        text = s.mask_text(text, recognizers=[self._finder], use_session_values=False)
        for i in reversed(range(len(kept))):
            text = text.replace(f"\ue000{i}\ue001", kept[i])
        return text

    def try_text(self, text: str) -> str:
        """As `text`, but outside a request: for showing a file before it is sent."""
        with self._lock:
            self._begin()
            return self._once(text)

    def learn(self, text: str) -> set[tuple[str, str]]:
        """What would be hidden in it, as (value, kind). The names among them are remembered, for texts where no title says
        that they are names."""
        with self._lock:
            self._begin()
            before = len(self._finder.learned)
            found = {(text[a:b], kind) for a, b, kind in self._finder.find(text)}
            if len(self._finder.learned) != before:
                self._done.clear()
            return found

    def records(self, *, sent: bool = True) -> list[Any]:
        """The hidden values with their placeholders. `sent=False`: also those that were only looked at in a file."""
        if self._session is None:
            return []
        found = self._masker.vault.list_records(session_id=self._session.session_id, tenant_id=None)
        return [r for r in found if r.token in self._sent] if sent else found

    def text(self, text: str) -> str:
        if len(text) < 3:
            return text
        if (known := self._now.get(text)) is None:
            known = self._now[text] = self._done.get(text) or self._once(text)
        return known

    def data(self, value: Any) -> Any:
        """Strings inside JSON-like data. Pictures and other files stay as they are."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (list, tuple)):
            return [self.data(v) for v in value]
        if isinstance(value, dict):
            # Together, as the keys say what the values are; one by one if that would hide a line break.
            flat = {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)
                    and json.dumps([k, v], ensure_ascii=False) == f'["{k}", "{v}"]'}
            seen = {}
            if flat:
                try:
                    seen = dict(zip(flat, json.loads(self.text(json.dumps(flat, ensure_ascii=False))).values()))
                except ValueError:
                    pass
            numbers = {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and abs(v) > 999}
            if numbers:                             # {"phone": 70123456}: a number says nothing without its key
                try:
                    both = json.loads(re.sub(r"(?<=: )(\[\[[^\[\]]+\]\])(?=[,}])", r'"\1"', self.text(json.dumps({**flat, **numbers}, ensure_ascii=False))))
                    seen |= zip([*flat, *numbers], both.values())
                except ValueError:
                    pass
            return {self.text(k) if isinstance(k, str) else k: seen[k] if k in seen else self.data(v)
                    for k, v in value.items()}
        return value

    def _args(self, args: Any, change: Callable[[Any], Any]) -> Any:
        """Tool arguments, which may be JSON in a string."""
        if not isinstance(args, str):
            return change(args)
        try:
            parsed = json.loads(args)
        except ValueError:                          # cut off or broken; swax asks the model to repair it
            return change(args)
        new = change(parsed)
        return args if new == parsed else json.dumps(new, ensure_ascii=False)

    def _content(self, content: Any) -> Any:
        if isinstance(content, (list, tuple)):
            return [self._content(c) for c in content]
        if content is None or isinstance(content, (str, dict)):
            return self.data(content)
        if hasattr(content, "model_dump"):
            return self.data(content.model_dump(mode="json"))
        if dataclasses.is_dataclass(content) and isinstance(getattr(content, "content", None), str):
            return replace(content, content=self.text(content.content))
        if dataclasses.is_dataclass(content) and not hasattr(content, "kind"):      # not one of Pydantic AI's files
            return self.data(dataclasses.asdict(content))
        return content

    def _part(self, part: Any) -> Any:
        if isinstance(part, BaseToolCallPart):
            args = self._args(part.args, self.data)
            return part if args == part.args else replace(part, args=args)
        content = getattr(part, "content", None)
        if isinstance(part, ThinkingPart) and content in self._thoughts:
            return replace(part, content=self._thoughts[content])
        new = self._content(content)
        if new == content:
            return part
        if isinstance(part, ThinkingPart):          # its signature no longer fits
            return replace(part, content=new, signature=None)
        return replace(part, content=new)

    def _begin(self) -> None:
        if self._session is None:
            from dbcloak import Masker, Policy
            self._masker = Masker(Policy({}))
            self._session = self._masker.session()
        if (self._finder.words, self._finder.wanted) != (_settings.words, _settings.kinds):
            self._finder.words, self._finder.wanted = _settings.words, _settings.kinds
            self._done.clear()

    def outgoing(self, messages: list[ModelMessage], params: ModelRequestParameters | None):
        """What the model may see of a request."""
        with self._lock:
            return self._outgoing(messages, params)

    def _outgoing(self, messages: list[ModelMessage], params: ModelRequestParameters | None):
        self._begin()
        before = len(self._finder.learned)

        def everything():
            out = []
            for m in messages:
                new = replace(m, parts=[self._part(p) for p in m.parts])
                if getattr(m, "instructions", None):
                    new = replace(new, instructions=self.text(m.instructions))
                out.append(new)
            parts = params.instruction_parts if params is not None else None
            if parts is None:
                last = next((m.instructions for m in reversed(messages) if getattr(m, "instructions", None)), None)
                parts = [InstructionPart(content=last)] if last else []
            return out, [replace(p, content=self.text(p.content)) for p in parts]

        self._now = {}
        out, parts = everything()
        if first := set(self._finder.learned[before:]):     # they may stand earlier in the request, too
            digits = len(self._finder.digits) > 0

            def old(text: str) -> bool:
                views = (said.plain(text), said.read(text) if "\\" in text else None)
                return not any(v and (first.intersection(_WORD.findall(v[0].casefold())) or digits and _NUMBER.search(v[0])) for v in views)
            self._now, self._done = ({t: m for t, m in d.items() if old(t)} for d in (self._now, self._done))
            out, parts = everything()
        fresh = [masked for text, masked in self._now.items() if text not in self._done and "[[" in masked]
        self._done = self._now                      # what was sent once is sent the same way again: prompt caches need that
        self.journal.sent(messages, out)
        if fresh:
            from dbcloak.parser import TOKEN_RE
            used = {m[0] for masked in fresh for m in TOKEN_RE.finditer(masked)} - self._sent.keys()
            new = {r.token: r.namespace for r in self.records(sent=False) if r.token in used} if used else {}
            if new:
                self._sent |= new
                self.count = len(self._sent)
                self._emit("masked", {"count": self.count, "new": dict(Counter(new.values()))})
        if params is not None:
            params = replace(params, instruction_parts=InstructionPart.sorted([*parts, InstructionPart(content=HINT)]))
        return out, params

    # --- from the model

    def restore(self, text: str) -> str:
        if not text or "[" not in text and "&" not in text:
            return text
        return self._session.unmask(_apart(text), repair_near_miss=True).replace(_GAP, "")

    async def restore_stream(self, pieces: AsyncIterator[str]) -> AsyncIterator[str]:
        """As `restore`, for a text that arrives in pieces."""
        async def apart() -> AsyncIterator[str]:
            held = ""
            async for piece in pieces:
                piece = held + piece
                held = next((e for e in ("\\[", "\\") if piece.endswith(e)), "")
                if piece := piece[:len(piece) - len(held)]:
                    yield _apart(piece)
            if held:
                yield held
        async for piece in self._session.aunmask_stream(apart(), repair_near_miss=True):
            if piece := piece.replace(_GAP, ""):
                yield piece

    def restore_data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore(value)
        if isinstance(value, list):
            return [self.restore_data(v) for v in value]
        if isinstance(value, dict):
            return {self.restore_data(k): self.restore_data(v) for k, v in value.items()}
        return value

    def restore_part(self, part: Any) -> Any:
        if isinstance(part, BaseToolCallPart):
            return replace(part, args=self._args(part.args, self.restore_data))
        if isinstance(part, (TextPart, ThinkingPart)):
            content = self.restore(part.content)
            if isinstance(part, ThinkingPart) and content != part.content:
                self._thoughts[content] = part.content
            return replace(part, content=content)
        return part


class MaskedStream(StreamedResponse):
    """An answer as it arrives, with the real values back in it. A placeholder that is cut in two waits for its end."""

    def __init__(self, source: StreamedResponse, mask: Mask):
        super().__init__(model_request_parameters=source.model_request_parameters)
        self._source, self._mask = source, mask

    async def _get_event_iterator(self) -> AsyncIterator[Any]:
        events, manager = aiter(self._source), self._parts_manager
        held: list[Any] = []

        async def following() -> Any:
            return held.pop() if held else await anext(events, None)

        def words(event: Any) -> tuple[int, type, str] | None:
            if isinstance(event, PartStartEvent) and isinstance(event.part, (TextPart, ThinkingPart)):
                return event.index, type(event.part), event.part.content or ""
            if isinstance(event, PartDeltaEvent) and isinstance(event.delta, (TextPartDelta, ThinkingPartDelta)):
                kind = TextPart if isinstance(event.delta, TextPartDelta) else ThinkingPart
                return event.index, kind, event.delta.content_delta or ""
            return None

        while (event := await following()) is not None:
            if said := words(event):
                index, kind, first = said

                async def pieces() -> AsyncIterator[str]:
                    yield first
                    while (more := await following()) is not None:
                        if isinstance(more, FinalResultEvent):      # comes right after the first piece; the text goes on
                            continue
                        next_words = words(more)
                        if next_words and not next_words[2] and isinstance(more, PartDeltaEvent):
                            # An empty piece, also of another part: OpenRouter sends empty thinking with every piece of text.
                            # It must not end this text, or a placeholder in pieces would never be put together.
                            d = more.delta
                            if isinstance(d, ThinkingPartDelta) and (d.signature_delta or d.provider_details) and manager.get_part_by_vendor_id(more.index):
                                list(manager.handle_thinking_delta(vendor_part_id=more.index, signature=d.signature_delta,
                                                                   provider_name=d.provider_name, provider_details=d.provider_details))
                            continue
                        if next_words is None or next_words[:2] != (index, kind):
                            held.append(more)
                            return
                        yield next_words[2]

                add = manager.handle_text_delta if kind is TextPart else manager.handle_thinking_delta
                async for piece in self._mask.restore_stream(pieces()):
                    for made in add(vendor_part_id=index, content=piece):
                        yield made
            elif isinstance(event, PartEndEvent):
                known = manager.get_part_by_vendor_id(event.index) is not None
                started = manager.handle_part(vendor_part_id=event.index, part=self._mask.restore_part(event.part))
                if not known:                       # tool calls: whole, once their arguments are complete
                    yield started
            elif isinstance(event, PartStartEvent) and not isinstance(event.part, BaseToolCallPart):
                yield manager.handle_part(vendor_part_id=event.index, part=event.part)

    def get(self) -> ModelResponse:
        return replace(self._source.get(), parts=self._parts_manager.get_parts())

    async def close_stream(self) -> None:
        await self._source.cancel()

    @property
    def usage(self):
        return self._source.usage

    @property
    def model_name(self) -> str:
        return self._source.model_name

    @property
    def provider_name(self) -> str | None:
        return self._source.provider_name

    @property
    def provider_url(self) -> str | None:
        return self._source.provider_url

    @property
    def timestamp(self):
        return self._source.timestamp


class MaskedModel(WrapperModel):
    """The last stop before a provider. It does nothing while masking is off."""

    def __init__(self, wrapped: Any, mask: Mask):
        super().__init__(wrapped)
        self._mask = mask

    async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
        if self._mask.on:
            messages, model_request_parameters = self._mask.outgoing(messages, model_request_parameters)
        response = await self.wrapped.request(messages, model_settings, model_request_parameters)
        if not self._mask.used:
            return response
        self._mask.journal.heard(response.parts)
        return replace(response, parts=[self._mask.restore_part(p) for p in response.parts])

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        if self._mask.on:
            messages, model_request_parameters = self._mask.outgoing(messages, model_request_parameters)
        async with self.wrapped.request_stream(messages, model_settings, model_request_parameters, run_context) as stream:
            if not self._mask.used:
                yield stream
                return
            try:
                yield MaskedStream(stream, self._mask)
            finally:                                # also when the user stops it
                self._mask.journal.heard(stream.get().parts)

    async def count_tokens(self, messages, model_settings, model_request_parameters):
        if self._mask.on:
            messages, model_request_parameters = self._mask.outgoing(messages, model_request_parameters)
        return await self.wrapped.count_tokens(messages, model_settings, model_request_parameters)

    async def compact_messages(self, request_context, *, instructions=None):
        if self._mask.on:                           # swax summarizes by itself; this one would skip the masking
            raise NotImplementedError("the provider's own compaction is not used while data masking is on")
        return await self.wrapped.compact_messages(request_context, instructions=instructions)

    async def batch_encode(self, request):
        if self._mask.on:
            raise NotImplementedError("batches are not used while data masking is on")
        return await self.wrapped.batch_encode(request)
