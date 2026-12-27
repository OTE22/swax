"""HTTP-like client with retry logic."""

from __future__ import annotations

import time
from typing import Callable, TypeVar

import settings

T = TypeVar("T")


def call_with_retry(fn: Callable[[], T], *, sleep: Callable[[float], None] = time.sleep) -> T:
    """Call `fn`, retrying up to `settings.MAX_RETRIES` times on RuntimeError."""
    last_exc: Exception | None = None
    for attempt in range(settings.MAX_RETRIES):
        try:
            return fn()
        except RuntimeError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc
