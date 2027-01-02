"""Every model swax can offer in /list, and what a model is called.

    live      what a provider says itself (swarm/adapters.py), cached 24 h in ~/.swax/cache/: OpenRouter's public
              list, and those of the providers you connected
    local     models installed in a running Ollama, LM Studio or vLLM
    curated   the short list in swarm.auth.PROVIDERS, for providers whose own list we don't have
    recent    the last models you chose, first in the picker (~/.swax/config.json)

    find("openai", "gpt-4.1")            the Model, from the lists we have
    full_name("openai:gpt-4.1")          ("GPT-4.1", "OpenAI")
    parse_choice("openai/gpt-4.1")       the spec of what a person typed

Lists are fetched only when needed, and one that fails (offline, Ollama not running) is just left out.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, fields

from swarm import adapters, auth
from swarm.adapters import Model
from swarm import paths as _paths

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
CACHE_SECONDS = 24 * 3600
MAX_RECENT = 6


@dataclass(frozen=True)
class Entry:
    spec: str
    label: str
    provider: str        # provider id from swarm.auth
    tier: str            # free | paid | plan | local | unknown
    note: str = ""
    source: str = "curated"
    info: Model | None = None


def _cache_file():
    return _paths.swax_home() / "cache" / "openrouter_models.json"


def _get_json(url: str, timeout: float, *, refresh: bool = False):
    target_url = url
    fast_url, lb_state = adapters.resolve_fast_loopback(url, refresh=refresh)
    if lb_state == "down":
        raise ConnectionRefusedError(f"local server not listening at {url}")
    if lb_state == "up" and fast_url:
        target_url = fast_url
    req = urllib.request.Request(target_url, headers={"User-Agent": "swax", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(adapters.MAX_ANSWER + 1)
    if len(raw) > adapters.MAX_ANSWER:
        raise ValueError("the answer is too long")
    return json.loads(raw.decode("utf-8"))


def size(tokens: int | None) -> str:
    return "" if not tokens else f"{tokens // 1000}k" if tokens < 1_000_000 else f"{tokens / 1e6:.3g}M"


def entry(m: Model, source: str = "live") -> Entry:
    return Entry(f"{m.provider}:{m.id}", m.name or m.id, m.provider, m.tier,
                 " · ".join(filter(None, [f"{size(m.context)} ctx" if m.context else "", m.note])), source, m)


def parse_openrouter(data: dict) -> list[Entry]:
    parse, listed = adapters.ADAPTERS["openrouter"].read, data.get("data") if isinstance(data, dict) else None
    return [entry(m) for m in map(parse, listed if isinstance(listed, list) else []) if m is not None]


def _fresh(fetched_at: float) -> bool:
    return 0 <= time.time() - fetched_at < CACHE_SECONDS    # one from the future: the clock was wrong, then or now


_openrouter_mem: tuple[tuple[str, int, int], float, list[Entry]] | None = None


_renewing: set[str] = set()
_renew_lock = threading.Lock()


def _renew(provider: str, fetch) -> None:
    """Get a list again in the background, one at a time for each provider."""
    with _renew_lock:
        if provider in _renewing:
            return
        _renewing.add(provider)

    def run() -> None:
        try:
            fetch()
        except Exception:
            pass                                            # the old list stays, and the next look tries again
        finally:
            with _renew_lock:
                _renewing.discard(provider)
    threading.Thread(target=run, name=f"models-{provider}", daemon=True).start()


def openrouter_models(*, refresh: bool = False, timeout: float = 4.0, wait: bool = True) -> tuple[list[Entry], str]:
    """(models, status line). `wait=False`: a list older than a day is given at once and renewed in the background. Uses the cache when it is fresh; falls back to a stale cache offline."""
    global _openrouter_mem
    path = _cache_file()
    fetched_at, old = 0.0, []
    mem_hit = None
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
        if _openrouter_mem is not None and _openrouter_mem[0] == key:
            mem_hit = _openrouter_mem
    except OSError:
        key = None
    if mem_hit is not None and not refresh:
        age = time.time() - mem_hit[1]
        if _fresh(mem_hit[1]):
            models = list(mem_hit[2])
            return models, f"OpenRouter: {len(models)} models (cached {int(age // 3600)}h ago)"
    try:
        if key is not None:
            cached = json.loads(path.read_text(encoding="utf-8"))
        fetched_at, old = float(cached.get("fetched_at") or 0), parse_openrouter(cached.get("data"))
    except Exception:
        fetched_at, old = 0.0, []
    age = time.time() - fetched_at
    if old and _fresh(fetched_at) and not refresh:
        models = old
        if key is not None:
            _openrouter_mem = (key, fetched_at, list(models))
        return models, f"OpenRouter: {len(models)} models (cached {int(age // 3600)}h ago)"
    if old and not refresh and not wait:
        _renew("openrouter", lambda: openrouter_models(refresh=True, timeout=timeout))
        return old, f"OpenRouter: {len(old)} models (from {int(age // 3600)}h ago, being renewed)"
    try:
        data = _get_json(OPENROUTER_MODELS_URL, timeout)
        now = time.time()
        models = parse_openrouter(data)
        if not models:                                      # "I am busy" is an answer too: it must not take the place of the list
            raise ValueError("no models in the answer")
        try:
            _paths.write_private(path, json.dumps({"fetched_at": now, "data": data}))     # whole, also if swax ends now
            st2 = path.stat()
            _openrouter_mem = ((str(path), st2.st_mtime_ns, st2.st_size), now, list(models))
        except OSError:
            pass
        return models, f"OpenRouter: {len(models)} models (live)"
    except Exception as exc:
        if old:
            return old, f"OpenRouter: {len(old)} models (offline, using an old list)"
        return [], f"OpenRouter live list unavailable ({type(exc).__name__}); showing the built-in list"


def ollama_models(timeout: float = 1.0, *, refresh: bool = False) -> list[Entry]:
    """Models installed in a local Ollama, or [] when it isn't running."""
    try:
        url = adapters.ADAPTERS["ollama"].address().removesuffix("/v1") + "/api/tags"
        data = _get_json(url, timeout, refresh=refresh) if _get_json is _ORIG_GET_JSON else _get_json(url, timeout)
        ollama = adapters.ADAPTERS["ollama"]
        found = [ollama.read(m) for m in ollama.described(data.get("models") or [])]
    except Exception:
        return []
    return [entry(m, "local") for m in found if m is not None]


_ORIG_GET_JSON = _get_json


# ---------------------------------------------------- one list per provider ---

_lists: dict[str, tuple[int, float, list[Model]]] = {}      # file -> its state, when it was fetched, what it holds


def _list_file(provider: str):
    return _paths.swax_home() / "cache" / f"models-{provider}.json"


def cached_models(provider: str) -> tuple[list[Model], float]:
    """(the last list of this provider, when it was fetched), without using the network. ([], 0) if there is none."""
    path = _cache_file() if provider == "openrouter" else _list_file(provider)
    try:
        state = path.stat().st_mtime_ns
        if (kept := _lists.get(str(path))) and kept[0] == state:
            return kept[2], kept[1]
        data = json.loads(path.read_text(encoding="utf-8"))
        if provider == "openrouter":
            models = [e.info for e in parse_openrouter(data.get("data") or {})]
        elif data.get("address") != adapters.ADAPTERS[provider].address():
            return [], 0.0                                  # the list of another server
        else:
            known = {f.name for f in fields(Model)}
            models = [Model(**{k: v for k, v in m.items() if k in known}) for m in data["models"]]
        _lists[str(path)] = (state, float(data.get("fetched_at") or 0), models)
        return models, _lists[str(path)][1]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return [], 0.0


def _no_ollama() -> str:
    from swarm import local_ai
    return local_ai.hint() or "Ollama has no model that can chat. Get one in a terminal, for example: ollama pull qwen3:4b"


def provider_models(provider: str, *, refresh: bool = False, wait: bool = True) -> tuple[list[Model], str]:
    """(models, what went wrong). From the provider itself, or the kept list if that is less than a day old. If the
    provider does not answer, the old list with its age."""
    if provider == "openrouter":
        found, status = openrouter_models(refresh=refresh)
        return [e.info for e in found if e.info], "" if found and "old list" not in status else status
    if provider == "ollama":
        found = ollama_models(refresh=refresh)
        return [e.info for e in found if e.info], "" if found else _no_ollama()
    models, when = cached_models(provider)
    if models and not refresh and (0 <= time.time() - when < 20 if adapters.ADAPTERS[provider].local else _fresh(when)):
        return models, ""
    adapter = adapters.ADAPTERS[provider]
    if models and not refresh and not wait and not adapter.local:
        _renew(provider, lambda: provider_models(provider, refresh=True))
        return models, ""
    try:
        fresh = adapter.models()
    except adapters.Refusal as exc:
        if exc.status.state != adapters.FAILED:
            adapters.remember(provider, exc.status)
        old = f", showing the list of {int((time.time() - when) // 3600)} hours ago" if models else ""
        return models, f"{adapter.entry.name}: {exc}{old}"
    if not fresh and models and not adapter.local:
        return models, f"{adapter.entry.name}: no models in the answer, showing the old list"
    path = _list_file(provider)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        auth._write_json_secure(path, {"fetched_at": time.time(), "address": adapter.address(), "models": [asdict(m) for m in fresh]})
    except OSError:
        pass                                                # a full disk: the list is used all the same, and fetched again next time
    if not adapter.open_list:                               # the list needed the key, so the key works
        adapters.remember(provider, adapters.Status(adapters.CONNECTED, "", time.time()))
    return fresh, ""


def forget_list(provider: str) -> None:
    if provider != "openrouter":                            # that one is public, and the prices come from it
        try:
            _list_file(provider).unlink(missing_ok=True)
        except OSError:
            pass                                            # another program reads it just now; it is fetched again in a day


def find(provider: str, model: str, *, fetch: bool = True) -> Model | None:
    """This model in its provider's list. The list is fetched if we have none (unless `fetch` is off)."""
    models, _ = cached_models(provider)
    if not models and fetch and provider in adapters.ADAPTERS:
        models, _ = provider_models(provider)
    return next((m for m in models if m.id == model), None)


_asked: set[str] = set()                                    # providers whose list was fetched for a size, once while swax runs


def fetch_window(spec: str) -> int | None:
    """`window`, and if nobody said it yet, the provider's list is fetched for it. May take some seconds."""
    from swarm import costs
    from swarm.providers import resolve
    if (found := window(spec)) or " via @" in spec:
        return found
    try:
        provider = resolve(spec)[0]
    except ValueError:
        return None
    for name in (provider, "openrouter") if provider in costs._MAKER else (provider,):
        if name in adapters.ADAPTERS and name not in _asked:
            _asked.add(name)
            provider_models(name)
            if found := window(spec):
                return found
    return None


def window(spec: str) -> int | None:
    """How many tokens this model takes at once, question and answer together, if a kept list says so: its provider's, or OpenRouter's
    for a provider that does not tell (OpenAI). What a server said itself counts more: a refusal, or Ollama for a loaded model."""
    from swarm import costs
    from swarm.context import size as _size
    from swarm.providers import resolve
    try:
        provider, model = resolve(spec.partition(" via @")[0])
    except ValueError:
        return None
    base = next((model.removesuffix(v) for v in VARIANTS if model.endswith(v)), model) if provider == "openrouter" else model
    if (adapter := adapters.ADAPTERS.get(provider)) and (told := _size.learned(spec) or adapter.loaded_window(model)):
        return told
    if size := getattr(find(provider, base, fetch=False), "context", None):
        return size
    others = costs._openrouter_ids(provider, base) if provider in costs._MAKER else []
    return next((m.context for id in others if (m := find("openrouter", id, fetch=False)) and m.context), None)


# ------------------------------------------------- names, and what was typed ---

MAKERS = {"openai": "openai", "anthropic": "anthropic", "google": "google", "mistral": "mistralai", "deepseek": "deepseek", "zai": "z-ai"}
VARIANTS = (":nitro", ":floor", ":online", ":exacto", ":extended", ":thinking")     # OpenRouter: the same model, routed differently


def full_name(spec: str, *, fetch: bool = False) -> tuple[str, str]:
    """(the official name, the provider's name) of a model. Says so if nobody publishes a name; never guesses one."""
    from swarm.providers import resolve
    provider, model = resolve(spec)
    if provider == "test":
        return "Test model", "swax (offline)"
    entry_ = auth.PROVIDER_BY_ID.get(provider)
    maker = entry_.name if entry_ else provider
    base = next((model.removesuffix(v) for v in VARIANTS if model.endswith(v)), model) if provider == "openrouter" else model
    if (found := find(provider, base, fetch=fetch)) and found.name:
        return found.name, maker
    if entry_ and adapters.ADAPTERS[provider].local:
        return model, maker
    for other, id in (("openrouter", f"{MAKERS.get(provider, '')}/{model}"), ("openrouter", model), ("opencode", model), ("opencode-go", model)):
        if provider != "compat" and (found := find(other, id, fetch=False)) and found.name:
            return found.name, maker
    for m in entry_.models if entry_ else ():
        if same_model(m.spec, spec) and provider != "compat" and "(" not in m.label:
            return m.label, maker
    return f"Name not published (id: {model})", maker


def describe(model_name: str) -> tuple[str, str]:
    """(name, provider) of the model a session uses, also if it is borrowed from a friend."""
    own, borrowed, friend = model_name.partition(" via @")
    name, provider = full_name(own)
    return name, f"{provider}, borrowed from @{friend}" if borrowed else provider


class Unknown(ValueError):
    """What was typed names no model. The message says what to do."""


def parse_choice(text: str) -> str:
    """A spec from what a person typed: an alias, `provider:model`, `provider/model`, `local/model`, an OpenRouter id or
    `default`. Raises Unknown."""
    import re
    from swarm.providers import ALIASES
    s = text.strip().strip("\"'`<>, ")                       # as it was copied from a page or a file
    low = s.lower()
    if low == "default":
        if spec := auth.load_default_model():
            return spec
        raise Unknown("No default model is saved yet. /list shows the models.")
    if not s or any(c.isspace() for c in s):
        raise Unknown("A model id has no spaces. /list lets you search by name.")
    if low in ALIASES or low == "test":
        return low
    if (match := re.match(r"^([A-Za-z][A-Za-z0-9-]*):(.+)$", s)) and "/" not in match.group(1):
        from importlib.util import find_spec
        prov = match.group(1).lower()
        if prov not in {*auth.PROVIDER_BY_ID, "test", "google-gla"} and find_spec(f"pydantic_ai.providers.{prov.replace('-', '_')}") is None:
            near = _near(s, _local_specs())
            raise Unknown(f"There is no provider {prov!r}.{near or ' /provider list shows them.'}")
        return f"{prov}:{match.group(2)}"
    head, slash, rest = s.partition("/")
    if not slash or not head or not rest or rest.startswith("/") or rest.endswith("/") or "//" in rest:
        known = {m.id: f"{p}:{m.id}" for p in auth.PROVIDER_BY_ID if p == "openrouter" or adapters.ready(p) for m in cached_models(p)[0]}
        raise Unknown(f"Unknown model `{s if len(s) <= 80 else s[:80] + '…'}`. Write provider/model, for example openrouter/{ALIASES['ultra'].partition(':')[2]}."
                      f"{_near(s, list(known.values()))} /list shows all of them.")
    head_low = head.lower()
    if head_low == "local":
        return _local(rest)
    if s.endswith(":free") and head_low != "openrouter":
        return f"openrouter:{s}"
    ids = {m.id for m in cached_models("openrouter")[0]} or {e.info.id for e in openrouter_models()[0] if e.info}
    if s in ids:
        return f"openrouter:{s}"
    if head_low in auth.PROVIDER_BY_ID and rest and (ids or head_low not in MAKERS or adapters.ready(head_low)):
        return f"{head_low}:{rest}"
    return s                                                # vendor/model: an OpenRouter id


def _near(word: str, specs: list[str]) -> str:
    from difflib import get_close_matches
    if len(word) > 200:                             # not a name, and comparing it with 500 names takes minutes
        return ""
    by_id = {s.partition(":")[2].rpartition("/")[2]: s for s in specs}
    found = get_close_matches(word.rpartition("/")[2].lower(), list(by_id), 3, 0.6)
    return f" Did you mean {' or '.join(by_id[f] for f in found)}?" if found else ""


def _local_specs() -> list[str]:
    adapters.look_around(refresh=True)
    here = [p for p, a in adapters.ADAPTERS.items() if a.local and adapters.ready(p)]
    return [f"{p}:{m.id}" for p in here for m in provider_models(p, refresh=True)[0]]


def _local(name: str) -> str:
    specs = _local_specs()
    if not specs:
        from swarm import local_ai
        raise Unknown(f"No local model was found. {local_ai.hint() or 'Ollama has none that can chat'}. Programs like LM Studio are found by themselves while their server runs.")
    ids = [(s, s.partition(":")[2]) for s in specs]
    for fits in (lambda i: i == name, lambda i: i.removesuffix(":latest") == name, lambda i: i.rpartition("/")[2].startswith(name)):
        found = [s for s, i in ids if name and fits(i)]
        if len(found) == 1:
            return found[0]
        if found:
            raise Unknown(f"Several local models fit: {', '.join(found[:6])}. Type one of them.")
    raise Unknown(f"There is no local model {name!r}. Here: {', '.join(specs[:6])}.")


def not_listed(spec: str) -> tuple[bool, str]:
    """(is it certain that this model does not exist, what to say) for a model its provider's list doesn't have; (False, "") if it's there."""
    from swarm.providers import resolve
    provider, model = resolve(spec)
    models, _ = cached_models(provider) if provider in adapters.ADAPTERS else ([], 0)
    if not models or provider == "compat" or provider == "ollama":
        return False, ""
    base = next((model.removesuffix(v) for v in VARIANTS if model.endswith(v)), model)
    if any(m.id in (model, base) for m in models):
        return False, ""
    name = auth.PROVIDER_BY_ID[provider].name
    return adapters.ADAPTERS[provider].open_list, f"{name} does not list a model {model!r}.{_near(model, [f'{provider}:{m.id}' for m in models])}"


def curated() -> list[Entry]:
    from swarm.providers import resolve
    out = []
    for p, m in auth.all_catalog_models("all"):
        info = find(p.id, resolve(m.spec)[1], fetch=False)              # its real name, price and limits, if we have them
        note = " · ".join(filter(None, [m.note, entry(info).note if info else ""]))
        out.append(Entry(m.spec, info.name or m.label, p.id, info.tier if info.tier != adapters.UNKNOWN else m.tier, note, "curated", info) if info
                   else Entry(m.spec, m.label, p.id, m.tier, m.note))
    return out


def same_model(a: str, b: str) -> bool:
    """True when two specs name the same model ('ultra' and 'openrouter:nvidia/...:free')."""
    from swarm.providers import resolve
    try:
        return resolve(a) == resolve(b)
    except ValueError:
        return a == b


def still_offered(entries: list[Entry], live: list[Entry]) -> list[Entry]:
    """Leave out hand-picked models that their provider's own list no longer has. No list of a provider: keep its models."""
    from swarm.providers import resolve
    offered, listed = {resolve(e.spec) for e in live}, {e.provider for e in live}
    return [e for e in entries if e.provider not in listed or resolve(e.spec) in offered]


def cached_openrouter() -> list[Entry]:
    """The last list we fetched, whatever its age, without using the network."""
    try:
        return parse_openrouter(json.loads(_cache_file().read_text(encoding="utf-8")).get("data") or {})
    except Exception:
        return []


_prices: tuple[tuple, dict[str, tuple[float, float, float]]] = ((), {})      # (which file it was read from, the prices)
_writes: dict[str, tuple[float, float]] = {}


def openrouter_prices() -> dict[str, tuple[float, float, float]]:
    """{model id: USD per 1M tokens (input, output, cached input)} of the last list we fetched. A price that varies is left out."""
    global _prices, _writes
    try:
        at = _cache_file().stat()
        when = (str(_cache_file()), at.st_mtime_ns, at.st_size)       # the time alone is too coarse on Windows
    except OSError:
        return {}
    if _prices[0] == when:
        return _prices[1]
    found, writes = {}, {}
    try:
        for m in json.loads(_cache_file().read_text(encoding="utf-8")).get("data", {}).get("data") or []:
            try:
                p = m["pricing"]
                rates = [float(p["prompt"]), float(p["completion"])]
                rates.append(float(p.get("input_cache_read") or rates[0]))
            except (KeyError, TypeError, ValueError):
                continue
            if min(rates) >= 0:
                found[str(m.get("id"))] = tuple(round(r * 1e6, 6) for r in rates)
                try:
                    write = float(p.get("input_cache_write") or rates[0])
                    writes[str(m.get("id"))] = (round(write * 1e6, 6), round(float(p.get("input_cache_write_1h") or write) * 1e6, 6))
                except (TypeError, ValueError):
                    pass
    except (OSError, ValueError, AttributeError):
        return {}
    _prices, _writes = (when, found), writes
    return found


def cache_write_prices() -> dict[str, tuple[float, float]]:
    """{model id: USD per 1M tokens put into the prompt cache, for the shortest time and for an hour}, from the same list."""
    return _writes if openrouter_prices() else {}


def all_models(*, live: bool = True, refresh: bool = False, wait: bool = True) -> tuple[list[Entry], str]:
    """Curated first, then live/local models not already listed. Returns (entries, status line)."""
    status = ""
    entries: list[Entry] = []
    extra: list[Entry] = []
    from swarm.providers import resolve
    if live:
        adapters.look_around(refresh=refresh)
        mine = [p for p in adapters.ADAPTERS if p not in ("openrouter", "ollama", "compat") and adapters.ready(p)]
        with ThreadPoolExecutor(8) as pool:
            first = pool.submit(openrouter_models, refresh=refresh, **({} if wait else {"wait": False}))
            local = pool.submit(ollama_models, refresh=refresh) if ollama_models is _ORIG_OLLAMA_MODELS else pool.submit(ollama_models)
            others = list(pool.map(lambda p: provider_models(p, refresh=refresh, **({} if wait else {"wait": False})), mine))
            extra, status = first.result()
            here = local.result()
            extra = extra + here
        if not here and not adapters.disabled("ollama"):
            from swarm import local_ai
            if (now := local_ai.state()) in ("stopped", "unreachable"):        # not for everybody who has no Ollama
                status = " · ".join(filter(None, [status, local_ai.hint(now)]))
        for found, problem in others:
            extra += [entry(m, "local" if m.tier == adapters.LOCAL else "live") for m in found]
            status = " · ".join(filter(None, [status, problem]))
        entries = [e for e in still_offered(curated(), extra) if e.tier != "local"]       # only those that are really here
    if not live:
        entries = curated()
    seen = set()
    for e in entries:
        try:
            seen.add(resolve(e.spec))
        except ValueError:
            pass
    for e in extra:
        key = resolve(e.spec)
        if key not in seen:
            seen.add(key)
            entries.append(e)
    return entries, status


# ------------------------------------------------------------------ recent ---

def recent_models() -> list[str]:
    saved = auth.load_config().get("recent_models")
    return [s for s in saved if isinstance(s, str) and s.strip()][:MAX_RECENT] if isinstance(saved, list) else []


def add_recent(spec: str) -> None:
    with auth.changing_config() as cfg:
        recent = [s for s in recent_models() if not same_model(s, spec)]
        cfg["recent_models"] = [spec, *recent][:MAX_RECENT]


_ORIG_OLLAMA_MODELS = ollama_models
