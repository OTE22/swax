"""Model cost & prompt-cache savings estimator (`swarm/costs.py`).

Tracks estimated USD spend and cache savings per model call (rolled up across main + subagents).
Prices are USD per 1M tokens (input, output, cached_read). Free/local models report $0.00.
"""

from __future__ import annotations

# (input_per_1m, output_per_1m, cached_read_per_1m)
MODEL_PRICING: list[tuple[str, tuple[float, float, float]]] = [
    (":free",           (0.0,   0.0,   0.0)),
    ("ollama:",         (0.0,   0.0,   0.0)),
    ("nemotron",        (0.0,   0.0,   0.0)),
    ("test",            (0.0,   0.0,   0.0)),
    ("gpt-4.1-mini",    (0.40,  1.60,  0.10)),
    ("gpt-4.1-nano",    (0.10,  0.40,  0.025)),
    ("gpt-4.1",         (2.00,  8.00,  0.50)),
    ("gpt-4o-mini",     (0.15,  0.60,  0.075)),
    ("gpt-4o",          (2.50, 10.00,  1.25)),
    ("claude-3-5-haiku",(0.80,  4.00,  0.08)),
    ("claude-haiku",    (0.80,  4.00,  0.08)),
    ("claude-sonnet",   (3.00, 15.00,  0.30)),
    ("claude-opus",     (15.0, 75.00,  1.50)),
    ("gemini-2.5-flash",(0.15,  0.60,  0.0375)),
    ("gemini-2.5-pro",  (1.25, 10.00,  0.3125)),
    ("deepseek",        (0.27,  1.10,  0.07)),
]


def pricing_for(model_name: str) -> tuple[float, float, float]:
    m = (model_name or "").strip().lower()
    if " via @" in m:           # borrowed: the lender pays
        return (0.0, 0.0, 0.0)
    for token, rates in MODEL_PRICING:
        if token in m:
            return rates
    return (0.0, 0.0, 0.0)


def estimate_cost(
    model_name: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
) -> tuple[float, float]:
    """Return `(cost_usd, cache_saved_usd)` for one turn or model call."""
    in_rate, out_rate, cache_rate = pricing_for(model_name)
    if in_rate == 0.0 and out_rate == 0.0:
        return 0.0, 0.0
    cached = max(0, min(int(cached_tokens or 0), int(input_tokens or 0)))
    uncached = max(0, int(input_tokens or 0) - cached)
    cost = (uncached * in_rate + cached * cache_rate + max(0, int(output_tokens or 0)) * out_rate) / 1_000_000.0
    saved = (cached * max(0.0, in_rate - cache_rate)) / 1_000_000.0
    return round(cost, 6), round(saved, 6)
