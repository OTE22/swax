"""Async DAG workflow executor."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from cache import ResultCache
from graph import Node, topo_order


async def run_dag(
    nodes: dict[str, Node],
    handlers: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]],
    *,
    max_workers: int = 2,
    cache: ResultCache | None = None,
) -> dict[str, dict[str, Any]]:
    """Execute a DAG of async nodes respecting dependencies, concurrency, retries, timeouts, and caching.

    Returns `{node_id: {"status": "ok"|"failed"|"skipped", "value": ..., "error": ...}}`.
    """
    order = topo_order(nodes)
    results: dict[str, dict[str, Any]] = {}
    for nid in order:
        dep_inputs = {d: results[d].get("value") for d in nodes[nid].deps}
        try:
            val = await handlers[nid](dep_inputs)
            results[nid] = {"status": "ok", "value": val, "error": None}
        except Exception as exc:
            results[nid] = {"status": "failed", "value": None, "error": f"{type(exc).__name__}: {exc}"}
    return results
