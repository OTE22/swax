"""Circuit breaker state machine (CLOSED -> OPEN -> HALF_OPEN -> CLOSED)."""

from __future__ import annotations

import time
from collections.abc import Callable


class CircuitOpenError(RuntimeError):
    pass


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout: float = 10.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.clock = clock
        self.state = "CLOSED"
        self.failures = 0
        self.opened_at = 0.0

    def allow_request(self) -> bool:
        if self.state == "OPEN":
            return False
        return True

    def record_success(self) -> None:
        self.state = "CLOSED"

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.state = "OPEN"
            self.opened_at = self.clock()
