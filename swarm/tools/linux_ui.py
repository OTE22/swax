"""Reads and uses the windows of other programs on Linux through AT-SPI, the accessibility system of GNOME, KDE, Firefox and Chrome.

    Bus       AT-SPI speaks D-Bus: each control is an object of its program (its name on the bus and a path)
    X11       real keys and clicks under X.Org, through the XTest extension
    Portal    real keys under Wayland, after the desktop has asked the user; it gives no mouse and no Esc

How a step goes is in screens.py; this is what only Linux can do. Reading, buttons, and fields that take their text need
neither X11 nor the portal.
"""

from __future__ import annotations

import ctypes as C
import ctypes.util
import itertools
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from configparser import RawConfigParser
from pathlib import Path
from typing import Any

from swarm.tools import screens
from swarm.tools.computer import FIELDS, App, ComputerError, Item, Window, clean
from swarm.tools.screens import MAX_ITEMS, MAX_TREE_DEPTH, QUIET, plain

Ref = tuple[str, str]                               # a program's name on the bus, and the path of an object in it
REGISTRY: Ref = ("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root")
A11Y = "org.a11y.atspi."
READ_WAIT = 8.0                                     # seconds: a page that takes longer is read as far as it goes
CHILDREN = 400                                      # of one object: a spreadsheet has millions

# AtspiRole and AtspiStateType, which never change their numbers
ROLES = {2: "window", 5: "calendar", 7: "check box", 8: "menu item", 10: "column header", 11: "combo box", 16: "window", 19: "window", 23: "window",
         26: "image", 27: "image", 29: "text", 31: "list", 32: "list item", 33: "menu item", 34: "menu bar", 35: "menu item", 37: "tab", 38: "tabs",
         40: "edit", 41: "menu", 42: "progress bar", 43: "button", 44: "radio button", 45: "menu item", 47: "column header", 48: "scroll bar",
         50: "separator", 51: "slider", 52: "spinner", 54: "status bar", 55: "table", 56: "data item", 57: "column header", 58: "column header",
         60: "document", 61: "text", 62: "button", 63: "tool bar", 64: "tool tip", 65: "tree", 66: "tree", 69: "window", 71: "header", 73: "text",
         76: "edit", 77: "edit", 79: "edit", 81: "text", 82: "document", 83: "text", 88: "link", 90: "data item", 91: "tree item", 92: "document",
         93: "document", 94: "document", 95: "document", 96: "document", 98: "list", 104: "title bar", 105: "text", 116: "text", 122: "text",
         123: "text", 129: "button", 130: "check box"}
FRAMES, PASSWORD, SCROLL_BAR, SKIPPED = {2, 16, 19, 23, 69}, 40, 48, {48, 50, 104}
MENUS = {33, 41, 69}                                # what a program opens as a window without a title
TEXTS = {29, 32, 56, 61, 73, 81, 83, 85, 88, 90, 105, 116, 122, 123}    # their words can be in the Text interface only
ACTIVE, CHECKED, EDITABLE, ENABLED, EXPANDABLE, EXPANDED, FOCUSABLE, FOCUSED, ICONIFIED, MULTI_LINE, PRESSED, SELECTABLE, SELECTED, SENSITIVE, SHOWING, \
    VISIBLE, INDETERMINATE, CHECKABLE, READ_ONLY = 1, 4, 7, 8, 9, 10, 11, 12, 15, 17, 20, 22, 23, 24, 25, 30, 32, 41, 43
CLICKS = ("click", "press", "activate", "jump", "toggle", "switch", "check", "uncheck", "select", "open", "expand or contract", "clickancestor", "dodefault")
MENU_CLICKS = ("showcontextmenu", "showmenu", "menu", "popup")
BROWSERS = re.compile(r"firefox|chrom|brave|edge|vivaldi|opera|epiphany|librewolf|zen|falkon|konqueror")

KEYSYMS = {"enter": 0xFF0D, "escape": 0xFF1B, "delete": 0xFFFF, "insert": 0xFF63, "pageup": 0xFF55, "pagedown": 0xFF56, "up": 0xFF52, "down": 0xFF54,
           "left": 0xFF51, "right": 0xFF53, "home": 0xFF50, "end": 0xFF57, "tab": 0xFF09, "space": 0x20, "backspace": 0xFF08, "ctrl": 0xFFE3,
           "shift": 0xFFE1, "alt": 0xFFE9, **{f"f{n}": 0xFFBD + n for n in range(1, 25)}}


class Gone(Exception):
    """The object, or its program, is no longer there."""


def keysym(key: str) -> int:
    return KEYSYMS.get(key) or (ord(key) if 0x20 <= ord(key) <= 0xFF else 0x01000000 | ord(key))


def on_wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland" or not os.environ.get("DISPLAY")


class Bus:
    """D-Bus calls, many at a time: they go out together, and the answers are collected. One by one, a window takes seconds."""

    def __init__(self, address: str):
        from jeepney.io.blocking import open_dbus_connection
        self.conn = open_dbus_connection(address)

    def many(self, calls: list[tuple], timeout: float = 5.0) -> list[Any]:
        """Each call is (object, interface, method, signature, *arguments). None stands for one that failed."""
        from jeepney import DBusAddress, HeaderFields, MessageType, new_method_call
        answers: list[Any] = [None] * len(calls)
        until = time.monotonic() + timeout
        for start in range(0, len(calls), 200):             # not all at once: both sides would wait for the other to read
            waiting = {}
            for n, ((name, path), interface, method, signature, *arguments) in enumerate(calls[start:start + 200], start):
                serial = next(self.conn.outgoing_serial)
                self.conn.send(new_method_call(DBusAddress(path, name, interface), method, signature or None, tuple(arguments)), serial=serial)
                waiting[serial] = n
            while waiting:
                try:
                    reply = self.conn.receive(timeout=max(0.0, until - time.monotonic()))
                except TimeoutError:
                    raise ComputerError("The app doesn't answer. It is busy or stuck") from None
                for wanted in self.conn._filters.matches(reply):        # a signal that the portal is waited for
                    wanted.queue.append(reply)
                n = waiting.pop(reply.header.fields.get(HeaderFields.reply_serial, -1), None)
                if n is not None and reply.header.message_type == MessageType.method_return:
                    answers[n] = reply.body[0] if len(reply.body) == 1 else reply.body
        return answers

    def one(self, ref: Ref, interface: str, method: str, signature: str = "", *arguments: Any, timeout: float = 5.0) -> Any:
        return self.many([(ref, interface, method, signature, *arguments)], timeout)[0]


def _get(ref: Ref, interface: str, name: str) -> tuple:
    return ref, "org.freedesktop.DBus.Properties", "Get", "ss", A11Y + interface, name


def _value(answer: Any, default: Any = "") -> Any:
    """A property comes as (its type, its value)."""
    return answer[1] if isinstance(answer, tuple) and len(answer) == 2 else default


def open_buses() -> tuple[Bus, Bus]:
    """The user's bus, and the one that only accessibility uses."""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        at = f"/run/user/{os.getuid()}/bus"                 # type: ignore[attr-defined]
        if not os.path.exists(at):
            raise ComputerError("swax finds no desktop session here (no D-Bus)")
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={at}"
    session = Bus("SESSION")
    status: Ref = ("org.a11y.Bus", "/org/a11y/bus")
    address = session.one(status, "org.a11y.Bus", "GetAddress", timeout=10)
    if not address:
        raise ComputerError("Linux's accessibility service doesn't run. Install the package at-spi2-core, then log in again")
    # browsers and Qt apps show their contents only when somebody has asked for it
    session.one(status, "org.freedesktop.DBus.Properties", "Set", "ssv", "org.a11y.Status", "IsEnabled", ("b", True))
    return session, Bus(address)


def escape_down() -> bool:
    global _escape
    if on_wayland():
        raise ComputerError("Wayland tells nobody which keys are pressed")
    if _escape is None:
        _escape = X11()
    return _escape.is_down("escape")


_escape: X11 | None = None


class Screen(screens.Screen):
    def __init__(self, stop: threading.Event | None = None):
        super().__init__(_Work, stop)


class _Work(screens.Work):
    SYSTEM, GONE = "Linux", (Gone,)

    def __init__(self, stop: threading.Event):
        super().__init__(stop)
        self.session, self.bus = open_buses()
        self._handles: dict[Ref, int] = {}
        self._pids: dict[str, int] = {}
        self._bars: dict[Ref, list[tuple[Ref, bool]]] = {}      # what can be scrolled -> its scroll bars, and whether they stand upright
        self._focus_was: Ref | None = None
        self._entries: tuple[float, list[_Entry]] = (0.0, [])
        self._real: X11 | Portal | None = None

    # ------------------------------------------------------------- windows ---

    def _ref(self, window: Window) -> Ref:
        return next((ref for ref, n in self._handles.items() if n == window.handle), ("", ""))

    def _pid(self, name: str) -> int:
        if name not in self._pids:
            self._pids[name] = self.bus.one(("org.freedesktop.DBus", "/org/freedesktop/DBus"), "org.freedesktop.DBus", "GetConnectionUnixProcessID", "s", name) or 0
        return self._pids[name]

    def _states(self, refs: list[Ref], timeout: float = 5.0) -> list[set[int]]:
        return [_bits(a) for a in self.bus.many([(r, A11Y + "Accessible", "GetState", "") for r in refs], timeout)]

    def _frames(self, app: Ref) -> list[tuple[Ref, int, set[int], str]]:
        """The windows of one program: object, role, states, title."""
        try:
            refs = [tuple(r) for r in self.bus.one(app, A11Y + "Accessible", "GetChildren", timeout=1.5) or []][:60]
            found = self.bus.many([c for r in refs for c in ((r, A11Y + "Accessible", "GetRole", ""), (r, A11Y + "Accessible", "GetState", ""), _get(r, "Accessible", "Name"))], 1.5)
        except ComputerError:
            return []                                       # stuck: the other programs are listed all the same
        return [(r, role or 0, _bits(state), clean(_value(name))) for r, role, state, name in zip(refs, found[0::3], found[1::3], found[2::3])]

    def windows(self) -> list[Window]:
        out = []
        for app in self.bus.one(REGISTRY, A11Y + "Accessible", "GetChildren") or []:
            app = tuple(app)
            pid = self._pid(app[0])
            exe = program(pid)
            shown = [f for f in self._frames(app) if f[1] in FRAMES and f[2] & {SHOWING, ICONIFIED} and f[3]]
            if shown:
                name = next((e.name for e in self._desktop() if e.program == exe), "") if exe else ""
                name = name or clean(_value(self.bus.one(*_get(app, "Accessible", "Name")))) or exe or "Unknown program"
                out += [(ACTIVE not in state, Window(self._handles.setdefault(ref, len(self._handles) + 1), pid, exe, name, title)) for ref, _, state, title in shown]
        return [w for _, w in sorted(out, key=lambda x: x[0])]

    def ancestors(self) -> set[int]:
        found, pid = set(), os.getpid()
        while pid > 1 and pid not in found:
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
            except OSError:
                break
            if stat[stat.index("(") + 1:stat.rindex(")")] in ("systemd", "init", "gnome-shell", "plasmashell", "gnome-session-b", "xfce4-panel"):
                break
            found.add(pid)
            pid = int(stat[stat.rindex(")") + 2:].split()[1])
        return found

    def _same_window(self, window: Window) -> None:
        if not self._states([self._ref(window)])[0] & {SHOWING, ICONIFIED, VISIBLE}:
            raise ComputerError(f"The window of {window.app} is closed")

    def _has_web_page(self, window: Window) -> bool:
        return bool(BROWSERS.search(window.exe))

    # ------------------------------------------------------------- reading ---

    def _read(self, window: Window, everything: bool) -> list[Item]:
        self._same_window(window)
        root, until = self._ref(window), time.monotonic() + READ_WAIT
        app: Ref = (root[0], "/org/a11y/atspi/accessible/root")
        popups = [r for r, role, state, title in self._frames(app) if r != root and role in MENUS and SHOWING in state and not title]
        items: dict[Ref, Item] = {}
        below: dict[Ref, list[Ref]] = {}
        bars: list[tuple[Ref, Item]] = []
        up: dict[Ref, Ref] = {}
        level = [*popups, root]
        seen = set(level)
        for depth in range(MAX_TREE_DEPTH):                 # one level of the tree after the other, each in two rounds of calls
            if not level or len(items) >= MAX_ITEMS or time.monotonic() > until or self.stop.is_set():
                break
            found = [(ref, *more) for ref, more in zip(level, self._look(level, window, depth))]
            bars += [(up[ref], item) for ref, item, _, role in found if role == SCROLL_BAR and ref in up]
            kept = [(ref, item, count, role) for ref, item, count, role in found
                    if role not in SKIPPED and (depth == 0 or everything or not item.offscreen)]
            items.update({ref: item for ref, item, _, _ in kept})
            parents = [ref for ref, item, count, _ in kept if count and not item.password]
            counts = {ref: count for ref, _, count, _ in kept}
            asked = [[(ref, A11Y + "Accessible", "GetChildren", "")] if counts[ref] <= CHILDREN else
                     [(ref, A11Y + "Accessible", "GetChildAtIndex", "i", n) for n in range(CHILDREN // 2)] for ref in parents]
            answers = iter(self.bus.many([c for calls in asked for c in calls]))
            level = []
            for ref, calls in zip(parents, asked):
                got = [next(answers) for _ in calls]
                children = (got[0] or []) if len(calls) == 1 else [g for g in got if g]
                # an object of another program (an embedded one) is left out: the user has allowed this one
                below[ref] = [c for c in map(tuple, children) if c not in seen and c[0] == root[0]]
                seen.update(below[ref])
                up.update(dict.fromkeys(below[ref], ref))
                level += below[ref]
        for parent, bar in bars:                            # it tells how far its neighbour can be scrolled
            if parent in items and bar.value and bar.rect[3] > bar.rect[1]:      # a hidden one has no size, so nobody can tell which way it goes
                items[parent].can |= {"scroll"}
                others = [b for b in self._bars.get(parent, []) if b[0] != bar.element]
                self._bars[parent] = [*others, (bar.element, bar.rect[3] - bar.rect[1] >= bar.rect[2] - bar.rect[0])]
        out: list[Item] = []

        def add(ref: Ref) -> None:
            if ref in items:
                out.append(items[ref])
                for child in below.get(ref, []):
                    add(child)
        for ref in [*popups, root]:
            add(ref)
        self._name_fields(out)
        self._focus_was = next((i.element for i in out if i.focused), None)
        return out

    def _look(self, refs: list[Ref], window: Window, depth: int = 0) -> list[tuple[Item, int, int]]:
        """The objects as items, each with how many children it has and its AT-SPI role."""
        ask = [c for r in refs for c in (
            _get(r, "Accessible", "Name"), (r, A11Y + "Accessible", "GetRole", ""), (r, A11Y + "Accessible", "GetState", ""), (r, A11Y + "Accessible", "GetInterfaces", ""),
            _get(r, "Accessible", "ChildCount"), (r, A11Y + "Accessible", "GetAttributes", ""), _get(r, "Accessible", "Description"), (r, A11Y + "Component", "GetExtents", "u", 0))]
        got = self.bus.many(ask)
        out, more, wants = [], [], []
        for n, ref in enumerate(refs):
            name, role, state, interfaces, count, attributes, about, rect = got[n * 8:n * 8 + 8]
            if role is None:
                role, state = 0, None
            states, has = _bits(state), {i.removeprefix(A11Y) for i in interfaces or []}
            attributes = attributes if isinstance(attributes, dict) else {}
            what, password, writable = ROLES.get(role, "group"), role == PASSWORD, "EditableText" in has or EDITABLE in states
            if role == 61 or (what in ("group", "text") and EDITABLE in states):
                what = "text" if not writable else "document" if MULTI_LINE in states or role != 61 else "edit"
            can, said = set(), []
            if "Action" in has and (what not in ("text", "group", "window", "document", "edit", "image", "table", "list") or FOCUSABLE in states):
                can.add("invoke")
            if SELECTABLE in states and what in ("list item", "data item", "tree item", "tab", "radio button"):
                can.add("select")
                said.append("selected" if SELECTED in states else "")
            if CHECKABLE in states or what in ("check box", "radio button") or role in (8, 45):
                can.add("toggle")
                said.append("partly checked" if INDETERMINATE in states else "checked" if CHECKED in states else "not checked")
            elif role == 62 and PRESSED in states:
                said.append("pressed")
            if EXPANDABLE in states:
                can.add("expand")
                said.append("expanded" if EXPANDED in states else "collapsed")
            if writable and "Text" in has:
                can.add("value")
            if role in (92, 93, 94, 95, 96, 82):
                can.add("scroll")
            x, y, w, h = rect if isinstance(rect, tuple) and len(rect) == 4 else (0, 0, 0, 0)
            item = Item(role=what, name=clean(_value(name)), window=window, depth=depth, auto_id=str(attributes.get("id") or attributes.get("class") or "")[:80],
                        help=clean(attributes.get("placeholder-text") or _value(about)), key=ref, can=frozenset(can), enabled=bool(states & {ENABLED, SENSITIVE}),
                        password=password, focused=FOCUSED in states, focusable=FOCUSABLE in states, offscreen=SHOWING not in states,
                        read_only=what in ("edit", "document") and (not writable or READ_ONLY in states), state=", ".join(s for s in said if s),
                        rect=(x, y, x + w, y + h), element=ref)
            out.append((item, int(_value(count, 0) or 0), role))
            if password:
                continue                                    # its text is never asked for
            if "Text" in has and (what in FIELDS or (not item.name and role in TEXTS)):
                more.append((ref, A11Y + "Text", "GetText", "ii", 0, 4_000))
                wants.append((item, "text"))
            elif "Value" in has:
                more.append(_get(ref, "Value", "CurrentValue"))
                wants.append((item, "value"))
        for (item, kind), answer in zip(wants, self.bus.many(more)):
            if kind == "value":
                item.value = f"{_value(answer, 0):g}" if answer else ""
            elif item.role in FIELDS:
                item.value = str(answer or "").replace("\ufffc", "")
            else:
                item.name = clean(str(answer or "").replace("\ufffc", " "))         # there an embedded object stands, which is listed itself
        return out

    def _name_fields(self, items: list[Item]) -> None:
        """A field is often named by a label next to it, which it points to."""
        bare = [i for i in items if not i.name and i.role in (*FIELDS, "check box", "radio button", "slider")]
        pairs = [(i, tuple(t)) for i, relations in zip(bare, self.bus.many([(i.element, A11Y + "Accessible", "GetRelationSet", "") for i in bare]))
                 for kind, targets in relations or [] if kind == 2 for t in targets[:1]]
        for (item, _), name in zip(pairs, self.bus.many([_get(t, "Accessible", "Name") for _, t in pairs])):
            item.name = clean(_value(name)).rstrip(":")

    def _fresh(self, item: Item) -> Item:
        (now, _, role), = self._look([item.element], item.window)
        if not role:
            raise Gone
        if not now.name:
            self._name_fields([now])
        return now

    def _text(self, item: Item) -> str | None:
        text = self.bus.one(item.element, A11Y + "Text", "GetText", "ii", 0, -1)
        return None if text is None else text.replace("\ufffc", "")

    # ------------------------------------------------------------- acting ---

    def _do(self, item: Item, now: Item, button: str, double: bool) -> bool:
        if double:
            return False
        ref = item.element
        if button == "left" and "select" in now.can and item.role in ("list item", "data item", "tree item", "tab"):
            parent, index = self.bus.many([_get(ref, "Accessible", "Parent"), (ref, A11Y + "Accessible", "GetIndexInParent", "")])
            if index is not None and self.bus.one(tuple(_value(parent, ("", "/"))), A11Y + "Selection", "SelectChild", "i", index):
                return True
        count = _value(self.bus.one(*_get(ref, "Action", "NActions")), 0) or 0
        names = [str(n or "").lower() for n in self.bus.many([(ref, A11Y + "Action", "GetName", "i", n) for n in range(min(count, 12))])]
        wanted = next((names.index(w) for w in (CLICKS if button == "left" else MENU_CLICKS) if w in names), -1)
        if wanted < 0:
            return False
        try:
            return self.bus.one(ref, A11Y + "Action", "DoAction", "i", wanted) is not False
        except ComputerError:
            return True                                     # a dialog that it opened waits for the user

    def _set(self, item: Item, now: Item, goal: str, replace: bool) -> str:
        if "value" not in now.can or not self.bus.one(item.element, A11Y + "EditableText", "SetTextContents", "s", goal):
            return "no"
        there = None
        for _ in range(10):                                 # the app does it in its own time
            time.sleep(0.03)
            if plain(there := self._text(item)) == plain(goal):
                return "done"
        return "no" if plain(there) == plain(now.value) else "changed"

    def _scroll_part(self, part: Item, direction: str) -> str:
        upright, on, end = direction in ("up", "down"), direction in ("down", "right"), False
        for bar, stands in self._bars.get(part.element, []):
            if stands != upright:
                continue
            now, least, most = (_value(v, 0.0) for v in self.bus.many([_get(bar, "Value", n) for n in ("CurrentValue", "MinimumValue", "MaximumValue")]))
            page = 0.9 * ((part.rect[3] - part.rect[1]) if upright else (part.rect[2] - part.rect[0]))
            goal = min(most, now + page) if on else max(least, now - page)
            if abs(goal - now) < 0.5:
                end = True                                  # another bar may still go on
                continue
            self.bus.one(bar, "org.freedesktop.DBus.Properties", "Set", "ssv", A11Y + "Value", "CurrentValue", ("d", float(goal)))
            if _value(self.bus.one(*_get(bar, "Value", "CurrentValue")), now) != now:
                return "yes"
        if end or not upright:
            return "end" if end else "no"
        read = next((r for r in reversed(self._seen.get(part.window.handle, ())) if any(i is part for i in r)), [])      # a page: the last line goes to its top
        at = next((n for n, i in enumerate(read) if i is part), 0)
        lines = [i for i in itertools.takewhile(lambda i: i.depth > part.depth, read[at + 1:]) if i.name and not i.offscreen
                 and i.rect[1] >= part.rect[1] and i.rect[3] <= part.rect[3] and i.rect[3] > i.rect[1]]
        if not lines:
            return "no"
        edge = (max if on else min)(lines, key=lambda i: i.rect[1])
        self.bus.one(edge.element, A11Y + "Component", "ScrollTo", "u", 2 if on else 3)
        time.sleep(0.15)
        after = self.bus.one(edge.element, A11Y + "Component", "GetExtents", "u", 0)
        return "yes" if after and abs(after[1] - edge.rect[1]) > 3 else "no"

    def _focused(self, window: Window) -> Item | None:
        if self._focus_was and FOCUSED in self._states([self._focus_was])[0]:
            return self._look([self._focus_was], window)[0][0]
        return next((i for i in self._read(window, False) if i.focused and i.role != "window"), None)

    def _focus_in(self, item: Item) -> bool:
        if FOCUSED in self._states([item.element])[0]:
            self._focus_was = item.element
            return True
        focus = self._focused(item.window)
        ref = focus.element if focus else None
        for _ in range(6):
            if not ref or ref == item.element:
                break
            ref = tuple(_value(self.bus.one(*_get(ref, "Accessible", "Parent")), ()) or ())
        return ref == item.element

    def _set_focus(self, item: Item) -> None:
        self.bus.one(item.element, A11Y + "Component", "GrabFocus")

    # ---------------------------------------- real input, for apps that need it ---

    @property
    def real(self) -> X11 | Portal:
        if self._real is None:
            self._real = Portal(self.session) if on_wayland() else X11()
        return self._real

    def _in_front(self, window: Window) -> bool:
        return ACTIVE in self._states([self._ref(window)])[0]

    def _raise(self, window: Window, attempt: int) -> None:
        self.real.activate(window.pid, window.title)
        if attempt:
            self.bus.one(self._ref(window), A11Y + "Component", "GrabFocus")
        time.sleep(0.1)

    def _held(self) -> bool:
        return self.real.held()

    def _recent(self) -> bool:
        return self.real.recent()

    def _pressed(self) -> bool:
        return self.real.pressed()

    def _keys(self, window: Window, mods: frozenset[str], key: str) -> None:
        self.real.keys([m for m in ("ctrl", "alt", "shift") if m in mods], key)
        self._own = time.monotonic()

    def _letter(self, letter: str) -> None:
        self.real.letter(letter)

    def _written(self) -> None:
        self.real.done()

    def _point(self, window: Window, item: Item | None) -> tuple[int, int]:
        self._front(window)
        frame = self.bus.one(self._ref(window), A11Y + "Component", "GetExtents", "u", 0) or (0, 0, 0, 0)
        rect = frame if item is None else self.bus.one(item.element, A11Y + "Component", "GetExtents", "u", 0)
        if not rect or rect[2] <= 0 or rect[3] <= 0:
            raise ComputerError(f"{item.ref if item else 'It'} can't be seen now, so it can't be clicked. Scroll to it first")
        # GTK 4 counts from the corner of the window, the others from the corner of the screen
        left, top = self.real.corner(window.pid, window.title)
        dx, dy = (left - frame[0], top - frame[1]) if max(abs(left - frame[0]), abs(top - frame[1])) > 60 else (0, 0)
        x, y = rect[0] + rect[2] // 2 + dx, rect[1] + rect[3] // 2 + dy
        if self.real.program_at(x, y) != window.pid:
            raise ComputerError("Nothing was done: another window covers it")
        return x, y

    def _into_view(self, item: Item) -> None:
        self.bus.one(item.element, A11Y + "Component", "ScrollTo", "u", 6)
        time.sleep(0.2)

    def _click_at(self, x: int, y: int, button: str, double: bool) -> None:
        self.real.click(x, y, 3 if button == "right" else 1, 2 if double else 1)

    def _wheel(self, x: int, y: int, direction: str) -> None:
        self.real.click(x, y, {"up": 4, "down": 5, "left": 6, "right": 7}[direction], 5)

    # ------------------------------------------------------------- opening ---

    def _desktop(self) -> list[_Entry]:
        if time.monotonic() - self._entries[0] > 120:
            self._entries = (time.monotonic(), installed())
        return self._entries[1]

    def apps(self) -> list[App]:
        self._entries = (0.0, [])
        return [App(e.name, e.id) for e in self._desktop()]

    def _entry(self, app: App) -> _Entry:
        if entry := next((e for e in self._desktop() if e.id == app.id), None):
            return entry
        raise ComputerError(f"{app.name} is no longer installed")

    def program_of(self, app: App) -> str:
        return self._entry(app).program

    def open_app(self, app: App) -> None:
        subprocess.Popen(self._entry(app).command, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         cwd=Path.home())


def _bits(words: Any) -> set[int]:
    return {n * 32 + bit for n, word in enumerate(words or []) for bit in range(32) if word >> bit & 1}


# ---------------------------------------------------------------- the programs ---

def program(pid: int) -> str:
    """What a program is known by: its file ("gedit"), or its id when it comes as a Flatpak ("org.gnome.gedit").
    Not the name it gives itself: a terminal could call itself a calculator."""
    if not pid:
        return ""
    try:
        info = Path(f"/proc/{pid}/root/.flatpak-info").read_text(errors="replace")      # Flatpaks reach the bus through a helper program
        if found := re.search(r"(?m)^name=(\S+)", info):
            return found[1].lower()
    except OSError:
        pass
    try:
        file = Path(os.readlink(f"/proc/{pid}/exe").removesuffix(" (deleted)"))
        words = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        return ""
    if file.name == "xdg-dbus-proxy":
        return ""
    if re.fullmatch(r"python[\d.]*|gjs(-console)?|perl[\d.]*|ruby[\d.]*", file.name):   # some apps are scripts. Only one that the system has installed has a name
        script = next((w for w in words[1:] if w and not w.startswith("-")), "")
        if script.startswith("/usr/"):
            return Path(script).name.lower()
        return re.sub(r"[\d.]+$", "", file.name)
    return file.name.lower()


class _Entry:
    """A program from the desktop's menu (a .desktop file)."""

    def __init__(self, id: str, name: str, command: list[str], terminal: bool):
        self.id, self.name, self.command = id, name, command
        words = list(command)
        if words and Path(words[0]).name == "env":
            words = [w for w in words[1:] if "=" not in w]
        first = words[0] if words else ""
        if terminal:
            self.program = "xterm"                          # it would open in one
        elif Path(first).name == "flatpak":
            self.program = next((w.lower() for w in words[2:] if not w.startswith("-")), "")
        else:
            found = shutil.which(first) or first
            real = found if "/snap/" in found else os.path.realpath(found)
            self.program = Path(real).name.lower()


def installed() -> list[_Entry]:
    found: dict[str, _Entry] = {}
    folders = [os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share"), *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"),
               "/var/lib/flatpak/exports/share", str(Path.home() / ".local/share/flatpak/exports/share"), "/var/lib/snapd/desktop"]
    for folder in dict.fromkeys(folders):
        for file in sorted(Path(folder, "applications").rglob("*.desktop")):
            id = file.relative_to(Path(folder, "applications")).as_posix().replace("/", "-")
            if id in found:
                continue
            entry = RawConfigParser(strict=False, interpolation=None, delimiters=("=",), comment_prefixes=("#",))
            entry.optionxform = str                         # type: ignore[assignment,method-assign]
            try:
                entry.read_string(file.read_text(encoding="utf-8", errors="replace"))
                e = entry["Desktop Entry"]
                command = [w for w in shlex.split(e.get("Exec", "")) if not re.fullmatch(r"%[a-zA-Z]", w) and w not in ("@@", "@@u")]
            except Exception:
                continue
            if command and e.get("Type", "Application") == "Application" and "true" not in (e.get("NoDisplay"), e.get("Hidden")):
                found[id] = _Entry(id, clean(e.get(f"Name[{os.environ.get('LANG', '')[:2]}]") or e.get("Name") or id), command, e.get("Terminal") == "true")
    return list(found.values())


# --------------------------------------------------------------- keys and mouse ---

class Portal:
    """Wayland gives no program the keyboard. The desktop does it, when the user says yes in a window of its own."""
    AT: Ref = ("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
    WHAT = "org.freedesktop.portal.RemoteDesktop"
    NO_MOUSE = ("This control can only be used with the mouse, which Wayland doesn't let swax move. Try the keyboard (computer_press with tab, enter or space), "
                "or ask the user to click it")

    def __init__(self, session: Bus):
        self.bus, self.at, self.count = session, "", 0

    def _ask(self, method: str, signature: str, *arguments: Any, wait: float = 5.0, **options: Any) -> dict[str, Any]:
        """The answer comes later, as a signal of an object whose path is known before."""
        from jeepney import HeaderFields, MatchRule, message_bus
        self.count += 1
        token = f"swax{os.getpid()}_{self.count}"
        path = f"/org/freedesktop/portal/desktop/request/{self.bus.conn.unique_name[1:].replace('.', '_')}/{token}"
        rule = MatchRule(type="signal", interface="org.freedesktop.portal.Request", member="Response", path=path)
        self.bus.conn.send_and_get_reply(message_bus.AddMatch(rule), timeout=5)
        with self.bus.conn.filter(rule) as answers:
            if self.bus.one(self.AT, self.WHAT, method, signature, *arguments, {"handle_token": ("s", token), **options}) is None:
                raise ComputerError("This Wayland desktop doesn't let swax use the keyboard (it has no remote desktop portal). Log in with X.Org for that, "
                                    "or ask the user to do this step")
            try:
                reply = self.bus.conn.recv_until_filtered(answers, timeout=wait)
            except TimeoutError:
                raise ComputerError("The desktop asks the user whether swax may use the keyboard, and has no answer yet. Tell the user, then try again") from None
        assert reply.header.fields[HeaderFields.path] == path
        code, results = reply.body
        if code:
            raise ComputerError("The user has not let swax use the keyboard")
        return {k: v[1] for k, v in results.items()}

    def _open(self) -> str:
        if not self.at:
            at = self._ask("CreateSession", "a{sv}", session_handle_token=("s", f"swax{os.getpid()}"))["session_handle"]
            self._ask("SelectDevices", "oa{sv}", at, types=("u", 1))
            self._ask("Start", "osa{sv}", at, "", wait=45)
            self.at = at
        return self.at

    def _key(self, code: int, down: int) -> None:
        if self.bus.one(self.AT, self.WHAT, "NotifyKeyboardKeysym", "oa{sv}iu", self._open(), {}, code, down) is None:
            self.at = ""
            raise ComputerError("The desktop has taken the keyboard back from swax")

    def keys(self, mods: list[str], key: str) -> None:
        self._open()
        held = [keysym(m) for m in mods]
        try:
            for code in (*held, keysym(key)):
                self._key(code, 1)
        finally:
            for code in (keysym(key), *reversed(held)):
                self._key(code, 0)

    def letter(self, letter: str) -> None:
        self.keys([], letter)

    def activate(self, pid: int, title: str) -> None: ...
    def done(self) -> None: ...

    def held(self) -> bool:
        return False                                        # Wayland says nothing about what the user does

    recent = pressed = held

    def corner(self, *_: Any) -> Any:
        raise ComputerError(self.NO_MOUSE)

    program_at = click = corner


class _KeyboardState(C.Structure):
    _fields_ = [("group", C.c_ubyte), ("more", C.c_ubyte * 31)]


class _ClientMessage(C.Structure):
    _fields_ = [("type", C.c_int), ("serial", C.c_ulong), ("sent", C.c_int), ("display", C.c_void_p), ("window", C.c_ulong), ("kind", C.c_ulong),
                ("format", C.c_int), ("data", C.c_long * 5), ("room", C.c_long * 24)]


class _Idle(C.Structure):
    _fields_ = [("window", C.c_ulong), ("state", C.c_int), ("kind", C.c_int), ("til", C.c_ulong), ("idle", C.c_ulong), ("mask", C.c_ulong)]


@C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p)
def _forgive(*_: Any) -> int:
    return 0                                                # Xlib ends the whole program at any error, such as a window that has just closed


class X11:
    MODIFIERS = {"shift": 1, "ctrl": 4, "alt": 8, "super": 64}
    BUTTONS = 0x1F00

    def __init__(self) -> None:
        def load(name: str, needed: bool = True) -> Any:
            try:
                return C.CDLL(ctypes.util.find_library(name) or f"lib{name}.so")
            except OSError:
                if needed:
                    raise ComputerError(f"For the keyboard and the mouse swax needs the library lib{name}. Install the package libxtst6 (libXtst on Fedora)") from None
                return None
        self.x, self.tst, self.saver = x, tst, _ = load("X11"), load("Xtst"), load("Xss", False)
        ulong, pointer, integer = C.c_ulong, C.c_void_p, C.c_int
        for name, result, arguments in (
                ("XOpenDisplay", pointer, [C.c_char_p]), ("XDefaultRootWindow", ulong, [pointer]), ("XSync", integer, [pointer, integer]),
                ("XInternAtom", ulong, [pointer, C.c_char_p, integer]), ("XFree", integer, [pointer]), ("XQueryKeymap", integer, [pointer, C.c_char * 32]),
                ("XKeysymToKeycode", C.c_ubyte, [pointer, ulong]), ("XkbKeycodeToKeysym", ulong, [pointer, C.c_ubyte, integer, integer]),
                ("XkbGetState", integer, [pointer, C.c_uint, C.POINTER(_KeyboardState)]),
                ("XDisplayKeycodes", integer, [pointer, C.POINTER(integer), C.POINTER(integer)]),
                ("XChangeKeyboardMapping", integer, [pointer, integer, integer, C.POINTER(ulong), integer]),
                ("XSendEvent", integer, [pointer, ulong, integer, C.c_long, pointer]),
                ("XGetWindowProperty", integer, [pointer, ulong, ulong, C.c_long, C.c_long, integer, ulong, C.POINTER(ulong), C.POINTER(integer), C.POINTER(ulong),
                                                 C.POINTER(ulong), C.POINTER(pointer)]),
                ("XTranslateCoordinates", integer, [pointer, ulong, ulong, integer, integer, C.POINTER(integer), C.POINTER(integer), C.POINTER(ulong)]),
                ("XQueryPointer", integer, [pointer, ulong, C.POINTER(ulong), C.POINTER(ulong), *[C.POINTER(integer)] * 4, C.POINTER(C.c_uint)])):
            function = getattr(x, name)
            function.restype, function.argtypes = result, arguments
        tst.XTestFakeKeyEvent.argtypes = [pointer, C.c_uint, integer, ulong]
        tst.XTestFakeButtonEvent.argtypes = [pointer, C.c_uint, integer, ulong]
        tst.XTestFakeMotionEvent.argtypes = [pointer, integer, integer, integer, ulong]
        x.XInitThreads()
        x.XSetErrorHandler(_forgive)
        self.d = x.XOpenDisplay(None)
        if not self.d:
            raise ComputerError("swax can't reach the X display")
        self.root = x.XDefaultRootWindow(self.d)
        self.lent: dict[int, int] = {}                      # letters that the user's keyboard doesn't have -> a free key that has them for now
        self.free: list[int] | None = None

    # ------------------------------------------------------------ the user's keys ---

    def _keymap(self) -> bytes:
        keys = (C.c_char * 32)()
        self.x.XQueryKeymap(self.d, keys)
        return keys.raw

    def is_down(self, key: str) -> bool:
        code = self.x.XKeysymToKeycode(self.d, keysym(key))
        return bool(self._keymap()[code // 8] >> code % 8 & 1)

    def _pointer(self) -> tuple[int, int, int]:
        """Where the pointer is, and which modifiers and buttons are held."""
        a, b, x, y, mask, more = C.c_ulong(), C.c_ulong(), C.c_int(), C.c_int(), C.c_uint(), (C.c_int(), C.c_int())
        self.x.XQueryPointer(self.d, self.root, C.byref(a), C.byref(b), C.byref(x), C.byref(y), C.byref(more[0]), C.byref(more[1]), C.byref(mask))
        return x.value, y.value, mask.value

    def held(self) -> bool:
        return bool(self._pointer()[2] & sum(self.MODIFIERS.values()))

    def pressed(self) -> bool:                              # swax lets each of its keys go before it looks
        return any(self._keymap()) or bool(self._pointer()[2] & self.BUTTONS)

    def recent(self) -> bool:
        if self.saver is None:
            return True
        self.saver.XScreenSaverAllocInfo.restype = C.POINTER(_Idle)
        self.saver.XScreenSaverQueryInfo.argtypes = [C.c_void_p, C.c_ulong, C.POINTER(_Idle)]
        info = self.saver.XScreenSaverAllocInfo()
        known = info and self.saver.XScreenSaverQueryInfo(self.d, self.root, info)
        recent = not known or info.contents.idle < QUIET * 1000
        if info:
            self.x.XFree(info)
        return recent

    # ------------------------------------------------------------------ windows ---

    def _property(self, window: int, name: str) -> list[int] | bytes:
        kind, form, count, left, data = C.c_ulong(), C.c_int(), C.c_ulong(), C.c_ulong(), C.c_void_p()
        atom = self.x.XInternAtom(self.d, name.encode(), 0)
        if self.x.XGetWindowProperty(self.d, window, atom, 0, 4096, 0, 0, C.byref(kind), C.byref(form), C.byref(count), C.byref(left), C.byref(data)) or not data:
            return []
        try:
            if form.value == 8:
                return C.string_at(data, count.value)
            return list(C.cast(data, C.POINTER(C.c_ulong))[0:count.value]) if form.value == 32 else []
        finally:
            self.x.XFree(data)

    def _window(self, pid: int, title: str) -> int:
        ours = [w for w in self._property(self.root, "_NET_CLIENT_LIST") if list(self._property(w, "_NET_WM_PID")) == [pid]]
        named = [w for w in ours if clean(bytes(self._property(w, "_NET_WM_NAME") or b"").decode(errors="replace")) == title]
        return (named or ours or [0])[0]

    def activate(self, pid: int, title: str) -> None:
        if window := self._window(pid, title):
            event = _ClientMessage(33, 0, 1, self.d, window, self.x.XInternAtom(self.d, b"_NET_ACTIVE_WINDOW", 0), 32, (C.c_long * 5)(2, 0, 0, 0, 0))
            self.x.XSendEvent(self.d, self.root, 0, 0x180000, C.byref(event))
            self.x.XSync(self.d, 0)

    def _inside(self, window: int, x: int, y: int) -> tuple[int, int, int]:
        """A point of the screen as this window counts it, and the window within it that is there."""
        there, down, child = C.c_int(), C.c_int(), C.c_ulong()
        self.x.XTranslateCoordinates(self.d, self.root, window, x, y, C.byref(there), C.byref(down), C.byref(child))
        return there.value, down.value, child.value

    def corner(self, pid: int, title: str) -> tuple[int, int]:
        x, y, _ = self._inside(self._window(pid, title) or self.root, 0, 0)
        return -x, -y

    def program_at(self, x: int, y: int) -> int:
        window, found = self.root, 0
        for _ in range(12):
            window = self._inside(window, x, y)[2]
            if not window:
                break
            found = (list(self._property(window, "_NET_WM_PID")) or [found])[0]
        return found

    # -------------------------------------------------------------------- input ---

    def _key(self, code: int, down: bool) -> None:
        self.tst.XTestFakeKeyEvent(self.d, code, int(down), 0)

    def _code(self, symbol: int) -> tuple[int, bool]:
        """The key for it on the user's keyboard, and whether it needs Shift. For a letter it doesn't have, a free key gets it."""
        state = _KeyboardState()
        self.x.XkbGetState(self.d, 0x100, C.byref(state))
        code = self.x.XKeysymToKeycode(self.d, symbol)
        if symbol in self.lent:
            return self.lent[symbol], False
        for level in (0, 1) if code else ():
            if self.x.XkbKeycodeToKeysym(self.d, code, state.group, level) == symbol or symbol >= 0xFF00 and symbol < 0x10000:
                return code, bool(level)
        if self.free is None:
            least, most = C.c_int(), C.c_int()
            self.x.XDisplayKeycodes(self.d, C.byref(least), C.byref(most))
            self.free = [c for c in range(least.value, most.value + 1) if not any(self.x.XkbKeycodeToKeysym(self.d, c, 0, level) for level in (0, 1))]
        if not self.free:
            raise ComputerError("The user's keyboard doesn't have this letter")
        code = self.free.pop()
        self._give(code, symbol)
        self.lent[symbol] = code
        time.sleep(0.05)                                    # the apps hear of it first
        return code, False

    def _give(self, code: int, symbol: int) -> None:
        self.x.XChangeKeyboardMapping(self.d, code, 2, (C.c_ulong * 2)(symbol, symbol), 1)
        self.x.XSync(self.d, 0)

    def keys(self, mods: list[str], key: str) -> None:
        code, shift = self._code(keysym(key))
        held = [self.x.XKeysymToKeycode(self.d, keysym(m)) for m in [*mods, *(["shift"] if shift and "shift" not in mods else [])]]
        for c in (*held, code):
            self._key(c, True)
        for c in (code, *reversed(held)):
            self._key(c, False)
        self.x.XSync(self.d, 0)

    def letter(self, letter: str) -> None:
        self.keys([], "tab" if letter == "\t" else letter)

    def done(self) -> None:
        """Gives the borrowed keys back."""
        if self.lent:
            time.sleep(0.2)                                 # an app may still be reading the last letters
        for code in self.lent.values():
            self._give(code, 0)
        self.free = [*(self.free or []), *self.lent.values()]
        self.lent = {}

    def click(self, x: int, y: int, button: int, times: int) -> None:
        left, top, _ = self._pointer()
        self.tst.XTestFakeMotionEvent(self.d, -1, x, y, 0)
        self.x.XSync(self.d, 0)
        time.sleep(0.05)
        for _ in range(times):
            for down in (1, 0):
                self.tst.XTestFakeButtonEvent(self.d, button, down, 0)
        self.x.XSync(self.d, 0)
        time.sleep(0.08)
        self.tst.XTestFakeMotionEvent(self.d, -1, left, top, 0)         # the user finds the pointer where it was
        self.x.XSync(self.d, 0)
