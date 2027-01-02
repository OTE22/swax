"""OpenCode-style /list and /provider connect: searchable pickers, keys asked only when needed.

    /list      every model (those of your providers, OpenRouter, local ones), recent first.
               Tab filters All / Free / Paid / Plan / Local / Connected. Pick one whose provider has no
               key yet and the key is asked for right there (masked), then saved.
    connect    every provider and whether it has a key. Pick one to paste a key (or a base
               URL for Ollama / custom servers), replace or remove it, then choose a model.

Both return a model spec for the caller to switch to, or None if cancelled. Keys go to
the computer's key store through swarm.auth, never to the screen.
"""

from __future__ import annotations

from swarm import adapters, auth, catalog, vault
from swarm.cli.picker import Choice, Typed, ask_secret, ask_text, pick

TABS = [
    ("All", None),
    ("Free", lambda c: c.badge == "FREE"),
    ("Paid", lambda c: c.badge == "PAID"),
    ("Plan", lambda c: c.badge == "PLAN"),
    ("Local", lambda c: c.badge == "LOCAL"),
    ("Connected", lambda c: c.status.startswith("✓")),
]
TAB_INDEX = {"all": 0, "free": 1, "paid": 2, "plan": 3, "local": 4, "connected": 5}


def _say(console):
    """Prints a text as it is: what a server or a system says can have [brackets] in it."""
    from rich.markup import escape
    return (lambda text: console.print(escape(text))) if console is not None else print


def _provider_of(spec: str):
    from swarm.providers import resolve
    try:
        pid, _ = resolve(spec)
    except ValueError:
        return None
    return auth.PROVIDER_BY_ID.get(pid)


def _status(provider_id: str) -> str:
    if provider_id not in adapters.ADAPTERS:
        return ""
    if adapters.ready(provider_id):
        return "✓ local" if adapters.ADAPTERS[provider_id].local else "✓ key"
    state = adapters.status(provider_id).state
    return "key needed" if state == adapters.MISSING else state


def price(m: adapters.Model | None) -> str:
    if m is None or m.input is None or m.output is None or not (m.input or m.output):
        return ""
    return f"${m.input:.4g} in, ${m.output:.4g} out per 1M"


def abilities(m: adapters.Model | None) -> str:
    return ", ".join(name for name in ("tools", "vision", "reasoning") if m is not None and getattr(m, name))


def model_choices(entries: list[catalog.Entry], recent: list[str], active: str | None) -> list[Choice]:
    names = {p.id: p.name for p in auth.PROVIDERS}
    status = {pid: _status(pid) for pid in names}
    by_spec = {}
    for e in entries:
        by_spec.setdefault(e.spec, e)

    def choice(e: catalog.Entry, group: str) -> Choice:
        is_active = bool(active) and catalog.same_model(e.spec, active)
        detail = " · ".join(filter(None, [e.spec, price(e.info), e.note, abilities(e.info), "active" if is_active else ""]))
        return Choice(e.spec, e.label, detail, group, "" if e.tier == adapters.UNKNOWN else e.tier.upper(),
                      status.get(e.provider, ""), keywords=f"{e.provider} {names.get(e.provider, '')}")

    out = []
    for spec in recent:
        e = next((x for x in entries if catalog.same_model(x.spec, spec)), None) or \
            catalog.Entry(spec, spec, getattr(_provider_of(spec), "id", ""), adapters.UNKNOWN, "typed by you")
        out.append(choice(e, "Recent"))
    for e in entries:
        group = names.get(e.provider, e.provider)
        if e.source == "live":
            group += " · all models"
        out.append(choice(e, group))
    return out


def choose_model(*, active: str | None = None, tab: str = "all", provider: str | None = None,
                 console=None, input=None, output=None, live: bool = True, find: str = "") -> str | None:
    """The /list picker. Returns the chosen spec (its key is set up), or None."""
    entries, status = catalog.all_models(live=live, wait=False)
    if provider:
        entries = [e for e in entries if e.provider == provider]
        if live and not entries and not adapters.ready(provider):
            (console.print if console is not None else print)(f"  Its models are shown when it is connected: /provider connect {provider}")
            return None
    choices = model_choices(entries, [] if provider else catalog.recent_models(), active)
    title = "Select model" + (f" · {auth.PROVIDER_BY_ID[provider].name}" if provider in auth.PROVIDER_BY_ID else "")
    picked = pick(title, choices, tabs=TABS, tab=TAB_INDEX.get(tab, 0), hint=status, allow_typed=True, find=find,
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
    say = _say(console)
    base_url = None
    if prov.base_url_env:
        current = (auth.load_auth().get(prov.id) or {}).get("base_url") or prov.default_base_url
        own = adapters.ADAPTERS[prov.id].local
        if own:
            say("  On another computer? Its name or IP is enough, for example 192.168.1.50. Use plain http only in a network you trust.")
        base_url = ask_text(f"{prov.name} address" if own else f"{prov.name} base URL", current, input=input, output=output)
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
    try:
        save(prov.id, key or None, base_url)
    except vault.VaultError as exc:
        say(f"  {exc}" + (f" The variable is {prov.env_var}." if prov.env_var else ""))
        return False
    except ValueError as exc:
        say(f"  This address can't be used: {exc}")
        return False
    except OSError as exc:
        say(f"  Nothing was saved: {exc.strerror or exc}")
        return False
    if said := auth.kept_config():
        say(f"  {said}")
    say(f"  {prov.name}: saved" + (f" · the key is in {vault.name()}" if key else ""))
    status = test_provider(prov.id, say=say, input=input, output=output)
    if status.state in (adapters.REFUSED, adapters.EXHAUSTED):
        say(f"  /provider connect {prov.id} replaces the key, /provider disconnect {prov.id} removes it.")
        return False
    return True


# ------------------------------------------------------- testing a provider ---

def test_model(provider: str, active: str | None = None) -> adapters.Model | None:
    """The model for a one-word test: the active one if it is of this provider, else a free one, else the cheapest."""
    models, _ = catalog.provider_models(provider)
    if active and (now := next((m for m in models if catalog.same_model(f"{provider}:{m.id}", active)), None)):
        return now
    priced = [m for m in models if m.input is not None and m.output is not None]
    return min(priced, key=lambda m: (m.tier != adapters.FREE, m.input + m.output), default=None)


def test_provider(provider: str, model: str = "", *, active: str | None = None, agreed: bool = False, say=print,
                  input=None, output=None) -> adapters.Status:
    """Test the key and say the result. Where only a real answer proves it, ask first: that can cost something."""
    adapter = adapters.ADAPTERS[provider]
    name = adapter.entry.name
    if needs_an_answer(provider) and adapter.is_set_up() and not adapters.disabled(provider):
        found = None if model else test_model(provider, active)
        model = model or (found.id if found else "")
        if not model:
            say(f"  Not tested yet. {name} shows its list to everybody, so only an answer proves the key: /provider test {provider} <model id>")
            return adapters.status(provider)
        cost = "It is free." if found and found.tier == adapters.FREE else "It can cost a very small amount."
        if not agreed:
            said = ask_text(f"Test the key by sending one word to {model}? {cost} [y/N]", input=input, output=output)
            if (said or "").strip().lower() not in ("y", "yes"):
                say(f"  Not tested. /provider test {provider} does it later.")
                return adapters.status(provider)
    status = adapter.test(model)
    say("  " + status_line(provider, status))
    return status


def needs_an_answer(provider: str) -> bool:
    adapter = adapters.ADAPTERS[provider]
    return adapter.open_list and type(adapter).check is adapters.Adapter.check


def status_line(provider: str, status: adapters.Status) -> str:
    good = status.state == adapters.CONNECTED
    said = "; ".join(filter(None, [status.detail, auth.two_keys(provider)]))
    return f"{'✓' if good else '✗' if status.state not in (adapters.UNTESTED, adapters.MISSING, adapters.DISABLED) else '·'} " \
           f"{adapters.ADAPTERS[provider].entry.name}: {status.state}" + (f" ({said})" if said else "")


def save(provider: str, key: str | None, address: str | None) -> None:
    """Raises vault.VaultError or ValueError. Whether the key works is another question: test_provider."""
    adapters.connect(provider, api_key=key, base_url=address)
    catalog.forget_list(provider)


def provider_choices() -> list[Choice]:
    out = []
    for p in auth.PROVIDERS:
        state = adapters.status(p.id).state
        status = ("✓ " if state == adapters.CONNECTED else "") + state
        group = "Connected" if adapters.ready(p.id) else "Add a provider"
        out.append(Choice(p.id, p.name, p.summary, group, status=status, keywords=p.id))
    out.sort(key=lambda c: c.group != "Connected")
    return out


def connect(*, provider: str | None = None, active: str | None = None, console=None, input=None, output=None) -> str | None:
    """The /provider connect flow: pick a provider, set its key, then pick one of its models."""
    say = _say(console)
    pid = provider or pick("Connect a provider", provider_choices(), hint=f"keys are kept in {vault.name()}",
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
            try:
                adapters.disconnect(pid)
                catalog.forget_list(pid)
            except vault.VaultError as exc:
                say(f"  {exc} The key was not removed.")
                return None
            except OSError as exc:
                say(f"  The key was not removed: {exc.strerror or exc}")
                return None
            still = auth.key_source(pid)
            say(f"  Removed the saved {prov.name} key." + (" A key from the environment / .env still applies." if still else ""))
            return None
        if action == "replace" and not connect_provider(prov, console=console, input=input, output=output):
            return None
    elif not connect_provider(prov, console=console, input=input, output=output):
        return None
    return choose_model(active=active, provider=pid, console=console, input=input, output=output)
