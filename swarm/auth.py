"""OpenCode-style Provider & Model Catalog, Saved Settings (~/.swax/auth.json),
and Interactive First-Run / `/connect` Setup Wizard.

On any fresh PC where `swax` is installed:
  - Instead of crashing with `openrouter needs OPENROUTER_API_KEY`, `swax` automatically
    opens the interactive provider/model selector.
  - Users choose a provider (OpenRouter, OpenAI, Anthropic, Google Gemini, Groq, Ollama,
    or Custom OpenAI-compatible), pick Free or Paid models (or type any custom model ID),
    and paste their API key once.
  - Keys go to the computer's key store (swarm/vault.py), addresses to `~/.swax/auth.json`, and the chosen
    default model saves to `~/.swax/config.json`, working across every folder on the PC.
"""

from __future__ import annotations

import getpass
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from swarm import paths as _paths
from swarm import vault


@dataclass(frozen=True)
class ModelOption:
    spec: str
    label: str
    tier: str       # "free" | "paid" | "local" | "unknown"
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
        summary="Free and paid models of many makers with one key",
        models=(
            ModelOption("super-vl", "Nemotron 3.5 Super VL (120B, Vision)", "free", "default"),
            ModelOption("ultra", "Nemotron 3 Ultra (550B Reasoning)", "free", "strongest free"),
            ModelOption("free", "Any free model that is up", "free", "OpenRouter picks one"),
            ModelOption("openrouter:recursive/flint-v1.1:free", "Flint 1.1", "free"),
            ModelOption("openrouter:nvidia/nemotron-3.5-lightning:free", "Nemotron 3.5 Lightning", "free"),
            ModelOption("openrouter:anthropic/claude-sonnet-5.6", "Claude Sonnet 5.6 (via OpenRouter)", "paid"),
            ModelOption("openrouter:openai/gpt-4.1", "GPT-4.1 (via OpenRouter)", "paid"),
            ModelOption("openrouter:google/gemini-3.8-flash", "Gemini 3.8 Flash (via OpenRouter)", "paid"),
            ModelOption("openrouter:deepseek/deepseek-chat-v3-0324", "DeepSeek V3", "paid", "low-cost coding"),
        ),
    ),
    ProviderEntry(
        id="openai",
        name="OpenAI",
        env_var="OPENAI_API_KEY",
        base_url_env="OPENAI_BASE_URL",
        key_url="https://platform.openai.com/api-keys",
        summary="GPT models, directly",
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
        summary="Claude models, directly",
        models=(
            ModelOption("anthropic:claude-sonnet-4-6", "Claude Sonnet 4.6", "paid", "best all-round coding"),
            ModelOption("anthropic:claude-opus-4-6", "Claude Opus 4.6", "paid", "hardest architecture"),
            ModelOption("anthropic:claude-haiku-4-5", "Claude Haiku 4.5", "paid", "ultra-fast"),
        ),
    ),
    ProviderEntry(
        id="google",
        name="Google Gemini",
        env_var="GEMINI_API_KEY",
        alt_env_vars=("GOOGLE_API_KEY",),
        key_url="https://aistudio.google.com/apikey",
        summary="Gemini models; may have a free tier",
        models=(
            ModelOption("google:gemini-4-hydrogen", "Gemini 4 Hydrogen", "unknown", "has a free tier with daily limits"),
            ModelOption("google:gemini-3.5-flash-lite", "Gemini 3.5 Flash-Lite", "unknown", "quick, has a free tier with daily limits"),
            ModelOption("google:gemini-4-neon", "Gemini 4 Neon", "paid", "stronger, no free tier"),
        ),
    ),
    ProviderEntry(
        id="groq",
        name="Groq",
        env_var="GROQ_API_KEY",
        key_url="https://console.groq.com/keys",
        summary="Very fast answers; may have a free tier",
        models=(
            ModelOption("groq:llama-3.3-70b-versatile", "Llama 3.3 70B", "unknown", "may have a free tier"),
            ModelOption("groq:qwen-qwq-32b", "Qwen QwQ 32B", "unknown", "may have a free tier"),
        ),
    ),
    ProviderEntry(
        id="ollama",
        name="Ollama (Local)",
        env_var="",
        base_url_env="OLLAMA_BASE_URL",
        default_base_url="http://localhost:11434/v1",
        key_url="https://ollama.com",
        summary="Models on this computer, no key",
        models=(
            ModelOption("ollama:qwen3:8b", "Qwen3 8B (Local)", "local", "fast local"),
            ModelOption("ollama:qwen2.5-coder:14b", "Qwen2.5 Coder 14B (Local)", "local", "strong local coding"),
            ModelOption("ollama:deepseek-r1:8b", "DeepSeek R1 8B (Local)", "local", "local reasoning"),
            ModelOption("ollama:llama3.2", "Llama 3.2 (Local)", "local", "lightweight"),
        ),
    ),
    ProviderEntry(
        id="compat",
        name="Custom OpenAI-Compatible",
        env_var="API_KEY",
        base_url_env="BASE_URL",
        default_base_url="http://localhost:1234/v1",
        summary="Any other server that talks like OpenAI: your own address and key",
        models=(
            ModelOption("compat:deepseek-chat", "Custom / DeepSeek Chat", "unknown", "uses BASE_URL + API_KEY"),
        ),
    ),
    # No models here: these come from the provider itself (swarm/adapters.py).
    ProviderEntry("mistral", "Mistral AI", "MISTRAL_API_KEY", key_url="https://console.mistral.ai/api-keys", summary="Mistral and Codestral models"),
    ProviderEntry("deepseek", "DeepSeek", "DEEPSEEK_API_KEY", key_url="https://platform.deepseek.com/api_keys", summary="DeepSeek models, directly"),
    ProviderEntry("zai", "Z.ai", "ZAI_API_KEY", key_url="https://z.ai/manage-apikey/apikey-list", summary="GLM models"),
    ProviderEntry("opencode", "OpenCode Zen", "OPENCODE_API_KEY", key_url="https://opencode.ai/auth", summary="Models chosen for coding, pay per use"),
    ProviderEntry("opencode-go", "OpenCode Go", "OPENCODE_GO_API_KEY", ("OPENCODE_API_KEY",), key_url="https://opencode.ai/auth", summary="Open models with a monthly plan"),
    ProviderEntry("nvidia", "NVIDIA NIM", "NVIDIA_API_KEY", key_url="https://build.nvidia.com/settings/api-keys", summary="Models hosted by NVIDIA"),
    ProviderEntry("cerebras", "Cerebras", "CEREBRAS_API_KEY", key_url="https://cloud.cerebras.ai", summary="Very fast answers"),
    ProviderEntry("together", "Together AI", "TOGETHER_API_KEY", key_url="https://api.together.ai/settings/api-keys", summary="Open models"),
    ProviderEntry("fireworks", "Fireworks AI", "FIREWORKS_API_KEY", key_url="https://app.fireworks.ai/settings/users/api-keys", summary="Open models"),
    ProviderEntry("siliconflow", "SiliconFlow", "SILICONFLOW_API_KEY", key_url="https://cloud.siliconflow.com/account/ak", summary="Open models"),
    ProviderEntry("lmstudio", "LM Studio (Local)", "", base_url_env="LMSTUDIO_BASE_URL", default_base_url="http://localhost:1234/v1",
                  key_url="https://lmstudio.ai", summary="Models on this computer, no key"),
    ProviderEntry("vllm", "vLLM (Local)", "", base_url_env="VLLM_BASE_URL", default_base_url="http://localhost:8000/v1",
                  key_url="https://docs.vllm.ai", summary="Your own vLLM server, no key"),
    ProviderEntry("llamacpp", "llama.cpp (Local)", "", base_url_env="LLAMACPP_BASE_URL", default_base_url="http://localhost:8080/v1",
                  key_url="https://github.com/ggml-org/llama.cpp", summary="llama-server, LocalAI or MLX on this computer, no key"),
    ProviderEntry("jan", "Jan (Local)", "", base_url_env="JAN_BASE_URL", default_base_url="http://localhost:1337/v1",
                  key_url="https://jan.ai", summary="Models on this computer, no key"),
    ProviderEntry("koboldcpp", "KoboldCpp (Local)", "", base_url_env="KOBOLDCPP_BASE_URL", default_base_url="http://localhost:5001/v1",
                  key_url="https://github.com/LostRuins/koboldcpp", summary="Models on this computer, no key"),
    ProviderEntry("gpt4all", "GPT4All (Local)", "", base_url_env="GPT4ALL_BASE_URL", default_base_url="http://localhost:4891/v1",
                  key_url="https://www.nomic.ai/gpt4all", summary="Models on this computer, no key"),
)

PROVIDER_BY_ID: dict[str, ProviderEntry] = {p.id: p for p in PROVIDERS}


def auth_path() -> Path:
    return _paths.swax_home() / "auth.json"


def config_path() -> Path:
    return _paths.swax_home() / "config.json"


def _write_json_secure(path: Path, data: dict[str, Any], *, secret: bool = False) -> None:
    _paths.write_private(path, json.dumps(data, indent=2, ensure_ascii=False))     # also right when two swax save at once


_read: dict[str, tuple[Any, dict[str, dict[str, str]]]] = {}     # file -> its state, what it said (with the keys)
_new_here: set[str] = set()                                     # saved by this program: wins over an older one in the environment


def _read_object(p: Path) -> dict[str, Any] | None:
    """What is in this file, {} if there is none; None: there is a mistake in it. Raises OSError if it can't be read."""
    for wait in (0.02, 0.05, 0.1, 0.2, 0):
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig").strip() or "{}")
            return raw if isinstance(raw, dict) else None
        except FileNotFoundError:
            return {}
        except PermissionError:                                 # Windows: it is being saved just now. {} here, and the next save would lose everything
            if not wait:
                raise
            time.sleep(wait)
        except (ValueError, RecursionError):
            return None
    return {}


_change_lock = threading.Lock()
_kept: list[tuple[str, str]] = []


@contextmanager
def _changing(p: Path, otherwise: Callable[[], dict[str, Any]] = dict) -> Iterator[dict[str, Any]]:
    """What is in this file, to change: what is in the dict at the end is saved. One window and one thread after the other, or they
    lose each other's work. A file with a mistake in it is put aside first (see kept_config), and `otherwise` is the start."""
    from swarm.budget import _file_lock, _keep_broken

    with _change_lock, _file_lock(p):
        data = _read_object(p)
        if data is None:
            copy = _keep_broken(p)
            if not copy:                                        # a link, a full disk: what is in it would be lost
                raise OSError(f"there is a mistake in {p}, and it could not be put aside. Please repair it")
            _kept.append((p.name, copy))
            data = otherwise()
        yield data
        _write_json_secure(p, data)


def kept_config() -> str:
    """Once: what to tell the user about a file that could not be read and so was replaced, "" if that did not happen."""
    if not _kept:
        return ""
    name, copy = _kept.pop()
    return (f"The settings in {name} could not be read: there is a mistake in the file. It was kept as {copy}, and a new one was started."
            + (" The saved keys are still there; an address of your own has to be set again." if name == "auth.json" else ""))


def _entries(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    from swarm.providers import RENAMED
    return {RENAMED.get(str(k), str(k)): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _in_the_store() -> dict[str, dict[str, Any]]:
    """The providers with a key in the computer's store, for when the file that lists them can't be read."""
    try:
        return {p.id: {"key": "saved"} for p in PROVIDERS if p.env_var and vault.get(p.id)}
    except vault.VaultError:
        return {}


def broken_auth() -> bool:
    try:
        return _read_object(auth_path()) is None
    except OSError:
        return False


def _raw_auth() -> dict[str, dict[str, Any]]:
    try:
        raw = _read_object(auth_path())
    except OSError:
        return {}
    return _in_the_store() if raw is None else _entries(raw)


def _state() -> Any:
    try:
        st = auth_path().stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def load_auth() -> dict[str, dict[str, str]]:
    """Saved provider settings, with their keys. The file only says that there is a key; the key itself is in the
    computer's key store (swarm/vault.py). A key that an older swax wrote into the file is moved there now."""
    path, state = str(auth_path()), _state()
    if path in _read and _read[path][0] == state:
        return {k: dict(v) for k, v in _read[path][1].items()}
    raw = _raw_auth()
    if any(e.get("api_key") for e in raw.values()):
        try:
            for name, entry in raw.items():
                if key := str(entry.get("api_key") or "").strip():
                    vault.put(name, key)                        # reads it back, or raises: then the file stays as it is
                    entry.pop("api_key")
                    entry["key"] = "saved"
            _write_json_secure(auth_path(), raw, secret=True)
            state = _state()
        except (vault.VaultError, OSError):
            raw = _raw_auth()
    out: dict[str, dict[str, str]] = {}
    for name, entry in raw.items():
        entry = dict(entry)
        if entry.pop("key", "") and not entry.get("api_key"):
            try:
                if key := vault.get(name):
                    entry["api_key"] = key
            except vault.VaultError:
                state = object()                                # not to be remembered: ask again next time
        out[name] = entry
    _read[path] = (state, out)
    return {k: dict(v) for k, v in out.items()}


def save_provider_credentials(
    provider_id: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> Path:
    """Keep a provider's API key in the computer's key store, and its address in `~/.swax/auth.json`.
    Raises vault.VaultError if there is no such store: a key is never written into a file."""
    load_auth()                                                 # moves the keys of an older swax first
    key = (api_key or "").strip()
    before = vault.get(provider_id) if key else ""
    try:
        with _changing(auth_path(), _in_the_store) as raw:
            data = _entries(raw)
            entry = dict(data.get(provider_id) or {})
            if key:
                vault.put(provider_id, key)
                entry.pop("api_key", None)
                entry["key"] = "saved"
                entry["changed"] = str(time.time())             # so that other swax windows notice
            if base_url is not None and base_url.strip():
                entry["base_url"] = base_url.strip()
            data[provider_id] = entry
            raw.clear()
            raw.update(data)
    except OSError:
        _put_back(provider_id, key, before)
        raise
    if key:
        _new_here.add(provider_id)
    apply_saved_auth_to_env(overwrite=True, only_provider=provider_id)
    return auth_path()


def _put_back(provider_id: str, now: str, before: str) -> None:
    """The file could not be saved: the store has the key again that it had."""
    try:
        if before and now != before:
            vault.put(provider_id, before)
        elif now and not before:
            vault.drop(provider_id)
    except vault.VaultError:
        pass


def remove_provider_credentials(provider_id: str) -> bool:
    """Delete a provider's saved key / base URL. True if one was saved.

    Environment variables and `.env` are not touched: a key set there still applies.
    """
    if provider_id not in _raw_auth():
        return False
    before = ""
    try:
        with _changing(auth_path(), _in_the_store) as raw:
            data = _entries(raw)
            if data.get(provider_id, {}).get("key"):
                before = vault.get(provider_id)
                vault.drop(provider_id)                         # first: if it fails, nothing says that the key is gone
            data.pop(provider_id, None)
            raw.clear()
            raw.update(data)
    except OSError:
        _put_back(provider_id, "", before)
        raise
    _new_here.discard(provider_id)
    return True


def key_for(provider_id: str, *names: str) -> str:
    """The key to use: from the environment (names[0]), then the saved one, then the other names. A key that was just
    saved in this program comes first. "" if there is none."""
    main, *others = names
    saved = "" if _in_a_unit_test() else str((load_auth().get(provider_id) or {}).get("api_key") or "")
    env = lambda name: os.environ.get(name, "").strip()         # `KEY= ` in .env is no key
    tries = [saved, env(main)] if provider_id in _new_here else [env(main), saved]
    return next(filter(None, [*tries, *map(env, others)]), "")


def address_of(provider_id: str) -> str:
    """The address that was set for this provider, or "" if it is the usual one."""
    prov = PROVIDER_BY_ID.get(provider_id)
    if prov is None or not prov.base_url_env:
        return ""
    saved = "" if _in_a_unit_test() else str((_raw_auth().get(provider_id) or {}).get("base_url") or "")
    return os.environ.get(prov.base_url_env, "").strip() or saved.strip()


def _in_a_unit_test() -> bool:
    """Never let the developer's own keys into a test that has no swax folder of its own."""
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"))


def key_source(provider_id: str) -> str:
    """Where this provider's key comes from: 'saved', 'env', 'none needed' or ''."""
    prov = PROVIDER_BY_ID.get(provider_id)
    if prov is None:
        return ""
    if not prov.env_var:
        return "none needed"
    if (load_auth().get(provider_id) or {}).get("api_key"):
        return "saved"
    if any(os.environ.get(v, "").strip() for v in (prov.env_var, *prov.alt_env_vars)):
        return "env"
    return ""


def two_keys(provider_id: str) -> str:
    """Which of two different keys counts, "" unless there is one in the environment (or .env) and another saved one."""
    prov = PROVIDER_BY_ID.get(provider_id)
    env = os.environ.get(prov.env_var, "") if prov and prov.env_var else ""
    saved = "" if _in_a_unit_test() else str((load_auth().get(provider_id) or {}).get("api_key") or "")
    if not env or not saved or env == saved:
        return ""
    when = "from the next start on, " if provider_id in _new_here else ""
    return f"{when}{prov.env_var} from the environment or .env is used, not the saved key. Remove it there to use the saved one"


def load_config() -> dict[str, Any]:
    try:
        return _read_object(config_path()) or {}
    except OSError:
        return {}


def changing_config():
    """The settings, to change, in a `with`: see _changing."""
    return _changing(config_path())


def load_default_model() -> str | None:
    cfg = load_config()
    val = str(cfg.get("default_model") or "").strip()
    return val or None


def save_default_model(spec: str) -> Path:
    with changing_config() as cfg:
        cfg["default_model"] = spec.strip()
    return config_path()


def apply_saved_auth_to_env(*, overwrite: bool = False, only_provider: str | None = None) -> None:
    """The saved addresses (not the keys: every program swax starts would get them) as environment variables."""
    if _in_a_unit_test():
        return
    for pid, entry in _raw_auth().items():
        prov = PROVIDER_BY_ID.get(pid)
        url = str(entry.get("base_url") or "").strip()
        if (only_provider and pid != only_provider) or prov is None or not prov.base_url_env or not url:
            continue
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
        if os.environ.get(var, "").strip():
            return True
    return False


def unknown_provider(spec: str) -> str:
    """What is wrong with a model such as `nosuch:x`, or "". Without this it looks as if only a key were missing."""
    from swarm.providers import resolve
    try:
        provider, _ = resolve(spec)
    except ValueError:
        return "The model name is empty."
    if provider == "test" or provider in PROVIDER_BY_ID:
        return ""
    return f"There is no provider {provider!r}. The providers are: {', '.join(PROVIDER_BY_ID)}."


def has_credentials_for(spec: str) -> bool:
    """Return True if `make_model(spec)` has the required API key/config available."""
    from swarm.paths import load_env
    from swarm.providers import resolve

    load_env()
    apply_saved_auth_to_env()
    try:
        provider, _ = resolve(spec)
    except ValueError:
        return False
    if provider in ("test", "ollama"):
        return True
    if provider == "compat":
        return bool(os.environ.get("BASE_URL") and key_for("compat", "API_KEY"))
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
                      f"It is kept in {vault.name()}, so swax works in every folder.",
                      title=f"⚡ {header}", border_style="bright_cyan"))
    else:
        c.print(Panel(f"Select a provider, choose a Free or Paid model, and paste your API key.\n"
                      f"It is kept in {vault.name()}.",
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
        raw_p = input_fn(f"\nChoose provider [1-{len(PROVIDERS)}, default 1 = OpenRouter]: ").strip()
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
        badge = {"free": "[green]FREE[/]", "local": "[green]LOCAL[/]", "paid": "[yellow]PAID[/]"}.get(m.tier, "")
        mtbl.add_row(str(idx), m.label, badge, m.spec, m.note)
    c.print()
    c.print(mtbl)

    ask = f"Choose model [1-{len(models)}, or type any custom model ID, default 1]: " if models else f"Type the id of a {prov.name} model: "
    try:
        raw_m = input_fn(f"\n{ask}").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not raw_m and not models:
        c.print("[yellow]No model entered. Setup cancelled.[/]")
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

    try:
        save_provider_credentials(prov.id, api_key=api_key, base_url=base_url)
    except vault.VaultError as exc:
        c.print(f"[red]{exc}[/] The variable is {prov.env_var}.")
        return None
    save_default_model(chosen_spec)
    c.print(f"\n[green]✓ Connected {prov.name} · default model set to [bold]{chosen_spec}[/bold][/]")
    c.print(f"[dim]Key -> {vault.name()}  |  settings -> {auth_path()}  |  config -> {config_path()}[/]\n")
    return chosen_spec
