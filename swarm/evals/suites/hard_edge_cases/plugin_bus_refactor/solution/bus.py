"""Topic-based event bus with escaped wildcards, deterministic priority FIFO ordering,
re-entrant unsubscribe safety, and per-listener error isolation."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DispatchReport:
    topic: str
    delivered: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class _Sub:
    seq: int
    pattern: str
    priority: int
    fn: Callable[[str, Any], None]
    active: bool = True


class EventBus:
    def __init__(self) -> None:
        self._subs: list[_Sub] = []
        self._seq = itertools.count(1)

    def subscribe(self, pattern: str, fn: Callable[[str, Any], None], *, priority: int = 0) -> Callable[[], None]:
        sub = _Sub(seq=next(self._seq), pattern=pattern, priority=int(priority), fn=fn)
        self._subs.append(sub)

        def unsubscribe() -> None:
            sub.active = False
            try:
                self._subs.remove(sub)
            except ValueError:
                pass

        return unsubscribe

    @staticmethod
    def _matches(pattern: str, topic: str) -> bool:
        parts = pattern.split(".")
        rx_parts: list[str] = []
        for idx, part in enumerate(parts):
            if part == "#":
                if idx == len(parts) - 1:
                    rx_parts.append(".*")
                else:
                    rx_parts.append("(?:.+\\.)?")
            elif part == "*":
                rx_parts.append("[^.]+")
            else:
                rx_parts.append(re.escape(part))
        # Join carefully: when '#' is last and preceded by a literal segment, require '.' before it
        if len(parts) >= 2 and parts[-1] == "#":
            prefix = r"\.".join(rx_parts[:-1])
            rx = f"^{prefix}\\..*$"
        else:
            rx = "^" + r"\.".join(rx_parts) + "$"
        return bool(re.match(rx, topic))

    def emit(self, topic: str, payload: Any = None) -> DispatchReport:
        report = DispatchReport(topic=topic)
        snapshot = sorted(
            (s for s in self._subs if s.active and self._matches(s.pattern, topic)),
            key=lambda s: (-s.priority, s.seq),
        )
        for sub in snapshot:
            if not sub.active:
                continue
            try:
                sub.fn(topic, payload)
                report.delivered += 1
            except Exception as exc:
                name = getattr(sub.fn, "__name__", repr(sub.fn))
                report.errors.append((name, f"{type(exc).__name__}: {exc}"))
        return report
