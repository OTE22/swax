"""What the prompt offers while you type a /command: the commands with what they do, then their arguments.

The words after a command come from its documentation (docs.py), and the names of providers and models from what
swax already knows. Nothing here uses the network, because it runs at every key.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from prompt_toolkit.completion import Completer, Completion

from swarm.cli.docs import COMMAND_DOCS

_WORD = re.compile(r"(?:--?)?[a-z][a-z0-9-]*$")
MOST = 60


def argument_words(command: str) -> list[tuple[str, str]]:
    """[(first word of an argument, what it does)] as documented."""
    out: dict[str, str] = {}
    for flags, what in COMMAND_DOCS.get(command, {}).get("options", []):
        for one in re.split(r",\s+|\s+/\s+|\s*\|\s*", flags):
            word = one.split()[0] if one.split() else ""
            if _WORD.match(word) and not (word.startswith("-") and len(word) == 2):
                out.setdefault(word, what.replace("`", ""))
    return list(out.items())


def _providers() -> list[tuple[str, str]]:
    from swarm import adapters
    return [(p, f"{a.entry.name}, {adapters.status(p).state}") for p, a in adapters.ADAPTERS.items()]


def _models() -> list[tuple[str, str]]:
    from swarm import adapters, catalog
    from swarm.providers import ALIASES
    out = [("default", "Your default model"), *((a, catalog.full_name(a)[0]) for a in ALIASES)]
    for p in adapters.ADAPTERS:
        if adapters.ready(p):
            out += [(f"{p}/{m.id}", f"{m.name or m.id}" + (f", {m.tier}" if m.tier != adapters.UNKNOWN else "")) for m in catalog.cached_models(p)[0]]
    return out


def suggestions(text: str, commands: dict[str, str]) -> Iterator[tuple[str, int, str]]:
    """(the word to put in, how many typed letters it replaces, its description) for the text before the cursor."""
    if not text.startswith("/"):
        return
    command, space, rest = text.partition(" ")
    if not space:
        yield from ((name, len(text), what) for name, what in commands.items() if name.startswith(text.lower()))
        return
    command = {"/models": "/list", "/connect": "/provider connect"}.get(command.lower(), command.lower())
    if command == "/provider connect":
        command, rest = "/provider", "connect " + rest
    *before, word = rest.split(" ") if rest else [""]
    if command == "/model" and not before:
        found = _models() if word else [*_models()[:4], ("openrouter/", "A model of OpenRouter"), ("local/", "A model on this computer")]
    elif command == "/provider" and len(before) == 1:
        found = _providers() if before[0] != "list" else []
    elif before:
        return
    else:
        found = argument_words(command) + (_providers() if command == "/list" else [])
    word = word.lower()
    first = [f for f in found if f[0].lower().startswith(word)]
    inside = [f for f in found if command == "/model" and word and word in f"{f[0]} {f[1]}".lower() and f not in first]
    yield from ((w, len(word), what) for w, what in (first + inside)[:MOST])


class CommandCompleter(Completer):
    def __init__(self, commands: dict[str, str]):
        self.commands = commands

    def get_completions(self, document, complete_event):
        if len(document.text) > 400:             # a pasted text, not a name: nothing to complete, and every key would search again
            return
        for word, typed, what in suggestions(document.text_before_cursor, self.commands):
            yield Completion(word, -typed, display_meta=what if len(what) < 90 else what[:87] + "...")
