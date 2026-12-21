"""OpenCode-style Provider & Model Catalog, Global Credential Store (~/.swax/auth.json),
and Interactive First-Run / `/connect` Setup Wizard.

On any fresh PC where `swax` is installed:
  - Instead of crashing with `openrouter needs OPENROUTER_API_KEY`, `swax` automatically
    opens the interactive provider/model selector.
  - Users choose a provider (OpenRouter, OpenAI, Anthropic, Google Gemini, Groq, Ollama,
    or Custom OpenAI-compatible), pick Free or Paid models (or type any custom model ID),
    and paste their API key once.
  - Credentials save to `~/.swax/auth.json` (0600 on Unix) and the chosen default model
    saves to `~/.swax/config.json`, working across every folder on the PC.
"""

from __future__ import annotations

import getpass
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from swarm import paths as _paths


@dataclass(frozen=True)
class ModelOption:
    spec: str
    label: str
    tier: str       # "free" | "paid"
    note: str = ""


@dataclass(frozen=True)
class ProviderEntry:
    id: str
    name: str
    env_var: str                # primary env var for API key ("" if none needed, e.g. ollama)
    alt_env_vars: tuple[str, ...] = ()
    base_url_env: str = ""      # optional base URL env var (ollama / compat)
    default_base_url: str = ""
    key_url: str = ""           # where to get an API key
    summary: str = ""
    models: tuple[ModelOption, ...] = ()


PROVIDERS: tuple[ProviderEntry, ...] = (
    ProviderEntry(
        id="openrouter",
        name="OpenRouter",
        env_var="OPENROUTER_API_KEY",
        alt_env_vars=("API_KEY",),
        key_url="https://openrouter.ai/keys",
        summary="Free & Paid models via one key (Nemotron, Claude, GPT, Gemini, DeepSeek, Qwen)",
        models=(
            ModelOption("super-vl", "Nemotron 3.5 Super VL (120B, Vision)", "free", "default"),
            ModelOption("ultra", "Nemotron 3 Ultra (550B Reasoning)", "free", "strongest free"),
            ModelOption("openrouter:qwen/qwen3-coder:free", "Qwen3 Coder", "free", "fast coding"),
            ModelOption("openrouter:deepseek/deepseek-r1:free", "DeepSeek R1", "free", "deep reasoning"),
            ModelOption("openrouter:meta-llama/llama-3.3-70b-instruct:free", "Llama 3.3 70B Instruct", "free", "general"),
            ModelOption("openrouter:anthropic/claude-sonnet-4-5", "Claude Sonnet 4.5 (via OpenRouter)", "paid", "top coding"),
            ModelOption("openrouter:openai/gpt-4.1", "GPT-4.1 (via OpenRouter)", "paid", "1M context"),
            ModelOption("openrouter:google/gemini-2.5-pro", "Gemini 2.5 Pro (via OpenRouter)", "paid", "reasoning + code"),
            ModelOption("openrouter:deepseek/deepseek-chat-v3-0324", "DeepSeek V3", "paid", "low-cost coding"),
        ),
    ),
    ProviderEntry(
        id="openai",
        name="OpenAI",
        env_var="OPENAI_API_KEY",
        base_url_env="OPENAI_BASE_URL",
        key_url="https://platform.openai.com/api-keys",
        summary="GPT-4.1, GPT-4o, o3, o4-mini",
        models=(
            ModelOption("openai:gpt-4.1", "GPT-4.1", "paid", "flagship coding"),
            ModelOption("openai:gpt-4.1-mini", "GPT-4.1 Mini", "paid", "fast & affordable"),
            ModelOption("openai:gpt-4o", "GPT-4o", "paid", "multimodal"),
            ModelOption("openai:o4-mini", "o4-mini", "paid", "fast reasoning"),
            ModelOption("openai:o3", "o3", "paid", "deep reasoning"),
        ),
    ),
    ProviderEntry(
        id="anthropic",
        name="Anthropic",
        env_var="ANTHROPIC_API_KEY",
        key_url="https://console.anthropic.com/settings/keys",
        summary="Claude Sonnet 4.6, Opus 4.6, Haiku 4.5",
        models=(
            ModelOption("anthropic:claude-sonnet-4-6", "Claude Sonnet 4.6", "paid", "best all-round coding"),
            ModelOption("anthropic:claude-opus-4-6", "Claude Opus 4.6", "paid", "hardest architecture"),
            ModelOption("anthropic:claude-haiku-4-5", "Claude Haiku 4.5", "paid", "ultra-fast"),
        ),
    ),
    ProviderEntry(
        id="google-gla",
        name="Google Gemini",
        env_var="GEMINI_API_KEY",
        key_url="https://aistudio.google.com/apikey",
        summary="Gemini 2.5 Flash (free tier + paid) & Gemini 2.5 Pro",
        models=(
            ModelOption("google-gla:gemini-2.5-flash", "Gemini 2.5 Flash", "free", "generous free tier + fast"),
            ModelOption("google-gla:gemini-2.5-pro", "Gemini 2.5 Pro", "paid", "top reasoning & long context"),
        ),
    ),
    ProviderEntry(
        id="groq",
        name="Groq",
        env_var="GROQ_API_KEY",
        key_url="https://console.groq.com/keys",
        summary="Ultra-fast LPU inference (free tier available)",
        models=(
            ModelOption("groq:llama-3.3-70b-versatile", "Llama 3.3 70B", "free", "free tier, blazing fast"),
            ModelOption("groq:qwen-qwq-32b", "Qwen QwQ 32B", "free", "fast reasoning"),
        ),
    ),
    ProviderEntry(
        id="ollama",
        name="Ollama (Local)",
        env_var="",
        base_url_env="OLLAMA_BASE_URL",
        default_base_url="http://localhost:11434/v1",
        key_url="https://ollama.com",
        summary="100% Free & offline local models (no API key required)",
        models=(
            ModelOption("ollama:qwen3:8b", "Qwen3 8B (Local)", "free", "fast local"),
            ModelOption("ollama:qwen2.5-coder:14b", "Qwen2.5 Coder 14B (Local)", "free", "strong local coding"),
            ModelOption("ollama:deepseek-r1:8b", "DeepSeek R1 8B (Local)", "free", "local reasoning"),
            ModelOption("ollama:llama3.2", "Llama 3.2 (Local)", "free", "lightweight"),
        ),
    ),
    ProviderEntry(
        id="compat",
        name="Custom OpenAI-Compatible",
        env_var="API_KEY",
        base_url_env="BASE_URL",
        default_base_url="http://localhost:1234/v1",
        summary="LM Studio, vLLM, DeepSeek Direct, Together, Fireworks, etc.",
        models=(
            ModelOption("compat:deepseek-chat", "Custom / DeepSeek Chat", "paid", "uses BASE_URL + API_KEY"),
        ),
    ),
)

PROVIDER_BY_ID: dict[str, ProviderEntry] = {p.id: p for p in PROVIDERS}


def auth_path() -> Path:
    return _paths.swax_home() / "auth.json"


def config_path() -> Path:
    return _paths.swax_home() / "config.json"


def _write_json_secure(path: Path, data: dict[str, Any], *, secret: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    if secret and os.name != "nt":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def load_auth() -> dict[str, dict[str, str]]:
    """Load saved provider credentials from `~/.swax/auth.json`."""
    try:
        p = auth_path()
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def save_provider_credentials(
    provider_id: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> Path:
    """Persist a provider's API key / base URL in `~/.swax/auth.json` and export to `os.environ`."""
    data = load_auth()
    entry = dict(data.get(provider_id) or {})
    if api_key is not None and api_key.strip():
        entry["api_key"] = api_key.strip()
    if base_url is not None and base_url.strip():
        entry["base_url"] = base_url.strip()
    data[provider_id] = entry
    p = auth_path()
    _write_json_secure(p, data, secret=True)
    apply_saved_auth_to_env(overwrite=True, only_provider=provider_id)
    return p


def remove_provider_credentials(provider_id: str) -> bool:
    """Delete a provider's saved key / base URL from `~/.swax/auth.json`. True if one was saved.

    Environment variables and `.env` are not touched: a key set there still applies.
    """
    data = load_auth()
    if provider_id not in data:
        return False
    entry = data.pop(provider_id)
    _write_json_secure(auth_path(), data, secret=True)
    prov = PROVIDER_BY_ID.get(provider_id)
    if prov and prov.env_var and os.environ.get(prov.env_var) == entry.get("api_key"):
        os.environ.pop(prov.env_var, None)        # it came from auth.json, so it goes with it
    return True


def key_source(provider_id: str) -> str:
    """Where this provider's key comes from: 'saved', 'env', 'none needed' or ''."""
    prov = PROVIDER_BY_ID.get(provider_id)
    if prov is None:
        return ""
    if not prov.env_var:
        return "none needed"
    if (load_auth().get(provider_id) or {}).get("api_key"):
        return "saved"
    if any(os.environ.get(v) for v in (prov.env_var, *prov.alt_env_vars)):
        return "env"
    return ""


def load_config() -> dict[str, Any]:
    try:
        p = config_path()
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return {}


def load_default_model() -> str | None:
    cfg = load_config()
    val = str(cfg.get("default_model") or "").strip()
    return val or None


def save_default_model(spec: str) -> Path:
    cfg = load_config()
    cfg["default_model"] = spec.strip()
    p = config_path()
    _write_json_secure(p, cfg, secret=False)
    return p


def apply_saved_auth_to_env(*, overwrite: bool = False, only_provider: str | None = None) -> None:
    """Populate `os.environ` from `~/.swax/auth.json` (never clobbering existing env vars unless overwrite=True)."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"):
        return  # never leak the developer's real ~/.swax/auth.json into isolated unit tests
    data = load_auth()
    for pid, creds in data.items():
        if only_provider and pid != only_provider:
            continue
        prov = PROVIDER_BY_ID.get(pid)
        if prov is None:
            continue
        key = str(creds.get("api_key") or "").strip()
        url = str(creds.get("base_url") or "").strip()
        if key and prov.env_var:
            if overwrite or not os.environ.get(prov.env_var):
                os.environ[prov.env_var] = key
        if url and prov.base_url_env:
            if overwrite or not os.environ.get(prov.base_url_env):
                os.environ[prov.base_url_env] = url


def provider_is_configured(provider_id: str) -> bool:
    """True if this provider has a saved or env API key (or needs none, like ollama)."""
    prov = PROVIDER_BY_ID.get(provider_id)
    if prov is None:
        return False
    if not prov.env_var:
        return True
    saved = load_auth().get(provider_id) or {}
    if saved.get("api_key"):
        return True
    for var in (prov.env_var, *prov.alt_env_vars):
        if os.environ.get(var):
            return True
    return False


def has_credentials_for(spec: str) -> bool:
    """Return True if `make_model(spec)` has the required API key/config available."""
    from dotenv import load_dotenv
    from swarm.providers import resolve

    load_dotenv()
    apply_saved_auth_to_env()
    try:
        provider, _ = resolve(spec)
    except ValueError:
        return False
    if provider in ("test", "ollama"):
        return True
    if provider == "compat":
        return bool(os.environ.get("BASE_URL") and os.environ.get("API_KEY"))
    return provider_is_configured(provider)


def all_catalog_models(tier: str = "all") -> list[tuple[ProviderEntry, ModelOption]]:
    """Return `[(provider, model), ...]` filtered by tier: `'free' | 'paid' | 'all'`."""
    t = tier.strip().lower()
    out: list[tuple[ProviderEntry, ModelOption]] = []
    for p in PROVIDERS:
        for m in p.models:
            if t == "all" or m.tier == t:
                out.append((p, m))
    return out


# -------------------------------------------- Interactive Setup Wizard ---

def run_setup_wizard(
    *,
    reason: str = "",
    input_fn: Callable[[str], str] = input,
    secret_fn: Callable[[str], str] = getpass.getpass,
    console=None,
) -> str | None:
    """OpenCode-style interactive provider/model/API-key selector.

    Returns the chosen model spec (e.g. 'super-vl', 'openai:gpt-4.1', 'ollama:qwen3:8b'),
    or None if the user cancelled.
    """
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    c = console or Console()
    header = "Welcome to swax — Choose Your Provider & Model"
    if reason:
        c.print(Panel(f"[yellow]{reason}[/]\nSelect a provider, choose a Free or Paid model, and paste your API key.\n"
                      f"Saved globally to [cyan]{auth_path()}[/] so swax works in every folder.",
                      title=f"⚡ {header}", border_style="bright_cyan"))
    else:
        c.print(Panel(f"Select a provider, choose a Free or Paid model, and paste your API key.\n"
                      f"Saved globally to [cyan]{auth_path()}[/].",
                      title=f"⚡ {header}", border_style="bright_cyan"))

    # Step 1: Choose Provider
    ptbl = Table(show_header=True, header_style="bold cyan", box=None, pad_edge=False)
    ptbl.add_column("#", style="bold magenta", width=3)
    ptbl.add_column("Provider", style="bold")
    ptbl.add_column("Status", width=12)
    ptbl.add_column("Details", style="dim")
    for idx, p in enumerate(PROVIDERS, 1):
        status = "[green]✓ ready[/]" if provider_is_configured(p.id) else "[dim]needs key[/]"
        ptbl.add_row(str(idx), p.name, status, p.summary)
    c.print(ptbl)

    try:
        raw_p = input_fn("\nChoose provider [1-7, default 1 = OpenRouter]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw_p:
        prov = PROVIDERS[0]
    elif raw_p.isdigit() and 1 <= int(raw_p) <= len(PROVIDERS):
        prov = PROVIDERS[int(raw_p) - 1]
    elif raw_p.lower() in PROVIDER_BY_ID:
        prov = PROVIDER_BY_ID[raw_p.lower()]
    else:
        c.print(f"[red]Unknown provider {raw_p!r}.[/]")
        return None

    # Step 2: Filter Free vs Paid if provider has both
    has_free = any(m.tier == "free" for m in prov.models)
    has_paid = any(m.tier == "paid" for m in prov.models)
    models = list(prov.models)
    if has_free and has_paid:
        c.print(f"\n[bold]{prov.name}[/] offers both [green]Free[/] and [yellow]Paid[/] models:")
        c.print("  [bold magenta]1[/] Free models   [bold magenta]2[/] Paid models   [bold magenta]3[/] All models")
        try:
            tier_choice = input_fn("Choose tier [1-3, default 1 = Free]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return None
        if tier_choice in ("", "1", "free"):
            models = [m for m in prov.models if m.tier == "free"]
        elif tier_choice in ("2", "paid"):
            models = [m for m in prov.models if m.tier == "paid"]

    # Step 3: Choose Model (or custom ID)
    mtbl = Table(show_header=True, header_style="bold cyan", box=None, pad_edge=False)
    mtbl.add_column("#", style="bold magenta", width=3)
    mtbl.add_column("Model", style="bold")
    mtbl.add_column("Tier", width=6)
    mtbl.add_column("Spec", style="dim")
    mtbl.add_column("Note", style="dim")
    for idx, m in enumerate(models, 1):
        badge = "[green]FREE[/]" if m.tier == "free" else "[yellow]PAID[/]"
        mtbl.add_row(str(idx), m.label, badge, m.spec, m.note)
    c.print()
    c.print(mtbl)

    try:
        raw_m = input_fn(f"\nChoose model [1-{len(models)}, or type any custom model ID, default 1]: ").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw_m:
        chosen_spec = models[0].spec
    elif raw_m.isdigit() and 1 <= int(raw_m) <= len(models):
        chosen_spec = models[int(raw_m) - 1].spec
    else:
        chosen_spec = raw_m if ":" in raw_m else f"{prov.id}:{raw_m}"

    # Step 4: Paste API Key / Base URL
    base_url: str | None = None
    if prov.base_url_env:
        existing_url = (load_auth().get(prov.id) or {}).get("base_url") or os.environ.get(prov.base_url_env) or prov.default_base_url
        try:
            u = input_fn(f"{prov.name} Base URL [default {existing_url}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        base_url = u or existing_url

    api_key: str | None = None
    if prov.env_var:
        already = provider_is_configured(prov.id)
        if prov.key_url:
            c.print(f"[dim]Get your {prov.name} API key at: {prov.key_url}[/]")
        prompt_str = (
            f"Paste {prov.name} API key ({prov.env_var}) [Enter to keep saved key]: "
            if already else f"Paste {prov.name} API key ({prov.env_var}): "
        )
        try:
            entered = secret_fn(prompt_str).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if entered:
            api_key = entered
        elif not already:
            c.print(f"[yellow]No API key entered for {prov.name}. Setup cancelled.[/]")
            return None

    save_provider_credentials(prov.id, api_key=api_key, base_url=base_url)
    save_default_model(chosen_spec)
    c.print(f"\n[green]✓ Connected {prov.name} · default model set to [bold]{chosen_spec}[/bold][/]")
    c.print(f"[dim]Saved credentials -> {auth_path()}  |  config -> {config_path()}[/]\n")
    return chosen_spec
