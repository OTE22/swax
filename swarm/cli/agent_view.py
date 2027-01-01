"""Interactive Agent View Dashboard (`swax agents`, `/view`, `/bg`, and `←` on empty prompt).

Inspired by Claude Code's Agent View: one unified terminal screen showing every live Hub session
and detached background agent (`swax --bg`), grouped by priority:
  1. Needs Input   (pending permission approvals or questions — pushed to top with live counter)
  2. Working       (actively running sessions with live active todo & worktree branch)
  3. Completed     (finished or idle sessions with outcome badge & latest response preview)

Interactive keys:
  ↑ / ↓ (j / k)   Move selection
  Space           Inline Peek — toggle live preview of latest turns, todos, pending prompt & logs
  r               Inline Reply / Steer — send a prompt (idle) or /steer (working) without leaving
  y / n           One-key Approve / Deny when the selected session awaits a permission decision
  d               Dispatch a new background agent (auto-isolated in a git worktree in git repos)
  x               Stop a running agent, or close/remove a finished one
  Tab             Cycle filter tabs (All · Needs Input · Working · Completed)
  Enter           Attach — print full recent transcript/log and return to the CLI
  Esc / q / ←     Detach cleanly (background agents keep running)
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from swarm import bg_agents

Bucket = Literal["needs_input", "working", "completed"]
BUCKET_ORDER = {"needs_input": 0, "working": 1, "completed": 2}
BUCKET_TITLES = {
    "needs_input": "Needs Input",
    "working": "Working",
    "completed": "Completed / Idle",
}


@dataclass
class AgentViewItem:
    id: str
    source: Literal["hub", "bg"]
    bucket: Bucket
    status_label: str
    model: str = ""
    root: str = ""
    branch: str = ""
    worktree: bool = False
    coordinator: bool = False
    pid: int = 0
    started_at: float = 0.0
    preview: str = ""
    peek_lines: list[str] = field(default_factory=list)
    pending_req_id: str = ""
    pending_reason: str = ""
    can_reply: bool = False
    can_stop: bool = False
    is_main: bool = False


def _short_model(spec: str) -> str:
    s = (spec or "").strip()
    if ":" in s and ("/" not in s or s.index(":") < s.index("/")):
        prov, rest = s.split(":", 1)
        if prov.lower() != "ollama":
            s = rest
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    return s[:36] or "model"


def _fmt_age(started_at: float) -> str:
    if not started_at:
        return ""
    secs = max(0, int(time.time() - started_at))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60:02d}s"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"


def _extract_history_peek(history: list[Any], *, max_turns: int = 4) -> tuple[str, list[str]]:
    """Extract a concise 1-line preview + recent transcript lines from Pydantic AI message history."""
    lines: list[str] = []
    last_assistant = ""
    for msg in history[-12:]:
        parts = getattr(msg, "parts", None) or []
        for p in parts:
            kind = getattr(p, "part_kind", "")
            content = getattr(p, "content", None)
            if kind == "user-prompt" and isinstance(content, str) and content.strip():
                txt = " ".join(content.strip().split())
                if not txt.startswith("<live_context>"):
                    lines.append(f"you: {txt[:160]}")
            elif kind == "text" and isinstance(content, str) and content.strip():
                txt = " ".join(content.strip().split())
                last_assistant = txt
                lines.append(f"agent: {txt[:180]}")
    return last_assistant[:120], lines[-max_turns * 2:]


def collect_items(runner: Any = None) -> list[AgentViewItem]:
    """Gather all live Hub sessions (if `runner` is active) and detached background agents."""
    items: list[AgentViewItem] = []

    if runner is not None:
        pending_perms = []
        prompter = getattr(getattr(runner, "permissions", None), "prompter", None)
        if prompter is not None and hasattr(prompter, "list_pending"):
            try:
                pending_perms = prompter.list_pending()
            except Exception:
                pending_perms = []
        asking_now = getattr(getattr(runner, "questions", None), "now", None)

        for sess in runner.team():
            if getattr(sess, "sandboxed", False):
                continue
            name = "main" if sess.name == runner.name else sess.name
            is_main = sess.name == runner.name
            ws_root = Path(sess.workspace.root)
            is_wt = ".agent" in ws_root.parts and "worktrees" in ws_root.parts
            branch = f"swax/{sess.name}" if is_wt else ""
            active_todo = sess.harness.ce.todos.active_form()
            preview, hist_lines = _extract_history_peek(getattr(sess.harness, "history", []))
            if not preview and getattr(sess.harness, "last_partial_text", ""):
                preview = " ".join(sess.harness.last_partial_text.split())[:120]

            # Check if this session has a pending permission or question waiting for input
            req_id = ""
            req_reason = ""
            if is_main and pending_perms:
                p0 = pending_perms[0]
                req_id = str(p0.get("req_id", ""))
                req_reason = f"{p0.get('tool', '')} ({str(p0.get('target', ''))[:60]}): {p0.get('reason', '')}"
            elif is_main and asking_now is not None:
                req_reason = f"{asking_now.title}: {asking_now.text[:90]}"

            if req_reason:
                bucket: Bucket = "needs_input"
                status_label = f"needs approval: {req_reason[:70]}" if req_id else f"question: {req_reason[:70]}"
            elif sess.busy:
                bucket = "working"
                status_label = f"working: {active_todo}" if active_todo else "working"
            else:
                bucket = "completed"
                status_label = sess.last_outcome or "ready"

            peek: list[str] = [f"root: {ws_root}" + (f"  ·  branch: {branch}" if branch else "")]
            if req_reason:
                peek.append(f"⚠ NEEDS INPUT: {req_reason}")
                if req_id:
                    peek.append(f"  Press [y] to allow once or [n] to deny (req {req_id})")
            if active_todo:
                peek.append(f"active step: {active_todo}")
            if hist_lines:
                peek.append("recent:")
                peek.extend(f"  {ln}" for ln in hist_lines[-6:])
            elif preview:
                peek.append(f"latest: {preview}")
            else:
                peek.append("No messages yet.")

            items.append(AgentViewItem(
                id=name,
                source="hub",
                bucket=bucket,
                status_label=status_label,
                model=sess.harness.model_name,
                root=str(ws_root),
                branch=branch,
                worktree=is_wt,
                coordinator="agents" in sess.harness.toolbox.sources,
                preview=preview,
                peek_lines=peek,
                pending_req_id=req_id,
                pending_reason=req_reason,
                can_reply=True,
                can_stop=bool(sess.busy),
                is_main=is_main,
            ))

    # Detached OS background agents (`swax --bg` / `/bg --detach`)
    for rec in bg_agents.list_records(reconcile=True):
        if rec.status == "needs_input":
            bucket = "needs_input"
            status_label = "needs input"
        elif rec.status == "working":
            bucket = "working"
            age = _fmt_age(rec.started_at)
            status_label = f"running ({age}, pid {rec.pid})" if age else f"running (pid {rec.pid})"
        else:
            bucket = "completed"
            status_label = f"{rec.status} ({rec.steps} steps)" if rec.steps else rec.status

        preview = " ".join((rec.answer or rec.error or rec.prompt).split())[:120]
        peek = [
            f"prompt: {rec.prompt[:180]}",
            f"root: {rec.root}" + (f"  ·  branch: {rec.branch}" if rec.branch else ""),
        ]
        if rec.answer:
            peek.append("answer:")
            for ln in rec.answer.splitlines()[:8]:
                peek.append(f"  {ln[:160]}")
        elif rec.error:
            peek.append(f"error: {rec.error[:240]}")
        else:
            tail = bg_agents.read_log(rec.agent_id, tail=8)
            if tail:
                peek.append("log tail:")
                for ln in tail.splitlines()[-6:]:
                    peek.append(f"  {ln[:160]}")

        items.append(AgentViewItem(
            id=rec.agent_id,
            source="bg",
            bucket=bucket,
            status_label=status_label,
            model=rec.model,
            root=rec.root,
            branch=rec.branch,
            worktree=rec.worktree,
            pid=rec.pid,
            started_at=rec.started_at,
            preview=preview,
            peek_lines=peek,
            can_reply=False,
            can_stop=(rec.status == "working"),
        ))

    from swarm.cli.gui import no_codes
    for it in items:                                    # what a model or a command wrote must not steer the terminal
        it.status_label, it.preview, it.peek_lines = no_codes(it.status_label), no_codes(it.preview), [no_codes(ln) for ln in it.peek_lines]
    items.sort(key=lambda it: (BUCKET_ORDER[it.bucket], 0 if it.is_main else 1, it.id))
    return items


def counts_by_bucket(items: list[AgentViewItem]) -> dict[str, int]:
    counts = {"needs_input": 0, "working": 0, "completed": 0}
    for it in items:
        counts[it.bucket] += 1
    return counts


def render_snapshot(items: list[AgentViewItem], console: Any = None) -> str:
    """Render a clean Rich (or plain) Agent View snapshot for non-TTY pipes and `/bg list`."""
    from rich import box
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text

    counts = counts_by_bucket(items)
    header = (
        f"◆ swax Agent View  ·  "
        f"{counts['needs_input']} needs input  ·  "
        f"{counts['working']} working  ·  "
        f"{counts['completed']} completed"
    )
    if not items:
        body = Text("No active or background agents. Launch one with `/bg <task>` or `swax --bg \"<task>\"`.", style="dim")
        if console is not None:
            console.print(Panel(body, title=f"[bold bright_cyan] {header} [/]", border_style="cyan", box=box.ROUNDED))
        return f"{header}\n(no agents)"

    lines_plain = [header]
    rich_out = Text()
    for bucket in ("needs_input", "working", "completed"):
        group = [it for it in items if it.bucket == bucket]
        if not group:
            continue
        title = f"{BUCKET_TITLES[bucket]} ({len(group)})"
        lines_plain.append(f"\n[{title}]")
        b_style = "bold yellow" if bucket == "needs_input" else ("bold cyan" if bucket == "working" else "bold green")
        rich_out.append(f"{title}\n", style=b_style)
        for it in group:
            icon = "⚠ " if bucket == "needs_input" else ("◐ " if bucket == "working" else "● ")
            tag = "[bg]" if it.source == "bg" else ("[main]" if it.is_main else "[hub]")
            wt = f" · {it.branch}" if it.branch else ""
            lines_plain.append(f"  {icon}{it.id} {tag} · {_short_model(it.model)} · {it.status_label}{wt}")
            rich_out.append(f"  {icon}", style=b_style)
            rich_out.append(f"{it.id}", style="bold white")
            rich_out.append(f" {tag}", style="magenta" if it.source == "bg" else "dim")
            rich_out.append(f" · {_short_model(it.model)}", style="cyan")
            rich_out.append(f" · {it.status_label}", style="yellow" if bucket != "completed" else "dim")
            if wt:
                rich_out.append(wt, style="dim")
            rich_out.append("\n")
            if it.preview:
                lines_plain.append(f"      {it.preview}")
                rich_out.append(f"      {it.preview}\n", style="dim")

    if console is not None:
        console.print(Panel(rich_out, title=f"[bold bright_cyan] {header} [/]", border_style="cyan", box=box.ROUNDED))
    elif Console is not None:
        pass
    return "\n".join(lines_plain)


def open_agent_view(
    runner: Any = None,
    *,
    dispatch_cb: Callable[[str], str] | None = None,
    input: Any = None,
    output: Any = None,
) -> dict[str, Any] | None:
    """Open the interactive prompt_toolkit Agent View dashboard.

    Returns an action dict when the user attaches (`{"action": "attach", "item": AgentViewItem}`)
    or `None` when the user detaches cleanly (`Esc` / `q` / `←`).
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from prompt_toolkit.layout.processors import BeforeInput
    from prompt_toolkit.styles import Style

    tabs: list[tuple[str, Bucket | None]] = [
        ("All", None),
        ("Needs Input", "needs_input"),
        ("Working", "working"),
        ("Completed", "completed"),
    ]
    state: dict[str, Any] = {
        "tab": 0,
        "index": 0,
        "peek": True,
        "mode": "nav",        # "nav" | "reply" | "dispatch"
        "notice": "",
        "result": None,
    }
    input_buf = Buffer(multiline=False)

    def current_items() -> list[AgentViewItem]:
        all_items = collect_items(runner)
        filt = tabs[state["tab"]][1]
        return all_items if filt is None else [it for it in all_items if it.bucket == filt]

    def selected_item(items: list[AgentViewItem] | None = None) -> AgentViewItem | None:
        arr = items if items is not None else current_items()
        if not arr:
            state["index"] = 0
            return None
        state["index"] = max(0, min(state["index"], len(arr) - 1))
        return arr[state["index"]]

    def header_text():
        all_items = collect_items(runner)
        c = counts_by_bucket(all_items)
        parts: list[tuple[str, str]] = [("class:title", " ◆ swax Agent View "), ("class:hint", "  ")]
        if c["needs_input"]:
            parts.append(("class:alert", f" ⚠ {c['needs_input']} needs input "))
            parts.append(("class:hint", " "))
        parts.append(("class:working", f"◐ {c['working']} working"))
        parts.append(("class:hint", " · "))
        parts.append(("class:ok", f"● {c['completed']} done"))
        parts.append(("class:hint", "   "))
        for i, (tname, _) in enumerate(tabs):
            parts.append(("class:tab.active" if i == state["tab"] else "class:tab", tname))
            parts.append(("class:hint", "  "))
        return parts

    def list_text():
        items = current_items()
        sel = selected_item(items)
        if not items:
            return [("class:empty", "  No agents in this view. Press [d] to dispatch a background task.\n")]
        out: list[tuple[str, str]] = []
        last_bucket = None
        for idx, it in enumerate(items):
            if it.bucket != last_bucket:
                last_bucket = it.bucket
                g_style = "class:group.alert" if it.bucket == "needs_input" else (
                    "class:group.working" if it.bucket == "working" else "class:group"
                )
                out.append((g_style, f" {BUCKET_TITLES[it.bucket]}\n"))
            is_sel = idx == state["index"]
            row_style = "class:row.selected" if is_sel else "class:row"
            icon = "⚠" if it.bucket == "needs_input" else ("◐" if it.bucket == "working" else "●")
            tag = "[bg]" if it.source == "bg" else ("[main]" if it.is_main else "[hub]")
            wt = f"  [{it.branch}]" if it.branch else ""
            out.append((row_style, f"  {'›' if is_sel else ' '} {icon} {it.id} {tag}  {_short_model(it.model)}  {it.status_label}{wt}\n"))
            if it.preview:
                out.append(("class:detail", f"      {it.preview[:100]}\n"))
        if state["peek"] and sel is not None:
            out.append(("class:group", f"\n ── Peek: {sel.id} ({'detached' if sel.source == 'bg' else 'hub'}) ──\n"))
            for ln in sel.peek_lines[:10]:
                st = "class:alert" if ln.startswith("⚠") else "class:detail"
                out.append((st, f"  {ln}\n"))
        if state["notice"]:
            out.append(("class:ok", f"\n  {state['notice']}\n"))
        return out

    def footer_text():
        if state["mode"] == "reply":
            return [("class:hint", " Enter send reply/steer · Esc cancel")]
        if state["mode"] == "dispatch":
            return [("class:hint", " Enter launch background agent · Esc cancel")]
        return [(
            "class:hint",
            " ↑↓ move · Space peek · r reply/steer · y/n approve/deny · d dispatch bg · x stop/close · Tab filter · Enter attach · Esc detach",
        )]

    in_nav = Condition(lambda: state["mode"] == "nav")
    in_input = Condition(lambda: state["mode"] != "nav")

    kb = KeyBindings()

    @kb.add("up", filter=in_nav)
    @kb.add("k", filter=in_nav)
    def _(event):
        state["index"] = max(0, state["index"] - 1)

    @kb.add("down", filter=in_nav)
    @kb.add("j", filter=in_nav)
    def _(event):
        items = current_items()
        state["index"] = min(max(0, len(items) - 1), state["index"] + 1)

    @kb.add("tab", filter=in_nav)
    def _(event):
        state["tab"] = (state["tab"] + 1) % len(tabs)
        state["index"] = 0

    @kb.add(" ", filter=in_nav)
    def _(event):
        state["peek"] = not state["peek"]

    @kb.add("y", filter=in_nav)
    def _(event):
        sel = selected_item()
        if sel and sel.pending_req_id and runner is not None:
            ok = runner.permissions.prompter.decide(sel.pending_req_id, "allow_once")
            state["notice"] = f"Approved {sel.pending_req_id} (allow once)." if ok else "Request already resolved."

    @kb.add("n", filter=in_nav)
    def _(event):
        sel = selected_item()
        if sel and sel.pending_req_id and runner is not None:
            ok = runner.permissions.prompter.decide(sel.pending_req_id, "deny", reason="denied in Agent View")
            state["notice"] = f"Denied {sel.pending_req_id}." if ok else "Request already resolved."

    @kb.add("r", filter=in_nav)
    def _(event):
        sel = selected_item()
        if sel is None:
            return
        if not sel.can_reply or runner is None:
            state["notice"] = f"{sel.id} is a detached process — press Enter to view its log or [d] to start a new task."
            return
        state["mode"] = "reply"
        input_buf.reset()
        event.app.layout.focus(input_window)

    @kb.add("d", filter=in_nav)
    def _(event):
        state["mode"] = "dispatch"
        input_buf.reset()
        event.app.layout.focus(input_window)

    @kb.add("x", filter=in_nav)
    def _(event):
        sel = selected_item()
        if sel is None:
            return
        if sel.source == "bg":
            if sel.can_stop:
                try:
                    bg_agents.stop_record(sel.id)
                    state["notice"] = f"Stopped background agent {sel.id}."
                except RuntimeError as exc:
                    state["notice"] = f"Not stopped: {exc}"
            else:
                bg_agents.record_path(sel.id).unlink(missing_ok=True)
                bg_agents.log_file_for(sel.id).unlink(missing_ok=True)
                state["notice"] = f"Removed finished record {sel.id}."
        elif runner is not None:
            if sel.can_stop:
                if sel.is_main:
                    runner.send("stop")
                else:
                    runner.send_to(sel.id, "stop", "")
                state["notice"] = f"Sent stop to {sel.id}."
            elif not sel.is_main:
                try:
                    runner.close_helper(sel.id)
                    state["notice"] = f"Closed helper {sel.id}."
                except Exception as exc:
                    state["notice"] = f"Could not close {sel.id}: {exc}"

    @kb.add("enter", filter=in_nav)
    def _(event):
        sel = selected_item()
        if sel is not None:
            state["result"] = {"action": "attach", "item": sel}
        event.app.exit()

    @kb.add("escape", filter=in_nav)
    @kb.add("q", filter=in_nav)
    @kb.add("left", filter=in_nav)
    @kb.add("c-c")
    def _(event):
        state["result"] = None
        event.app.exit()

    @kb.add("escape", filter=in_input)
    def _(event):
        state["mode"] = "nav"
        input_buf.reset()
        event.app.layout.focus(list_window)

    @kb.add("enter", filter=in_input)
    def _(event):
        text = input_buf.text.strip()
        mode = state["mode"]
        state["mode"] = "nav"
        input_buf.reset()
        event.app.layout.focus(list_window)
        if not text:
            return
        if mode == "reply":
            sel = selected_item()
            if sel is None or runner is None:
                return
            try:
                if sel.is_main:
                    if runner.busy:
                        runner.send("steer", text)
                        state["notice"] = f"Steered main: {text[:60]}"
                    else:
                        runner.start(text)
                        state["notice"] = f"Sent to main: {text[:60]}"
                else:
                    kind = "steer" if sel.bucket == "working" else "prompt"
                    runner.send_to(sel.id, kind, text)
                    state["notice"] = f"Sent {kind} to {sel.id}: {text[:60]}"
            except Exception as exc:
                state["notice"] = f"Reply failed: {exc}"
        elif mode == "dispatch":
            try:
                if dispatch_cb is not None:
                    state["notice"] = dispatch_cb(text)
                else:
                    rec = bg_agents.launch_detached(text)
                    wt = f" ({rec.branch})" if rec.branch else ""
                    state["notice"] = f"Launched detached {rec.agent_id}{wt}"
            except Exception as exc:
                state["notice"] = f"Dispatch failed: {exc}"

    def input_prefix():
        if state["mode"] == "reply":
            sel = selected_item()
            return f" Reply to {sel.id if sel else 'agent'}> "
        return " Dispatch background task> "

    list_window = Window(FormattedTextControl(list_text, focusable=True), height=Dimension(min=6, max=26))
    input_window = Window(
        BufferControl(input_buf, input_processors=[BeforeInput(input_prefix)]),
        height=1,
    )

    style = Style.from_dict({
        "title": "bold ansibrightcyan",
        "alert": "bold ansiblack bg:ansiyellow",
        "working": "bold ansicyan",
        "ok": "ansigreen",
        "hint": "ansigray",
        "tab": "ansigray",
        "tab.active": "bold ansibrightcyan underline",
        "group": "bold ansimagenta",
        "group.alert": "bold ansiyellow",
        "group.working": "bold ansicyan",
        "row": "",
        "row.selected": "reverse bold",
        "detail": "ansigray",
        "empty": "italic ansigray",
    })

    app = Application(
        layout=Layout(HSplit([
            Window(FormattedTextControl(header_text), height=1),
            list_window,
            ConditionalContainer(input_window, filter=in_input),
            Window(FormattedTextControl(footer_text), height=1),
        ]), focused_element=list_window),
        key_bindings=kb,
        style=style,
        full_screen=False,
        refresh_interval=1.0,
        input=input,
        output=output,
    )
    app.run()
    return state["result"]
