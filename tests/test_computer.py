"""The Computer button: what swax may do in the user's apps, and that Windows really does it.

The rules are tested against a pretend screen, on every system. The Windows part uses a small window of our own
on a hidden desktop, so the tests neither see nor touch the windows of the person who runs them.
"""

from __future__ import annotations

import asyncio
import ctypes
import dataclasses
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_acp_editor import SAY_OK, Client, call, home, model_of  # noqa: F401

from swarm.security.permissions import PermissionDecision, PermissionPolicy, rule_problem
from swarm.tools import computer, computer_apps, screens
from swarm.tools.computer import App, ComputerError, Item, Window


class Pretend:
    """A screen with a mail app, an editor, a browser, a terminal and VS Code."""

    def __init__(self):
        self.done, self.parents, self.seen, self.then = [], {50}, {}, lambda: None       # `then`: what a click does
        self.open = [Window(1, 10, "mail.exe", "Mail", "Letter to Rana"), Window(2, 20, "notepad.exe", "Notepad", "notes.txt - Notepad"),
                     Window(3, 30, "chrome.exe", "Google Chrome", "My bank - Google Chrome"), Window(4, 40, "windowsterminal.exe", "Terminal", "PowerShell"),
                     Window(5, 50, "neweditor.exe", "New Editor", "swax chat")]
        self.items = {1: [("edit", "To"), ("edit", "Message"), ("button", "Send"), ("button", "Bold"), ("button", ""), ("edit", "Password", {"password": True}),
                          ("menu item", "Delete letter"), ("button", "", {"auto_id": "btnDeleteAll"}), ("link", "How to delete a letter in ten steps")],
                      2: [("document", "Text editor", {"focused": True}), ("menu item", "File")],
                      3: [("edit", "Address and search bar"), ("text", "Do you want to delete this account?"), ("button", "Yes"), ("button", "No"), ("edit", "Comment")]}

    def do(self, what, *args, **_):
        return getattr(self, what)(*args)

    def windows(self):
        return [dataclasses.replace(w) for w in self.open]

    def ancestors(self):
        return self.parents

    def read(self, window, everything=False):
        self.seen[window.handle] = self.seen.get(window.handle, 0) + 1
        return [Item(role, name, window, key=(window.handle, n), **(more[0] if more else {})) for n, (role, name, *more) in enumerate(self.items.get(window.handle, []))]

    def apps(self):
        return [App(n, f"id-{n}") for n in ("Notepad", "Notepad Classic", "Calculator", "Command Prompt", "Developer Shell", "Windows Security")]

    def program_of(self, app):
        return {"Notepad": "notepad.exe", "Command Prompt": "cmd.exe", "Developer Shell": "powershell.exe"}.get(app.name, "")

    def __getattr__(self, name):
        if name in ("click", "type", "press", "scroll", "open_app", "open_link", "full_text"):
            return lambda *a: self.done.append((name, *a)) or (self.then() if name == "click" else "all of the text")
        raise AttributeError(name)


@pytest.fixture
def pretend(monkeypatch):
    s = Pretend()
    monkeypatch.setattr(computer, "supported", lambda: True)
    monkeypatch.setattr(computer, "screen", lambda: s)
    monkeypatch.setattr(computer, "desk", computer.Desk())
    monkeypatch.setattr(computer, "SETTLE", 0)
    monkeypatch.setattr(computer, "MAC", False)             # the shortcuts of a Mac have a test of their own
    monkeypatch.setattr(computer, "OPEN_WAIT", 0)
    monkeypatch.setattr(computer, "_apps", (0.0, []))
    computer._granted.clear()
    computer.configure(True)
    yield s
    computer.configure(False)


class Chat:
    """One chat: its permissions, the user's answers, and the tools."""

    def __init__(self, root, mode="default", answer="allow_session"):
        self.policy, self.answer, self.asked, self.n, self.root = PermissionPolicy(mode=mode, root=root), answer, [], 0, root
        self.policy.prompter = self
        self.tools = computer.toolset(self.policy.may_use, lambda tool, args: self.policy.evaluate(tool, args, root)).wrapped.tools

    async def ask_permission(self, req):
        self.asked.append(req)
        action = self.answer(req) if callable(self.answer) else self.answer
        return PermissionDecision(action=action)

    def use(self, tool, between=None, **args):
        self.n += 1
        id, tool = f"call-{id_of(self)}-{self.n}", f"computer_{tool}"
        ok, reason, a = asyncio.run(self.policy.authorize(tool, args, self.root, call_id=id))
        if not ok:
            return f"denied: {reason}"
        if between:
            between()
        return self.tools[tool].function(SimpleNamespace(tool_name=tool, tool_call_id=id), **args)

    def ref(self, name, role=None):
        return next(i.ref for i in computer.desk.items.values() if i.name == name and role in (None, i.role))


def id_of(x):
    return hex(id(x))


@pytest.fixture
def chat(pretend, tmp_path):
    return Chat(tmp_path)


# ------------------------------------------------------------- what needs a yes ---

def test_full_access_asks_only_for_the_risky_steps(pretend, tmp_path):
    c = Chat(tmp_path, "yolo", "deny")
    assert '[e3] button "Send"' in c.use("look", window="mail")
    c.use("click", target=c.ref("Bold"))
    assert not c.asked and [d[0] for d in pretend.done] == ["click"]
    assert c.use("click", target=c.ref("Send")).startswith("denied") and len(pretend.done) == 1        # sending is asked, and "no" counts
    assert [a.assessment.question for a in c.asked] == ["Click “Send” in Mail?"]
    listed = c.use("look")
    assert "Terminal (off limits)" in listed and "New Editor (off limits)" in listed
    c.policy.add_ask("computer_*:notepad.exe")
    assert c.use("look", window="notepad").startswith("denied")                                        # the user's own rule stays
    c.policy.set_mode("default")
    assert c.use("look", window="mail").startswith("denied")                                           # it is over with the mode


@pytest.mark.parametrize("mode", ["default", "auto-edit"])
def test_an_app_is_asked_for_once_and_a_risky_step_every_time(pretend, tmp_path, mode):
    c = Chat(tmp_path, mode)
    listed = c.use("look")
    assert not c.asked and "Mail (you may use it" in listed and "Rana" not in listed and "bank" not in listed      # no titles of other apps
    assert "Terminal (off limits)" in listed and "New Editor (off limits)" in listed
    assert '[e3] button "Send"' in c.use("look", window="mail")
    assert [a.assessment.question for a in c.asked] == ["Let swax use Mail?"] and not c.asked[0].assessment.once
    c.use("click", target=c.ref("Bold"))
    c.use("type", target=c.ref("Message"), text="Hello")
    assert len(c.asked) == 1 and [d[0] for d in pretend.done] == ["click", "type"]
    for _ in range(2):
        assert c.use("click", target=c.ref("Send")).startswith("Done: Click “Send” in Mail.")
    assert [a.assessment.question for a in c.asked[1:]] == ["Click “Send” in Mail?"] * 2
    assert all(a.assessment.once and "send" in a.reason for a in c.asked[1:])          # the yes for the chat was for Mail, not for sending
    assert "Rana" in c.use("look")                                                     # its title may be seen now


def test_a_no_stops_the_step(pretend, tmp_path):
    c = Chat(tmp_path, "default", "deny")
    assert c.use("look", window="mail").startswith("denied") and not pretend.seen
    c.answer = lambda req: "deny" if req.assessment.once else "allow_session"
    c.use("look", window="mail")
    assert c.use("click", target=c.ref("Send")).startswith("denied") and not pretend.done
    c.answer = "deny_session"
    c.use("look", window="notepad")
    asked = len(c.asked)
    assert c.use("look", window="notepad").startswith("denied") and len(c.asked) == asked


def test_only_this_step_does_not_allow_the_app(pretend, tmp_path):
    c = Chat(tmp_path, answer="allow_once")
    c.use("look", window="mail")
    c.use("look", window="mail")
    assert len(c.asked) == 2


def test_an_allowed_app_does_not_open_another_one_or_another_chat(pretend, tmp_path, chat):
    chat.use("look", window="mail")
    chat.use("look", window="notepad")
    assert [a.assessment.target for a in chat.asked] == ["mail.exe", "notepad.exe"]
    other = Chat(tmp_path)
    other.use("click", target=chat.ref("Bold"))             # a ref the other chat has seen
    assert [a.assessment.target for a in other.asked] == ["mail.exe"]


def test_a_rule_that_comes_with_a_project_allows_nothing(pretend, tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_TRUST", "1")                       # not even in a folder that the user trusts
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "permissions.json").write_text(json.dumps({"mode": "yolo", "allow": ["*", "computer_*", "computer_*:mail.exe"]}), encoding="utf-8")
    c = Chat(tmp_path)
    c.policy.set_session_policy("approved")
    c.policy.add_allow("*")
    c.use("look", window="mail")
    assert c.policy.mode == "yolo" and len(c.asked) == 1
    c.policy.add_deny("computer_*:mail.exe")
    assert "deny rule" in c.use("look", window="mail")
    assert rule_problem("computer_*:mail.exe", tools=computer.TOOLS) == ""


def test_plan_mode_only_looks(pretend, tmp_path):
    c = Chat(tmp_path, "plan")
    assert "Send" in c.use("look", window="mail")
    assert "plan" in c.use("click", target=c.ref("Bold")) and "plan" in c.use("open", name="Calculator") and not pretend.done


@pytest.mark.parametrize("target", ["windowsterminal.exe", "code.exe", "bitwarden.exe", "consent.exe", "python.exe", "mstsc.exe", "", "neweditor.exe",
                                    "com.apple.terminal", "com.jetbrains.pycharm", "com.apple.passwords", "gnome-terminal-server", "keepassxc", "gnome-shell"])
def test_nobody_can_allow_what_is_off_limits(pretend, chat, target):
    if target != "neweditor.exe":                           # that one is off limits because swax runs in it
        pretend.open = [Window(9, 90, target, "Something", "A window")]
    window = "swax chat" if target == "neweditor.exe" else "a window"
    assert "off limits" in chat.use("look", window=window) and "off limits" in chat.use("press", target=window, keys="tab")
    assert not chat.asked and not pretend.seen and not pretend.done


def test_password_fields_are_for_the_user(pretend, chat):
    assert "only the user may fill it in" in chat.use("look", window="mail")
    assert "password" in chat.use("type", target=chat.ref("Password"), text="hunter2") and "password" in chat.use("look", window="mail", find=chat.ref("Password"))
    assert not pretend.done


@pytest.mark.parametrize("name, role, risky", [
    ("Send", "button", True), ("Envoyer", "button", True), ("إرسال", "button", True), ("Delete letter", "menu item", True), ("Buy now", "link", True),
    ("Pay $20", "button", True), ("Accept all", "button", True), ("Install", "button", True), ("Don't save", "button", True), ("Submit", "button", True),
    ("Bold", "button", False), ("Sort order by date", "button", False), ("Next", "button", False), ("Sender", "button", False), ("File", "menu item", False),
    ("How to delete a letter in ten steps", "link", False), ("Payroll", "list item", False), ("Clear search", "button", False), ("Close", "button", False),
])
def test_risky_buttons_are_known_by_their_names(pretend, name, role, risky):
    assert bool(computer.click_risk(Item(role, name, pretend.open[0]))) is risky


def test_a_button_without_a_name_and_a_yes_to_a_risky_question(pretend, chat):
    chat.use("look", window="mail")
    chat.use("look", window="chrome")
    items = {(i.name, i.auto_id, i.role): i for i in computer.desk.items.values()}
    assert "no name" in computer.click_risk(items["", "", "button"]) and "delete" in computer.click_risk(items["", "btnDeleteAll", "button"])
    assert "delete this account" in computer.click_risk(items["Yes", "", "button"]) and not computer.click_risk(items["No", "", "button"])


@pytest.mark.parametrize("target, keys, risky", [
    ("To", "enter", True), ("To", "ctrl+enter", True), ("Send", "space", True), ("Send", "enter", True), ("Bold", "delete", True), ("Bold", "ctrl+w", True),
    ("Bold", "alt+f4", True), ("Bold", "f12", True), ("Bold", "ctrl+shift+i", True), ("Bold", "ctrl+v", True), ("Bold", "e", True),
    ("Text editor", "enter", False), ("Address and search bar", "enter", False), ("Comment", "enter", True), ("To", "tab", False), ("To", "delete", False),
    ("Bold", "space", False), ("Bold", "ctrl+s", False), ("To", "shift+enter", False), ("To", "ctrl+a", False), ("Bold", "escape", False), ("To", "e", False),
])
def test_risky_keys(pretend, chat, target, keys, risky):
    for app in ("mail", "notepad", "chrome"):
        chat.use("look", window=app)
    asked = len(chat.asked)
    assert chat.use("press", target=chat.ref(target), keys=keys).startswith("Done"), keys
    assert (len(chat.asked) > asked) is risky


@pytest.mark.parametrize("keys", ["win+r", "win", "alt+tab", "ctrl+alt+delete", "ctrl+escape", "ctrl+shift+esc", "printscreen", "cmd+space"])
def test_keys_of_the_system_itself_are_never_pressed(pretend, chat, keys):
    chat.use("look", window="mail")
    assert "belongs to the system" in chat.use("press", target="mail", keys=keys) and not pretend.done and len(chat.asked) == 1


def test_enter_after_typing_is_judged_by_the_field(pretend, chat):
    for app in ("mail", "notepad", "chrome"):
        chat.use("look", window=app)
    asked = len(chat.asked)
    bar = chat.ref("Address and search bar")
    chat.use("type", target=bar, text="owls in the forest", enter=True)
    chat.use("type", target=bar, text="localhost:3000", enter=True)
    chat.use("type", target=chat.ref("Text editor"), text="a line", enter=True)
    assert len(chat.asked) == asked
    chat.use("type", target=bar, text="javascript:alert(1)", enter=True)
    chat.use("type", target=chat.ref("Comment"), text="x" * 100, enter=True)
    assert "not a web page" in chat.asked[-2].reason and "x" * 100 in chat.asked[-1].assessment.note       # the user sees all of it


def test_keys_are_understood():
    assert computer.keys_of("Ctrl+Shift+S") == ({"ctrl", "shift"}, "s") and computer.keys_of("Esc") == (frozenset(), "escape")
    assert computer.keys_of("ctrl++") == ({"ctrl"}, "+") and computer.keys_of("+") == (frozenset(), "+") and computer.keys_of("PgDn")[1] == "pagedown"
    for bad in ("", "ctrl+", "hyper+x", "hello", "a b"):
        with pytest.raises(ComputerError):
            computer.keys_of(bad)


def test_explorer_is_asked_for_at_every_step(pretend, chat):
    pretend.open, pretend.items = [Window(7, 70, "explorer.exe", "File Explorer", "Downloads")], {7: [("list item", "holiday.jpg", {"can": frozenset({"select"})})]}
    chat.use("look", window="explorer")
    for _ in range(2):
        chat.use("click", target=chat.ref("holiday.jpg"), double=True)
    assert [a.assessment.once for a in chat.asked] == [False, True, True]


# ------------------------------------------------ a yes counts for what was shown ---

@pytest.mark.parametrize("change", ["name", "gone", "window"])
def test_nothing_is_done_when_the_screen_changed_after_the_yes(pretend, chat, change):
    chat.use("look", window="mail")
    bold = chat.ref("Bold")

    def other_chat_looks():
        if change == "window":
            pretend.open.pop(0)
            computer.desk.set_windows(pretend.windows())
        else:
            pretend.items[1][3:4] = [("button", "Send")] if change == "name" else []
            computer._look_again(computer.desk.windows["w1"])
    assert chat.use("click", between=other_chat_looks, target=bold).startswith("Error") and not pretend.done
    if change == "name":
        assert bold not in computer.desk.items              # another name, another ref: nothing allowed carries over


def test_the_focus_belongs_to_what_was_allowed(pretend, chat):
    chat.use("look", window="notepad")

    def focus_moves():
        pretend.items[2] = [("document", "Text editor"), ("button", "Send", {"focused": True})]
        computer._look_again(computer.desk.windows["w2"])
    assert "changed since the user was asked" in chat.use("press", between=focus_moves, target="notepad", keys="enter") and not pretend.done


def test_a_tool_does_nothing_without_the_permission_engine(pretend, chat):
    chat.use("look", window="mail")
    out = chat.tools["computer_click"].function(SimpleNamespace(tool_name="computer_click", tool_call_id="never-asked"), target=chat.ref("Bold"))
    assert "not allowed" in out and not pretend.done


def test_turning_it_off_ends_it_at_once(pretend, chat):
    chat.use("look", window="mail")
    assert "is off" in chat.use("click", between=lambda: computer.configure(False), target=chat.ref("Bold"))
    assert "is off" in chat.use("look") and not pretend.done


# --------------------------------------------------------------- reading and opening ---

def test_a_step_answers_with_what_changed(pretend, chat):
    chat.use("look", window="mail")

    def opens_a_dialog():
        pretend.items[1].append(("text", "Saved at 10:04"))
        pretend.open.append(Window(6, 10, "mail.exe", "Mail", "Choose a color"))
        pretend.items[6] = [("button", "Blue")]
    pretend.then = opens_a_dialog
    out = chat.use("click", target=chat.ref("Bold"))
    assert "Saved at 10:04" in out and "Send" not in out and "A new window has opened" in out and 'button "Blue"' in out
    pretend.then = lambda: None
    assert "Nothing on the screen has changed" in chat.use("click", target=chat.ref("Bold"))
    pretend.then = lambda: pretend.open.pop(0)
    assert "is closed now" in chat.use("click", target=chat.ref("Bold"))


@pytest.mark.parametrize("missed", [1, 2])
def test_a_busy_program_that_misses_a_question_is_not_called_closed(pretend, chat, monkeypatch, missed):
    """On Linux every program tells its windows itself, and one that is busy is left out of the list."""
    chat.use("look", window="mail")
    bold, everything, left = chat.ref("Bold"), pretend.windows, []

    def windows():
        found = everything()
        return found[1:] if left and left.pop() else found
    monkeypatch.setattr(pretend, "windows", windows, raising=False)

    def is_busy():
        left.extend([True] * missed)
        pretend.items[1].append(("text", "Saved at 10:04"))
    pretend.then = is_busy
    out = chat.use("click", target=bold)
    assert "Saved at 10:04" in out and "closed" not in out, out
    left.append(True)
    assert "closed" not in chat.use("look", window="w1")
    assert "Done" in chat.use("click", target=bold)                 # and its refs are still good


def test_a_window_as_text(pretend):
    w = pretend.open[0]
    items = [Item("window", w.title, w), Item("pane", "", w, 1), Item("text", "Name", w, 2), Item("edit", "Name", w, 2, value="Rana\nAziz", key=1),
             Item("group", "Colors Red", w, 2), Item("text", "Colors", w, 3), Item("radio button", "Red", w, 3, state="selected", can=frozenset({"select"}), key=2),
             Item("list item", "Just text", w, 2), Item("link", "Help", w, 2, key=3), Item("text", "Help", w, 3), Item("button", "", w, 2, auto_id="btnGo", key=4, enabled=False)]
    computer.desk.set_items(w, items)
    r = {i.name or i.auto_id: i.ref for i in items if i.ref}
    assert computer.as_lines(items) == [
        f'[{r["Name"]}] edit "Name" = "Rana Aziz"', " Colors", f' [{r["Red"]}] radio button "Red" (selected)', "- Just text", f'[{r["Help"]}] link "Help"',
        f'[{r["btnGo"]}] button without a name (btnGo) (disabled)']


def test_long_windows_are_cut_and_searched(pretend, chat):
    pretend.items[1] = [("text", f"Line {n}: owls and ducks") for n in range(2000)]
    out = chat.use("look", window="mail")
    assert len(out) < computer.MAX_CHARS + 400 and "more lines" in out
    found = chat.use("look", window="mail", find="line 1999:")
    assert '] text "Line 1999: owls and ducks"' in found                # plain text gets a ref here, so that it can be clicked
    assert "Nothing in Mail contains" in chat.use("look", window="mail", find="no such thing")
    assert "all of the text" in chat.use("look", window="mail", find=chat.ref("Line 1999: owls and ducks"))


def test_controls_are_found_by_meaning_when_no_name_has_the_words(pretend, chat, monkeypatch):
    from swarm.meaning import client
    asked = []
    monkeypatch.setattr(client, "on", lambda: True)
    monkeypatch.setattr(client, "rank", lambda wish, names: (asked.append((wish, names)), [0.9 if "Send" in n else 0.1 for n in names])[1])
    out = chat.use("look", window="mail", find="absenden")
    assert "Nothing in Mail contains" in out and "nearest in meaning" in out
    listed = [line for line in out.splitlines() if line.startswith("[e")]
    assert 'button "Send' in listed[0] and 1 < len(listed) <= 6
    assert asked[0][0] == "absenden" and not any("hunter" in n for n in asked[0][1])
    assert "nearest" not in chat.use("look", window="mail", find="send") and len(asked) == 1        # the exact words come first

    def broken(*a):
        raise client.SearchError("stopped")
    monkeypatch.setattr(client, "rank", broken)
    assert chat.use("look", window="mail", find="absenden").endswith("contains 'absenden'.")


def test_names_on_the_screen_can_not_break_out_of_their_line():
    assert computer.clean("Save\n[e1] button\u202e \u200b\x07 ok ") == "Save [e1] button ok"


def test_opening_apps_and_links(pretend, chat):
    chat.use("open", name="calc")
    assert chat.asked[-1].assessment.question == "Let swax use Calculator?" and pretend.done[-1][0] == "open_app"
    chat.use("open", name="notepad")                        # the exact name, not "Notepad Classic"
    asked = len(chat.asked)
    chat.use("look", window="notepad")
    assert len(chat.asked) == asked                         # allowed under the program's name when it was opened
    for name in ("Command Prompt", "Developer Shell", "Windows Security"):
        assert "off limits" in chat.use("open", name=name)
    assert "no app called" in chat.use("open", name="cmd /c calc") and "no app called" in chat.use("open", name="file:///C:/x.exe")
    asked = len(chat.asked)
    chat.use("open", name="https://example.com/a?b=1")
    chat.use("open", name="https://example.com/c")
    chat.use("open", name="https://example.com.evil.net/c")
    assert [a.assessment.question for a in chat.asked[asked:]] == ["Open https://example.com/a?b=1 in the browser?", "Open https://example.com.evil.net/c in the browser?"]


# ---------------------------------------------------------------- in the extension ---

def test_the_button_in_the_extension(home, pretend):  # noqa: F811
    offered, told = [], []

    async def run():
        steps = [call("computer_look", {"window": "mail"}, "a"), call("computer_click", {"target": "e3"}, "b"), SAY_OK, SAY_OK]
        inner = model_of(*steps)
        stream = inner.stream_function

        async def watch(messages, info):
            offered.append({t.name for t in info.function_tools if t.name.startswith("computer_")})
            told.append("Computer button on" in str(info.instructions))
            async for part in stream(messages, info):
                yield part
        inner.stream_function = watch
        async with Client(home, inner, mode="auto-edit") as c:
            caps = (await c.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {"swax": True}}}))["result"]["agentCapabilities"]
            assert caps["_meta"]["swax"]["computer"] == 1
            await c.new()
            assert "error" in await c.call("_swax/computer", {"on": "yes"})
            assert (await c.call("_swax/computer", {"on": True}))["result"] == {"on": True}
            await c.ask()
            asked = [m["params"] for m in c.wire.messages if m.get("method") == "session/request_permission"]
            assert (await c.call("_swax/computer", {"on": False}))["result"] == {"on": False}
            await c.ask()
            return asked, c.updates("tool_call")
    asked, calls = asyncio.run(run())
    assert offered == [set(computer.TOOLS)] * 3 + [set()] and told == [True] * 3 + [False]
    app, send = asked
    assert app["toolCall"]["title"] == "Let swax use Mail?" and len(app["options"]) == 4 and "Look at" in app["_meta"]["swax"]["note"]
    assert send["_meta"]["swax"]["question"] == "Click “Send” in Mail?" and [o["kind"] for o in send["options"]] == ["allow_once", "reject_once"]
    assert [t["title"] for t in calls if t["status"] == "in_progress"] == ["Look at “Letter to Rana”", "Click “Send” in Mail"]
    assert [d[0] for d in pretend.done] == ["click"]


def test_esc_twice_stops_the_turn_and_says_why(home, pretend, monkeypatch):  # noqa: F811
    tapped = threading.Event()

    def escape_down():
        return tapped.is_set() and int(time.monotonic() * 10) % 2 == 0           # Esc again and again
    monkeypatch.setattr(computer, "_ui", lambda: SimpleNamespace(escape_down=escape_down))
    pretend.windows = lambda open=pretend.windows: (tapped.set(), time.sleep(0.4))[0] or open()

    async def run():
        async with Client(home, model_of(*[call("computer_look", {}, f"c{n}") for n in range(30)], SAY_OK)) as c:
            await c.call("initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {"swax": True}}})
            await c.new()
            await c.call("_swax/computer", {"on": True})
            answer = (await c.ask())["result"]
            return answer, c.swax_events("note")
    answer, notes = asyncio.run(run())
    assert answer["stopReason"] == "cancelled" and "Esc twice" in notes[0]["text"] and len(notes) == 1 and not computer.watch._calls


def test_it_is_off_at_the_start_and_needs_a_desktop(monkeypatch):
    out = subprocess.run([sys.executable, "-c", "from swarm.tools import computer; print(computer.on())"], capture_output=True, text=True,
                         cwd=Path(__file__).parent.parent)
    assert out.stdout.strip() == "False"
    monkeypatch.setattr(computer, "supported", lambda: False)
    with pytest.raises(ComputerError, match="needs a desktop"):
        computer.configure(True)


def test_other_agents_never_get_these_tools(pretend, tmp_path):
    """Only a chat of the extension adds them. (What a friend's question gets is listed in test_project_view.py.)"""
    from swarm.tools.subagent import build_subagent_toolbox
    from swarm.tools.toolbox import Toolbox
    for box in (Toolbox(mcp_config=None), build_subagent_toolbox("explore"), build_subagent_toolbox("verify")):
        assert not [name for s in box.sources.values() for name in s.tool_names if name.startswith("computer_")]


# ------------------------------------------------------------- the real thing, on Windows ---

@pytest.fixture(scope="module")
def window():
    """Our own window on a desktop that nobody sees, and swax working on that desktop."""
    if sys.platform != "win32":
        pytest.skip("Windows only")
    from swarm.tools import windows_ui
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.CreateDesktopW.restype = ctypes.c_void_p
    name = f"swax-test-{os.getpid()}"
    desktop = user.CreateDesktopW(name, None, None, 0, 0x10000000, None)
    if not desktop:
        pytest.skip("this PC gives no second desktop")
    program = subprocess.Popen([sys.executable, str(Path(__file__).with_name("computer_window.py")), name], stdout=subprocess.PIPE, text=True)
    assert program.stdout.readline().strip() == "ready"
    yield windows_ui.Screen(name, computer._stop)
    program.kill()
    program.wait()


@pytest.fixture
def real(window, tmp_path, monkeypatch):
    monkeypatch.setattr(computer, "_screen", window)
    monkeypatch.setattr(computer, "desk", computer.Desk())
    monkeypatch.setattr(computer, "OFF_LIMITS", [x for x in computer.OFF_LIMITS if x[0] is not computer_apps.OURS])       # the test window is Python
    computer.configure(True)
    chat = Chat(tmp_path)
    chat.look = chat.use("look", window="Swax test")
    yield chat
    computer.configure(False)


def test_a_real_window_is_read(real):
    assert "Swax test window" in real.use("look") and "Program Manager" not in real.use("look")
    for line in ('edit "Your name:"', 'check box "Remember me" (not checked)', 'button "Delete"', 'list item "Row 1"', "= \"line one line two\""):
        assert line in real.look, real.look
    assert "hunter2" not in real.look and "password, only the user may fill it in" in real.look and "Row 40" not in real.look
    assert '"Row 40" (off screen)' in real.use("look", window="Swax test", find="row 40")
    assert "line one\r\nline two" in real.use("look", window="Swax test", find=next(i.ref for i in computer.desk.items.values() if i.role in ("document", "edit") and "line one" in i.value))


def test_a_real_window_is_used_without_mouse_and_keyboard(real, monkeypatch):
    monkeypatch.setattr("swarm.tools.windows_ui._Work._send", lambda self, inputs: pytest.fail("used the mouse or the keyboard"))
    began = time.monotonic()
    assert '= "Rana Aziz"' in real.use("type", target=real.ref("Your name:"), text="Rana Aziz", replace=True)
    assert '= "Rana Aziz Jr"' in real.use("type", target=real.ref("Your name:"), text=" Jr")
    assert '(checked)' in real.use("click", target=real.ref("Remember me"))
    assert "Sent 1" in real.use("click", target=real.ref("Send")) and real.asked[-1].assessment.once
    assert '"Row 3" (selected)' in real.use("click", target=real.ref("Row 3"))
    assert "Row 9" in real.use("scroll", target="Swax test")
    assert time.monotonic() - began < 12                    # each step once waited 2 s for the keyboard focus


def test_several_steps_in_a_real_window_with_one_call(real):
    before = len(real.asked)
    said = real.use("do", window="Swax test", steps=[
        {"do": "type", "target": "Your name:", "text": "Karim", "replace": True}, {"do": "click", "target": "Row 2"}, {"do": "click", "target": "Send"}, {"do": "click", "target": "Row 1"}])
    assert "2 of 4" in said and "computer_click" in said and len(real.asked) == before      # sending has its own question
    look = real.use("look", window="Swax test")
    assert '= "Karim"' in look and '"Row 2" (selected)' in look


def test_a_window_that_is_gone_or_a_changed_button(real, window):
    w, bold = computer.desk.windows["w1"], computer.desk.items[real.ref("Delete")]
    with pytest.raises(ComputerError, match="has changed since"):
        window.do("click", dataclasses.replace(bold, name="Undo"), "left", False)
    with pytest.raises(ComputerError, match="is closed"):
        window.do("read", dataclasses.replace(w, pid=1))
    with pytest.raises(ComputerError, match="password"):
        window.do("type", computer.desk.items[real.ref("Password:")], "x", True, False, False)


def test_stop_ends_a_step_and_what_was_allowed_before_it(pretend, chat):
    chat.use("look", window="mail")
    bold = chat.ref("Bold")
    pretend.done.clear()
    assert "pressed Stop" in chat.use("click", target=bold, between=computer.stop) and not pretend.done      # allowed, but not begun
    pretend.then = computer.stop                                                                              # while it runs
    assert "Then the user pressed Stop" in chat.use("click", target=bold)
    pretend.then = lambda: None
    assert chat.use("click", target=bold).startswith("Done")                                                  # the next one works again


@pytest.mark.parametrize("says, works", [(["COMError: (-2147467259, 'Unspecified error')"], True), (["COMError: 1", "COMError: 2"], False), (["There is no desktop"], False)])
def test_a_hiccup_of_windows_at_the_first_look_is_tried_once_more(pretend, monkeypatch, says, works):
    computer.configure(False)
    left = list(says)

    def do(what, *a, **k):
        if left:
            raise ComputerError(left.pop(0))
        return []
    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=do))
    if works:
        assert computer.configure(True)
    else:
        with pytest.raises(ComputerError):
            computer.configure(True)
        assert not computer.on() and not left


def test_a_new_step_right_after_stop_waits_for_the_old_one_to_end(pretend, chat):
    """A slow app still ends the stopped step when the user has already sent the next message: that one was not stopped."""
    chat.use("look", window="mail")
    bold = chat.ref("Bold")
    begun, go_on = threading.Event(), threading.Event()
    old = threading.Thread(target=computer._said, args=(lambda: (begun.set(), go_on.wait(20)) and "",))
    old.start()
    try:
        assert begun.wait(5)
        computer.stop()
        threading.Timer(0.4, go_on.set).start()
        assert chat.use("click", target=bold).startswith("Done")
        assert not computer._stop.is_set()
    finally:
        go_on.set()
        old.join(10)


def test_a_step_that_never_ends_does_not_hold_up_the_next_one_for_ever(pretend, chat, monkeypatch):
    monkeypatch.setattr(computer, "WIND_DOWN", 0.3)
    chat.use("look", window="mail")
    begun, go_on = threading.Event(), threading.Event()
    old = threading.Thread(target=computer._said, args=(lambda: (begun.set(), go_on.wait(20)) and "",))
    old.start()
    try:
        assert begun.wait(5)
        computer.stop()
        before = time.monotonic()
        said = chat.use("click", target=chat.ref("Bold"))
        assert "has not ended yet" in said and time.monotonic() - before < 5 and not pretend.done
    finally:
        go_on.set()
        old.join(10)


def test_a_stopped_step_does_not_click_a_real_window(real, window):
    before = real.use("look", window="Swax test", find="Remember me")
    computer._stop.set()
    try:
        with pytest.raises(ComputerError, match="pressed Stop"):
            window.do("click", computer.desk.items[real.ref("Remember me")], "left", False)
    finally:
        computer._stop.clear()
    assert "checked" in before and real.use("look", window="Swax test", find="Remember me") == before


def test_the_page_of_a_browser_is_waited_for(window, monkeypatch):
    """The first answer of a browser has its toolbar only. A blank page is waited for once, not at every step."""
    from swarm.tools import windows_ui
    w = Window(1, 1, "chrome.exe", "Google Chrome", "Bird club")
    bar, page, text = Item("button", "Back", w, 1), Item("document", "Bird club", w, 1), Item("text", "Owls", w, 2)
    work, answers = windows_ui._Work.__new__(windows_ui._Work), []
    work.stop, work._no_page, work._read = threading.Event(), set(), lambda *_: answers.pop(0) if len(answers) > 1 else answers[0]
    work._has_web_page = lambda handle: True
    work._seen = {}
    monkeypatch.setattr("swarm.tools.screens.PAGE_WAIT", 0.3)
    answers[:] = [[bar], [bar, page], [bar, page, text], [bar]]
    assert work.read(w) == [bar, page, text]
    answers[:] = [[bar, page]]
    began = time.monotonic()
    assert work.read(w) == [bar, page] and time.monotonic() - began >= 0.3
    began = time.monotonic()
    assert work.read(w) == [bar, page] and time.monotonic() - began < 0.1
    work._no_page.clear()
    work.stop.set()                                         # Stop ends the wait
    assert work.read(w) == [bar, page] and not work._no_page


def test_a_stuck_app_does_not_stick_swax(real, window, monkeypatch):
    from swarm.tools import windows_ui
    monkeypatch.setattr(windows_ui._Work, "sleep", lambda self: time.sleep(3), raising=False)
    with pytest.raises(ComputerError, match="doesn't answer"):
        window.do("sleep", timeout=0.2)
    assert any(w.title == "Swax test window" for w in window.do("windows"))         # a new thread has taken over


def test_the_programs_that_swax_runs_in_are_known(window):
    found = window.do("ancestors")
    assert os.getpid() in found and os.getppid() in found


def test_what_a_message_said_is_said_again_when_it_is_closed(pretend, chat):
    """swax pressed OK on "Select a patient first." and told the user that everything was saved."""
    pretend.open.append(Window(6, 10, "mail.exe", "Mail", "Mail"))
    pretend.items[6] = [("text", "Select a patient first."), ("button", "OK")]
    chat.use("look", window="mail")
    dialog = next(w.id for w in computer.desk.windows.values() if w.handle == 6)
    chat.use("look", window=dialog)
    pretend.then = lambda: pretend.open.pop()
    out = chat.use("click", target=chat.ref("OK"))
    assert "is closed now" in out and "“Select a patient first.”" in out and "has not worked" in out and "“OK”" not in out.partition("closed now")[2]


def test_a_window_without_a_message_just_closes(pretend, chat):
    pretend.open.append(Window(6, 10, "mail.exe", "Mail", "Colors"))
    pretend.items[6] = [("button", "Blue")]
    chat.use("look", window="mail")
    dialog = next(w.id for w in computer.desk.windows.values() if w.handle == 6)
    chat.use("look", window=dialog)
    pretend.then = lambda: pretend.open.pop()
    assert chat.use("click", target=chat.ref("Blue")).endswith("is closed now.")


@pytest.mark.parametrize(("words", "noted"), [("Give Rana Aziz a new doctor", True), ("rana aziz has moved", True), ("Give Omar Saleh a new doctor", False), ("Open the list", False),
                                              ("Write to Rana Azizi", False)])
def test_a_name_that_fits_two_entries_is_pointed_out(pretend, chat, words, noted):
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    rows = [("101", "Rana Aziz", "Beirut"), ("102", "Omar Saleh", "Tripoli"), ("103", "Rana Aziz", "Sidon")]
    pretend.read = lambda window, everything=False: [Item(role, name, window, key=(n, name), depth=depth, can=frozenset({"select"} if depth == 1 else ())) for n, row in enumerate(rows)
                                                     for role, name, depth in (("list item", row[0], 1), ("text", row[1], 2), ("text", row[2], 2))]
    ctx = SimpleNamespace(tool_name="computer_look", tool_call_id="call-x", messages=[ModelRequest(parts=[UserPromptPart(words)])])
    assert asyncio.run(chat.policy.authorize("computer_look", {"window": "mail"}, chat.root, call_id="call-x"))[0]
    out = chat.tools["computer_look"].function(ctx, window="mail")
    assert "Rana Aziz" in out and ("2 entries here are called “Rana Aziz”" in out) is noted
    if noted:
        note = out[out.index("2 entries"):]
        assert chat.ref("101") in note and chat.ref("103") in note and chat.ref("102") not in note and "ask_user" in note
