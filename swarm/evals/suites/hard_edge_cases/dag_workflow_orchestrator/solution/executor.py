"""Async DAG workflow executor with bounded parallelism, retries, timeouts, failure skipping, and caching."""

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
    """Execute a DAG of async nodes respecting dependencies, concurrency, retries, timeouts, and caching."""
    if not isinstance(max_workers, int) or isinstance(max_workers, bool) or max_workers <= 0:
        raise ValueError("max_workers must be a positive integer")
    if not nodes:
        return {}

    order = topo_order(nodes)  # validates missing deps and cycles upfront
    sem = asyncio.Semaphore(max_workers)
    done_events = {nid: asyncio.Event() for nid in order}
    results: dict[str, dict[str, Any]] = {}

    async def run_node(nid: str) -> None:
        node = nodes[nid]
        try:
            for dep in node.deps:
                await done_events[dep].wait()

            failed_deps = [d for d in node.deps if results[d]["status"] != "ok"]
            if failed_deps:
                results[nid] = {
                    "status": "skipped",
                    "value": None,
                    "error": f"upstream failed/skipped: {', '.join(failed_deps)}",
                }
                return

            dep_inputs = {d: results[d]["value"] for d in node.deps}
            if cache is not None:
                hit, cached_val = cache.get(nid, dep_inputs)
                if hit:
                    results[nid] = {"status": "ok", "value": cached_val, "error": None}
                    return

            async with sem:
                last_err = ""
                attempts = max(0, int(node.retries)) + 1
                for _ in range(attempts):
                    try:
                        async with asyncio.timeout(node.timeout):
                            val = await handlers[nid](dep_inputs)
                        if cache is not None:
                            cache.set(nid, dep_inputs, val)
                        results[nid] = {"status": "ok", "value": val, "error": None}
                        return
                    except TimeoutError:
                        last_err = "timeout"
                    except Exception as exc:
                        last_err = f"{type(exc).__name__}: {exc}"
                results[nid] = {"status": "failed", "value": None, "error": last_err}
        finally:
            done_events[nid].set()

    await asyncio.gather(*(run_node(nid) for nid in order))
    return results
