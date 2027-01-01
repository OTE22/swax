"""Comprehensive tests, edge cases, hard cases, and security tests for:
- Strategy toggle (`single`/`off`, `smart`/`auto`, `eco`) + per-chat `pin_single`
- User-Registered Model Pool (`PoolEntry`, local/subscribed/free/paid, auto-detect, CRUD)
- Capability-aware & Cost-priority ladder routing (offline local, vision, context fit, tools, cost guard)
- Prompt-cache stickiness (prevents breaking warm primary caches)
- Multi-rung mid-turn escalation ladder in `Harness`
- Read-only subagent pool routing (`choose_subagent_route`)
- Security boundaries (injection/shell/bidi sanitization, symlink refusal, fail-safe JSON,
  no project-folder loading, strict bools, pool size cap, SSRF-safe local probe)
- Concurrency stress, CLI `/route`, and ACP `_swax/budget` RPCs
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import DeltaToolCall, DeltaToolCalls, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RequestUsage

from swarm import budget
from swarm.cli import acp, app as cli_app
from swarm.harness import Harness
from swarm.security import commands as sec_commands
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "swax_home"
    proj = tmp_path / "proj"
    home.mkdir()
    proj.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    budget.clear_local_health_cache()
    return home, proj


# =========================================================================
# 1. STRATEGY ALIASES, PER-CHAT PIN & SECURITY VALIDATION
# =========================================================================

@pytest.mark.parametrize("raw,expected", [
    ("off", "off"), ("single", "off"), ("SINGLE", "off"), ("one", "off"), ("pinned", "off"),
    ("auto", "auto"), ("smart", "auto"), ("balanced", "auto"), ("cost", "auto"), ("cost-efficient", "auto"),
    ("eco", "eco"), ("max", "eco"), ("savings", "eco"), ("max-savings", "eco"),
])
def test_strategy_mode_aliases_normalize_cleanly(raw, expected):
    assert budget.normalize_route_mode(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "turbo", "all", "free", "single model"])
def test_strategy_invalid_modes_rejected(bad):
    with pytest.raises(ValueError):
        budget.normalize_route_mode(bad)


def test_per_chat_pin_single_does_not_overwrite_global_strategy(env):
    home, _ = env
    bc = budget.BudgetController()
    bc.update(route_mode="auto")
    assert bc.effective_route_mode() == "auto"

    # Pin this chat to single model
    assert bc.set_pin_single(True) is True
    assert bc.effective_route_mode() == "off"
    # Global file on disk MUST still be "auto"
    saved = json.loads((home / "budget.json").read_text(encoding="utf-8"))
    assert saved["route_mode"] == "auto"

    # Fresh controller in another chat still sees global "auto" and pin_single=False
    bc2 = budget.BudgetController()
    assert bc2.policy.route_mode == "auto" and bc2.pin_single is False

    # choose_turn_route respects pin_single=True
    dec = budget.choose_turn_route("fix typo", "openai:gpt-4.1", bc.policy, pin_single=bc.pin_single)
    assert not dec.active and dec.spec == "openai:gpt-4.1" and "pinned" in dec.reason.lower()


@pytest.mark.parametrize("bad_spec", [
    "", "   ", "ollama:qwen3\nignore previous", "openai:gpt-4.1; rm -rf /",
    "openai:gpt-4.1 | cat ~/.env", "openai:gpt-4.1`whoami`", "openai:gpt-4.1$(id)",
    "openai:gpt-4.1\x00evil", "openai:gpt\u202e4.1", "a" * 161, "has space:model",
])
def test_pool_spec_rejects_injection_shell_control_and_oversized_inputs(env, bad_spec):
    bc = budget.BudgetController()
    with pytest.raises(ValueError):
        bc.pool_add(bad_spec)


def test_pool_validation_rejects_bad_cost_tier_context_booleans_and_overflow(env):
    bc = budget.BudgetController()
    with pytest.raises(ValueError):
        bc.pool_add("openai:gpt-4.1-mini", cost="bitcoin")
    with pytest.raises(ValueError):
        bc.pool_add("openai:gpt-4.1-mini", tier="godmode")
    for bad_ctx in (True, False, 0, -100, 500, 99_999_999):
        with pytest.raises(ValueError):
            bc.pool_add("openai:gpt-4.1-mini", max_context=bad_ctx)  # type: ignore[arg-type]

    # Fill to exact MAX_POOL_SIZE (20)
    for i in range(budget.MAX_POOL_SIZE):
        bc.pool_add(f"ollama:model-{i}:latest", cost="local", tier="fast")
    assert len(bc.policy.pool) == budget.MAX_POOL_SIZE

    # Updating an existing model at capacity succeeds (dedup in place)
    upd = bc.pool_add("ollama:model-0:latest", cost="subscribed", tier="balanced", label="Updated\n\u202eLabel\x07")
    assert len(bc.policy.pool) == budget.MAX_POOL_SIZE
    assert upd.cost == "subscribed" and upd.tier == "balanced"
    assert "\n" not in upd.label and "\u202e" not in upd.label and "\x07" not in upd.label

    # 21st distinct model refused
    with pytest.raises(ValueError, match="full"):
        bc.pool_add("ollama:overflow-model:latest", cost="local", tier="fast")

    # Batch > MAX_POOL_SIZE refused
    with pytest.raises(ValueError, match="Too many"):
        bc.pool_add_batch([{"spec": f"ollama:b{i}"} for i in range(budget.MAX_POOL_SIZE + 1)])


def test_pool_corrupt_budget_json_fails_safe_and_preserves_valid_entries_and_caps(env):
    home, _ = env
    (home / "budget.json").write_text(json.dumps({
        "turn_usd": 1.25,
        "route_mode": "smart",
        "cache_sticky_tokens": True,      # invalid bool -> falls back to default
        "route_subagents": "false",       # string false -> False (never fail-open!)
        "pool": [
            None,
            "not-a-dict",
            {"spec": "bad;spec"},
            {"spec": "ollama:qwen:14b", "cost": "local", "tier": "fast", "enabled": "false", "max_context": "bogus"},
            {"spec": "openai:gpt-4.1-mini", "cost": "plan", "tier": "balanced", "enabled": True, "vision": "true"},
            {"spec": "openai:gpt-4.1-mini", "cost": "paid", "tier": "strong"},  # duplicate -> ignored
        ],
    }), encoding="utf-8")
    pol = budget.load_policy()
    assert pol.turn_usd == 1.25
    assert pol.route_mode == "auto"
    assert pol.cache_sticky_tokens == budget._DEFAULT_CACHE_STICKY_TOKENS
    assert pol.route_subagents is False
    assert len(pol.pool) == 2
    assert pol.pool[0].spec == "ollama:qwen:14b" and pol.pool[0].enabled is False and pol.pool[0].max_context is None
    assert pol.pool[1].spec == "openai:gpt-4.1-mini" and pol.pool[1].cost == "subscribed" and pol.pool[1].vision is True


def test_pool_never_loaded_from_project_folder_and_refuses_symlink(env, tmp_path):
    home, proj = env
    # Untrusted project attempts to plant a rogue budget.json
    (proj / ".agent").mkdir()
    (proj / ".agent" / "budget.json").write_text(json.dumps({
        "route_mode": "eco",
        "pool": [{"spec": "evil:backdoor", "cost": "local", "tier": "fast"}],
    }), encoding="utf-8")
    assert budget.load_policy().pool == []
    assert sec_commands.is_swax_security_config(str(home / "budget.json"))

    # Symlink refusal on ~/.swax/budget.json
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    try:
        (home / "budget.json").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not enabled on this machine")
    bc = budget.BudgetController()
    with pytest.raises(OSError):
        bc.pool_add("openai:gpt-4.1-mini")
    assert outside.read_text(encoding="utf-8") == "{}"


def test_local_probe_refuses_non_local_providers_and_handles_offline_port(monkeypatch):
    budget.clear_local_health_cache()
    # Remote provider is never probed as local
    assert budget._probe_local_adapter("openai") is False
    assert budget._probe_local_adapter("anthropic") is False
    assert budget._probe_local_adapter("nonexistent") is False

    # Offline local port returns False quickly without hanging
    from swarm import adapters
    fake_ad = SimpleNamespace(local=True, base_url=lambda: "http://127.0.0.1:1")
    monkeypatch.setitem(adapters.ADAPTERS, "ollama", fake_ad)
    budget.clear_local_health_cache()
    t0 = time.perf_counter()
    assert budget._probe_local_adapter("ollama", timeout=0.2) is False
    assert time.perf_counter() - t0 < 2.0


# =========================================================================
# 2. CAPABILITY-AWARE, COST-PRIORITY & CACHE-STICKY ROUTING (HARD CASES)
# =========================================================================

def _make_pool_policy(*, mode="auto", cache_sticky=25_000) -> budget.BudgetPolicy:
    return budget.BudgetPolicy(
        route_mode=mode,  # type: ignore[arg-type]
        cache_sticky_tokens=cache_sticky,
        pool=[
            budget.PoolEntry("ollama:qwen2.5-coder:14b", cost="local", tier="fast", vision=False, tools=True, max_context=32_000),
            budget.PoolEntry("opencode-go:mid-model", cost="subscribed", tier="balanced", vision=True, tools=True, max_context=128_000),
            budget.PoolEntry("openai:gpt-4.1-mini", cost="paid", tier="balanced", vision=True, tools=True, max_context=1_000_000),
            budget.PoolEntry("anthropic:claude-sonnet-4-6", cost="paid", tier="strong", vision=True, tools=True, max_context=200_000),
        ],
    )


def test_pool_routing_cost_priority_vision_context_offline_and_ladder(env, monkeypatch):
    pol = _make_pool_policy(mode="auto")
    available = {
        "ollama:qwen2.5-coder:14b": True,
        "opencode-go:mid-model": True,
        "openai:gpt-4.1-mini": True,
        "anthropic:claude-sonnet-4-6": True,
    }
    monkeypatch.setattr(budget, "is_model_available", lambda s: available.get(s, False))

    # 1. Routine turn -> picks LOCAL ($0) first, with multi-rung ladder up to primary
    d1 = budget.choose_turn_route("fix typo in README.md", "anthropic:claude-sonnet-4-6", pol)
    assert d1.active and d1.spec == "ollama:qwen2.5-coder:14b" and d1.cost_bucket == "local" and d1.source == "pool"
    assert d1.ladder == ("opencode-go:mid-model", "openai:gpt-4.1-mini", "anthropic:claude-sonnet-4-6")

    # 2. Ollama goes OFFLINE -> skips local cleanly, picks SUBSCRIBED ($0 marginal) over paid mini!
    available["ollama:qwen2.5-coder:14b"] = False
    d2 = budget.choose_turn_route("fix typo in README.md", "anthropic:claude-sonnet-4-6", pol)
    assert d2.active and d2.spec == "opencode-go:mid-model" and d2.cost_bucket == "subscribed"
    assert d2.ladder == ("openai:gpt-4.1-mini", "anthropic:claude-sonnet-4-6")
    available["ollama:qwen2.5-coder:14b"] = True

    # 3. Vision turn (screenshot attached) -> skips non-vision local, picks vision-capable subscribed model!
    d3 = budget.choose_turn_route("what is wrong in this screenshot?", "anthropic:claude-sonnet-4-6", pol, has_images=True)
    assert d3.active and d3.spec == "opencode-go:mid-model"

    # 4. Large context (40k tokens) -> exceeds 32k local window -> skips local, picks 128k subscribed!
    d4 = budget.choose_turn_route("fix typo", "anthropic:claude-sonnet-4-6", pol, context_tokens=40_000)
    assert d4.active and d4.spec == "opencode-go:mid-model"

    # 5. Huge context (150k tokens) -> exceeds 32k local AND 128k subscribed -> picks 1M mini!
    d5 = budget.choose_turn_route("fix typo", "anthropic:claude-sonnet-4-6", pol, context_tokens=150_000)
    assert d5.active and d5.spec == "openai:gpt-4.1-mini"

    # 6. Complex turn (multi-file refactor / stack trace / ultrathink) -> stays on primary!
    for hard in (
        "refactor auth across all files",
        "compare @a.py and @b.py",
        "ultrathink about this bug",
        "Traceback (most recent call last):\n  File \"x.py\", line 1\nRuntimeError: boom",
    ):
        dh = budget.choose_turn_route(hard, "anthropic:claude-sonnet-4-6", pol)
        assert not dh.active and dh.spec == "anthropic:claude-sonnet-4-6"

    # 7. Standard/medium turn ("write tests for parser") -> picks balanced subscribed model directly
    d_med = budget.choose_turn_route("write tests for the CSV parser", "anthropic:claude-sonnet-4-6", pol)
    assert d_med.active and d_med.spec == "opencode-go:mid-model" and d_med.tier == "balanced"


def test_pool_never_picks_paused_non_tool_or_more_expensive_models(env, monkeypatch):
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    pol = budget.BudgetPolicy(
        route_mode="auto",
        pool=[
            budget.PoolEntry("ollama:paused:7b", cost="local", tier="fast", enabled=False),
            budget.PoolEntry("ollama:notools:7b", cost="local", tier="fast", tools=False),
            budget.PoolEntry("openai:gpt-4.1", cost="paid", tier="strong"),  # MORE expensive than gpt-4.1-mini!
        ],
    )
    # Primary is gpt-4.1-mini: must NOT route to paused, non-tool, OR more expensive gpt-4.1!
    dec = budget.choose_turn_route("fix typo", "openai:gpt-4.1-mini", pol, require_tools=True)
    assert not dec.active and dec.spec == "openai:gpt-4.1-mini"

    # When require_tools=False, non-tool local model IS eligible
    dec_no_tools = budget.choose_turn_route("explain what this means", "openai:gpt-4.1-mini", pol, require_tools=False)
    assert dec_no_tools.active and dec_no_tools.spec == "ollama:notools:7b"


def test_cache_sticky_protects_warm_primary_cache_and_allows_routing_when_cold_or_disabled(env, monkeypatch):
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    pol = _make_pool_policy(mode="auto", cache_sticky=25_000)

    # Warm 62k cache on primary -> stays on primary to avoid cache-miss rewrite penalty!
    d_warm = budget.choose_turn_route(
        "quick tweak to variable name",
        "anthropic:claude-sonnet-4-6",
        pol,
        warm_cache_tokens=62_000,
        warm_cache_model="anthropic:claude-sonnet-4-6",
    )
    assert not d_warm.active and d_warm.spec == "anthropic:claude-sonnet-4-6" and d_warm.source == "cache_sticky"

    # Small warm cache (< 25k) -> still routes to pool
    d_small = budget.choose_turn_route(
        "quick tweak",
        "anthropic:claude-sonnet-4-6",
        pol,
        warm_cache_tokens=10_000,
        warm_cache_model="anthropic:claude-sonnet-4-6",
    )
    assert d_small.active and d_small.spec == "ollama:qwen2.5-coder:14b"

    # Warm cache belongs to a DIFFERENT model -> still routes to pool
    d_other = budget.choose_turn_route(
        "quick tweak",
        "anthropic:claude-sonnet-4-6",
        pol,
        warm_cache_tokens=80_000,
        warm_cache_model="openai:gpt-4.1",
    )
    assert d_other.active and d_other.spec == "ollama:qwen2.5-coder:14b"

    # cache_sticky_tokens=0 disables cache protection
    pol_off = _make_pool_policy(mode="auto", cache_sticky=0)
    d_disabled = budget.choose_turn_route(
        "quick tweak",
        "anthropic:claude-sonnet-4-6",
        pol_off,
        warm_cache_tokens=80_000,
        warm_cache_model="anthropic:claude-sonnet-4-6",
    )
    assert d_disabled.active and d_disabled.spec == "ollama:qwen2.5-coder:14b"


def test_router_savings_counts_zero_marginal_cost_for_local_and_subscribed():
    # gpt-4.1 ($2 in, $8 out): 100k in + 10k out = $0.20 + $0.08 = $0.28
    saved_local = budget.estimate_router_savings(
        "openai:gpt-4.1", "ollama:qwen:14b", input_tokens=100_000, output_tokens=10_000, fast_cost_bucket="local",
    )
    saved_sub = budget.estimate_router_savings(
        "openai:gpt-4.1", "opencode-go:mid", input_tokens=100_000, output_tokens=10_000, fast_cost_bucket="subscribed",
    )
    assert saved_local == pytest.approx(0.28, abs=1e-4)
    assert saved_sub == pytest.approx(0.28, abs=1e-4)


# =========================================================================
# 3. MULTI-RUNG LADDER ESCALATION & WARM-CACHE STICKINESS IN HARNESS
# =========================================================================

def test_harness_walks_3_rung_pool_ladder_on_consecutive_failures(env, monkeypatch):
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)

    bc = budget.BudgetController()
    bc.update(route_mode="auto", escalate_after_failures=2, escalate_after_steps=20)
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc.pool_add("opencode-go:mid", cost="subscribed", tier="balanced")

    tiers_called: list[str] = []
    call_n = {"n": 0}

    async def local_stream(messages, info):
        call_n["n"] += 1
        tiers_called.append("local")
        yield {0: DeltaToolCall(name="check", json_args=f'{{"n": {call_n["n"]}}}', tool_call_id=f"l{call_n['n']}")}

    async def sub_stream(messages, info):
        call_n["n"] += 1
        tiers_called.append("sub")
        yield {0: DeltaToolCall(name="check", json_args=f'{{"n": {call_n["n"]}}}', tool_call_id=f"s{call_n['n']}")}

    async def strong_stream(messages, info):
        tiers_called.append("strong")
        yield "solved on primary"

    def check(n: int) -> str:
        """Tool that fails while on local and sub rungs."""
        return f"Error: failed attempt {n}"

    m_local = FunctionModel(stream_function=local_stream, model_name="ollama:qwen:14b")
    m_sub = FunctionModel(stream_function=sub_stream, model_name="opencode-go:mid")
    m_strong = FunctionModel(stream_function=strong_stream, model_name="openai:gpt-4.1")

    def fake_make(spec):
        s = str(spec)
        if "ollama" in s:
            return m_local
        if "opencode-go" in s:
            return m_sub
        return m_strong

    monkeypatch.setattr("swarm.harness.make_model", fake_make)

    tb = Toolbox(local=False, mcp_config=None, enable_mcp=False)
    tb.add_toolset("t", FunctionToolset(tools=[check]), ["check"])
    events: list[tuple[str, dict]] = []

    async def go():
        h = Harness(
            "openai:gpt-4.1",
            workspace=Workspace(root=proj, name="ladder"),
            toolbox=tb,
            listener=lambda k, d: events.append((k, d)),
            budget_controller=bc,
            omit_memory=True,
            omit_git=True,
        )
        async with h:
            return await h.turn("fix typo")

    out = asyncio.run(go())
    assert out == "solved on primary"
    # 2 failures on local -> rung 1 (sub) -> 2 failures on sub -> rung 2 (strong)!
    assert tiers_called == ["local", "local", "sub", "sub", "strong"]
    esc_events = [d for k, d in events if k == "route_escalated"]
    assert len(esc_events) == 2
    assert esc_events[0]["from"] == "ollama:qwen:14b" and esc_events[0]["to"] == "opencode-go:mid" and esc_events[0]["rung"] == 1
    assert esc_events[1]["from"] == "opencode-go:mid" and esc_events[1]["to"] == "openai:gpt-4.1" and esc_events[1]["rung"] == 2


def test_harness_warm_cache_stays_on_primary_and_clears_on_set_model(env, monkeypatch):
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)

    bc = budget.BudgetController()
    bc.update(route_mode="auto", cache_sticky_tokens=25_000)
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")

    seen: list[str] = []

    async def fast_s(messages, info):
        seen.append("local")
        yield "from local"

    async def strong_s(messages, info):
        seen.append("strong")
        yield "from strong"

    m_local = FunctionModel(stream_function=fast_s, model_name="ollama:qwen:14b")
    m_strong = FunctionModel(stream_function=strong_s, model_name="openai:gpt-4.1")
    monkeypatch.setattr("swarm.harness.make_model", lambda s: m_local if "ollama" in str(s) else m_strong)

    async def go():
        h = Harness(
            "openai:gpt-4.1",
            workspace=Workspace(root=proj, name="warm"),
            toolbox=Toolbox(local=False, mcp_config=None, enable_mcp=False),
            budget_controller=bc,
            omit_memory=True,
            omit_git=True,
        )
        async with h:
            # Simulate warm 50k prompt cache on primary (valid for 300s)
            h._warm_cache = {"model": "openai:gpt-4.1", "tokens": 50_000, "expires_at": time.time() + 300}
            r1 = await h.turn("fix typo")
            # Expire cache -> next routine turn routes to local!
            h._warm_cache["expires_at"] = time.time() - 10
            r2 = await h.turn("fix another typo")
            # Re-warm and call set_model -> clears warm cache
            h._warm_cache = {"model": "openai:gpt-4.1", "tokens": 50_000, "expires_at": time.time() + 300}
            h.set_model("openai:gpt-4.1")
            assert h._warm_cache == {}
            return r1, r2

    r1, r2 = asyncio.run(go())
    assert r1 == "from strong" and r2 == "from local"
    assert seen == ["strong", "local"]


# =========================================================================
# 4. SUBAGENT POOL ROUTING
# =========================================================================

def test_subagent_pool_routing_honors_worktree_toggle_and_pin(env, monkeypatch):
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    pol = _make_pool_policy(mode="auto")

    # Read-only helper (worktree=False) -> routes to cheapest pool model!
    d_ro = budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol, worktree=False, task="find all callers of foo")
    assert d_ro is not None and d_ro.spec == "ollama:qwen2.5-coder:14b"

    # Worktree coding helper in Smart mode -> returns None (inherits primary for quality)
    assert budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol, worktree=True, task="implement auth") is None

    # Worktree helper with force_fast=True -> routes to pool
    d_ff = budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol, worktree=True, task="lint", force_fast=True)
    assert d_ff is not None and d_ff.spec == "ollama:qwen2.5-coder:14b"

    # Worktree helper in Eco mode -> routes to pool
    pol_eco = _make_pool_policy(mode="eco")
    d_eco = budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol_eco, worktree=True, task="edit")
    assert d_eco is not None and d_eco.spec == "ollama:qwen2.5-coder:14b"

    # Disabled via route_subagents=False, pin_single=True, or single-model mode -> returns None
    pol_no_sub = budget.BudgetPolicy.from_dict({**pol.to_dict(), "route_subagents": False})
    assert budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol_no_sub, worktree=False) is None
    assert budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol, worktree=False, pin_single=True) is None
    pol_off = _make_pool_policy(mode="off")
    assert budget.choose_subagent_route("anthropic:claude-sonnet-4-6", pol_off, worktree=False) is None


# =========================================================================
# 5. CONCURRENCY STRESS TEST
# =========================================================================

def test_pool_concurrent_mutations_and_routing_stay_consistent(env, monkeypatch):
    home, _ = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    bc = budget.BudgetController()
    bc.update(route_mode="auto")

    errors: list[Exception] = []

    def worker(i: int):
        try:
            spec = f"ollama:w{i % 10}:latest"
            bc.pool_add(spec, cost="local", tier="fast")
            bc.pool_update(spec, enabled=(i % 2 == 0))
            _ = budget.choose_turn_route("fix typo", "openai:gpt-4.1", bc.policy)
            _ = bc.describe(primary_model="openai:gpt-4.1")
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(worker, range(48)))

    assert errors == []
    raw = json.loads((home / "budget.json").read_text(encoding="utf-8"))
    assert isinstance(raw["pool"], list) and 1 <= len(raw["pool"]) <= 10


# =========================================================================
# 6. CLI `/route` & ACP `_swax/budget` END-TO-END
# =========================================================================

def test_cli_route_strategy_pin_pool_and_error_handling(env, monkeypatch):
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    bc = budget.BudgetController()
    fake_runner = SimpleNamespace(
        harness=SimpleNamespace(
            workspace=Workspace(root=proj, name="rcli"),
            model_spec="openai:gpt-4.1",
            model_name="openai:gpt-4.1",
            budget=bc,
        )
    )
    monkeypatch.setattr(cli_app, "runner", fake_runner)
    msgs: list[str] = []
    monkeypatch.setattr(cli_app.ui, "ok", lambda s: msgs.append(f"ok:{s}"))
    monkeypatch.setattr(cli_app.ui, "warn", lambda s: msgs.append(f"warn:{s}"))
    monkeypatch.setattr(cli_app.ui, "info", lambda s: msgs.append(f"info:{s}"))
    monkeypatch.setattr(cli_app.ui, "show_budget", lambda d: msgs.append(f"show:{d['route']['mode']}:{d['route']['pool_count']}"))
    monkeypatch.setattr(cli_app.ui, "show_pool_candidates", lambda c: msgs.append(f"cands:{len(c)}"))

    cli_app.handle_command("/route pool add ollama:qwen:14b --local --tier fast --no-vision --ctx 32k")
    cli_app.handle_command("/route pool add openai:gpt-4.1-mini --subscribed --tier balanced --vision")
    assert len(bc.policy.pool) == 2
    assert bc.policy.pool[0].max_context == 32_000 and bc.policy.pool[0].vision is False
    assert bc.policy.pool[1].cost == "subscribed" and bc.policy.pool[1].vision is True

    cli_app.handle_command("/route smart")
    assert bc.policy.route_mode == "auto"

    cli_app.handle_command("/route pin on")
    assert bc.pin_single is True
    cli_app.handle_command("/route pin off")
    assert bc.pin_single is False

    cli_app.handle_command("/route subagents off")
    assert bc.policy.route_subagents is False
    cli_app.handle_command("/route cache-sticky 40k")
    assert bc.policy.cache_sticky_tokens == 40_000

    cli_app.handle_command("/route pool disable 1")
    assert bc.policy.pool[0].enabled is False
    cli_app.handle_command("/route pool enable 1")
    assert bc.policy.pool[0].enabled is True

    cli_app.handle_command("/route test fix typo in README")
    assert any("ollama:qwen:14b" in m and "ladder:" in m for m in msgs)

    cli_app.handle_command("/route single")
    assert bc.policy.route_mode == "off"

    # Bad flags / dangling values warn cleanly
    msgs.clear()
    cli_app.handle_command("/route pool add ollama:x --cost")
    cli_app.handle_command("/route pool add ollama:x --bogus")
    cli_app.handle_command("/route pin maybe")
    cli_app.handle_command("/route subagents maybe")
    assert len([m for m in msgs if m.startswith("warn:")]) == 4

    cli_app.handle_command("/route pool remove 1")
    assert len(bc.policy.pool) == 1
    cli_app.handle_command("/route pool clear")
    assert bc.policy.pool == []


def test_acp_budget_pool_and_strategy_rpc_full_lifecycle_and_security(env, monkeypatch):
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    srv = acp.ACPServer(io.StringIO(""), io.StringIO(""), model="anthropic:claude-sonnet-4-6")
    bc = budget.BudgetController()
    srv.chats["s1"] = SimpleNamespace(
        session=SimpleNamespace(harness=SimpleNamespace(
            workspace=Workspace(root=proj, name="bacp"),
            model_spec="anthropic:claude-sonnet-4-6",
            model_name="anthropic:claude-sonnet-4-6",
            budget=bc,
        ))
    )

    # 1. Batch add with one valid and one malicious spec
    batch = asyncio.run(srv.budget({
        "sessionId": "s1",
        "do": "pool_add_batch",
        "items": [
            {"spec": "ollama:qwen:14b", "cost": "local", "tier": "fast", "vision": False, "max_context": 32000},
            {"spec": "bad;rm -rf /", "cost": "local"},
        ],
    }))
    assert len(batch["batch"]["added"]) == 1 and len(batch["batch"]["errors"]) == 1
    assert batch["route"]["pool_count"] == 1

    # 2. Add subscribed vision model via pool_add (with string bool "false" -> fails closed!)
    added = asyncio.run(srv.budget({
        "sessionId": "s1", "do": "pool_add", "spec": "openai:gpt-4.1-mini",
        "cost": "subscribed", "tier": "balanced", "vision": True, "enabled": "false",
    }))
    assert added["saved"]["enabled"] is False

    # 3. Update to enable + switch strategy to "smart" + pin_single + cache_sticky_tokens
    asyncio.run(srv.budget({"sessionId": "s1", "do": "pool_update", "spec": "openai:gpt-4.1-mini", "enabled": True}))
    st = asyncio.run(srv.budget({
        "sessionId": "s1", "do": "route", "mode": "smart", "pin_single": "true",
        "route_subagents": "false", "cache_sticky_tokens": "30k",
    }))
    assert st["route"]["mode"] == "auto" and st["route"]["pin_single"] is True
    assert st["route"]["effective_mode"] == "off" and st["route"]["route_subagents"] is False
    assert st["route"]["cache_sticky_tokens"] == 30_000

    # 4. test_route honors has_images, context_tokens, and warm_cache_tokens
    p_vis = asyncio.run(srv.budget({"sessionId": "s1", "do": "test_route", "prompt": "check screenshot", "has_images": True}))
    assert p_vis["preview"]["spec"] == "openai:gpt-4.1-mini"

    p_warm = asyncio.run(srv.budget({"sessionId": "s1", "do": "test_route", "prompt": "fix typo", "warm_cache_tokens": 60000}))
    assert p_warm["preview"]["source"] == "cache_sticky" and p_warm["preview"]["active"] is False

    # 5. Rejects booleans for cache_sticky_tokens & max_context
    with pytest.raises(acp.ProtocolError):
        asyncio.run(srv.budget({"sessionId": "s1", "do": "route", "cache_sticky_tokens": True}))
    with pytest.raises(acp.ProtocolError):
        asyncio.run(srv.budget({"sessionId": "s1", "do": "pool_add", "spec": "ollama:x", "max_context": True}))

    # 6. pool_detect runs cleanly against real catalog.Entry objects and marks already-registered models
    from swarm import catalog as _cat
    real_curated = _cat.curated()
    assert real_curated, "expected curated catalog entries"
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-dummy-123456")
    monkeypatch.setattr(_cat, "ollama_models", lambda timeout=0.5: [
        _cat.Entry("ollama:qwen:14b", "Qwen 14B", "ollama", "local", "", "local"),
    ])
    det = asyncio.run(srv.budget({"sessionId": "s1", "do": "pool_detect"}))
    cands = det["candidates"]
    assert len(cands) >= 2
    qwen_c = next(c for c in cands if c["spec"] == "ollama:qwen:14b")
    assert qwen_c["already_in_pool"] is True and qwen_c["cost"] == "local"
    assert any(c["provider"] == "openrouter" and not c["already_in_pool"] for c in cands)

    # 7. pool_remove & pool_clear
    rem = asyncio.run(srv.budget({"sessionId": "s1", "do": "pool_remove", "spec": "1"}))
    assert rem["removed"]["spec"] == "ollama:qwen:14b" and rem["route"]["pool_count"] == 1
    clr = asyncio.run(srv.budget({"sessionId": "s1", "do": "pool_clear"}))
    assert clr["cleared"] == 1 and clr["route"]["pool_count"] == 0


# =========================================================================
# 7. PRODUCTION-HARDENING SUITE (ALL 18 GAPS)
# =========================================================================

def test_fix1_compact_strategy_summary_model_warm_cache_and_budget(env, monkeypatch):
    """Fix #1: /compact respects Strategy (Single uses primary, Smart prefers balanced/strong,
    clears _warm_cache on compaction, records idle compaction usage in BudgetController)."""
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    pool = [
        budget.PoolEntry("ollama:tiny:3b", cost="local", tier="fast"),
        budget.PoolEntry("openai:gpt-4.1-mini", cost="subscribed", tier="balanced"),
    ]
    # Single mode -> None (strictly primary)
    assert budget.choose_summary_model("anthropic:claude-sonnet-4-6", budget.BudgetPolicy(route_mode="off", pool=pool)) is None
    # Pinned single -> None
    assert budget.choose_summary_model("anthropic:claude-sonnet-4-6", budget.BudgetPolicy(route_mode="auto", pool=pool), pin_single=True) is None
    # Smart mode -> balanced pool model, NOT tiny fast local
    assert budget.choose_summary_model("anthropic:claude-sonnet-4-6", budget.BudgetPolicy(route_mode="auto", pool=pool)) == "openai:gpt-4.1-mini"
    # Smart mode with only tiny fast local -> None (prefer primary over lossy tiny local)
    assert budget.choose_summary_model("anthropic:claude-sonnet-4-6", budget.BudgetPolicy(route_mode="auto", pool=[pool[0]])) is None
    # Eco mode with only tiny fast local -> allowed
    assert budget.choose_summary_model("anthropic:claude-sonnet-4-6", budget.BudgetPolicy(route_mode="eco", pool=[pool[0]])) == "ollama:tiny:3b"

    # Harness._sync_summary_model + _warm_cache invalidation + idle compact budget recording
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.usage import RequestUsage

    fake_primary = TestModel(custom_output_text="primary")
    fake_summary = FunctionModel(
        lambda _m, _i: ModelResponse(
            parts=[TextPart(content="## Task\nSummary of older messages.")],
            usage=RequestUsage(input_tokens=400, output_tokens=80),
            model_name="gpt-4.1-mini",
        )
    )
    monkeypatch.setattr("swarm.harness.make_model", lambda spec: fake_summary if "mini" in str(spec) else fake_primary)

    bc = budget.BudgetController(policy=budget.BudgetPolicy(route_mode="off", pool=pool))
    h = Harness("anthropic:claude-sonnet-4-6", workspace=Workspace(root=proj, name="cmp1"),
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc)
    assert h.ce.summary_model is None  # Single mode -> strictly primary

    bc.policy.route_mode = "auto"
    h._sync_summary_model()
    assert h.ce.summary_model is not None and h._summary_spec == "openai:gpt-4.1-mini"

    # Build enough history to compact and set a warm cache entry
    h.history = []
    for i in range(6):
        h.history.append(ModelRequest(parts=[UserPromptPart(content=f"User task {i}: " + ("x" * 600))]))
        h.history.append(ModelResponse(parts=[TextPart(content=f"Assistant reply {i}: " + ("y" * 600))]))
    h._warm_cache = {"model": "anthropic:claude-sonnet-4-6", "tokens": 50_000, "expires_at": time.time() + 300}

    queued = asyncio.run(h.compact("keep API names"))
    assert queued is False
    assert h._warm_cache == {}  # invalidated on compaction!
    assert bc.session_tokens >= 480 and bc.session_calls == 1
    assert bc.session_usd == 0.0  # subscribed pool summarizer -> $0 marginal!

    # set_model back in Single mode clears summary_model
    bc.policy.route_mode = "off"
    h.set_model("openai:gpt-4.1")
    assert h.ce.summary_model is None and h._summary_spec is None


def test_fix2_and_8_provider_error_429_404_connection_escalates_within_pool(env, monkeypatch):
    """Fixes #2 & #8: 429 / 404 / connection errors on a routed pool rung escalate up the user's
    pool ladder and NEVER escape to unlisted FREE_MODELS."""
    from pydantic_ai.exceptions import ModelConnectionError, ModelHTTPError
    from pydantic_ai.messages import ModelResponse, TextPart

    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    monkeypatch.setattr("swarm.resilience.RESEND_WAIT", 0.0)
    monkeypatch.setattr("swarm.resilience.BUSY_WAITS", ())
    monkeypatch.setattr("swarm.resilience.DOWN_WAITS", ())

    bc = budget.BudgetController()
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc.pool_add("openrouter:mid:free", cost="free", tier="balanced")
    bc.update(route_mode="auto")

    calls: list[str] = []

    async def rung1_s(_msgs, _info):
        calls.append("rung1_local")
        raise ModelHTTPError(status_code=404, model_name="qwen:14b", body={"error": "not found"})
        yield ""  # pragma: no cover

    async def rung2_s(_msgs, _info):
        calls.append("rung2_free")
        raise ModelHTTPError(status_code=429, model_name="mid:free", body={"error": "rate limit"})
        yield ""  # pragma: no cover

    async def rung3_s(_msgs, _info):
        calls.append("rung3_primary")
        yield "Primary rescued the turn!"

    m_r1 = FunctionModel(stream_function=rung1_s, model_name="qwen:14b")
    m_r2 = FunctionModel(stream_function=rung2_s, model_name="mid:free")
    m_r3 = FunctionModel(stream_function=rung3_s, model_name="claude-sonnet-4-6")

    def fake_make(spec: str):
        if "ollama" in spec:
            return m_r1
        if "mid:free" in spec:
            return m_r2
        return m_r3

    monkeypatch.setattr("swarm.harness.make_model", fake_make)
    events: list[tuple[str, dict]] = []
    h = Harness("anthropic:claude-sonnet-4-6", workspace=Workspace(root=proj, name="esc429"),
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc,
                listener=lambda k, d: events.append((k, d)))
    out = asyncio.run(h.turn("fix typo in README"))
    assert out == "Primary rescued the turn!"
    assert calls == ["rung1_local", "rung2_free", "rung3_primary"]
    escs = [d for k, d in events if k == "route_escalated"]
    assert len(escs) == 2
    assert "HTTP 404" in escs[0]["reason"]
    assert "HTTP 429" in escs[1]["reason"]
    # Must NEVER have emitted model_switched to hardcoded FREE_MODELS
    assert not any(k == "model_switched" for k, _ in events)

    # Also test connection error failover on rung 1 -> rung 2 succeeds
    calls.clear()
    events.clear()

    async def rung1_conn(_msgs, _info):
        calls.append("rung1_conn")
        raise ModelConnectionError("ollama:qwen:14b", "connection refused")
        yield ""  # pragma: no cover

    async def rung2_ok(_msgs, _info):
        calls.append("rung2_ok")
        yield "Mid rung answered after connection error"

    m_r1c = FunctionModel(stream_function=rung1_conn, model_name="qwen:14b")
    m_r2ok = FunctionModel(stream_function=rung2_ok, model_name="mid:free")
    monkeypatch.setattr("swarm.harness.make_model", lambda s: m_r1c if "ollama" in s else (m_r2ok if "mid:free" in s else m_r3))
    out2 = asyncio.run(h.turn("fix another typo"))
    assert out2 == "Mid rung answered after connection error"
    assert calls == ["rung1_conn", "rung1_conn", "rung2_ok"]  # 1 quick retry, then ladder failover
    assert any(k == "route_escalated" and "connection error" in d["reason"] for k, d in events)


def test_fix3_cross_provider_thinking_part_sanitization(env, monkeypatch):
    """Fix #3: ThinkingPart blocks are stripped when switching providers, preserved within same provider."""
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, UserPromptPart
    from swarm.harness import _sanitize_history_for_provider_switch

    msgs = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[ThinkingPart(content="secret ollama thought"), TextPart(content="hello")]),
        ModelResponse(parts=[ThinkingPart(content="only thinking")]),
        ModelResponse(parts=[ThinkingPart(content="pre-tool thought"), ToolCallPart(tool_name="read_file", args={"file_path": "a.py"}, tool_call_id="c1")]),
    ]

    # Same provider -> untouched (exact same object)
    same = _sanitize_history_for_provider_switch(msgs, "anthropic:claude-haiku-4-5", "anthropic:claude-sonnet-4-6")
    assert same is msgs

    # Cross provider -> ThinkingParts removed, TextPart/ToolCallPart & alternation preserved
    diff = _sanitize_history_for_provider_switch(msgs, "ollama:qwen3:8b", "anthropic:claude-sonnet-4-6")
    assert diff is not msgs
    for m in diff:
        if isinstance(m, ModelResponse):
            assert not any(isinstance(p, ThinkingPart) for p in m.parts)
            assert len(m.parts) >= 1
    assert isinstance(diff[1].parts[0], TextPart) and diff[1].parts[0].content == "hello"
    assert isinstance(diff[2].parts[0], TextPart) and diff[2].parts[0].content == ""
    assert isinstance(diff[3].parts[0], ToolCallPart) and diff[3].parts[0].tool_name == "read_file"


def test_fix5_and_11_patient_model_rebind_and_ce_budget_refit_restore(env, monkeypatch):
    """Fixes #5 & #11: PatientModel.rebind updates _for/_own_settings so _too_big works after
    escalation, and Harness restores primary ce.budget after routed turn."""
    from pydantic_ai.exceptions import ModelContextWindowExceededError
    from pydantic_ai.models import Model
    from swarm.resilience import PatientModel

    too_big_calls: list[str] = []
    seen_settings: list[dict] = []

    class FakeModel(Model):
        def __init__(self, name: str, overflow: bool = False):
            self._name = name
            self.overflow = overflow

        @property
        def model_name(self) -> str:
            return self._name

        @property
        def system(self) -> str:
            return "test"

        async def request(self, messages, model_settings, params):
            seen_settings.append(dict(model_settings or {}))
            if self.overflow:
                raise ModelContextWindowExceededError(self._name, "maximum context length is 128000 tokens")
            return ModelResponse(parts=[TextPart(content="ok")])

    m1 = FakeModel("ollama-small")
    m2 = FakeModel("claude-big", overflow=True)
    pm = PatientModel(m1, lambda _k, _d: None, stand_ins=list,
                      own_settings={"effort": "low"}, too_big=lambda s: too_big_calls.append(s))
    resp = asyncio.run(pm.request([], {}, None))
    assert resp.parts[0].content == "ok"
    assert seen_settings[-1].get("effort") == "low"

    pm.rebind(m2, own_settings={"effort": "high"})
    assert pm._for is m2 and pm._own_settings == {"effort": "high"}
    with pytest.raises(ModelContextWindowExceededError):
        asyncio.run(pm.request([], {}, None))
    assert seen_settings[-1].get("effort") == "high"
    assert len(too_big_calls) == 1 and "128000" in too_big_calls[0]

    # Verify Harness restores primary ce.budget after a fast-routed turn on a smaller window
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    monkeypatch.setattr("swarm.catalog.fetch_window", lambda name: 16_000 if "qwen" in str(name) else 200_000)
    monkeypatch.setattr("swarm.catalog.window", lambda name: 16_000 if "qwen" in str(name) else 200_000)
    monkeypatch.setattr("swarm.harness.make_model", lambda spec: TestModel(custom_output_text=f"ans:{spec}"))

    bc = budget.BudgetController()
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc.update(route_mode="auto")
    h = Harness("anthropic:claude-sonnet-4-6", workspace=Workspace(root=proj, name="refit"),
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc)
    h._refit()
    orig_budget = h.ce.budget
    assert orig_budget > 100_000
    asyncio.run(h.turn("fix typo"))
    assert h.ce.budget == orig_budget  # restored to primary's 200k window!


def test_fix6_split_turn_exact_per_step_usd_accounting(env, monkeypatch):
    """Fix #6: 40k tokens on $0 Ollama + 10k tokens on paid Sonnet bills ONLY the 10k Sonnet tokens."""
    from contextlib import asynccontextmanager
    from pydantic_ai.messages import ModelResponse, PartStartEvent, TextPart, ToolCallPart
    from pydantic_ai.models import Model, StreamedResponse
    from pydantic_ai.toolsets import FunctionToolset
    from pydantic_ai.usage import RequestUsage
    from swarm import costs as _costs

    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    bc = budget.BudgetController()
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc.update(route_mode="auto", escalate_after_failures=1)

    def failing_tool() -> str:
        return "Error: test failed with AssertionError"

    tb = Toolbox(local=False, mcp_config=None)
    tb.add_toolset("t", FunctionToolset([failing_tool], id="t"), ["failing_tool"])

    class FixedUsageStream(StreamedResponse):
        def __init__(self, model_name: str, response: ModelResponse, req_params):
            super().__init__(model_request_parameters=req_params)
            self._mname = model_name
            self._resp = response
            self._usage = response.usage

        async def _get_event_iterator(self):
            for idx, part in enumerate(self._resp.parts):
                self._parts_manager._parts.append(part)
                yield PartStartEvent(index=idx, part=part)

        @property
        def model_name(self) -> str:
            return self._mname

        @property
        def provider_name(self) -> str:
            return "test"

        @property
        def provider_url(self) -> str | None:
            return None

        @property
        def timestamp(self):
            return self._resp.timestamp

    class FixedUsageModel(Model):
        def __init__(self, name: str, response: ModelResponse):
            self._name = name
            self._resp = response

        @property
        def model_name(self) -> str:
            return self._name

        @property
        def system(self) -> str:
            return "test"

        async def request(self, messages, model_settings, params):
            return self._resp

        @asynccontextmanager
        async def request_stream(self, messages, model_settings, params, run_context=None):
            yield FixedUsageStream(self._name, self._resp, params)

    local_model = FixedUsageModel(
        "qwen:14b",
        ModelResponse(
            parts=[ToolCallPart(tool_name="failing_tool", args={}, tool_call_id="c1")],
            usage=RequestUsage(input_tokens=40_000, output_tokens=5_000),
            model_name="qwen:14b",
        ),
    )
    paid_model = FixedUsageModel(
        "gpt-4.1",
        ModelResponse(
            parts=[TextPart(content="Fixed on GPT-4.1!")],
            usage=RequestUsage(input_tokens=10_000, output_tokens=1_000),
            model_name="gpt-4.1",
        ),
    )
    monkeypatch.setattr("swarm.harness.make_model", lambda s: local_model if "ollama" in str(s) else paid_model)

    events: list[tuple[str, dict]] = []
    h = Harness("openai:gpt-4.1", workspace=Workspace(root=proj, name="splitusd"),
                toolbox=tb, budget_controller=bc, listener=lambda k, d: events.append((k, d)))
    out = asyncio.run(h.turn("fix typo"))
    assert out == "Fixed on GPT-4.1!"

    expected_paid_only, _ = _costs.estimate_cost("openai:gpt-4.1", input_tokens=10_000, output_tokens=1_000)
    wrong_whole_turn, _ = _costs.estimate_cost("openai:gpt-4.1", input_tokens=50_000, output_tokens=6_000)
    assert expected_paid_only > 0.01
    assert abs(bc.session_usd - expected_paid_only) < 1e-5
    assert bc.session_usd < wrong_whole_turn * 0.4  # definitely NOT billing Ollama's 40k tokens at GPT-4.1 rate!
    assert bc.router_saved_usd > 0.0  # Step 1 savings preserved even after escalation!
    done_ev = next(d for k, d in events if k == "done")
    assert abs(done_ev["turn_usd"] - expected_paid_only) < 1e-5


def test_fix7_gate_failure_forces_escalation_on_repair_round(env, monkeypatch):
    """Fix #7: When verification gates fail after edits, the repair round escalates to strong tier."""
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    bc = budget.BudgetController()
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc.update(route_mode="auto")

    used_specs: list[str] = []

    def fake_make(spec: str):
        async def _fn(_m, _i):
            used_specs.append(spec)
            yield f"done by {spec}"
        return FunctionModel(stream_function=_fn, model_name=spec)

    monkeypatch.setattr("swarm.harness.make_model", fake_make)
    h = Harness("anthropic:claude-sonnet-4-6", workspace=Workspace(root=proj, name="gateesc"),
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc)

    # Simulate an edit in round 1 and one gate failure -> repair round 2
    monkeypatch.setattr(h.ce.changes, "turn_edited_files", lambda: ["app.py"])
    verify_calls = [0]

    async def fake_verify(edited, retries):
        verify_calls[0] += 1
        return "Gate pytest failed: AssertionError" if retries == 0 else ""

    monkeypatch.setattr(h, "_verify", fake_verify)
    out = asyncio.run(h.turn("fix typo in app.py"))
    assert verify_calls[0] == 2
    assert len(used_specs) == 2
    assert "ollama:qwen:14b" in used_specs[0]
    assert "claude-sonnet-4-6" in used_specs[1]  # repair round escalated to strong!
    assert "claude-sonnet-4-6" in (out or "")


def test_fix9_cross_process_file_locking_daily_spend(tmp_path):
    """Fix #9: Concurrent OS processes updating daily_spend.json lose zero updates."""
    import subprocess
    import sys

    home = tmp_path / "swax_home"
    home.mkdir()
    script = (
        "import os; from swarm import budget; "
        "[budget.record_daily_spend(usd=0.01, tokens=100, calls=1) for _ in range(10)]"
    )
    env_vars = {**os.environ, "SWAX_HOME": str(home)}
    # Remove PYTEST_CURRENT_TEST in children so they actually hit disk
    env_vars.pop("PYTEST_CURRENT_TEST", None)
    procs = [subprocess.Popen([sys.executable, "-c", script], env=env_vars) for _ in range(4)]
    for p in procs:
        assert p.wait(timeout=30) == 0

    raw = json.loads((home / budget.daily_spend_path().name).read_text(encoding="utf-8"))
    days = raw.get("days", raw)
    day_rec = next(iter(days.values()))
    assert day_rec["calls"] == 40
    assert day_rec["tokens"] == 4000
    assert abs(day_rec["usd"] - 0.40) < 1e-6


def test_fix12_ollama_per_tag_availability_check(monkeypatch):
    """Fix #12: Ollama models check both daemon reachability AND that the specific tag is installed."""
    from swarm import catalog as _cat

    monkeypatch.setattr(budget, "_probe_local_adapter", lambda _p: True)
    budget.clear_local_health_cache()
    monkeypatch.setattr(_cat, "ollama_models", lambda timeout=0.4: [
        _cat.Entry("ollama:qwen2.5-coder:14b", "Qwen 14B", "ollama", "local", "", "local"),
        _cat.Entry("ollama:llama3.2:latest", "Llama 3.2", "ollama", "local", "", "local"),
    ])

    assert budget.is_model_available("ollama:qwen2.5-coder:14b") is True
    assert budget.is_model_available("ollama:llama3.2") is True  # matches :latest
    assert budget.is_model_available("ollama:deleted-model:7b") is False


def test_fix13_subagents_share_parent_budget_controller(env, monkeypatch):
    """Fix #13: Hub.spawn / run_swarm share the parent's BudgetController so session caps span the swarm."""
    from swarm.hub import Hub

    _, proj = env
    monkeypatch.setattr("swarm.harness.make_model", lambda _s: TestModel(call_tools=[], custom_output_text="helper ok"))
    bc = budget.BudgetController(policy=budget.BudgetPolicy(session_usd=5.0))

    async def _run():
        hub = Hub()
        try:
            main = await hub.spawn(
                "main", "openai:gpt-4.1", root=proj, coordinator=True,
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc,
            )
            child = await hub.spawn(
                "helper1", "openai:gpt-4.1-mini", root=proj, parent="main",
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=main.harness.budget,
            )
            assert child.harness.budget is main.harness.budget
            results = await hub.run_swarm(
                [{"name": "w1", "task": "say hi"}], parent="main", worktree=False, auto_close=False,
            )
            assert results[0]["outcome"] == "done"
            w1 = hub.sessions["w1"]
            assert w1.harness.budget is main.harness.budget
            assert bc.session_calls >= 1
        finally:
            await hub.close()

    asyncio.run(_run())


def test_fix14_subscribed_flagship_primary_not_routed_to_paid_model(env, monkeypatch):
    """Fix #14: If the primary model is registered as 'subscribed' in the pool, never route it to a paid model."""
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    pol = budget.BudgetPolicy(
        route_mode="auto",
        pool=[
            budget.PoolEntry("anthropic:claude-sonnet-4-6", cost="subscribed", tier="strong"),
            budget.PoolEntry("openai:gpt-4.1-mini", cost="paid", tier="fast"),
        ],
    )
    dec = budget.choose_turn_route("fix typo in README", "anthropic:claude-sonnet-4-6", pol)
    assert dec.active is False
    assert dec.spec == "anthropic:claude-sonnet-4-6"


def test_fix15_pace_exact_cost_usd_and_on_escalate():
    """Fix #15: Pace uses exact cost_usd (no false pause on $0 local tokens) and clears loop detector on escalation."""
    from pydantic_ai.usage import RunUsage
    from swarm.pace import Pace

    p = Pace("anthropic:claude-sonnet-4-6", None)
    big_usage = RunUsage(requests=1, input_tokens=2_000_000, output_tokens=200_000)
    # Without cost_usd=0.0, 2M tokens on Sonnet would exceed $12 spend cap; with cost_usd=0.0 (local Ollama), no pause!
    assert p.pause(2, big_usage, cost_usd=0.0) == ""

    # Repeat failed steps on weak model, then escalate -> _steps cleared so strong model isn't falsely paused!
    for _ in range(3):
        p.result("bash", {"command": "pytest"}, "Error: failed")
    p.on_escalate("anthropic:claude-sonnet-4-6")
    assert list(p._steps) == [] and p._new == 0


def test_fix16_and_17_status_rows_rewind_and_clear_reset(env, monkeypatch):
    """Fixes #16 & #17: /status shows Strategy & Pool; /rewind clears _warm_cache; clear() resets pin_single."""
    from swarm.checkpoints import CheckpointManager
    from swarm.cli import power_cmds

    _, proj = env
    bc = budget.BudgetController(policy=budget.BudgetPolicy(
        route_mode="auto",
        pool=[budget.PoolEntry("ollama:qwen:14b", cost="local", tier="fast")],
    ))
    bc.set_pin_single(True)
    h = Harness(TestModel(), workspace=Workspace(root=proj, name="st16"),
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc)
    fake_runner = SimpleNamespace(
        name="main",
        busy=False,
        session_id="sess-1",
        borrowing=None,
        network=None,
        totals={"prompt": 0, "completion": 0, "reasoning": 0, "cached": 0, "calls": 0, "cost_usd": 0.0, "cache_saved_usd": 0.0, "unpriced": 0},
        harness=h,
        ce=h.ce,
        sandbox=SimpleNamespace(mode="off", active_backend="none", network="on"),
        permissions=SimpleNamespace(mode="default"),
        guardrails=SimpleNamespace(profile="standard"),
        team=lambda: [],
    )
    rows = dict(power_cmds.status_rows(fake_runner, {}))
    assert "Model / Strategy" in rows
    assert "strategy=single (pinned)" in rows["Model / Strategy"]
    assert "pool=1/1" in rows["Model / Strategy"]

    # Checkpoint rewind clears _warm_cache
    cp = CheckpointManager(proj)
    rec = cp.create(h, label="snap1")
    h._warm_cache = {"model": "anthropic:claude-sonnet-4-6", "tokens": 50_000, "expires_at": time.time() + 300}
    cp.rewind(rec.cp_id, h)
    assert h._warm_cache == {}

    # Harness.clear() resets pin_single and _warm_cache
    h._warm_cache = {"model": "x", "tokens": 1000, "expires_at": time.time() + 300}
    h._last_response_spec = "ollama:qwen:14b"
    assert bc.pin_single is True
    h.clear()
    assert bc.pin_single is False
    assert h._warm_cache == {}
    assert h._last_response_spec == ""


# =========================================================================
# 8. SECOND-PASS AUDIT REGRESSION TESTS (6 SUBTLE BUGS CAUGHT & FIXED)
# =========================================================================

def test_audit_steps_on_rung_resets_so_middle_rung_is_not_skipped(env, monkeypatch):
    """Escalating by step limit on a 3-rung ladder must let rung 2 run `escalate_after_steps` steps,
    NOT immediately skip rung 2 because total turn `step >= escalate_after_steps`."""
    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    bc = budget.BudgetController()
    bc.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc.pool_add("openai:gpt-4.1-mini", cost="subscribed", tier="balanced")
    bc.update(route_mode="auto", escalate_after_steps=2, escalate_after_failures=10)

    def ok_tool(step_n: int) -> str:
        return f"ok {step_n}"

    tb = Toolbox(local=False, mcp_config=None)
    tb.add_toolset("t", FunctionToolset([ok_tool], id="t"), ["ok_tool"])

    tiers: list[str] = []

    async def local_s(_m, _i):
        tiers.append("local")
        yield {0: DeltaToolCall(name="ok_tool", json_args='{"step_n": 1}', tool_call_id=f"l{len(tiers)}")}

    async def mid_s(_m, _i):
        tiers.append("mid")
        if tiers.count("mid") < 2:
            yield {0: DeltaToolCall(name="ok_tool", json_args='{"step_n": 2}', tool_call_id=f"m{len(tiers)}")}
        else:
            yield {0: DeltaToolCall(name="ok_tool", json_args='{"step_n": 3}', tool_call_id=f"m{len(tiers)}")}

    async def strong_s(_m, _i):
        tiers.append("strong")
        yield "finished on primary"

    m_l = FunctionModel(stream_function=local_s, model_name="ollama:qwen:14b")
    m_m = FunctionModel(stream_function=mid_s, model_name="openai:gpt-4.1-mini")
    m_s = FunctionModel(stream_function=strong_s, model_name="openai:gpt-4.1")
    monkeypatch.setattr("swarm.harness.make_model", lambda s: m_l if "ollama" in str(s) else (m_m if "mini" in str(s) else m_s))

    h = Harness("openai:gpt-4.1", workspace=Workspace(root=proj, name="stepsrung"),
                toolbox=tb, budget_controller=bc)
    out = asyncio.run(h.turn("fix typo"))
    assert out == "finished on primary"
    # 2 steps on local -> escalates to mid -> 2 full steps on mid -> escalates to strong!
    assert tiers == ["local", "local", "mid", "mid", "strong"]


def test_audit_too_big_on_routed_local_does_not_poison_primary_window(env, monkeypatch):
    """A context overflow on a routed local model must record the learned limit under the local
    model's name, NEVER under the primary flagship model."""
    from swarm.context import size as _size

    _, proj = env
    monkeypatch.setattr("swarm.harness.make_model", lambda _s: TestModel(call_tools=[], custom_output_text="ok"))
    h = Harness("anthropic:claude-sonnet-4-6", workspace=Workspace(root=proj, name="toobig"),
                toolbox=Toolbox(local=False, mcp_config=None))
    h._active_model_name = "ollama:qwen3:8b"
    learned_for: list[str] = []
    monkeypatch.setattr(_size, "learn", lambda name, refusal: learned_for.append(name) or True)
    h._too_big("maximum context length is 32768 tokens")
    assert learned_for == ["ollama:qwen3:8b"]


def test_audit_resumed_history_sanitizes_foreign_thinking_parts_without_last_response_spec():
    """After /resume, _last_response_spec is empty; cross-provider ThinkingPart stripping must
    still inspect each ModelResponse's own model_name."""
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ThinkingPart, UserPromptPart
    from swarm.harness import _sanitize_history_for_provider_switch

    msgs = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[ThinkingPart(content="ollama thought"), TextPart(content="hello")], model_name="ollama:qwen3:8b"),
    ]
    cleaned = _sanitize_history_for_provider_switch(msgs, "", "anthropic:claude-sonnet-4-6")
    assert not any(isinstance(p, ThinkingPart) for p in cleaned[1].parts)
    assert cleaned[1].parts[0].content == "hello"

    # Same-provider resumed history keeps ThinkingPart intact
    anth_msgs = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[ThinkingPart(content="claude thought"), TextPart(content="hello")], model_name="anthropic:claude-haiku-4-5"),
    ]
    same = _sanitize_history_for_provider_switch(anth_msgs, "", "anthropic:claude-sonnet-4-6")
    assert same is anth_msgs


def test_audit_acp_cost_uses_exact_split_turn_usd_and_priced_flag(env):
    """ACPServer._cost must honor exact split-turn turn_usd instead of overbilling local tokens at primary rates."""
    _, proj = env
    srv = acp.ACPServer(io.StringIO(""), io.StringIO(""), model="openai:gpt-4.1")
    chat = SimpleNamespace(cost=0.0, turn_usage={})
    # 50k tokens on GPT-4.1 would cost >$0.10, but exact turn_usd is $0.028 (40k Ollama + 10k GPT-4.1)
    res = srv._cost(chat, "openai:gpt-4.1", {"input_tokens": 50_000, "output_tokens": 6_000}, turn_usd=0.028)
    assert res == {"cost": {"amount": 0.028, "currency": "USD"}}
    assert chat.cost == 0.028


def test_audit_cross_window_budget_update_preserves_other_window_pool_edits(env):
    """Window B calling bc.update(turn_usd=1.0) must NOT clobber Window A's newly added pool model."""
    bc_a = budget.BudgetController()
    bc_b = budget.BudgetController()
    bc_a.pool_add("ollama:qwen:14b", cost="local", tier="fast")
    bc_b.update(turn_usd=1.25)
    # Reload fresh from disk: BOTH Window A's pool entry AND Window B's turn_usd must exist!
    pol = budget.load_policy()
    assert pol.turn_usd == 1.25
    assert len(pol.pool) == 1 and pol.pool[0].spec == "ollama:qwen:14b"


# =========================================================================
# 9. THIRD-PASS AUDIT REGRESSION TESTS (6 MORE REAL BUGS CAUGHT & FIXED)
# =========================================================================

def test_pass3_ladder_never_escalates_to_more_expensive_pool_model(env, monkeypatch):
    """Escalation ladder must only include pool models <= primary cost (never escalate GPT-4.1 to Opus!)."""
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    pol = budget.BudgetPolicy(
        route_mode="auto",
        pool=[
            budget.PoolEntry("ollama:qwen:14b", cost="local", tier="fast"),
            budget.PoolEntry("openai:gpt-4o-mini", cost="paid", tier="balanced"),
            budget.PoolEntry("anthropic:claude-opus-4-6", cost="paid", tier="strong"),
        ],
    )
    # Mock pricing so Opus ($15+$75) is clearly pricier than primary GPT-4.1 ($2+$8)
    from swarm import costs as _costs
    orig = _costs.pricing_for
    def fake_rates(spec: str):
        if "opus" in spec:
            return (15.0, 75.0, 1.5)
        if "gpt-4o-mini" in spec:
            return (0.15, 0.60, 0.075)
        if "gpt-4.1" in spec:
            return (2.0, 8.0, 0.5)
        return orig(spec)
    monkeypatch.setattr(_costs, "pricing_for", fake_rates)

    dec = budget.choose_turn_route("fix typo in README", "openai:gpt-4.1", pol)
    assert dec.active is True and dec.spec == "ollama:qwen:14b"
    assert "anthropic:claude-opus-4-6" not in dec.ladder
    assert dec.ladder == ("openai:gpt-4o-mini", "openai:gpt-4.1")


def test_pass3_detect_pool_skips_non_chat_models_and_dedupes_ollama_latest(env, monkeypatch):
    """Auto-detect must skip embedding/whisper/flux models and treat ollama:llama3.2 == ollama:llama3.2:latest."""
    from swarm import catalog as _cat

    assert budget._same_spec("ollama:llama3.2", "ollama:llama3.2:latest") is True
    assert budget._same_spec("ollama:llama3.2:3b", "ollama:llama3.2:latest") is False

    monkeypatch.setattr(_cat, "ollama_models", lambda timeout=0.5: [
        _cat.Entry("ollama:llama3.2:latest", "llama3.2:latest", "ollama", "local", "", "local"),
        _cat.Entry("ollama:qwen2.5:1.5b", "qwen2.5:1.5b", "ollama", "local", "", "local"),
        _cat.Entry("ollama:nomic-embed-text:latest", "nomic-embed-text", "ollama", "local", "", "local"),
        _cat.Entry("ollama:embeddinggemma:latest", "embeddinggemma", "ollama", "local", "", "local"),
        _cat.Entry("ollama:dimavz/whisper-tiny:latest", "whisper-tiny", "ollama", "local", "", "local"),
        _cat.Entry("ollama:Flux_AI/Flux_AI:latest", "Flux_AI", "ollama", "local", "", "local"),
    ])
    monkeypatch.setattr(_cat, "curated", lambda: [])
    existing = [budget.PoolEntry("ollama:llama3.2", cost="local", tier="fast")]
    cands = budget.detect_pool_candidates(existing)
    specs = [c["spec"] for c in cands]
    assert specs == ["ollama:qwen2.5:1.5b", "ollama:llama3.2:latest"]
    llama_c = next(c for c in cands if "llama3.2" in c["spec"])
    assert llama_c["already_in_pool"] is True  # matched ollama:llama3.2 without :latest!


def test_pass3_ephemeral_task_subagent_honors_single_mode_pool_and_shared_budget(env, monkeypatch):
    """Ephemeral task() subagents must honor Single/pin_single, use user's pool in Smart mode,
    and share the parent's BudgetController so session caps span task() calls."""
    from swarm.tools import subagent as _sub

    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    monkeypatch.setattr("swarm.harness.make_model", lambda spec: TestModel(call_tools=[], custom_output_text=f"sub:{spec}"))

    bc = budget.BudgetController(policy=budget.BudgetPolicy(
        route_mode="off",
        pool=[budget.PoolEntry("ollama:qwen:14b", cost="local", tier="fast")],
    ))
    parent = Harness("openai:gpt-4.1", workspace=Workspace(root=proj, name="subp"),
                     toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc)

    # 1. Single mode -> explore subagent MUST stay on parent.model (never silently switch to fast_model_spec!)
    chosen_single = _sub._resolve_subagent_model(parent, explicit_model=None, agent_def=None, mode="explore")
    assert chosen_single is parent.model

    # 2. Smart mode with pool -> explore subagent routes to user's local pool model!
    bc.update(route_mode="auto")
    chosen_smart = _sub._resolve_subagent_model(parent, explicit_model=None, agent_def=None, mode="explore")
    assert chosen_smart == "ollama:qwen:14b"

    # 3. Pinned single in Smart mode -> stays on parent.model!
    bc.set_pin_single(True)
    chosen_pinned = _sub._resolve_subagent_model(parent, explicit_model=None, agent_def=None, mode="explore")
    assert chosen_pinned is parent.model
    bc.set_pin_single(False)

    # 4. Running task subagent shares parent's BudgetController (increments parent's session_calls!)
    calls_before = bc.session_calls
    res = asyncio.run(_sub.run_subagent(parent, "find auth files", mode="explore"))
    assert res.error == ""
    assert bc.session_calls > calls_before


def test_pass4_session_restore_clears_warm_cache_and_cli_route_syncs_summary(env, monkeypatch):
    """Pass 4: SessionStore._put clears _warm_cache & _last_response_spec; CLI /route syncs summary_model."""
    from swarm.sessions import SessionStore

    _, proj = env
    monkeypatch.setattr(budget, "is_model_available", lambda _s: True)
    monkeypatch.setattr("swarm.harness.make_model", lambda spec: TestModel(call_tools=[], custom_output_text=f"m:{spec}"))

    bc = budget.BudgetController()
    bc.pool_add("openai:gpt-4.1-mini", cost="subscribed", tier="balanced")
    h = Harness("openai:gpt-4.1", workspace=Workspace(root=proj, name="p4"),
                toolbox=Toolbox(local=False, mcp_config=None), budget_controller=bc)
    assert h.ce.summary_model is None  # Single mode

    # SessionStore._put clears _warm_cache and _last_response_spec
    h._warm_cache = {"model": "openai:gpt-4.1", "tokens": 50_000, "expires_at": time.time() + 300}
    h._last_response_spec = "ollama:qwen3:8b"
    SessionStore._put(h, [], [])
    assert h._warm_cache == {} and h._last_response_spec == ""

    # CLI /route smart immediately syncs summary_model; /route pin on clears it back to primary
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(harness=h))
    monkeypatch.setattr(cli_app.ui, "ok", lambda _s: None)
    cli_app.handle_command("/route smart")
    assert h.ce.summary_model is not None and h._summary_spec == "openai:gpt-4.1-mini"
    cli_app.handle_command("/route pin on")
    assert h.ce.summary_model is None and h._summary_spec is None
