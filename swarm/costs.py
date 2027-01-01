"""What the models cost, as far as it is known (`swarm/costs.py`).

Prices are USD per 1M tokens: (input, output, cached input). They come from OpenRouter's own list (swarm/catalog.py
keeps the last one), also for a model that is used directly at its maker. PRICES is for when there is no list yet.
A price nobody knows is None, never 0: such calls are counted as "price unknown".
"""

from __future__ import annotations

import re

from swarm import adapters, catalog

Rates = tuple[float, float, float]
FREE: Rates = (0.0, 0.0, 0.0)
PRICES: dict[str, Rates] = {
    "openai/gpt-4.1": (2.00, 8.00, 0.50),
    "openai/gpt-4.1-mini": (0.40, 1.60, 0.10),
    "openai/gpt-4.1-nano": (0.10, 0.40, 0.025),
    "openai/gpt-4o": (2.50, 10.00, 1.25),
    "openai/gpt-4o-mini": (0.15, 0.60, 0.075),
}
# a provider of ours -> how OpenRouter calls the maker
_MAKER = {"openai": "openai", "anthropic": "anthropic", "google": "google", "mistral": "mistralai", "deepseek": "deepseek", "zai": "z-ai"}


def _openrouter_ids(provider: str, model: str) -> list[str]:
    """What OpenRouter calls a model, also one that is used directly at its maker."""
    if provider == "openrouter":
        return [model]
    plain = re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2}|latest)$", "", model)              # without its date
    return [f"{_MAKER[provider]}/{m}" for m in dict.fromkeys((model, plain, re.sub(r"(?<=-\d)-(?=\d$)", ".", plain)))]     # 4-6 -> 4.6


def _split(name: str) -> tuple[str, str]:
    provider, colon, model = name.partition(":")
    return ("openrouter", name) if "/" in provider or not colon else (provider, model)      # an OpenRouter id may end in :free


def pricing_for(model_name: str) -> Rates | None:
    """The rates of a model, FREE for a free or local one, None if the price is not known."""
    name = (model_name or "").strip()
    if " via @" in name:                                # borrowed: the lender pays
        return FREE
    provider, model = _split(name)
    if provider == "test" or getattr(adapters.ADAPTERS.get(provider), "local", False) or name == "test" or model.endswith(":free") or model == "openrouter/free":
        return FREE
    if provider == "openrouter" or provider in _MAKER:
        ids = _openrouter_ids(provider, model)
    else:                                               # from the provider's own list, if it says so and it is always the same
        m = catalog.find(provider, model, fetch=False)
        return (m.input, m.output, m.input) if m and not m.note and m.input is not None and m.output is not None else None
    known = catalog.openrouter_prices()
    return next((known[i] for i in ids if i in known), None) or next((PRICES[i] for i in ids if i in PRICES), None)


def cache_write_rates(model_name: str) -> tuple[float, float]:
    """What a token costs that is put into the prompt cache, for the shortest time and for an hour. The plain price if nobody says."""
    rate = (pricing_for(model_name) or FREE)[0]
    provider, model = _split((model_name or "").strip())
    if not rate or not (provider == "openrouter" or provider in _MAKER):
        return rate, rate
    known = catalog.cache_write_prices()
    return next((known[i] for i in _openrouter_ids(provider, model) if i in known), (rate, rate))


def estimate_cost(
    model_name: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
) -> tuple[float, float]:
    """`(cost_usd, cache_saved_usd)` of one turn or model call. (0, 0) for an unknown price too: ask pricing_for."""
    in_rate, out_rate, cache_rate = pricing_for(model_name) or FREE
    cached = max(0, min(int(cached_tokens or 0), int(input_tokens or 0)))
    write = max(0, min(int(cache_write_tokens or 0), int(input_tokens or 0) - cached))
    hour = max(0, min(int(cache_write_1h_tokens or 0), write))
    uncached = max(0, int(input_tokens or 0) - cached - write)
    write_rate, hour_rate = cache_write_rates(model_name) if write else (0.0, 0.0)
    cost = (uncached * in_rate + cached * cache_rate + (write - hour) * write_rate + hour * hour_rate + max(0, int(output_tokens or 0)) * out_rate) / 1_000_000.0
    saved = (cached * max(0.0, in_rate - cache_rate)) / 1_000_000.0
    return round(cost, 6), round(saved, 6)


def money(amount: float) -> str:
    """"$0.0123". What is less than the last digit is not nothing."""
    return "<$0.0001" if 0 < amount < 0.0001 else f"${amount:,.4f}"


def spend(cost: float, unknown: int) -> str:
    """"$0.0123", and what is missing in it."""
    if not unknown:
        return money(cost)
    calls = f"{unknown} call{'s' if unknown != 1 else ''} with an unknown price"
    return f"{money(cost)} + {calls}" if cost else f"unknown ({calls})"
