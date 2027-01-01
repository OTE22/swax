"""/borrow: a friend's swax runs your model requests, within what they agreed to."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from pydantic_ai import Agent, BinaryContent, ImageUrl
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.hub import Hub
from swarm.net.borrow import BorrowedModel, BorrowError, Loan, LoanBook, LoanDecision, is_out_of_tokens, parse_tokens
from swarm.net.identity import Identity, scrub_keys
from swarm.net.node import SwaxNode
from swarm.net.relay import Relay
from swarm.tools.toolbox import Toolbox


class Lender:
    def __init__(self, decision=None):
        self.decision, self.offers = decision or LoanDecision(True), []

    async def confirm_loan(self, offer):
        self.offers.append(offer)
        return self.decision


def says(text="ok", seen=None):
    async def stream(messages, info):
        if seen is not None:
            seen.append((messages, info))
        yield text
    return FunctionModel(stream_function=stream)


def ask(text="hi"):
    return [ModelRequest(parts=[UserPromptPart(text)])]


async def until(test, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if test():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.fixture
def pair(tmp_path):
    """Run a scenario with a borrower and a lender who are friends on a live relay."""
    runs = iter(range(9))

    def go(scenario, model=None, decision=None):
        home = tmp_path / f"run{next(runs)}"
        home.mkdir()

        async def main():
            relay = await Relay("127.0.0.1", 0).start()
            nodes = []
            for name in ("bob", "alice"):
                node = SwaxNode(Hub(), Identity.generate(name), relay_url=relay.url, visibility="private",
                                confirm=Lender(decision), friends_path=home / f"{name}f.json",
                                audit_path=home / f"{name}a.jsonl", loans_path=home / f"{name}l.json")
                node.seen = []
                node.hub.events.subscribe(lambda e, n=node: n.seen.append((e.kind, e.data)))
                nodes.append(node)
            bob, alice = nodes
            for me, other in ((bob, alice), (alice, bob)):
                i = other.identity
                me.friends.add_friend(address=i.address, handle=i.handle, ed25519_pub=i.ed25519_pub_b64,
                                      x25519_pub=i.x25519_pub_b64)
            await alice.hub.spawn("main", model or says(), root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None))
            await bob.connect()
            await alice.connect()
            try:
                await scenario(bob, alice)
            finally:
                await bob.hub.close()
                await alice.hub.close()
                await relay.close()
        asyncio.run(asyncio.wait_for(main(), 25))
    return go


async def borrow(bob, tokens=None):
    await bob.loans.ask("@alice", tokens)
    assert await until(lambda: any(k == "net_loan_answer" for k, _ in bob.seen))
    answer = [d for k, d in bob.seen if k == "net_loan_answer"][-1]
    return bob.loans.loans.get(answer.get("loan_id")), answer


def call(bob, loan, messages=None, settings=None, **params):
    return bob.loans.call_model(loan, messages or ask(), settings, ModelRequestParameters(**params))


@pytest.mark.parametrize("text, n", [("200k", 200_000), ("1.5M", 1_500_000), ("50,000", 50_000), ("1000", 1000)])
def test_parse_tokens(text, n):
    assert parse_tokens(text) == n


@pytest.mark.parametrize("text", ["", "k", "-5k", "0", "abc", "1.2.3k", "999", "nan", "infk", "1e9", "9999999m", "٣٠٠٠"])
def test_parse_tokens_refuses(text):
    with pytest.raises(ValueError):
        parse_tokens(text)


def test_an_agent_works_on_a_loan_and_tools_run_on_the_borrowers_side(pair):
    async def stream(messages, info):
        if len(messages) == 1:
            assert [t.name for t in info.function_tools] == ["add"]
            yield {0: DeltaToolCall(name="add", json_args='{"a": 2, "b": 3}', tool_call_id="c1")}
        else:
            yield f"the answer is {messages[-1].parts[0].content}"

    async def scenario(bob, alice):
        loan, answer = await borrow(bob, 50_000)
        assert answer["ok"] and loan.granted == 50_000 and alice.confirm.offers[0].asked == 50_000
        agent, ran = Agent(BorrowedModel(bob.loans, loan)), []

        @agent.tool_plain
        def add(a: int, b: int) -> int:
            ran.append((a, b))
            return a + b
        assert (await agent.run("add 2 and 3")).output == "the answer is 5"
        async with agent.run_stream("add 2 and 3") as r:
            assert await r.get_output() == "the answer is 5"
        assert ran == [(2, 3)] * 2
        given = alice.loans.loans[loan.loan_id]
        assert given.calls_used == loan.calls_used == 4 and given.used == loan.used > 0
        assert "via @alice" in BorrowedModel(bob.loans, loan).model_name
    pair(scenario, FunctionModel(stream_function=stream))


def test_the_lender_can_choose_the_amount_or_say_no(pair):
    async def less(bob, alice):
        loan, _ = await borrow(bob)
        assert (loan.granted, loan.calls) == (7_000, 3) and alice.confirm.offers[0].asked is None
    pair(less, decision=LoanDecision(True, 7_000, 3))

    async def no(bob, alice):
        loan, answer = await borrow(bob, 5_000)
        assert loan is None and answer["reason"] == "declined"
    pair(no, decision=LoanDecision(False))


def test_limits_are_enforced_by_the_lender_not_the_borrower(pair):
    seen = []

    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 2_000)
        await call(bob, loan, settings={"max_tokens": 999_999, "extra_body": {"x": 1}, "timeout": 1})
        used = seen[-1][1].model_settings
        assert used["max_tokens"] < 2_000 and not {"extra_body", "timeout"} & set(used)
        loan.granted, loan.used, loan.calls = 10**9, 0, 10**9                # a cheating borrower
        with pytest.raises(BorrowError, match="too small") as err:
            await call(bob, loan, ask("x" * 9_000))
        assert err.value.ended and alice.loans.loans[loan.loan_id].ended and len(seen) == 1
        with pytest.raises(BorrowError, match="over"):
            await call(bob, loan)
        assert any(k == "net_loan_over" for k, _ in bob.seen)
    pair(scenario, says(seen=seen))

    async def calls(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        await call(bob, loan)
        loan.calls = 99
        with pytest.raises(BorrowError, match="no requests left"):
            await call(bob, loan)
    pair(calls, decision=LoanDecision(True, calls=1))


def test_parallel_requests_cannot_overrun_a_loan(pair):
    async def slow(messages, info):
        await asyncio.sleep(0.3)
        yield "z" * 100

    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 3_000)
        got = await asyncio.gather(*(call(bob, loan, settings={"max_tokens": 2_000}) for _ in range(8)),
                                   return_exceptions=True)
        assert any(isinstance(g, BorrowError) for g in got) and any(not isinstance(g, Exception) for g in got)
        assert alice.loans.loans[loan.loan_id].used <= 3_000
        assert not any(alice.loans._reserved.values())
    pair(scenario, FunctionModel(stream_function=slow))


def test_daily_limit_and_lending_off(pair):
    async def scenario(bob, alice):
        alice.loans.set_limit(10_000)
        loan, _ = await borrow(bob, 50_000)
        assert loan.granted == 10_000                       # capped even though the lender just said yes
        bob.seen.clear()
        assert "daily limit" in (await borrow(bob, 5_000))[1]["reason"]
        alice.loans.set_limit(0)
        bob.seen.clear()
        assert "not lending" in (await borrow(bob, 5_000))[1]["reason"]
        assert len(alice.confirm.offers) == 1
    pair(scenario)


def test_revoke_stops_a_request_in_progress(pair):
    started = asyncio.Event()

    async def forever(messages, info):
        started.set()
        await asyncio.sleep(60)
        yield "never"

    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        running = asyncio.create_task(call(bob, loan))
        await started.wait()
        assert await alice.loans.revoke("@bob") == 1
        assert await until(lambda: loan.ended == "stopped by the lender")
        with pytest.raises(BorrowError):
            await asyncio.wait_for(running, 3)
        with pytest.raises(BorrowError, match="over"):
            await call(bob, loan)
    pair(scenario, FunctionModel(stream_function=forever))


def test_stopping_the_borrowers_turn_cancels_it_at_the_lender(pair):
    state = {}

    async def forever(messages, info):
        state["on"] = True
        try:
            await asyncio.sleep(60)
        finally:
            state["cancelled"] = True
        yield "never"

    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        running = asyncio.create_task(call(bob, loan))
        assert await until(lambda: state.get("on"))
        running.cancel()
        assert await until(lambda: state.get("cancelled") and not alice.loans._running)
    pair(scenario, FunctionModel(stream_function=forever))


def test_a_request_cannot_make_the_lender_fetch_a_url(pair):
    seen = []

    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        with pytest.raises(BorrowError, match="links to files"):
            await call(bob, loan, ask([ImageUrl("http://192.168.0.1/admin")]))
        assert not seen
        await call(bob, loan, ask(["look", BinaryContent(b"\x89PNG", media_type="image/png")]))
        assert seen[0][0][0].parts[0].content[1].data == b"\x89PNG"
        with pytest.raises(BorrowError, match="too big"):
            await call(bob, loan, ask("x" * 2_000_000))
    pair(scenario, says(seen=seen))


def test_lender_errors_do_not_leak_their_account(pair):
    async def broke(messages, info):
        raise ModelHTTPError(429, "m", {"message": "org-SECRET over quota"})
        yield

    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        with pytest.raises(BorrowError) as err:
            await call(bob, loan)
        assert "out of tokens too" in str(err.value) and "SECRET" not in str(err.value) and loan.used == 0
    pair(scenario, FunctionModel(stream_function=broke))


def test_strangers_and_former_friends_get_nothing(pair):
    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        alice.friends.remove_friend(bob.identity.address)
        await alice.set_status()
        with pytest.raises(BorrowError, match="friend"):
            await call(bob, loan)
        with pytest.raises(LookupError):
            await bob.loans.ask("@nobody", None)
        # An answer nobody asked for doesn't create a loan.
        await bob.loans.on_message(alice.identity.address, {"op": "loan_answer", "loan_id": "zz", "ok": True,
                                                            "tokens": 5, "calls": 5, "seconds": 5})
        assert "zz" not in bob.loans.loans
    pair(scenario)


def test_a_borrowed_model_is_never_lent_on(pair):
    async def scenario(bob, alice):
        loan = Loan("x", "@carol#1", "borrowed", 9_000, 9, time.time() + 99, time.time(), model="m")
        alice.hub.sessions["main"].harness.use_borrowed_model(BorrowedModel(alice.loans, loan))
        assert "no model of their own" in (await borrow(bob, 5_000))[1]["reason"]
    pair(scenario)


def test_blocked_modes_stop_every_request(pair):
    async def scenario(bob, alice):
        loan, _ = await borrow(bob, 50_000)
        mode = [""]
        agent = Agent(BorrowedModel(bob.loans, loan, lambda: mode[0]))
        await agent.run("hi")
        mode[0] = "yolo is on"
        with pytest.raises(BorrowError, match="yolo is on"):
            await agent.run("hi")
    pair(scenario)


def test_loans_survive_a_restart_and_a_broken_file_lends_nothing(tmp_path):
    book = LoanBook(None, tmp_path / "l.json")
    now = time.time()
    book.loans["a"] = Loan("a", "@x#1", "lent", 5_000, 5, now + 50, now, used=10)
    book.loans["b"] = Loan("b", "@x#1", "lent", 5_000, 5, now - 1, now)
    book.set_limit(9_000)
    again = LoanBook(None, tmp_path / "l.json")
    assert again.loans["a"] == book.loans["a"] and again.loans["b"].problem() == "expired"
    assert again.room_for("@x#1") == 4_000
    (tmp_path / "l.json").write_text("{broken")
    assert LoanBook(None, tmp_path / "l.json").daily_limit == 0


def test_keys_are_scrubbed_but_code_is_not():
    msg = {"content": "TOKEN = load()\nkey sk-or-v1-abcdefghijklmnop1234 C:\\Users\\bob\\x.py", "n": 1}
    assert scrub_keys(msg) == {"content": "TOKEN = load()\nkey [REDACTED_API_KEY] C:\\Users\\bob\\x.py", "n": 1}


def test_out_of_tokens_detection():
    assert is_out_of_tokens(ModelHTTPError(402, "m")) and is_out_of_tokens(RuntimeError("insufficient_quota"))
    assert not is_out_of_tokens(ModelHTTPError(500, "m")) and not is_out_of_tokens(ValueError("bad"))


def test_switching_models_while_borrowing(tmp_path):
    from swarm.costs import pricing_for
    from swarm.harness import Harness
    from swarm.workspace import Workspace
    h = Harness("test", workspace=Workspace(root=tmp_path), toolbox=Toolbox(local=False, mcp_config=None))
    own = h.model
    loan = Loan("x", "@alice#1", "borrowed", 9_000, 9, time.time() + 99, time.time(), model="gpt-4.1")
    h.use_borrowed_model(BorrowedModel(None, loan))
    h.use_borrowed_model(BorrowedModel(None, loan))
    assert h.own_model is own and pricing_for(h.model_name) == (0.0, 0.0, 0.0)
    assert h.use_own_model() and h.model is own and not h.use_own_model()
    h.use_borrowed_model(BorrowedModel(None, loan))
    h.set_model("test:x")
    assert h.own_model is h.model and json.dumps(h.model_name)


def test_parse_tokens_of_a_number_without_end():
    with pytest.raises(ValueError, match="between"):
        parse_tokens("9" * 400)


@pytest.mark.parametrize("bad", ['{"daily_limit": 5000, "loans": [{"loan_id": "a", "peer": "@x#1", "side": "lent", "granted": "many", "calls": 1, "expires": 9e9, "created": 1}]}',
                                 '{"daily_limit": 5000, "loans": [{"loan_id": "a"}]}', "[]", "{"])
def test_a_broken_list_of_loans_is_kept_and_lends_nothing(tmp_path, bad):
    p = tmp_path / "loans.json"
    p.write_text(bad, encoding="utf-8")
    book = LoanBook(None, p)
    assert book.daily_limit == 0 and not any(ln.problem() == "" for ln in book.loans.values())
    book.set_limit(10_000)
    assert json.loads(p.read_text(encoding="utf-8"))["daily_limit"] == 10_000
    assert any(f != p and f.read_text(encoding="utf-8") == bad for f in tmp_path.iterdir())


def test_what_was_lent_today_still_counts_when_two_windows_write(tmp_path):
    p = tmp_path / "loans.json"
    one, two = LoanBook(None, p), LoanBook(None, p)
    now = time.time()
    one.loans["a"] = Loan("a", "@sam#1", "lent", 100_000, 10, now + 3600, now)
    one.save()
    two.loans["b"] = Loan("b", "@sam#1", "lent", 100_000, 10, now + 3600, now)
    two.save()
    again = LoanBook(None, p)
    assert set(again.loans) == {"a", "b"} and again.room_for("@sam#1") == 300_000
    one.loans["a"].used = 500
    one.save()
    two.save()
    assert LoanBook(None, p).loans["a"].used == 500
