"""Audit & metrics plugins attached to EventBus."""

from __future__ import annotations

from typing import Any

from bus import EventBus


def attach_audit(bus: EventBus, sink: list[tuple[str, Any]]) -> None:
    bus.subscribe("order.*", lambda topic, payload: sink.append((topic, payload)), priority=10)


def attach_one_shot(bus: EventBus, pattern: str, sink: list[str]) -> None:
    unsub_holder: list = []

    def handler(topic: str, payload: Any) -> None:
        sink.append(topic)
        unsub_holder[0]()

    unsub_holder.append(bus.subscribe(pattern, handler, priority=5))
