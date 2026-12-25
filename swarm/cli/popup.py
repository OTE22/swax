"""Desktop Total-Confirm Popups for the Swax Network (stdlib tkinter, dark theme).

Shows topmost native confirmation cards so developers can review and edit outbound
questions and inbound drafted answers even while focused in VS Code or a browser—
without interrupting prompt_toolkit in the terminal.

Falls back cleanly to QueueConfirmHandler if no GUI display is available (SSH/CI).
"""

from __future__ import annotations

import asyncio
import gc
import sys
import threading
import time
import weakref
from functools import cached_property
from typing import TYPE_CHECKING

from swarm.tools.ask import NotPossible
from swarm.net.node import (
    GreetDecision,
    GreetOffer,
    InboundDecision,
    InboundOffer,
    OutboundDecision,
    OutboundPrompt,
    QueueConfirmHandler,
    ReplyDecision,
    ReplyDraft,
)

if TYPE_CHECKING:
    from swarm.hub import Hub

# Dark card palette
BG = "#0f172a"
CARD = "#1e293b"
BORDER = "#334155"
FG = "#f8fafc"
MUTED = "#94a3b8"
ACCENT = "#38bdf8"
GREEN = "#16a34a"
GREEN_HOVER = "#15803d"
RED = "#dc2626"
AMBER = "#f59e0b"
INPUT_BG = "#0b1120"


def _beep() -> None:
    if sys.platform == "win32":
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass


def _can_use_tk() -> bool:
    if sys.platform == "darwin":        # macOS ends the whole program when a window opens outside the main
        return False                    # thread, and the main thread belongs to the prompt: ask in the chat
    for attempt in range(3):            # Tk now and then fails to read its own files on a busy PC. The answer is
        try:                            # kept for the whole session, so one bad moment must not decide it
            import tkinter as tk
            root = tk.Tk()
            try:
                root.withdraw()
            finally:
                root.destroy()
            return True
        except ImportError:
            return False
        except Exception:
            time.sleep(0.1)
    return False


_open = threading.local()       # .root: the window this thread is showing


def _show(dialog, item):
    """Show a dialog and finish with its window in this same thread. Tk ends the whole program when another thread
    frees what is left of a window, so none of it may get out, nor an error that still holds it."""
    try:
        return dialog(item)
    except Exception as exc:
        error = RuntimeError(f"{type(exc).__name__}: {exc}")
    finally:
        _let_go()
    raise error


def _let_go() -> None:
    root = _open.__dict__.pop("root", None)
    if root is None:
        return
    app, left = root.tk, weakref.ref(root)      # with `app` held here, nobody else can be the one to free it
    try:
        root.destroy()                          # still open when something broke while it was being filled
    except Exception:
        pass                                    # closed by its own button, as usual
    del root
    if left() is not None:
        gc.collect()
    del app


def _make_window(title: str, width: int = 600, height: int = 440):
    import tkinter as tk

    root = _open.root = tk.Tk()
    root.title(title)
    root.configure(bg=BG)
    root.attributes("-topmost", True)
    root.resizable(True, True)
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    x = max(20, (sw - width) // 2)
    y = max(20, (sh - height) // 2)
    root.geometry(f"{width}x{height}+{x}+{y}")
    root.minsize(460, 320)
    return tk, root


def _button_row(tk, frame):
    """The row for the buttons. Made before the rest: when space is short, tkinter cuts what was packed last."""
    row = tk.Frame(frame, bg=BG)
    row.pack(side="bottom", fill="x", pady=(10, 0))
    return row


def _fit(root) -> None:
    """Make the window, and the smallest it can be resized to, big enough for the contents at any display scaling."""
    root.update_idletasks()
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    need_w, need_h = min(root.winfo_reqwidth(), sw - 40), min(root.winfo_reqheight(), sh - 120)
    w, h = max(root.winfo_width(), need_w), max(root.winfo_height(), need_h)
    root.minsize(need_w, need_h)
    root.geometry(f"{w}x{h}+{max(20, (sw - w) // 2)}+{max(20, (sh - h) // 2)}")


def _dialog_outbound(prompt: OutboundPrompt) -> OutboundDecision:
    _beep()
    tk, root = _make_window("Swax Network · Confirm Outbound Question", 620, 440)
    result = OutboundDecision(approved=False)

    frame = tk.Frame(root, bg=BG, padx=16, pady=14)
    frame.pack(fill="both", expand=True)
    btns = _button_row(tk, frame)

    tk.Label(frame, text="Confirm Sending to Swax Network", bg=BG, fg=ACCENT,
             font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x")
    target_line = f"To: {prompt.to}"
    if prompt.tags:
        target_line += f"   ·   Tags: {', '.join(prompt.tags)}"
    tk.Label(frame, text=target_line, bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 6))

    if prompt.redactions:
        warn = "Auto-redacted before preview: " + ", ".join(prompt.redactions)
        tk.Label(frame, text=warn, bg="#451a03", fg=AMBER, font=("Segoe UI", 9, "bold"),
                 padx=8, pady=4, anchor="w").pack(fill="x", pady=(0, 8))

    tk.Label(frame, text="Review or edit the exact question that will leave your machine:",
             bg=BG, fg=FG, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(0, 4))

    box = tk.Text(frame, bg=INPUT_BG, fg=FG, insertbackground=FG, relief="flat",
                  highlightthickness=1, highlightbackground=BORDER, wrap="word",
                  font=("Consolas", 10), padx=8, pady=8, height=8)
    box.insert("1.0", prompt.question)
    box.pack(fill="both", expand=True)

    def on_send():
        nonlocal result
        result = OutboundDecision(approved=True, question=box.get("1.0", "end").strip(), tags=prompt.tags)
        root.destroy()

    def on_cancel():
        root.destroy()

    tk.Button(btns, text="Cancel", command=on_cancel, bg=CARD, fg=FG, relief="flat",
              padx=14, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(8, 0))
    tk.Button(btns, text="Confirm & Send to Swax Network", command=on_send, bg=GREEN, fg="white",
              activebackground=GREEN_HOVER, relief="flat", padx=16, pady=6,
              font=("Segoe UI", 9, "bold")).pack(side="right")

    root.protocol("WM_DELETE_WINDOW", on_cancel)
    _fit(root)
    root.mainloop()
    return result


def _dialog_inbound(offer: InboundOffer) -> InboundDecision:
    _beep()
    tk, root = _make_window(f"Swax Network · Question from {offer.sender}", 640, 480)
    result = InboundDecision(action="decline")

    frame = tk.Frame(root, bg=BG, padx=16, pady=14)
    frame.pack(fill="both", expand=True)
    btns = _button_row(tk, frame)

    badge = f"Incoming Swax Question from {offer.sender}"
    if offer.encrypted:
        badge += "  [E2EE]"
    tk.Label(frame, text=badge, bg=BG, fg=ACCENT, font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x")

    meta = f"Tags: {', '.join(offer.tags) if offer.tags else 'general'}   ·   You check every answer before it is sent"
    tk.Label(frame, text=meta, bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 8))

    qbox = tk.Text(frame, bg=CARD, fg=FG, relief="flat", highlightthickness=1, highlightbackground=BORDER,
                   wrap="word", font=("Consolas", 10), padx=8, pady=8, height=10)
    qbox.insert("1.0", offer.question)
    qbox.configure(state="disabled")
    qbox.pack(fill="both", expand=True)

    tk.Label(frame, text="Optional: type your own answer directly below and click 'Send My Answer':",
             bg=BG, fg=MUTED, font=("Segoe UI", 8), anchor="w").pack(fill="x", pady=(8, 2))
    manual_box = tk.Text(frame, bg=INPUT_BG, fg=FG, insertbackground=FG, relief="flat",
                         highlightthickness=1, highlightbackground=BORDER, wrap="word",
                         font=("Consolas", 9), padx=8, pady=6, height=4)
    manual_box.pack(fill="x")

    save_var = tk.BooleanVar(value=False)
    tk.Checkbutton(frame, text="Save manual answer to ~/.swax/shared_skills", variable=save_var,
                   bg=BG, fg=MUTED, selectcolor=CARD, activebackground=BG, activeforeground=FG,
                   font=("Segoe UI", 8)).pack(anchor="w", pady=(4, 0))

    def on_draft():
        nonlocal result
        result = InboundDecision(action="draft")
        root.destroy()

    def on_draft_files():
        nonlocal result
        result = InboundDecision(action="draft", files=True)
        root.destroy()

    def on_manual():
        nonlocal result
        text = manual_box.get("1.0", "end").strip()
        if not text:
            return
        result = InboundDecision(action="manual", manual_answer=text, save_skill=bool(save_var.get()))
        root.destroy()

    def on_decline():
        root.destroy()

    tk.Button(btns, text="Decline", command=on_decline, bg=RED, fg="white", relief="flat",
              padx=12, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(8, 0))
    tk.Button(btns, text="Send My Answer", command=on_manual, bg=CARD, fg=FG, relief="flat",
              padx=12, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(8, 0))
    tk.Button(btns, text="Draft, Reading My Project", command=on_draft_files, bg=CARD, fg=FG, relief="flat",
              padx=12, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(8, 0))
    tk.Button(btns, text="Draft Without My Files", command=on_draft, bg=GREEN, fg="white",
              activebackground=GREEN_HOVER, relief="flat", padx=14, pady=6,
              font=("Segoe UI", 9, "bold")).pack(side="right")

    root.protocol("WM_DELETE_WINDOW", on_decline)
    _fit(root)
    root.mainloop()
    return result


def _dialog_reply(draft: ReplyDraft) -> ReplyDecision:
    _beep()
    tk, root = _make_window(f"Swax Network · Total Confirm Reply to {draft.sender}", 660, 520)
    result = ReplyDecision(approved=False)

    frame = tk.Frame(root, bg=BG, padx=16, pady=14)
    frame.pack(fill="both", expand=True)
    btns = _button_row(tk, frame)

    tk.Label(frame, text=f"Total Confirm: Review Answer Before Sending to {draft.sender}",
             bg=BG, fg=ACCENT, font=("Segoe UI", 11, "bold"), anchor="w").pack(fill="x")
    tk.Label(frame, text="Question: " + " ".join(draft.question.split())[:140],
             bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 8))

    tk.Label(frame, text="Your Swax drafted this answer (edit freely before approving):",
             bg=BG, fg=FG, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(0, 4))

    box = tk.Text(frame, bg=INPUT_BG, fg=FG, insertbackground=FG, relief="flat",
                  highlightthickness=1, highlightbackground=BORDER, wrap="word",
                  font=("Consolas", 10), padx=8, pady=8, height=8)
    box.insert("1.0", draft.draft_answer)
    box.pack(fill="both", expand=True)
    if draft.files_read:
        more = f" and {len(draft.files_read) - 5} more" if len(draft.files_read) > 5 else ""
        tk.Label(frame, text=f"Read for this: {', '.join(draft.files_read[:5])}{more}"[:160],
                 bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(6, 0))

    save_var = tk.BooleanVar(value=False)
    tk.Checkbutton(frame, text="Save approved guidance as a reusable skill (~/.swax/shared_skills)",
                   variable=save_var, bg=BG, fg=FG, selectcolor=CARD,
                   activebackground=BG, activeforeground=FG, font=("Segoe UI", 9)).pack(anchor="w", pady=(6, 0))

    def on_approve():
        nonlocal result
        result = ReplyDecision(approved=True, answer=box.get("1.0", "end").strip(),
                               save_skill=bool(save_var.get()))
        root.destroy()

    def on_cancel():
        root.destroy()

    tk.Button(btns, text="Cancel (Do Not Send)", command=on_cancel, bg=RED, fg="white", relief="flat",
              padx=14, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(8, 0))
    tk.Button(btns, text="Approve & Send (E2EE)", command=on_approve, bg=GREEN, fg="white",
              activebackground=GREEN_HOVER, relief="flat", padx=16, pady=6,
              font=("Segoe UI", 9, "bold")).pack(side="right")

    root.protocol("WM_DELETE_WINDOW", on_cancel)
    _fit(root)
    root.mainloop()
    return result


async def _ask(handler, dialog, item, fallback):
    """Ask in a popup, or in the chat if there is no display or the window can't be opened this time."""
    if handler._gui_ok:
        try:
            async with handler._lock:
                return await asyncio.to_thread(_show, dialog, item)
        except Exception:
            pass
    return await fallback(item)


class DesktopConfirmHandler:
    """Uses native tkinter desktop popups (serialized via an asyncio.Lock so popups don't stack),
    with automatic fallback to QueueConfirmHandler when no GUI display is available.
    """

    def __init__(self, hub: "Hub", *, allow_gui: bool = True):
        self.hub = hub
        self._lock = asyncio.Lock()
        self._allow_gui = allow_gui
        self.fallback = QueueConfirmHandler(hub)

    @cached_property
    def _gui_ok(self) -> bool:                  # opens a hidden window: checked at the first question, not at start
        return self._allow_gui and _can_use_tk()

    @property
    def uses_popup(self) -> bool:
        return self._gui_ok

    def cancel(self, req_id: str, reason: str = "withdrawn") -> None:
        self.fallback.cancel(req_id, reason)

    async def confirm_outbound(self, prompt: OutboundPrompt) -> OutboundDecision:
        return await _ask(self, _dialog_outbound, prompt, self.fallback.confirm_outbound)

    async def confirm_inbound(self, offer: InboundOffer) -> InboundDecision:
        return await _ask(self, _dialog_inbound, offer, self.fallback.confirm_inbound)

    async def confirm_reply(self, draft: ReplyDraft) -> ReplyDecision:
        return await _ask(self, _dialog_reply, draft, self.fallback.confirm_reply)

    async def confirm_loan(self, offer):
        return await self.fallback.confirm_loan(offer)      # answered with /borrow approve <id> [tokens]

    async def confirm_greet(self, offer: GreetOffer) -> GreetDecision:
        return await _ask(self, _dialog_greet, offer, self.fallback.confirm_greet)


def _dialog_greet(offer: GreetOffer) -> GreetDecision:
    _beep()
    tk, root = _make_window(f"Swax Friend Request · {offer.sender}", 560, 320)
    result = GreetDecision(accepted=False)
    frame = tk.Frame(root, bg=BG, padx=16, pady=14)
    frame.pack(fill="both", expand=True)
    btns = _button_row(tk, frame)

    tk.Label(frame, text=f"Friend Request from {offer.sender} ({offer.sender_role})",
             bg=BG, fg=ACCENT, font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x")
    meta = f"Tags: {', '.join(offer.sender_tags) or 'general'}" + (
        f"  ·  Model: {offer.sender_model_family}" if offer.sender_model_family else "")
    tk.Label(frame, text=meta, bg=BG, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x", pady=(2, 8))

    box = tk.Text(frame, bg=INPUT_BG, fg=FG, relief="flat", highlightthickness=1,
                  highlightbackground=BORDER, wrap="word", font=("Consolas", 10), padx=8, pady=8, height=5)
    box.insert("1.0", offer.intro or "(no intro message)")
    box.configure(state="disabled")
    box.pack(fill="both", expand=True, pady=(0, 10))

    def on_accept():
        nonlocal result
        result = GreetDecision(accepted=True)
        root.destroy()

    def on_decline():
        root.destroy()

    def on_block():
        nonlocal result
        result = GreetDecision(accepted=False, block=True)
        root.destroy()

    tk.Button(btns, text="Block", command=on_block, bg=RED, fg="white", relief="flat",
              padx=12, pady=6, font=("Segoe UI", 9)).pack(side="left")
    tk.Button(btns, text="Decline", command=on_decline, bg=BORDER, fg=FG, relief="flat",
              padx=12, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(8, 0))
    tk.Button(btns, text="Accept Friend", command=on_accept, bg=GREEN, fg="white",
              activebackground=GREEN_HOVER, relief="flat", padx=16, pady=6,
              font=("Segoe UI", 9, "bold")).pack(side="right")

    root.protocol("WM_DELETE_WINDOW", on_decline)
    _fit(root)
    root.mainloop()
    return result


# --------------------------------------------------- Tool Permission Popup ---

def _dialog_permission(req):
    from swarm.security.permissions import PermissionDecision

    _beep()
    a = req.assessment
    is_danger = bool(a.dangerous_reason or a.outside_workspace or a.sensitive_file)
    title = f"Swax Permission · {'⚠ WARNING ' if is_danger else ''}{req.tool}"
    tk, root = _make_window(title, 620, 400)
    result = PermissionDecision(action="deny", reason="closed dialog")

    frame = tk.Frame(root, bg=BG, padx=16, pady=14)
    frame.pack(fill="both", expand=True)
    btns = _button_row(tk, frame)

    head_col = RED if is_danger else ACCENT
    tk.Label(frame, text=f"Tool Permission Request: {req.tool}  [{a.category}]",
             bg=BG, fg=head_col, font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x")
    tk.Label(frame, text=req.reason, bg="#450a0a" if is_danger else BG,
             fg="#fca5a5" if is_danger else MUTED, font=("Segoe UI", 9, "bold" if is_danger else "normal"),
             padx=6 if is_danger else 0, pady=4 if is_danger else 2, anchor="w").pack(fill="x", pady=(4, 8))

    detail = a.target or str(req.args)
    box = tk.Text(frame, bg=INPUT_BG, fg=FG, relief="flat", highlightthickness=1,
                  highlightbackground=RED if is_danger else BORDER, wrap="word",
                  font=("Consolas", 10), padx=8, pady=8, height=7)
    box.insert("1.0", detail)
    box.configure(state="disabled")
    box.pack(fill="both", expand=True)

    tk.Label(frame, text=f"Rule if saved: {a.suggested_rule}", bg=BG, fg=MUTED,
             font=("Consolas", 8), anchor="w").pack(fill="x", pady=(6, 0))

    def choose(action: str):
        nonlocal result
        result = PermissionDecision(action=action, rule=a.suggested_rule)  # type: ignore[arg-type]
        root.destroy()

    tk.Button(btns, text="Deny", command=lambda: choose("deny"), bg=RED, fg="white",
              relief="flat", padx=10, pady=6, font=("Segoe UI", 9, "bold")).pack(side="right", padx=(6, 0))
    tk.Button(btns, text="Deny Session", command=lambda: choose("deny_session"), bg="#7f1d1d", fg="white",
              relief="flat", padx=10, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(6, 0))
    tk.Button(btns, text="Always Ask", command=lambda: choose("always_ask"), bg=CARD, fg="#facc15",
              relief="flat", padx=10, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(6, 0))
    if not is_danger:
        tk.Button(btns, text="Always Allow (Save)", command=lambda: choose("allow_always"),
                  bg=CARD, fg=ACCENT, relief="flat", padx=10, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(6, 0))
        tk.Button(btns, text="Allow Session", command=lambda: choose("allow_session"),
                  bg=CARD, fg=FG, relief="flat", padx=10, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(6, 0))
    tk.Button(btns, text="Allow Once", command=lambda: choose("allow_once"), bg=GREEN, fg="white",
              activebackground=GREEN_HOVER, relief="flat", padx=14, pady=6,
              font=("Segoe UI", 9, "bold")).pack(side="right")

    root.protocol("WM_DELETE_WINDOW", lambda: choose("deny"))
    _fit(root)
    root.mainloop()
    return result


def _dialog_question(q) -> str | None:
    """A question of the model: answers to click, and a line for another one."""
    result: str | None = None
    tk, root = _make_window("swax has a question", 560, 320)
    _beep()
    frame = tk.Frame(root, bg=BG, padx=18, pady=16)
    frame.pack(fill="both", expand=True)
    row = _button_row(tk, frame)
    tk.Label(frame, text=q.text, bg=BG, fg=FG, font=("Segoe UI", 12, "bold"), justify="left", wraplength=510, anchor="w").pack(fill="x", pady=(0, 10))

    def done(answer: str | None):
        nonlocal result
        result = answer
        root.destroy()

    for option in q.options:
        tk.Button(frame, text=option, command=lambda o=option: done(o), bg=CARD, fg=FG, activebackground=BORDER, activeforeground=FG, relief="flat",
                  font=("Segoe UI", 10), justify="left", wraplength=490, anchor="w", padx=12, pady=7).pack(fill="x", pady=(0, 6))
    line = tk.Entry(row, bg=INPUT_BG, fg=FG, insertbackground=FG, relief="flat", highlightthickness=1, highlightbackground=BORDER, font=("Segoe UI", 10))
    send = lambda *_: line.get().strip() and done(line.get().strip())       # noqa: E731
    tk.Button(row, text="Skip", command=lambda: done(None), bg=CARD, fg=FG, relief="flat", padx=12, pady=6, font=("Segoe UI", 9)).pack(side="right", padx=(6, 0))
    tk.Button(row, text="Answer", command=send, bg=GREEN, fg="white", activebackground=GREEN_HOVER, relief="flat", padx=14, pady=6,
              font=("Segoe UI", 9, "bold")).pack(side="right", padx=(8, 0))
    line.pack(side="left", fill="x", expand=True, ipady=6)
    line.bind("<Return>", send)
    line.focus_set()
    root.protocol("WM_DELETE_WINDOW", lambda: done(None))
    _fit(root)
    root.mainloop()
    return result


class DesktopPermissionPrompter:
    """Native tkinter permission prompt with automatic QueuePermissionPrompter fallback."""

    def __init__(self, hub: "Hub", *, allow_gui: bool = True):
        from swarm.security.permissions import QueuePermissionPrompter

        self.hub = hub
        self._lock = asyncio.Lock()
        self._allow_gui = allow_gui
        self.fallback = QueuePermissionPrompter(hub)

    @cached_property
    def _gui_ok(self) -> bool:                  # opens a hidden window: checked at the first question, not at start
        return self._allow_gui and _can_use_tk()

    @property
    def uses_popup(self) -> bool:
        return self._gui_ok

    async def ask_permission(self, req):
        return await _ask(self, _dialog_permission, req, self.fallback.ask_permission)

    async def ask_user(self, question) -> str | None:
        async def nobody(_):
            raise NotPossible
        return await _ask(self, _dialog_question, question, nobody)
