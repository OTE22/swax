"""A stop is never lost, whatever Python runs swax (3.11's asyncio.wait_for loses some)."""

import asyncio
import re
from pathlib import Path

import pytest

import swarm
from swarm.within import within


def test_a_stop_in_the_same_moment_as_the_result_counts():
    async def run():
        result = asyncio.get_running_loop().create_future()

        async def work():
            await within(result, 5)
            return "went on"
        task = asyncio.create_task(work())
        await asyncio.sleep(0.01)
        result.set_result(1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())


def test_result_error_and_limit():
    async def give(value):
        await asyncio.sleep(0)
        if isinstance(value, Exception):
            raise value
        return value

    async def run():
        assert await within(give(7), 5) == 7
        with pytest.raises(KeyError):
            await within(give(KeyError("x")), 5)
        never = asyncio.get_running_loop().create_future()
        with pytest.raises(asyncio.TimeoutError):
            await within(never, timeout=0.01)
        assert never.cancelled()
    asyncio.run(run())


def test_nobody_waits_the_old_way():
    files = Path(swarm.__file__).parent.rglob("*.py")
    assert [f.name for f in files if re.search(r"asyncio\.wait_for\(", f.read_text(encoding="utf-8"))] == []
