"""What the Computer button does in the same way on every system.

    computer.py ──▶ Screen.do("click", item, …) ──▶ Work, on a thread of its own ──▶ windows_ui, mac_ui or linux_ui

`Work` has the careful part of each step: is it still what the user was shown, is the right window in front, is the user
typing, did the text arrive. A system's own module fills in what only that system can do (the methods at the end of `Work`).

A step tries the control's own function first (a button is "invoked", a field gets its text), which needs neither the
mouse nor the keyboard and works while the user does something else. Only where an app doesn't offer that, the window
comes to the front and real input is sent, letter by letter: when another window comes to the front, or the user
begins to type, it ends at once.
"""

from __future__ import annotations

import queue
import threading
import time
import webbrowser
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as TooSlow
from contextlib import nullcontext
from typing import Any

from swarm.tools.computer import EVERY_STEP, FIELDS, App, ComputerError, Item, Window, click_risk, writes

MAX_ITEMS = 4_000
MAX_TREE_DEPTH = 60
CALL_TIMEOUT = 60.0
PAGE_WAIT = 2.5                 # seconds: how long a browser may take to give the text of its page
TYPED_AT_MOST = 2_000           # characters by keyboard, about half a minute
KEY_PAUSE = 0.015               # after each letter: apps lose or repeat letters that come in one burst
QUIET, QUIET_WAIT = 0.8, 10.0   # so long the user must not have typed, and so long that is waited for
ARRIVES = 1.0                   # how long a field may take to show what was typed
ACTS = {"click", "type", "press", "scroll", "open_app", "open_link"}
SAME_PLACE = 2                  # pixels


class Screen:
    """`do("read", window)`: runs one method of `Work` on the thread that owns it, and waits for the answer.
    Everything that belongs to the system stays on that thread; out come only Window and Item objects."""

    def __init__(self, work: Callable[[threading.Event], Work], stop: threading.Event | None = None):
        self._work, self._stop = work, stop or threading.Event()
        self._lock = threading.Lock()
        self._jobs: queue.Queue | None = None

    def do(self, what: str, *args: Any, timeout: float = CALL_TIMEOUT) -> Any:
        answer: Future = Future()
        with self._lock:
            if self._jobs is None:
                self._jobs = queue.Queue()
                threading.Thread(target=self._run, args=(self._jobs,), name="swax-computer", daemon=True).start()
            jobs = self._jobs
            jobs.put((what, args, answer))
        try:
            return answer.result(timeout)
        except TooSlow:
            self._leave(jobs)                   # the stuck thread stays behind; the next call gets a new one
            raise ComputerError("The app doesn't answer. It may be busy or stuck") from None

    def _leave(self, jobs: queue.Queue) -> None:
        with self._lock:
            if self._jobs is jobs:
                self._jobs = None

    def _run(self, jobs: queue.Queue) -> None:
        work, broken = None, None
        try:
            work = self._work(self._stop)
        except BaseException as exc:            # the next call tries again: the user may have allowed it by then
            broken = exc
            self._leave(jobs)
        while self._jobs is jobs or not jobs.empty():
            what, args, answer = jobs.get()
            try:
                if broken is not None:
                    raise broken
                if what in ACTS and self._stop.is_set():
                    raise ComputerError("Nothing was done: the user pressed Stop")
                with work.pool():
                    answer.set_result(getattr(work, what)(*args))
            except (ComputerError, ImportError) as exc:
                answer.set_exception(type(exc)(str(exc)))       # a fresh one: the old one holds on to objects of this thread
            except BaseException as exc:
                gone = work is not None and isinstance(exc, work.GONE)
                answer.set_exception(ComputerError("It is no longer on the screen, or the app didn't answer. Look again" if gone else f"{type(exc).__name__}: {exc}"))
            del args, answer


def page_in(items: list[Item]) -> bool:
    """Is there a page with something in it?"""
    return any(i.role == "document" and after.depth > i.depth for i, after in zip(items, items[1:]))


def plain(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u2029", "\n").replace("\xa0", " ").strip("\n")


def _who(item: Item) -> tuple:
    return item.role, item.name, item.auto_id, item.password


def _beside(items: list[Item], at: int) -> list[tuple[str, str]]:
    return [(i.role, i.name) for i in [*items[max(0, at - 3):at], *items[at + 1:at + 4]]]


class Work:
    SYSTEM = ""                                         # "Windows", for messages
    GONE: tuple[type[BaseException], ...] = ()          # what a system raises when the element or its app is gone
    SELECT_ALL: tuple[frozenset[str], str] = (frozenset({"ctrl"}), "a")
    TO_END: tuple[frozenset[str], str] = (frozenset({"ctrl"}), "end")

    def __init__(self, stop: threading.Event):
        self.stop = stop
        self._no_page: set[tuple[int, str]] = set()     # windows that gave no page after a full wait
        self._seen: dict[int, deque[list[Item]]] = {}   # the last two readings of a window
        self._own = 0.0                                 # when swax itself last used the keyboard or the mouse

    # ------------------------------------------------------------- reading ---

    def read(self, window: Window, everything: bool = False) -> list[Item]:
        items = self._with_page(window, everything)
        while len(self._seen) > 30:
            self._seen.pop(next(iter(self._seen)))
        self._seen.setdefault(window.handle, deque(maxlen=2)).append(items)
        return items

    def _with_page(self, window: Window, everything: bool) -> list[Item]:
        """A browser prepares its page only when someone asks for it: the first answer has the toolbar and no page."""
        items, end, about = self._read(window, everything), time.monotonic() + PAGE_WAIT, (window.handle, window.title)
        if page_in(items) or about in self._no_page or not self._has_web_page(window):
            return items
        while not self.stop.is_set():
            if time.monotonic() > end:
                self._no_page.add(about)
                break
            time.sleep(0.1)
            if page_in(items := self._read(window, everything)):
                break
        return items

    def full_text(self, item: Item) -> str:
        now = self._checked(item)
        if now.password:
            raise ComputerError("This is a password field. swax never reads those")
        return self._text(item) or now.value or now.name

    def _checked(self, item: Item, *, acts: bool = False) -> Item:
        """The item as it is right now. It must still be what the user and the model were shown."""
        self._same_window(item.window)
        try:
            now = self._fresh(item)
        except self.GONE:
            now = None
        if now is None or (now.role, now.name, now.password) != (item.role, item.name, item.password):
            now = self._again(item)
        if acts and not now.enabled:
            raise ComputerError(f"{item.ref} is disabled now, so nothing was done")
        return now

    def _again(self, item: Item) -> Item:
        """Many apps draw a button anew all the time: the old one is gone, and the same one stands in its place. It is taken
        only if there is no doubt, and never for a step that the user had to allow."""
        changed = ComputerError(f"Nothing was done: {item.ref} has changed since the last look. Look again")
        seen = next((r for r in self._seen.get(item.window.handle, ()) if any(i is item for i in r)), None)
        if seen is None or item.window.exe in EVERY_STEP or click_risk(item) or sum(_who(i) == _who(item) for i in seen) != 1:
            raise changed
        now = self._read(item.window, item.offscreen)
        found = [n for n, i in enumerate(now) if _who(i) == _who(item)]
        if len(found) != 1 or max(abs(a - b) for a, b in zip(now[found[0]].rect, item.rect)) > SAME_PLACE:
            raise changed
        if _beside(now, found[0]) != _beside(seen, next(n for n, i in enumerate(seen) if i is item)):
            raise changed
        item.element, item.key = now[found[0]].element, now[found[0]].key
        return now[found[0]]

    # ------------------------------------------------------------- acting ---

    def click(self, item: Item, button: str, double: bool) -> None:
        now = self._checked(item, acts=True)
        if button == "left" and not double and item.role in ("edit", "document"):
            self._focus(item)
        elif not self._do(item, now, button, double):
            self._mouse(item, button, double)

    def type(self, item: Item, text: str, replace: bool, enter: bool, writing_app: bool) -> str:
        """Returns what the model should know about it, mostly nothing."""
        now = self._checked(item, acts=True)
        if now.password:
            raise ComputerError("This is a password field. Ask the user to fill it in")
        if now.read_only or item.role not in FIELDS and "value" not in item.can and not item.focusable:
            raise ComputerError(f"{item.ref} is not a field that text can be typed into")
        replace = replace or self.only_choices(item)
        note, goal = "", text if replace else now.value + text
        there = self._set(item, now, goal, replace)
        if there != "done":
            whole = replace or there == "changed"                       # what the first try left behind goes too
            if len(goal if whole else text) > TYPED_AT_MOST:
                raise ComputerError(f"This field takes text only letter by letter, and {len(goal if whole else text)} characters are too many for that. "
                                    f"Type at most {TYPED_AT_MOST} at a time")
            self._focus(item, keyboard=True)
            before = self._text(item)
            if whole:
                self._keys(item.window, *self.SELECT_ALL)
                if not goal:
                    self._keys(item.window, frozenset(), "delete")
            else:
                goal = text
                self._keys(item.window, *self.TO_END)
            self._write(item, goal, writing_app)
            note = self._arrived(item, before, goal, whole)
        if enter:
            self._focus(item, keyboard=True)
            self._ready(item.window)
            self._keys(item.window, frozenset(), "enter")
        return note

    def press(self, window: Window, item: Item | None, expected: Item | None, mods: frozenset[str], key: str, times: int) -> None:
        self._same_window(window)
        if item is not None:
            self._checked(item, acts=True)
            self._focus(item, keyboard=True)
        else:
            self._front(window)
        for n in range(times):
            asks = item is None and expected is not None and not n
            focus = self._focused(window) if asks or writes(mods, key) else None
            if asks and (focus is None or focus.key != expected.key):
                raise ComputerError("Nothing was done: the focus is on something else now. Look again")
            if focus is not None and focus.password and writes(mods, key):
                raise ComputerError("The keyboard is in a password field. Only the user may fill that in")
            self._ready(window, f" after {n} of {times} times" if n else "")
            self._keys(window, mods, key)
            time.sleep(0.03)

    def scroll(self, window: Window, item: Item | None, parts: list[Item], direction: str, pages: int) -> None:
        self._same_window(window)

        def size(i: Item) -> int:
            return (i.rect[2] - i.rect[0]) * (i.rect[3] - i.rect[1])
        if item is not None and "scroll" not in item.can:
            x, y = (item.rect[0] + item.rect[2]) // 2, (item.rect[1] + item.rect[3]) // 2
            part = min((p for p in parts if p.rect[0] <= x <= p.rect[2] and p.rect[1] <= y <= p.rect[3]), key=size, default=None)
        else:
            part = item or max(parts, key=size, default=None)
        for _ in range(pages):
            moved = self._scroll_part(part, direction) if part else "no"
            if moved == "end":
                return
            if moved == "no":
                part = None
                x, y = self._point(window, item)
                self._ready(window)
                self._wheel(x, y, direction)
                self._own = time.monotonic()

    # ---------------------------------------- real input, for apps that need it ---

    def _quiet(self) -> None:
        """Waits until the user has stopped typing, so that no letter of theirs lands in the window that comes to the front."""
        if time.monotonic() - self._own < 1 or not self._recent():
            return
        self._pressed()                                 # forgets what was before
        began = last = time.monotonic()
        while time.monotonic() - last < QUIET:
            if self.stop.wait(0.02):
                raise ComputerError("Nothing was done: the user pressed Stop")
            if self._pressed():
                last = time.monotonic()
            if last - began > QUIET_WAIT:
                raise ComputerError("Nothing was done: the user is typing now, and this step needs the keyboard or the mouse. Try again in a moment")

    def _front(self, window: Window) -> None:
        self._quiet()
        for attempt in range(4):
            if self._in_front(window):
                return
            self._raise(window, attempt)
            time.sleep(0.12)
        if not self._in_front(window):
            raise ComputerError(f"{self.SYSTEM} did not let {window.app} come to the front. Ask the user to click on its window, then try again")

    def _has_focus(self, item: Item, seconds: float) -> bool:
        until = time.monotonic() + seconds              # apps need a moment for it
        while True:
            time.sleep(0.04)
            if self._focus_in(item):
                return True
            if time.monotonic() > until:
                return False

    def _focus(self, item: Item, *, keyboard: bool = False) -> None:
        if keyboard:
            self._front(item.window)
        for _ in range(2):
            self._set_focus(item)
            if not keyboard or self._has_focus(item, 0.4):
                return
        self._mouse(item, "left", False)                # some apps give the focus only to a click
        if not self._has_focus(item, 0.6):
            raise ComputerError(f"{item.ref} did not take the focus, so nothing was typed")

    def _ready(self, window: Window, done: str = "") -> None:
        """Before every piece of input: not stopped, still the right window, and the user isn't holding a key down."""
        for _ in range(40):
            if self.stop.is_set():
                raise ComputerError(f"The user pressed Stop{done}")
            if not self._in_front(window):
                raise ComputerError(f"Stopped{done}: another window has come to the front")
            if not self._held():
                return
            time.sleep(0.05)
        raise ComputerError(f"Stopped{done}: the user is holding a key down")

    def _write(self, item: Item, text: str, writing_app: bool) -> None:
        """New lines are typed with Shift outside of writing apps, where Enter alone would send a message."""
        try:
            self._letters(item, text.replace("\r\n", "\n"), writing_app)
        finally:
            self._written()

    def _letters(self, item: Item, text: str, writing_app: bool) -> None:
        home = self._focused(item.window)
        self._pressed()
        for done, letter in enumerate(text):
            at = f" after {done} of {len(text)} characters" if done else ""
            if self._pressed():
                raise ComputerError(f"Stopped{at}: the user has begun to type")
            self._ready(item.window, at)
            if done and not done % 20 and home is not None:
                now = self._focused(item.window)
                if now is not None and now.key != home.key and now.role in FIELDS:          # a list of suggestions may have it
                    raise ComputerError(f"Stopped{at}: the keyboard is in another field now")
            if letter == "\n":
                self._keys(item.window, frozenset() if writing_app else frozenset({"shift"}), "enter")
            else:
                self._letter(letter)
            time.sleep(KEY_PAUSE)
            self._own = time.monotonic()
            if letter == "\n":
                self._pressed()                         # that was swax itself

    def _arrived(self, item: Item, before: str | None, typed: str, whole: bool) -> str:
        """Keys can go nowhere, or an app loses some. The text itself is not repeated in what is said about it."""
        want, was, now = plain(typed), plain(before), None
        until = time.monotonic() + ARRIVES
        while before is not None and not self.stop.is_set():
            try:
                now = self._text(item)
            except self.GONE:
                return ""                               # the app drew it anew: the next look shows what is there
            if now is None or (plain(now) == want if whole else want in plain(now) and plain(now) != was) or not want:
                return ""
            if time.monotonic() > until:
                break
            time.sleep(0.05)
        if before is None or now is None:
            return ""
        if plain(now) == was and not (whole and was == want):
            raise ComputerError(f"The keys were pressed, but nothing has arrived in {item.ref}. Click into it first, or ask the user to")
        return "The field shows something else than what was typed. Look whether it is right."

    def _mouse(self, item: Item, button: str, double: bool) -> None:
        if item.offscreen:
            self._into_view(item)
        x, y = self._point(item.window, item)
        self._ready(item.window)
        self._click_at(x, y, button, double)
        self._own = time.monotonic()

    def open_link(self, link: str) -> None:
        webbrowser.open(link)

    # ------------------------------------------------- what each system fills in ---

    def pool(self) -> Any:
        """Around each call."""
        return nullcontext()

    def windows(self) -> list[Window]:
        """The open windows, the one in front first."""
        raise NotImplementedError

    def ancestors(self) -> set[int]:
        """The programs that swax runs in, such as the editor whose window has swax's own questions."""
        raise NotImplementedError

    def apps(self) -> list[App]:
        raise NotImplementedError

    def program_of(self, app: App) -> str:
        """What `Window.exe` will be for this app, "" when that can't be told."""
        raise NotImplementedError

    def open_app(self, app: App) -> None:
        raise NotImplementedError

    def only_choices(self, item: Item) -> bool:
        """A drop-down list that takes one of its entries and no text of one's own: there is nothing to add to."""
        return False

    def _same_window(self, window: Window) -> None:
        """Raises a ComputerError when the window is closed."""
        raise NotImplementedError

    def _read(self, window: Window, everything: bool) -> list[Item]:
        raise NotImplementedError

    def _has_web_page(self, window: Window) -> bool:
        return False

    def _fresh(self, item: Item) -> Item:
        raise NotImplementedError

    def _text(self, item: Item) -> str | None:
        """All the text of it as it is now. None: it can't be read. Never for a password field."""
        raise NotImplementedError

    def _do(self, item: Item, now: Item, button: str, double: bool) -> bool:
        """The click through the control's own function. False: it has none for this."""
        raise NotImplementedError

    def _set(self, item: Item, now: Item, goal: str, replace: bool) -> str:
        """Gives a field its text: "done", "no" (nothing has happened) or "changed" (into something else)."""
        raise NotImplementedError

    def _scroll_part(self, part: Item, direction: str) -> str:
        """One page: "yes", "end" (it can't go on) or "no" (it has no function for this)."""
        raise NotImplementedError

    def _focused(self, window: Window) -> Item | None:
        raise NotImplementedError

    def _focus_in(self, item: Item) -> bool:
        """Whether the item, or something inside it, has the keyboard."""
        raise NotImplementedError

    def _set_focus(self, item: Item) -> None:
        raise NotImplementedError

    def _in_front(self, window: Window) -> bool:
        raise NotImplementedError

    def _raise(self, window: Window, attempt: int) -> None:
        raise NotImplementedError

    def _held(self) -> bool:
        """The user holds Ctrl, Shift, Alt or the like."""
        raise NotImplementedError

    def _recent(self) -> bool:
        """There was input of any kind in the last QUIET seconds."""
        raise NotImplementedError

    def _pressed(self) -> bool:
        """The user has pressed a key or a mouse button since the last call. What `_letter` does doesn't count."""
        raise NotImplementedError

    def _keys(self, window: Window, mods: frozenset[str], key: str) -> None:
        raise NotImplementedError

    def _letter(self, letter: str) -> None:
        raise NotImplementedError

    def _written(self) -> None:
        """After the last letter, also when it was stopped."""

    def _point(self, window: Window, item: Item | None) -> tuple[int, int]:
        """Brings the window to the front. Then: a point of the item (or window) that is really to be seen."""
        raise NotImplementedError

    def _into_view(self, item: Item) -> None:
        raise NotImplementedError

    def _click_at(self, x: int, y: int, button: str, double: bool) -> None:
        raise NotImplementedError

    def _wheel(self, x: int, y: int, direction: str) -> None:
        raise NotImplementedError

    def programs_of(self, apps: list[App]) -> dict[str, str]:
        """Batch-resolve executable/bundle IDs for many apps in one worker-thread round-trip."""
        out: dict[str, str] = {}
        for app in apps:
            try:
                out[app.id] = str(self.program_of(app) or "")
            except Exception:
                out[app.id] = ""
        return out
