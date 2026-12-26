"""The Linux part of the Computer button: against a scripted AT-SPI on every system, and against a real GTK window on Linux."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from swarm.tools import computer, computer_apps, linux_ui, screens
from swarm.tools.computer import ComputerError
from swarm.tools.linux_ui import (
    ACTIVE,
    CHECKABLE,
    CHECKED,
    EDITABLE,
    ENABLED,
    FOCUSABLE,
    FOCUSED,
    MULTI_LINE,
    PASSWORD,
    SELECTABLE,
    SHOWING,
    VISIBLE,
)

SEEN = {ENABLED, SHOWING, VISIBLE}
WINDOW, BUTTON, TEXT, LABEL, CHECK, LIST, LIST_ITEM, BAR, PAGE, PARAGRAPH, COMBO = 23, 43, 61, 29, 7, 31, 32, 48, 95, 73, 11


class Script:
    """AT-SPI with two programs. An object is what it has: role, name, states, children, and one entry for each interface."""

    def __init__(self):
        self.calls, self.stuck = [], set()
        self.objects = {
            (linux_ui.REGISTRY[0], linux_ui.REGISTRY[1]): {"children": [(":1.5", "/root"), (":1.9", "/root")]},
            (":1.9", "/root"): {"children": [(":1.9", "/term")], "name": "Terminal"},
            (":1.9", "/term"): {"role": WINDOW, "name": "bash"},
            (":1.9", "/button"): {"role": BUTTON, "name": "Of another program"}}
        app = {"/root": {"children": ["/hidden", "/win"], "name": "gedit"}, "/hidden": {"role": WINDOW, "name": "Not shown", "states": {VISIBLE}},
               "/win": {"role": WINDOW, "name": "Letter", "states": SEEN | {ACTIVE}, "rect": (100, 50, 600, 400),
                        "children": ["/lab", "/name", "/pass", "/send", "/bold", "/remember", "/list", "/notes", "/shy", "/foreign", "/page"]},
               "/lab": {"role": LABEL, "name": "Your name:"},
               "/name": {"role": TEXT, "states": SEEN | {EDITABLE, FOCUSABLE}, "text": "Rana", "writes": True, "label": "/lab", "rect": (110, 60, 200, 20)},
               "/pass": {"role": PASSWORD, "name": "Password", "states": SEEN | {EDITABLE, FOCUSABLE}, "text": "hunter2", "writes": True, "rect": (110, 90, 200, 20)},
               "/send": {"role": BUTTON, "name": "Senden", "actions": ["click"], "rect": (110, 120, 80, 20)},
               "/bold": {"role": BUTTON, "name": "Bold", "rect": (200, 120, 80, 20)},
               "/remember": {"role": CHECK, "name": "Remember me", "states": SEEN | {CHECKABLE, CHECKED}, "actions": ["toggle"]},
               "/list": {"role": LIST, "children": ["/row1", "/row2", "/side", "/bar"], "rect": (110, 150, 200, 100)},
               "/row1": {"role": LIST_ITEM, "name": "Row 1", "states": SEEN | {SELECTABLE, FOCUSABLE}, "actions": []},
               "/row2": {"role": LIST_ITEM, "name": "Row 2", "states": {ENABLED, VISIBLE, SELECTABLE, FOCUSABLE}},
               "/side": {"role": BAR, "value": 0.0, "most": 0.0, "rect": (0, 0, 0, 0), "states": {ENABLED}},      # sideways, hidden: nothing to scroll there
               "/bar": {"role": BAR, "value": 0.0, "most": 150.0, "rect": (300, 150, 10, 100)},
               "/notes": {"role": TEXT, "name": "Notes", "states": SEEN | {EDITABLE, MULTI_LINE, FOCUSABLE}, "text": "one\ntwo", "rect": (110, 260, 200, 50)},
               "/shy": {"role": BUTTON, "name": "Hidden button", "states": {VISIBLE, ENABLED}},
               "/foreign": {"role": 39, "children": [(":1.9", "/button")]},
               "/page": {"role": PAGE, "name": "Bird club", "children": ["/p1", "/p2"], "rect": (100, 320, 600, 130)},
               "/p1": {"role": PARAGRAPH, "text": "Owls \ufffc fly", "rect": (100, 330, 600, 20)}, "/p2": {"role": PARAGRAPH, "text": "Rooks", "rect": (100, 400, 600, 20)}}
        for path, o in app.items():
            o["children"] = [c if isinstance(c, tuple) else (":1.5", c) for c in o.get("children", [])]
            self.objects[(":1.5", path)] = o

    def __getitem__(self, path):
        return self.objects[(":1.5", path)]

    def one(self, ref, interface, method, signature="", *arguments, timeout=5.0):
        return self.many([(ref, interface, method, signature, *arguments)], timeout)[0]

    def many(self, calls, timeout=5.0):
        if any(c[0][0] in self.stuck for c in calls):
            raise ComputerError("The app doesn't answer. It is busy or stuck")
        self.calls += calls
        return [self.answer(*c) for c in calls]

    def answer(self, ref, interface, method, signature, *a):
        interface = interface.removeprefix("org.a11y.atspi.")
        if method == "GetConnectionUnixProcessID":
            return {":1.5": 5, ":1.9": 9}[a[0]]
        o = self.objects.get(ref)
        if o is None:
            return None
        if method == "Get":
            of, name = a[0].removeprefix("org.a11y.atspi."), a[1]
            if of == "Value":
                return ("d", {"CurrentValue": o["value"], "MinimumValue": 0.0, "MaximumValue": o["most"]}[name]) if "value" in o else None
            parent = next((r for r, x in self.objects.items() if ref in x.get("children", [])), None)
            return {"Name": ("s", o.get("name", "")), "Description": ("s", ""), "ChildCount": ("i", len(o.get("children", []))),
                    "Parent": ("(so)", parent), "NActions": ("i", len(o.get("actions", [])))}[name]
        if method == "Set":
            o["value"] = a[2][1]
        elif method == "GetRole":
            return o.get("role", 75)
        elif method == "GetState":
            states = o.get("states", SEEN)
            return [sum(1 << b for b in states if b < 32), sum(1 << b - 32 for b in states if b >= 32)]
        elif method == "GetInterfaces":
            return ["org.a11y.atspi." + i for i, has in (("Accessible", True), ("Component", "rect" in o), ("Action", "actions" in o), ("Text", "text" in o),
                                                         ("EditableText", o.get("writes")), ("Value", "value" in o)) if has]
        elif method == "GetChildren":
            return o.get("children", [])
        elif method == "GetAttributes":
            return o.get("attributes", {})
        elif method == "GetExtents":
            return o.get("rect")
        elif method == "GetRelationSet":
            return [(2, [(":1.5", o["label"])])] if "label" in o else []
        elif method == "GetText":
            return o.get("text")
        elif method == "SetTextContents":
            if o.get("writes"):
                o["text"] = a[0]
            return bool(o.get("writes"))
        elif method == "GetIndexInParent":
            return 0
        elif method == "SelectChild":
            o.setdefault("selected", []).append(a[0])
            return True
        elif method == "GetName":
            return o["actions"][a[0]]
        elif method == "DoAction":
            o.setdefault("done", []).append(o["actions"][a[0]])
            return True
        elif method == "ScrollTo":
            o.setdefault("scrolled", []).append(a[0])
            o["rect"] = (o["rect"][0], o["rect"][1] - 60, *o["rect"][2:])
        elif method == "GrabFocus":
            for x in self.objects.values():
                x["states"] = set(x.get("states", SEEN)) - {FOCUSED}
            o["states"] = set(o["states"]) | {FOCUSED}
        return None


class Keys:
    """The keyboard and the mouse, as X11 and the portal give them."""

    def __init__(self, script):
        self.script, self.did, self.at = script, [], (100, 50)

    def held(self): return False
    recent = pressed = held
    def activate(self, pid, title): self.did.append(("front", pid))
    def corner(self, pid, title): return self.at
    def program_at(self, x, y): return 5
    def click(self, *a): self.did.append(("click", *a))
    def done(self): self.did.append("done")

    def keys(self, mods, key):
        self.did.append("+".join([*mods, key]))

    def letter(self, letter):
        o = next((x for x in self.script.objects.values() if FOCUSED in x.get("states", ())), None)
        if o:
            o["text"] = o.get("text", "") + letter


@pytest.fixture
def script(monkeypatch):
    s = Script()
    monkeypatch.setattr(linux_ui, "open_buses", lambda: (s, s))
    monkeypatch.setattr(linux_ui, "program", {5: "gedit", 9: "xterm"}.get)
    monkeypatch.setattr(linux_ui, "installed", lambda: [])
    monkeypatch.setattr(screens, "KEY_PAUSE", 0)
    return s


@pytest.fixture
def work(script):
    w = linux_ui._Work(threading.Event())
    w._real = script.keys = Keys(script)
    w.items = lambda name, everything=False: next(i for i in w.read(w.windows()[0], everything) if i.name == name)
    return w


def test_the_windows_of_linux(work, script):
    assert [(w.title, w.exe, w.app, w.pid) for w in work.windows()] == [("Letter", "gedit", "gedit", 5), ("bash", "xterm", "Terminal", 9)]
    again = work.windows()[0].handle
    script.stuck = {":1.9"}
    with pytest.raises(ComputerError):
        work.bus.one((":1.9", "/root"), "x", "y")
    assert [w.handle for w in work.windows() if w.exe == "gedit"] == [again]        # one stuck program hides only itself
    script.objects.pop((":1.5", "/win"))
    script.stuck = set()
    with pytest.raises(ComputerError, match="is closed"):
        work.read(computer.Window(again, 5, "gedit", "gedit", "Letter"))


def test_a_window_of_linux_is_read(work, script):
    items = {i.name: i for i in work.read(work.windows()[0])}
    assert items["Your name"].role == "edit" and items["Your name"].value == "Rana" and "value" in items["Your name"].can     # named by its label
    assert items["Password"].password and not items["Password"].value
    assert not [c for c in script.calls if c[0] == (":1.5", "/pass") and c[2] == "GetText"]                                  # never even asked for
    assert items["Remember me"].state == "checked" and items["Senden"].can == {"invoke"} and items["Notes"].role == "document" and items["Notes"].value == "one\ntwo"
    assert items["Bird club"].role == "document" and "Owls fly" in items and "Rooks" in items
    assert "Hidden button" not in items and "Row 2" not in items and "Of another program" not in items
    assert next(i for i in work.read(work.windows()[0]) if i.role == "list").can == {"scroll"}
    found = {i.name: i for i in work.read(work.windows()[0], True)}
    assert found["Row 2"].offscreen and "Of another program" not in found


def test_controls_of_linux_are_used_through_their_own_functions(work, script):
    work.click(work.items("Senden"), "left", False)
    work.click(work.items("Remember me"), "left", False)
    work.click(work.items("Row 1"), "left", False)
    assert script["/send"]["done"] == ["click"] and script["/remember"]["done"] == ["toggle"] and script["/list"]["selected"] == [0]
    assert work.type(work.items("Your name"), " Aziz", False, False, False) == "" and script["/name"]["text"] == "Rana Aziz"
    assert not script.keys.did
    script["/send"]["name"] = "Löschen"
    old = work._item = work.items("Löschen")
    script["/send"]["name"] = "Senden"
    with pytest.raises(ComputerError, match="has changed"):
        work.click(old, "left", False)
    with pytest.raises(ComputerError, match="password"):
        work.type(work.items("Password"), "x", True, False, False)


def test_the_mouse_and_the_keyboard_of_linux(work, script):
    work.click(work.items("Bold"), "left", False)                               # it has no action
    assert script.keys.did == [("click", 240, 130, 1, 1)]
    script["/win"]["rect"] = (0, 0, 600, 400)                                   # GTK 4: counted from the window's corner
    script["/bold"]["rect"] = (100, 70, 80, 20)
    script.keys.did.clear()
    work.click(work.items("Bold"), "right", False)
    assert script.keys.did == [("click", 240, 130, 3, 1)]
    script.keys.program_at = lambda x, y: 9
    with pytest.raises(ComputerError, match="covers it"):
        work.click(work.items("Bold"), "left", False)

    script.keys.did.clear()
    assert work.type(work.items("Notes"), "\nثلاثة", False, True, True) == ""
    assert script["/notes"]["text"].startswith("one\ntwo") and script["/notes"]["text"].endswith("ثلاثة")
    assert script.keys.did == ["ctrl+end", "enter", "done", "enter"]
    script["/win"]["states"] = SEEN
    with pytest.raises(ComputerError, match="Linux did not let gedit come to the front"):
        work.press(work.windows()[0], None, None, frozenset(), "enter", 1)


def test_scrolling_on_linux(work, script):
    window = work.windows()[0]
    items = work.read(window)
    rows, page = next(i for i in items if i.role == "list"), next(i for i in items if i.name == "Bird club")
    work.scroll(window, rows, [rows, page], "down", 1)
    assert script["/bar"]["value"] == 90
    work.scroll(window, rows, [rows, page], "down", 5)
    assert script["/bar"]["value"] == 150 and not script.keys.did
    work.scroll(window, page, [rows, page], "down", 1)
    assert script["/p2"]["scrolled"] == [2] and not script.keys.did             # the last line that was seen is now the first
    work.scroll(window, None, [], "up", 1)
    assert script.keys.did[-1][3:] == (4, 5)


def test_the_programs_of_linux(tmp_path, monkeypatch):
    menu = tmp_path / "applications"
    (menu / "kde").mkdir(parents=True)
    entry = "[Desktop Entry]\nType=Application\nName={}\nExec={}\n{}"
    for file, *what in (("gedit.desktop", "Text Editor", "/opt/gedit/gedit %U", ""), ("kde/htop.desktop", "Htop", "htop", "Terminal=true\n"),
                        ("fox.desktop", "Firefox", "/usr/bin/flatpak run --branch=stable --command=firefox org.mozilla.Firefox @@u %u @@", ""),
                        ("code.desktop", "Editor", 'env GDK=x "/opt/code/code" --new %F', ""), ("not.desktop", "Not", "x", "NoDisplay=true\n")):
        (menu / file).write_text(entry.format(*what), encoding="utf-8")
    (menu / "broken.desktop").write_text("no section", encoding="utf-8")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "none"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    found = {e.name: e for e in linux_ui.installed() if e.id in ("gedit.desktop", "kde-htop.desktop", "fox.desktop", "code.desktop", "not.desktop", "broken.desktop")}
    assert {n: e.program for n, e in found.items()} == {"Text Editor": "gedit", "Htop": "xterm", "Firefox": "org.mozilla.firefox", "Editor": "code"}
    assert found["Text Editor"].command == ["/opt/gedit/gedit"] and found["Firefox"].command[-1] == "org.mozilla.Firefox"
    assert found["Htop"].program in computer_apps.TERMINALS and found["Editor"].program in computer_apps.CODE_EDITORS


def test_letters_as_key_symbols():
    assert [linux_ui.keysym(k) for k in ("a", "é", "م", "enter", "f5")] == [0x61, 0xE9, 0x1000645, 0xFF0D, 0xFFC2]


# ------------------------------------------------------- the real thing, on Linux ---

NEEDS = ("Xvfb", "openbox", "dbus-daemon", "/usr/bin/python3")


@pytest.fixture(scope="module")
def desktop():
    """A screen of our own that nobody sees, with a bus of its own and a GTK window."""
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux only")
    if missing := [n for n in NEEDS if not shutil.which(n)]:
        pytest.skip(f"not installed: {', '.join(missing)}")
    if subprocess.run(["/usr/bin/python3", "-c", "import gi; gi.require_version('Gtk', '3.0')"], capture_output=True).returncode:
        pytest.skip("not installed: python3-gi and GTK 3")
    before, running = dict(os.environ), []

    def start(*command, **more):
        running.append(subprocess.Popen(command, stderr=subprocess.DEVNULL, text=True, **more))
        return running[-1]
    try:
        for name in ("WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "AT_SPI_BUS_ADDRESS"):
            os.environ.pop(name, None)
        screen = start("Xvfb", "-displayfd", "1", "-screen", "0", "1000x800x24", "-nolisten", "tcp", stdout=subprocess.PIPE)
        os.environ["DISPLAY"] = f":{screen.stdout.readline().strip()}"
        bus = start("dbus-daemon", "--session", "--nofork", "--print-address=1", stdout=subprocess.PIPE)
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = bus.stdout.readline().strip()
        os.environ["GTK_MODULES"] = "gail:atk-bridge"
        os.environ["GDK_BACKEND"] = "x11"                       # or it opens on a Wayland screen that is there too, as in WSL
        start("openbox", stdout=subprocess.DEVNULL)
        linux_ui.open_buses()                                   # accessibility is on before the window opens
        window = start("/usr/bin/python3", str(Path(__file__).with_name("computer_window_gtk.py")), stdout=subprocess.PIPE)
        assert window.stdout.readline().strip() == "ready"
        time.sleep(1)
        yield linux_ui.Screen(computer._stop)
    finally:
        for p in reversed(running):
            p.kill()
            p.wait()
        os.environ.clear()
        os.environ.update(before)


@pytest.fixture
def real(desktop, tmp_path, monkeypatch):
    from test_computer import Chat
    monkeypatch.setattr(computer, "supported", lambda: True)
    monkeypatch.setattr(computer, "_screen", desktop)
    monkeypatch.setattr(computer, "desk", computer.Desk())
    monkeypatch.setattr(computer, "OFF_LIMITS", [x for x in computer.OFF_LIMITS if x[0] is not computer_apps.OURS])       # the test window is Python
    monkeypatch.setattr(computer, "WRITING_APPS", {"python"})
    computer.configure(True)
    chat = Chat(tmp_path)
    chat.look = chat.use("look", window="Swax test")
    yield chat
    computer.configure(False)


def test_a_real_linux_window_is_read(real):
    for line in ('edit "Your name"', 'check box "Remember me" (not checked)', 'button "Delete"', "Row 1", '= "line one line two"'):
        assert line in real.look, real.look
    assert "hunter2" not in real.look and "password, only the user may fill it in" in real.look


def test_a_real_linux_window_is_used_without_mouse_and_keyboard(real, desktop, monkeypatch):
    monkeypatch.setattr(linux_ui.X11, "_key", lambda *a: pytest.fail("used the keyboard"))
    monkeypatch.setattr(linux_ui.X11, "click", lambda *a: pytest.fail("used the mouse"))
    assert '= "Rana Aziz"' in real.use("type", target=real.ref("Your name"), text="Rana Aziz", replace=True)
    assert "(checked)" in real.use("click", target=real.ref("Remember me"))
    assert "Sent 1" in real.use("click", target=real.ref("Send"))
    said = real.use("scroll", target=next(i.ref for i in computer.desk.items.values() if "scroll" in i.can))
    assert "Nothing on the screen has changed" not in said and "Row 7" in said, said


def test_real_keys_on_linux(real, desktop, monkeypatch):
    """The window takes no text through its own functions here, as many programs do. The screen is our own, so the keys land nowhere else."""
    monkeypatch.setattr(linux_ui._Work, "_set", lambda *a: "no")
    name = real.ref("Your name")
    said = real.use("type", target=name, text="Hello, مرحبا (é) 42", replace=True)
    assert '= "Hello, مرحبا (é) 42"' in said, said
    assert "Done" in real.use("press", target=name, keys="ctrl+a")
    assert '= "x"' in real.use("press", target=name, keys="x")
    notes = next(i.ref for i in computer.desk.items.values() if "line one" in i.value)
    real.use("type", target=notes, text="\nline three")
    assert "line one\nline two\nline three" in real.use("look", window="Swax test", find=next(i.ref for i in computer.desk.items.values() if "line one" in i.value))
    real.use("press", target="Swax test", keys="ctrl+end")
    password = next(i for i in computer.desk.items.values() if i.password)
    desktop.do("_set_focus", password)
    time.sleep(0.2)
    with pytest.raises(ComputerError, match="password"):
        desktop.do("press", password.window, None, None, frozenset(), "x", 1)


def test_a_real_click_on_linux(real, monkeypatch):
    monkeypatch.setattr(linux_ui._Work, "_do", lambda *a: False)                # as if the button had no action
    count = lambda text: int((re.search(r"Sent (\d+)", text) or [0, 0])[1])      # the window is shared with the tests before
    before = count(real.look)
    assert count(real.use("click", target=real.ref("Send"))) == before + 1
    assert "context menu" in real.use("click", target=real.ref("Delete"), button="right").lower()
