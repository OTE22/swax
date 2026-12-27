"""API gateway combining per-tenant rate limiting and backend circuit breaking."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from breaker import CircuitBreaker, CircuitOpenError
from limiter import RateLimiter

HEALTH_PATH = "/health"


class RateLimitExceeded(RuntimeError):
    pass


class Gateway:
    def __init__(self, limiter: RateLimiter, breaker: CircuitBreaker) -> None:
        self.limiter = limiter
        self.breaker = breaker

    def handle(self, tenant: str, backend_fn: Callable[[], Any]) -> Any:
        if not self.limiter.allow(tenant):
            raise RateLimitExceeded(f"rate limit exceeded for {tenant}")
        if not self.breaker.allow_request():
            raise CircuitOpenError("circuit is open")
        try:
            res = backend_fn()
            self.breaker.record_success()
            return res
        except Exception:
            self.breaker.record_failure()
            raise
