"""Hard Spending Guardrails (`/budget`) & Smart Cost Cascade Router (`/route`).

Two complementary protections against runaway AI bills:
  1. Hard spending caps (per-turn USD, per-session USD, daily USD across all sessions,
     plus per-turn / per-session token caps). Before every model request, Harness checks
     live usage and pauses cleanly (preserving all completed work) if a cap is hit.
  2. Strategy & User-Registered Model Pool (`off` [Single model] | `auto` [Smart] | `eco`):
     Users explicitly register the models they own/subscribe to (local Ollama/LM Studio/vLLM,
     flat-rate subscriptions, free APIs, cheap paid, flagship paid). In `auto`/`eco` mode,
     swax routes across the user's pool using a 0ms capability- and prompt-cache-aware ladder,
     and escalates up the ladder on consecutive failures, step limits, or rate limits.

Security invariants:
  - Stored ONLY in `~/.swax/budget.json` and `~/.swax/spend_daily.json` (never in project
    folders, and protected from agent self-modification in `swarm/security/commands.py`).
  - Atomic 0o600 writes with symlink refusal.
  - Strict validation on every pool entry (no control chars, no booleans-as-ints, hard size cap).
  - Never routes to an uncredentialed model or probes arbitrary non-local hosts.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import shutil
import socket
import threading
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal

from swarm import auth, costs
from swarm import paths as _paths

RouteMode = Literal["off", "auto", "eco"]
PoolCost = Literal["local", "subscribed", "free", "paid"]
PoolTier = Literal["fast", "balanced", "strong"]

VALID_ROUTE_MODES: tuple[RouteMode, ...] = ("off", "auto", "eco")
VALID_POOL_COSTS: tuple[PoolCost, ...] = ("local", "subscribed", "free", "paid")
VALID_POOL_TIERS: tuple[PoolTier, ...] = ("fast", "balanced", "strong")

ROUTE_MODE_ALIASES: dict[str, RouteMode] = {
    "off": "off",
    "single": "off",
    "one": "off",
    "pinned": "off",
    "auto": "auto",
    "smart": "auto",
    "balanced": "auto",
    "cost": "auto",
    "efficient": "auto",
    "cost-efficient": "auto",
    "eco": "eco",
    "max": "eco",
    "savings": "eco",
    "max-savings": "eco",
}

_COST_PRIORITY: dict[PoolCost, int] = {"local": 0, "subscribed": 1, "free": 2, "paid": 3}
_TIER_RANK: dict[PoolTier, int] = {"fast": 0, "balanced": 1, "strong": 2}

_MAX_DAILY_DAYS = 30
_MAX_USD = 100_000.0
_MAX_TOKENS = 1_000_000_000
MAX_POOL_SIZE = 20
_MAX_CONTEXT_TOKENS = 10_000_000
_DEFAULT_CACHE_STICKY_TOKENS = 25_000
_LOCAL_HEALTH_TTL = 15.0

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]")
_SPEC_BAD_RE = re.compile(r"[\x00-\x1f\x7f\s\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff`\"'<>|;&$]")

_COMPLEX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("deep reasoning", re.compile(r"(?i)\b(?:ultrathink|think\s+deeply|deep\s+dive|first\s+principles)\b")),
    ("architecture/design", re.compile(r"(?i)\b(?:architect(?:ure)?|redesign|system\s+design|from\s+scratch|full[- ]?stack|production[- ]?ready)\b")),
    ("multi-file refactor", re.compile(r"(?i)\b(?:refactor(?:s|ed|ing)?|migrat(?:e|es|ed|ing|ion|ions)|rewrit(?:e|ing)\s+(?:the\s+)?(?:whole|entire)|across\s+(?:the\s+)?(?:all|multiple|entire)|whole\s+codebase)\b")),
    ("debugging/concurrency", re.compile(r"(?i)\b(?:race\s+condition|deadlock|concurren(?:cy|t)|memory\s+leak|root\s+cause|heisenbug|flaky|profiler?|benchmark)\b")),
    ("security audit", re.compile(r"(?i)\b(?:security\s+(?:audit|review|hardening)|vulnerabilit(?:y|ies)|penetration|threat\s+model|ssrf|xss|sqli|injection)\b")),
    ("stack trace", re.compile(r"(?:Traceback \(most recent call last\)|^\s*File \".+\", line \d+|\b(?:AssertionError|RuntimeError|Segmentation fault|PANIC)\b"
                               r"|^\s+at\s\S.*[:(]\S*\d|^goroutine \d+ \[|^panic: |\bpanicked at\b|^Exception in thread )", re.M)),
)
_MEDIUM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("implementation/feature", re.compile(r"(?i)\b(?:implement|build\s+a|add\s+support|write\s+tests?\s+for|integration\s+test|endpoint|schema)\b")),
    ("multi-step", re.compile(r"(?i)\b(?:step\s+by\s+step|and\s+then|review\s+(?:this|the)\s+(?:pr|diff|code|changes))\b")),
)
_AT_FILE_RE = re.compile(r"(?:^|\s)@[\w./\\-]+")

_FAST_NAME_RE = re.compile(r"(?i)(?:mini|nano|haiku|flash|lite|small|tiny|instant|scout|7b|8b|9b|14b|12b|coder-7b|coder:7b|coder:14b)")
_STRONG_NAME_RE = re.compile(r"(?i)(?:opus|sonnet|gpt-5|gpt-4\.1(?!-mini|-nano)|gpt-4o(?!-mini)|\bo1\b|\bo3\b|\bo4\b|gemini-2\.5-pro|gemini-3(?:\.\d)?-pro|deepseek-r1|reasoner|ultra|405b|671b)")
_VISION_NAME_RE = re.compile(r"(?i)(?:gpt-4o|gpt-4\.1|gpt-5|claude-3|claude-4|claude-sonnet|claude-opus|claude-haiku|gemini-|vl\b|vision|llava|pixtral|qwen2\.5-vl|qwen3-vl|gemma-3)")
_NO_VISION_NAME_RE = re.compile(r"(?i)(?:deepseek-chat|deepseek-coder|deepseek-r1|qwen2\.5-coder|codellama|starcoder|codestral|mistral-small)")
_NON_CHAT_MODEL_RE = re.compile(r"(?i)(?:embed|embedding|whisper|flux|sdxl|stable[-_]?diffusion|rerank|bge-|e5-|kokoro|piper|tts|bark\b|musicgen)")

_LOCAL_HEALTH_LOCK = threading.Lock()
_LOCAL_HEALTH_CACHE: dict[str, tuple[float, bool]] = {}
_OLLAMA_TAGS_CACHE: tuple[float, set[str] | None] = (0.0, None)


def _isolated_in_unit_test() -> bool:
    """Never read or mutate the user's real ~/.swax/budget.json during pytest without SWAX_HOME."""
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"))


def _parse_bool(val: Any, *, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    return default


def normalize_route_mode(raw: str) -> RouteMode:
    key = (raw or "").strip().lower()
    if key in ROUTE_MODE_ALIASES:
        return ROUTE_MODE_ALIASES[key]
    raise ValueError(f"Unknown strategy {raw!r}. Choose: single (off), smart (auto), or eco.")


def sanitize_pool_label(text: str, *, max_len: int = 80) -> str:
    cleaned = _CTRL_RE.sub(" ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len].strip()


def validate_pool_spec(raw: str) -> str:
    s = (raw or "").strip()
    if not s or len(s) > 160 or _SPEC_BAD_RE.search(s):
        raise ValueError(f"Invalid model spec {raw!r}: whitespace, control characters, and shell characters are not allowed.")
    return s


def budget_path() -> Path:
    return _paths.swax_home() / "budget.json"


def daily_spend_path() -> Path:
    return _paths.swax_home() / "spend_daily.json"


def _utc_today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Cross-process advisory file lock so concurrent VS Code windows/terminals never clobber JSON state."""
    if _isolated_in_unit_test():
        yield
        return
    lock_path = path.with_name(f".{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.is_symlink():
        raise OSError(f"Refusing to lock through symlink: {lock_path}")
    fh = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 5.0
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.015)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def _replace_with_retry(src: Path, dst: Path) -> None:
    """Atomic replace with brief retry on Windows PermissionError under cross-process contention."""
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= 7:
                raise
            time.sleep(0.02 * (attempt + 1))


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Symlink-safe atomic 0o600 JSON write."""
    if _isolated_in_unit_test():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"Refusing to write through symlink: {path}")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    if tmp.is_symlink():
        raise OSError(f"Refusing to write through symlink: {tmp}")
    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(data)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    try:
        _replace_with_retry(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _valid_usd(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"Invalid USD amount: {val!r}")
    try:
        num = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid USD amount: {val!r}") from None
    if not math.isfinite(num) or num < 0 or num > _MAX_USD:
        raise ValueError(f"USD cap must be between $0 and ${_MAX_USD:,.0f}.")
    if 0 < num < 0.000001:                      # it would be rounded to 0, and 0 means "no cap"
        raise ValueError("USD cap must be at least $0.000001.")
    return None if num == 0 else round(num, 6)


def _valid_tokens(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"Invalid token limit: {val!r}")
    try:
        num = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid token limit: {val!r}") from None
    if num < 0 or num > _MAX_TOKENS:
        raise ValueError(f"Token cap must be between 0 and {_MAX_TOKENS:,}.")
    return None if num == 0 else num


def _valid_context(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError(f"Invalid context window: {val!r}")
    try:
        num = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid context window: {val!r}") from None
    if num < 1024 or num > _MAX_CONTEXT_TOKENS:
        raise ValueError(f"Context window must be between 1,024 and {_MAX_CONTEXT_TOKENS:,} tokens.")
    return num


def usd(amount: float) -> str:
    """An amount as it is: $1.00, and $0.005 is not rounded to $0.01."""
    text = f"{float(amount):,.6f}".rstrip("0")
    whole, _, cents = text.partition(".")
    return f"${whole}.{cents.ljust(2, '0')}"


def parse_usd_arg(raw: str) -> float | None:
    """Parse `$1.50`, `0.25`, `off`, `none`, `unlimited`, or `0` -> float | None."""
    s = (raw or "").strip().lower()
    if not s:
        raise ValueError(f"Invalid USD amount: {raw!r}")
    if s in ("off", "none", "unlimited", "clear", "0", "$0", "0.0", "$0.0", "$0.00"):
        return None
    if s.startswith("$"):
        s = s[1:].strip()
    elif s.endswith(("$", "usd")):
        s = s.removesuffix("$").removesuffix("usd").strip()
    if not s:
        raise ValueError(f"Invalid USD amount: {raw!r}")
    if re.fullmatch(r"\d+,\d{1,2}", s):
        raise ValueError(f"Invalid USD amount: {raw!r}. Write it with a point: {s.replace(',', '.')}")
    return _valid_usd(s)


def parse_tokens_arg(raw: str) -> int | None:
    """Parse `50k`, `1.5m`, `100000`, `off`, `none`, `0` -> int | None."""
    s = (raw or "").strip().lower().replace(",", "").replace("_", "")
    if not s:
        raise ValueError(f"Invalid token count: {raw!r} (examples: 50k, 250k, 1m, off)")
    if s in ("off", "none", "unlimited", "clear", "0"):
        return None
    mult = 1
    if s.endswith("k"):
        mult, s = 1_000, s[:-1]
    elif s.endswith("m"):
        mult, s = 1_000_000, s[:-1]
    try:
        val = float(s) * mult
    except ValueError:
        raise ValueError(f"Invalid token count: {raw!r} (examples: 50k, 250k, 1m, off)") from None
    if not math.isfinite(val) or val < 0 or val > _MAX_TOKENS:
        raise ValueError(f"Token cap must be between 0 and {_MAX_TOKENS:,}.")
    if val == 0:
        return None
    if int(val) <= 0:
        raise ValueError(f"Token cap must be at least 1 token (got {raw!r}).")
    return int(val)


# ---------------------------------------------------- user-registered model pool ---

def infer_pool_cost(spec: str) -> PoolCost:
    """Auto-infer billing bucket (`local` | `subscribed` | `free` | `paid`) from adapters/catalog."""
    from swarm import adapters, catalog
    from swarm.providers import resolve

    try:
        provider, model = resolve(spec)
    except ValueError:
        provider, _, model = (spec or "").partition(":")
        provider = provider.strip().lower()
    adapter = adapters.ADAPTERS.get(provider)
    if adapter is not None and adapter.local:
        return "local"
    if model.endswith(":free") or model == "openrouter/free":
        return "free"
    found = catalog.find(provider, model, fetch=False)
    if found is not None:
        if found.tier == adapters.LOCAL:
            return "local"
        if found.tier == adapters.PLAN:
            return "subscribed"
        if found.tier == adapters.FREE:
            return "free"
    if adapter is not None and adapter.tier == adapters.PLAN:
        return "subscribed"
    rates = costs.pricing_for(spec)
    if rates == costs.FREE:
        return "free"
    return "paid"


def infer_pool_tier(spec: str, *, cost: PoolCost | None = None) -> PoolTier:
    """Auto-infer capability tier (`fast` | `balanced` | `strong`) from model name and cost."""
    low = (spec or "").strip().lower()
    if _FAST_NAME_RE.search(low):
        return "fast"
    if _STRONG_NAME_RE.search(low):
        return "strong"
    c = cost or infer_pool_cost(spec)
    if c == "local":
        return "fast"
    rates = costs.pricing_for(spec)
    if rates is not None and rates != costs.FREE:
        if rates[0] <= 0.60 and rates[1] <= 2.50:
            return "fast"
        if rates[0] >= 2.00 or rates[1] >= 8.00:
            return "strong"
    return "balanced"


def infer_model_vision(spec: str) -> bool:
    """Best-effort capability check for vision support (used when entry.vision is None)."""
    from swarm import catalog
    from swarm.providers import resolve

    try:
        provider, model = resolve(spec)
        found = catalog.find(provider, model, fetch=False)
        if found is not None and found.vision is not None:
            return bool(found.vision)
    except Exception:
        pass
    low = (spec or "").strip().lower()
    if _NO_VISION_NAME_RE.search(low):
        return False
    return bool(_VISION_NAME_RE.search(low))


def infer_model_context(spec: str) -> int | None:
    """Known context window for `spec`, or None if unknown."""
    from swarm import catalog

    try:
        w = catalog.window(spec)
        return int(w) if w and w > 0 else None
    except Exception:
        return None


def _probe_local_adapter(provider: str, *, timeout: float = 0.4) -> bool:
    """Fast, SSRF-safe TCP reachability check for a configured local adapter (Ollama / LM Studio / vLLM)."""
    from swarm import adapters

    adapter = adapters.ADAPTERS.get(provider)
    if adapter is None or not adapter.local:
        return False
    now = time.monotonic()
    with _LOCAL_HEALTH_LOCK:
        hit = _LOCAL_HEALTH_CACHE.get(provider)
        if hit is not None and (now - hit[0]) < _LOCAL_HEALTH_TTL:
            return hit[1]
    url = ""
    try:
        url = adapter.base_url() if callable(getattr(adapter, "base_url", None)) else str(getattr(adapter, "default_url", "") or "")
    except Exception:
        url = ""
    ok = False
    if url:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        # Security invariant: local adapter probe only connects to loopback/local addresses
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            try:
                with socket.create_connection((("127.0.0.1" if host == "0.0.0.0" else host), port), timeout=timeout):
                    ok = True
            except OSError:
                ok = False
        else:
            # User explicitly configured a LAN local host; fall back to adapter.ready() without blind probe
            try:
                ok = bool(adapters.ready(provider))
            except Exception:
                ok = False
    else:
        try:
            ok = bool(adapters.ready(provider))
        except Exception:
            ok = False
    with _LOCAL_HEALTH_LOCK:
        _LOCAL_HEALTH_CACHE[provider] = (now, ok)
    return ok


def _ollama_installed_tags(*, timeout: float = 0.4) -> set[str] | None:
    """Cached set of installed Ollama model names (lowercased), or None if Ollama is unreachable."""
    global _OLLAMA_TAGS_CACHE
    now = time.monotonic()
    with _LOCAL_HEALTH_LOCK:
        ts, tags = _OLLAMA_TAGS_CACHE
        if ts > 0 and (now - ts) < _LOCAL_HEALTH_TTL:
            return set(tags) if tags is not None else None
    from swarm import catalog
    installed: set[str] | None = None
    try:
        entries = catalog.ollama_models(timeout=timeout)
        if entries:
            installed = set()
            for e in entries:
                raw = str(e.spec or "").strip().lower()
                if raw.startswith("ollama:"):
                    raw = raw[7:]
                if raw:
                    installed.add(raw)
                    if ":" not in raw:
                        installed.add(f"{raw}:latest")
                    elif raw.endswith(":latest"):
                        installed.add(raw[:-7])
        elif _probe_local_adapter("ollama", timeout=timeout):
            installed = set()  # daemon running, 0 models installed
    except Exception:
        installed = None
    with _LOCAL_HEALTH_LOCK:
        _OLLAMA_TAGS_CACHE = (now, installed)
    return set(installed) if installed is not None else None


def clear_local_health_cache() -> None:
    global _OLLAMA_TAGS_CACHE
    with _LOCAL_HEALTH_LOCK:
        _LOCAL_HEALTH_CACHE.clear()
        _OLLAMA_TAGS_CACHE = (0.0, None)


def is_model_available(spec: str) -> bool:
    """True when `spec` has valid credentials AND (if local) its local server & model tag are available."""
    from swarm import adapters
    from swarm.providers import resolve

    if not spec or not isinstance(spec, str):
        return False
    try:
        provider, model = resolve(spec)
    except ValueError:
        return False
    adapter = adapters.ADAPTERS.get(provider)
    if adapter is not None and adapter.local:
        if provider == "ollama":
            tags = _ollama_installed_tags()
            if tags is None:
                return False
            low = model.strip().lower()
            return low in tags or (f"{low}:latest" in tags) or (low.endswith(":latest") and low[:-7] in tags)
        return _probe_local_adapter(provider)
    return bool(auth.has_credentials_for(spec))


@dataclass(frozen=True)
class PoolEntry:
    """One user-registered model inside the Cost-Efficiency Model Pool."""

    spec: str
    cost: PoolCost = "paid"
    tier: PoolTier = "balanced"
    label: str = ""
    enabled: bool = True
    vision: bool | None = None
    tools: bool = True
    max_context: int | None = None

    def effective_vision(self) -> bool:
        return infer_model_vision(self.spec) if self.vision is None else bool(self.vision)

    def effective_context(self) -> int | None:
        return self.max_context if self.max_context is not None else infer_model_context(self.spec)

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "cost": self.cost,
            "tier": self.tier,
            "label": self.label or self.spec,
            "enabled": self.enabled,
            "vision": self.vision,
            "tools": self.tools,
            "max_context": self.max_context,
        }

    @classmethod
    def from_dict(cls, data: Any, *, strict: bool = True) -> PoolEntry:
        if not isinstance(data, dict):
            raise ValueError("Pool entry must be an object.")
        spec = validate_pool_spec(str(data.get("spec") or ""))
        raw_cost = str(data.get("cost") or "").strip().lower()
        if not raw_cost:
            cost: PoolCost = infer_pool_cost(spec)
        elif raw_cost in ("plan", "sub", "subscription", "flat"):
            cost = "subscribed"
        elif raw_cost in VALID_POOL_COSTS:
            cost = raw_cost  # type: ignore[assignment]
        elif strict:
            raise ValueError(f"Invalid pool cost bucket {raw_cost!r}. Choose: local, subscribed, free, or paid.")
        else:
            cost = infer_pool_cost(spec)

        raw_tier = str(data.get("tier") or "").strip().lower()
        if not raw_tier:
            tier: PoolTier = infer_pool_tier(spec, cost=cost)
        elif raw_tier in ("cheap", "small"):
            tier = "fast"
        elif raw_tier in ("medium", "standard", "workhorse"):
            tier = "balanced"
        elif raw_tier in ("flagship", "primary", "heavy"):
            tier = "strong"
        elif raw_tier in VALID_POOL_TIERS:
            tier = raw_tier  # type: ignore[assignment]
        elif strict:
            raise ValueError(f"Invalid pool tier {raw_tier!r}. Choose: fast, balanced, or strong.")
        else:
            tier = infer_pool_tier(spec, cost=cost)

        label = sanitize_pool_label(str(data.get("label") or "")) or spec
        enabled = _parse_bool(data.get("enabled", True), default=False)
        raw_vis = data.get("vision")
        vision = None if raw_vis is None or raw_vis == "" else _parse_bool(raw_vis, default=False)
        tools = _parse_bool(data.get("tools", True), default=True)
        raw_ctx = data.get("max_context")
        if strict:
            max_ctx = _valid_context(raw_ctx)
        else:
            try:
                max_ctx = _valid_context(raw_ctx)
            except ValueError:
                max_ctx = None
        return cls(
            spec=spec,
            cost=cost,
            tier=tier,
            label=label,
            enabled=enabled,
            vision=vision,
            tools=tools,
            max_context=max_ctx,
        )


def pool_warning(entry: PoolEntry) -> str:
    """A price swax knows, and a tag that says there is none: the caps in dollars would never see that money."""
    rates = costs.pricing_for(entry.spec)
    if entry.cost not in ("local", "free") or not rates or not any(rates[:2]) or infer_pool_cost(entry.spec) == entry.cost:
        return ""
    return (f"{entry.spec} has a price (${rates[0]:g} in, ${rates[1]:g} out for a million tokens), but it is registered as {entry.cost}: "
            "it counts as $0, so a spending cap never stops it. If you do pay for it, register it as paid.")


def _parse_pool_list(raw: Any, *, strict: bool = False, wrong: list[str] | None = None) -> list[PoolEntry]:
    if not raw:
        return []
    if not isinstance(raw, list):
        if strict:
            raise ValueError("pool must be a list of model entries.")
        if wrong is not None:
            wrong.append("pool: it must be a list")
        return []
    if strict and len(raw) > MAX_POOL_SIZE:
        raise ValueError(f"Model pool can hold at most {MAX_POOL_SIZE} entries.")
    wrong = [] if wrong is None else wrong
    if len(raw) > MAX_POOL_SIZE:
        wrong.append(f"pool: only the first {MAX_POOL_SIZE} of {len(raw)} models are used")
    out: list[PoolEntry] = []
    for nr, item in enumerate(raw[:MAX_POOL_SIZE], 1):
        try:
            entry = item if isinstance(item, PoolEntry) else PoolEntry.from_dict(item, strict=strict)
        except ValueError as exc:
            if strict:
                raise
            wrong.append(f"pool model {nr}: {exc}")
            continue
        if not strict and isinstance(item, dict):
            try:                                    # taken, but with a guess in place of what was written
                PoolEntry.from_dict(item, strict=True)
            except ValueError as exc:
                wrong.append(f"pool model {nr}: {exc}")
        if any(_same_spec(entry.spec, existing.spec) for existing in out):
            continue
        out.append(entry)
    return out


def detect_pool_candidates(existing_pool: list[PoolEntry] | None = None, *, limit: int = 24) -> list[dict[str, Any]]:
    """Auto-discover local & connected models on this machine for 1-click pool registration."""
    from swarm import adapters, catalog

    existing = existing_pool or []
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(spec: str, label: str, provider: str, *, tier_hint: str = "", price: str = "", vision: bool | None = None, ctx: int | None = None) -> None:
        try:
            clean_spec = validate_pool_spec(spec)
        except ValueError:
            return
        key = clean_spec.lower()
        if key in seen or any(_same_spec(clean_spec, c["spec"]) for c in candidates):
            return
        seen.add(key)
        cost: PoolCost
        if tier_hint == adapters.LOCAL:
            cost = "local"
        elif tier_hint == adapters.PLAN:
            cost = "subscribed"
        elif tier_hint == adapters.FREE:
            cost = "free"
        else:
            cost = infer_pool_cost(clean_spec)
        tier = infer_pool_tier(clean_spec, cost=cost)
        already = any(_same_spec(clean_spec, e.spec) for e in existing)
        candidates.append({
            "spec": clean_spec,
            "label": sanitize_pool_label(label) or clean_spec,
            "provider": sanitize_pool_label(provider, max_len=32),
            "cost": cost,
            "tier": tier,
            "vision": infer_model_vision(clean_spec) if vision is None else bool(vision),
            "tools": True,
            "max_context": ctx or infer_model_context(clean_spec),
            "price": price or ("$0 (local)" if cost == "local" else ("$0 (plan)" if cost == "subscribed" else ("$0 (free)" if cost == "free" else ""))),
            "already_in_pool": already,
            "recommended": (not already) and (cost in ("local", "subscribed", "free") or tier in ("fast", "strong")),
        })

    def _entry_meta(e: Any) -> tuple[str, bool | None, int | None, str]:
        lbl = getattr(e, "label", "") or getattr(e, "name", "") or getattr(e, "spec", "")
        info = getattr(e, "info", None)
        vis = getattr(info, "vision", None) if info is not None else getattr(e, "vision", None)
        ctx = getattr(info, "context", None) if info is not None else getattr(e, "context", None)
        price = ""
        if info is not None and getattr(info, "input", None) is not None and getattr(info, "output", None) is not None:
            if info.input or info.output:
                price = f"${info.input:g} in / ${info.output:g} out per 1M"
        return str(lbl), vis, ctx, price

    # 1. Running local models (Ollama, LM Studio, vLLM) — skip non-chat embedding/audio/image-gen models
    try:
        for e in catalog.ollama_models(timeout=0.5):
            if _NON_CHAT_MODEL_RE.search(str(e.spec or "")) or getattr(getattr(e, "info", None), "tools", None) is False:
                continue                            # the pool works for the agent, which needs tools
            lbl, vis, ctx, price = _entry_meta(e)
            _add(e.spec, lbl, "ollama", tier_hint=adapters.LOCAL, price=price, vision=vis, ctx=ctx)
    except Exception:
        pass
    adapters.look_around()
    for pid, ad in adapters.ADAPTERS.items():
        if not ad.local or pid == "ollama":
            continue
        if _probe_local_adapter(pid, timeout=0.4):
            try:
                mods, _ = catalog.provider_models(pid)
                for m in mods[:8]:
                    if _NON_CHAT_MODEL_RE.search(str(m.id or "")):
                        continue
                    _add(f"{pid}:{m.id}", m.name or m.id, pid, tier_hint=adapters.LOCAL, vision=m.vision, ctx=m.context)
            except Exception:
                pass

    # 2. Connected curated models (subscribed/plan, free, paid)
    try:
        for e in catalog.curated():
            if auth.has_credentials_for(e.spec):
                lbl, vis, ctx, price = _entry_meta(e)
                _add(e.spec, lbl, e.provider, tier_hint=e.tier, price=price, vision=vis, ctx=ctx)
    except Exception:
        pass

    # Rank: local/subscribed/free first, then fast/strong paid
    candidates.sort(key=lambda c: (c["already_in_pool"], _COST_PRIORITY.get(c["cost"], 3), _TIER_RANK.get(c["tier"], 1), c["label"].lower()))
    return candidates[:max(1, min(50, int(limit)))]


@dataclass
class BudgetPolicy:
    """Persistent spending cap, strategy & user-registered model pool configuration."""

    turn_usd: float | None = None
    session_usd: float | None = None
    daily_usd: float | None = None
    turn_tokens: int | None = None
    session_tokens: int | None = None
    warn_pct: float = 0.80
    route_mode: RouteMode = "off"
    fast_model: str = ""
    escalate_after_failures: int = 2
    escalate_after_steps: int = 6
    pool: list[PoolEntry] = field(default_factory=list)
    cache_sticky_tokens: int = _DEFAULT_CACHE_STICKY_TOKENS
    route_subagents: bool = True
    odd: str = ""                   # the same for the strategy and the pool: said, but no reason to stop
    unreadable: str = ""            # what is wrong with the file of the user: the caps in it are not known then

    def has_caps(self) -> bool:
        return any(
            x is not None
            for x in (self.turn_usd, self.session_usd, self.daily_usd, self.turn_tokens, self.session_tokens)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_usd": self.turn_usd,
            "session_usd": self.session_usd,
            "daily_usd": self.daily_usd,
            "turn_tokens": self.turn_tokens,
            "session_tokens": self.session_tokens,
            "warn_pct": self.warn_pct,
            "route_mode": self.route_mode,
            "fast_model": self.fast_model,
            "escalate_after_failures": self.escalate_after_failures,
            "escalate_after_steps": self.escalate_after_steps,
            "pool": [e.to_dict() for e in self.pool],
            "cache_sticky_tokens": self.cache_sticky_tokens,
            "route_subagents": self.route_subagents,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, strict: bool = True) -> BudgetPolicy:
        raw_mode = str(data.get("route_mode") or "off").strip().lower()
        mode: RouteMode = ROUTE_MODE_ALIASES.get(raw_mode, "off")
        try:
            raw_warn = data.get("warn_pct", 0.80)
            if isinstance(raw_warn, bool):
                raise ValueError("bool")
            warn = float(raw_warn)
            if not math.isfinite(warn):
                warn = 0.80
            warn = max(0.10, min(1.0, warn))
        except (TypeError, ValueError):
            warn = 0.80
        try:
            raw_ef = data.get("escalate_after_failures", 2)
            if isinstance(raw_ef, bool):
                raise ValueError("bool")
            esc_fail = max(1, min(10, int(raw_ef)))
        except (TypeError, ValueError):
            esc_fail = 2
        try:
            raw_es = data.get("escalate_after_steps", 6)
            if isinstance(raw_es, bool):
                raise ValueError("bool")
            esc_steps = max(2, min(30, int(raw_es)))
        except (TypeError, ValueError):
            esc_steps = 6
        try:
            raw_cs = data.get("cache_sticky_tokens", _DEFAULT_CACHE_STICKY_TOKENS)
            if isinstance(raw_cs, bool):
                raise ValueError("bool")
            cache_sticky = max(0, min(5_000_000, int(raw_cs)))
        except (TypeError, ValueError):
            if strict:
                raise ValueError("Invalid cache_sticky_tokens value.") from None
            cache_sticky = _DEFAULT_CACHE_STICKY_TOKENS

        # A cap nobody can read is not "no cap": load_policy says so, and nothing is spent until it is repaired.
        wrong: list[str] = []

        def _cap(name: str, parse: Any, check: Any) -> Any:
            v = data.get(name)
            try:
                return parse(v) if isinstance(v, str) and v.strip() else check(v)
            except ValueError as exc:
                if strict:
                    raise
                wrong.append(f"{name}: {exc}")
                return None

        odd: list[str] = [] if raw_mode in ROUTE_MODE_ALIASES else [f"route_mode: {raw_mode[:40]!r} is not one of single, smart, eco"]
        pool = _parse_pool_list(data.get("pool"), strict=strict, wrong=odd)
        route_sub = _parse_bool(data.get("route_subagents", True), default=True)

        return cls(
            turn_usd=_cap("turn_usd", parse_usd_arg, _valid_usd),
            session_usd=_cap("session_usd", parse_usd_arg, _valid_usd),
            daily_usd=_cap("daily_usd", parse_usd_arg, _valid_usd),
            turn_tokens=_cap("turn_tokens", parse_tokens_arg, _valid_tokens),
            session_tokens=_cap("session_tokens", parse_tokens_arg, _valid_tokens),
            warn_pct=warn,
            route_mode=mode,
            fast_model=str(data.get("fast_model") or "").strip()[:160],
            escalate_after_failures=esc_fail,
            escalate_after_steps=esc_steps,
            pool=pool,
            cache_sticky_tokens=cache_sticky,
            route_subagents=route_sub,
            unreadable="; ".join(wrong),
            odd="; ".join(odd),
        )


def load_policy() -> BudgetPolicy:
    if _isolated_in_unit_test():
        return BudgetPolicy()
    p = budget_path()
    if not p.is_file():
        return BudgetPolicy()
    why = ""
    for attempt in range(3):                    # an editor, or a virus scanner, may have it open for a moment
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("expected a JSON object")
            return BudgetPolicy.from_dict(raw, strict=False)
        except OSError as exc:
            why = f"{type(exc).__name__}: {exc}"
            time.sleep(0.05 * attempt)
        except Exception as exc:
            why = str(exc)
            break
    return BudgetPolicy(unreadable=why or "unknown reason")


def _keep_broken(path: Path) -> str:
    """A file with a mistake in it is put aside before a new one takes its place: the user may want to repair it."""
    try:
        if path.is_file() and not path.is_symlink():
            copy = path.with_name(f"{path.name}.broken-{datetime.datetime.now():%Y%m%d-%H%M%S}")
            shutil.copy2(path, copy)
            return str(copy)
    except OSError:
        pass
    return ""


def save_policy(policy: BudgetPolicy) -> None:
    p = budget_path()
    with _file_lock(p):
        _write_json_atomic(p, policy.to_dict())


# ------------------------------------------------------ daily persistent ledger ---

_DAILY_LOCK = threading.Lock()


def _read_daily() -> tuple[dict[str, dict[str, Any]], str]:
    """(the days, "" or why the ledger cannot be read)."""
    if _isolated_in_unit_test():
        return {}, ""
    p, why = daily_spend_path(), ""
    for attempt in range(3):                    # another window may be replacing it right now
        try:
            if not p.is_file():
                return {}, ""
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            days = raw.get("days") if isinstance(raw, dict) else None
            if not isinstance(days, dict):
                raise ValueError("expected {\"days\": {...}}")
            out = {str(k): dict(v) for k, v in days.items() if isinstance(v, dict)}
            for rec in out.values():
                rec["usd"], rec["tokens"] = float(rec.get("usd") or 0.0), int(rec.get("tokens") or 0)
                if not math.isfinite(rec["usd"]):
                    raise ValueError("an amount that is no number")
            return out, ""
        except OSError as exc:
            why = f"{type(exc).__name__}: {exc}"
            time.sleep(0.05 * attempt)
        except Exception as exc:
            return {}, str(exc) or type(exc).__name__
    return {}, why


def _load_daily_raw() -> dict[str, dict[str, Any]]:
    return _read_daily()[0]


def today_spend() -> dict[str, Any]:
    """Return today's persisted UTC spend totals across all swax sessions."""
    day = _utc_today()
    with _DAILY_LOCK:
        days, problem = _read_daily()
        rec = days.get(day) or {}
    return {
        **({"problem": problem} if problem else {}),
        "date": day,
        "usd": round(float(rec.get("usd") or 0.0), 6),
        "tokens": int(rec.get("tokens") or 0),
        "calls": int(rec.get("calls") or 0),
        "router_saved_usd": round(float(rec.get("router_saved_usd") or 0.0), 6),
    }


def record_daily_spend(
    *,
    usd: float = 0.0,
    tokens: int = 0,
    calls: int = 0,
    router_saved_usd: float = 0.0,
) -> dict[str, Any]:
    """Atomically increment today's persisted UTC spend ledger and prune entries older than 30 days."""
    day = _utc_today()
    safe_usd = max(0.0, float(usd)) if math.isfinite(float(usd)) else 0.0
    safe_saved = max(0.0, float(router_saved_usd)) if math.isfinite(float(router_saved_usd)) else 0.0
    safe_tok = max(0, int(tokens))
    safe_calls = max(0, int(calls))
    with _DAILY_LOCK:
        try:
            with _file_lock(daily_spend_path()):
                days, problem = _read_daily()
                if problem:                     # left as it is: what was spent today would be forgotten, and the cap with it
                    return {"date": day, "usd": safe_usd, "tokens": safe_tok, "calls": safe_calls, "router_saved_usd": safe_saved}
                rec = days.get(day) or {"usd": 0.0, "tokens": 0, "calls": 0, "router_saved_usd": 0.0}
                rec["usd"] = round(float(rec.get("usd") or 0.0) + safe_usd, 6)
                rec["tokens"] = int(rec.get("tokens") or 0) + safe_tok
                rec["calls"] = int(rec.get("calls") or 0) + safe_calls
                rec["router_saved_usd"] = round(float(rec.get("router_saved_usd") or 0.0) + safe_saved, 6)
                days[day] = rec
                if len(days) > _MAX_DAILY_DAYS:
                    for old_key in sorted(days.keys())[:-_MAX_DAILY_DAYS]:
                        days.pop(old_key, None)
                _write_json_atomic(daily_spend_path(), {"days": days})
                return {"date": day, **rec}
        except OSError:
            return {"date": day, "usd": safe_usd, "tokens": safe_tok, "calls": safe_calls, "router_saved_usd": safe_saved}


def reset_today_spend() -> None:
    """Clear today's daily ledger counter (explicit user action via `/budget reset-daily`). OSError when it stays as it was."""
    day = _utc_today()
    with _DAILY_LOCK, _file_lock(daily_spend_path()):
        days, problem = _read_daily()
        if problem:
            _keep_broken(daily_spend_path())
        days.pop(day, None)
        _write_json_atomic(daily_spend_path(), {"days": days})


# --------------------------------------------------------- live guardrail check ---

@dataclass(frozen=True)
class BudgetCheck:
    exceeded: bool = False
    warning: bool = False
    scope: str = ""                 # turn_usd | session_usd | daily_usd | turn_tokens | session_tokens
    reason: str = ""
    spent: float = 0.0
    limit: float = 0.0
    pct: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "exceeded": self.exceeded,
            "warning": self.warning,
            "scope": self.scope,
            "reason": self.reason,
            "spent": self.spent,
            "limit": self.limit,
            "pct": round(self.pct, 3),
        }


# ----------------------------------------------------------- smart cost router ---

@dataclass(frozen=True)
class RouteDecision:
    tier: Literal["fast", "balanced", "strong"]
    spec: str
    strong_spec: str
    reason: str
    active: bool = False                        # True only when router actually chose a distinct cheaper/pool model
    cost_bucket: str = ""                       # local | subscribed | free | paid | ""
    ladder: tuple[str, ...] = ()                # ordered escalation targets above `spec`, ending at `strong_spec`
    source: str = "primary"                     # "primary" | "pool" | "sibling" | "cache_sticky"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "spec": self.spec,
            "strong_spec": self.strong_spec,
            "reason": self.reason,
            "active": self.active,
            "cost_bucket": self.cost_bucket,
            "ladder": list(self.ladder),
            "source": self.source,
        }


def _other_script(text: str) -> bool:
    """Arabic, Chinese, Russian, …: the word lists here are English and say nothing about it."""
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 15 and sum(ord(c) > 0x24F for c in letters) > len(letters) / 2


def classify_prompt(
    prompt: str,
    *,
    mode: RouteMode = "auto",
    has_images: bool = False,
    prev_failed: bool = False,
) -> tuple[Literal["fast", "strong"], str]:
    """Deterministic zero-token complexity classifier for the Smart Cost Router."""
    if mode == "off":
        return "strong", "routing is off"
    text = (prompt or "").strip()
    if has_images:
        return "strong", "image input uses primary model"
    if prev_failed:
        return "strong", "previous turn failed — using primary model"
    # Always honor explicit deep-reasoning requests even in eco mode
    if _COMPLEX_PATTERNS[0][1].search(text):
        return "strong", "deep reasoning requested"
    if mode == "eco":
        return "fast", "eco mode (auto-escalates on failure)"
    # Auto mode: check multi-file, length, stack trace, or architectural complexity
    if len(text) > 1_200:
        return "strong", f"long prompt ({len(text):,} chars)"
    at_refs = _AT_FILE_RE.findall(text)
    if len(at_refs) >= 2:
        return "strong", f"multi-file context ({len(at_refs)} @refs)"
    for label, pat in _COMPLEX_PATTERNS[1:]:
        if pat.search(text):
            return "strong", f"complex task ({label})"
    if _other_script(text):
        return "strong", "how hard it is can't be told in this language"
    return "fast", "routine task (auto-escalates if needed)"


def classify_pool_tier(
    prompt: str,
    *,
    mode: RouteMode = "auto",
    has_images: bool = False,
    prev_failed: bool = False,
) -> tuple[PoolTier, str]:
    """Three-tier zero-token classifier (`fast` | `balanced` | `strong`) for user-registered pools."""
    if mode == "off":
        return "strong", "single-model strategy"
    text = (prompt or "").strip()
    if prev_failed:
        return "strong", "previous turn failed — using strong tier"
    if _COMPLEX_PATTERNS[0][1].search(text):
        return "strong", "deep reasoning requested"
    if mode == "eco":
        if has_images:
            return "fast", "eco mode (vision-capable pool model)"
        return "fast", "eco mode (cheapest pool model, auto-escalates)"
    if len(text) > 1_200:
        return "strong", f"long prompt ({len(text):,} chars)"
    at_refs = _AT_FILE_RE.findall(text)
    if len(at_refs) >= 2:
        return "strong", f"multi-file context ({len(at_refs)} @refs)"
    for label, pat in _COMPLEX_PATTERNS[1:]:
        if pat.search(text):
            return "strong", f"complex task ({label})"
    if _other_script(text):
        return "strong", "how hard it is can't be told in this language"
    if has_images:
        return "balanced", "image input — selecting vision-capable pool model"
    if len(text) > 350:
        return "balanced", f"standard task ({len(text):,} chars)"
    for label, pat in _MEDIUM_PATTERNS:
        if pat.search(text):
            return "balanced", f"standard task ({label})"
    return "fast", "routine task (cheapest pool model, auto-escalates)"


def _same_spec(a: str, b: str) -> bool:
    from swarm.providers import resolve
    try:
        pa, ma = resolve(a)
        pb, mb = resolve(b)
        if pa != pb:
            return False
        la, lb = ma.strip().lower(), mb.strip().lower()
        if pa == "ollama":
            la = la[:-7] if la.endswith(":latest") else la
            lb = lb[:-7] if lb.endswith(":latest") else lb
        return la == lb
    except ValueError:
        return (a or "").strip().lower() == (b or "").strip().lower()


def _entry_sort_key(entry: PoolEntry) -> tuple[int, float, int, str]:
    """Order pool entries cheapest-first: local < subscribed < free < paid (sorted by USD rate), then tier."""
    cost_rank = _COST_PRIORITY.get(entry.cost, 3)
    usd_rate = 0.0
    if entry.cost == "paid":
        r = costs.pricing_for(entry.spec)
        usd_rate = (r[0] + r[1]) if r is not None else 50.0
    return (cost_rank, usd_rate, _TIER_RANK.get(entry.tier, 1), entry.spec.lower())


def _eligible_pool(
    pool: list[PoolEntry],
    *,
    has_images: bool = False,
    require_tools: bool = True,
    context_tokens: int = 0,
    small_tokens: int | None = None,
) -> list[PoolEntry]:
    """Filter user's registered pool by enabled, availability/reachability, capabilities, and context fit.
    `small_tokens`: the same chat with the short rules that a model with little room gets (swarm/context/small.py)."""
    from swarm.context.small import ROOMY
    needed_ctx = int(context_tokens * 1.15) + 4096 if context_tokens > 0 else 0
    eligible: list[PoolEntry] = []
    for entry in pool:
        if not entry.enabled:
            continue
        if require_tools and not entry.tools:
            continue
        if has_images and not entry.effective_vision():
            continue
        if needed_ctx > 0:
            ctx = entry.effective_context()
            needs = needed_ctx if ctx is None or ctx >= ROOMY or small_tokens is None else int(small_tokens * 1.15) + min(4096, ctx // 4)
            if ctx is not None and ctx < needs:
                continue
        if not is_model_available(entry.spec):
            continue
        eligible.append(entry)
    eligible.sort(key=_entry_sort_key)
    return eligible


def _build_ladder(chosen: PoolEntry, eligible: list[PoolEntry], strong_spec: str) -> tuple[str, ...]:
    """Ordered escalation rungs strictly stronger/higher-priority than `chosen`, ending at `strong_spec`."""
    chosen_key = (_TIER_RANK[chosen.tier], _entry_sort_key(chosen)[0], _entry_sort_key(chosen)[1])
    higher: list[PoolEntry] = []
    for cand in eligible:
        if _same_spec(cand.spec, chosen.spec):
            continue
        cand_key = (_TIER_RANK[cand.tier], _entry_sort_key(cand)[0], _entry_sort_key(cand)[1])
        if cand_key > chosen_key:
            higher.append(cand)
    # Walk upward by tier first, then cost within tier
    higher.sort(key=lambda e: (_TIER_RANK[e.tier], _entry_sort_key(e)[0], _entry_sort_key(e)[1], e.spec.lower()))
    rungs: list[str] = []
    for e in higher:
        if not any(_same_spec(e.spec, r) for r in rungs) and not _same_spec(e.spec, strong_spec):
            rungs.append(e.spec)
    if strong_spec and not _same_spec(chosen.spec, strong_spec):
        rungs.append(strong_spec)
    return tuple(rungs)


def resolve_fast_target(strong_spec: str, custom_fast: str = "") -> str | None:
    """Resolve an available, credentialed fast-tier model distinct from `strong_spec`, or None."""
    from swarm.providers import FAST_TIER_MAP, resolve

    if not strong_spec or not isinstance(strong_spec, str):
        return None
    # 1. Explicit user override via `/route fast <model>`
    cand = (custom_fast or "").strip()
    if cand and not _same_spec(cand, strong_spec):
        if is_model_available(cand):
            return cand
        return None
    # 2. Check SWAX_FAST_MODEL / FAST_MODEL env vars
    env_fast = (os.environ.get("SWAX_FAST_MODEL") or os.environ.get("FAST_MODEL") or "").strip()
    if env_fast and not _same_spec(env_fast, strong_spec) and is_model_available(env_fast):
        return env_fast
    # 3. Same-provider fast sibling from providers.FAST_TIER_MAP
    norm = strong_spec.strip()
    candidates: list[str] = []
    if norm in FAST_TIER_MAP:
        candidates.append(FAST_TIER_MAP[norm])
    try:
        provider, model = resolve(norm)
        full = f"{provider}:{model}"
        if full in FAST_TIER_MAP:
            candidates.append(FAST_TIER_MAP[full])
        if "sonnet" in model or "opus" in model:
            candidates.append(f"{provider}:claude-haiku-4-5")
        elif "gemini-2.5-pro" in model:
            candidates.append(f"{provider}:gemini-3.5-flash-lite")
    except ValueError:
        pass
    for fast_spec in candidates:
        if not _same_spec(fast_spec, strong_spec) and is_model_available(fast_spec):
            return fast_spec
    # 4. If primary is a paid model and OpenRouter is configured, offer free `super-vl`
    if costs.pricing_for(strong_spec) not in (None, costs.FREE):
        if not _same_spec("super-vl", strong_spec) and is_model_available("super-vl"):
            return "super-vl"
    return None


def choose_turn_route(
    prompt: str,
    strong_spec: str | None,
    policy: BudgetPolicy,
    *,
    has_images: bool = False,
    prev_failed: bool = False,
    allow_routing: bool = True,
    context_tokens: int = 0,
    small_tokens: int | None = None,
    warm_cache_tokens: int = 0,
    warm_cache_model: str = "",
    require_tools: bool = True,
    pin_single: bool = False,
) -> RouteDecision:
    """Decide which model handles this turn + its escalation ladder.

    Honors:
      1. Single-model strategy (`route_mode == 'off'`) or per-chat `pin_single=True`.
      2. Warm prompt-cache stickiness (prevents breaking a large warm cache on the primary model).
      3. User-registered Model Pool (when non-empty, ONLY picks from enabled, reachable, capable pool models).
      4. Legacy sibling fallback (`resolve_fast_target`) when the pool is empty.
    """
    strong = strong_spec or ""
    if not allow_routing or not strong or pin_single or policy.route_mode == "off":
        why = "pinned to single model for this chat" if pin_single else "single-model strategy (routing is off)"
        return RouteDecision("strong", strong, strong, why, active=False, source="primary")

    # Cache-sticky protection: don't break a warm large prompt cache on the primary model
    # (simulation showed breaking a 60k+ warm Sonnet cache can cost +9.5% more on the next turn).
    if (
        policy.cache_sticky_tokens > 0
        and warm_cache_tokens >= policy.cache_sticky_tokens
        and warm_cache_model
        and _same_spec(warm_cache_model, strong)
    ):
        return RouteDecision(
            "strong",
            strong,
            strong,
            f"warm prompt cache ({warm_cache_tokens:,} tokens) — staying on primary model to avoid cache miss",
            active=False,
            source="cache_sticky",
        )

    # Path A: User has registered a Model Pool (explicit allowlist)
    if policy.pool:
        target_tier, reason = classify_pool_tier(
            prompt, mode=policy.route_mode, has_images=has_images, prev_failed=prev_failed,
        )
        if target_tier == "strong":
            return RouteDecision("strong", strong, strong, reason, active=False, source="primary")

        eligible = _eligible_pool(
            policy.pool,
            has_images=has_images,
            require_tools=require_tools,
            context_tokens=context_tokens,
            small_tokens=small_tokens,
        )
        # Honor user's own pool billing tag on the primary model (e.g. subscribed flagship = $0 marginal!)
        primary_pool_entry = next((e for e in policy.pool if _same_spec(e.spec, strong)), None)
        primary_cost: PoolCost = primary_pool_entry.cost if primary_pool_entry is not None else infer_pool_cost(strong)
        primary_rates = costs.pricing_for(strong)

        def _is_cheaper_or_equal(e: PoolEntry) -> bool:
            if _same_spec(e.spec, strong):
                return True
            if _COST_PRIORITY[e.cost] < _COST_PRIORITY[primary_cost]:
                return True
            if _COST_PRIORITY[e.cost] > _COST_PRIORITY[primary_cost]:
                return False
            if e.cost == "paid" and primary_rates is not None:
                er = costs.pricing_for(e.spec)
                if er is not None and (er[0] + er[1]) > (primary_rates[0] + primary_rates[1]):
                    return False
            return True

        candidates = [e for e in eligible if _is_cheaper_or_equal(e)]
        if not candidates:
            return RouteDecision(
                "strong", strong, strong,
                "no eligible cheaper model in your pool right now (capabilities/context/offline)",
                active=False, source="primary",
            )

        chosen: PoolEntry | None = None
        if target_tier == "fast":
            fast_only = [e for e in candidates if e.tier == "fast"]
            bal_only = [e for e in candidates if e.tier == "balanced"]
            chosen = (fast_only or bal_only or candidates)[0]
        else:  # balanced
            bal_only = [e for e in candidates if e.tier == "balanced"]
            fast_free = [e for e in candidates if e.tier == "fast" and e.cost in ("local", "subscribed", "free")]
            if bal_only:
                chosen = bal_only[0]
            elif has_images and fast_free:
                chosen = fast_free[0]
            elif policy.route_mode == "eco" and candidates:
                chosen = candidates[0]
            else:
                # Only fast paid or strong models exist -> use cheapest non-strong if available, else stay primary
                non_strong = [e for e in candidates if e.tier != "strong"]
                chosen = non_strong[0] if non_strong else None

        if chosen is None or _same_spec(chosen.spec, strong):
            return RouteDecision("strong", strong, strong, "primary model is best fit in pool", active=False, source="primary")

        ladder = _build_ladder(chosen, candidates, strong)
        return RouteDecision(
            tier=chosen.tier,
            spec=chosen.spec,
            strong_spec=strong,
            reason=f"{reason} [{chosen.cost}]",
            active=True,
            cost_bucket=chosen.cost,
            ladder=ladder,
            source="pool",
        )

    # Path B: No pool registered -> legacy fast-sibling router
    tier, reason = classify_prompt(prompt, mode=policy.route_mode, has_images=has_images, prev_failed=prev_failed)
    if tier == "strong":
        return RouteDecision("strong", strong, strong, reason, active=False, source="primary")
    fast = resolve_fast_target(strong, policy.fast_model)
    if not fast:
        return RouteDecision("strong", strong, strong, "no separate fast model configured", active=False, source="primary")
    return RouteDecision(
        tier="fast",
        spec=fast,
        strong_spec=strong,
        reason=reason,
        active=True,
        cost_bucket=infer_pool_cost(fast),
        ladder=(strong,),
        source="sibling",
    )


def choose_summary_model(
    primary_spec: str | None,
    policy: BudgetPolicy,
    *,
    pin_single: bool = False,
) -> str | None:
    """Choose the best summarizer for `/compact` respecting Strategy & Model Pool.

    - In Single-model mode (`off` or `pin_single`): returns None (strictly summarize with primary model).
    - In Smart/Eco mode with a pool: prefers a `balanced` or `strong` model from the pool (never a tiny
      `fast` local model that risks lossy compaction summaries, unless `eco` has no balanced/strong model).
    - Without a pool: falls back to `resolve_fast_target` when in `auto`/`eco` mode.
    """
    strong = primary_spec or ""
    if not strong or pin_single or policy.route_mode == "off":
        return None
    if policy.pool:
        eligible = _eligible_pool(policy.pool, has_images=False, require_tools=False, context_tokens=0)
        primary_entry = next((e for e in policy.pool if _same_spec(e.spec, strong)), None)
        primary_cost: PoolCost = primary_entry.cost if primary_entry is not None else infer_pool_cost(strong)
        primary_rates = costs.pricing_for(strong)

        def _affordable(e: PoolEntry) -> bool:
            if _same_spec(e.spec, strong):
                return False
            if _COST_PRIORITY[e.cost] < _COST_PRIORITY[primary_cost]:
                return True
            if _COST_PRIORITY[e.cost] > _COST_PRIORITY[primary_cost]:
                return False
            if e.cost == "paid" and primary_rates is not None:
                er = costs.pricing_for(e.spec)
                if er is not None and (er[0] + er[1]) > (primary_rates[0] + primary_rates[1]):
                    return False
            return True

        cands = [e for e in eligible if _affordable(e)]
        # Prefer balanced/strong pool models for high-fidelity compaction summaries
        quality = [e for e in cands if e.tier in ("balanced", "strong")]
        if quality:
            return quality[0].spec
        if policy.route_mode == "eco" and cands:
            return cands[0].spec
        return None
    return resolve_fast_target(strong, policy.fast_model)


def choose_subagent_route(
    parent_strong_spec: str | None,
    policy: BudgetPolicy,
    *,
    worktree: bool = False,
    task: str = "",
    force_fast: bool = False,
    pin_single: bool = False,
) -> RouteDecision | None:
    """Choose a cost-efficient model from the user's pool for a subagent/helper, or None to inherit parent.

    Only routes read-only/non-worktree helpers (or explicit `model="fast"` agents) when
    `route_mode != "off"`, `route_subagents=True`, and the parent session is not pinned single.
    """
    strong = parent_strong_spec or ""
    if not strong or pin_single or policy.route_mode == "off" or not policy.route_subagents:
        return None
    if worktree and not force_fast and policy.route_mode != "eco":
        return None
    dec = choose_turn_route(
        task or "read-only helper task",
        strong,
        policy,
        has_images=False,
        prev_failed=False,
        allow_routing=True,
        context_tokens=0,
        warm_cache_tokens=0,
        require_tools=True,
        pin_single=False,
    )
    return dec if dec.active else None


def estimate_router_savings(
    strong_spec: str,
    fast_spec: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    fast_cost_bucket: str = "",
) -> float:
    """Estimated USD saved by running a turn on `fast_spec` instead of `strong_spec`."""
    if not strong_spec or not fast_spec or _same_spec(strong_spec, fast_spec):
        return 0.0
    strong_rates = costs.pricing_for(strong_spec)
    if strong_rates is None:
        return 0.0
    strong_cost, _ = costs.estimate_cost(
        strong_spec, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens,
    )
    # Local, subscribed (flat-rate), and free pool models have $0 marginal token cost
    if fast_cost_bucket in ("local", "subscribed", "free"):
        fast_cost = 0.0
    else:
        fast_rates = costs.pricing_for(fast_spec)
        if fast_rates is None:
            return 0.0
        fast_cost, _ = costs.estimate_cost(
            fast_spec, input_tokens=input_tokens, output_tokens=output_tokens, cached_tokens=cached_tokens,
        )
    return round(max(0.0, strong_cost - fast_cost), 6)


# ------------------------------------------------------ session budget controller ---

class MessageSpend:
    """What one message of the user costs: the main agent and every helper it started for it, together."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._of: dict[Any, tuple[float, int]] = {}

    def put(self, who: Any, usd: float, tokens: int) -> tuple[float, int]:
        """`who` has spent this much up to now. Returns what all have."""
        with self._lock:
            self._of[who] = (max(0.0, usd), max(0, tokens))
            return round(sum(u for u, _ in self._of.values()), 6), sum(t for _, t in self._of.values())


@dataclass
class BudgetController:
    """Live per-session spending enforcer, strategy toggle & model pool manager."""

    policy: BudgetPolicy = field(default_factory=load_policy)
    session_usd: float = 0.0
    session_tokens: int = 0
    session_calls: int = 0
    router_saved_usd: float = 0.0
    fast_turns: int = 0
    strong_turns: int = 0
    escalations: int = 0
    bypass_once: bool = False
    pin_single: bool = False                    # per-chat override: stick to one model without changing global setting
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _warned_scopes: set[str] = field(default_factory=set, repr=False)
    _last_mtime: int = field(default=-1, repr=False)
    _said_unpriced: bool = field(default=False, repr=False)
    _live: dict[Any, tuple[float, int]] = field(default_factory=dict, repr=False)     # turns that run now: helpers share the caps
    lost: str = ""                              # settings of a file with a mistake that the last change left behind

    def __post_init__(self) -> None:
        if self._last_mtime == -1 and not _isolated_in_unit_test():
            try:
                p = budget_path()
                self._last_mtime = p.stat().st_mtime_ns if p.is_file() else 0
            except OSError:
                self._last_mtime = 0

    def effective_route_mode(self) -> RouteMode:
        with self._lock:
            return "off" if self.pin_single else self.policy.route_mode

    def set_pin_single(self, pinned: bool) -> bool:
        with self._lock:
            self.pin_single = bool(pinned)
            return self.pin_single

    def reload_if_changed(self) -> None:
        """Pick up budget/pool edits made in another session/tab without overwriting in-memory test state."""
        if _isolated_in_unit_test():
            return
        try:
            p = budget_path()
            mtime = p.stat().st_mtime_ns if p.is_file() else 0
        except OSError:
            return
        with self._lock:
            if mtime != self._last_mtime:
                self._last_mtime = mtime
                self._take(load_policy())

    def _take(self, read: BudgetPolicy) -> None:
        """What the file says now. When it broke while swax runs, the caps that were known go on."""
        if read.unreadable and not self.policy.unreadable and self.policy.has_caps():
            return
        self.policy = read

    def _mutate_policy_locked(self, mutate_fn) -> Any:
        """Atomically reload (if changed on disk), mutate, and save under both thread and cross-process file lock."""
        p = budget_path()
        with self._lock:
            with _file_lock(p):
                if not _isolated_in_unit_test():
                    try:
                        mtime = p.stat().st_mtime_ns if p.is_file() else 0
                    except OSError:
                        mtime = 0
                    if mtime != self._last_mtime:
                        self._last_mtime = mtime
                        self._take(load_policy())
                new_pol, result = mutate_fn(self.policy)
                if new_pol is not None:
                    was = load_policy()
                    bad = "; ".join(filter(None, [was.unreadable, was.odd]))
                    if bad:
                        copy = _keep_broken(p)
                        now = new_pol.to_dict()
                        gone = [w for w in bad.split("; ") if now.get(w.partition(":")[0]) is None or w in was.odd]
                        if gone:
                            self.lost = f"{p.name} had a mistake in it, so this is not as it was written any more: {'; '.join(g.rstrip('.') for g in gone)}." + (f" The old file is kept as {copy}." if copy else "")
                    _write_json_atomic(p, new_pol.to_dict())
                    self.policy = new_pol
                    try:
                        self._last_mtime = p.stat().st_mtime_ns if p.is_file() else 0
                    except OSError:
                        pass
                return result

    def update(self, **changes: Any) -> BudgetPolicy:
        """Update one or more policy fields, validate, and persist to `~/.swax/budget.json`."""
        def _do(pol: BudgetPolicy):
            cur = pol.to_dict()
            for key, val in changes.items():
                if key not in cur:
                    raise ValueError(f"Unknown budget setting: {key!r}")
                cur[key] = val
            new_pol = BudgetPolicy.from_dict(cur, strict=True)
            return new_pol, new_pol

        return self._mutate_policy_locked(_do)

    # ------------------------------------------------- model pool CRUD ---

    def pool_add(
        self,
        spec: str,
        *,
        cost: str | None = None,
        tier: str | None = None,
        label: str = "",
        enabled: bool = True,
        vision: bool | None = None,
        tools: bool = True,
        max_context: int | None = None,
    ) -> PoolEntry:
        """Add or update a model in the user's registered Model Pool."""
        entry = PoolEntry.from_dict(
            {
                "spec": spec,
                "cost": cost or "",
                "tier": tier or "",
                "label": label,
                "enabled": enabled,
                "vision": vision,
                "tools": tools,
                "max_context": max_context,
            },
            strict=True,
        )

        def _do(pol: BudgetPolicy):
            items = list(pol.pool)
            replaced = False
            for i, existing in enumerate(items):
                if _same_spec(existing.spec, entry.spec):
                    items[i] = entry
                    replaced = True
                    break
            if not replaced:
                if len(items) >= MAX_POOL_SIZE:
                    raise ValueError(f"Model pool is full (maximum {MAX_POOL_SIZE} models). Remove one first.")
                items.append(entry)
            cur = pol.to_dict()
            cur["pool"] = [e.to_dict() for e in items]
            return BudgetPolicy.from_dict(cur, strict=True), entry

        return self._mutate_policy_locked(_do)

    def pool_add_batch(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Validate and add multiple user-selected models to the pool in one pass."""
        if not isinstance(items, list):
            raise ValueError("Expected a list of pool entries.")
        if len(items) > MAX_POOL_SIZE:
            raise ValueError(f"Too many pool entries in one batch ({len(items)}); maximum is {MAX_POOL_SIZE}.")
        added: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for raw in items:
            if not isinstance(raw, dict):
                errors.append({"spec": str(raw), "error": "Expected a model object."})
                continue
            spec = str(raw.get("spec") or "").strip()
            try:
                entry = self.pool_add(
                    spec,
                    cost=raw.get("cost"),
                    tier=raw.get("tier"),
                    label=str(raw.get("label") or ""),
                    enabled=_parse_bool(raw.get("enabled", True), default=True),
                    vision=raw.get("vision") if "vision" in raw else None,
                    tools=_parse_bool(raw.get("tools", True), default=True),
                    max_context=raw.get("max_context"),
                )
                added.append(entry.to_dict())
            except ValueError as exc:
                errors.append({"spec": spec, "error": str(exc)})
        return {"added": added, "errors": errors}

    def pool_update(
        self,
        spec_or_idx: str,
        *,
        cost: str | None = None,
        tier: str | None = None,
        label: str | None = None,
        enabled: Any = None,
        vision: Any = "__unset__",
        tools: Any = None,
        max_context: Any = "__unset__",
    ) -> PoolEntry:
        """Update attributes of an existing pool model by spec or 1-based index."""
        def _do(pol: BudgetPolicy):
            items = list(pol.pool)
            idx = self._find_pool_index_locked(items, spec_or_idx)
            if idx is None:
                raise ValueError(f"No pool model matching {spec_or_idx!r}.")
            cur_d = items[idx].to_dict()
            if cost is not None:
                cur_d["cost"] = cost
            if tier is not None:
                cur_d["tier"] = tier
            if label is not None:
                cur_d["label"] = label
            if enabled is not None:
                cur_d["enabled"] = _parse_bool(enabled, default=cur_d["enabled"])
            if vision != "__unset__":
                cur_d["vision"] = None if vision is None or vision == "" else _parse_bool(vision, default=False)
            if tools is not None:
                cur_d["tools"] = _parse_bool(tools, default=cur_d["tools"])
            if max_context != "__unset__":
                cur_d["max_context"] = max_context
            updated = PoolEntry.from_dict(cur_d, strict=True)
            items[idx] = updated
            pol_d = pol.to_dict()
            pol_d["pool"] = [e.to_dict() for e in items]
            return BudgetPolicy.from_dict(pol_d, strict=True), updated

        return self._mutate_policy_locked(_do)

    def pool_remove(self, spec_or_idx: str) -> PoolEntry:
        """Remove a model from the user's pool by spec or 1-based index."""
        def _do(pol: BudgetPolicy):
            items = list(pol.pool)
            idx = self._find_pool_index_locked(items, spec_or_idx)
            if idx is None:
                raise ValueError(f"No pool model matching {spec_or_idx!r}.")
            removed = items.pop(idx)
            pol_d = pol.to_dict()
            pol_d["pool"] = [e.to_dict() for e in items]
            return BudgetPolicy.from_dict(pol_d, strict=True), removed

        return self._mutate_policy_locked(_do)

    def pool_clear(self) -> int:
        def _do(pol: BudgetPolicy):
            n = len(pol.pool)
            if n == 0:
                return None, 0
            pol_d = pol.to_dict()
            pol_d["pool"] = []
            return BudgetPolicy.from_dict(pol_d, strict=True), n

        return self._mutate_policy_locked(_do)

    @staticmethod
    def _find_pool_index_locked(items: list[PoolEntry], query: str) -> int | None:
        q = (query or "").strip()
        if not q:
            return None
        if re.fullmatch(r"\d+", q):
            pos = int(q) - 1
            return pos if 0 <= pos < len(items) else None
        for i, e in enumerate(items):
            if _same_spec(e.spec, q) or e.spec.lower() == q.lower() or e.label.lower() == q.lower():
                return i
        return None

    def reset_turn_warnings(self) -> None:
        with self._lock:
            self._warned_scopes.clear()

    def allow_next_turn_overrun(self) -> None:
        with self._lock:
            self.bypass_once = True

    def consume_bypass(self) -> bool:
        with self._lock:
            val = self.bypass_once
            self.bypass_once = False
            return val

    def check_live(self, *, turn_usd: float, turn_tokens: int, bypass: bool = False, priced: bool = True,
                   who: Any = None, message: tuple[float, int] | None = None) -> BudgetCheck:
        """Check live turn/session/daily spend before a model call. Returns exceeded/warning info.
        `message`: what the message has cost with all helpers, for the caps of one turn."""
        self.reload_if_changed()
        all_usd, all_tok = max(turn_usd, message[0] if message else 0.0), max(turn_tokens, message[1] if message else 0)
        with self._lock:
            pol = self.policy
            other_usd = sum(u for k, (u, _) in self._live.items() if k != who)
            other_tok = sum(t for k, (_, t) in self._live.items() if k != who)
            if who is not None:
                self._live[who] = (max(0.0, turn_usd), max(0, turn_tokens))
            if pol.unreadable and not bypass:
                return BudgetCheck(
                    exceeded=True, scope="unreadable",
                    reason=f"{budget_path()} has a mistake in it ({pol.unreadable}), so your spending caps are not known and nothing was spent. "
                           "Repair the file, or set them again with `/budget` (`/budget off` for none). `/budget allow-once` lets one message through.")
            if bypass or not pol.has_caps():
                return BudgetCheck()
            sess_usd = self.session_usd + other_usd + max(0.0, turn_usd)
            sess_tok = self.session_tokens + other_tok + max(0, turn_tokens)
            today = today_spend() if pol.daily_usd is not None else {"usd": 0.0}
            if today.get("problem"):
                return BudgetCheck(
                    exceeded=True, scope="daily_usd",
                    reason=f"{daily_spend_path()} cannot be read ({today['problem']}), so it is not known what was spent today. "
                           "`/budget reset-daily` starts the day again from zero.")
            daily_usd = today["usd"] + other_usd + max(0.0, turn_usd)

            checks: list[tuple[str, float, float, str]] = []
            if pol.turn_usd is not None:
                checks.append(("turn_usd", all_usd, pol.turn_usd, f"Turn cap (${all_usd:.4f} / {usd(pol.turn_usd)})"))
            if pol.session_usd is not None:
                checks.append(("session_usd", sess_usd, pol.session_usd, f"Session cap (${sess_usd:.4f} / {usd(pol.session_usd)})"))
            if pol.daily_usd is not None:
                checks.append(("daily_usd", daily_usd, pol.daily_usd, f"Daily cap (${daily_usd:.4f} / {usd(pol.daily_usd)})"))
            if pol.turn_tokens is not None:
                checks.append(("turn_tokens", float(all_tok), float(pol.turn_tokens), f"Turn token cap ({all_tok:,} / {pol.turn_tokens:,})"))
            if pol.session_tokens is not None:
                checks.append(("session_tokens", float(sess_tok), float(pol.session_tokens), f"Session token cap ({sess_tok:,} / {pol.session_tokens:,})"))

            # 1. Hard exceed check first
            for scope, spent, limit, desc in checks:
                if limit > 0 and spent >= limit:
                    return BudgetCheck(
                        exceeded=True,
                        warning=False,
                        scope=scope,
                        reason=f"Spending cap reached: {desc}. Raise it with `/budget`, turn caps off with `/budget off`, or send `continue` after adjusting.",
                        spent=round(spent, 6),
                        limit=round(limit, 6),
                        pct=spent / limit,
                    )

            # 2. A model whose price nobody knows counts as $0: a cap in dollars never stops it, and that has to be said once
            if not priced and not self._said_unpriced and any(x is not None for x in (pol.turn_usd, pol.session_usd, pol.daily_usd)):
                self._said_unpriced = True
                return BudgetCheck(
                    warning=True, scope="unpriced",
                    reason="The price of this model is not known, so your spending cap in dollars can't stop it. "
                           "A cap in tokens does: `/budget tokens session 500k`.")

            # 3. Soft warning check (emits at most once per scope per turn)
            for scope, spent, limit, desc in checks:
                if limit > 0 and (spent / limit) >= pol.warn_pct and scope not in self._warned_scopes:
                    self._warned_scopes.add(scope)
                    return BudgetCheck(
                        exceeded=False,
                        warning=True,
                        scope=scope,
                        reason=f"Approaching spending cap ({int(100 * spent / limit)}%): {desc}",
                        spent=round(spent, 6),
                        limit=round(limit, 6),
                        pct=spent / limit,
                    )
            return BudgetCheck()

    def record_turn(
        self,
        *,
        usd: float = 0.0,
        tokens: int = 0,
        calls: int = 0,
        router_saved_usd: float = 0.0,
        routed_fast: bool = False,
        escalated: bool = False,
        who: Any = None,
    ) -> dict[str, Any]:
        """Commit completed turn spend to both session counters and persistent daily ledger."""
        safe_usd = max(0.0, float(usd)) if math.isfinite(float(usd)) else 0.0
        safe_saved = max(0.0, float(router_saved_usd)) if math.isfinite(float(router_saved_usd)) else 0.0
        safe_tok = max(0, int(tokens))
        safe_calls = max(0, int(calls))
        with self._lock:
            self._live.pop(who, None)
            self.session_usd = round(self.session_usd + safe_usd, 6)
            self.session_tokens += safe_tok
            self.session_calls += safe_calls
            self.router_saved_usd = round(self.router_saved_usd + safe_saved, 6)
            if routed_fast:
                self.fast_turns += 1
            elif safe_calls > 0:
                self.strong_turns += 1
            if escalated:
                self.escalations += 1
        return record_daily_spend(usd=safe_usd, tokens=safe_tok, calls=safe_calls, router_saved_usd=safe_saved)

    def describe(self, *, primary_model: str = "") -> dict[str, Any]:
        self.reload_if_changed()
        daily = today_spend()
        with self._lock:
            pol = self.policy
            pin = self.pin_single
            eff_mode: RouteMode = "off" if pin else pol.route_mode
            fast_resolved = resolve_fast_target(primary_model, pol.fast_model) if primary_model else (pol.fast_model or None)
            pool_rows = [
                {
                    **e.to_dict(),
                    "effective_vision": e.effective_vision(),
                    "effective_context": e.effective_context(),
                    "note": pool_warning(e),
                }
                for e in pol.pool
            ]
            return {
                "policy": pol.to_dict(),
                "has_caps": pol.has_caps(),
                "problem": pol.unreadable or str(daily.get("problem") or ""),
                "odd": pol.odd,
                "session": {
                    "usd": round(self.session_usd, 6),
                    "tokens": self.session_tokens,
                    "calls": self.session_calls,
                    "router_saved_usd": round(self.router_saved_usd, 6),
                    "fast_turns": self.fast_turns,
                    "strong_turns": self.strong_turns,
                    "escalations": self.escalations,
                },
                "daily": daily,
                "route": {
                    "mode": pol.route_mode,
                    "effective_mode": eff_mode,
                    "pin_single": pin,
                    "primary_model": primary_model,
                    "fast_model_override": pol.fast_model,
                    "fast_model_resolved": fast_resolved or "",
                    "escalate_after_failures": pol.escalate_after_failures,
                    "escalate_after_steps": pol.escalate_after_steps,
                    "cache_sticky_tokens": pol.cache_sticky_tokens,
                    "route_subagents": pol.route_subagents,
                    "pool": pool_rows,
                    "pool_count": len(pool_rows),
                    "active_pool_count": sum(1 for e in pol.pool if e.enabled),
                },
                "config_path": str(budget_path()),
            }
