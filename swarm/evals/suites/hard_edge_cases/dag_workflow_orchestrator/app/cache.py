"""Deterministic memoization cache for workflow node outputs."""

from __future__ import annotations

from typing import Any


class ResultCache:
    def __init__(self) -> None:
        self._store: dict[str, Any] = {}

    def make_key(self, node_id: str, inputs: dict[str, Any]) -> str:
        return f"{node_id}:{hash(str(inputs))}"

    def get(self, node_id: str, inputs: dict[str, Any]) -> tuple[bool, Any]:
        k = self.make_key(node_id, inputs)
        if k in self._store:
            return True, self._store[k]
        return False, None

    def set(self, node_id: str, inputs: dict[str, Any], value: Any) -> None:
        self._store[self.make_key(node_id, inputs)] = value
