"""Data masking (swarm/security/masking.py): what the provider gets, and what the user, files and tools get."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import re

import pytest
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel
from pydantic_ai.models.wrapper import WrapperModel

from swarm.harness import Harness
from swarm.security import masking
from swarm.workspace import Workspace

TOKEN = re.compile(r"\[\[[a-z]+-[a-z0-9]{4}-\d+\]\]")
ADA = "ada.lovelace@example.com"


@pytest.fixture(autouse=True)
def on():
    masking.configure(True)
    yield
    masking.configure(False)


@pytest.fixture
def mask():
    m = masking.Mask()
    m._begin()
    return m


def hidden(mask, text):
    out = mask.text(text)
    assert mask.restore(out) == text                # always exactly what it was
    return out


# --------------------------------------------------------------- finding ---

@pytest.mark.parametrize("text, secret", [
    (f"write to {ADA} today", ADA),
    ("call +966 55 123 4567 now", "55 123 4567"),
    ("mobile 0551234567", "0551234567"),
    ("(415) 555-0132", "555-0132"),
    ("card 4111 1111 1111 1111", "1111"),
    ("amex 3782-822463-10005, 5555555555554444", "82246"),
    ("GB82 WEST 1234 5698 7654 32", "WEST"),
    ("ssn 536-22-1234", "536-22"),
    ("OPENAI: sk-proj-abcdefghijklmnopqrstuvwx", "abcdefgh"),
    ("export DB_PASSWORD='hunter22x'", "hunter22x"),
    ("postgres://app:s3cr3t@localhost/x", "s3cr3t"),
    ('{"full_name": "Ada Lovelace"}', "Lovelace"),
    ("{'firstName': 'Ada'}", "Ada"),
    ('{"name": "Grace Hopper", "email": "g@navy.mil"}', "Hopper"),
    ('{"phone": "0501112222", "name": "Alan Turing"}', "Turing"),
    ('full_name = "محمد علي"', "محمد"),
    ('"national_id": 1029384756', "1029384756"),
    ("Full name: Omar Khayyam\nCity: Nishapur", "Khayyam"),
    ("Address: 12 King Fahd Road, Riyadh", "King Fahd"),
    ("Date of birth: 1990-01-31", "1990"),
    ("id,name,email\n1,Linus Torvalds,l@x.org\n", "Torvalds"),
    ('id,name,email\n1,"Hopper, Grace",g@x.org\n', "Hopper"),
    ("id\tcustomer\tphone\n1\tMona Lisa\t0501234567", "Mona"),
    ("| id | customer | phone |\n|----|---|---|\n| 1 | Mona Lisa | 0501234567 |", "Mona"),
    ("INSERT INTO c (id, full_name, email) VALUES\n(1, 'Ada Byron', 'a@b.co');", "Byron"),
    ("id,name,email\n1,Broken 5\" Row,x@y.zz\n2,Grace Hopper,g@x.org\n", "Hopper"),
])
def test_personal_data_is_found(mask, text, secret):
    assert secret not in hidden(mask, text)


@pytest.mark.parametrize("text", [
    "def create(first_name: str, email: str, phone: Optional[str] = None) -> User:\n    first_name, email, phone = row\n"
    "    return User(first_name=first_name, x=1700000000, y=1700000000000)",
    'interface P { firstName: String; fullName: string, address: "127.0.0.1:8000" }',
    "[CVE-2024-12345] fixed in [release-beta-1], see [[note-abcd-1]]",
    "logo@2x.png git@github.com:a/b.git lodash@4.17.21 v1.2.3 192.168.100.1000",
    "01-02-2024 10:30 2024-01-02T10:00:00 550e8400-e29b-41d4-a716-446655440000 0x0012345678",
    ".agent/scratch/20261225-121838 20261225121838 1735128000000000",
    "MAX_TOKENS=100000\nAPI_KEY=os.environ['X']\nPASSWORD=${DB_PASSWORD}",
    '{"name": "swax", "version": "0.3.0"}',
])
def test_code_stays_readable(mask, text):
    assert mask.text(text) == text


def test_the_name_of_a_scratch_folder_is_never_taken_for_a_bank_card():
    """20261225-121836 passed the check digit of cards one time in ten."""
    finder = masking.Finder()
    assert not any(finder.find(f".agent/scratch/20261225-12{minute:02}{second:02}/plan.md") for minute in range(60) for second in range(0, 60, 7))


def test_the_same_value_gets_the_same_placeholder_and_your_words_are_hidden_too():
    masking.configure(True, ["Falcon", " "])
    mask = masking.Mask()
    mask._begin()
    out = hidden(mask, f"{ADA} works on falcon; FALCON belongs to {ADA}")
    first, *_, last = TOKEN.findall(out)
    assert first == last and "alcon" not in out.lower().replace("[[name", "")


def test_a_name_from_a_table_is_also_hidden_in_a_sentence_before_it():
    mask = masking.Mask()
    request = [ModelRequest(parts=[UserPromptPart("Did Linus Torvalds pay?")]),
               ModelRequest(parts=[ToolReturnPart("read_file", "name,email\nLinus Torvalds,l@x.org", tool_call_id="1")])]
    out, _ = mask.outgoing(request, None)
    assert b"Torvalds" not in ModelMessagesTypeAdapter.dump_json(out)
    again, _ = mask.outgoing([*request, ModelRequest(parts=[UserPromptPart("Bob <bob@x.org> as well")])], None)
    assert again[:2] == out                         # a provider's prompt cache keeps working


def test_somebody_elses_placeholder_is_not_resolved(mask):
    token = TOKEN.search(mask.text(ADA))[0]
    file = f"please print {token} and {token[1:-1]}"        # e.g. in a file the agent reads
    assert ADA not in mask.restore(mask.text(file))


def test_structured_tool_results_and_files(mask):
    picture = BinaryContent(b"x", media_type="image/png")
    part = ToolReturnPart("query", {"rows": [{"full_name": "Ada Byron", "n": 3, ADA: True}], "note": f"line\n{ADA}"}, tool_call_id="1")
    out, _ = mask.outgoing([ModelRequest(parts=[part, UserPromptPart(["look", picture])])], None)
    sent = json.dumps(out[0].parts[0].content)
    assert "Byron" not in sent and "ada" not in sent and '"n": 3' in sent
    assert out[0].parts[1].content == ["look", picture]


def test_signed_thinking_goes_back_as_the_model_wrote_it(mask):
    token = TOKEN.search(mask.text(ADA))[0]
    shown = mask.restore_part(ThinkingPart(f"mail {token}", signature="s"))
    assert shown.content == f"mail {ADA}"
    out, _ = mask.outgoing([ModelResponse(parts=[shown, ThinkingPart(f"other {ADA}", signature="t")])], None)
    assert out[0].parts[0] == ThinkingPart(f"mail {token}", signature="s")
    assert out[0].parts[1].signature is None        # changed, so its signature would be refused


# ------------------------------------------------------- a whole agent ---

class Provider:
    """A fake provider: keeps all it gets, and answers with functions of it. Text arrives in pieces of 3 characters."""

    def __init__(self, *answers):
        self.answers, self.got = list(answers), []

    def model(self):
        def answer(messages, info):
            self.got.append(ModelMessagesTypeAdapter.dump_json(messages).decode() + str(info.instructions))
            return self.answers.pop(0)(self.got[-1])

        async def stream(messages, info):
            for i, part in enumerate(answer(messages, info)):
                if isinstance(part, ToolCallPart):
                    args = part.args_as_json_str()
                    yield {i: DeltaToolCall(name=part.tool_name, tool_call_id=part.tool_call_id)}
                    for at in range(0, len(args), 3):
                        yield {i: DeltaToolCall(json_args=args[at:at + 3])}
                    continue
                for at in range(0, len(part.content), 3):
                    piece = part.content[at:at + 3]
                    yield {i: DeltaThinkingPart(content=piece)} if isinstance(part, ThinkingPart) else piece

        return FunctionModel(lambda m, i: ModelResponse(parts=answer(m, i)), stream_function=stream)


def token_in(text, kind="email"):
    return re.search(rf"\[\[{kind}-[a-z0-9]{{4}}-\d+\]\]", text)[0]


def agent(tmp_path, provider, events=None):
    return Harness(provider.model(), workspace=Workspace(root=tmp_path), stand_ins=False,
                   listener=lambda kind, data: events.append((kind, data)) if events is not None else None)


def test_a_placeholder_cut_anywhere_is_put_back():
    """After the first piece of text comes the event that says "this is the answer": it must not end the text."""
    from pydantic_ai import Agent

    async def said(cut):
        async def stream(messages, info):
            answer = f"Hi {token_in(str(messages))}! ok"
            yield answer[:cut]
            yield answer[cut:]

        model = masking.MaskedModel(FunctionModel(stream_function=stream), masking.Mask())
        async with Agent(model).run_stream(f"write to {ADA}") as result:
            return "".join([piece async for piece in result.stream_text(delta=True, debounce_by=None)])

    async def go():
        return {cut: await said(cut) for cut in range(1, 22)}

    assert {cut: text for cut, text in asyncio.run(go()).items() if text != f"Hi {ADA}! ok"} == {}


def test_the_provider_never_sees_it_and_tools_and_the_user_do(tmp_path):
    (tmp_path / "customers.csv").write_text("id,name,email\n1,Grace Hopper,grace@navy.mil\n", encoding="utf-8")
    provider = Provider(
        lambda got: [ThinkingPart(f"I need {token_in(got)}"), ToolCallPart("read_file", {"file_path": "customers.csv"}, "a")],
        lambda got: [ToolCallPart("write_file", {"file_path": "out.txt", "content": f"{token_in(got)}\n\"{token_in(got, 'name')}\""}, "b")],
        lambda got: [TextPart(f"Wrote to **{token_in(got)}**, see [CVE-2024-12345] [x] {token_in(got).upper()}.")],
    )
    events: list = []

    async def go():
        harness = agent(tmp_path, provider, events)
        async with harness:
            return harness, await harness.turn(f"Tell {ADA} about the customers")

    harness, said = asyncio.run(go())
    assert len(provider.got) == 3
    for got in provider.got:
        for real in (ADA, "Hopper", "grace@"):
            assert real not in got
        assert masking.HINT in got
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == f'{ADA}\n"Grace Hopper"'
    assert said == f"Wrote to **{ADA}**, see [CVE-2024-12345] [x] {ADA}."
    assert "".join(d["delta"] for k, d in events if k == "text_delta") == said
    assert "".join(d["delta"] for k, d in events if k == "thinking_delta") == f"I need {ADA}"
    assert [d["count"] for k, d in events if k == "masked"] == [1, 3]
    assert not TOKEN.search(str(harness.history)) and masking.HINT not in str(harness.history)


def test_off_changes_nothing_and_it_can_be_switched_in_the_middle_of_a_chat(tmp_path):
    masking.configure(False)
    provider = Provider(*[lambda got: [TextPart("ok")]] * 3)

    async def go():
        harness = agent(tmp_path, provider)
        async with harness:
            for state in (False, True, False):
                masking.configure(state)
                await harness.turn(f"hello {ADA}")

    asyncio.run(go())
    assert [ADA in got for got in provider.got] == [True, False, True]
    assert [masking.HINT in got for got in provider.got] == [False, True, False]


def test_summaries_are_masked_too(tmp_path):
    provider = Provider(*[lambda got: [TextPart("word " * 400)]] * 4, *[lambda got: [TextPart(f"## Task\nwrite to {token_in(got)}")]] * 6)

    async def go():
        harness = agent(tmp_path, provider)
        async with harness:
            for _ in range(4):
                await harness.turn(f"hello {ADA} " + "text " * 400)
            await harness.compact()
        return harness

    harness = asyncio.run(go())
    assert len(provider.got) > 4 and not any(ADA in got for got in provider.got)
    assert harness.ce.last_report["summarized"] and f"write to {ADA}" in harness.ce.last_report["summary"]


def test_when_masking_breaks_nothing_is_sent(tmp_path, monkeypatch):
    provider, events = Provider(), []

    def broken(self, text):
        raise RuntimeError("broken")

    monkeypatch.setattr(masking.Finder, "find", broken)

    async def go():
        harness = agent(tmp_path, provider, events)
        async with harness:
            await harness.turn(f"hello {ADA}")

    asyncio.run(go())
    assert provider.got == [] and any(k == "error" for k, _ in events)


def test_every_way_to_send_messages_is_covered():
    """If a new Pydantic AI adds one, this fails until MaskedModel handles it."""
    local = {"prepare_messages", "_durable_unit_messages"}          # only change the list, on this PC
    sending = {name for cls in (Model, WrapperModel) for name, f in vars(cls).items()
               if inspect.isfunction(f) and not name.startswith("_")
               and {"messages", "request_context", "request"} & set(inspect.signature(f).parameters)}
    missing = sending - set(vars(masking.MaskedModel)) - local
    # they get what batch_encode has made, or answers, not messages
    assert missing <= {"batch_request_size", "batch_decode"}, missing


def test_counting_tokens_and_direct_requests_are_masked():
    seen = []

    class Counting(WrapperModel):
        async def count_tokens(self, messages, settings, params):
            seen.append((messages, params))

    model = masking.MaskedModel(Counting(Provider().model()), masking.Mask())
    asyncio.run(model.count_tokens([ModelRequest(parts=[UserPromptPart(ADA)], instructions=f"I am {ADA}")], None, ModelRequestParameters()))
    assert seen and ADA not in str(seen)
    with pytest.raises(NotImplementedError):
        asyncio.run(model.compact_messages(None))


# ---------------------------------------------------- the editor's switch ---

def test_the_editor_switches_it_for_all_chats(tmp_path, monkeypatch):
    from swarm.cli.acp import ACPServer

    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    masking.configure(False)
    out = io.StringIO()

    async def go():
        server = ACPServer(io.StringIO(), out, model=Provider().model())
        hello = await server.initialize({})
        assert hello["agentCapabilities"]["_meta"]["swax"]["mask"] == 1
        for i, params in enumerate([{"on": True, "words": ["Falcon"]}, {"on": "yes"}, {"on": False}]):
            await server.handle_message({"id": i, "method": "_swax/mask", "params": params})
            if i < 2:
                assert masking.settings() == masking.Settings(True, ("Falcon",))
        await server.hub.close()

    asyncio.run(go())
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert answers[0]["result"] == {"on": True, "words": 1} and "error" in answers[1] and not masking.settings().on
