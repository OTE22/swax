"""The prompt cache: how long the provider is asked to keep what the model has read (`swarm/prompt_cache.py`).

Reading a kept beginning again costs about a tenth, but putting it there costs more than reading it plainly: about 1.25x for
5 minutes, 2x for an hour. So swax asks for nothing until the user chooses, and then every provider that has such a choice
gets it. What is shown afterwards comes only from the provider's answer: a cache nobody confirmed has no countdown.
"""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

CHOICES = ("", "5m", "1h")              # "" asks for nothing; some providers keep a cache by themselves then
HOUR = timedelta(hours=1)
_keep = ""


def configure(keep: str) -> str:
    """For every chat of this program, from the next message on."""
    global _keep
    if keep not in CHOICES:
        raise ValueError(f"expected one of {', '.join(repr(c) for c in CHOICES)}")
    _keep = keep
    return _keep


def chosen() -> str:
    env = os.environ.get("SWAX_PROMPT_CACHE", "").strip()
    return _keep or (env if env in CHOICES else "")


def settings(*, short: bool = False) -> dict[str, Any]:
    """The model settings that ask for it. `short`: a helper is done in minutes, so an hour would only cost more."""
    keep = chosen()
    return {"cache": "5m" if short else keep} if keep else {}


def report(model: Any, asked: dict[str, Any], usage: Any, began: float) -> dict[str, Any]:
    """What one answer says about the cache. `seconds` is None unless the provider used it and its lifetime is known.
    It counts from `began`, when the request left, because that is when the provider last touched the cache."""
    read, write = (int(getattr(usage, f"cache_{k}_tokens", 0) or 0) for k in ("read", "write"))
    kept: timedelta | None = None
    if read or write:
        try:
            kept = model.resolve_cache_retention(asked)
        except Exception:                       # only for showing: never in the way of an answer
            kept = None
        if kept == HOUR and write and getattr(model, "system", "") == "anthropic" and not getattr(usage, "cache_write_1h_tokens", 0):
            kept = timedelta(minutes=5)         # Anthropic says for each write how long it is kept
    return {"read": read, "write": write, "began": began, "seconds": int(kept.total_seconds()) if kept else None,
            "asked": str(asked.get("cache") or "")}
