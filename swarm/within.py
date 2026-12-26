"""Waiting with a time limit, without losing a stop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def within(awaitable: Awaitable[T], timeout: float) -> T:
    """The result, or TimeoutError. In Python 3.11 asyncio.wait_for forgets a cancel that comes in the same moment as the
    result: the user presses Stop and the work goes on. From 3.12 on it works like this."""
    async with asyncio.timeout(timeout):
        return await awaitable
