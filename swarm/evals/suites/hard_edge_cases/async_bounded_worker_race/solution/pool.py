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
    if not isinstance(concurrency, int) or isinstance(concurrency, bool) or concurrency <= 0:
        raise ValueError("concurrency must be a positive integer")
    if timeout is not None and timeout <= 0:
        raise ValueError("timeout must be positive")
    if not jobs:
        return []

    sem = asyncio.Semaphore(concurrency)
    results: list[dict[str, Any] | None] = [None] * len(jobs)

    async def worker(idx: int, job: Callable[[], Awaitable[Any]]) -> None:
        async with sem:
            try:
                async with asyncio.timeout(timeout):
                    val = await job()
                results[idx] = {"ok": True, "value": val}
            except TimeoutError:
                results[idx] = {"ok": False, "error": "timeout"}
            except Exception as exc:
                results[idx] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    await asyncio.gather(*(worker(i, j) for i, j in enumerate(jobs)))
    return [r for r in results if r is not None]
