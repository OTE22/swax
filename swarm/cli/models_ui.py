"""OpenCode-style /models and /connect: searchable pickers, keys asked only when needed.

    /models    every model (curated + OpenRouter live + local Ollama), recent first.
               Tab filters All / Free / Paid / Connected. Pick one whose provider has no
               key yet and the key is asked for right there (masked), then saved.
    /connect   every provider and whether it has a key. Pick one to paste a key (or a base
               URL for Ollama / custom servers), replace or remove it, then choose a model.

Both return a model spec for the caller to switch to, or None if cancelled. Keys go to
~/.swax/auth.json through swarm.auth, never to the screen.
"""

from __future__ import annotations

from swarm import auth, catalog
from swarm.cli.picker import Choice, Typed, ask_secret, ask_text, pick

TABS = [
    ("All", None),
    ("Free", lambda c: c.badge == "FREE"),
    ("Paid", lambda c: c.badge == "PAID"),
    ("Connected", lambda c: c.status.startswith("✓")),
]
TAB_INDEX = {"all": 0, "free": 1, "paid": 2, "connected": 3}


def _provider_of(spec: str):
    from swarm.providers import resolve
    try:
        pid, _ = resolve(spec)
    except ValueError:
        return None
    return auth.PROVIDER_BY_ID.get(pid)


def _status(provider_id: str) -> str:
    source = auth.key_source(provider_id)
    if source == "none needed":
        return "✓ local"
    return "✓ key" if source else "key needed"


def model_choices(entries: list[catalog.Entry], recent: list[str], active: str | None) -> list[Choice]:
    names = {p.id: p.name for p in auth.PROVIDERS}
    status = {pid: _status(pid) for pid in names}
    by_spec = {}
    for e in entries:
        by_spec.setdefault(e.spec, e)

    def choice(e: catalog.Entry, group: str) -> Choice:
        is_active = bool(active) and catalog.same_model(e.spec, active)
        detail = " · ".join(filter(None, [e.spec, e.note, "active" if is_active else ""]))
        return Choice(e.spec, e.label, detail, group, "FREE" if e.tier == "free" else "PAID",
                      status.get(e.provider, ""), keywords=f"{e.provider} {names.get(e.provider, '')}")

    out = []
    for spec in recent:
        e = next((x for x in entries if catalog.same_model(x.spec, spec)), None) or \
            catalog.Entry(spec, spec, getattr(_provider_of(spec), "id", ""), "paid", "custom")
        out.append(choice(e, "Recent"))
    for e in entries:
        group = names.get(e.provider, e.provider)
        if e.source == "live":
            group += " · all models"
        out.append(choice(e, group))
    return out


def choose_model(*, active: str | None = None, tab: str = "all", provider: str | None = None,
                 console=None, input=None, output=None, live: bool = True) -> str | None:
    """The /models picker. Returns the chosen spec (its key is set up), or None."""
    entries, status = catalog.all_models(live=live)
    if provider:
        entries = [e for e in entries if e.provider == provider]
    choices = model_choices(entries, [] if provider else catalog.recent_models(), active)
    title = "Select model" + (f" · {auth.PROVIDER_BY_ID[provider].name}" if provider in auth.PROVIDER_BY_ID else "")
    picked = pick(title, choices, tabs=TABS, tab=TAB_INDEX.get(tab, 0), hint=status, allow_typed=True,
                  input=input, output=output)
    if picked is None:
        return None
    spec = str(picked)
    if isinstance(picked, Typed) and ":" not in spec and "/" not in spec and provider:
        spec = f"{provider}:{spec}"                  # a bare id typed inside one provider's list
    if not ensure_key(spec, console=console, input=input, output=output):
        return None
    return spec


def ensure_key(spec: str, *, console=None, input=None, output=None) -> bool:
    """True when the model's provider can be used; asks for the key (once) when it can't."""
    if auth.has_credentials_for(spec):
        return True
    prov = _provider_of(spec)
    if prov is None:
        return True                                 # e.g. anthropic:..: make_model gives the clear error
    return connect_provider(prov, console=console, input=input, output=output)


def connect_provider(prov: auth.ProviderEntry, *, console=None, input=None, output=None) -> bool:
    """Ask for this provider's base URL (if it has one) and key, and save them. False if cancelled."""
    say = console.print if console is not None else print
    base_url = None
    if prov.base_url_env:
        current = (auth.load_auth().get(prov.id) or {}).get("base_url") or prov.default_base_url
        base_url = ask_text(f"{prov.name} base URL", current, input=input, output=output)
        if base_url is None:
            return False
    key = None
    if prov.env_var:
        if prov.key_url:
            say(f"  Get a {prov.name} API key at {prov.key_url}")
        keep = auth.key_source(prov.id) in ("saved", "env")
        key = ask_secret(f"{prov.name} API key" + (" (Enter keeps the current one)" if keep else ""),
                         input=input, output=output)
        if not key and not keep:
            say("  No key entered: nothing was saved.")
            return False
    auth.save_provider_credentials(prov.id, api_key=key or None, base_url=base_url)
    say(f"  ✓ {prov.name} connected · saved to {auth.auth_path()}")
    return True


def provider_choices() -> list[Choice]:
    out = []
    for p in auth.PROVIDERS:
        source = auth.key_source(p.id)
        status = {"saved": "✓ key saved", "env": "✓ key from env", "none needed": "✓ no key needed"}.get(source, "not connected")
        group = "Connected" if source else "Add a provider"
        out.append(Choice(p.id, p.name, p.summary, group, status=status, keywords=p.id))
    out.sort(key=lambda c: c.group != "Connected")
    return out


def connect(*, active: str | None = None, console=None, input=None, output=None) -> str | None:
    """The /connect flow: pick a provider, set its key, then pick one of its models."""
    say = console.print if console is not None else print
    pid = pick("Connect a provider", provider_choices(), hint=f"keys are saved in {auth.auth_path()}",
               input=input, output=output)
    if pid is None:
        return None
    prov = auth.PROVIDER_BY_ID[pid]
    source = auth.key_source(pid)
    if source in ("saved", "env"):
        actions = [Choice("models", f"Choose a {prov.name} model"),
                   Choice("replace", "Replace the API key")]
        if source == "saved":
            actions.append(Choice("remove", "Remove the saved API key"))
        action = pick(prov.name, actions, input=input, output=output)
        if action is None:
            return None
        if action == "remove":
            auth.remove_provider_credentials(pid)
            still = auth.key_source(pid)
            say(f"  Removed the saved {prov.name} key." + (" A key from the environment / .env still applies." if still else ""))
            return None
        if action == "replace" and not connect_provider(prov, console=console, input=input, output=output):
            return None
    elif not connect_provider(prov, console=console, input=input, output=output):
        return None
    return choose_model(active=active, provider=pid, console=console, input=input, output=output)
