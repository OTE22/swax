"""How a step of the Computer button goes, the same on every system: against an app and a keyboard that are only pretended."""

from __future__ import annotations

import dataclasses
import threading
import time

import pytest

from swarm.tools import computer, screens
from swarm.tools.computer import ComputerError, Item, Window


class Gone(Exception):
    pass


class Fake(screens.Work):
    """An app with a field and some buttons. `drops` loses letters, `sets` says whether the field takes its text at once."""
    SYSTEM, GONE = "Fake", (Gone,)

    def __init__(self):
        super().__init__(threading.Event())
        self.window = Window(1, 1, "mail.exe", "Mail", "Letter")
        self.screen = [("edit", "Note"), ("button", "Bold"), ("button", "Italic"), ("button", "Send"), ("edit", "Password")]
        self.text, self.sets, self.drops, self.typing, self.front, self.sent, self.gen = "", "no", 0, [], True, [], 0
        self.keyboard, self.on_letter = "Note", lambda n: None
        self.items = self.read(self.window)

    def item(self, name):
        return next(i for i in self.items if i.name == name)

    def redraw(self):
        self.gen += 1

    def _read(self, window, everything):
        return [Item(role, name, window, key=(self.gen, name), element=(self.gen, name), value=self.text if name == "Note" else "", ref=f"e{n}",
                     can=frozenset({"value"} if role == "edit" else {"invoke"}), password=name == "Password", rect=(0, n * 20, 90, n * 20 + 18), focusable=True)
                for n, (role, name) in enumerate(self.screen)]

    def _fresh(self, item):
        if item.element[0] != self.gen:
            raise Gone
        return next(i for i in self._read(item.window, False) if i.name == item.element[1])

    def _same_window(self, window): ...
    def _text(self, item): return None if self.text is None else self.text
    def _do(self, item, now, button, double): return bool(self.sent.append(("do", item.name))) or True
    def _set(self, item, now, goal, replace):
        if self.sets == "done":
            self.text = goal
        return self.sets

    def _focused(self, window): return next((i for i in self._read(window, False) if i.name == self.keyboard), None)
    def _focus_in(self, item): return self.keyboard == item.name
    def _set_focus(self, item): self.keyboard = item.name
    def _in_front(self, window): return self.front
    def _raise(self, window, attempt): ...
    def _held(self): return False
    def _recent(self): return bool(self.typing)
    def _pressed(self): return bool(self.typing and self.typing.pop(0))

    def _keys(self, window, mods, key):
        self.sent.append(("+".join(sorted(mods)) + f"+{key}").lstrip("+"))
        if key == "enter" and self.keyboard == "Note" and self.sent.count("enter") + self.sent.count("shift+enter"):
            self.text += "\n"
        if key == "a" and mods:
            self.text = ""

    def _letter(self, letter):
        n = sum(1 for s in self.sent if s == "letter")
        self.sent.append("letter")
        self.on_letter(n + 1)
        if not (self.drops and n % self.drops == 0) and self.text is not None:
            self.text += letter


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(screens, "KEY_PAUSE", 0)
    monkeypatch.setattr(screens, "ARRIVES", 0.1)
    monkeypatch.setattr(screens, "QUIET", 0.1)
    monkeypatch.setattr(screens, "QUIET_WAIT", 0.3)
    return Fake()


def write(app, text, **how):
    return app.type(app.item("Note"), text, how.get("replace", False), how.get("enter", False), how.get("writing", False))


def test_a_field_that_takes_its_text_needs_no_keyboard(app):
    app.sets = "done"
    assert write(app, "مرحبا\nhi") == "" and app.text == "مرحبا\nhi" and not app.sent


def test_letters_are_typed_one_by_one_and_read_back(app):
    assert write(app, "Hi\nRana 👋") == "" and app.text == "Hi\nRana 👋"
    assert app.sent == ["ctrl+end", "letter", "letter", "shift+enter", *["letter"] * 6]
    app.text, app.sent = "old", []
    assert write(app, "", replace=True) == "" and app.sent == ["ctrl+a", "delete"]


def test_text_that_did_not_arrive_or_lost_letters_is_said(app):
    app.drops = 3
    assert "something else than what was typed" in write(app, "Rana Aziz")
    app.drops, app.text = 1, "secret draft"
    with pytest.raises(ComputerError, match="nothing has arrived") as said:
        write(app, "Rana")
    assert "secret" not in str(said.value) and "Rana" not in str(said.value)
    app.text = None                                         # an app that can't be read: nothing is claimed
    app.items = app.read(app.window)
    app.item("Note").value = ""
    assert app._arrived(app.item("Note"), None, "x", False) == ""


def test_too_much_for_the_keyboard_is_not_begun(app):
    with pytest.raises(ComputerError, match="letter by letter, and 2001 characters"):
        write(app, "x" * 2001)
    assert not app.sent
    app.sets = "done"
    assert write(app, "x" * 9000) == ""


def test_swax_gives_way_to_a_user_who_types(app):
    app.typing = [True] * 3 + [False] * 500                 # finishes a word: swax waits for it
    write(app, "ok")
    assert app.text == "ok"
    app._own, app.sent, app.typing = 0.0, [], [True] * 500
    with pytest.raises(ComputerError, match="the user is typing now"):
        write(app, "no")
    assert not app.sent

    app._own, app.typing, app.text = 0.0, [], ""
    app.on_letter = lambda n: app.typing.extend([True] * (n == 5))
    app.sent = []
    with pytest.raises(ComputerError, match="after 5 of 11 characters: the user has begun to type"):
        write(app, "hello there")
    assert app.text == "hello"


def test_typing_ends_when_the_window_or_the_field_is_another_one(app):
    app.on_letter = lambda n: setattr(app, "front", n < 4)
    with pytest.raises(ComputerError, match="after 4 of 11 characters: another window"):
        write(app, "hello there")
    app.front, app.text, app.sent = True, "", []
    app.on_letter = lambda n: setattr(app, "keyboard", "Password" if n > 6 else "Note")
    with pytest.raises(ComputerError, match="after 20 of 30 characters: the keyboard is in another field"):
        write(app, "x" * 30)
    app.on_letter = lambda n: app.stop.set() if n == 3 else None
    app.front, app.keyboard, app.sent = True, "Note", []
    with pytest.raises(ComputerError, match="pressed Stop after 3 of 5"):
        write(app, "hello")


def test_nothing_is_ever_pressed_into_a_password_field(app):
    secret = app.item("Password")
    for mods, key in ((), "a"), (("shift",), "a"), ((), "space"), ((computer.main_key(),), "v"), (("shift",), "insert"):
        for item in (secret, None):
            app.keyboard = "Password"
            with pytest.raises(ComputerError, match="password"):
                app.press(app.window, item, None, frozenset(mods), key, 1)
    with pytest.raises(ComputerError, match="password"):
        app.type(secret, "x", True, False, False)
    assert not app.sent
    app.press(app.window, secret, None, frozenset(), "tab", 2)
    assert app.sent == ["tab", "tab"]


def test_a_button_that_was_drawn_anew_is_found_again(app):
    bold = app.item("Bold")
    app.redraw()
    app.click(bold, "left", False)
    assert app.sent == [("do", "Bold")] and bold.element[0] == 1


@pytest.mark.parametrize("change", ["risky", "moved", "other neighbours", "two of them", "gone", "old look"])
def test_but_only_without_a_doubt(app, change):
    target = app.item("Send" if change == "risky" else "Bold")
    if change == "moved":
        app.screen.insert(0, ("text", "New"))
    elif change == "other neighbours":
        app.screen[2] = ("button", "Delete")
    elif change == "two of them":
        app.screen[2] = ("button", "Bold")
    elif change == "gone":
        app.screen[1] = ("button", "Undo")
    elif change == "old look":
        app.read(app.window), app.read(app.window)
    app.redraw()
    with pytest.raises(ComputerError, match="has changed since the last look"):
        app.click(target, "left", False)
    assert not app.sent


def test_the_thread_starts_again_after_a_failed_start():
    tries = []

    def work(stop):
        tries.append(1)
        if len(tries) == 1:
            raise ComputerError("macOS must allow it first")
        return Fake()
    s = screens.Screen(work)
    with pytest.raises(ComputerError, match="must allow"):
        s.do("_held")
    assert s.do("_held") is False


# ------------------------------------------------------------------ Esc, twice ---

@pytest.fixture
def escape(monkeypatch):
    state = {"down": False, "looked": 0}

    def down():
        state["looked"] += 1
        return state["down"]
    monkeypatch.setattr(computer, "_ui", lambda: type("Ui", (), {"escape_down": staticmethod(down)}))

    def tap():
        for state["down"] in (True, False):                 # each until it was surely seen, however busy the computer is
            seen, until = state["looked"], time.monotonic() + 5
            while state["looked"] < seen + 3 and time.monotonic() < until:
                time.sleep(0.005)
    return tap


def test_esc_twice_stops_every_chat_that_uses_the_computer(escape):
    watch, calls = computer._Watch(), []
    watch.begin("a", lambda: calls.append("a"))
    watch.begin("b", lambda: calls.append("b"))
    time.sleep(0.05)
    escape()
    time.sleep(1.05)
    escape()                                                # too late to be a second one
    assert not calls
    escape()
    assert calls == ["a", "b"]
    watch.ours = time.monotonic() + 0.5                     # swax itself presses it
    escape(), escape()
    assert len(calls) == 2
    watch.end("a"), watch.end("b")
    until = time.monotonic() + 5                            # it ends by itself; how fast depends on the computer
    while any(t.name == "swax-escape" for t in threading.enumerate()) and time.monotonic() < until:
        time.sleep(0.01)
    assert not [t for t in threading.enumerate() if t.name == "swax-escape" and t.is_alive()]


# ------------------------------------------------------------------- a Mac's keys ---

def test_the_shortcuts_of_a_mac(monkeypatch):
    monkeypatch.setattr(computer, "MAC", True)
    assert computer.keys_of("Command+Shift+S") == (frozenset({"cmd", "shift"}), "s") == computer.keys_of("win+shift+s")
    field = Item("edit", "Note", Window(1, 1, "com.apple.mail", "Mail", ""))
    risk = lambda keys: bool(computer.key_risk(*computer.keys_of(keys), field))     # noqa: E731
    assert not risk("cmd+c") and not risk("cmd+left") and not risk("alt+left") and risk("cmd+q") and risk("ctrl+c") and risk("cmd+w")
    assert (frozenset({"cmd"}), "space") in computer.MAC_KEYS and computer.writes(frozenset({"cmd"}), "v")


def test_a_window_is_read_until_it_is_still(monkeypatch):
    w, readings = Window(1, 1, "a.exe", "A", "T"), iter(["1", "2", "3", "3", *"456789" * 99])

    class S:
        def do(self, what, *a, **k):
            return [dataclasses.replace(w)] if what == "windows" else [Item("button", next(readings), a[0], key=1)]
    monkeypatch.setattr(computer, "screen", lambda s=S(): s)
    monkeypatch.setattr(computer, "desk", computer.Desk())
    monkeypatch.setattr(computer, "SETTLE", 0.01)
    monkeypatch.setattr(computer, "STILL", 0.3)
    window = computer.desk.set_windows([w])[0]
    assert 'button "3"' in computer._after("Done.", window, {1})
    assert "still changing" in computer._after("Done.", window, {1})
