"""The Mac part of the Computer button: against a scripted accessibility system everywhere, and against a real window on a Mac.

The real one opens a window on the desktop and types into it, so it runs only in CI or with SWAX_TEST_SCREEN=1."""

from __future__ import annotations

import contextlib
import os
import plistlib
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm.tools import computer, computer_apps, mac_ui, screens
from swarm.tools.computer import ComputerError


class Value:
    """An AXValue: a point, a size, a range or an error."""

    def __init__(self, kind, value):
        self.kind, self.value = kind, value


class Element:
    def __init__(self, role, title="", children=(), actions=(), **more):
        self.a = {"AXRole": role, "AXTitle": title, "AXChildren": list(children), **more}
        self.actions, self.done, self.gone, self.pid, self.writes = actions, [], False, 5, role in ("AXTextField", "AXTextArea")
        self.asked = []
        for c in children:
            c.a["AXParent"] = self

    def at(self, x, y, w, h):
        self.a |= {"AXPosition": Value(1, (x, y)), "AXSize": Value(2, (w, h))}
        return self


class Mac:
    kAXTrustedCheckOptionPrompt, kAXValueCGPointType, kAXValueCGSizeType, kAXValueCFRangeType, kAXValueAXErrorType = "prompt", 1, 2, 4, 5
    AXValueRef = Value

    def __init__(self):
        self.trusted, self.under = True, 5
        self.name = Element("AXTextField", "", AXTitleUIElement=Element("AXStaticText", AXValue="Your name:"), AXValue="Rana", AXEnabled=True).at(110, 60, 200, 20)
        self.secret = Element("AXTextField", "Password", AXSubrole="AXSecureTextField", AXValue="hunter2").at(110, 90, 200, 20)
        self.send = Element("AXButton", "Send", actions=("AXPress",)).at(110, 120, 80, 20)
        self.bare = Element("AXButton", "Bare").at(200, 120, 80, 20)
        self.check = Element("AXCheckBox", "Remember me", actions=("AXPress",), AXValue=1).at(110, 150, 80, 20)
        self.rows = [Element("AXRow", "", [Element("AXCell", "", [Element("AXStaticText", AXValue=f"Row {n}").at(110, 180 + n * 20, 90, 20)])], AXSelected=False)
                     .at(110, 180 + n * 20, 200, 20) for n in range(9)]
        self.table = Element("AXTable", "", self.rows, AXVisibleRows=self.rows[:3]).at(110, 180, 200, 180)
        self.area = Element("AXScrollArea", "", [self.table, Element("AXScrollBar")], actions=("AXScrollDownByPage",)).at(110, 180, 200, 60)
        self.notes = Element("AXTextArea", "Notes", AXValue="one").at(110, 260, 200, 50)
        self.window = Element("AXWindow", "Letter", [self.name, self.secret, self.send, self.bare, self.check, self.area, self.notes]).at(100, 50, 600, 400)
        export = Element("AXMenuItem", "Export…", actions=("AXPress",))
        self.bar = Element("AXMenuBar", "", [Element("AXMenuBarItem", "Apple", [Element("AXMenu", "", [Element("AXMenuItem", "Shut Down…")])]),
                                             Element("AXMenuBarItem", "File", [Element("AXMenu", "", [export])], actions=("AXPress",))])
        self.app = Element("AXApplication", "Mail", [self.window, self.bar], AXWindows=[self.window], AXMenuBar=self.bar, AXFrontmost=False, AXFocusedWindow=self.window)
        self.all = Element("AXSystemWide")

    def AXIsProcessTrustedWithOptions(self, options): return self.trusted
    def AXUIElementCreateSystemWide(self): return self.all
    def AXUIElementCreateApplication(self, pid): return self.app
    def AXUIElementSetMessagingTimeout(self, e, seconds): return 0
    def AXUIElementGetPid(self, e, _): return 0, e.pid
    def AXUIElementCopyActionNames(self, e, _): return 0, e.actions
    def AXUIElementCopyElementAtPosition(self, e, x, y, _): return 0, SimpleNamespace(pid=self.under)
    def AXValueGetType(self, v): return v.kind
    def AXValueGetValue(self, v, kind, _): return (True, v.value) if v.kind == kind else (False, None)
    def AXValueCreate(self, kind, value): return Value(kind, value)

    def AXUIElementCopyAttributeValue(self, e, name, _):
        e.asked.append(name)
        return (-25202, None) if e.gone else (0, e.a[name]) if name in e.a else (-25212, None)

    def AXUIElementCopyMultipleAttributeValues(self, e, names, options, _):
        e.asked += names
        return (-25202, None) if e.gone else (0, [e.a.get(n, Value(5, -25212)) for n in names])

    def AXUIElementIsAttributeSettable(self, e, name, _): return 0, e.writes

    def AXUIElementSetAttributeValue(self, e, name, value):
        if name == "AXValue" and not e.writes:
            return -25205
        if name == "AXFocused":
            self.all.a["AXFocusedUIElement"] = e
        if name == "AXSelectedText":
            e.a["AXValue"] += value
        e.a[name] = value
        return 0

    def AXUIElementPerformAction(self, e, name):
        if name not in e.actions:
            return -25206
        e.done.append(name)
        return -25204 if e.a.get("slow") else 0


class Events:
    """Quartz: keys and clicks end up in `did`. The keyboard is a French one."""
    kCGWindowListOptionOnScreenOnly, kCGWindowListExcludeDesktopElements, kCGNullWindowID, kCGMouseEventClickState = 1, 16, 0, 1
    kCGEventMouseMoved, kCGMouseButtonLeft, kCGMouseButtonRight, kCGScrollEventUnitLine = 5, 0, 1, 1
    kCGEventLeftMouseDown, kCGEventLeftMouseUp, kCGEventRightMouseDown, kCGEventRightMouseUp = 1, 2, 3, 4

    def __init__(self, mac):
        self.mac, self.did, self.since = mac, [], 99.0

    def CGWindowListCopyWindowInfo(self, options, relative):
        return [{"kCGWindowOwnerPID": 77, "kCGWindowLayer": 25}, {"kCGWindowOwnerPID": 5, "kCGWindowLayer": 0}, {"kCGWindowOwnerPID": 5, "kCGWindowLayer": 0}]

    def CGEventSourceCreate(self, state): return state
    def CGEventSourceSecondsSinceLastEventType(self, state, kind): return self.since
    def CGEventSourceFlagsState(self, state): return 0
    def CGEventCreateKeyboardEvent(self, source, code, down): return {"key": code, "down": down, "flags": 0}
    def CGEventSetFlags(self, event, flags): event["flags"] = flags
    def CGEventKeyboardSetUnicodeString(self, event, size, text): event["text"] = text
    def CGEventKeyboardGetUnicodeString(self, event, size, a, b): return 1, {0: "q", 12: "a", 1: "s", 9: "v"}.get(event["key"], "")
    def CGEventCreate(self, source): return {}
    def CGEventGetLocation(self, event): return 7, 7
    def CGEventCreateMouseEvent(self, source, kind, at, button): return {"mouse": kind, "at": at}
    def CGEventSetIntegerValueField(self, event, field, value): ...
    def CGEventCreateScrollWheelEvent(self, source, unit, count, *lines): return {"wheel": lines}
    def CGWarpMouseCursorPosition(self, at): self.did.append(("back", at))

    def CGEventPost(self, tap, event):
        self.did.append(event)
        focus = self.mac.all.a.get("AXFocusedUIElement")
        if event.get("down") and "text" in event and focus is not None:
            focus.a["AXValue"] += event["text"]


@pytest.fixture
def mac(monkeypatch):
    m = Mac()
    m.events = Events(m)
    running = SimpleNamespace(executableURL=lambda: None, bundleIdentifier=lambda: "com.apple.Mail", localizedName=lambda: "Mail", activateWithOptions_=lambda o: None)
    kit = SimpleNamespace(NSRunningApplication=SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: running if pid == 5 else None))
    for name, module in (("ApplicationServices", m), ("Quartz", m.events), ("AppKit", kit), ("objc", SimpleNamespace(autorelease_pool=contextlib.nullcontext))):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(screens, "KEY_PAUSE", 0)
    return m


@pytest.fixture
def work(mac):
    w = mac_ui._Work(threading.Event())
    w.item = lambda name, everything=False: next(i for i in w.read(w.windows()[0], everything) if i.name == name)
    return w


def test_macos_must_allow_it(mac):
    mac.trusted, screen = False, mac_ui.Screen()
    with pytest.raises(ComputerError, match="Privacy & Security, Accessibility"):
        screen.do("windows")
    mac.trusted = True                                      # the user has turned it on: no restart of swax is needed
    assert [(w.title, w.exe, w.app) for w in screen.do("windows")] == [("Letter", "com.apple.mail", "Mail")]


def test_a_window_of_a_mac_is_read(work, mac):
    window = work.windows()[0]
    items = {i.name: i for i in work.read(window)}
    assert items["Your name"].value == "Rana" and "value" in items["Your name"].can and items["Remember me"].state == "checked"
    assert items["Password"].password and not items["Password"].value and "AXValue" not in mac.secret.asked      # never even asked for
    assert items["Row 0"].role in ("list item", "data item", "text") and "Row 5" not in items
    row = next(i for i in work.read(window) if i.role == "list item")
    assert row.name == "Row 0" and "select" in row.can
    assert "File" in items and "Export…" not in items and "Apple" not in items and "Shut Down…" not in items
    found = {i.name for i in work.read(window, True)}
    assert {"Export…", "Row 5"} <= found and "Shut Down…" not in found
    mac.window.gone = True
    with pytest.raises(ComputerError, match="is closed"):
        work.read(window)


def test_controls_of_a_mac_are_used_through_their_own_functions(work, mac):
    work.click(work.item("Send"), "left", False)
    mac.send.a["slow"] = True                               # a dialog that it opened waits for the user: it is not clicked twice
    work.click(work.item("Send"), "left", False)
    work.click(next(i for i in work.read(work.windows()[0]) if i.role == "list item"), "left", False)
    assert mac.send.done == ["AXPress"] * 2 and mac.rows[0].a["AXSelected"] is True
    assert work.type(work.item("Your name"), "Sam", True, False, False) == "" and mac.name.a["AXValue"] == "Sam"
    assert work.type(work.item("Notes"), " two", False, False, True) == "" and mac.notes.a["AXValue"] == "one two"
    window = work.windows()[0]
    area = next(i for i in work.read(window) if "scroll" in i.can)
    work.scroll(window, area, [area], "down", 2)
    assert mac.area.done == ["AXScrollDownByPage"] * 2 and not mac.events.did
    with pytest.raises(ComputerError, match="password"):
        work.type(work.item("Password"), "x", True, False, False)


def test_the_mouse_and_the_keyboard_of_a_mac(work, mac):
    work.click(work.item("Bare"), "left", True)
    assert [e.get("mouse") for e in mac.events.did[:-1]] == [5, 1, 2, 1, 2] and mac.events.did[1]["at"] == (240, 130) and mac.events.did[-1] == ("back", (7, 7))
    assert mac.app.a["AXFrontmost"] is True
    mac.under = 9
    with pytest.raises(ComputerError, match="covers it"):
        work.click(work.item("Bare"), "left", False)

    mac.events.did, mac.name.writes = [], True
    field = work.item("Your name")
    mac.AXUIElementSetAttributeValue = lambda e, name, value, was=mac.AXUIElementSetAttributeValue: -25205 if name == "AXValue" else was(e, name, value)
    assert work.type(field, "é👋", False, False, False) == "" and mac.name.a["AXValue"] == "Ranaé👋"
    assert mac.events.did[0] == {"key": 125, "down": True, "flags": 1 << 20}                    # cmd+down: to the end
    mac.events.did = []
    work.press(work.windows()[0], field, None, frozenset({"cmd"}), "a", 1)
    assert mac.events.did[0]["key"] == 12                   # where a French keyboard has its A. 0 would be Q, and cmd+Q ends the app


def test_the_user_goes_first_on_a_mac(work, mac):
    mac.events.since = 5.0
    assert not work._recent() and not work._pressed()
    mac.events.since = 0.001
    time.sleep(0.05)
    assert work._recent() and work._pressed()
    work._own = time.monotonic()                            # that was swax itself
    assert not work._pressed()


def test_the_apps_of_a_mac(work, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    info = tmp_path / "Applications" / "Tools" / "iTerm.app" / "Contents"
    info.mkdir(parents=True)
    (info / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.googlecode.iterm2"}))
    app = next(a for a in work.apps() if a.name == "iTerm")
    assert work.program_of(app) in computer_apps.TERMINALS and work.program_of(computer.App("x", str(tmp_path / "none"))) == ""


# ------------------------------------------------------------ the real thing, on a Mac ---

@pytest.fixture(scope="module")
def desktop():
    if sys.platform != "darwin":
        pytest.skip("Mac only")
    if not (os.environ.get("CI") or os.environ.get("SWAX_TEST_SCREEN")):
        pytest.skip("opens a window on your desktop: set SWAX_TEST_SCREEN=1")
    import ApplicationServices
    if not ApplicationServices.AXIsProcessTrusted():
        pytest.skip("macOS has not allowed this program to use the accessibility system")
    window = subprocess.Popen([sys.executable, str(Path(__file__).with_name("computer_window_mac.py"))], stdout=subprocess.PIPE, text=True)
    assert window.stdout.readline().strip() == "ready"
    time.sleep(1)
    yield mac_ui.Screen(computer._stop)
    window.kill()
    window.wait()


@pytest.fixture
def real(desktop, tmp_path, monkeypatch):
    from test_computer import Chat
    monkeypatch.setattr(computer, "_screen", desktop)
    monkeypatch.setattr(computer, "desk", computer.Desk())
    monkeypatch.setattr(computer, "OFF_LIMITS", [x for x in computer.OFF_LIMITS if x[0] is not computer_apps.OURS])       # the test window is Python
    computer.configure(True)
    chat = Chat(tmp_path)
    chat.look = chat.use("look", window="Swax test")
    yield chat
    computer.configure(False)


def test_a_real_mac_window_is_read(real):
    for line in ('check box "Remember me" (not checked)', 'button "Delete"', 'button "Send"', "line one"):
        assert line in real.look, real.look
    assert "hunter2" not in real.look and "password, only the user may fill it in" in real.look


def test_a_real_mac_window_is_used_without_mouse_and_keyboard(real, monkeypatch):
    monkeypatch.setattr(mac_ui._Work, "_post", lambda *a: pytest.fail("used the mouse or the keyboard"))
    assert '= "Rana Aziz"' in real.use("type", target=real.ref("Your name"), text="Rana Aziz", replace=True)
    assert "(checked)" in real.use("click", target=real.ref("Remember me"))
    assert "Sent 1" in real.use("click", target=real.ref("Send"))


def test_real_keys_on_a_mac(real, monkeypatch):
    monkeypatch.setattr(mac_ui._Work, "_set", lambda *a: "no")
    name = real.ref("Your name")
    said = real.use("type", target=name, text="Hello, مرحبا (é) 42", replace=True)
    assert '= "Hello, مرحبا (é) 42"' in said, said
    real.use("press", target=name, keys="cmd+a")
    assert '= "x"' in real.use("press", target=name, keys="x")
