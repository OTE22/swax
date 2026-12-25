"""The prompt cache: what is asked of the provider, and what is shown of its answer."""

import asyncio
import json
from types import SimpleNamespace

import httpx2 as httpx
import pytest

from swarm import catalog, costs, prompt_cache
from swarm.harness import Harness
from swarm.resilience import PatientModel
from swarm.security.masking import Mask, MaskedModel


@pytest.fixture(autouse=True)
def nothing_chosen(monkeypatch):
    monkeypatch.delenv("SWAX_PROMPT_CACHE", raising=False)
    prompt_cache.configure("")
    yield
    prompt_cache.configure("")


def test_nothing_is_asked_until_the_user_chooses(monkeypatch):
    assert prompt_cache.settings() == {}
    prompt_cache.configure("1h")
    assert prompt_cache.settings() == {"cache": "1h"} and prompt_cache.settings(short=True) == {"cache": "5m"}
    with pytest.raises(ValueError):
        prompt_cache.configure("2h")
    prompt_cache.configure("")
    monkeypatch.setenv("SWAX_PROMPT_CACHE", "5m")
    assert prompt_cache.settings() == {"cache": "5m"}
    monkeypatch.setenv("SWAX_PROMPT_CACHE", "a week")
    assert prompt_cache.settings() == {}


def claude(usage, seen):
    """A real Anthropic model whose answers come from here."""
    from anthropic import AsyncAnthropic
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    def answer(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-4-6", "stop_reason": "end_turn",
                                         "stop_sequence": None, "content": [{"type": "text", "text": "hi"}], "usage": usage})
    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return AnthropicModel("claude-sonnet-4-6", provider=AnthropicProvider(anthropic_client=AsyncAnthropic(api_key="x", http_client=http)))


def asked(keep, usage):
    from pydantic_ai import Agent
    seen = []
    prompt_cache.configure(keep)
    model = MaskedModel(PatientModel(claude(usage, seen), lambda *a: None), Mask(lambda *a: None))
    cache = prompt_cache.settings()
    result = Agent(model, instructions="Be brief.").run_sync("hello", model_settings={"max_tokens": 50, **cache})
    return json.dumps(seen[0]), prompt_cache.report(model.wrapped, cache, result.usage, 100.0)


def test_claude_is_asked_and_its_answer_sets_the_time():
    hour = {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 2000,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 2000}}
    sent, said = asked("1h", hour)
    assert '"ttl": "1h"' in sent
    assert said == {"read": 0, "write": 2000, "began": 100.0, "seconds": 3600, "asked": "1h"}
    # asked for an hour, but the provider says it kept it for five minutes: that is what counts
    five = {**hour, "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 0}}
    assert (asked("1h", five))[1]["seconds"] == 300
    sent, said = asked("5m", {**hour, "cache_creation_input_tokens": 0, "cache_creation": None, "cache_read_input_tokens": 1500})
    assert "cache_control" in sent and '"1h"' not in sent and said["seconds"] == 300 and said["read"] == 1500


def test_no_countdown_without_a_cache_the_provider_confirmed():
    none = {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    assert (asked("1h", none))[1]["seconds"] is None                  # too short to be kept, for example
    sent, said = asked("", {**none, "cache_read_input_tokens": 900})
    assert "cache_control" not in sent and said["seconds"] is None and said["read"] == 900      # its own doing: nobody promised a time


def test_every_answer_of_a_turn_is_reported(tmp_path):
    from pydantic_ai.models.test import TestModel

    from swarm.workspace import Workspace
    seen = []
    prompt_cache.configure("5m")
    h = Harness(TestModel(call_tools=[], custom_output_text="ok"), workspace=Workspace(tmp_path), listener=lambda k, d: seen.append((k, d)), sandboxed=True)

    async def go():
        async with h:
            await h.turn("hello")
    asyncio.run(go())
    said = [d for k, d in seen if k == "cache"]
    assert len(said) == 1 and said[0]["seconds"] is None and said[0]["asked"] == "5m" and said[0]["began"] > 0


def test_putting_something_in_the_cache_costs_what_the_list_says(monkeypatch):
    monkeypatch.setattr(catalog, "openrouter_prices", lambda: {"anthropic/claude-sonnet-4.6": (3.0, 15.0, 0.3), "x/plain": (1.0, 1.0, 1.0)})
    monkeypatch.setattr(catalog, "cache_write_prices", lambda: {"anthropic/claude-sonnet-4.6": (3.75, 6.0)})
    million = {"input_tokens": 1_000_000}
    for name in ("anthropic/claude-sonnet-4.6", "anthropic:claude-sonnet-4-6"):
        assert costs.estimate_cost(name, **million, cache_write_tokens=1_000_000)[0] == 3.75
        assert costs.estimate_cost(name, **million, cache_write_tokens=1_000_000, cache_write_1h_tokens=1_000_000)[0] == 6.0
        assert costs.estimate_cost(name, **million, cached_tokens=500_000, cache_write_tokens=250_000)[0] == round(0.15 + 0.9375 + 0.75, 6)
    assert costs.estimate_cost("x/plain", **million, cache_write_tokens=1_000_000)[0] == 1.0
    assert costs.estimate_cost("a/b:free", **million, cache_write_tokens=1_000_000)[0] == 0.0


def test_write_prices_come_from_the_public_list(tmp_path, monkeypatch):
    listed = tmp_path / "list.json"
    models = [{"id": "a/one", "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003", "input_cache_write": "0.00000375",
                                          "input_cache_write_1h": "0.000006"}}, {"id": "a/two", "pricing": {"prompt": "0.000001", "completion": "0"}}]
    listed.write_text(json.dumps({"data": {"data": models}}), encoding="utf-8")
    monkeypatch.setattr(catalog, "_cache_file", lambda: listed)
    monkeypatch.setattr(catalog, "_prices", (0.0, {}))
    assert catalog.cache_write_prices() == {"a/one": (3.75, 6.0), "a/two": (1.0, 1.0)}


def test_a_broken_model_is_no_reason_to_stop():
    def broken(_):
        raise RuntimeError
    said = prompt_cache.report(SimpleNamespace(resolve_cache_retention=broken), {"cache": "1h"}, SimpleNamespace(cache_read_tokens=5), 1.0)
    assert said["seconds"] is None and said["read"] == 5
