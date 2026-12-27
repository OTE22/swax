"""Per-tenant request rate limiter."""

from __future__ import annotations

import time
from collections.abc import Callable


class RateLimiter:
    """Allows up to `limit` requests per `window_seconds` per tenant."""

    def __init__(self, limit: int, window_seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self._windows: dict[str, tuple[int, int]] = {}

    def allow(self, tenant: str) -> bool:
        bucket = int(self.clock() // self.window_seconds)
        prev_bucket, count = self._windows.get(tenant, (bucket, 0))
        if prev_bucket != bucket:
            count = 0
        if count >= self.limit:
            return False
        self._windows[tenant] = (bucket, count + 1)
        return True
