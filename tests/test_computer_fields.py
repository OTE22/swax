"""Typing into the fields of a form: dates made of parts, numbers, lists, and areas that only look like a field.

The rules run on every system. The last part uses a real Edge with a page of our own, on a desktop that nobody sees and
with a new, empty profile.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_computer import Chat
from test_computer_steps import Fake, app, write  # noqa: F401

from swarm.tools import computer, screens
from swarm.tools.computer import ComputerError

US = ["month", "day", "year"]
US_WHEN = [*US, "hour", "minute", "half"]
GERMAN_WHEN = ["day", "month", "year", "hour", "minute"]


# --------------------------------------------------------------- the parts of a date ---

@pytest.mark.parametrize("ranges, kinds", [
    ([(1, 12), (1, 31), (1, 275760)], US),
    ([(1, 31), (1, 12), (1, 275760)], ["day", "month", "year"]),
    ([(1, 12), (1, 31), (1, 275760), (1, 12), (0, 59), (1, 2)], US_WHEN),
    ([(1, 31), (1, 12), (1, 9999), (0, 23), (0, 59)], GERMAN_WHEN),
    ([(1, 12), (0, 59), (1, 2)], ["hour", "minute", "half"]),
    ([(0, 23), (0, 59), (0, 59)], ["hour", "minute", "second"]),
    ([(1, 53), (1, 275760)], ["week", "year"]),
    ([(1, 12), (1, 275760)], ["month", "year"]),
    ([(0, 100), (0, 5000)], []),                             # two numbers, and no date
    ([(1, 12), (1, 12), (1, 9999)], []),                     # nobody can tell which one is the month
])
def test_the_parts_are_known_by_their_ranges_not_by_their_names(ranges, kinds):
    assert screens.kinds_of(ranges) == kinds


@pytest.mark.parametrize("text, kinds, parts", [
    ("2027-01-02", US, [1, 2, 2027]),
    ("2027-01-02", ["day", "month", "year"], [2, 1, 2027]),
    ("01/02/2027", US, [1, 2, 2027]),                        # not ISO: in the order that the field itself has
    ("2.1.2027", ["day", "month", "year"], [2, 1, 2027]),
    ("2027-01-02T21:30", US_WHEN, [1, 2, 2027, 9, 30, 2]),
    ("2027-01-02 00:05", US_WHEN, [1, 2, 2027, 12, 5, 1]),
    ("2027-01-02 12:00", US_WHEN, [1, 2, 2027, 12, 0, 2]),
    ("01/02/2027 9:30 pm", US_WHEN, [1, 2, 2027, 9, 30, 2]),
    ("2027-01-02 9:30 PM", GERMAN_WHEN, [2, 1, 2027, 21, 30]),
    ("09:30", ["hour", "minute", "second"], [9, 30, 0]),
    ("12:15 am", ["hour", "minute"], [0, 15]),
    ("2027-W05", ["week", "year"], [5, 2027]),
    ("2027-02", ["month", "year"], [2, 2027]),
    *[(bad, US, None) for bad in ("tomorrow", "2027-13-02", "2027-02-30", "13/02/2027", "01/02/27", "2027-01-02T09:30", "", "1 2")],
    ("2027-01-02", US_WHEN, None), ("25:00", ["hour", "minute"], None), ("13:00 pm", ["hour", "minute"], None), ("2027-W54", ["week", "year"], None),
])
def test_what_is_typed_is_put_into_the_parts(text, kinds, parts):
    assert screens.parts_of(text, kinds) == parts


# --------------------------------------------------------------- what the field shows ---

def test_an_app_that_writes_it_its_own_way_is_no_fault(app):  # noqa: F811
    item = app.item("Note")
    for typed, shown in [("2", "02"), ("2.50", "2.5"), ("FOOD", "food"), ("12345678", "1234 5678")]:
        app.text = shown
        assert app._arrived(item, "", typed, True) == "", typed
    for typed, shown in [("1.5", "15"), ("-5", "5"), ("2027-01-02", "70102-02-02"), ("Rana", "Ran"), ("1e5", "15"), ("01234", "1234"), ("+49", "49")]:
        app.text = shown
        assert app._arrived(item, "", typed, True) == screens.OTHER, typed


def test_a_number_field_gets_a_new_number_not_more_digits(app, monkeypatch):  # noqa: F811
    spinner = app.item("Note")
    spinner.role, app.text, app.sets = "spinner", "2450", "done"
    monkeypatch.setattr(app, "_checked", lambda item, acts=False: spinner)
    app.type(spinner, "8900", False, False, False)
    assert app.text == "8900"


# --------------------------------------------------------------- a real form in Edge ---

EDGE = Path(os.environ.get("ProgramFiles(x86)", "C:/")) / "Microsoft/Edge/Application/msedge.exe"


@pytest.fixture(scope="module")
def edge(tmp_path_factory):
    if sys.platform != "win32" or not EDGE.is_file():
        pytest.skip("needs Edge on Windows")
    from ctypes import wintypes as W

    from test_computer_dialogs import _Made, _Start

    from swarm.tools import windows_ui

    class Hidden(windows_ui._Work):
        """Real keys go only to the desktop that the user sees. Here they are put into the window's own queue."""

        def _post_key(self, window, code):
            for what, how in ((0x100, 1), (0x101, 0xC0000001)):
                windows_ui._user.PostMessageW(window.handle, what, code, how)
            time.sleep(0.03)

        def _set_focus(self, item):
            windows_ui._user.SendMessageTimeoutW(item.window.handle, 6, 1, 0, 2, 1000, None)
            windows_ui._user.SendMessageTimeoutW(item.window.handle, 7, 0, 0, 2, 1000, None)
            self._pattern(item, "LegacyIAccessible").Select(1)          # SetFocus waits 2 s here for a window that is never in front
            self.at = item

        def _has_focus(self, item, seconds):
            time.sleep(0.15)
            return True

        def _keys(self, window, mods, key):
            if mods and key == "a":
                self._pattern(self.at, "Text").DocumentRange.Select()
            elif not mods:
                self._post_key(window, windows_ui.VK[key])

        def _letter(self, letter):
            windows_ui._user.PostMessageW(self.at.window.handle, 0x102, ord(letter), 1)

        def _front(self, window): ...
        def _in_front(self, window): return True
        def _held(self): return False
        def _recent(self): return False
        def _pressed(self): return False
        def _focused(self, window): return None

    user, kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user.CreateDesktopW.restype = ctypes.c_void_p
    name = f"swax-form-{os.getpid()}"
    if not user.CreateDesktopW(name, None, None, 0, 0x10000000, None):
        pytest.skip("this PC gives no second desktop")
    page, profile = Path(__file__).with_name("computer_form.html"), tmp_path_factory.mktemp("edge")
    start, made = _Start(desktop=name), _Made()
    start.size = ctypes.sizeof(start)
    line = subprocess.list2cmdline([str(EDGE), f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", "--disable-sync", "--lang=en-US", f"--app={page.as_uri()}"])
    assert kernel.CreateProcessW(None, ctypes.create_unicode_buffer(line), None, None, False, 0, None, None, ctypes.byref(start), ctypes.byref(made))
    it = screens.Screen(lambda stop: Hidden(name, stop), computer._stop)
    try:
        until = time.monotonic() + 30
        while not (window := next((w for w in it.do("windows") if "Swax form" in w.title), None)):
            if time.monotonic() > until:
                pytest.skip("Edge did not start here")
            time.sleep(0.2)
        yield it, window
    finally:
        kernel.TerminateProcess(W.HANDLE(made.process), 0)


@pytest.fixture
def form(edge, tmp_path, monkeypatch):
    monkeypatch.setattr(computer, "_screen", edge[0])
    monkeypatch.setattr(computer, "desk", computer.Desk())
    computer.configure(True)
    chat = Chat(tmp_path, "yolo")
    chat.edge = edge
    chat.look = chat.use("look", window="Swax form")
    yield chat
    computer.configure(False)


def value(chat, id):
    shown = next(i.name for i in chat.edge[0].do("read", chat.edge[1]) if i.name.startswith("Now ; "))
    return dict(p.split("=", 1) for p in shown.split(" ; ")[1:])[id]


def fill(chat, *fields):
    return chat.use("do", window="Swax form", steps=[{"do": "type", "target": t, "text": x, **more} for t, x, more in fields])


def test_dates_and_times_are_filled_in(form):
    said = fill(form, ("Day", "2027-01-02", {"replace": True}), ("When", "2027-03-04T21:05", {}), ("Clock", "09:30", {}), ("Period", "2027-02", {}), ("Week", "2027-W05", {}))
    assert "5 of 5 steps done" in said, said
    assert [value(form, i) for i in ("day", "when", "clock", "period", "week")] == ["2027-01-02", "2027-03-04T21:05", "09:30", "2027-02", "2027-W05"]
    assert "1 of 1" in fill(form, ("Day", "2026-12-31", {})) and value(form, "day") == "2026-12-31"        # over the old one
    assert "1 of 1" in fill(form, ("Clock", "00:15", {})) and value(form, "clock") == "00:15"


def test_what_is_no_date_is_refused_before_a_key_is_pressed(form):
    was = value(form, "day")
    said = fill(form, ("Day", "tomorrow", {}), ("Note", "x", {}))
    assert "0 of 2" in said and "2027-01-31" in said and value(form, "day") == was, said


def test_a_number_and_a_text_field(form):
    said = fill(form, ("Amount", "8900", {}), ("Note", "new", {"replace": True}), ("Note", "er", {}))
    assert "3 of 3" in said and value(form, "amount") == "8900" and value(form, "note") == "newer", said


def test_the_field_is_meant_and_not_the_button_with_the_same_name(form):
    assert "1 of 1" in fill(form, ("Cc", "rana@example.com", {})) and value(form, "cc") == "rana@example.com"
    assert "1 of 1" in fill(form, ("To", "omar@example.com", {})) and value(form, "to") == "omar@example.com"
    assert "Address book" not in form.use("look") and 'edit "Cc"' in form.look


def test_a_button_is_nothing_to_type_into(form):
    said = form.use("type", target=form.ref("Cc", "button"), text="x")
    assert "not a field" in said and "Done" not in said


def test_a_list_takes_the_choice(form):
    assert "1 of 1" in fill(form, ("Category", "travel", {})) and value(form, "category") == "travel"


def test_a_row_ends_where_a_field_shows_something_else(form, monkeypatch):
    monkeypatch.setattr(computer, "_act", lambda what, w, item, args: screens.OTHER)
    said = fill(form, ("Note", "a", {}), ("Amount", "1", {}))
    assert "1 of 2" in said and "shows something else" in said and "was not done" in said, said


def test_a_date_that_did_not_arrive_is_no_success(app, monkeypatch):  # noqa: F811
    parts = [(app.item("Note"), 1, 12), (app.item("Note"), 1, 31), (app.item("Note"), 1, 9999)]
    monkeypatch.setattr(app, "_parts", lambda item: parts)
    monkeypatch.setattr(app, "_part_value", lambda item: 7)
    with pytest.raises(ComputerError, match="doesn't show the date"):
        write(app, "2027-01-02")
