"""Deterministic canonical SHA-256 memoization cache for workflow node outputs."""

from __future__ import annotations

import hashlib
import json
from typing import Any


class ResultCache:
    def __init__(self) -> None:
        self._store: dict[str, Any] = {}

    def make_key(self, node_id: str, inputs: dict[str, Any]) -> str:
        payload = json.dumps(inputs, sort_keys=True, separators=(",", ":"), default=repr)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return f"{node_id}:{digest}"

    def get(self, node_id: str, inputs: dict[str, Any]) -> tuple[bool, Any]:
        k = self.make_key(node_id, inputs)
        if k in self._store:
            return True, self._store[k]
        return False, None

    def set(self, node_id: str, inputs: dict[str, Any], value: Any) -> None:
        self._store[self.make_key(node_id, inputs)] = value
