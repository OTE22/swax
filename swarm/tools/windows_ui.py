"""Reads and uses the windows of other programs through Windows' accessibility system, UI Automation.

How a step goes is in screens.py; this is what only Windows can do."""

from __future__ import annotations

import ctypes as C
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes as W
from pathlib import Path
from typing import Any

from swarm.tools import screens
from swarm.tools.computer import App, ComputerError, Item, Window, clean
from swarm.tools.screens import MAX_ITEMS, MAX_TREE_DEPTH, QUIET, plain

ROLES = dict(enumerate((
    "button", "calendar", "check box", "combo box", "edit", "link", "image", "list item", "list", "menu", "menu bar", "menu item", "progress bar",
    "radio button", "scroll bar", "slider", "spinner", "status bar", "tabs", "tab", "text", "tool bar", "tool tip", "tree", "tree item", "custom",
    "group", "thumb", "data grid", "data item", "document", "split button", "window", "pane", "header", "column header", "table", "title bar",
    "separator", "semantic zoom", "app bar"), start=50000))
SKIPPED = {"scroll bar", "thumb", "separator", "title bar"}
DESKTOP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow"}
POPUP_CLASSES = {"#32768", "ComboLBox"}        # menus and drop-down lists: windows without a title or an owner
VK = {"enter": 0x0D, "escape": 0x1B, "delete": 0x2E, "insert": 0x2D, "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25,
      "right": 0x27, "home": 0x24, "end": 0x23, "tab": 0x09, "space": 0x20, "backspace": 0x08, "ctrl": 0x11, "shift": 0x10, "alt": 0x12,
      **{f"f{n}": 0x6F + n for n in range(1, 25)}}
MODIFIERS = (0x10, 0x11, 0x12, 0x5B, 0x5C)
PACKET = 0xE7                                   # the key code of a letter that was sent as a letter, which only programs do
NOT_POSSIBLE = {0x80131509, 0x80131515, 0x80040200}     # the control doesn't do this now, so another way may work
EXTENDED = {"delete", "insert", "pageup", "pagedown", "up", "down", "left", "right", "home", "end"}


class _Mouse(C.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("data", C.c_int32), ("flags", W.DWORD), ("time", W.DWORD), ("extra", C.c_size_t)]


class _Key(C.Structure):
    _fields_ = [("vk", W.WORD), ("scan", W.WORD), ("flags", W.DWORD), ("time", W.DWORD), ("extra", C.c_size_t)]


class _Either(C.Union):
    _fields_ = [("mouse", _Mouse), ("key", _Key)]


class _Input(C.Structure):
    _fields_ = [("type", W.DWORD), ("u", _Either)]


class _Process(C.Structure):
    _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD), ("heap", C.c_size_t), ("module", W.DWORD), ("threads", W.DWORD),
                ("parent", W.DWORD), ("priority", W.LONG), ("flags", W.DWORD), ("exe", W.WCHAR * 260)]


class _LastInput(C.Structure):
    _fields_ = [("size", W.UINT), ("time", W.DWORD)]


SYSTEM_QUESTIONS = {"Shell_SystemDialog", "Credential Dialog Xaml Host"}       # passkeys, passwords
EACH_WINDOW = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)


def _library(name: str, **functions: tuple) -> Any:
    lib = C.WinDLL(name, use_last_error=True)
    for function, (result, *arguments) in functions.items():
        f = getattr(lib, function)
        f.restype, f.argtypes = result, arguments
    return lib


_user = _library(
    "user32", GetWindowTextW=(C.c_int, W.HWND, W.LPWSTR, C.c_int), GetClassNameW=(C.c_int, W.HWND, W.LPWSTR, C.c_int), IsWindow=(W.BOOL, W.HWND),
    IsWindowVisible=(W.BOOL, W.HWND), IsIconic=(W.BOOL, W.HWND), GetWindowLongW=(W.LONG, W.HWND, C.c_int), GetWindow=(W.HWND, W.HWND, W.UINT),
    GetAncestor=(W.HWND, W.HWND, W.UINT), GetWindowThreadProcessId=(W.DWORD, W.HWND, C.POINTER(W.DWORD)), GetWindowRect=(W.BOOL, W.HWND, C.POINTER(W.RECT)),
    EnumWindows=(W.BOOL, EACH_WINDOW, W.LPARAM), EnumChildWindows=(W.BOOL, W.HWND, EACH_WINDOW, W.LPARAM), GetForegroundWindow=(W.HWND,),
    SetForegroundWindow=(W.BOOL, W.HWND), BringWindowToTop=(W.BOOL, W.HWND), ShowWindow=(W.BOOL, W.HWND, C.c_int), WindowFromPoint=(W.HWND, W.POINT),
    AttachThreadInput=(W.BOOL, W.DWORD, W.DWORD, W.BOOL), SendInput=(W.UINT, W.UINT, C.POINTER(_Input), C.c_int), GetAsyncKeyState=(C.c_short, C.c_int),
    SetCursorPos=(W.BOOL, C.c_int, C.c_int), GetCursorPos=(W.BOOL, C.POINTER(W.POINT)), MapVirtualKeyW=(W.UINT, W.UINT, W.UINT),
    VkKeyScanW=(C.c_short, W.WCHAR), OpenDesktopW=(W.HANDLE, W.LPCWSTR, W.DWORD, W.BOOL, W.DWORD), SetThreadDesktop=(W.BOOL, W.HANDLE),
    SetThreadDpiAwarenessContext=(C.c_void_p, C.c_void_p), GetWindowDpiAwarenessContext=(C.c_void_p, W.HWND),
    PostMessageW=(W.BOOL, W.HWND, W.UINT, W.WPARAM, W.LPARAM), IsWindowEnabled=(W.BOOL, W.HWND), ScreenToClient=(W.BOOL, W.HWND, C.POINTER(W.POINT)),
    SendMessageTimeoutW=(C.c_ssize_t, W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, C.POINTER(C.c_size_t)),
    PhysicalToLogicalPointForPerMonitorDPI=(W.BOOL, W.HWND, C.POINTER(W.POINT)), GetLastInputInfo=(W.BOOL, C.POINTER(_LastInput)), IsHungAppWindow=(W.BOOL, W.HWND))
_kernel = _library(
    "kernel32", OpenProcess=(W.HANDLE, W.DWORD, W.BOOL, W.DWORD), CloseHandle=(W.BOOL, W.HANDLE), GetCurrentThreadId=(W.DWORD,),
    QueryFullProcessImageNameW=(W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)), CreateToolhelp32Snapshot=(W.HANDLE, W.DWORD, W.DWORD),
    Process32FirstW=(W.BOOL, W.HANDLE, C.POINTER(_Process)), Process32NextW=(W.BOOL, W.HANDLE, C.POINTER(_Process)), GetCurrentProcessId=(W.DWORD,), GetTickCount=(W.DWORD,),
    CreateMutexW=(W.HANDLE, C.c_void_p, W.BOOL, W.LPCWSTR), WaitForSingleObject=(W.DWORD, W.HANDLE, W.DWORD), ReleaseMutex=(W.BOOL, W.HANDLE))
_dwm = _library("dwmapi", DwmGetWindowAttribute=(C.c_long, W.HWND, W.DWORD, C.c_void_p, W.DWORD))
_version = _library(
    "version", GetFileVersionInfoSizeW=(W.DWORD, W.LPCWSTR, C.POINTER(W.DWORD)), GetFileVersionInfoW=(W.BOOL, W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p),
    VerQueryValueW=(W.BOOL, C.c_void_p, W.LPCWSTR, C.POINTER(C.c_void_p), C.POINTER(W.UINT)))


def escape_down() -> bool:
    """Whether Esc is down, or was since the last call. In any window, except those of programs that run as administrator."""
    return bool(_user.GetAsyncKeyState(VK["escape"]) & 0x8001)


_MADE = ("UIAutomationClient.py", "stdole.py", "_944DE083_*.py", "_00020430_*.py")        # the files that comtypes writes for it


def automation() -> Any:
    """Windows' accessibility system, as Python. comtypes writes it to files on first use, straight to their place, so one program at a time:
    another swax would read a half-written file. Files that were left half written are made again, in memory if the folder can't be written."""
    import comtypes.client
    import comtypes.gen
    turn = _kernel.CreateMutexW(None, False, "Local\\swax-comtypes")         # Windows gives it back when a program ends, also by a crash
    mine = bool(turn) and _kernel.WaitForSingleObject(turn, 30_000) in (0, 0x80)
    folder = comtypes.client.gen_dir
    try:
        for attempt in range(3):
            try:
                api = comtypes.client.GetModule("UIAutomationCore.dll")
                if all(hasattr(api, name) for name in ("CUIAutomation8", "IUIAutomation2", "__all__")):        # __all__ is its last line
                    return api
                raise ImportError("Windows' accessibility system was read only in part")
            except Exception:                   # a half-written file can fail in any way: SyntaxError, NameError, ImportError, …
                if attempt == 2:
                    raise
            for name in [n for n in sys.modules if n.startswith("comtypes.gen.")]:
                del sys.modules[name]
            for place in {*comtypes.gen.__path__, *([folder] if folder else [])}:
                for file in (f for pattern in _MADE for f in Path(place).glob(pattern)):
                    try:
                        file.unlink()
                    except OSError:
                        pass
            if attempt == 1:
                comtypes.client.gen_dir = None
    finally:
        comtypes.client.gen_dir = folder
        if mine:
            _kernel.ReleaseMutex(turn)
        if turn:
            _kernel.CloseHandle(turn)


class Screen(screens.Screen):
    def __init__(self, desktop: str = "", stop: threading.Event | None = None):         # another desktop: for tests
        super().__init__(lambda stop: _Work(desktop, stop), stop)


class _Work(screens.Work):
    SYSTEM = "Windows"

    def __init__(self, desktop: str, stop: threading.Event):
        super().__init__(stop)
        if desktop:
            handle = _user.OpenDesktopW(desktop, 0, False, 0x10000000)
            if not handle or not _user.SetThreadDesktop(handle):
                raise ComputerError(f"There is no desktop called {desktop}")
        try:
            _user.SetThreadDpiAwarenessContext(C.c_void_p(-4))          # real pixels, also with a scaled second monitor
        except AttributeError:
            pass                                                        # before Windows 10 1607
        if "comtypes" not in sys.modules:
            sys.coinit_flags = 0                                        # type: ignore[attr-defined]  # what Microsoft asks for here
        import comtypes
        import comtypes.client
        comtypes.CoInitializeEx(0)
        self.com, self.GONE = comtypes, (comtypes.COMError,)
        self.api = api = automation()
        self.uia = comtypes.client.CreateObject(api.CUIAutomation8, interface=api.IUIAutomation2)
        self.uia.ConnectionTimeout, self.uia.TransactionTimeout = 3_000, 10_000
        self.uia.AutoSetFocus = False           # else each step takes the keyboard from the user, and waits 2 s for it
        self.P = {n: getattr(api, f"UIA_{n}PropertyId") for n in (
            "RuntimeId", "BoundingRectangle", "ProcessId", "ControlType", "Name", "HasKeyboardFocus", "IsKeyboardFocusable", "IsEnabled", "AutomationId",
            "HelpText", "IsPassword", "NativeWindowHandle", "IsOffscreen", "ToggleToggleState", "SelectionItemIsSelected", "ValueValue", "ValueIsReadOnly",
            "RangeValueValue", "ExpandCollapseExpandCollapseState", "ScrollVerticallyScrollable", "ScrollHorizontallyScrollable", "IsInvokePatternAvailable",
            "IsTogglePatternAvailable", "IsSelectionItemPatternAvailable", "IsExpandCollapsePatternAvailable", "IsValuePatternAvailable",
            "IsScrollPatternAvailable", "IsRangeValuePatternAvailable", "IsTextEditPatternAvailable", "AriaProperties")}
        self.whole, self.visible, self.brief = self._request(True), self._request(True), self._request(False)
        self.visible.TreeFilter = self.uia.CreateAndCondition(
            self.uia.ControlViewCondition, self.uia.CreatePropertyCondition(self.P["IsOffscreen"], False))
        self._names: dict[str, str] = {}
        self._parents: tuple[float, set[int]] = (0.0, set())
        self._apps_folder: Any = None
        self._apps_cache: tuple[float, list[App]] = (0.0, [])
        self._program_cache: dict[str, tuple[float, str]] = {}

    def _request(self, subtree: bool) -> Any:
        r = self.uia.CreateCacheRequest()
        r.TreeScope = self.api.TreeScope_Subtree if subtree else self.api.TreeScope_Element
        for pid in self.P.values():
            r.AddProperty(pid)
        return r

    # ------------------------------------------------------------- windows ---

    @staticmethod
    def _string(function: Any, handle: int) -> str:
        buffer = C.create_unicode_buffer(512)
        function(handle, buffer, 512)
        return buffer.value

    @staticmethod
    def _pid(handle: int) -> int:
        pid = W.DWORD()
        _user.GetWindowThreadProcessId(handle, C.byref(pid))
        return pid.value

    @staticmethod
    def _path(pid: int) -> str:
        process = _kernel.OpenProcess(0x1000, False, pid)               # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return ""
        size, buffer = W.DWORD(1024), C.create_unicode_buffer(1024)
        ok = _kernel.QueryFullProcessImageNameW(process, 0, buffer, C.byref(size))
        _kernel.CloseHandle(process)
        return buffer.value if ok else ""

    def _app_name(self, path: str) -> str:
        """The program's own name for itself: "Google Chrome", not "chrome"."""
        if path not in self._names:
            stem = path.rsplit("\\", 1)[-1].rsplit(".", 1)[0]
            name = ""
            if size := _version.GetFileVersionInfoSizeW(path, None):
                data, at, length = C.create_string_buffer(size), C.c_void_p(), W.UINT()
                if _version.GetFileVersionInfoW(path, 0, size, data) and _version.VerQueryValueW(data, "\\VarFileInfo\\Translation", C.byref(at), C.byref(length)) and length.value >= 4:
                    language = "%04x%04x" % tuple(C.cast(at, C.POINTER(W.WORD))[0:2])
                    if _version.VerQueryValueW(data, f"\\StringFileInfo\\{language}\\FileDescription", C.byref(at), C.byref(length)) and length.value:
                        name = clean(C.wstring_at(at.value, length.value).split("\0")[0])
            self._names[path] = name if 0 < len(name) <= 50 else stem
        return self._names[path]

    def _shown(self, handle: int) -> bool:
        if not _user.IsWindowVisible(handle):
            return False
        cloaked = W.DWORD()                     # there, but not to be seen: on another virtual desktop, or a sleeping Store app
        _dwm.DwmGetWindowAttribute(handle, 14, C.byref(cloaked), 4)
        rect = W.RECT()
        _user.GetWindowRect(handle, C.byref(rect))
        return not cloaked.value and (bool(_user.IsIconic(handle)) or (rect.right - rect.left > 8 and rect.bottom - rect.top > 8))

    def _top(self) -> list[int]:
        found: list[int] = []

        def each(handle, _):
            found.append(handle)
            return True
        _user.EnumWindows(EACH_WINDOW(each), 0)
        return [h for h in found if self._shown(h)]

    def _real_pid(self, handle: int) -> int:
        """The program behind a window. Store apps are drawn inside a window of Windows itself."""
        pid = self._pid(handle)
        if self._string(_user.GetClassNameW, handle) != "ApplicationFrameWindow":
            return pid
        inside: list[int] = []

        def each(child, _):
            if (other := self._pid(child)) != pid:
                inside.append(other)
            return not inside
        _user.EnumChildWindows(handle, EACH_WINDOW(each), 0)
        return inside[0] if inside else pid

    def windows(self) -> list[Window]:
        out = []
        for handle in self._top():
            title = clean(self._string(_user.GetWindowTextW, handle))
            tool = _user.GetWindowLongW(handle, -20) & 0x80
            if not title or tool or self._string(_user.GetClassNameW, handle) in DESKTOP_CLASSES:
                continue
            pid = self._real_pid(handle)
            path = self._path(pid)
            out.append(Window(handle, pid, path.rsplit("\\", 1)[-1].lower(), self._app_name(path) if path else "Unknown program", title))
        return out

    def ancestors(self) -> set[int]:
        """The programs that swax runs in, such as the editor whose window has swax's own questions."""
        if time.monotonic() - self._parents[0] > 30:
            parent: dict[int, tuple[int, str]] = {}
            snapshot, p = _kernel.CreateToolhelp32Snapshot(2, 0), _Process(size=C.sizeof(_Process))
            more = _kernel.Process32FirstW(snapshot, C.byref(p))
            while more:
                parent[p.pid] = (p.parent, p.exe.lower())
                more = _kernel.Process32NextW(snapshot, C.byref(p))
            _kernel.CloseHandle(snapshot)
            pid, found = _kernel.GetCurrentProcessId(), set()
            while pid in parent and pid not in found and parent[pid][1] not in ("explorer.exe", "services.exe", "svchost.exe"):
                found.add(pid)
                pid = parent[pid][0]
            self._parents = (time.monotonic(), found)
        return self._parents[1]

    # ------------------------------------------------------------- reading ---

    def _same_window(self, window: Window) -> None:
        if not _user.IsWindow(window.handle) or self._real_pid(window.handle) != window.pid:
            raise ComputerError(f"The window of {window.app} is closed")

    def _has_web_page(self, window: Window) -> bool:
        """Chrome, Edge, Firefox, and the apps built on them."""
        handle = window.handle
        if self._string(_user.GetClassNameW, handle) == "MozillaWindowClass":
            return True
        found: list[int] = []

        def each(child, _):
            if self._string(_user.GetClassNameW, child) == "Chrome_RenderWidgetHostHWND" and _user.IsWindowVisible(child):
                found.append(child)
            return not found
        _user.EnumChildWindows(handle, EACH_WINDOW(each), 0)
        return bool(found)

    def _read(self, window: Window, everything: bool) -> list[Item]:
        self._same_window(window)
        if _user.IsHungAppWindow(window.handle):
            raise ComputerError(f"{window.app} doesn't answer. It is busy or stuck")
        if _user.IsIconic(window.handle):
            _user.ShowWindow(window.handle, 4)                          # shown again, without taking the keyboard
            time.sleep(0.3)
        top, thread = self._top(), _user.GetWindowThreadProcessId(window.handle, None)
        popups = [h for h in top if h != window.handle and _user.GetWindowThreadProcessId(h, None) == thread and (
            self._string(_user.GetClassNameW, h) in POPUP_CLASSES
            or (not self._string(_user.GetWindowTextW, h) and _user.GetAncestor(h, 3) == _user.GetAncestor(window.handle, 3)))]
        out: list[Item] = []
        for handle in [*popups, window.handle]:                         # a menu is in front of its window
            try:
                root = self.uia.ElementFromHandleBuildCache(handle, self.whole if everything else self.visible)
            except self.com.COMError:
                if handle == window.handle:
                    raise ComputerError(f"{window.app} can't be read. It may run as administrator, or be busy") from None
                continue
            self._walk(root, window, handle, set(top), 0, out)
        return out

    def _walk(self, element: Any, window: Window, handle: int, top: set[int], depth: int, out: list[Item]) -> None:
        if len(out) >= MAX_ITEMS or depth > MAX_TREE_DEPTH:
            return
        if ROLES.get(element.CachedControlType) in SKIPPED:
            return
        item = self._item(element, window, depth)
        own = element.CachedNativeWindowHandle
        if depth and own and own != handle and own in top:              # a dialog: it is a window of its own in the list
            if item.name:
                out.append(Item("text", f'The window "{item.name}" is open in front of this one', window, depth))
            return
        out.append(item)
        children = element.GetCachedChildren()
        for n in range(children.Length if children else 0):
            self._walk(children.GetElement(n), window, handle, top, depth + 1, out)

    def _item(self, e: Any, window: Window, depth: int = 0) -> Item:
        def get(name: str) -> Any:
            return e.GetCachedPropertyValue(self.P[name])
        role, can, state = ROLES.get(e.CachedControlType, "custom"), set(), []
        password, value, read_only = bool(e.CachedIsPassword), "", False
        if get("IsInvokePatternAvailable"):
            can.add("invoke")
        if get("IsTogglePatternAvailable"):
            can.add("toggle")
            state.append(("not checked", "checked", "partly checked")[get("ToggleToggleState") or 0])
        if get("IsSelectionItemPatternAvailable"):
            can.add("select")
            state.append("selected" if get("SelectionItemIsSelected") else "")
        if get("IsExpandCollapsePatternAvailable"):
            can.add("expand")
            state.append({0: "collapsed", 1: "expanded", 2: "partly expanded"}.get(get("ExpandCollapseExpandCollapseState"), ""))
        if get("IsValuePatternAvailable"):
            can.add("value")
            value, read_only = "" if password else str(get("ValueValue") or ""), bool(get("ValueIsReadOnly"))
        elif get("IsRangeValuePatternAvailable"):
            value = f"{get('RangeValueValue'):g}"
        if get("IsScrollPatternAvailable") and (get("ScrollVerticallyScrollable") or get("ScrollHorizontallyScrollable")):
            can.add("scroll")
        if role in ("group", "custom", "pane") and not read_only and e.CachedIsKeyboardFocusable and get("IsTextEditPatternAvailable") \
                and "readonly=true" not in str(get("AriaProperties") or ""):
            role = "edit"                                               # an area of a web page that is written into, as in Outlook's "To"
        r = e.CachedBoundingRectangle
        return Item(
            role=role, name="" if password and not e.CachedName else clean(e.CachedName), window=window, depth=depth, value=value,
            auto_id=str(e.CachedAutomationId or ""), help=clean(get("HelpText") or ""), key=get("RuntimeId"), can=frozenset(can),
            enabled=bool(e.CachedIsEnabled), password=password, focused=bool(e.CachedHasKeyboardFocus), focusable=bool(e.CachedIsKeyboardFocusable),
            offscreen=bool(e.CachedIsOffscreen), read_only=read_only, state=", ".join(s for s in state if s),
            rect=(r.left, r.top, r.right, r.bottom), element=e)

    def _text(self, item: Item) -> str | None:
        if text := self._pattern(item, "Text"):
            return text.DocumentRange.GetText(200_000)
        value = self._pattern(item, "Value")
        return value.CurrentValue or "" if value else None

    # ------------------------------------------------------------- acting ---

    def _pattern(self, item: Item, name: str) -> Any:
        found = item.element.GetCurrentPattern(getattr(self.api, f"UIA_{name}PatternId"))
        return found.QueryInterface(getattr(self.api, f"IUIAutomation{name}Pattern")) if found else None

    def _fresh(self, item: Item) -> Item:
        return self._item(item.element.BuildUpdatedCache(self.brief), item.window)

    def _post(self, item: Item) -> bool:
        """A click that is put into the program's queue. Invoke answers only when the program has finished with it: when the click opens a
        dialog of a Windows Forms program, that is when the dialog closes, and until then nothing of the program can be read."""
        element, handle = item.element, item.element.CachedNativeWindowHandle
        own = bool(handle)
        for _ in range(8):                                              # a menu item or a tool bar button has no window of its own
            if handle or not (element := self.uia.ControlViewWalker.GetParentElement(element)):
                break
            handle = element.CurrentNativeWindowHandle
        kind = self._string(_user.GetClassNameW, handle).lower() if handle else ""
        if "combobox" in kind and own and item.role == "combo box":
            is_open = C.c_size_t()
            _user.SendMessageTimeoutW(handle, 0x0157, 0, 0, 2, 1000, C.byref(is_open))
            return bool(_user.PostMessageW(handle, 0x014F, 0 if is_open.value else 1, 0))                               # shows its list, or closes it
        if not kind.startswith("windowsforms") or not _user.IsWindowEnabled(handle):
            return False
        if own and ".button." in kind and item.role in ("button", "check box", "radio button"):
            return bool(_user.PostMessageW(handle, 0x00F5, 0, 0))
        if own or item.role not in ("menu item", "button", "split button"):
            return False
        r = item.element.CurrentBoundingRectangle
        at = W.POINT((r.left + r.right) // 2, (r.top + r.bottom) // 2)
        if r.right <= r.left or r.bottom <= r.top:
            return False
        for top in self._top():                                         # an open menu is a window of its own, in front of its program
            rect = W.RECT()
            if self._real_pid(top) == item.window.pid and _user.GetWindowRect(top, C.byref(rect)) and rect.left <= at.x < rect.right and rect.top <= at.y < rect.bottom:
                handle = handle if top == item.window.handle else top
                break
        _user.PhysicalToLogicalPointForPerMonitorDPI(handle, C.byref(at))       # many of these programs count in the pixels of an unscaled screen
        ours = _user.SetThreadDpiAwarenessContext(_user.GetWindowDpiAwarenessContext(handle))
        inside = _user.ScreenToClient(handle, C.byref(at))
        _user.SetThreadDpiAwarenessContext(ours)
        if not inside:
            return False
        where = (at.y & 0xFFFF) << 16 | at.x & 0xFFFF
        return all([_user.PostMessageW(handle, what, held, where) for what, held in ((0x0200, 0), (0x0201, 1), (0x0202, 0))])

    def _do(self, item: Item, now: Item, button: str, double: bool) -> bool:
        if button != "left" or double:
            return False
        try:
            if self._post(item):
                return True
        except self.com.COMError:
            pass
        order = {"check box": ["Toggle"], "combo box": ["ExpandCollapse"], "radio button": ["SelectionItem"], "tab": ["SelectionItem"],
                 "list item": ["SelectionItem"], "tree item": ["SelectionItem"], "data item": ["SelectionItem"]}.get(item.role, [])
        for name in [*order, *(n for n in ("Invoke", "Toggle", "SelectionItem", "ExpandCollapse", "LegacyIAccessible") if n not in order)]:
            pattern = self._pattern(item, name)
            if pattern is None or (name == "LegacyIAccessible" and not pattern.CurrentDefaultAction):
                continue
            try:
                if name == "Invoke":
                    pattern.Invoke()
                elif name == "Toggle":
                    pattern.Toggle()
                elif name == "SelectionItem":
                    pattern.Select()
                elif name == "LegacyIAccessible":
                    pattern.DoDefaultAction()
                elif "expanded" in now.state:
                    pattern.Collapse()
                else:
                    pattern.Expand()
                return True
            except self.com.COMError as exc:
                if exc.hresult & 0xFFFFFFFF not in NOT_POSSIBLE:        # it has begun: the window has closed over it, or a dialog
                    return True                                         # that it opened waits for the user. Never click twice
        return False

    def _parts(self, item: Item) -> list[tuple[Item, float, float]]:
        if item.role not in ("edit", "group", "custom") or "value" not in item.can or self._pattern(item, "Text"):
            return []
        found = item.element.FindAllBuildCache(self.api.TreeScope_Children | self.api.TreeScope_Descendants, self.uia.CreatePropertyCondition(
            self.P["ControlType"], self.api.UIA_SpinnerControlTypeId), self.brief)
        out = []
        for n in range(min(found.Length, 10) if found else 0):
            part = self._item(found.GetElement(n), item.window)
            if not (numbers := self._pattern(part, "RangeValue")):
                return []
            part.ref = item.ref
            out.append((part, numbers.CurrentMinimum, numbers.CurrentMaximum))
        return out

    def _part_value(self, part: Item) -> float | None:
        numbers = self._pattern(part, "RangeValue")
        return numbers.CurrentValue if numbers else None

    def only_choices(self, item: Item) -> bool:
        handle = item.element.CachedNativeWindowHandle if item.role == "combo box" else 0
        return bool(handle) and "combobox" in self._string(_user.GetClassNameW, handle).lower() and _user.GetWindowLongW(handle, -16) & 3 == 3

    def _set(self, item: Item, now: Item, goal: str, replace: bool) -> str:
        value = self._pattern(item, "Value") if "value" in now.can else None
        if value is None or (now.value and not replace and item.role == "document"):    # this would lose the document's formatting
            return "no"
        try:
            value.SetValue(goal.replace("\r\n", "\n").replace("\n", "\r\n"))
            time.sleep(0.05)
        except self.com.COMError:
            pass
        there = plain(value.CurrentValue)
        return "done" if there == plain(goal) else "no" if there == plain(now.value) else "changed"

    def _scroll_part(self, part: Item, direction: str) -> str:
        if not (pattern := self._pattern(part, "Scroll")):
            return "no"
        amount = 3 if direction in ("down", "right") else 0             # a page on, a page back; 2: not in this direction
        try:
            pattern.Scroll(*((2, amount) if direction in ("down", "up") else (amount, 2)))
            return "yes"
        except self.com.COMError as exc:
            return "end" if exc.hresult & 0xFFFFFFFF == 0x80131509 else "no"

    def _focused(self, window: Window) -> Item | None:
        focus = self.uia.GetFocusedElementBuildCache(self.brief)
        return self._item(focus, window) if focus else None

    def _focus_in(self, item: Item) -> bool:
        focus = self.uia.GetFocusedElementBuildCache(self.brief)
        for _ in range(6):
            if not focus:
                break
            if self.uia.CompareElements(focus, item.element):
                return True
            focus = self.uia.ControlViewWalker.GetParentElementBuildCache(focus, self.brief)
        return False

    def _set_focus(self, item: Item) -> None:
        try:
            item.element.SetFocus()
        except self.com.COMError:
            pass

    # ---------------------------------------- real input, for apps that need it ---

    def _in_front(self, window: Window) -> bool:
        front = _user.GetForegroundWindow()
        return bool(front) and (front == window.handle or _user.GetAncestor(front, 3) == _user.GetAncestor(window.handle, 3))

    def _blocker(self) -> tuple[str, bool] | None:
        if not (front := _user.GetForegroundWindow()):
            return "", True                                             # the lock screen, or the question for administrator rights
        path = self._path(self._real_pid(front))
        home = os.environ.get("SystemRoot", r"C:\Windows").rstrip("\\").lower() + "\\system32\\"
        if path.lower().startswith(home) and self._string(_user.GetClassNameW, front) in SYSTEM_QUESTIONS:
            return clean(self._string(_user.GetWindowTextW, front))[:60] or "A question of Windows", True
        return self._app_name(path) if path else "Another program", False

    def _raise(self, window: Window, attempt: int) -> None:
        if _user.IsIconic(window.handle):
            _user.ShowWindow(window.handle, 9)
        if attempt == 2:                                                # Windows guards the front; the thread that has it may give it away
            me, front = _kernel.GetCurrentThreadId(), _user.GetWindowThreadProcessId(_user.GetForegroundWindow(), None)
            _user.AttachThreadInput(me, front, True)
            _user.BringWindowToTop(window.handle)
            _user.SetForegroundWindow(window.handle)
            _user.AttachThreadInput(me, front, False)
        else:
            if attempt:
                self._send([_Input(1, _Either(key=_Key(0xE8, 0, flag, 0, 0))) for flag in (0, 2)])     # a key without a meaning
            _user.SetForegroundWindow(window.handle)

    def _send(self, inputs: list[_Input]) -> None:
        if _user.SendInput(len(inputs), (_Input * len(inputs))(*inputs), C.sizeof(_Input)) != len(inputs):
            for vk in {i.u.key.vk for i in inputs if i.type == 1 and i.u.key.vk in MODIFIERS}:         # none of them stays down
                up = _Input(1, _Either(key=_Key(vk, 0, 2, 0, 0)))
                _user.SendInput(1, C.byref(up), C.sizeof(_Input))
            raise ComputerError("Windows did not accept the input. The window may belong to a program that runs as administrator")

    def _held(self) -> bool:
        return any(_user.GetAsyncKeyState(vk) & 0x8000 for vk in MODIFIERS)

    def _recent(self) -> bool:
        last = _LastInput(C.sizeof(_LastInput))
        return not _user.GetLastInputInfo(C.byref(last)) or (_kernel.GetTickCount() - last.time) & 0xFFFFFFFF < QUIET * 1000

    def _pressed(self) -> bool:
        return any([_user.GetAsyncKeyState(vk) & 0x8001 for vk in range(1, 0xFF) if vk != PACKET])      # a list: every key is asked

    def _keys(self, window: Window, mods: frozenset[str], key: str) -> None:
        code, held = VK.get(key), [m for m in ("ctrl", "alt", "shift") if m in mods]
        if code is None:
            scan = _user.VkKeyScanW(key)
            if scan == -1:
                raise ComputerError(f"The user's keyboard has no key {key!r}")
            code = scan & 0xFF
            if scan >> 8 & 1 and "shift" not in held:
                held.append("shift")

        def one(name: str, vk: int, up: bool) -> _Input:
            return _Input(1, _Either(key=_Key(vk, _user.MapVirtualKeyW(vk, 0), (2 if up else 0) | (1 if name in EXTENDED else 0), 0, 0)))
        self._send([*(one(m, VK[m], False) for m in held), one(key, code, False), one(key, code, True), *(one(m, VK[m], True) for m in reversed(held))])
        self._own = time.monotonic()

    def _letter(self, letter: str) -> None:
        units = letter.encode("utf-16-le")
        codes = [int.from_bytes(units[n:n + 2], "little") for n in range(0, len(units), 2)]
        self._send([_Input(1, _Either(key=_Key(0, code, 4 | up, 0, 0))) for code in codes for up in (0, 2)])

    def _point(self, window: Window, item: Item | None) -> tuple[int, int]:
        self._front(window)
        if item is None:
            rect = W.RECT()
            _user.GetWindowRect(window.handle, C.byref(rect))
            x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        else:
            r = item.element.CurrentBoundingRectangle
            x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if r.right <= r.left or r.bottom <= r.top:
                raise ComputerError(f"{item.ref} can't be seen now, so it can't be clicked. Scroll to it first")
        under = _user.GetAncestor(_user.WindowFromPoint(W.POINT(x, y)), 2)
        if under != window.handle and _user.GetAncestor(under, 3) != _user.GetAncestor(window.handle, 3) and self._pid(under) != window.pid:
            raise ComputerError("Nothing was done: another window covers it")
        return x, y

    def _into_view(self, item: Item) -> None:
        if pattern := self._pattern(item, "ScrollItem"):
            pattern.ScrollIntoView()
            time.sleep(0.2)

    def _with_pointer(self, x: int, y: int, inputs: list[_Input]) -> None:
        before = W.POINT()
        _user.GetCursorPos(C.byref(before))
        _user.SetCursorPos(x, y)
        time.sleep(0.03)
        try:
            self._send(inputs)
            time.sleep(0.08)
        finally:
            _user.SetCursorPos(before.x, before.y)                      # the user finds the pointer where it was

    def _click_at(self, x: int, y: int, button: str, double: bool) -> None:
        down, up = (0x0008, 0x0010) if button == "right" else (0x0002, 0x0004)
        self._with_pointer(x, y, [_Input(0, _Either(mouse=_Mouse(0, 0, 0, flag, 0, 0))) for flag in (down, up) * (2 if double else 1)])

    def _wheel(self, x: int, y: int, direction: str) -> None:
        self._with_pointer(x, y, [_Input(0, _Either(mouse=_Mouse(
            0, 0, 600 if direction in ("up", "right") else -600, 0x1000 if direction in ("left", "right") else 0x0800, 0, 0)))])

    # ------------------------------------------------------------- opening ---

    def apps(self, force: bool = False) -> list[App]:
        """What the Start menu has (60s TTL cache on the COM worker thread)."""
        now = time.monotonic()
        if not force and self._apps_cache[1] and (now - self._apps_cache[0]) < 60.0:
            return list(self._apps_cache[1])
        found = [App(clean(entry.Name), str(entry.Path)) for entry in self._start_menu().Items()]
        self._apps_cache = (time.monotonic(), found)
        return list(found)

    def _start_menu(self) -> Any:
        if self._apps_folder is None:
            self._apps_folder = self.com.client.CreateObject("Shell.Application", dynamic=True).NameSpace("shell:AppsFolder")
        return self._apps_folder

    def program_of(self, app: App) -> str:
        """"notepad.exe"; "" for a Store app, and for a shortcut to something else than a program."""
        now = time.monotonic()
        cached = self._program_cache.get(app.id)
        if cached is not None and (now - cached[0]) < 60.0:
            return cached[1]
        folder = self._start_menu()
        entry = folder.ParseName(app.id)
        path = str((entry.ExtendedProperty("System.Link.TargetParsingPath") if entry else "") or "")
        exe = path.rsplit("\\", 1)[-1].lower() if path.lower().endswith(".exe") else ""
        self._program_cache[app.id] = (now, exe)
        return exe

    def programs_of(self, apps: list[App]) -> dict[str, str]:
        """Resolve many Start Menu apps in one COM round-trip using the cached AppsFolder handle."""
        now = time.monotonic()
        out: dict[str, str] = {}
        folder = None
        for app in apps:
            cached = self._program_cache.get(app.id)
            if cached is not None and (now - cached[0]) < 60.0:
                out[app.id] = cached[1]
                continue
            try:
                if folder is None:
                    folder = self._start_menu()
                entry = folder.ParseName(app.id)
                path = str((entry.ExtendedProperty("System.Link.TargetParsingPath") if entry else "") or "")
                exe = path.rsplit("\\", 1)[-1].lower() if path.lower().endswith(".exe") else ""
            except Exception:
                exe = ""
            self._program_cache[app.id] = (now, exe)
            out[app.id] = exe
        return out

    def open_app(self, app: App) -> None:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app.id}"], creationflags=0x08000000)
