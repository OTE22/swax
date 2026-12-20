"""Providers: one spec string -> a Pydantic AI model, so each session can use a different one.

    make_model("ultra")                                   an alias below
    make_model("openrouter:nvidia/nemotron-3-ultra-550b-a55b:free")
    make_model("nvidia/nemotron-3.5-super-vl:free")       a bare id with a "/" is an OpenRouter id
    make_model("openai:gpt-4.1-mini")                     OPENAI_API_KEY
    make_model("ollama:qwen3:8b")                         a local Ollama, OLLAMA_BASE_URL
    make_model("compat:my-model")                         any OpenAI-compatible server: BASE_URL + API_KEY
    make_model("anthropic:claude-sonnet-5-5")             anything else Pydantic AI knows (needs its extra)
    make_model("test") / make_model("test:some answer")   offline fake: answers at once, calls no tools

Keys come from the environment or .env. They are only read, never printed.
"""

from __future__ import annotations

import os
import re

from dotenv import load_dotenv

ALIASES = {
    "super-vl": "openrouter:nvidia/nemotron-3.5-super-vl:free",     # vision + language, 120B
    "ultra": "openrouter:nvidia/nemotron-3-ultra-550b-a55b:free",   # biggest, strongest reasoning
}
_PREFIX = re.compile(r"^([a-z][a-z0-9-]*):(.+)$")
OLLAMA_URL = "http://localhost:11434/v1"


def resolve(spec: str) -> tuple[str, str]:
    """(provider, model id) for a spec. Raises ValueError for an empty one."""
    spec = ALIASES.get(spec.strip(), spec.strip())
    if not spec:
        raise ValueError("empty model name")
    if spec == "test":
        return "test", "ok"
    match = _PREFIX.match(spec)
    if match and "/" not in match.group(1):
        return match.group(1), match.group(2)
    return "openrouter", spec                     # nvidia/nemotron...:free and other OpenRouter ids


def display_name(spec: str) -> str:
    provider, model = resolve(spec)
    return model if provider == "openrouter" else f"{provider}:{model}"


def _key(provider: str, *names: str) -> str:
    for name in names:
        if value := os.environ.get(name):
            return value
    raise ValueError(f"{provider} needs {' or '.join(names)} in the environment or .env")


def make_model(spec: str):
    from pydantic_ai.models.openai import OpenAIChatModel

    load_dotenv()
    provider, model = resolve(spec)
    if provider == "test":
        from pydantic_ai.models.test import TestModel
        return TestModel(call_tools=[], custom_output_text=model)
    if provider == "openrouter":
        from pydantic_ai.providers.openrouter import OpenRouterProvider
        return OpenAIChatModel(model, provider=OpenRouterProvider(
            api_key=_key(provider, "OPENROUTER_API_KEY", "API_KEY"), app_title="swarm-of-agent"))
    if provider == "openai":
        from pydantic_ai.providers.openai import OpenAIProvider
        return OpenAIChatModel(model, provider=OpenAIProvider(
            api_key=_key(provider, "OPENAI_API_KEY"), base_url=os.environ.get("OPENAI_BASE_URL")))
    if provider == "ollama":
        from pydantic_ai.providers.ollama import OllamaProvider
        return OpenAIChatModel(model, provider=OllamaProvider(
            base_url=os.environ.get("OLLAMA_BASE_URL", OLLAMA_URL)))
    if provider == "compat":
        from pydantic_ai.providers.openai import OpenAIProvider
        return OpenAIChatModel(model, provider=OpenAIProvider(
            base_url=_key(provider, "BASE_URL"), api_key=_key(provider, "API_KEY")))
    from pydantic_ai.models import infer_model
    try:
        return infer_model(f"{provider}:{model}")
    except ImportError as exc:
        raise ValueError(f"provider {provider!r} needs its extra: uv add 'pydantic-ai-slim[{provider}]'") from exc
