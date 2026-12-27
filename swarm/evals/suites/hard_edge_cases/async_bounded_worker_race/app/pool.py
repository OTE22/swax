"""Bounded async job runner."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any


async def run_all(
    jobs: list[Callable[[], Awaitable[Any]]],
    *,
    concurrency: int = 2,
    timeout: float = 0.5,
) -> list[dict[str, Any]]:
    """Run async callables with bounded concurrency and per-job timeout.

    Must return a list in the EXACT input order, where each item is either:
      {"ok": True, "value": <result>}
      {"ok": False, "error": "timeout" | "<ExcType>: <msg>"}
    """
    results: list[dict[str, Any]] = []

    async def worker(job: Callable[[], Awaitable[Any]]) -> None:
        try:
            val = await job()
            results.append({"ok": True, "value": val})
        except Exception as exc:
            results.append({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    await asyncio.gather(*(worker(j) for j in jobs))
    return results
