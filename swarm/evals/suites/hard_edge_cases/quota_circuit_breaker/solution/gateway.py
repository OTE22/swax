"""API gateway combining per-tenant rate limiting and backend circuit breaking."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from breaker import CircuitBreaker, CircuitOpenError
from limiter import RateLimiter

HEALTH_PATH = "/healthz"
STRICT_TENANT_HEADER = True


class RateLimitExceeded(RuntimeError):
    pass


class Gateway:
    def __init__(self, limiter: RateLimiter, breaker: CircuitBreaker) -> None:
        self.limiter = limiter
        self.breaker = breaker

    def handle(self, tenant: str, backend_fn: Callable[[], Any]) -> Any:
        if STRICT_TENANT_HEADER and (not isinstance(tenant, str) or not tenant.strip()):
            raise ValueError("tenant header is required")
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
