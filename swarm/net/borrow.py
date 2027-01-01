"""/borrow: when your tokens run out, a friend's swax runs your model requests on their account.

The friend's API key never leaves their PC. Each model request travels sealed to the lender,
their swax runs it with the model they have active, and only the answer comes back:

    borrower's agent ─▶ BorrowedModel ─▶ relay (sealed) ─▶ lender's LoanBook ─▶ lender's model
      tools run here ◀────────────────── answer + tokens left ◀──────────┘ counts the tokens

Who protects whom:
- Friends only, and the lender approves each loan. The lender's side counts, so a borrower can't cheat.
- The lender gets the whole conversation, so the borrower is told that before asking.
- The lender's answers steer the borrower's tools, so a loan can't be used while tools are auto-approved.
- A request can't make the lender's PC fetch a URL or use files in their provider account.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    FileUrl,
    ModelMessagesTypeAdapter,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    UploadedFile,
)
from pydantic_ai.models import CompletedStreamedResponse, Model, ModelRequestParameters

from swarm import paths as _paths
from swarm.net.identity import clean_remote, scrub_keys
from swarm.within import within

if TYPE_CHECKING:
    from swarm.net.node import SwaxNode

DEFAULT_TOKENS = 200_000            # an agent resends its history at every step, so small loans vanish
DEFAULT_CALLS = 100                 # free models limit requests per day rather than tokens
DEFAULT_DAILY_LIMIT = 500_000       # per friend; the lender still approves each loan
MIN_TOKENS = 1_000
MAX_TOKENS = 100_000_000
LOAN_SECONDS = 24 * 3600.0
ANSWER_SECONDS = 15 * 60.0          # how long a request waits for the lender's yes or no
CALL_TIMEOUT = 300.0
MIN_ANSWER_TOKENS = 256
MAX_PARALLEL_CALLS = 3
MAX_REQUEST_BYTES = 1_300_000       # sealing adds a third, and the relay's limit is 2 MB
_SETTINGS = ("max_tokens", "temperature", "top_p", "parallel_tool_calls")

_PARAMS = TypeAdapter(ModelRequestParameters)
_RESPONSE = TypeAdapter(ModelResponse)


class BorrowError(RuntimeError):
    """A loan can't be used. `ended` means it is over for good, not just failing now."""

    def __init__(self, text: str, *, ended: bool = False):
        super().__init__(text)
        self.ended = ended


def parse_tokens(text: str) -> int:
    """'200k', '1.5m', '50,000' or '50000' -> a number of tokens."""
    raw = text.strip().lower().replace(",", "").replace("_", "")
    scale = {"k": 1_000, "m": 1_000_000}.get(raw[-1:], 1)
    digits = raw[:-1] if scale > 1 else raw
    if not digits.replace(".", "", 1).isdecimal() or not digits.isascii():
        raise ValueError(f"{text!r} is not a number of tokens. Write it like 200k, 1.5m or 50000.")
    n = int(min(float(digits) * scale, 10.0 ** 15))         # float() makes infinity of 400 digits
    if not MIN_TOKENS <= n <= MAX_TOKENS:
        raise ValueError(f"Choose between {MIN_TOKENS:,} and {MAX_TOKENS:,} tokens.")
    return n


def is_out_of_tokens(exc: BaseException) -> bool:
    """Does this model error mean the account has no credit or quota left (for now)?"""
    if isinstance(exc, ModelHTTPError) and exc.status_code in (402, 429):
        return True
    text = str(exc).lower()
    return any(s in text for s in ("insufficient_quota", "insufficient credit", "quota exceeded", "exceeded your current quota",
                                   "credit balance", "out of credits", "rate limit"))


@dataclass
class Loan:
    loan_id: str
    peer: str                       # the other person's full address
    side: str                       # "lent" (we pay) or "borrowed" (they pay)
    granted: int
    calls: int                      # model requests allowed
    expires: float
    created: float
    used: int = 0
    calls_used: int = 0
    model: str = ""
    ended: str = ""                 # why it is over, "" while it can be used

    @property
    def left(self) -> int:
        return max(0, self.granted - self.used)

    def problem(self) -> str:
        if self.ended:
            return self.ended
        if time.time() >= self.expires:
            return "expired"
        if self.left < MIN_ANSWER_TOKENS:
            return "used up"
        if self.calls_used >= self.calls:
            return "used up (no requests left)"
        return ""


@dataclass
class LoanOffer:
    """What the lender is asked to approve."""
    req_id: str
    sender: str
    asked: int | None               # None: the lender chooses
    suggested: int
    room: int                       # what today's limit still allows
    model: str


@dataclass
class LoanDecision:
    approved: bool
    tokens: int | None = None
    calls: int | None = None


class LoanBook:
    """Both sides of borrowing for one node, saved in ~/.swax/loans.json."""

    def __init__(self, node: SwaxNode, path: Path | None = None):
        self.node = node
        self._path = path
        self._lock = threading.Lock()
        self.loans: dict[str, Loan] = {}
        self.daily_limit = DEFAULT_DAILY_LIMIT
        self._asked: dict[str, str] = {}                    # loan_id -> lender we asked
        self._reserved: dict[str, int] = {}                 # loan_id -> tokens held by calls in progress
        self._running: dict[str, asyncio.Task] = {}         # call_id -> a call we run for a borrower
        self._telling: set[asyncio.Task] = set()            # kept here: asyncio may drop a task nobody holds
        self._waiting: dict[str, asyncio.Future] = {}       # call_id -> a call we made as borrower
        self._pending_from: set[str] = set()
        self.load()

    @property
    def path(self) -> Path:
        return self._path or (_paths.swax_home() / "loans.json")

    def load(self) -> None:
        from swarm.auth import _read_object
        try:
            raw = _read_object(self.path)
            if raw is None:
                raise ValueError("there is a mistake in it")
            self.daily_limit, self.loans = _read_book(raw)
        except (OSError, ValueError, TypeError, OverflowError):
            self.daily_limit = 0            # unreadable: lend nothing until the user sets a limit again

    def save(self, *, limit: int | None = None) -> None:
        """Together with what another swax window wrote since: what was lent there counts here too.
        `limit`: a new daily limit. Then an OSError is raised if it can't be saved."""
        from swarm.auth import _changing, _kept
        from swarm.budget import _keep_broken
        cutoff = time.time() - 30 * 86_400
        with self._lock:
            try:
                with _changing(self.path, lambda: {"daily_limit": 0}) as data:
                    try:
                        theirs, there = _read_book(data)
                    except (ValueError, TypeError, OverflowError) as exc:
                        copy = _keep_broken(self.path)
                        _kept.append((self.path.name, copy))
                        if not copy:
                            raise OSError(f"{self.path} can't be read, and could not be put aside") from exc
                        theirs, there = 0, {}
                    for loan_id, other in there.items():
                        mine = self.loans.setdefault(loan_id, other)
                        mine.used, mine.calls_used = max(mine.used, other.used), max(mine.calls_used, other.calls_used)
                        mine.ended = mine.ended or other.ended
                    self.daily_limit = theirs if limit is None else limit
                    data.clear()
                    data.update(daily_limit=self.daily_limit, loans=[asdict(ln) for ln in self.loans.values() if ln.created > cutoff])
            except OSError:
                if limit is not None:
                    raise

    def _event(self, kind: str, **data) -> None:
        self.node.hub.events.publish("network", kind, data)

    # ------------------------------------------------------------- lender ---

    def set_limit(self, tokens: int) -> None:
        self.save(limit=tokens)

    def room_for(self, peer: str) -> int:
        """How much this friend may still borrow today. Unused parts of ended loans don't count."""
        day = time.time() - 86_400
        spoken_for = sum(ln.used if ln.problem() else ln.granted for ln in self.loans.values()
                         if ln.side == "lent" and ln.peer == peer and ln.created > day)
        return max(0, self.daily_limit - spoken_for)

    def _lender_model(self) -> Any:
        """The model we would lend: our main agent's own one, never one we borrowed ourselves."""
        sess = self.node.hub.sessions.get("main") or next(iter(self.node.hub.sessions.values()), None)
        if sess is None or isinstance(sess.harness.model, BorrowedModel):
            return None
        return sess.harness.model

    async def _on_loan_request(self, peer: str, msg: dict) -> None:
        loan_id = str(msg.get("loan_id", ""))
        asked = msg.get("tokens")
        if not (asked is None or (type(asked) is int and 0 < asked <= MAX_TOKENS)) or loan_id in self.loans or not self.node.take_id(loan_id):
            return
        model, room = self._lender_model(), self.room_for(peer)

        async def refuse(reason: str) -> None:
            await self.node.send_direct(peer, {"op": "loan_answer", "loan_id": loan_id, "ok": False, "reason": reason})

        if peer in self._pending_from:
            return await refuse("you already have a request waiting for an answer")
        if self.daily_limit <= 0:
            return await refuse("they are not lending")
        if model is None:
            return await refuse("they have no model of their own to lend right now")
        self.save()                     # with what another window of ours lent them today
        room = self.room_for(peer)
        if room < MIN_TOKENS:
            return await refuse("you have reached their daily limit")
        if not hasattr(self.node.confirm, "confirm_loan"):
            return await refuse("their swax can't ask them")
        self._pending_from.add(peer)
        try:
            decision: LoanDecision = await self.node.confirm.confirm_loan(LoanOffer(
                req_id=loan_id, sender=peer, asked=asked, suggested=min(asked or DEFAULT_TOKENS, room), room=room,
                model=str(getattr(model, "model_name", "model"))))
        finally:
            self._pending_from.discard(peer)
        if not decision.approved:
            return await refuse("declined")
        now = time.time()
        granted = min(decision.tokens or min(asked or DEFAULT_TOKENS, room), self.room_for(peer))
        loan = Loan(loan_id, peer, "lent", granted, decision.calls or DEFAULT_CALLS, now + LOAN_SECONDS, now,
                    model=str(getattr(model, "model_name", "model")))
        if loan.problem():
            return await refuse("you have reached their daily limit")
        self.loans[loan_id] = loan
        self.save()
        self.node.audit.record("loan_given", {"peer": peer, "loan_id": loan_id, "tokens": granted})
        await self.node.send_direct(peer, {"op": "loan_answer", "loan_id": loan_id, "ok": True, "tokens": granted,
                                           "calls": loan.calls, "seconds": LOAN_SECONDS, "model": loan.model})
        self._event("net_loan_given", peer=peer, tokens=granted)

    async def _on_model_call(self, peer: str, msg: dict) -> None:
        call_id = str(msg.get("call_id", ""))[:40]
        loan = self.loans.get(str(msg.get("loan_id", "")))

        async def answer(**data) -> None:
            left = {"left": loan.left, "calls_left": max(0, loan.calls - loan.calls_used)} if loan else {}
            await self.node.send_direct(peer, {"op": "call_result", "call_id": call_id, **left, **data})

        if loan is None or loan.side != "lent" or loan.peer != peer:
            return await answer(error="there is no such loan", ended=True)
        if why := loan.problem():
            return await self._finish(loan, why, answer)
        if sum(t.get_name() == f"loan-{loan.loan_id}" for t in self._running.values()) > MAX_PARALLEL_CALLS:
            return await answer(error="too many requests at once")
        model = self._lender_model()
        if model is None:
            return await answer(error="the lender has no model of their own active right now")
        try:
            messages, settings, params = _read_request(msg)
        except Exception as exc:
            return await answer(error=f"the request could not be read: {exc}")

        # Hold tokens before spending them, so parallel calls can't overrun the loan together.
        cost_in = _estimate_tokens(msg)
        free = loan.left - self._reserved.get(loan.loan_id, 0)
        room = free - cost_in
        if room < MIN_ANSWER_TOKENS:
            if self._reserved.get(loan.loan_id):
                return await answer(error="the rest of the loan is in use by another request")
            return await self._finish(loan, "used up (what is left is too small for this conversation)", answer)
        settings["max_tokens"] = min(int(settings.get("max_tokens") or 16_384), room)
        hold = cost_in + settings["max_tokens"]
        self._reserved[loan.loan_id] = self._reserved.get(loan.loan_id, 0) + hold
        loan.calls_used += 1
        spent = cost_in                 # a call that fails or is cancelled half-way still cost the input
        response, why = None, ""
        try:
            async with asyncio.timeout(CALL_TIMEOUT - 10):
                async with model.request_stream(messages, settings, params) as stream:
                    async for _ in stream:
                        pass
                    response = stream.get()
            real = (response.usage.input_tokens or 0) + (response.usage.output_tokens or 0)
            spent = real or cost_in + _estimate_tokens(_RESPONSE.dump_python(response, mode="json"))
        except Exception as exc:
            response = None
            if isinstance(exc, ModelHTTPError):
                spent = 0               # the provider refused it
            # The provider's message can name the lender's account, so only the kind of problem is passed on.
            why = ("the lender's account is out of tokens too" if is_out_of_tokens(exc) else
                   "the lender's model took too long" if isinstance(exc, TimeoutError) else
                   "the lender's model failed")
            self._event("net_loan_call_failed", peer=peer, reason=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            self._reserved[loan.loan_id] -= hold
            loan.used += spent
            self.save()
        if response is None:
            return await answer(error=why)
        await answer(response=_RESPONSE.dump_python(response, mode="json"), used=spent)
        if why := loan.problem():
            self._end(loan, why)

    async def _finish(self, loan: Loan, why: str, answer: Callable) -> None:
        self._end(loan, why)
        await answer(error=f"the loan is over: {why}", ended=True)

    def _end(self, loan: Loan, why: str) -> None:
        if loan.ended:
            return
        loan.ended = why
        self.save()
        self._event("net_loan_over", side=loan.side, peer=loan.peer, loan_id=loan.loan_id, reason=why, used=loan.used)

    async def revoke(self, name: str) -> int:
        """Stop lending to a friend now, including calls in progress."""
        peer = self.node.friends.resolve(name)
        mine = [ln for ln in self.loans.values() if ln.side == "lent" and not ln.problem()
                and (ln.peer == peer or ln.peer.startswith(f"{peer}#"))]
        for loan in mine:
            for call_id, task in list(self._running.items()):
                if task.get_name() == f"loan-{loan.loan_id}":
                    task.cancel()
            self._end(loan, "stopped by the lender")
            try:
                await self.node.send_direct(loan.peer, {"op": "loan_over", "loan_id": loan.loan_id,
                                                        "reason": "stopped by the lender"})
            except (ConnectionError, LookupError):
                pass                    # they find out at their next request
        return len(mine)

    # ----------------------------------------------------------- borrower ---

    def usable(self, name: str = "") -> Loan | None:
        """The loan with the most tokens left, from this friend or from anyone."""
        peer = self.node.friends.resolve(name) if name else ""
        mine = [ln for ln in self.loans.values() if ln.side == "borrowed" and not ln.problem()
                and (not peer or ln.peer == peer)]
        return max(mine, key=lambda ln: ln.left, default=None)

    async def ask(self, name: str, tokens: int | None) -> str:
        """Ask a friend for a loan. The answer arrives later as a net_loan_answer event."""
        peer = self.node.friends.resolve(name)
        if peer not in self.node.friends.friends:
            raise LookupError(f"{peer} is not your friend yet. You can only borrow from friends: /net greet {peer}")
        if peer in self._asked.values():
            raise ValueError(f"You already asked {peer}. Wait for their answer.")
        loan_id = uuid.uuid4().hex[:12]
        self._asked[loan_id] = peer
        try:
            await self.node.send_direct(peer, {"op": "loan_request", "loan_id": loan_id, "tokens": tokens})
        except BaseException:
            self._asked.pop(loan_id, None)
            raise
        asyncio.get_running_loop().call_later(ANSWER_SECONDS + 30, self._asked.pop, loan_id, None)
        return peer

    def _on_loan_answer(self, peer: str, msg: dict) -> None:
        loan_id = str(msg.get("loan_id", ""))
        if self._asked.get(loan_id) != peer:
            return
        self._asked.pop(loan_id)
        if not msg.get("ok"):
            self._event("net_loan_answer", ok=False, peer=peer, reason=clean_remote(msg.get("reason") or "declined")[:200])
            return
        now = time.time()
        tokens, calls, seconds = msg.get("tokens"), msg.get("calls"), msg.get("seconds")
        if not (type(tokens) is int and 0 < tokens <= MAX_TOKENS and type(calls) is int and 0 < calls <= MAX_TOKENS
                and type(seconds) in (int, float) and seconds > 0):         # not true for NaN either
            self._event("net_loan_answer", ok=False, peer=peer, reason="their answer can't be read")
            return
        loan = Loan(loan_id, peer, "borrowed", tokens, calls,
                    now + min(float(seconds), LOAN_SECONDS), now, model=clean_remote(msg.get("model"))[:80])
        self.loans[loan_id] = loan
        self.save()
        self._event("net_loan_answer", ok=True, peer=peer, loan_id=loan_id, tokens=loan.granted, calls=loan.calls,
                    model=loan.model)

    def forget_requests(self) -> int:
        """Give up on requests nobody has answered yet, so a late yes changes nothing."""
        n = len(self._asked)
        self._asked.clear()
        return n

    async def call_model(self, loan: Loan, messages: list, settings: dict | None,
                         params: ModelRequestParameters) -> ModelResponse:
        if why := loan.problem():
            self._end(loan, why)
            raise BorrowError(f"The loan from {loan.peer} is over: {why}.", ended=True)
        call_id = uuid.uuid4().hex[:12]
        body = {"op": "model_call", "loan_id": loan.loan_id, "call_id": call_id,
                "messages": scrub_keys(ModelMessagesTypeAdapter.dump_python(messages, mode="json")),
                "params": _PARAMS.dump_python(params, mode="json"),
                "settings": {k: v for k, v in (settings or {}).items() if k in _SETTINGS and v is not None}}
        size = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
        if size > MAX_REQUEST_BYTES:
            raise BorrowError(f"This conversation is too big to send to the lender ({size / 1e6:.1f} MB). Use /compact, "
                              "and avoid large images.")
        fut = asyncio.get_running_loop().create_future()
        self._waiting[call_id] = (loan.loan_id, fut)
        try:
            await self.node.send_direct(loan.peer, body)
            res = await within(fut, CALL_TIMEOUT)
        except asyncio.TimeoutError:
            raise BorrowError(f"{loan.peer} did not answer in time.") from None
        except asyncio.CancelledError:
            task = asyncio.ensure_future(self._tell_quietly(loan.peer, {"op": "call_cancel", "call_id": call_id}))
            self._telling.add(task)
            task.add_done_callback(self._telling.discard)
            raise
        except (ConnectionError, LookupError) as exc:
            raise BorrowError(f"Can't reach the lender: {exc}") from exc
        finally:
            self._waiting.pop(call_id, None)

        if type(res.get("left")) is int:
            loan.used = max(loan.used, loan.granted - max(0, res["left"]))
        loan.calls_used += 1
        self.save()
        if res.get("error"):
            why = clean_remote(res["error"])[:200]
            if res.get("ended"):
                self._end(loan, why.removeprefix("the loan is over: "))
            raise BorrowError(f"{loan.peer}: {why}.", ended=bool(res.get("ended")))
        try:
            response = _RESPONSE.validate_python(res["response"])
        except Exception as exc:
            raise BorrowError(f"{loan.peer} sent an answer that can't be read.") from exc
        # Only what an agent needs: text, thinking and tool calls (which still go through our own permissions).
        response.parts = [TextPart(clean_remote(p.content)) if isinstance(p, TextPart) else p for p in response.parts
                          if isinstance(p, (TextPart, ThinkingPart, ToolCallPart))]
        return response

    async def _tell_quietly(self, peer: str, body: dict) -> None:
        try:
            await self.node.send_direct(peer, body)
        except Exception:
            pass

    # ------------------------------------------------------------ dispatch ---

    async def on_message(self, peer: str, msg: dict) -> None:
        """A sealed, signed message from a friend (SwaxNode has checked both)."""
        op = msg.get("op")
        if op == "loan_request":
            await self._on_loan_request(peer, msg)
        elif op == "loan_answer":
            self._on_loan_answer(peer, msg)
        elif op == "loan_over":
            loan = self.loans.get(str(msg.get("loan_id", "")))
            if loan and loan.peer == peer and loan.side == "borrowed":
                why = clean_remote(msg.get("reason") or "stopped by the lender")[:200]
                self._end(loan, why)
                for loan_id, fut in list(self._waiting.values()):       # requests in progress end with it
                    if loan_id == loan.loan_id and not fut.done():
                        fut.set_result({"error": f"the loan is over: {why}", "ended": True})
        elif op == "model_call":
            call_id = str(msg.get("call_id", ""))[:40]
            if not call_id or call_id in self._running:
                return
            task = asyncio.current_task()
            task.set_name(f"loan-{msg.get('loan_id')}")
            self._running[call_id] = task
            try:
                await self._on_model_call(peer, msg)
            finally:
                self._running.pop(call_id, None)
        elif op == "call_cancel":
            task = self._running.get(str(msg.get("call_id", "")))
            if task and (loan := self.loans.get(task.get_name().removeprefix("loan-"))) and loan.peer == peer:
                task.cancel()
        elif op == "call_result":
            loan_id, fut = self._waiting.get(str(msg.get("call_id", "")), ("", None))
            loan = self.loans.get(loan_id)
            if fut and not fut.done() and loan and loan.peer == peer:       # only the lender may answer
                fut.set_result(msg)

    def connection_lost(self) -> None:
        for _, fut in list(self._waiting.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("the connection was lost. Try again in a moment"))
        for task in list(self._running.values()):
            task.cancel()


class BorrowedModel(Model):
    """A Pydantic AI model whose requests run on a friend's account."""

    def __init__(self, book: LoanBook, loan: Loan, blocked: Callable[[], str] = lambda: ""):
        super().__init__()
        self.book, self.loan, self._blocked = book, loan, blocked

    @property
    def model_name(self) -> str:
        return f"{self.loan.model} via {self.loan.peer.partition('#')[0]}"

    @property
    def system(self) -> str:
        return "swax-borrowed"

    @property
    def base_url(self) -> str | None:
        return None

    async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
        if why := self._blocked():      # checked at every request: the mode can change during a loan
            raise BorrowError(why)
        settings, params = self.prepare_request(model_settings, model_request_parameters)
        return await self.book.call_model(self.loan, messages, dict(settings or {}), params)

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        response = await self.request(messages, model_settings, model_request_parameters)
        yield CompletedStreamedResponse(response, model_request_parameters=model_request_parameters, replay_events=True)


# ---------------------------------------------------------------- helpers ---

def _read_book(raw: dict) -> tuple[int, dict[str, Loan]]:
    """The daily limit and the loans in the file. ValueError or TypeError if there is a mistake in it."""
    known = {f.name: f.type for f in dataclasses.fields(Loan)}
    kinds = {"str": str, "int": int, "float": (int, float)}
    loans = {}
    for item in raw.get("loans") or []:
        if not isinstance(item, dict):
            raise TypeError("a loan is not an object")
        loan = Loan(**{k: v for k, v in item.items() if k in known})
        for name, kind in known.items():
            if not isinstance(getattr(loan, name), kinds[kind]):
                raise TypeError(name)
        loans[loan.loan_id] = loan
    return max(0, int(raw.get("daily_limit", DEFAULT_DAILY_LIMIT))), loans


def _estimate_tokens(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False)) // 4 + 1


def _holds_remote_file(obj: Any) -> bool:
    if isinstance(obj, (FileUrl, UploadedFile)):
        return True
    if isinstance(obj, dict):
        return any(_holds_remote_file(v) for v in obj.values())
    if isinstance(obj, (list, tuple, set)):
        return any(_holds_remote_file(v) for v in obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return any(_holds_remote_file(getattr(obj, f.name, None)) for f in dataclasses.fields(obj))
    return False


def _read_request(msg: dict) -> tuple[list, dict, ModelRequestParameters]:
    messages = ModelMessagesTypeAdapter.validate_python(msg["messages"])
    params = _PARAMS.validate_python(msg["params"])
    if not messages:
        raise ValueError("it is empty")
    if _holds_remote_file(messages):
        raise ValueError("links to files aren't allowed, only attached images")
    if params.native_tools:
        raise ValueError("provider tools such as web search aren't part of a loan")
    raw = msg.get("settings") or {}
    settings = {k: raw[k] for k in _SETTINGS if isinstance(raw.get(k), (int, float, bool))}
    if int(settings.get("max_tokens", 1)) < 1:
        settings.pop("max_tokens")
    return messages, settings, params
