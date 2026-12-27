"""Topic-based event bus with wildcards and priority listeners."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DispatchReport:
    topic: str
    delivered: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


class EventBus:
    def __init__(self) -> None:
        self._listeners: set[tuple[str, int, Callable[[str, Any], None]]] = set()

    def subscribe(self, pattern: str, fn: Callable[[str, Any], None], *, priority: int = 0) -> Callable[[], None]:
        entry = (pattern, priority, fn)
        self._listeners.add(entry)

        def unsubscribe() -> None:
            self._listeners.discard(entry)

        return unsubscribe

    @staticmethod
    def _matches(pattern: str, topic: str) -> bool:
        rx = "^" + pattern.replace("*", "[^.]+").replace("#", ".*") + "$"
        return bool(re.match(rx, topic))

    def emit(self, topic: str, payload: Any = None) -> DispatchReport:
        report = DispatchReport(topic=topic)
        for pattern, _prio, fn in self._listeners:
            if self._matches(pattern, topic):
                fn(topic, payload)
                report.delivered += 1
        return report
