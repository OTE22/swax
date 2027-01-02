"""An app that can't come to the front: swax says what is in front of it, and nothing that is private."""
import sys

import pytest

from swarm.tools.computer import ComputerError, Window
from swarm.tools.screens import Work

OUTLOOK = Window(1, 10, "chrome.exe", "Google Chrome", "Mail")


class Blocked(Work):
    SYSTEM = "Windows"

    def __init__(self, front):
        import threading
        self.stop, self.front = threading.Event(), front

    def _quiet(self): pass
    def _in_front(self, window): return False
    def _raise(self, window, attempt): pass
    def _held(self): return False
    def _blocker(self): return self.front


@pytest.mark.parametrize("front, words, never", [
    (("Windows Security", True), ["“Windows Security”", "Windows itself", "answer or close it", "can't do that"], ["click on its window"]),
    (("Google Chrome", False), ["Another window of Google Chrome is in front"], ["Windows itself"]),
    (("Notepad", False), ["Notepad is in front", "click on the window of Google Chrome"], ["Windows itself"]),
    (("", True), ["locked", "administrator"], ["click on its window"]),
    (None, ["click on its window"], ["is in front"])])
def test_the_message_names_what_is_in_front(front, words, never, monkeypatch):
    monkeypatch.setattr("swarm.tools.screens.time.sleep", lambda s: None)
    with pytest.raises(ComputerError) as stop:
        Blocked(front)._front(OUTLOOK)
    said = str(stop.value)
    assert "did not let Google Chrome come to the front" in said
    assert all(w in said for w in words) and not any(w in said for w in never), said


def test_a_window_that_comes_in_between_is_named_too():
    with pytest.raises(ComputerError, match="Stopped after 2 letters: “Windows Security”"):
        Blocked(("Windows Security", True))._ready(OUTLOOK, " after 2 letters")
    with pytest.raises(ComputerError, match="Stopped: another window has come to the front"):
        Blocked(None)._ready(OUTLOOK)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows")
@pytest.mark.parametrize("handle, path, kind, title, told", [
    (7, r"C:\Windows\System32\PickerHost.exe", "Shell_SystemDialog", "Windows Security", ("Windows Security", True)),
    (7, r"C:\Windows\System32\CredentialUIBroker.exe", "Credential Dialog Xaml Host", "Sign in", ("Sign in", True)),
    (7, r"C:\Apps\mail.exe", "Shell_SystemDialog", "Your secret diagnosis", ("Mail", False)),       # any program can call its window so
    (7, r"C:\Windows\System32\notepad.exe", "Notepad", "passwords.txt", ("Mail", False)),
    (7, "", "X", "private", ("Another program", False)),
    (0, "", "", "", ("", True))])
def test_on_windows_only_its_own_questions_are_named_by_their_title(monkeypatch, handle, path, kind, title, told):
    from swarm.tools import windows_ui as w
    s = object.__new__(w._Work)
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(w, "_user", type("U", (), {"GetForegroundWindow": staticmethod(lambda: handle), "GetWindowTextW": "title", "GetClassNameW": "class"}))
    monkeypatch.setattr(s, "_string", lambda what, h: title if what == "title" else kind, raising=False)
    monkeypatch.setattr(s, "_real_pid", lambda h: 5, raising=False)
    monkeypatch.setattr(s, "_path", lambda pid: path, raising=False)
    monkeypatch.setattr(s, "_app_name", lambda p: "Mail", raising=False)
    assert s._blocker() == told
