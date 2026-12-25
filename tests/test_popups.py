"""Every desktop popup must show all of its buttons, at its first size and at its smallest."""

from __future__ import annotations

import asyncio
import gc
import threading
import weakref
from types import SimpleNamespace

import pytest

from swarm.cli import popup
from swarm.hub import Hub
from swarm.net.node import GreetOffer, InboundOffer, OutboundDecision, OutboundPrompt, ReplyDraft
from swarm.security.permissions import PermissionRequest, assess_tool

tk = pytest.importorskip("tkinter")
LONG = "How should we split the events table? " * 60


def _permission(tmp_path, command):
    args = {"command": command}
    assessment = assess_tool("bash", args, tmp_path)
    return PermissionRequest(req_id="r1", tool="bash", args=args, assessment=assessment, reason="needs approval")


DIALOGS = {
    "outbound": (lambda t: popup._dialog_outbound(OutboundPrompt(req_id="r1", to="@walid", question=LONG, tags=["db"],
                                                              redactions=["api key"])),
                 {"Cancel", "Confirm & Send to Swax Network"}),
    "inbound": (lambda t: popup._dialog_inbound(InboundOffer(req_id="r1", sender="@omar", sender_role="dev", sender_bio="", tags=["db"],
                                                           question=LONG, direct=True, encrypted=True)),
                {"Decline", "Send My Answer", "Draft Without My Files", "Draft, Reading My Project"}),
    "reply": (lambda t: popup._dialog_reply(ReplyDraft(req_id="r1", sender="@omar", tags=[], question=LONG, draft_answer=LONG,
                                                         files_read=["src/a.py"] * 9)),
              {"Cancel (Do Not Send)", "Approve & Send (E2EE)"}),
    "greet": (lambda t: popup._dialog_greet(GreetOffer(req_id="r1", sender="@omar", sender_handle="omar", sender_role="dev", sender_tags=[],
                                                     sender_bio="", sender_model_family="", intro=LONG)),
              {"Block", "Decline", "Accept Friend"}),
    "permission": (lambda t: popup._dialog_permission(_permission(t, "npm install " + "x" * 300)),
                   {"Deny", "Deny Session", "Always Ask", "Always Allow (Save)", "Allow Session", "Allow Once"}),
}


def _need_display():
    for _ in range(5):              # starting Tk fails now and then while its files are being read
        if popup._can_use_tk():
            return
    pytest.skip("no display")


def _hidden_buttons(root):
    """Buttons that are not drawn at their full size inside the window."""
    root.update()
    hidden, found, todo = [], set(), [root]
    while todo:                     # not a function that calls itself: that would keep the window for the garbage
        w = todo.pop()              # collector, and Tk ends the program when that runs in another thread
        todo += w.winfo_children()
        if isinstance(w, tk.Button):
            found.add(w["text"])
            x, y = w.winfo_rootx() - root.winfo_rootx(), w.winfo_rooty() - root.winfo_rooty()
            if (not w.winfo_ismapped() or w.winfo_height() < w.winfo_reqheight() or w.winfo_width() < w.winfo_reqwidth()
                    or x < 0 or y < 0 or x + w.winfo_width() > root.winfo_width() or y + w.winfo_height() > root.winfo_height()):
                hidden.append(w["text"])
    return hidden, found


@pytest.mark.parametrize("name", DIALOGS)
def test_popup_shows_all_its_buttons(name, tmp_path, monkeypatch):
    _need_display()
    monkeypatch.setattr(popup, "_beep", lambda: None)
    seen = {}

    def look(root, n=0):
        try:
            seen["first"], seen["found"] = _hidden_buttons(root)
            root.geometry("{}x{}".format(*root.minsize()))
            seen["smallest"], _ = _hidden_buttons(root)
        finally:
            root.destroy()
    monkeypatch.setattr(tk.Misc, "mainloop", look)
    show, buttons = DIALOGS[name]
    for attempt in range(5):
        try:
            show(tmp_path)
            break
        except tk.TclError as exc:
            if "usable" not in str(exc) and "read file" not in str(exc) or attempt == 4:
                raise
    assert seen == {"first": [], "smallest": [], "found": buttons}


def test_popup_that_cannot_open_asks_in_the_chat_instead(monkeypatch):
    async def scenario():
        handler = popup.DesktopConfirmHandler(Hub(), allow_gui=False)
        handler._gui_ok = True

        async def in_chat(prompt):
            return OutboundDecision(True, prompt.question)
        handler.fallback.confirm_outbound = in_chat

        def broken(prompt):
            raise RuntimeError("no window")
        monkeypatch.setattr(popup, "_dialog_outbound", broken)
        return await handler.confirm_outbound(OutboundPrompt(req_id="r1", to="@walid", question="hi", tags=[]))
    assert asyncio.run(scenario()).question == "hi"


@pytest.mark.parametrize("breaks", ["", "filling", "showing", "keeping"])
@pytest.mark.parametrize("name", DIALOGS)
def test_a_window_is_closed_and_freed_by_its_own_thread(name, breaks, tmp_path, monkeypatch):
    """Tk ends the whole program when the last of a window is freed by another thread than the one that made it."""
    _need_display()
    monkeypatch.setattr(popup, "_beep", lambda: None)
    made, freed, closed, kept = [], [], [], []
    make = popup._make_window

    def watched(*args):
        module, root = make(*args)
        made.append(threading.get_ident())
        weakref.finalize(root, lambda: freed.append(threading.get_ident()))
        root.tk.createcommand("gone", lambda: closed.append(1))
        root.tk.eval('bind . <Destroy> {if {"%W" eq "."} gone}')
        return module, root

    def fail(*args):
        raise tk.TclError("made to fail")

    def loop(root, n=0):
        if breaks == "showing":
            fail()
        if breaks == "keeping":
            kept_by_itself = [root]
            kept_by_itself.append(kept_by_itself)
        root.destroy()
    monkeypatch.setattr(popup, "_make_window", watched)
    monkeypatch.setattr(tk.Misc, "mainloop", loop)
    if breaks == "filling":
        monkeypatch.setattr(popup, "_fit", fail)

    async def scenario():
        async def in_chat(item):
            return "asked in the chat"
        handler = SimpleNamespace(_gui_ok=True, _lock=asyncio.Lock())
        return await popup._ask(handler, lambda t: DIALOGS[name][0](t), tmp_path, in_chat)
    gc.collect()
    gc.disable()
    try:
        answer = asyncio.run(scenario())
        assert made and made[0] != threading.get_ident()
        assert freed == made and closed == [1] * len(made)
        assert (answer == "asked in the chat") == (breaks in ("filling", "showing"))
    finally:
        gc.enable()


PRESSES = [
    ("outbound", "Cancel", lambda r: not r.approved),
    ("outbound", "Confirm & Send to Swax Network", lambda r: r.approved and r.question == LONG.strip()),
    ("inbound", "Decline", lambda r: r.action == "decline"),
    ("inbound", "Send My Answer", lambda r: r.action == "manual" and r.manual_answer == "typed by hand"),
    ("inbound", "Draft Without My Files", lambda r: r.action == "draft" and not r.files),
    ("inbound", "Draft, Reading My Project", lambda r: r.action == "draft" and r.files),
    ("reply", "Cancel (Do Not Send)", lambda r: not r.approved),
    ("reply", "Approve & Send (E2EE)", lambda r: r.approved and r.answer == LONG.strip()),
    ("greet", "Block", lambda r: r.block and not r.accepted),
    ("greet", "Decline", lambda r: not r.accepted and not r.block),
    ("greet", "Accept Friend", lambda r: r.accepted),
    ("permission", "Deny", lambda r: r.action == "deny"),
    ("permission", "Deny Session", lambda r: r.action == "deny_session"),
    ("permission", "Always Ask", lambda r: r.action == "always_ask"),
    ("permission", "Always Allow (Save)", lambda r: r.action == "allow_always"),
    ("permission", "Allow Session", lambda r: r.action == "allow_session"),
    ("permission", "Allow Once", lambda r: r.action == "allow_once"),
]


@pytest.mark.parametrize("name,button,right", PRESSES, ids=[f"{n}-{b}" for n, b, _ in PRESSES])
def test_a_click_on_each_button_does_what_it_says(name, button, right, tmp_path, monkeypatch):
    """The click goes through Tk's own mouse handling: pointer in, button down, button up."""
    _need_display()
    monkeypatch.setattr(popup, "_beep", lambda: None)

    def click(root, n=0):
        root.update()
        todo, found = [root], None
        while todo:
            w = todo.pop()
            todo += w.winfo_children()
            if isinstance(w, tk.Button) and w["text"] == button:
                found = w
            if button == "Send My Answer" and isinstance(w, tk.Text) and w["state"] == "normal":
                w.insert("1.0", "typed by hand")
        for event in ("<Enter>", "<ButtonPress-1>", "<ButtonRelease-1>"):
            found.event_generate(event, x=5, y=5)
        try:
            open_still = bool(root.winfo_exists())
        except tk.TclError:
            open_still = False
        if open_still:
            root.destroy()
            pytest.fail(f"{button!r} did not close the window")
    monkeypatch.setattr(tk.Misc, "mainloop", click)
    for attempt in range(5):
        try:
            result = DIALOGS[name][0](tmp_path)
            break
        except tk.TclError as exc:
            if "usable" not in str(exc) and "read file" not in str(exc) or attempt == 4:
                raise
    assert right(result), result
