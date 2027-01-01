"""A searchable list picker, like OpenCode's model and provider dialogs.

    choice = pick("Select model", [Choice("ultra", "Nemotron 3 Ultra", group="OpenRouter", badge="FREE")],
                  tabs=[("All", None), ("Free", lambda c: c.badge == "FREE")])

Type to filter (every word must match), ↑/↓ or PgUp/PgDn to move, Tab to switch
tabs, Enter to choose, Esc or Ctrl+C to cancel (returns None). Rows are grouped
under their `group` heading. It draws inline below the prompt, not fullscreen.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.styles import Style

MAX_ROWS = 14

STYLE = Style.from_dict({
    "title": "bold ansibrightcyan",
    "hint": "ansigray",
    "group": "bold ansimagenta",
    "row": "",
    "row.selected": "reverse bold",
    "detail": "ansigray",
    "free": "bold ansigreen",
    "paid": "bold ansiyellow",
    "ok": "ansigreen",
    "need": "ansigray",
    "tab": "ansigray",
    "tab.active": "bold ansibrightcyan underline",
    "empty": "italic ansigray",
})


@dataclass
class Choice:
    value: Any
    label: str
    detail: str = ""          # dim text after the label (a spec, a summary)
    group: str = ""           # heading this row is listed under
    badge: str = ""           # FREE / PAID / ...
    status: str = ""          # e.g. "✓ connected" / "key needed"
    keywords: str = ""        # extra words to match when filtering

    def haystack(self) -> str:
        return " ".join((self.label, self.detail, self.group, self.badge, self.keywords)).lower()


def filter_choices(choices: Sequence[Choice], query: str,
                   keep: Callable[[Choice], bool] | None = None) -> list[Choice]:
    """Choices whose text contains every word of the query, best matches first within each group."""
    words = query.lower().split()
    out = [c for c in choices if (keep is None or keep(c)) and all(w in c.haystack() for w in words)]
    if words:
        first = words[0]
        order = {g: i for i, g in enumerate(dict.fromkeys(c.group for c in out))}
        out.sort(key=lambda c: (order[c.group], not c.label.lower().startswith(first),
                                first not in c.label.lower()))
    return out


def pick(title: str, choices: Sequence[Choice], *, tabs: Sequence[tuple[str, Callable | None]] = (),
         tab: int = 0, hint: str = "", allow_typed: bool = False, input=None, output=None, find: str = "") -> Any | None:
    """Show the picker and return the chosen Choice's value, or None if cancelled. `find` is in the search field at the start.

    allow_typed: Enter on a search with no match returns the search text as a Typed string
    (for a custom model id).
    """
    tabs = list(tabs) or [("All", None)]
    state = {"tab": max(0, min(tab, len(tabs) - 1)), "index": 0, "result": None}
    search = Buffer(multiline=False, document=Document(find, len(find)))

    def visible() -> list[Choice]:
        return filter_choices(choices, search.text, tabs[state["tab"]][1])

    def clamp():
        n = len(visible())
        state["index"] = 0 if n == 0 else max(0, min(state["index"], n - 1))

    search.on_text_changed += lambda _: (state.__setitem__("index", 0), None)[1]

    def header():
        parts = [("class:title", f" {title} "), ("class:hint", "  ")]
        if len(tabs) > 1:
            for i, (name, _) in enumerate(tabs):
                parts.append(("class:tab.active" if i == state["tab"] else "class:tab", name))
                parts.append(("class:hint", "  "))
        return parts

    def rows():
        items = visible()
        clamp()
        if not items:
            return [("class:empty", "  no match: keep typing a model id and press Enter to use it as typed\n"
                     if allow_typed else "  no match\n")]
        # a window of MAX_ROWS rows around the selection; group headings take a line too
        start = max(0, min(state["index"] - MAX_ROWS // 2, len(items) - MAX_ROWS))
        window = items[start:start + MAX_ROWS]
        out, last_group = [], None
        if start > 0:
            out.append(("class:hint", f"  ↑ {start} more\n"))
        for offset, c in enumerate(window):
            if c.group != last_group and c.group:
                out.append(("class:group", f" {c.group}\n"))
                last_group = c.group
            selected = start + offset == state["index"]
            style = "class:row.selected" if selected else "class:row"
            out.append((style, f"  {'›' if selected else ' '} {c.label}"))
            if c.detail:
                out.append(("class:detail" if not selected else style, f"  {c.detail}"))
            if c.badge:
                out.append(("", "  "))
                out.append(("class:free" if c.badge in ("FREE", "LOCAL") else "class:paid", c.badge))
            if c.status:
                out.append(("", "  "))
                out.append(("class:ok" if c.status.startswith("✓") else "class:need", c.status))
            out.append(("", "\n"))
        rest = len(items) - start - len(window)
        if rest > 0:
            out.append(("class:hint", f"  ↓ {rest} more\n"))
        return out

    def footer():
        keys = "type to search · ↑↓ move · enter choose · esc cancel"
        if len(tabs) > 1:
            keys = "tab switch filter · " + keys
        return [("class:hint", f" {hint + '  ·  ' if hint else ''}{keys}")]

    kb = KeyBindings()

    @kb.add("up")
    @kb.add("c-p")
    def _(event):
        state["index"] = max(0, state["index"] - 1)

    @kb.add("down")
    @kb.add("c-n")
    def _(event):
        state["index"] = min(len(visible()) - 1, state["index"] + 1)

    @kb.add("pageup")
    def _(event):
        state["index"] = max(0, state["index"] - MAX_ROWS)

    @kb.add("pagedown")
    def _(event):
        state["index"] = min(len(visible()) - 1, state["index"] + MAX_ROWS)

    @kb.add("tab")
    def _(event):
        state["tab"] = (state["tab"] + 1) % len(tabs)
        state["index"] = 0

    @kb.add("s-tab")
    def _(event):
        state["tab"] = (state["tab"] - 1) % len(tabs)
        state["index"] = 0

    @kb.add("enter")
    def _(event):
        items = visible()
        if items:
            event.app.exit(result=items[state["index"]].value)
        elif allow_typed and search.text.strip():
            event.app.exit(result=Typed(search.text.strip()))

    @kb.add("escape", eager=True)
    @kb.add("c-c")
    def _(event):
        event.app.exit(result=None)

    layout = Layout(HSplit([
        Window(FormattedTextControl(header), height=1),
        Window(BufferControl(search, input_processors=[BeforeInput("  ❯ ", style="class:title")]), height=1),
        Window(FormattedTextControl(rows), height=Dimension(min=1, max=MAX_ROWS + 6)),
        Window(FormattedTextControl(footer), height=1),
    ]), focused_element=search)
    app = Application(layout=layout, key_bindings=kb, style=STYLE, full_screen=False, erase_when_done=True,
                      mouse_support=False, input=input, output=output)
    return app.run()


class Typed(str):
    """The search text itself, returned when allow_typed is on and nothing matched."""


def ask_secret(label: str, *, input=None, output=None) -> str:
    """A masked one-line input (an API key). Empty string if cancelled."""
    from prompt_toolkit import PromptSession
    try:
        return PromptSession(input=input, output=output).prompt(f"  {label}: ", is_password=True).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def ask_text(label: str, default: str = "", *, input=None, output=None) -> str | None:
    """A plain one-line input with a default. None if cancelled."""
    from prompt_toolkit import PromptSession
    try:
        return PromptSession(input=input, output=output).prompt(f"  {label}: ", default=default).strip()
    except (EOFError, KeyboardInterrupt):
        return None
