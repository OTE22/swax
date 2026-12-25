"""Data masking: the model gets placeholders instead of personal data; you and your tools keep the real values.

    you, files, tools ──▶ MaskedModel ──▶ "mail [[email-k7q2-1]]" ──▶ the provider
    real values again ◀── MaskedModel ◀── "sent to [[email-k7q2-1]]" ◀──┘

Every request of an agent goes through its MaskedModel: prompts, instructions, tool results, summaries,
subagents, and requests that run on a friend's account (/borrow). If masking fails, the request is not sent.

The placeholders come from dbcloak (https://github.com/Pythondeveloper6/dbcloak); what to look for is decided here:

    by its form     e-mail, phone, bank card, IBAN, US social security number, API keys and passwords
    by its label    names, phones, addresses, ID numbers and birth dates in JSON, code, `Label: value` and tables
    by your list    names and words you add yourself

Not found: names in ordinary sentences that are not on your list, and anything inside a picture.
The placeholders are kept in memory only, one set per agent.
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai.messages import (
    BaseToolCallPart,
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

HINT = ("Some values in this conversation are replaced by placeholders in double square brackets, with a type, a "
        "code and a number inside, to keep personal data private. Each one stands for one real value; the same "
        "placeholder is always the same value. Use it exactly as written wherever you need the value: in answers, "
        "tool arguments, code and files. The real value is put back before a tool runs and before the user reads "
        "it, so never ask for it, guess it, change a placeholder or invent one.")


@dataclass(frozen=True)
class Settings:
    on: bool = False
    words: tuple[str, ...] = ()


_settings = Settings()


def settings() -> Settings:
    return _settings


def configure(on: bool, words: Sequence[str] = ()) -> Settings:
    """For all agents of this process, from their next request on."""
    global _settings
    if on:
        import dbcloak  # noqa: F401 - say now that it is missing, not in the middle of a turn
    _settings = Settings(bool(on), tuple(dict.fromkeys(w.strip() for w in words if len(w.strip()) > 1)))
    return _settings


# ------------------------------------------------------- what to look for ---

_FILES = frozenset("png jpg jpeg gif svg webp ico js jsx ts tsx css scss json md html xml".split())


def _email(text: str) -> bool:
    return not text.startswith("git@") and text.rpartition(".")[2].lower() not in _FILES        # logo@2x.png


def _card(text: str) -> bool:
    digits = [int(c) for c in text if c.isdigit()][::-1]
    return len(set(digits)) > 1 and sum(d if i % 2 == 0 else sum(divmod(2 * d, 10)) for i, d in enumerate(digits)) % 10 == 0


def _iban(text: str) -> bool:
    text = text.replace(" ", "")
    return int("".join(str(int(c, 36)) for c in text[4:] + text[:4])) % 97 == 1


def _secret(text: str) -> bool:
    return not text.isdigit() and not re.fullmatch(r"[A-Za-z_]+(?:\.[A-Za-z_]+)+", text)       # MAX_TOKENS=100000, KEY=settings.key


def _any(_: str) -> bool:
    return True


# A group named v is the value, or the whole match when there is none.
_FORMS: list[tuple[str, re.Pattern[str], Callable[[str], bool]]] = [
    ("email", re.compile(r"(?<![\w.%+-])[\w.%+-]{1,64}@(?:[\w-]{1,63}\.){1,8}[^\W\d_]{2,63}(?![\w-])"), _email),
    ("card", re.compile(r"(?<![\w.-])(?=[3-6]|2[2-7])(?:\d{13,19}|\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}|\d{4}([ -])\d{6}\2\d{5})(?![\w-]|\.\d)"), _card),
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}(?: [A-Z0-9]{1,4})?)\b"), _iban),
    ("ssn", re.compile(r"(?<![\w-])(?!000|666|9)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])"), _any),
    # Not every long number: in code those are times, sizes and ids.
    ("phone", re.compile(r"(?<![\w+.-])(?:\+[1-9](?:[ .()-]{0,2}\d){7,14}|00[1-9](?:[ .()-]{0,2}\d){9,13})(?![\w-])"), _any),
    ("phone", re.compile(r"(?<![\w+.-])(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])"), _any),
    ("phone", re.compile(r"(?<![\w+.-])(?!\d\d[ -]\d\d[ -]\d{4}(?!\d))0[1-9](?:[ -]?\d){7,9}(?![\w-]|\.\d)"), _any),
    ("secret", re.compile(r"(?m)^\s*(?:export\s+)?[A-Z0-9_]*(?:API_?KEY|SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE_KEY)[A-Z0-9_]*"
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


def _digits(text: str) -> int:
    return sum(c.isdigit() for c in text)


def _fits(kind: str, value: str, label: str = "") -> bool:
    """Whether a labelled value is real data and not code, a type or a caption."""
    if any(c in value for c in "{}<>$%\x00\ue000"):
        return False
    if kind == "phone":
        return _digits(value) >= 6
    if kind == "address":
        return " " in value and _digits(value) > 0 and any(c.isalpha() for c in value)
    if kind == "id":
        return _digits(value) >= 5 and re.fullmatch(r"[\w ./-]{5,40}", value) is not None
    if kind == "born":
        return 4 <= _digits(value) <= 8
    letters = "".join(c for c in value.casefold() if c.isalpha())
    return (len(letters) > 1 and not value[0].islower() and value[0].isalpha() and value.casefold() not in _NOT_NAMES
            and letters != "".join(c for c in label.casefold() if c.isalpha())
            and not re.search(r"[_()\[\]=/\\:;@#*]", value))


Span = tuple[int, int, str]


def _labelled(text: str) -> Iterator[Span]:
    for pattern in (_QUOTED, _PLAIN):
        for m in pattern.finditer(text):
            kind = next(k for k in _LABELS if m[k])
            group = next(g for g in ("v1", "v2", "v3") if g in m.re.groupindex and m[g])
            value = m[group]
            if pattern is _PLAIN and kind == "name" and " " not in value:
                continue                        # `first_name: String` is a type
            if _fits(kind, value, m[kind]):
                yield *m.span(group), kind
    for pattern in (_NAME_FIRST, _NAME_LATER):
        for m in pattern.finditer(text):
            if _fits("name", m[1], "name"):
                yield *m.span(1), "name"


_CELLS = {d: re.compile(rf'[ ]*(?:"((?:[^"]|"")*)"(?=[ ]*(?:{re.escape(d)}|$))|([^{re.escape(d)}]*))[ ]*(?:{re.escape(d)}|$)') for d in ",\t;|"}
_HEADER = re.compile(rf"(?im)^.*(?:(?<![^\W_])(?:{_LABEL})|{_CONTACT}).*$")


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


def _tables(text: str) -> Iterator[Span]:
    """Columns of CSV, TSV, Markdown, SQL inserts and database output, known by the words in the first line."""
    done = 0
    for header in _HEADER.finditer(text):
        if header.start() < done or len(header[0]) > 2000:
            continue
        for delimiter in "\t|;,":
            if delimiter not in header[0]:
                continue
            titles = [re.sub(r"^.*\(|\).*$|[`\"'\[\]]", "", header[0][a:b]).strip() for a, b in _cells(header[0], delimiter)]
            kinds = {}
            for i, title in enumerate(titles):
                if m := _IS_LABEL.fullmatch(title):
                    kinds[i] = next(k for k in _LABELS if m[k])
            contact = any(re.fullmatch(_CONTACT, t, re.I) for t in titles)
            if contact or kinds:
                kinds |= {i: "name" for i, t in enumerate(titles) if t.casefold() in ("name", "customer", "client", "patient")}
            if not kinds or len(titles) < 2:
                continue
            at = header.end() + 1
            while at < len(text):
                end = text.find("\n", at)
                end = len(text) if end < 0 else end
                line = text[at:end].rstrip("\r")
                cells = _cells(line, delimiter)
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
                        if b > a and _fits(kind, line[a:b], titles[i]):
                            yield at + a, at + b, kind
                at = end + 1
            done = at
            break


class Finder:
    """A dbcloak recognizer. It remembers full names, so one seen in a table is also found in a sentence."""

    def __init__(self, words: Sequence[str] = ()):
        self.words = tuple(words)
        self.names: set[str] = set()
        self._forms, self._pattern = _forms(), None
        self._for: tuple | None = None

    def _known(self) -> re.Pattern[str] | None:
        if self._for != (self.words, len(self.names)):
            def one_of(terms):
                return "|".join(re.escape(t) for t in sorted(terms, key=lambda t: (-len(t), t)))
            both = [f"(?i:{one_of(self.words)})"] if self.words else []
            both += [one_of(self.names)] if self.names else []
            self._pattern = re.compile(rf"(?<!\w)(?:{'|'.join(both)})(?!\w)") if both else None
            self._for = (self.words, len(self.names))
        return self._pattern

    def find(self, text: str) -> list[Span]:
        from dbcloak.recognizers import merge_spans

        spans: list[Span] = []
        for kind, pattern, real in self._forms:
            for m in pattern.finditer(text):
                group = "v" if "v" in m.re.groupindex else 0
                if real(m[group]):
                    spans.append((*m.span(group), kind))
        for start, end, kind in [*_labelled(text), *_tables(text)]:
            spans.append((start, end, kind))
            if kind == "name" and " " in text[start:end]:
                self.names.add(text[start:end])
        if known := self._known():
            spans += [(*m.span(), "name") for m in known.finditer(text)]
        return merge_spans(spans)


# ------------------------------------------------- masking and restoring ---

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
        if self._finder.words != _settings.words:
            self._finder.words = _settings.words
            self._done.clear()

    def outgoing(self, messages: list[ModelMessage], params: ModelRequestParameters | None):
        """What the model may see of a request."""
        self._begin()
        names = len(self._finder.names)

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
        if len(self._finder.names) != names:        # a name found late in the request may stand earlier in it, too
            self._now = {}
            out, parts = everything()
        self._done = self._now                      # what was sent once is sent the same way again: prompt caches need that
        count = len(self._masker.vault.list_records(session_id=self._session.session_id, tenant_id=None))
        if count != self.count:
            self.count = count
            self._emit("masked", {"count": count})
        if params is not None:
            params = replace(params, instruction_parts=InstructionPart.sorted([*parts, InstructionPart(content=HINT)]))
        return out, params

    # --- from the model

    def restore(self, text: str) -> str:
        return self._session.unmask(text, repair_near_miss=True) if text and ("[" in text or "&" in text) else text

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
                        next_words = words(more)
                        if next_words is None or next_words[:2] != (index, kind):
                            held.append(more)
                            return
                        yield next_words[2]

                add = manager.handle_text_delta if kind is TextPart else manager.handle_thinking_delta
                async for piece in self._mask._session.aunmask_stream(pieces(), repair_near_miss=True):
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
        return replace(response, parts=[self._mask.restore_part(p) for p in response.parts])

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        if self._mask.on:
            messages, model_request_parameters = self._mask.outgoing(messages, model_request_parameters)
        async with self.wrapped.request_stream(messages, model_settings, model_request_parameters, run_context) as stream:
            yield MaskedStream(stream, self._mask) if self._mask.used else stream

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
