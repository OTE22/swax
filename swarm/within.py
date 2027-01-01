"""Waiting with a time limit, without losing a stop."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

T = TypeVar("T")


async def within(awaitable: Awaitable[T], timeout: float) -> T:
    """The result, or TimeoutError. In Python 3.11 asyncio.wait_for forgets a cancel that comes in the same moment as the
    result: the user presses Stop and the work goes on. From 3.12 on it works like this."""
    async with asyncio.timeout(timeout):
        return await awaitable


async def end_server(server: asyncio.Server, writers: set[asyncio.StreamWriter]) -> None:
    """Close it now. Python waits for every connection that is open, also for one that says nothing."""
    server.close()
    for w in list(writers):
        w.transport.abort()
    try:
        await within(server.wait_closed(), 2)
    except TimeoutError:
        pass


def aside(fn: Callable[..., T], *args: Any) -> asyncio.Future[T]:
    """`asyncio.to_thread` for work nobody has to wait for, such as a download: closing swax does not wait for it either."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()
    context = contextvars.copy_context()

    def tell(set_it: Callable[[Any], None], what: Any) -> None:
        if not future.done():
            set_it(what)

    def work() -> None:
        try:
            done = (future.set_result, context.run(fn, *args))
        except Exception as exc:
            done = (future.set_exception, exc)
        try:
            loop.call_soon_threadsafe(tell, *done)
        except RuntimeError:                        # swax was closed meanwhile
            pass
    threading.Thread(target=work, daemon=True, name=f"aside-{getattr(fn, '__name__', 'work')}").start()
    return future
