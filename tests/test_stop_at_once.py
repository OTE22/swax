"""Stop in the first moments of a turn: before the model is asked there was no run to cancel, and the turn went on."""

import asyncio
import time

import pytest
from pydantic_ai.models.function import FunctionModel

from swarm import catalog
from swarm.hub import Hub


@pytest.fixture
def asked():
    return []


def model(asked):
    async def stream(messages, info):
        asked.append(len(messages))
        yield "I went on"
    return FunctionModel(stream_function=stream)


async def _session(tmp_path, asked, seen):
    hub = Hub()
    hub.events.subscribe(lambda e: seen.append(e.kind))
    return hub, await hub.spawn("main", model(asked), root=str(tmp_path))


@pytest.mark.parametrize("wait", [0, 0.3])
def test_a_stop_right_after_the_prompt_stops_it(tmp_path, monkeypatch, asked, wait):
    monkeypatch.setattr(catalog, "fetch_window", lambda spec: time.sleep(1))
    seen: list[str] = []

    async def go():
        hub, _ = await _session(tmp_path, asked, seen)
        turn = asyncio.wrap_future(hub.send("main", "prompt", "do something long"))
        if wait:
            await asyncio.sleep(wait)
        assert await asyncio.wrap_future(hub.send("main", "stop")) is True
        assert await asyncio.wait_for(turn, 20) is None
        assert asked == [] and "stopped" in seen and "done" not in seen
        # the next one is a turn like every other
        assert await asyncio.wait_for(asyncio.wrap_future(hub.send("main", "prompt", "and now?")), 20) == "I went on"
        await hub.close()
    asyncio.run(go())


def test_a_stop_while_nothing_runs_does_not_stop_the_next_turn(tmp_path, asked):
    async def go():
        hub, s = await _session(tmp_path, asked, [])
        assert await asyncio.wrap_future(hub.send("main", "stop")) is False
        s.harness.stop()                            # as the editor calls it
        assert await asyncio.wait_for(asyncio.wrap_future(hub.send("main", "prompt", "hi")), 20) == "I went on"
        assert s.harness.stop() is False
        assert await asyncio.wait_for(asyncio.wrap_future(hub.send("main", "prompt", "again")), 20) == "I went on"
        await hub.close()
    asyncio.run(go())
