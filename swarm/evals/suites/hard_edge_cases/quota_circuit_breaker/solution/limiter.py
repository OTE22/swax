"""Per-tenant sliding-window request rate limiter."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable


class RateLimiter:
    """Allows up to `limit` requests per rolling `window_seconds` per tenant."""

    def __init__(self, limit: int, window_seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.limit = limit
        self.window_seconds = float(window_seconds)
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}

    def allow(self, tenant: str) -> bool:
        now = self.clock()
        cutoff = now - self.window_seconds
        q = self._hits.setdefault(tenant, deque())
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True
