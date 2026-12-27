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
        if not isinstance(failure_threshold, int) or isinstance(failure_threshold, bool) or failure_threshold <= 0:
            raise ValueError("failure_threshold must be a positive integer")
        if recovery_timeout <= 0:
            raise ValueError("recovery_timeout must be positive")
        self.failure_threshold = failure_threshold
        self.recovery_timeout = float(recovery_timeout)
        self.clock = clock
        self.state = "CLOSED"
        self.failures = 0
        self.opened_at = 0.0
        self._probe_in_flight = False

    def allow_request(self) -> bool:
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN":
            if (self.clock() - self.opened_at) >= self.recovery_timeout:
                self.state = "HALF_OPEN"
                self._probe_in_flight = True
                return True
            return False
        # HALF_OPEN: allow only one probe in flight at a time
        if not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self.state = "CLOSED"
        self.failures = 0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._probe_in_flight = False
        if self.state == "HALF_OPEN":
            self.state = "OPEN"
            self.opened_at = self.clock()
            self.failures = self.failure_threshold
            return
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.state = "OPEN"
            self.opened_at = self.clock()
