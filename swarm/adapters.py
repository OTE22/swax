"""What Pydantic AI does not do for a provider: test its key, list its models with prices, show its usage.

    ADAPTERS["groq"].models()     -> list[Model], from the provider itself
    ADAPTERS["groq"].test()       -> Status, only "connected" if a request that needs the key worked
    ADAPTERS["openrouter"].usage()

Answering and streaming is swarm/providers.py. A provider is one entry in ADAPTERS; most only need an address.
Names, prices and limits are what the provider says. What it does not say stays None and is shown as unknown.
"""

from __future__ import annotations

import json
import os
import math
import re
import select
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any

from swarm import auth
from swarm import paths as _paths

FREE, PAID, PLAN, LOCAL, UNKNOWN = "free", "paid", "plan", "local", "unknown"
CONNECTED, UNTESTED, REFUSED, FAILED, LIMITED, EXHAUSTED, DISABLED, MISSING = (
    "connected", "not tested", "authentication failed", "connection failed", "rate limited", "credits or subscription exhausted",
    "disabled", "not configured")
MAX_ANSWER = 30_000_000


@dataclass
class Model:
    id: str
    provider: str
    name: str = ""                      # the official name; "" if the provider gives only an id
    tier: str = UNKNOWN
    input: float | None = None          # USD per 1M tokens
    output: float | None = None
    context: int | None = None
    max_output: int | None = None
    tools: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None
    api: str = ""                       # the protocol and its address, where one provider has several
    base: str = ""
    note: str = ""
    efforts: list[str] | None = None    # how hard it can be told to think ("none": not at all), and what it does when not told
    effort: str = ""


@dataclass
class Status:
    state: str
    detail: str = ""
    at: float = 0.0


class Refusal(Exception):
    """An answer that is not a result, as a Status. Never holds the key or the provider's own text."""

    def __init__(self, state: str, detail: str = ""):
        super().__init__(f"{state}: {detail}" if detail else state)
        self.status = Status(state, detail, time.time())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):                 # another address must not get the key
        return None


def _number(value: Any) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


_CODES = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b.")      # what a terminal carries out


def _count(value: Any) -> int | None:
    n = _number(value)
    return int(n) if n and n > 0 else None


_ORIG_URLOPEN = urllib.request.urlopen
_ORIG_BUILD_OPENER = urllib.request.build_opener
_LOCAL_PROBE_LOCK = threading.Lock()
_LOCAL_PROBE_CACHE: dict[tuple[str, int], tuple[float, str]] = {}  # (host, port) -> (monotonic_ts, winning_ip_or_empty)
_LOCAL_DOWN_TTL = 20.0
_LOCAL_UP_TTL = 5.0


def reset_local_probe_cache() -> None:
    """Clear cached loopback port-reachability probes (useful in tests and after /provider connect)."""
    with _LOCAL_PROBE_LOCK:
        _LOCAL_PROBE_CACHE.clear()


def _probe_loopback_sockets(targets: list[tuple[int, str, int]], timeout: float) -> str:
    """Probe IPv4/IPv6 loopback sockets concurrently; returns '127.0.0.1' or '[::1]' on connect, else ''."""
    socks: list[tuple[socket.socket, str]] = []
    for fam, ip, port in targets:
        try:
            s = socket.socket(fam, socket.SOCK_STREAM)
            s.setblocking(False)
            err = s.connect_ex((ip, port))
            if err == 0:
                s.close()
                for prev, _ in socks:
                    try:
                        prev.close()
                    except OSError:
                        pass
                return f"[{ip}]" if fam == socket.AF_INET6 else ip
            socks.append((s, f"[{ip}]" if fam == socket.AF_INET6 else ip))
        except OSError:
            pass
    if not socks:
        return ""
    deadline = time.monotonic() + max(0.02, timeout)
    try:
        pending = list(socks)
        while pending:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return ""
            raw = [s for s, _ in pending]
            try:
                _, writable, errored = select.select([], raw, raw, rem)
            except (OSError, ValueError):
                return ""
            if not writable and not errored:
                return ""
            done_set = set(writable) | set(errored)
            next_pending: list[tuple[socket.socket, str]] = []
            for s, label in pending:
                if s in done_set:
                    try:
                        so_err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    except OSError:
                        so_err = 1
                    if so_err == 0:
                        return label
                else:
                    next_pending.append((s, label))
            pending = next_pending
        return ""
    finally:
        for s, _ in socks:
            try:
                s.close()
            except OSError:
                pass


def resolve_fast_loopback(url: str, *, timeout: float = 0.18, refresh: bool = False) -> tuple[str | None, str]:
    """For loopback HTTP URLs (localhost / 127.0.0.1 / ::1), fast-probe the local port without Windows' 2-4s
    dual-stack ConnectionRefused stall.

    Returns ``(rewritten_url_or_None, state)`` where:
    - ``state == "skip"``: not loopback or urllib was monkeypatched -> caller proceeds untouched.
    - ``state == "down"``: local port is not listening -> caller can fail immediately.
    - ``state == "up"``: local port is open -> ``rewritten_url`` points directly to the responsive IP family.
    """
    if urllib.request.urlopen is not _ORIG_URLOPEN or urllib.request.build_opener is not _ORIG_BUILD_OPENER:
        return None, "skip"
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None, "skip"
    if parts.scheme.lower() != "http":
        return None, "skip"
    host = (parts.hostname or "").lower()
    if host not in ("localhost", "127.0.0.1", "::1"):
        return None, "skip"
    port = parts.port or 80
    key = (host, port)
    now = time.monotonic()
    if not refresh:
        with _LOCAL_PROBE_LOCK:
            cached = _LOCAL_PROBE_CACHE.get(key)
        if cached is not None:
            ts, winner = cached
            ttl = _LOCAL_UP_TTL if winner else _LOCAL_DOWN_TTL
            if now - ts < ttl:
                if not winner:
                    return None, "down"
                if host == "localhost":
                    netloc = f"{winner}:{parts.port}" if parts.port else winner
                    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment)), "up"
                return url, "up"
    if host == "127.0.0.1":
        targets = [(socket.AF_INET, "127.0.0.1", port)]
    elif host == "::1":
        targets = [(socket.AF_INET6, "::1", port)]
    else:
        targets = [(socket.AF_INET, "127.0.0.1", port), (socket.AF_INET6, "::1", port)]
    winner = _probe_loopback_sockets(targets, timeout=timeout)
    with _LOCAL_PROBE_LOCK:
        _LOCAL_PROBE_CACHE[key] = (time.monotonic(), winner)
    if not winner:
        return None, "down"
    if host == "localhost":
        netloc = f"{winner}:{parts.port}" if parts.port else winner
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment)), "up"
    return url, "up"


def fetch(url: str, headers: dict[str, str] | None = None, body: Any = None, timeout: float = 12.0, *, refresh: bool = False) -> Any:
    from swarm.security.guardrails import _refuse_unsafe
    data = None if body is None else json.dumps(body).encode("utf-8")
    try:
        _refuse_unsafe(url, {})             # the person chose this address: the rules for the agent's tools don't count
        target_url = url
        fast_url, lb_state = resolve_fast_loopback(url, refresh=refresh)
        if lb_state == "down":
            raise Refusal(FAILED, "ConnectionRefusedError")
        if lb_state == "up" and fast_url:
            target_url = fast_url
        request = urllib.request.Request(target_url, data, {"User-Agent": "swax", "Accept": "application/json",
                                                            **({"Content-Type": "application/json"} if data else {}), **(headers or {})})
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as answer:
            raw = answer.read(MAX_ANSWER + 1)
        if len(raw) > MAX_ANSWER:
            raise Refusal(FAILED, "the answer is too long")
        return json.loads(raw)
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(4000).decode("utf-8", "replace").lower()
        except OSError:
            text = ""
        wait = (exc.headers.get("Retry-After") or "").strip() if exc.headers else ""
        if exc.code == 402 or exc.code in (403, 429) and any(w in text for w in ("insufficient_quota", "insufficient balance", "insufficient credit", "out of credit", "billing")):
            raise Refusal(EXHAUSTED) from None
        if exc.code == 429:
            raise Refusal(LIMITED, f"try again in {wait} s" if wait.isdigit() else "") from None
        if exc.code in (401, 403) or exc.code == 400 and "api key" in text:
            raise Refusal(REFUSED, f"HTTP {exc.code}") from None
        raise Refusal(FAILED, f"HTTP {exc.code}") from None
    except Refusal:
        raise
    except PermissionError as exc:
        raise Refusal(FAILED, str(exc)) from None
    except ValueError:
        raise Refusal(FAILED, "the answer is not JSON, so this may be a wrong address") from None
    except Exception as exc:                        # no connection, time out, certificate
        reason = getattr(exc, "reason", exc)
        raise Refusal(FAILED, "no answer in time" if isinstance(reason, TimeoutError) else type(reason).__name__) from None


# A model that turns text into numbers, sound or pictures. For programs that list those beside the others without saying what they are.
_NO_CHAT = re.compile(r"(?i)(?:embed|rerank|whisper|stable[-_]?diffusion|sdxl|kokoro|\bbge-|\be5-)")


def neat_address(id: str, typed: str) -> str:
    """The address as requests need it, from what a person typed for a program of their own: "192.168.1.50", "gpu-box:11434"
    and "http://gpu-box" all do. Another provider's address stays as it is."""
    typed = typed.strip().rstrip("/")
    adapter = ADAPTERS.get(id)
    if not typed or adapter is None or not adapter.local:
        return typed
    usual = auth.PROVIDER_BY_ID[id].default_base_url
    try:
        parts = urllib.parse.urlsplit(typed if "://" in typed else f"http://{typed}")
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return typed
    if not host or parts.scheme not in ("http", "https"):
        return typed
    if host == "0.0.0.0":                               # where it listens, not where it is asked
        host = "localhost"
    if port is None and parts.scheme == "http":
        port = urllib.parse.urlsplit(usual).port
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{f'[{host}]' if ':' in host else host}{f':{port}' if port else ''}" + (path if path not in ("", "/api") else "/v1")


class Adapter:
    """A service that talks like OpenAI: GET {address}/models with a bearer key."""

    local = False
    open_list = False                   # it shows its models to anybody, so a list proves nothing about the key
    tier = UNKNOWN                      # of a model whose price is not in the list

    def __init__(self, id: str, address: str = "", **settings: Any):
        self.id, self.default = id, address
        for name, value in settings.items():
            setattr(self, name, value)

    @property
    def entry(self) -> auth.ProviderEntry:
        return auth.PROVIDER_BY_ID[self.id]

    def key(self) -> str:
        e = self.entry
        return auth.key_for(self.id, e.env_var, *e.alt_env_vars) if e.env_var else ""

    def address(self) -> str:
        return neat_address(self.id, auth.address_of(self.id) or self.default)

    def is_set_up(self) -> bool:
        if self.entry.env_var and not self.key():
            return False
        return bool(self.address()) if self.id == "compat" else not self.local or self.id == "ollama" or self.id in _here or bool(auth.address_of(self.id))

    def headers(self) -> dict[str, str]:
        key = self.key()
        return {"Authorization": f"Bearer {key}"} if key else {}

    def raw(self) -> list[dict[str, Any]]:
        data = fetch(self.address() + "/models", self.headers())
        data = data.get("data", data.get("models")) if isinstance(data, dict) else data
        if not isinstance(data, list):
            raise Refusal(FAILED, "the answer is not a list of models")
        return [m for m in data if isinstance(m, dict)]

    def model(self, m: dict[str, Any]) -> Model | None:
        id = str(m.get("id") or "").strip()
        if not id or m.get("type") in ("embedding", "embeddings", "image", "audio", "moderation", "rerank", "transcribe", "video"):
            return None
        name = str(m.get("display_name") or m.get("name") or "").strip()
        return Model(id, self.id, "" if name == id else name, LOCAL if self.local else self.tier,
                     context=next(filter(None, (_count(m.get(k)) for k in ("context_length", "context_window", "max_context_length", "max_model_len", "max_input_tokens"))), None),
                     max_output=next(filter(None, (_count(m.get(k)) for k in ("max_completion_tokens", "max_tokens"))), None), note=self.note)

    note = ""

    def loaded_window(self, id: str) -> int | None:
        """The window a local server really runs this model with, which can be far smaller than the model's own."""
        return None

    def read(self, m: Any) -> Model | None:
        """`model` for an entry as it came over the network or from a file: None if it is none. Names are shown in a
        terminal, so without the codes that one carries out; an id with such codes could not be typed or checked."""
        try:
            found = self.model(m)
        except (AttributeError, TypeError, ValueError, KeyError):
            return None
        if found is None or not found.id.isprintable():
            return None
        found.name = " ".join("".join(c if c.isprintable() else " " for c in _CODES.sub("", found.name)).split())[:200]
        return found

    def listed(self) -> list[dict[str, Any]]:
        """`raw`, or a Refusal if the answer is something else."""
        try:
            return self.raw()
        except (AttributeError, TypeError, KeyError):
            raise Refusal(FAILED, "the answer is not a list of models") from None

    def models(self) -> list[Model]:
        return [x for x in map(self.read, self.listed()) if x is not None]

    def check(self, model: str = "") -> str:
        """A request that needs the key. Raises Refusal."""
        if self.open_list:
            return self.say_hello(model)
        self.listed()
        return ""

    def say_hello(self, model: str) -> str:
        if not model:
            raise Refusal(UNTESTED, "choose one of its models first")
        body = {"model": model, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 1}
        fetch(self.address() + "/chat/completions", self.headers(), body, timeout=40)
        return f"with {model}"

    def test(self, model: str = "") -> Status:
        if disabled(self.id):
            return Status(DISABLED)
        if not self.is_set_up():
            return Status(MISSING)
        try:
            status = Status(CONNECTED, self.check(model), time.time())
        except Refusal as exc:
            status = exc.status
        remember(self.id, status)
        return status

    def usage(self) -> list[tuple[str, str]] | None:
        """[(what, how much)], or None if this provider does not tell."""
        return None

    def used(self) -> list[tuple[str, str]] | None:
        """`usage`, or a Refusal if the answer is something else."""
        try:
            return self.usage()
        except (AttributeError, TypeError, ValueError, KeyError):
            raise Refusal(FAILED, "the answer about the usage can not be read") from None


class OpenRouter(Adapter):
    open_list = True

    def model(self, m):
        id = str(m.get("id") or "").strip()
        if not id:
            return None
        p, what = m.get("pricing") or {}, m.get("architecture") or {}
        cost = [_number(p.get(k)) for k in ("prompt", "completion")]
        each = _number(p.get("request")) or 0                          # music models take no money for tokens, but some for every request
        free = cost == [0, 0] and not each or id.endswith(":free") and None in cost      # the price decides; the name only if there is none
        known = None not in cost and min(cost) >= 0
        can = m.get("supported_parameters")
        name = str(m.get("name") or "").strip()
        maker, colon, rest = name.partition(": ")                       # "Anthropic: Claude Sonnet 5.6"
        efforts, usual = self.thinks(m.get("reasoning"))
        return Model(id, self.id, (rest if colon else name).removesuffix(" (free)"), FREE if free else PAID if known or -1 in cost else UNKNOWN,
                     cost[0] * 1e6 if known else None, cost[1] * 1e6 if known else None, _count(m.get("context_length")),
                     _count((m.get("top_provider") or {}).get("max_completion_tokens")),
                     "tools" in can if isinstance(can, list) else None, "image" in (what.get("input_modalities") or []) if what else None,
                     "reasoning" in can if isinstance(can, list) else None, note="price varies" if -1 in cost else f"${each:g} for every request" if each > 0 else "",
                     efforts=efforts, effort=usual)

    @staticmethod
    def thinks(says: Any) -> tuple[list[str] | None, str]:
        """(the efforts it takes, the one it uses when not told). A model that only thinks or doesn't has "on" and "none"."""
        if not isinstance(says, dict):
            return None, ""
        must, on, named = says.get("mandatory"), says.get("default_enabled"), says.get("supported_efforts")
        named = [str(x) for x in named if x != "none" or not must] if isinstance(named, list) else []
        if not named:
            return (None, "") if must else (["on", "none"], {True: "on", False: "off"}.get(on, ""))
        return named, "off" if on is False else str(says.get("default_effort") or "") if on or must else ""

    def check(self, model=""):
        fetch(self.address() + "/key", self.headers())
        return ""

    def usage(self):
        d = fetch(self.address() + "/key", self.headers()).get("data") or {}
        money = lambda v: "no limit" if v is None else f"${float(v):.4f}"
        return [("Used", money(d.get("usage") or 0)), ("Limit of this key", money(d.get("limit"))), ("Left", money(d.get("limit_remaining")))]


class OpenCode(Adapter):
    """Zen (pay per use) and Go (subscription). Each model says which protocol it speaks."""

    open_list = True
    SPOKEN = ("chat-completions", "responses", "messages")

    def model(self, m):
        api = m.get("recommended_api")
        base = str(((m.get("api") or {}).get(api) or {}).get("base_url") or "")
        if not m.get("id") or m.get("type") != "chat" or api not in self.SPOKEN or not base.startswith("https://opencode.ai/"):   # it gets the key
            return None
        text = (m.get("cost") or {}).get("text") or {}
        cost = [_number((text.get(k) or {}).get("price")) for k in ("input", "output")]
        can, limit = m.get("capabilities") or {}, m.get("limit") or {}
        tier = self.tier if self.tier == PLAN else UNKNOWN if None in cost else FREE if cost == [0, 0] else PAID
        says = lambda k: (can.get(k) or {}).get("supported") if isinstance(can.get(k), dict) else None
        return Model(str(m["id"]), self.id, str(m.get("name") or ""), tier, *cost, _count(limit.get("context")), _count(limit.get("output")),
                     says("tools"), any(str(x).startswith("image") for x in (m.get("modalities") or {}).get("input") or []), says("reasoning"), api, base,
                     "part of the plan" if tier == PLAN else "price depends on the time" if (m.get("cost") or {}).get("multipliers") else "")

    def say_hello(self, model):
        api, base = next(((m.api, m.base) for m in self.models() if m.id == model), ("", ""))
        if not api:
            raise Refusal(UNTESTED, "choose one of its models first")
        if api == "chat-completions":
            fetch(base + "/chat/completions", self.headers(), {"model": model, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 1}, timeout=40)
        elif api == "responses":
            fetch(base + "/responses", self.headers(), {"model": model, "input": "Hi", "max_output_tokens": 16}, timeout=40)
        else:
            fetch(base + "/messages", {**self.headers(), "x-api-key": self.key(), "anthropic-version": "2023-06-01"},
                  {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "Hi"}]}, timeout=40)
        return f"with {model}"


class Anthropic(Adapter):
    def headers(self):
        return {"x-api-key": self.key(), "anthropic-version": "2023-06-01"}

    def raw(self):
        data = fetch(self.address() + "/models?limit=1000", self.headers()).get("data")
        return [m for m in data or [] if isinstance(m, dict)]


class Google(Adapter):
    def headers(self):
        return {"x-goog-api-key": self.key()}               # not in the address: addresses end up in logs

    def raw(self):
        data = fetch(self.address() + "/models?pageSize=1000", self.headers()).get("models")
        return [m for m in data or [] if isinstance(m, dict)]

    def model(self, m):
        id = str(m.get("name") or "").removeprefix("models/")
        if not id or "generateContent" not in (m.get("supportedGenerationMethods") or []):
            return None
        return Model(id, self.id, str(m.get("displayName") or ""), context=_count(m.get("inputTokenLimit")), max_output=_count(m.get("outputTokenLimit")),
                     reasoning=m.get("thinking") if isinstance(m.get("thinking"), bool) else None, note=self.note)


class DeepSeek(Adapter):
    def usage(self):
        d = fetch(self.address() + "/user/balance", self.headers())
        return [("Balance", f"{b.get('total_balance')} {b.get('currency')}") for b in d.get("balance_infos") or [] if isinstance(b, dict)] or None


TIGHT_ROOM = 8_192                                          # still enough for the short rules, a few files and an answer
USUAL_ROOM = 16_384                                         # Ollama's own 4,096 are less than the rules and a few files


class Ollama(Adapter):
    local = True
    _facts: dict[str, dict[str, Any]] = {}                  # what a model can do, by the digest of its file
    _learning = threading.Lock()
    _windows: dict[str, tuple[int | None, float]] = {}      # model -> (the room it runs with, when asked)
    _held: dict[str, int] = {}                              # the most room the memory was enough for, where it was not enough for more
    _usual: dict[str, int] = {}                             # what is asked for when nobody chose
    _silent: dict[str, float] = {}                          # when it did not say what a model can do

    def raw(self):
        data = fetch(self.address().removesuffix("/v1") + "/api/tags", timeout=2).get("models")
        return self.described(data)

    def described(self, listed: Any) -> list[dict[str, Any]]:
        """The entries of /api/tags, with what each model can do. The ones that can't chat are left out."""
        found = [m for m in listed if isinstance(m, dict) and (m.get("name") or m.get("model"))] if isinstance(listed, list) else []
        with ThreadPoolExecutor(6) as pool:
            facts = list(pool.map(lambda m: self.facts(str(m.get("name") or m.get("model")), str(m.get("digest") or "")), found))
        return [{"id": m.get("name") or m.get("model"), "name": m.get("name") or m.get("model"), **f}
                for m, f in zip(found, facts) if f.get("chats", not _NO_CHAT.search(str(m.get("name") or m.get("model"))))]

    def facts(self, id: str, digest: str = "") -> dict[str, Any]:
        """{chats, tools, vision, reasoning, context_length, room}, as far as Ollama says it; {} if it doesn't."""
        key = digest or id
        if key in self._facts:
            return self._facts[key]
        if time.monotonic() - self._silent.get(key, -99.0) < 20:
            return {}
        try:
            told = fetch(self.address().removesuffix("/v1") + "/api/show", body={"model": id}, timeout=3)
            info, can = told.get("model_info") or {}, told.get("capabilities")
            facts: dict[str, Any] = {"context_length": next((_count(v) for k, v in info.items() if k.endswith(".context_length")), None)}
            if isinstance(can, list):
                # one that says "completion" but has neither a build nor a size is no language model (a whisper file, for example)
                facts |= {"chats": "completion" in can and bool(info.get("general.architecture") or facts["context_length"] or told.get("remote_host")),
                          "tools": "tools" in can, "vision": "vision" in can, "reasoning": "thinking" in can}
            if room := re.search(r"(?m)^num_ctx\s+(\d+)", str(told.get("parameters") or "")):
                facts["room"] = int(room[1])
        except (Refusal, AttributeError, TypeError):
            self._silent[key] = time.monotonic()
            return {}
        with self._learning:
            self._facts[key] = self._facts[id] = facts
        return facts

    def check(self, model=""):
        try:
            return super().check(model)
        except Refusal as exc:
            from swarm import local_ai
            if exc.status.state == FAILED and not local_ai.on_this_computer():
                raise Refusal(FAILED, local_ai.no_answer_there()) from None
            raise

    def elsewhere(self, id: str) -> bool:
        """A model that runs in Ollama's own cloud."""
        host = (urllib.parse.urlsplit(self.address()).hostname or "").lower()
        return host == "ollama.com" or host.endswith(".ollama.com") or id.endswith(("-cloud", ":cloud"))

    def _running_with(self, id: str) -> int | None:
        """The room the model has right now, if it is loaded."""
        kept, at = self._windows.get(id, (None, 0.0))
        if not at or time.monotonic() - at > 20:
            kept = None
            try:
                running = fetch(self.address().removesuffix("/v1") + "/api/ps", timeout=1).get("models") or []
                kept = next((_count(m.get("context_length")) for m in running if id in (m.get("name"), m.get("model"), str(m.get("name")).removesuffix(":latest"))), None)
            except (Refusal, AttributeError, TypeError):
                pass
            self._windows[id] = kept, time.monotonic()
        return kept

    def room(self, id: str) -> int:
        """How much swax asks Ollama for, question and answer together. What the person chose with /context; else USUAL_ROOM
        (TIGHT_ROOM with little free memory), or what the model runs with now, or more if Ollama is set up for more. Never more than the model takes or the memory held."""
        from swarm.context import size
        facts = self.facts(id)
        try:
            set_up = int(os.environ.get("OLLAMA_CONTEXT_LENGTH") or 0)
        except ValueError:
            set_up = 0
        asked = size.chosen(f"ollama:{id}") or max(self._usual_room(id), set_up, facts.get("room") or 0)
        return min(filter(None, (asked, facts.get("context_length"), self._held.get(id))))

    def _usual_room(self, id: str) -> int:
        """Decided once for a model: another number in the middle of a chat makes Ollama load it anew."""
        if id not in self._usual:
            from swarm import local_ai
            now = self._running_with(id) or 0
            free = local_ai.free_memory() if local_ai.on_this_computer() else None
            self._usual[id] = now if now >= TIGHT_ROOM else TIGHT_ROOM if free is not None and free < 6 else USUAL_ROOM
        return self._usual[id]

    def less_room(self, id: str, room: int) -> int:
        """The memory of that computer was not enough for more."""
        self._held[id] = room
        self._windows.pop(id, None)
        return room

    def loaded_window(self, id):
        return self.facts(id).get("context_length") if self.elsewhere(id) else self.room(id)

    def model(self, m):
        found = super().model(m)
        if found:
            found.name = found.id                           # its tag is the name it has
            found.tools, found.vision, found.reasoning = m.get("tools"), m.get("vision"), m.get("reasoning")
            if found.tools is False:
                found.note = NO_TOOLS
        return found


NO_TOOLS = "no tools: it can talk, but not read or change files"


class Local(Adapter):
    """A program that runs models and talks like OpenAI, on this computer or on another one."""

    local = True

    def __init__(self, *a: Any, **k: Any):
        super().__init__(*a, **k)
        self._rooms: dict[str, tuple[int | None, float]] = {}

    def room_now(self, id: str) -> int | None:
        """What the running program says about the room this model has, where it says so."""
        return None

    def loaded_window(self, id):
        kept, at = self._rooms.get(id, (None, 0.0))
        if time.monotonic() - at > 20 or not at:
            try:
                kept = self.room_now(id) or kept
            except (Refusal, AttributeError, TypeError):
                pass
            self._rooms[id] = kept, time.monotonic()
        return kept

    def model(self, m):
        found = super().model(m)
        if found and not m.get("type") and _NO_CHAT.search(found.id):
            return None
        if found:
            found.name = found.name or found.id             # whoever runs the server gave it this name
        return found


class LMStudio(Local):
    def _more(self, timeout: float = 3) -> list[dict[str, Any]]:
        """Its own list, which also says what each model is and how it was loaded."""
        data = fetch(self.address().removesuffix("/v1") + "/api/v0/models", timeout=timeout).get("data")
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

    def raw(self):
        try:
            if more := self._more():
                return more
        except (Refusal, AttributeError, TypeError):
            pass                                            # an older one
        return super().raw()

    def model(self, m):
        found = super().model(m)
        if found and m.get("type"):
            found.vision = m["type"] == "vlm"
            found.tools = True if "tool_use" in (m.get("capabilities") or []) else None     # without it, it still tries
        return found

    def room_now(self, id):
        return next((_count(m.get("loaded_context_length")) for m in self._more(1) if m.get("id") == id), None)


class LlamaCpp(Local):
    def room_now(self, id):
        return _count(fetch(self.address().removesuffix("/v1") + "/props", timeout=1)["default_generation_settings"]["n_ctx"])


MAYBE_FREE = "may have a free tier"
ADAPTERS: dict[str, Adapter] = {}


def register(adapter: Adapter) -> None:
    if adapter.id in ADAPTERS:
        raise ValueError(f"provider {adapter.id!r} is registered twice")
    ADAPTERS[adapter.id] = adapter


for _a in (
    OpenRouter("openrouter", "https://openrouter.ai/api/v1"),
    Adapter("openai", "https://api.openai.com/v1"),
    Anthropic("anthropic", "https://api.anthropic.com/v1"),
    Google("google", "https://generativelanguage.googleapis.com/v1beta", note=MAYBE_FREE),
    Adapter("groq", "https://api.groq.com/openai/v1", note=MAYBE_FREE),
    Adapter("mistral", "https://api.mistral.ai/v1", note=MAYBE_FREE),
    DeepSeek("deepseek", "https://api.deepseek.com"),
    Adapter("zai", "https://api.z.ai/api/paas/v4"),
    OpenCode("opencode", "https://opencode.ai/zen/v1"),
    OpenCode("opencode-go", "https://opencode.ai/zen/go/v1", tier=PLAN),
    Adapter("nvidia", "https://integrate.api.nvidia.com/v1", open_list=True),
    Adapter("cerebras", "https://api.cerebras.ai/v1", note=MAYBE_FREE),
    Adapter("together", "https://api.together.xyz/v1"),
    Adapter("fireworks", "https://api.fireworks.ai/inference/v1"),
    Adapter("siliconflow", "https://api.siliconflow.com/v1"),
    Ollama("ollama", "http://localhost:11434/v1"),
    LMStudio("lmstudio", "http://localhost:1234/v1"),
    Local("vllm", "http://localhost:8000/v1"),
    LlamaCpp("llamacpp", "http://localhost:8080/v1"),
    Local("jan", "http://localhost:1337/v1"),
    Local("koboldcpp", "http://localhost:5001/v1"),
    Local("gpt4all", "http://localhost:4891/v1"),
    Adapter("compat"),
):
    register(_a)


# ------------------------------------------- programs on this computer ---

_here: set[str] = set()                                     # found running, without having been connected
_looked = 0.0
_looking = threading.Lock()


def look_around(*, refresh: bool = False) -> list[str]:
    """Which programs that run models are running on this computer. Nobody has to connect those: they need no key.
    Only what answers with a list of models counts, as another program may use the port. Never another computer:
    that one is used when its address was given. SWAX_FIND_LOCAL=0 switches it off."""
    global _looked
    with _looking:
        if os.environ.get("SWAX_FIND_LOCAL", "1").strip().lower() in ("0", "off", "false", "no"):
            _here.clear()
            return []
        if not refresh and _looked and time.monotonic() - _looked < _LOCAL_DOWN_TTL:
            return sorted(_here)
        off = _switched_off()
        ask = [a for a in ADAPTERS.values() if a.local and a.id not in ("ollama", *off) and not auth.address_of(a.id)]

        def runs(a: Adapter) -> bool:
            try:
                if resolve_fast_loopback(a.address(), refresh=refresh)[1] == "down":
                    return False
                return bool(a.models())
            except Exception:                               # whatever listens there may answer anything
                return False
        with ThreadPoolExecutor(max(1, len(ask))) as pool:
            found = {a.id for a, yes in zip(ask, pool.map(runs, ask)) if yes}
        _here.clear()
        _here.update(found)
        _looked = time.monotonic()
        return sorted(found)


def forget_local() -> None:
    """Look anew next time."""
    global _looked
    with _looking:
        _here.clear()
        _looked = 0.0
    Ollama._facts.clear()
    for kept in (Ollama._windows, Ollama._held, Ollama._usual, Ollama._silent):
        kept.clear()
    reset_local_probe_cache()


# ---------------------------------------------------- what was found out ---

def _status_file():
    return _paths.swax_home() / "cache" / "providers.json"


_known_cache: tuple[tuple[str, int, int], dict[str, Any]] | None = None


def _known() -> dict[str, Any]:
    global _known_cache
    p = _status_file()
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
        if _known_cache is not None and _known_cache[0] == key:
            return dict(_known_cache[1])
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        out = data if isinstance(data, dict) else {}
        _known_cache = (key, out)
        return dict(out)
    except (OSError, ValueError):
        return {}


_remembering = threading.Lock()                             # the lists of several providers are fetched at the same time


def remember(id: str, status: Status | None) -> None:
    global _known_cache
    with _remembering:
        known = dict(_known())
        known.pop(id, None)
        if status is not None:
            known[id] = asdict(status)
        try:
            _status_file().parent.mkdir(parents=True, exist_ok=True)
            auth._write_json_secure(_status_file(), known)
        except OSError:
            pass                                            # a full disk: only the note about the last test is lost
        _known_cache = None


def _switched_off() -> list[str]:
    saved = auth.load_config().get("disabled_providers")
    return [str(p) for p in saved] if isinstance(saved, list) else []


def disabled(id: str) -> bool:
    return id in _switched_off()


def set_enabled(id: str, on: bool) -> None:
    with auth.changing_config() as cfg:
        cfg["disabled_providers"] = sorted({*_switched_off()} - {id} | (set() if on else {id}))


def status(id: str) -> Status:
    """The last thing we know, without asking anybody."""
    adapter = ADAPTERS[id]
    if disabled(id):
        return Status(DISABLED)
    if not adapter.is_set_up():
        return Status(MISSING)
    last = _known().get(id)
    if isinstance(last, dict) and last.get("state"):
        return Status(str(last["state"]), str(last.get("detail") or ""), _number(last.get("at")) or 0.0)
    return Status(UNTESTED)


def ready(id: str) -> bool:
    """May its models be offered: set up, and not known to be refused."""
    return id in ADAPTERS and status(id).state in (CONNECTED, UNTESTED, LIMITED, FAILED)


def connect(id: str, *, api_key: str | None = None, base_url: str | None = None) -> None:
    """Save the settings of a provider. Raises vault.VaultError or ValueError; says nothing about whether they work: test() does."""
    if base_url:
        base_url = neat_address(id, base_url)
        from swarm.security.guardrails import SSRFGuard
        ok, why = SSRFGuard.check_url(base_url)
        if not ok:
            raise ValueError(why)
    auth.save_provider_credentials(id, api_key=api_key, base_url=base_url)
    remember(id, None)                              # what we knew was about the old key
    forget_local()
    if disabled(id):
        set_enabled(id, True)


def disconnect(id: str) -> bool:
    gone = auth.remove_provider_credentials(id)
    remember(id, None)
    return gone


__all__ = ["ADAPTERS", "Adapter", "Model", "Refusal", "Status", "connect", "disconnect", "ready", "register", "status"]
