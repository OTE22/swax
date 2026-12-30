"""A click that opens a dialog the program waits for ("Are you sure?"): swax sees the dialog and can answer it.

The program is compiled here with the C# compiler that is part of Windows, and runs on a desktop that nobody sees."""

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes as W
from pathlib import Path

import pytest

from swarm.tools import computer

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
COMPILER = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"


class _Start(ctypes.Structure):
    _fields_ = [("size", W.DWORD), ("a", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR), ("numbers", W.DWORD * 8), ("show", W.WORD), ("b", W.WORD),
                ("c", ctypes.c_void_p), ("handles", W.HANDLE * 3)]


class _Made(ctypes.Structure):
    _fields_ = [("process", W.HANDLE), ("thread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD)]


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    if not COMPILER.is_file():
        pytest.skip("this Windows has no C# compiler")
    exe = tmp_path_factory.mktemp("forms") / "SwaxForms.exe"
    subprocess.run([str(COMPILER), "-nologo", "-target:winexe", f"-out:{exe}", str(Path(__file__).with_name("computer_window_forms.cs"))], check=True, capture_output=True)
    return exe


class Forms:
    def __init__(self, screen):
        self.screen = screen

    def titles(self):
        return [w.title for w in self.screen.do("windows")]

    def read(self, title="Swax forms"):
        window = next(w for w in self.screen.do("windows") if title in w.title)
        return self.screen.do("read", window)

    def item(self, name, title="Swax forms", role=""):
        return next(i for i in self.read(title) if i.name == name and (not role or i.role == role))

    def click(self, name, title="Swax forms", role=""):
        self.screen.do("click", self.item(name, title, role), "left", False)

    def until(self, true, seconds=6.0):
        end = time.monotonic() + seconds
        while not true():
            assert time.monotonic() < end, self.titles()
            time.sleep(0.1)


@pytest.fixture
def forms(program, monkeypatch):
    from swarm.tools import windows_ui
    monkeypatch.setattr(windows_ui._Work, "_send", lambda self, inputs: pytest.fail("used the mouse or the keyboard"))
    user, kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    user.CreateDesktopW.restype = ctypes.c_void_p
    name = f"swax-forms-{os.getpid()}"
    if not user.CreateDesktopW(name, None, None, 0, 0x10000000, None):
        pytest.skip("this PC gives no second desktop")
    start, made = _Start(desktop=name), _Made()
    start.size = ctypes.sizeof(start)
    assert kernel.CreateProcessW(str(program), None, None, None, False, 0, None, None, ctypes.byref(start), ctypes.byref(made))
    it = Forms(windows_ui.Screen(name, computer._stop))
    try:
        it.until(lambda: any("Swax forms" in t for t in it.titles()), 20)
        yield it
    finally:
        kernel.TerminateProcess(W.HANDLE(made.process), 0)


def test_a_button_that_asks_are_you_sure(forms):
    began = time.monotonic()
    forms.click("Store")
    forms.until(lambda: "Please confirm" in forms.titles())
    assert any(i.name == "Store?" for i in forms.read("Please confirm"))
    forms.click("OK", "Please confirm")
    forms.until(lambda: any(i.name == "Store done" for i in forms.read()))
    assert time.monotonic() - began < 8                     # it waited 10 s for the click, and could read nothing afterwards


def test_a_menu_entry_that_asks_are_you_sure(forms):
    forms.click("Tools", role="menu item")
    forms.until(lambda: any(i.name == "Export" for i in forms.read()))
    forms.click("Export", role="menu item")
    forms.until(lambda: "Please confirm" in forms.titles())
    forms.click("OK", "Please confirm")
    forms.until(lambda: any(i.name == "Export done" for i in forms.read()))


def test_a_list_to_choose_from_takes_a_choice_and_nothing_added_to_it(forms):
    forms.screen.do("type", forms.item("Color", role="combo box"), "Blue", False, False, False)         # False: add it to "Red"
    assert forms.item("Color", role="combo box").value == "Blue"
    forms.click("Color", role="combo box")
    forms.until(lambda: any(i.name == "Green" for i in forms.read()))
    forms.click("Green")
    forms.until(lambda: forms.item("Color", role="combo box").value == "Green")


def test_a_check_box_is_switched_once(forms):
    forms.click("Reminder")
    forms.until(lambda: "not checked" not in forms.item("Reminder").state)
