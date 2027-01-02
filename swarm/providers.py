"""Providers: one spec string -> a Pydantic AI model, so each session can use a different one.

    make_model("ultra")                                   an alias below
    make_model("openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")
    make_model("nvidia/nemotron-3.5-super-vl:free")       a bare id with a "/" is an OpenRouter id
    make_model("openai:gpt-4.1-mini")                     OPENAI_API_KEY
    make_model("ollama:qwen3:8b")                         a local Ollama, OLLAMA_BASE_URL
    make_model("compat:my-model")                         any OpenAI-compatible server: BASE_URL + API_KEY
    make_model("anthropic:claude-sonnet-4-6")             also google:, groq:, mistral:, opencode:, nvidia:, ... (auth.PROVIDERS)
    make_model("test") / make_model("test:some answer")   offline fake: answers at once, calls no tools

Keys come from the environment, .env or the computer's key store (swarm/vault.py). They are only read, never printed.
"""

from __future__ import annotations

import asyncio
import os
import re
import weakref
from importlib import import_module

from swarm.paths import load_env as load_dotenv   # project .env from the cwd, then ~/.swax/.env

ALIASES = {
    "free": "openrouter:openrouter/free",                          # auto-routes to active free OpenRouter model
    "super-vl": "openrouter:nvidia/nemotron-3.5-super-vl:free",     # vision + language, 120B
    "ultra": "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free",   # biggest, strongest reasoning
}
FAST_TIER_MAP = {
    "ultra": "super-vl",
    "openai:gpt-4.1": "openai:gpt-4.1-mini",
    "openai:gpt-4o": "openai:gpt-4o-mini",
    "openai:o3": "openai:o4-mini",
    "anthropic:claude-opus-4-6": "anthropic:claude-haiku-4-5",
    "anthropic:claude-sonnet-4-6": "anthropic:claude-haiku-4-5",
    "anthropic:claude-sonnet-4-5": "anthropic:claude-haiku-4-5",
    "google:gemini-2.5-pro": "google:gemini-3.5-flash-lite",
    "google:gemini-4-neon": "google:gemini-4-hydrogen",
}
RENAMED = {"google-gla": "google"}              # what older versions of Pydantic AI, and so saved settings, call it
# provider -> its key's name, then (module, model class) and (module, provider class) in Pydantic AI
_NATIVE = {
    "anthropic": (("ANTHROPIC_API_KEY",), ("anthropic", "AnthropicModel"), ("anthropic", "AnthropicProvider")),
    "google": (("GEMINI_API_KEY", "GOOGLE_API_KEY"), ("google", "GoogleModel"), ("google", "GoogleProvider")),
    "groq": (("GROQ_API_KEY",), ("groq", "GroqModel"), ("groq", "GroqProvider")),
    "mistral": (("MISTRAL_API_KEY",), ("mistral", "MistralModel"), ("mistral", "MistralProvider")),
    "zai": (("ZAI_API_KEY",), ("zai", "ZaiModel"), ("zai", "ZaiProvider")),
    "cerebras": (("CEREBRAS_API_KEY",), ("cerebras", "CerebrasModel"), ("cerebras", "CerebrasProvider")),
    "deepseek": (("DEEPSEEK_API_KEY",), ("openai", "OpenAIChatModel"), ("deepseek", "DeepSeekProvider")),
    "together": (("TOGETHER_API_KEY",), ("openai", "OpenAIChatModel"), ("together", "TogetherProvider")),
    "fireworks": (("FIREWORKS_API_KEY",), ("openai", "OpenAIChatModel"), ("fireworks", "FireworksProvider")),
}
# GPT-5.4 and later: OpenAI refuses tools together with thinking over its older API
OPENAI_URL = "https://api.openai.com"
ONLY_RESPONSES = "openai_chat_function_tools_require_reasoning_off"
_BY_ADDRESS = ("nvidia", "siliconflow", "lmstudio", "vllm", "llamacpp", "jan", "koboldcpp", "gpt4all")     # they talk like OpenAI, at the address in swarm/adapters.py
_OWN_CLIENT = ("groq", "mistral")               # their libraries only take a client of their own kind
_PREFIX = re.compile(r"^([a-z][a-z0-9-]*):(.+)$")
try:
    import h2.config                                # not just any folder named h2
    _HAS_HTTP2 = True
except ImportError:
    _HAS_HTTP2 = False
_POOL_BY_LOOP: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, object]" = weakref.WeakKeyDictionary()
_OLLAMA_BY_LOOP: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, object]" = weakref.WeakKeyDictionary()


def pooled_http_client(*, ollama: bool = False):
    """Return a warm keep-alive (and HTTP/2 when `h2` is installed) AsyncClient per event loop, or None.
    `ollama`: one that talks to it in its own language, see swarm/ollama_native.py."""
    try:
        import httpx2 as httpx              # what the installed openai and pydantic-ai use
    except ImportError:
        try:
            import httpx                    # older versions of them
        except ImportError:
            return None

    limits = httpx.Limits(max_connections=40, max_keepalive_connections=20, keepalive_expiry=60.0)
    timeout = httpx.Timeout(600.0, connect=10.0)      # like openai's own: a big model can think for minutes

    def new():
        if not ollama:
            return httpx.AsyncClient(http2=_HAS_HTTP2, limits=limits, timeout=timeout)
        from swarm.ollama_native import transport
        return httpx.AsyncClient(transport=transport(limits=limits), timeout=timeout)
    kept = _OLLAMA_BY_LOOP if ollama else _POOL_BY_LOOP
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return new()
    client = kept.get(loop)
    if client is None or getattr(client, "is_closed", True):
        client = kept[loop] = new()
    return client


def fast_model_spec(primary_spec: str | None = None) -> str | None:
    """Resolve the fast-tier model spec for explore subagents and compaction, if configured."""
    explicit = (os.environ.get("FAST_MODEL") or os.environ.get("SWAX_FAST_MODEL") or "").strip()
    if explicit:
        return explicit
    if os.environ.get("SWAX_AUTO_FAST", "0") != "1" or not primary_spec:
        return None
    norm = primary_spec.strip()
    if norm in FAST_TIER_MAP:
        return FAST_TIER_MAP[norm]
    provider, model = resolve(norm)
    full = f"{provider}:{model}"
    if full in FAST_TIER_MAP:
        return FAST_TIER_MAP[full]
    if "sonnet" in model or "opus" in model:
        return f"{provider}:claude-haiku-4-5"
    if "gemini-2.5-pro" in model:
        return f"{provider}:gemini-3.5-flash-lite"
    return None


def resolve(spec: str) -> tuple[str, str]:
    """(provider, model id) for a spec. Raises ValueError for an empty one."""
    spec = ALIASES.get(spec.strip(), spec.strip())
    if not spec:
        raise ValueError("empty model name")
    if spec == "test":
        return "test", "ok"
    match = _PREFIX.match(spec)
    if match and "/" not in match.group(1):
        return RENAMED.get(match.group(1), match.group(1)), match.group(2)
    return "openrouter", spec                     # nvidia/nemotron...:free and other OpenRouter ids


def display_name(spec: str) -> str:
    provider, model = resolve(spec)
    return model if provider == "openrouter" else f"{provider}:{model}"


def _key(provider: str, *names: str) -> str:
    from swarm.auth import key_for
    if value := key_for(provider, *names):
        return value
    from swarm.updater import repair_hint
    if hint := repair_hint():                       # a saved key that can't be read looks like no key
        raise ValueError(hint)
    raise ValueError(f"{provider} needs {' or '.join(names)} in the environment or .env, or a key given to /provider connect {provider}")


def _no_address():
    raise ValueError("compat needs BASE_URL in the environment or .env")


def make_model(spec: str):
    """The model for a spec. A missing key is reported here; the openai library is loaded later (late_model.py)."""
    from swarm.auth import apply_saved_auth_to_env

    load_dotenv()
    apply_saved_auth_to_env()
    provider, model = resolve(spec)
    if provider == "test":
        from pydantic_ai.models.test import TestModel
        return TestModel(call_tools=[], custom_output_text=model)
    from swarm import adapters
    if adapters.disabled(provider):
        raise ValueError(f"{provider} is switched off. /provider enable {provider} turns it on again.")
    api = ""
    if provider == "openrouter":
        options = {"api_key": _key(provider, "OPENROUTER_API_KEY", "API_KEY"), "app_title": "swax"}
    elif provider == "openai":
        options = {"api_key": _key(provider, "OPENAI_API_KEY"), "base_url": os.environ.get("OPENAI_BASE_URL")}
    elif provider == "ollama":
        options = {"base_url": adapters.ADAPTERS[provider].address()}
    elif provider in _BY_ADDRESS:
        a = adapters.ADAPTERS[provider]
        options = {"base_url": a.address(), "api_key": _key(provider, a.entry.env_var) if a.entry.env_var else "none"}
    elif provider in ("opencode", "opencode-go"):
        from swarm import catalog
        e = adapters.ADAPTERS[provider].entry
        options = {"api_key": _key(provider, e.env_var, *e.alt_env_vars)}
        found = catalog.find(provider, model)
        if found is None:
            models, why = catalog.provider_models(provider)
            if not models and why:                  # a wrong key, no internet: not the fault of the name
                raise ValueError(why)
            raise ValueError(f"{e.name} has no model {model!r} that swax can use, or its list could not be loaded. /list {provider} shows them.")
        api, options["base_url"] = found.api, found.base.removesuffix("/v1") if found.api == "messages" else found.base
    elif provider == "compat":
        options = {"base_url": os.environ.get("BASE_URL") or _no_address(), "api_key": _key(provider, "API_KEY")}
    elif provider in _NATIVE:
        options = {"api_key": _key(provider, *_NATIVE[provider][0])}
    else:
        from pydantic_ai.models import infer_model
        try:
            return infer_model(f"{provider}:{model}")
        except ImportError as exc:
            raise ValueError(f"provider {provider!r} needs its extra: uv add 'pydantic-ai-slim[{provider}]'") from exc
    if provider in adapters.ADAPTERS and adapters.ADAPTERS[provider].local:
        from swarm import local_ai
        local_ai.runs[model] = provider
    client = pooled_http_client(ollama=provider == "ollama")        # now, as it belongs to the running event loop
    if client is not None and provider not in _OWN_CLIENT:
        options["http_client"] = client

    def build():
        if provider in _NATIVE:
            _, (models, model_class), (providers, provider_class) = _NATIVE[provider]
            made = getattr(import_module(f"pydantic_ai.providers.{providers}"), provider_class)(**options)
            return getattr(import_module(f"pydantic_ai.models.{models}"), model_class)(model, provider=made)
        if api == "messages":
            from pydantic_ai.models.anthropic import AnthropicModel
            from pydantic_ai.providers.anthropic import AnthropicProvider
            return AnthropicModel(model, provider=AnthropicProvider(**options))
        from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
        if provider == "openrouter":
            from pydantic_ai.providers.openrouter import OpenRouterProvider as Provider
        elif provider == "ollama":
            from pydantic_ai.providers.ollama import OllamaProvider as Provider
        else:
            from pydantic_ai.providers.openai import OpenAIProvider as Provider
        made = Provider(**options)
        newer = (provider == "openai" and (options["base_url"] or OPENAI_URL).startswith(OPENAI_URL)     # another server may only know the older one
                 and (made.model_profile(model) or {}).get(ONLY_RESPONSES))
        return (OpenAIResponsesModel if newer or api == "responses" else OpenAIChatModel)(model, provider=made)

    from swarm.late_model import LateModel, openai_loaded
    return build() if client is None or openai_loaded() and provider not in _NATIVE else LateModel(model, build)
