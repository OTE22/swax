"""Every model swax can offer in the /models picker.

    curated   the hand-picked list in swarm.auth.PROVIDERS (always there, offline)
    live      OpenRouter's public model list (no key needed), cached 24 h in ~/.swax/cache/
    local     models installed in a running Ollama (localhost only, 1 s timeout)
    recent    the last models you chose, first in the picker (~/.swax/config.json)

The live lists are fetched only when the picker opens, and a failure (offline, Ollama
not running) just leaves them out. No key or personal data is sent.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from dataclasses import dataclass

from swarm import auth
from swarm import paths as _paths

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
CACHE_SECONDS = 24 * 3600
MAX_RECENT = 6


@dataclass(frozen=True)
class Entry:
    spec: str
    label: str
    provider: str        # provider id from swarm.auth
    tier: str            # free | paid
    note: str = ""
    source: str = "curated"


def _cache_file():
    return _paths.swax_home() / "cache" / "openrouter_models.json"


def _get_json(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": "swax", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_openrouter(data: dict) -> list[Entry]:
    out = []
    for m in data.get("data") or []:
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        pricing = m.get("pricing") or {}
        free = mid.endswith(":free") or all(str(pricing.get(k, "1")).strip() in ("0", "0.0") for k in ("prompt", "completion"))
        ctx = m.get("context_length")
        note = f"{int(ctx) // 1000}k ctx" if isinstance(ctx, (int, float)) and ctx else ""
        out.append(Entry(f"openrouter:{mid}", str(m.get("name") or mid), "openrouter",
                         "free" if free else "paid", note, "live"))
    return out


def openrouter_models(*, refresh: bool = False, timeout: float = 4.0) -> tuple[list[Entry], str]:
    """(models, status line). Uses the cache when it is fresh; falls back to a stale cache offline."""
    path = _cache_file()
    cached = None
    try:
        if path.is_file():
            cached = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        cached = None
    age = time.time() - float((cached or {}).get("fetched_at", 0))
    if cached and age < CACHE_SECONDS and not refresh:
        models = parse_openrouter(cached.get("data") or {})
        return models, f"OpenRouter: {len(models)} models (cached {int(age // 3600)}h ago)"
    try:
        data = _get_json(OPENROUTER_MODELS_URL, timeout)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched_at": time.time(), "data": data}), encoding="utf-8")
        models = parse_openrouter(data)
        return models, f"OpenRouter: {len(models)} models (live)"
    except Exception as exc:
        if cached:
            models = parse_openrouter(cached.get("data") or {})
            return models, f"OpenRouter: {len(models)} models (offline, using an old list)"
        return [], f"OpenRouter live list unavailable ({type(exc).__name__}); showing the built-in list"


def ollama_models(timeout: float = 1.0) -> list[Entry]:
    """Models installed in a local Ollama, or [] when it isn't running."""
    base = os.environ.get("OLLAMA_BASE_URL") or (auth.load_auth().get("ollama") or {}).get("base_url") \
        or "http://localhost:11434/v1"
    base = base.rstrip("/")
    base = base[:-3] if base.endswith("/v1") else base
    try:
        data = _get_json(f"{base}/api/tags", timeout)
    except Exception:
        return []
    out = []
    for m in data.get("models") or []:
        name = str(m.get("name") or m.get("model") or "").strip()
        if name:
            out.append(Entry(f"ollama:{name}", f"{name} (installed)", "ollama", "free", "local", "local"))
    return out


def curated() -> list[Entry]:
    return [Entry(m.spec, m.label, p.id, m.tier, m.note) for p, m in auth.all_catalog_models("all")]


def same_model(a: str, b: str) -> bool:
    """True when two specs name the same model ('ultra' and 'openrouter:nvidia/...:free')."""
    from swarm.providers import resolve
    try:
        return resolve(a) == resolve(b)
    except ValueError:
        return a == b


def still_offered(entries: list[Entry], live: list[Entry]) -> list[Entry]:
    """Leave out hand-picked OpenRouter models that its own list no longer has. No list: keep them all."""
    from swarm.providers import resolve
    offered = {resolve(e.spec) for e in live}
    return [e for e in entries if not offered or e.provider != "openrouter" or resolve(e.spec) in offered]


def cached_openrouter() -> list[Entry]:
    """The last list we fetched, whatever its age, without using the network."""
    try:
        return parse_openrouter(json.loads(_cache_file().read_text(encoding="utf-8")).get("data") or {})
    except Exception:
        return []


def all_models(*, live: bool = True, refresh: bool = False) -> tuple[list[Entry], str]:
    """Curated first, then live/local models not already listed. Returns (entries, status line)."""
    entries = curated()
    status = ""
    extra: list[Entry] = []
    from swarm.providers import resolve
    if live:
        extra, status = openrouter_models(refresh=refresh)
        entries = still_offered(entries, extra)
        extra += ollama_models()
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
    return [str(s) for s in auth.load_config().get("recent_models") or [] if str(s).strip()][:MAX_RECENT]


def add_recent(spec: str) -> None:
    cfg = auth.load_config()
    recent = [s for s in cfg.get("recent_models") or [] if not same_model(s, spec)]
    cfg["recent_models"] = [spec, *recent][:MAX_RECENT]
    auth._write_json_secure(auth.config_path(), cfg)
