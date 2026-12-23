"""Every desktop popup must show all of its buttons, at its first size and at its smallest."""

from __future__ import annotations

import asyncio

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
                {"Decline", "Send My Answer", "Let My Swax Draft (Sandboxed)"}),
    "reply": (lambda t: popup._dialog_reply(ReplyDraft(req_id="r1", sender="@omar", tags=[], question=LONG, draft_answer=LONG)),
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
    hidden, found = [], set()

    def walk(widget):
        for w in widget.winfo_children():
            if isinstance(w, tk.Button):
                found.add(w["text"])
                x, y = w.winfo_rootx() - root.winfo_rootx(), w.winfo_rooty() - root.winfo_rooty()
                if (not w.winfo_ismapped() or w.winfo_height() < w.winfo_reqheight() or w.winfo_width() < w.winfo_reqwidth()
                        or x < 0 or y < 0 or x + w.winfo_width() > root.winfo_width() or y + w.winfo_height() > root.winfo_height()):
                    hidden.append(w["text"])
            walk(w)
    walk(root)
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
            if "usable" not in str(exc) or attempt == 4:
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
