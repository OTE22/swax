"""Reads and uses the windows of other programs on a Mac through its accessibility system (AXUIElement).

How a step goes is in screens.py; this is what only macOS can do. The user has to allow it once, in System Settings under
Privacy & Security, Accessibility: the permission is given to the program that swax runs in, such as Visual Studio Code.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from swarm.tools import screens
from swarm.tools.computer import FIELDS, App, ComputerError, Item, Window, clean
from swarm.tools.screens import MAX_ITEMS, MAX_TREE_DEPTH, QUIET, plain

READ_WAIT = 8.0                                 # seconds: a page that takes longer is read as far as it goes
ROLES = {
    "AXButton": "button", "AXMenuButton": "button", "AXDisclosureTriangle": "button", "AXColorWell": "button", "AXPopUpButton": "combo box",
    "AXCheckBox": "check box", "AXRadioButton": "radio button", "AXTextField": "edit", "AXTextArea": "document", "AXComboBox": "combo box", "AXLink": "link",
    "AXMenuItem": "menu item", "AXMenuBarItem": "menu item", "AXMenu": "menu", "AXMenuBar": "menu bar", "AXStaticText": "text", "AXHeading": "text",
    "AXImage": "image", "AXTabGroup": "tabs", "AXSlider": "slider", "AXIncrementor": "spinner", "AXTable": "table", "AXOutline": "tree", "AXRow": "list item",
    "AXCell": "data item", "AXList": "list", "AXScrollArea": "pane", "AXWebArea": "document", "AXToolbar": "tool bar", "AXProgressIndicator": "progress bar",
    "AXWindow": "window", "AXSheet": "window", "AXDrawer": "window", "AXPopover": "window"}
BY_SUBROLE = {"AXTabButton": "tab", "AXOutlineRow": "tree item", "AXSwitch": "check box", "AXToggle": "check box", "AXSortButton": "column header"}
SKIPPED = {"AXScrollBar", "AXSplitter", "AXGrowArea", "AXValueIndicator", "AXColumn", "AXMenuBarExtra"}
PRESSED = {"button", "check box", "radio button", "tab", "link", "menu item", "combo box", "column header"}
VALUES = {*FIELDS, "text", "check box", "radio button", "tab", "slider", "progress bar"}        # what has more to say than its title
SECRET = "AXSecureTextField"
FIRST = ["AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXIdentifier", "AXHelp", "AXEnabled", "AXFocused", "AXPosition", "AXSize", "AXSelected",
         "AXExpanded", "AXPlaceholderValue", "AXTitleUIElement", "AXDisclosing"]

# errors: the control doesn't do this, so another way may work. After any other one the step has begun, and is never done twice
NOT_POSSIBLE = {-25200, -25201, -25205, -25206, -25208}
GONE, NOT_ALLOWED = -25202, -25211

CODES = {"enter": 36, "tab": 48, "space": 49, "backspace": 51, "escape": 53, "delete": 117, "insert": 114, "home": 115, "end": 119, "pageup": 116,
         "pagedown": 121, "left": 123, "right": 124, "down": 125, "up": 126, "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98,
         "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111, "cmd": 55, "shift": 56, "alt": 58, "ctrl": 59}
ANSI = dict(zip("asdfghjklzxcvbnmqwertyuiop1234567890-=[];'\\,./`", (
    0, 1, 2, 3, 5, 4, 38, 40, 37, 6, 7, 8, 9, 11, 45, 46, 12, 13, 14, 15, 17, 16, 32, 34, 31, 35, 18, 19, 20, 21, 23, 22, 26, 28, 25, 29, 27, 24, 33, 30,
    41, 39, 42, 43, 47, 44, 50)))
FLAGS = {"shift": 1 << 17, "ctrl": 1 << 18, "alt": 1 << 19, "cmd": 1 << 20}
HARDWARE, PRIVATE, SESSION = 1, -1, 1           # where key states come from, whose events ours are, and where they go in
KEY_DOWN, LEFT_DOWN, RIGHT_DOWN = 10, 1, 3

ALLOW = ("macOS must allow it first. In System Settings, under Privacy & Security, Accessibility, turn on the app that swax runs in "
         "(such as Visual Studio Code), then try again. If it is on already, turn it off and on")


class Gone(Exception):
    """The element, or its app, is no longer there."""


def escape_down() -> bool:
    import Quartz
    return bool(Quartz.CGEventSourceKeyState(HARDWARE, CODES["escape"]))


class Screen(screens.Screen):
    def __init__(self, stop: threading.Event | None = None):
        super().__init__(_Work, stop)


class _Work(screens.Work):
    SYSTEM, GONE = "macOS", (Gone,)
    SELECT_ALL = frozenset({"cmd"}), "a"
    TO_END = frozenset({"cmd"}), "down"

    def __init__(self, stop: threading.Event):
        super().__init__(stop)
        import AppKit
        import ApplicationServices
        import Quartz
        self.ax, self.q, self.kit = ApplicationServices, Quartz, AppKit
        if not self.ax.AXIsProcessTrustedWithOptions({self.ax.kAXTrustedCheckOptionPrompt: True}):
            raise ComputerError(ALLOW)
        self.everywhere = self.ax.AXUIElementCreateSystemWide()
        self.ax.AXUIElementSetMessagingTimeout(self.everywhere, 2.0)
        self.source = self.q.CGEventSourceCreate(PRIVATE)
        self._elements: dict[Any, int] = {}             # each window -> its handle
        self._pages: dict[int, bool] = {}               # apps that were asked for their web pages, and whether they have any
        self._asked = time.monotonic()                  # when `_pressed` was last asked
        self._codes: dict[str, tuple[int, bool]] = {}

    def pool(self) -> Any:
        import objc
        return objc.autorelease_pool()

    # ------------------------------------------------------------- asking ---

    def _get(self, element: Any, name: str) -> Any:
        error, value = self.ax.AXUIElementCopyAttributeValue(element, name, None)
        if error in (GONE, NOT_ALLOWED):
            raise Gone if error == GONE else ComputerError(ALLOW)
        return value if error == 0 else None

    def _many(self, element: Any, names: list[str]) -> dict[str, Any]:
        """Attributes in one question. Those that it doesn't have come as an error in their place, and are left out."""
        error, values = self.ax.AXUIElementCopyMultipleAttributeValues(element, names, 0, None)
        if error == GONE:
            raise Gone
        if error or values is None:
            return {}
        return {n: v for n, v in zip(names, values) if v is not None and not self._is_error(v)}

    def _is_error(self, value: Any) -> bool:
        return isinstance(value, self.ax.AXValueRef) and self.ax.AXValueGetType(value) == self.ax.kAXValueAXErrorType

    def _pair(self, value: Any, kind: Any) -> tuple[float, float]:
        ok, pair = self.ax.AXValueGetValue(value, kind, None) if value is not None else (False, None)
        return (float(pair[0]), float(pair[1])) if ok and pair is not None else (0.0, 0.0)

    def _app(self, pid: int) -> Any:
        app = self.ax.AXUIElementCreateApplication(pid)
        self.ax.AXUIElementSetMessagingTimeout(app, 2.0)
        return app

    def _pid_of(self, element: Any) -> int:
        error, pid = self.ax.AXUIElementGetPid(element, None)
        return 0 if error else pid

    # ------------------------------------------------------------- windows ---

    def windows(self) -> list[Window]:
        shown = self.q.CGWindowListCopyWindowInfo(self.q.kCGWindowListOptionOnScreenOnly | self.q.kCGWindowListExcludeDesktopElements, self.q.kCGNullWindowID) or []
        out = []
        for pid in dict.fromkeys(int(w["kCGWindowOwnerPID"]) for w in shown if w.get("kCGWindowLayer") == 0):       # from front to back
            running = self.kit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if running is None:
                continue
            file = running.executableURL()
            exe = str(running.bundleIdentifier() or (Path(str(file.path())).name if file else "")).lower()
            name = clean(str(running.localizedName() or exe or "Unknown program"))
            try:
                windows = self._get(self._app(pid), "AXWindows") or []
                for w in windows:
                    about = self._many(w, ["AXRole", "AXTitle"])
                    if about.get("AXRole") == "AXWindow":
                        out.append(Window(self._elements.setdefault(w, len(self._elements) + 1), pid, exe, name, clean(str(about.get("AXTitle") or "")) or name))
            except Gone:
                continue
        return out

    def ancestors(self) -> set[int]:
        rows = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=10).stdout.split("\n")
        parent = {int(p): int(pp) for p, pp in (r.split() for r in rows if r.strip())}
        found, pid = set(), os.getpid()
        while pid > 1 and pid not in found:
            found.add(pid)
            pid = parent.get(pid, 0)
        return found

    def _element(self, window: Window) -> Any:
        return next((e for e, n in self._elements.items() if n == window.handle), None)

    def _same_window(self, window: Window) -> None:
        element = self._element(window)
        try:
            if element is not None and self._get(element, "AXRole"):
                return
        except Gone:
            pass
        raise ComputerError(f"The window of {window.app} is closed")

    def _has_web_page(self, window: Window) -> bool:
        """Chrome and the apps built on it say what is on their pages only when they are asked to."""
        if window.pid not in self._pages:
            app = self._app(window.pid)
            chromes = window.exe.startswith(("com.google.chrome", "com.microsoft.edgemac", "com.brave.", "com.vivaldi.", "com.operasoftware.", "org.chromium.",
                                             "company.thebrowser.", "org.mozilla."))
            electron = self._give(app, "AXManualAccessibility", True) == 0
            if chromes and not electron:
                self._give(app, "AXEnhancedUserInterface", True)
            self._pages[window.pid] = electron or chromes
        return self._pages[window.pid]

    # ------------------------------------------------------------- reading ---

    def _read(self, window: Window, everything: bool) -> list[Item]:
        self._same_window(window)
        out: list[Item] = []
        until = time.monotonic() + READ_WAIT
        app = self._app(window.pid)
        for menu in self._get(app, "AXChildren") or []:             # a context menu
            if self._get(menu, "AXRole") == "AXMenu":
                self._walk(menu, window, 0, everything, None, until, out)
        self._walk(self._element(window), window, 0, everything, None, until, out)
        if bar := self._get(app, "AXMenuBar"):
            self._menus(bar, window, everything, until, out)
        for item in out:
            if not item.name and item.role in ("list item", "tree item", "data item"):          # a row is called what is written in it
                at = next(n for n, i in enumerate(out) if i is item)
                words = []
                for i in out[at + 1:at + 12]:
                    if i.depth <= item.depth:
                        break
                    if i.role in ("text", "edit") and not i.password:
                        words.append(i.name or clean(i.value))
                item.name = ", ".join(dict.fromkeys(w for w in words if w))[:160]
        return out

    def _menus(self, bar: Any, window: Window, everything: bool, until: float, out: list[Item]) -> None:
        """The menu bar at the top of the screen. What is in a closed menu is found by a search, and can be used without opening it."""
        for entry in (self._get(bar, "AXChildren") or [])[1:]:      # the first is the Apple menu, with Shut Down and the like
            item = self._item(entry, window, 1)
            out.append(item)
            if everything or item.state == "selected":
                for menu in self._get(entry, "AXChildren") or []:
                    self._walk(menu, window, 2, True, None, until, out)

    def _walk(self, element: Any, window: Window, depth: int, everything: bool, view: tuple[int, int, int, int] | None, until: float, out: list[Item]) -> None:
        if len(out) >= MAX_ITEMS or depth > MAX_TREE_DEPTH or time.monotonic() > until or self.stop.is_set():
            return
        try:
            item = self._item(element, window, depth)
        except Gone:
            return
        if item.auto_id == "-":                                     # one of those that are left out
            return
        r = item.rect
        if view and r[2] > r[0] and (r[2] <= view[0] or r[0] >= view[2] or r[3] <= view[1] or r[1] >= view[3]):
            item.offscreen = True
            if not everything:
                return
        out.append(item)
        if item.password:
            return
        if "scroll" in item.can and r[2] > r[0]:
            view = r if view is None else (max(r[0], view[0]), max(r[1], view[1]), min(r[2], view[2]), min(r[3], view[3]))
        few = {"table": "AXVisibleRows", "tree": "AXVisibleRows", "list": "AXVisibleChildren"}.get(item.role) if not everything else None
        children = (self._get(element, few) if few else None) or self._get(element, "AXChildren") or []
        for child in children:
            self._walk(child, window, depth + 1, everything, view, until, out)

    def _item(self, element: Any, window: Window, depth: int = 0) -> Item:
        got = self._many(element, FIRST)
        kind, sub = str(got.get("AXRole") or ""), str(got.get("AXSubrole") or "")
        if not kind:
            raise Gone
        role, password = BY_SUBROLE.get(sub) or ROLES.get(kind, "group"), sub == SECRET
        can, state, value = set(), [], ""
        raw = self._get(element, "AXValue") if role in VALUES and not password else None        # the text of a password field is never asked for
        name = clean(str(got.get("AXTitle") or got.get("AXDescription") or ""))
        if role == "text":
            name = clean(str(raw or "")) or name
        elif role in ("check box", "radio button", "tab"):
            state.append({0: "not checked", 1: "checked", 2: "partly checked"}.get(int(raw), "") if isinstance(raw, (int, float)) else "")
            if role != "check box":
                state = ["selected" if "checked" == state[0] else ""]
            can.add("toggle" if role == "check box" else "select")
        elif raw is not None and not password:
            value = f"{raw:g}" if isinstance(raw, float) else str(raw)
        if not name and (label := got.get("AXTitleUIElement")) is not None:
            try:
                name = clean(str(self._get(label, "AXValue") or self._get(label, "AXTitle") or "")).rstrip(":")
            except Gone:
                pass
        if role in PRESSED:
            can.add("invoke")
        if role in ("list item", "tree item", "data item", "menu item") and "AXSelected" in got:
            can.add("select")
            state.append("selected" if got["AXSelected"] else "")
        opened = got.get("AXExpanded", got.get("AXDisclosing"))
        if opened is not None and role in ("combo box", "button", "tree item"):
            state.append("expanded" if opened else "collapsed")
        read_only = False
        if role in FIELDS:
            error, settable = self.ax.AXUIElementIsAttributeSettable(element, "AXValue", None)
            read_only = kind in ("AXPopUpButton", "AXWebArea") or bool(error) or not settable
            can |= set() if read_only else {"value"}
        if kind in ("AXScrollArea", "AXWebArea"):
            can.add("scroll")
        (x, y), (w, h) = self._pair(got.get("AXPosition"), self.ax.kAXValueCGPointType), self._pair(got.get("AXSize"), self.ax.kAXValueCGSizeType)
        return Item(role=role, name=name, window=window, depth=depth, value=value, auto_id="-" if kind in SKIPPED else str(got.get("AXIdentifier") or ""),
                    help=clean(str(got.get("AXPlaceholderValue") or got.get("AXHelp") or "")), key=element, can=frozenset(can),
                    enabled=bool(got.get("AXEnabled", True)), password=password, focused=bool(got.get("AXFocused")), focusable=role in FIELDS or role in PRESSED,
                    read_only=read_only, state=", ".join(s for s in state if s), rect=(int(x), int(y), int(x + w), int(y + h)), element=element)

    def _fresh(self, item: Item) -> Item:
        now = self._item(item.element, item.window)
        if not now.name and item.role in ("list item", "tree item", "data item"):
            now.name = item.name                                    # it was put together from what is in the row
        return now

    def _text(self, item: Item) -> str | None:
        value = self._get(item.element, "AXValue")
        return None if value is None else str(value)

    # ------------------------------------------------------------- acting ---

    def _give(self, element: Any, name: str, value: Any) -> int:
        return self.ax.AXUIElementSetAttributeValue(element, name, value)

    def _do(self, item: Item, now: Item, button: str, double: bool) -> bool:
        e = item.element
        if button == "left" and not double and item.role in ("list item", "tree item", "data item") and "select" in now.can and self._give(e, "AXSelected", True) == 0:
            return True
        error, names = self.ax.AXUIElementCopyActionNames(e, None)
        for name in (("AXShowMenu",) if button == "right" else ("AXOpen",) if double else ("AXPress", "AXPick", "AXConfirm")):
            if not error and name in (names or ()) and self.ax.AXUIElementPerformAction(e, name) not in NOT_POSSIBLE:
                return True                                         # also when it doesn't answer: a dialog that it opened waits for the user
        return False

    def _set(self, item: Item, now: Item, goal: str, replace: bool) -> str:
        if "value" not in now.can:
            return "no"
        if now.value and not replace and item.role == "document":   # added at the end, so the document keeps its formatting
            end = len(now.value.encode("utf-16-le")) // 2
            self._give(item.element, "AXSelectedTextRange", self.ax.AXValueCreate(self.ax.kAXValueCFRangeType, (end, 0)))
            error = self._give(item.element, "AXSelectedText", goal[len(now.value):])
        else:
            error = self._give(item.element, "AXValue", goal)
        there: str | None = now.value
        for _ in range(1 if error else 10):                         # the app does it in its own time
            time.sleep(0.03)
            if plain(there := self._text(item)) == plain(goal):
                return "done"
        return "no" if plain(there) == plain(now.value) else "changed"

    def _scroll_part(self, part: Item, direction: str) -> str:
        e = part.element
        for _ in range(3):                                          # a web page lies in something that scrolls
            if e is None:
                break
            if self.ax.AXUIElementPerformAction(e, f"AXScroll{direction.capitalize()}ByPage") == 0:
                time.sleep(0.15)
                return "yes"
            e = self._get(e, "AXParent")
        return "no"

    def _focused(self, window: Window) -> Item | None:
        focus = self._get(self.everywhere, "AXFocusedUIElement")
        if focus is None or self._pid_of(focus) != window.pid:
            return None
        try:
            return self._item(focus, window)
        except Gone:
            return None

    def _focus_in(self, item: Item) -> bool:
        focus = self._get(self.everywhere, "AXFocusedUIElement")
        for _ in range(6):
            if focus is None or focus == item.element:
                break
            focus = self._get(focus, "AXParent")
        return focus is not None and focus == item.element

    def _set_focus(self, item: Item) -> None:
        self._give(item.element, "AXFocused", True)

    # ---------------------------------------- real input, for apps that need it ---

    def _in_front(self, window: Window) -> bool:
        app = self._app(window.pid)
        return bool(self._get(app, "AXFrontmost")) and self._get(app, "AXFocusedWindow") == self._element(window)

    def _raise(self, window: Window, attempt: int) -> None:
        element = self._element(window)
        if self._get(element, "AXMinimized"):
            self._give(element, "AXMinimized", False)
        self.ax.AXUIElementPerformAction(element, "AXRaise")
        self._give(element, "AXMain", True)
        self._give(self._app(window.pid), "AXFrontmost", True)
        if attempt and (running := self.kit.NSRunningApplication.runningApplicationWithProcessIdentifier_(window.pid)):
            running.activateWithOptions_(2)
        time.sleep(0.1)

    def _since(self) -> float:
        """Seconds since the user last pressed a key or a mouse button."""
        return min(self.q.CGEventSourceSecondsSinceLastEventType(HARDWARE, kind) for kind in (KEY_DOWN, LEFT_DOWN, RIGHT_DOWN))

    def _recent(self) -> bool:
        return self._since() < QUIET

    def _pressed(self) -> bool:
        now, since = time.monotonic(), self._since()
        asked, self._asked = self._asked, now
        return now - since > asked and abs(now - since - self._own) > 0.03      # and it wasn't swax itself

    def _held(self) -> bool:
        return bool(self.q.CGEventSourceFlagsState(HARDWARE) & sum(FLAGS.values()))

    def _post(self, event: Any, flags: int = 0) -> None:
        self.q.CGEventSetFlags(event, flags)
        self.q.CGEventPost(SESSION, event)

    def _code(self, key: str) -> tuple[int, bool]:
        """The key that gives this letter on the user's keyboard: on a French one, A is where others have Q."""
        if key in CODES:
            return CODES[key], False
        if not self._codes:
            for shift in (True, False):
                for code in range(51):
                    event = self.q.CGEventCreateKeyboardEvent(None, code, True)
                    self.q.CGEventSetFlags(event, FLAGS["shift"] if shift else 0)
                    _, letter = self.q.CGEventKeyboardGetUnicodeString(event, 4, None, None)
                    if letter and str(letter).isprintable():
                        self._codes[str(letter)] = code, shift
            if not any("a" <= c <= "z" for c in self._codes):       # Arabic and the like: shortcuts go by the Latin keys
                self._codes |= {c: (code, False) for c, code in ANSI.items()}
        if key not in self._codes:
            raise ComputerError(f"The user's keyboard has no key {key!r}")
        return self._codes[key]

    def _keys(self, window: Window, mods: frozenset[str], key: str) -> None:
        code, shift = self._code(key)
        flags = sum(FLAGS[m] for m in {*mods, *(("shift",) if shift else ())})
        for down in (True, False):
            self._post(self.q.CGEventCreateKeyboardEvent(self.source, code, down), flags)
            time.sleep(0.005)
        self._own = time.monotonic()

    def _letter(self, letter: str) -> None:
        for down in (True, False):
            event = self.q.CGEventCreateKeyboardEvent(self.source, 0, down)
            self.q.CGEventKeyboardSetUnicodeString(event, len(letter.encode("utf-16-le")) // 2, letter)
            self._post(event)

    def _point(self, window: Window, item: Item | None) -> tuple[int, int]:
        self._front(window)
        got = self._many(item.element if item else self._element(window), ["AXPosition", "AXSize"])
        (x, y), (w, h) = self._pair(got.get("AXPosition"), self.ax.kAXValueCGPointType), self._pair(got.get("AXSize"), self.ax.kAXValueCGSizeType)
        if w <= 0 or h <= 0:
            raise ComputerError(f"{item.ref if item else 'It'} can't be seen now, so it can't be clicked. Scroll to it first")
        x, y = x + w / 2, y + h / 2
        error, under = self.ax.AXUIElementCopyElementAtPosition(self.everywhere, x, y, None)
        if error or under is None or self._pid_of(under) != window.pid:
            raise ComputerError("Nothing was done: another window covers it")
        return int(x), int(y)

    def _into_view(self, item: Item) -> None:
        self.ax.AXUIElementPerformAction(item.element, "AXScrollToVisible")
        time.sleep(0.2)

    def _click_at(self, x: int, y: int, button: str, double: bool) -> None:
        q, before = self.q, self.q.CGEventGetLocation(self.q.CGEventCreate(None))
        right = button == "right"
        self._post(q.CGEventCreateMouseEvent(self.source, q.kCGEventMouseMoved, (x, y), q.kCGMouseButtonLeft))
        time.sleep(0.03)
        for click in range(1, 3 if double else 2):
            for kind in ((q.kCGEventRightMouseDown, q.kCGEventRightMouseUp) if right else (q.kCGEventLeftMouseDown, q.kCGEventLeftMouseUp)):
                event = q.CGEventCreateMouseEvent(self.source, kind, (x, y), q.kCGMouseButtonRight if right else q.kCGMouseButtonLeft)
                q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, click)
                self._post(event)
                time.sleep(0.02)
        time.sleep(0.05)
        q.CGWarpMouseCursorPosition(before)                         # the user finds the pointer where it was

    def _wheel(self, x: int, y: int, direction: str) -> None:
        q, before = self.q, self.q.CGEventGetLocation(self.q.CGEventCreate(None))
        self._post(q.CGEventCreateMouseEvent(self.source, q.kCGEventMouseMoved, (x, y), q.kCGMouseButtonLeft))
        lines = 10 if direction in ("up", "left") else -10
        self._post(q.CGEventCreateScrollWheelEvent(self.source, q.kCGScrollEventUnitLine, 2, *((lines, 0) if direction in ("up", "down") else (0, lines))))
        time.sleep(0.1)
        q.CGWarpMouseCursorPosition(before)

    # ------------------------------------------------------------- opening ---

    def apps(self) -> list[App]:
        found: dict[str, App] = {}
        folders = (Path.home() / "Applications", Path("/Applications"), Path("/System/Applications"))
        for path in [Path("/System/Library/CoreServices/Finder.app"), *(p for f in folders for pattern in ("*.app", "*/*.app") for p in f.glob(pattern))]:
            found.setdefault(path.stem, App(clean(path.stem), str(path)))
        return list(found.values())

    def program_of(self, app: App) -> str:
        try:
            with open(Path(app.id, "Contents", "Info.plist"), "rb") as file:
                return str(plistlib.load(file).get("CFBundleIdentifier") or "").lower()
        except (OSError, ValueError, plistlib.InvalidFileException):
            return ""

    def open_app(self, app: App) -> None:
        subprocess.Popen(["/usr/bin/open", app.id])
