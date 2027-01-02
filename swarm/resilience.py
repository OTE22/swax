"""Keep a turn alive when the model provider says "wait" or "this model is down".

    too many requests a minute   wait until the provider's own reset time, then send the same request again
    no answer, or no connection  send the same request again, once or twice
    a free model is down         carry on with another free model for this turn, and say so
    a silent model               the person is told after 30 s; another model that they choose then takes the question over at once
    another model is overloaded  or its server has a fault: wait a little longer each time, then send the same request again
    no free model can be reached the network is off: try the chosen one again a few times, then stop and say so
    anything else                raise it, as before

A paid model is never swapped for another one, and nothing free is ever swapped for something paid.
    the answer breaks off        ask the same again: nothing of it has run yet, as tools start when the answer is complete
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import sys
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelQuotaExceededError,
    ModelRequestRejectedError,
    ModelTimeoutError,
    UnexpectedModelBehavior,
)
from pydantic_ai.models.wrapper import WrapperModel

MAX_WAIT = 75.0                 # longer than a one-minute limit needs; a daily limit is not worth waiting for
MAX_TOTAL_WAIT = 240.0          # per request
PATIENCE = 30.0                 # an overloaded free model gets this long, then another free one goes on
BUSY_WAITS = (4.0, 12.0)        # the provider said "too many" but not until when
DOWN_WAITS = (5.0, 15.0, 30.0, 60.0)    # "overloaded", "bad gateway": most often over within a minute or two
SILENCES = (30.0, 60.0, 180.0)  # a free answer that hasn't begun by then hangs: ask again, and wait longer. A paid one gets the client's 10 minutes
TELL_AFTER = 30.0               # so long any other model may be silent before the person is told
FREE_ADDRESSES = ("integrate.api.nvidia.com",)      # costs nothing there, whatever the model is called
RESEND_WAIT = 2.0
MOST_BREAKS = 3                 # answers in a row that broke off: then it is no accident
OFFLINE_WAITS = (10.0, 20.0, 40.0, 60.0, 60.0, 60.0)     # no model can be reached: a dropped Wi-Fi is often back by then
FREE_MODELS = ("super-vl", "ultra", "free")
DOWN_FOR = 600.0                # don't ask a model that was gone again for this long

_down_until: dict[str, float] = {}
_begins: dict[str, float] = {}  # how long the last answer of a free model took to begin: some are always slow


def is_free(model_id: str) -> bool:
    return model_id.endswith(":free") or model_id == "openrouter/free"


def costs_nothing(model: Any) -> bool:
    """Asking this model twice is free. Not the same as `is_free`: another model never stands in for it."""
    return is_free(model.model_name) or httpx.URL(str(getattr(model, "base_url", None) or "")).host in FREE_ADDRESSES


def seconds_until_reset(exc: BaseException) -> float | None:
    """How long the provider asks us to wait, or None when it doesn't say."""
    if (after := getattr(exc, "retry_after", None)) is not None:
        try:
            return max(0.0, float(after))
        except (TypeError, ValueError):
            pass
    found = {str(k).lower(): v for k, v in (getattr(exc, "headers", None) or {}).items()}
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    meta = error.get("metadata") if isinstance(error, dict) else None
    if isinstance(meta, dict) and isinstance(meta.get("headers"), dict):
        found |= {str(k).lower(): v for k, v in meta["headers"].items()}
    for hdr in ("retry-after", "x-ratelimit-reset"):
        val = found.get(hdr)
        if val is None:
            continue
        raw = str(val).strip()
        if re.fullmatch(r"\d+(\.\d+)?", raw):
            value = float(raw)
            if value > 1e11:                    # milliseconds since 1970
                value /= 1000
            return max(0.0, value - time.time()) if value > 1e8 else value
    return None


def is_down(exc: BaseException) -> bool:
    """The model itself can't answer now; another one could."""
    return isinstance(exc, ModelHTTPError) and exc.status_code in (404, 500, 502, 503, 504, 529)


def without_keys(exc: BaseException) -> BaseException:
    """The same error without API keys in it: some servers repeat the key that they refuse, and errors go to screens and logs."""
    from collections.abc import Mapping
    from swarm.auth import load_auth
    from swarm.security.guardrails import DLPScanner
    keys_set = {v for k, v in os.environ.items() if re.search(r"(?i)key|token|secret|password", k) and len(v) >= 8}
    try:
        keys_set |= {str(v.get("api_key")) for v in load_auth().values() if isinstance(v, dict) and len(str(v.get("api_key") or "")) >= 8}
    except Exception:                               # no key store here
        pass
    keys = sorted(keys_set, key=len, reverse=True)

    def clean(x: Any, depth: int = 0) -> Any:
        if isinstance(x, str):
            for key in keys:
                x = x.replace(key, "[your key]")
            return DLPScanner.redact(re.sub(r"\b(?:sk|pk|key)-[\w*.-]{6,}", "[key]", x))[0]
        if depth < 6 and isinstance(x, dict):
            return {k: clean(v, depth + 1) for k, v in x.items()}
        if depth < 6 and isinstance(x, Mapping):
            try:
                return {k: clean(v, depth + 1) for k, v in x.items()}
            except Exception:
                return x
        if depth < 6 and isinstance(x, list):
            return [clean(v, depth + 1) for v in x]
        if depth < 6 and isinstance(x, tuple):
            vals = [clean(v, depth + 1) for v in x]
            if hasattr(x, "_fields"):
                try:
                    return type(x)(*vals)
                except Exception:
                    return tuple(vals)
            return tuple(vals)
        return x

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(seen) < 6:
        seen.add(id(cur))
        for name, value in list(getattr(cur, "__dict__", {}).items()):
            if isinstance(value, (str, dict, list, tuple, Mapping)):
                try:
                    setattr(cur, name, clean(value))
                except (AttributeError, TypeError):
                    pass
        try:
            cur.args = clean(cur.args)
        except (AttributeError, TypeError):
            pass
        if notes := getattr(cur, "__notes__", None):
            try:
                cur.__notes__ = clean(notes)
            except (AttributeError, TypeError):
                pass
        cur = cur.__cause__ or cur.__context__
    return exc


def explain(exc: BaseException) -> str:
    """One plain sentence on what to do about a model error, or "" when we know nothing better."""
    if isinstance(exc, UnexpectedModelBehavior) and "etries" in type(exc).__name__ + str(exc):
        return ("The model got the same thing wrong several times in a row (a tool that does not exist, broken arguments, or an empty answer). The work so far is kept: "
                "say \"continue\", or choose another model with /model. Small free models do this now and then.")
    if not isinstance(exc, ModelAPIError):
        return ""
    code = getattr(exc, "status_code", None)
    name = getattr(exc, "model_name", "") or "The model"
    if code == 401:
        return "The provider refused your API key. Set a new one with /provider connect."
    if isinstance(exc, ModelQuotaExceededError) or code == 402:
        return "Your account has no credit left for this model. Choose a free one with /list free."
    if code == 429:
        wait = seconds_until_reset(exc)
        if wait and wait > MAX_WAIT:
            at = time.strftime("%H:%M", time.localtime(time.time() + wait))
            return f"You have used up a limit of this provider. It opens again at {at}. Or choose another model with /model."
        return f"{name} is getting too many requests. Try again in a minute, or choose another model with /model."
    if isinstance(exc, ModelConnectionError) and not isinstance(exc, ModelHTTPError):
        from swarm import local_ai
        if said := local_ai.why_no_answer(name):
            return f"{said} The work so far is kept: say \"continue\" to go on."
        return f"{name} did not answer, also not when asked again. Check your internet connection, or choose another model with /model. " \
               "The work so far is kept: say \"continue\" to go on."
    if is_down(exc):
        return f"{name} is not available right now. Choose another model with /model, or try again later."
    return ""


def silent(d: dict[str, Any]) -> str:
    return (f"{d['model']} has not begun to answer for {d['seconds']:.0f} seconds. swax goes on waiting. "
            "Choose another model with /model, and that one answers this message at once.")


class PatientModel(WrapperModel):
    """The session's model, with waiting and a free stand-in added. Made anew for each turn."""

    room = 0                                    # tokens for an answer, if one was cut off: more than usual
    broke_off = 0                               # answers in a row that ended in the middle

    def __init__(self, wrapped: Any, emit: Callable[[str, dict], None], *, stand_ins: Callable[[], list] | None = None,
                 own_settings: dict[str, Any] | None = None, too_big: Callable[[str], None] | None = None,
                 newly_chosen: Callable[[], Any] | None = None):
        super().__init__(wrapped)
        self._for, self._own_settings = wrapped, own_settings or {}     # for this model only: a stand-in may not know them
        self._fresh()
        self._too_big = too_big                 # told what the provider said about a request that does not fit
        self._newly_chosen = newly_chosen       # binds the model that the person chose meanwhile; gives what the history has to go through
        self._waiting: asyncio.Timeout | None = None
        self._take_over = False
        self._emit, self._stand_ins = emit, stand_ins or self._free_models
        if is_free(self.wrapped.model_name) and _down_until.get(self.wrapped.model_name, 0) > time.time():
            self._switch("did not answer a moment ago")

    def rebind(self, wrapped: Any, *, own_settings: dict[str, Any] | None = None) -> None:
        """Switch the active model mid-turn (e.g. Smart Router escalation) with fresh settings & _too_big binding."""
        self.wrapped = wrapped
        self._for = wrapped
        self._own_settings = own_settings or {}
        self._fresh()
        self.broke_off = 0

    def chosen_anew(self) -> None:
        """The person chose another model: it is asked from the next step on, and at once while this one is silent.
        An answer that is being written is not cut off."""
        if self._newly_chosen is None:
            return
        self._take_over = True
        if self._waiting is not None and not self._waiting.expired():
            self._waiting.reschedule(asyncio.get_running_loop().time())

    async def _rest(self, seconds: float) -> None:
        """Waits, but not on when the person chooses another model."""
        try:
            async with asyncio.timeout(None) as self._waiting:
                await asyncio.sleep(seconds)
        except TimeoutError:
            if not self._take_over:
                raise
        finally:
            self._waiting = None

    def _fresh(self) -> None:
        """A new request: nothing was tried for it yet."""
        self._resent = 0
        self._unreached: set[str] = set()       # models that could not be reached
        self._offline = 0                       # waits because none could
        self._down = 0                          # waits because the model was overloaded
        self._in_the_middle: BaseException | None = None        # what broke off the answer that was coming

    def _free_models(self) -> list:
        from swarm.providers import make_model
        models = []
        for spec in FREE_MODELS:
            try:
                models.append(make_model(spec))
            except ValueError:                  # no key for it
                pass
        return models

    def _switch(self, why: str) -> bool:
        """Use another free model from now on. Only ever free to free."""
        old = self.wrapped.model_name
        if not is_free(old):
            return False
        for model in self._stand_ins():
            name = model.model_name
            if name != old and is_free(name) and _down_until.get(name, 0) <= time.time():
                self.wrapped = model
                self._emit("model_switched", {"from": old, "to": name, "why": why})
                return True
        return False

    async def _first_one_back(self) -> bool:
        """This free model is gone, and the others are only overloaded for a minute or two: wait for the first of them, don't give up."""
        old = self.wrapped.model_name
        others = [m for m in (self._for, *self._stand_ins()) if is_free(m.model_name) and m.model_name != old]
        first = min(others, key=lambda m: _down_until.get(m.model_name, 0), default=None)
        if first is None or self._down >= len(DOWN_WAITS):
            return False
        wait = max(0.0, _down_until.get(first.model_name, 0) - time.time())
        if wait > 2 * MAX_WAIT:
            return False
        self._down += 1
        self._emit("model_wait", {"seconds": wait, "model": first.model_name, "why": "overloaded"})
        await self._rest(wait)
        self.wrapped = first
        self._emit("model_switched", {"from": old, "to": first.model_name, "why": "is not available right now"})
        return True

    async def _recover(self, exc: Exception, waits: list[float]) -> bool:
        """True when the same request should be sent again."""
        if isinstance(exc, ModelContextWindowExceededError):       # Pydantic AI has the history summarized, and sends it again
            if self._too_big and self.wrapped is self._for:
                self._too_big(f"{exc} {getattr(exc, 'body', '')}")
            return False
        if isinstance(exc, ModelConnectionError) and not isinstance(exc, ModelHTTPError):
            free = is_free(self.wrapped.model_name)
            if self._resent < (2 if costs_nothing(self.wrapped) else 1):
                self._resent += 1
                self._emit("model_wait", {"seconds": RESEND_WAIT, "model": self.wrapped.model_name, "why": "no answer"})
                await self._rest(RESEND_WAIT)
                return True
            return free and await self._not_reached()
        if isinstance(exc, ModelQuotaExceededError) or not isinstance(exc, ModelHTTPError):
            return False
        if exc.status_code == 429:
            asked = seconds_until_reset(exc)
            only_here = "upstream" in f"{exc} {getattr(exc, 'body', '')}"      # this model is overloaded, not our account used up
            if only_here and is_free(self.wrapped.model_name) and sum(waits) >= PATIENCE:
                name = self.wrapped.model_name
                if self._switch("is overloaded"):
                    _down_until[name] = time.time() + 120
                    waits.clear()
                    return True
            if asked is None:
                wait = BUSY_WAITS[len(waits)] if len(waits) < len(BUSY_WAITS) else None
            else:
                wait = asked + random.uniform(0.5, 2.0)         # agents that wait together don't return together
                if len(waits) >= 3:                 # it says "in a second" again and again: believe it less each time
                    wait = max(wait, 2.0 ** len(waits))
            if wait is not None and wait <= MAX_WAIT and sum(waits) + wait <= MAX_TOTAL_WAIT:
                waits.append(wait)
                self._emit("model_wait", {"seconds": wait, "model": self.wrapped.model_name})
                await self._rest(wait)
                return True
            if (asked is None or only_here) and is_free(self.wrapped.model_name):
                name = self.wrapped.model_name
                _down_until[name] = time.time() + max(float(asked or 0.0), 120.0)
                if self._switch("is overloaded"):
                    waits.clear()
                    return True
            return False
        if not is_down(exc):
            return False
        if is_free(self.wrapped.model_name):
            _down_until[self.wrapped.model_name] = time.time() + (DOWN_FOR if exc.status_code == 404 else 60)
            if self._switch("is not available right now") or exc.status_code == 404 and await self._first_one_back():
                return True
        if exc.status_code == 404 or self._down >= len(DOWN_WAITS):     # what isn't there won't be there in a minute either
            return False
        wait = max(DOWN_WAITS[self._down], seconds_until_reset(exc) or 0.0)
        if wait > MAX_WAIT:
            return False
        self._down += 1
        self._emit("model_wait", {"seconds": wait, "model": self.wrapped.model_name, "why": "overloaded"})
        await self._rest(wait)
        return True

    async def ask_again(self, exc: BaseException) -> bool:
        """The answer stopped in the middle, by no wish of anybody: a dropped line, a server that restarts. The person is told, and it is asked for again."""
        chain, e = [], exc
        while e is not None and len(chain) < 6:
            chain.append(e)
            e = e.__cause__ or e.__context__
        if self._in_the_middle is None or self._in_the_middle not in chain or self.broke_off >= MOST_BREAKS:
            return False
        transport_types: tuple[type[BaseException], ...] = (httpx.TransportError, ConnectionError, TimeoutError)
        try:
            import httpx2
            transport_types = (*transport_types, httpx2.TransportError)
        except Exception:
            pass
        lost = isinstance(exc, transport_types) or isinstance(exc, ModelAPIError) and not isinstance(
            exc, (ModelRequestRejectedError, ModelQuotaExceededError))
        if not lost or isinstance(exc, ModelHTTPError) and exc.status_code < 500 and exc.status_code not in (408, 429):
            return False
        self.broke_off += 1
        self._in_the_middle = None
        wait = max(RESEND_WAIT * self.broke_off, min(seconds_until_reset(exc) or 0.0, MAX_WAIT))
        self._emit("model_wait", {"seconds": wait, "model": self.wrapped.model_name, "why": "broke off"})
        await self._rest(wait)
        return True

    async def _not_reached(self) -> bool:
        """This free model can't be reached. Each of the others gets one chance. When all are out of reach it is the network,
        not the models: go back to the chosen one, wait longer each time, and give up in the end."""
        name = self.wrapped.model_name
        if not self._offline:
            self._unreached.add(name)
            _down_until[name] = time.time() + 60
            if self._switch("does not answer"):
                self._resent = 0
                return True
            for tried in self._unreached:           # nothing is known against these models
                _down_until.pop(tried, None)
            if len(self._unreached) > 1 and self.wrapped is not self._for:
                self.wrapped = self._for
                self._emit("model_switched", {"from": name, "to": self._for.model_name, "why": "does not answer either"})
        if len(self._unreached) < min(2, 1 + len(self._stand_ins())) or self._offline >= len(OFFLINE_WAITS):
            return False
        wait = OFFLINE_WAITS[self._offline]
        self._offline += 1
        self._emit("model_wait", {"seconds": wait, "model": self.wrapped.model_name, "why": "no connection"})
        await self._rest(wait)
        return True

    def _with_own(self, given: Any) -> Any:
        own = self._own_settings if self.wrapped is self._for else {}
        room = {"max_tokens": self.room} if self.room else {}
        return {**(given or {}), **own, **room} if own or room else given

    async def request(self, messages, model_settings, model_request_parameters):
        waits: list[float] = []
        self._fresh()
        while True:
            try:
                return await self.wrapped.request(messages, self._with_own(model_settings), model_request_parameters)
            except (ModelHTTPError, ModelConnectionError, ModelContextWindowExceededError) as exc:
                if not await self._recover(exc, waits):
                    raise

    async def _open(self, opened):
        """Wait for the answer to begin."""
        name, tell = self.wrapped.model_name, None
        if costs_nothing(self.wrapped):
            patience = min(SILENCES[-1], max(SILENCES[min(self._resent, len(SILENCES) - 1)], 2 * _begins.get(name, 0.0)))
        else:                                   # asking twice may cost twice: only say what goes on
            patience = None
            tell = asyncio.get_running_loop().call_later(TELL_AFTER, self._emit, "model_silent", {"model": name, "seconds": TELL_AFTER})
        limit, asked = asyncio.timeout(patience), time.monotonic()
        self._waiting = limit
        try:
            async with limit:
                stream = await opened.__aenter__()
            _begins[name] = time.monotonic() - asked
            return stream
        except TimeoutError:
            if not limit.expired() or self._take_over:
                raise
            raise ModelTimeoutError(name, f"no answer for {patience:.0f}s") from None
        finally:
            self._waiting = None
            if tell is not None:
                tell.cancel()

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        waits: list[float] = []
        self._fresh()
        while True:
            if self._take_over:
                old, self._take_over = self.wrapped.model_name, False
                messages = (await self._newly_chosen())(messages)
                waits.clear()
                self._emit("model_switched", {"from": old, "to": self.wrapped.model_name, "why": "was changed by you", "chosen": True})
            opened = self.wrapped.request_stream(messages, self._with_own(model_settings), model_request_parameters, run_context)
            try:
                stream = await self._open(opened)
            except TimeoutError:
                if not self._take_over:
                    raise
                continue
            except (ModelHTTPError, ModelConnectionError, ModelContextWindowExceededError) as exc:
                if not await self._recover(exc, waits):
                    raise
                continue
            try:                                # from here on text may have been shown: see `ask_again`
                yield stream
                self.broke_off = 0
            except BaseException as exc:
                self._in_the_middle = exc
                if not await opened.__aexit__(*sys.exc_info()):
                    raise
            else:
                await opened.__aexit__(None, None, None)
            return
