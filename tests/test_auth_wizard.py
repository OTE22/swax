"""Tests for OpenCode-style provider/model selector, Free/Paid catalog, and `~/.swax/auth.json` store."""

from __future__ import annotations

import os

from swarm import auth, providers
from swarm.cli import app as cli_app
from swarm.cli import docs as cli_docs


def test_wizard_openrouter_free_saves_key_and_default_model(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("API_KEY", raising=False)

    # Provider 1 (OpenRouter) -> Tier 1 (Free) -> Model 2 (ultra) -> paste API key
    answers = iter(["1", "1", "2"])
    secrets = iter(["sk-or-v1-demo-secret-key"])

    picked = auth.run_setup_wizard(
        reason="First-time setup",
        input_fn=lambda _: next(answers),
        secret_fn=lambda _: next(secrets),
    )
    assert picked == "ultra"
    assert auth.load_default_model() == "ultra"
    assert auth.load_auth()["openrouter"]["api_key"] == "sk-or-v1-demo-secret-key"
    assert "OPENROUTER_API_KEY" not in os.environ                       # other programs would get it
    assert auth.key_for("openrouter", "OPENROUTER_API_KEY") == "sk-or-v1-demo-secret-key"
    assert auth.has_credentials_for("ultra") is True


def test_wizard_openai_paid_and_providers_make_model_uses_saved_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(providers, "load_dotenv", lambda: None)

    # Provider 2 (OpenAI) -> Model 2 (openai:gpt-4.1-mini) -> blank base URL -> paste key
    answers = iter(["2", "2", ""])
    secrets = iter(["sk-openai-saved-test"])

    picked = auth.run_setup_wizard(
        input_fn=lambda _: next(answers),
        secret_fn=lambda _: next(secrets),
    )
    assert picked == "openai:gpt-4.1-mini"

    # Even if env var is cleared later, make_model() reloads it from ~/.swax/auth.json!
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    m = providers.make_model("openai:gpt-4.1-mini")
    assert m.model_name == "gpt-4.1-mini"


def test_wizard_ollama_local_free_needs_no_api_key(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    # Provider 6 (Ollama) -> Model 1 (ollama:qwen3:8b) -> default URL
    answers = iter(["6", "1", ""])

    def _should_not_ask(_):
        raise AssertionError("Ollama must not prompt for an API key")

    picked = auth.run_setup_wizard(input_fn=lambda _: next(answers), secret_fn=_should_not_ask)
    assert picked == "ollama:qwen3:8b"
    assert auth.has_credentials_for("ollama:qwen3:8b") is True


def test_catalog_free_paid_filters_and_connect_command_registered():
    free = auth.all_catalog_models("free")
    paid = auth.all_catalog_models("paid")
    assert len(free) >= 5 and all(m.tier == "free" for _, m in free)
    assert len(paid) >= 5 and all(m.tier == "paid" for _, m in paid)
    assert "/provider" in cli_app.COMMANDS and cli_app.ARG_ALIASES["/connect"] == ("/provider", "connect")
    assert cli_docs.get_command_doc("/provider", aliases=cli_app.ALIASES) is not None
    args = cli_app.parse_args(["--setup"])
    assert args.run_setup is True
