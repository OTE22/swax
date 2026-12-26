"""What once went wrong in a real chat: "send an email to …" opened Outlook, which had no account. swax took a window of
another app for it, signed in with the address of the person to write to, and looked at the loading screen fifty times."""

from __future__ import annotations

import dataclasses
import threading
import time
from types import SimpleNamespace

import pytest
from test_computer import Chat, chat, pretend  # noqa: F401

from swarm.tools import computer
from swarm.tools.computer import App, Window

WELCOME = [("edit", ""), ("text", "Enter an email address to add your account."), ("button", "Connect")]
LOADING = [("text", "Adding rana@example.com"), ("text", "We're getting things ready")]


@pytest.fixture
def outlook(pretend, monkeypatch):  # noqa: F811
    monkeypatch.setattr(computer, "LOOK_WAITS", (0.02, 0.02, 0.02))
    pretend.open.insert(0, Window(7, 70, "outlook.exe", "Microsoft Outlook", "Welcome to Outlook"))
    pretend.items[7] = list(LOADING)
    return pretend


def later(seconds, work):
    threading.Timer(seconds, work).start()


def test_looking_at_the_same_thing_ends(outlook, chat):  # noqa: F811
    assert "same as at your last look" not in chat.use("look", window="outlook")
    for _ in range(3):
        out = chat.use("look", window="outlook")
        assert "getting things ready" in out and "same as at your last look" in out and "computer_wait" in out
    for tool in ("look", "look"):
        assert "ask the user now" in chat.use(tool, window="outlook")
    outlook.items[7] = [("text", "Your account was added")]
    assert "was added" in chat.use("look", window="outlook")                    # something new is always shown
    assert "same as" in chat.use("look", window="outlook")
    chat.use("press", target="outlook", keys="tab")
    assert "same as" not in chat.use("look", window="outlook")                  # after a step it is worth a look again
    assert "same as" not in chat.use("look") and "same as" in chat.use("look")  # the list of windows too


def test_a_new_message_of_the_user_begins_anew(outlook, chat):  # noqa: F811
    def look(run):
        chat.n += 1
        step = computer.step_of("computer_look", {"window": "outlook"})
        computer.remember(f"r{chat.n}", step, granted=True)
        return chat.tools["computer_look"].function(SimpleNamespace(tool_name="computer_look", tool_call_id=f"r{chat.n}", run_id=run), window="outlook")
    assert "ask the user now" in [look("one") for _ in range(5)][-1]
    assert "same as" not in look("two")


def test_a_look_that_waits_sees_the_change(outlook, chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(computer, "LOOK_WAITS", (10.0, 10.0, 10.0))
    chat.use("look", window="outlook")
    later(0.2, lambda: outlook.items.update({7: [("text", "Your account was added")]}))
    began = time.monotonic()
    out = chat.use("look", window="outlook")
    assert "was added" in out and "same as" not in out and time.monotonic() - began < 5


def test_waiting_ends_with_the_change(outlook, chat):  # noqa: F811
    chat.use("look", window="outlook")
    began = time.monotonic()
    later(0.2, lambda: outlook.items.update({7: [("text", "Loading 5 %")]}))
    assert "Loading 5 %" in chat.use("wait", window="outlook", seconds=30)
    later(0.1, lambda: outlook.items.update({7: [("text", "Loading 50 %")]}))    # still loading
    later(0.7, lambda: outlook.items.update({7: [("text", "Inbox"), ("button", "New mail")]}))
    out = chat.use("wait", window="outlook", seconds=30)
    assert 'button "New mail"' in out and "has changed" not in out
    later(0.1, lambda: outlook.items.update({7: [("text", "Inbox"), ("text", "Message sent")]}))
    assert "Message sent" in chat.use("wait", window="outlook", text="message SENT", seconds=30)
    later(0.1, lambda: outlook.open.append(Window(8, 70, "outlook.exe", "Microsoft Outlook", "Sign in")))
    outlook.items[8] = [("edit", "Password", {"password": True})]
    out = chat.use("wait", window="outlook", seconds=30)
    assert "A new window has opened" in out and "That is for the user" in out
    later(0.1, lambda: outlook.open.pop(0))
    assert "is closed now" in chat.use("wait", window="w1" if "w1" in out else "outlook", seconds=30)
    assert time.monotonic() - began < 20


def test_what_changed_before_the_wait_is_not_waited_for(outlook, chat):  # noqa: F811
    chat.use("look", window="outlook")
    outlook.items[7] = [("text", "Inbox")]
    began = time.monotonic()
    assert "Inbox" in chat.use("wait", window="outlook", seconds=30) and time.monotonic() - began < 5


def test_waiting_has_an_end(outlook, chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(computer, "PATIENCE", 1.6)
    assert "nothing has changed in 1 seconds of waiting. Don't go on waiting" in chat.use("wait", window="outlook", seconds=1)
    assert "'Inbox' has not come in 2 seconds" in chat.use("wait", window="outlook", text="Inbox", seconds=1)
    began = time.monotonic()
    assert "ask the user now" in chat.use("wait", window="outlook", seconds=60) and "ask the user now" in chat.use("look", window="outlook")
    assert time.monotonic() - began < 2
    assert "There is no window 'w99' now. The open windows are:" in chat.use("wait", window="w99")
    assert "No window of 'calculator' has come" in chat.use("wait", window="calculator", seconds=1)
    later(0.2, lambda: outlook.open.append(Window(9, 90, "calc.exe", "Calculator", "Calculator")))
    assert "Calculator is there now" in chat.use("wait", window="calculator", seconds=30)


def test_stop_ends_a_wait(outlook, chat):  # noqa: F811
    later(0.3, computer.stop)
    began = time.monotonic()
    assert "pressed Stop" in chat.use("wait", window="outlook", seconds=30) and time.monotonic() - began < 5


def test_waiting_needs_the_same_yes_as_looking(outlook, tmp_path):
    c = Chat(tmp_path, "default", "deny")
    assert c.use("wait", window="outlook").startswith("denied") and "off limits" in c.use("wait", window="terminal")
    assert [a.assessment.question for a in c.asked] == ["Let swax use Microsoft Outlook?"]


def opens(pretend, monkeypatch, name, *windows):  # noqa: F811
    """`windows` come one after another once the app is opened."""
    monkeypatch.setattr(computer, "OPEN_WAIT", 3)
    monkeypatch.setattr(computer, "OTHER_WAIT", 1.2)
    pretend.apps = lambda: [App(name, "id")]
    pretend.program_of = lambda app: ""

    def start(*_):
        for n, w in enumerate(windows):
            later(0.1 + 0.6 * n, lambda w=w: pretend.open.insert(0, w))
    pretend.open_app = pretend.open_link = start


def test_a_window_of_another_app_is_not_taken_for_the_opened_one(pretend, chat, monkeypatch):  # noqa: F811
    opens(pretend, monkeypatch, "Outlook (classic)", Window(8, 50, "neweditor.exe", "New Editor", ""), Window(9, 91, "chat.exe", "Chat", "Rana"),
          Window(7, 70, "outlook.exe", "Microsoft Outlook", "Opening"))
    out = chat.use("open", name="outlook")
    assert "Microsoft Outlook. Look at it with" in out and "Editor" not in out and "Chat" not in out


def test_an_app_whose_window_has_another_name_is_found_too(pretend, chat, monkeypatch):  # noqa: F811
    opens(pretend, monkeypatch, "Paint", Window(8, 50, "neweditor.exe", "New Editor", ""), Window(9, 91, "draw.exe", "Drawing", "Untitled"))
    assert "] Drawing. Look at it with" in chat.use("open", name="paint")


def test_only_a_window_that_is_off_limits_has_come(pretend, chat, monkeypatch):  # noqa: F811
    opens(pretend, monkeypatch, "Outlook", Window(8, 50, "neweditor.exe", "New Editor", ""))
    out = chat.use("open", name="outlook")
    assert "no new window has appeared" in out and 'computer_wait("Outlook")' in out


def test_a_link_opens_a_tab_in_the_browser_that_is_there(pretend, chat, monkeypatch):  # noqa: F811
    opens(pretend, monkeypatch, "x")
    pretend.open_link = lambda *_: pretend.open.__setitem__(2, dataclasses.replace(pretend.open[2], title="Mail - Google Chrome"))
    out = chat.use("open", name="https://mail.example.com")
    assert "] Google Chrome. Look at it with" in out and "Mail - " not in out       # no titles before the user said yes to the browser


def test_naming_the_window_as_well_is_fine_if_it_is_the_right_one(pretend, chat):  # noqa: F811
    chat.use("look", window="mail")
    mail = next(w.id for w in computer.desk.windows.values() if w.app == "Mail")
    assert chat.use("click", target=chat.ref("Bold"), window=mail).startswith("Done")
    assert chat.use("press", target=mail, keys="tab", window="Mail").startswith("Done")
    done = len(pretend.done)
    assert f"is in [{mail}] Mail, not in w77" in chat.use("click", target=chat.ref("Bold"), window="w77") and len(pretend.done) == done
    assert "window" in chat.tools["computer_click"].function_schema.json_schema["properties"]


def test_an_address_in_a_sign_in_is_asked_for(outlook, chat):  # noqa: F811
    outlook.items[7] = list(WELCOME)
    assert "That is for the user" in chat.use("look", window="outlook")
    asked = len(chat.asked)
    chat.answer = "deny"
    assert "denied" in chat.use("type", target=chat.ref(""), text="rana@example.com")
    assert len(chat.asked) == asked + 1 and "your own address" in chat.asked[-1].reason and chat.asked[-1].assessment.once
    chat.use("look", window="mail")                                             # not asked for in a letter
    outlook.items[1] = [("edit", "To"), ("edit", "Message"), ("button", "Send")]
    chat.answer = "allow_session"
    chat.use("look", window="mail")
    asked = len(chat.asked)
    assert "That is for the user" not in chat.use("type", target=chat.ref("To"), text="rana@example.com") and len(chat.asked) == asked


def test_an_app_that_draws_itself_anew_all_the_time_is_still(outlook, chat):  # noqa: F811
    read, n = outlook.read, iter(range(10_000))
    outlook.read = lambda w, everything=False: [dataclasses.replace(i, key=next(n)) for i in read(w, everything)]
    outlook.items[7] = [("button", "Bold"), ("button", "Blue")]
    chat.use("look", window="outlook")
    out = chat.use("click", target=chat.ref("Bold"))
    assert "Nothing on the screen has changed" in out and "still changing" not in out
    assert f"[{chat.ref('Blue')}]" in out                                       # with the refs that work now
    assert "same as at your last look" in (chat.use("look", window="outlook"), chat.use("look", window="outlook"))[1]
