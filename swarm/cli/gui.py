"""swax - all user-interface code (terminal UI built with rich + prompt_toolkit).

Nothing in here talks to the model or runs tools; agent.py and main.py call these
functions to show things on screen and to read what the user types.

While the agent works (in a background thread) the input line stays open, and
the current status is shown in a bottom toolbar instead of a spinner.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import time
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

APP_NAME = "swax"
PREVIEW_LINES = 12      # tool output lines shown on screen (the model always gets the full output)
def _history_file() -> Path:
    from swarm import paths as _paths
    return _paths.swax_home() / "history.txt"


HISTORY_FILE = _history_file()
INTERACTIVE = sys.stdin.isatty() and sys.stdout.isatty()

# force_terminal keeps colours when prompt_toolkit's patch_stdout wraps stdout.


def _old_console() -> bool:
    """The classic Windows console window (conhost). Unlike Windows Terminal it does not look in other fonts
    for a symbol its own font lacks, and draws a box."""
    if sys.platform != "win32" or not INTERACTIVE:
        return False
    try:
        import ctypes
        kernel, user = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
        kernel.GetConsoleWindow.restype = ctypes.c_void_p
        window = ctypes.c_void_p(kernel.GetConsoleWindow())
        name = ctypes.create_unicode_buffer(64)
        user.GetClassNameW(window, name, 64)
        return name.value == "ConsoleWindowClass" and bool(user.IsWindowVisible(window))
    except Exception:
        return False


# One character for one, equally wide, so tables and boxes keep their shape. All of these are in Consolas.
_PLAIN = str.maketrans("✓✗✕⬡⬢▶◀◆◇◈◉◎◐↳↪↦⇢⇄⇅⇐✎✚❯▦▤◧★✦❖✉⚙⌕☑⟫↵⎇ⓘ⁂⤓⧗⛨⋯⚠↗↙⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⏭",
                       "√××○●►◄♦◊♦●○○→→→→↔↕←~+›■■□**♦*¤?√»←§i*↓○♦…!↑↓|/─\\|/─\\|/»")
_PLAIN[ord("⚡")] = "» "          # this one is two columns wide
OLD_CONSOLE = _old_console()


def plain(text: str) -> str:
    """The text with symbols this window can draw."""
    return text.translate(_PLAIN) if OLD_CONSOLE else text


# Who reads what a command prints, when it isn't this terminal: an editor's chat (cli/acp_commands.py). It has a
# `console`, and `status(text)` for what set_status says. Each command has its own, also on another thread.
ELSEWHERE: ContextVar[Any] = ContextVar("swax_elsewhere", default=None)


class _Console(Console):
    def print(self, *objects, **options):
        away = ELSEWHERE.get()
        (away.console.print if away else super().print)(*objects, **options)

    @property
    def width(self) -> int:
        away = ELSEWHERE.get()
        return away.console.width if away else Console.width.fget(self)  # type: ignore[attr-defined]

    @width.setter
    def width(self, value: int) -> None:
        Console.width.fset(self, value)  # type: ignore[attr-defined]

    def _render_buffer(self, buffer):
        if OLD_CONSOLE:
            buffer = [seg if seg.control else seg._replace(text=plain(seg.text)) for seg in buffer]
        return super()._render_buffer(buffer)


console = _Console(highlight=False, force_terminal=True if INTERACTIVE else None)


# ------------------------------------------------------------- small bits ---

def short_model(name):
    return name.split("/")[-1]


_TAG = re.compile(r"(\\*)\[([a-z#/@][^\[\]]*)\]")


def _is_style_tag(body: str) -> bool:
    if body.startswith("/") or body.startswith("link") or body.startswith("@"):
        return True
    from rich.errors import StyleSyntaxError
    from rich.style import Style
    try:
        Style.parse(body)
        return True
    except StyleSyntaxError:
        return False


def safe_markup(text) -> str:
    """Keep real Rich tags ([dim], [/], [bold red]); show any other [...] literally.

    Usage strings like `/guardrails [status | audit]` or `[model]` are not styles, and
    Rich would otherwise swallow them as unknown tags.
    """
    text = str(text)
    if "[" not in text:
        return text

    def fix(m):
        slashes, body = m.group(1), m.group(2)
        if slashes or _is_style_tag(body):
            return m.group(0)
        return "\\[" + body + "]"
    return _TAG.sub(fix, text)


def _say(text, style: str | None = None):
    from rich.errors import MarkupError
    body = safe_markup(text)
    try:
        console.print(f"[{style}]{body}[/]" if style else body)
    except MarkupError:                          # e.g. a stray [/] in echoed user input
        console.print(str(text), style=style, markup=False)


def info(text):
    _say(text)


def ok(text):
    _say(text, "green")


def warn(text):
    _say(text, "yellow")


def error(text):
    _say(text, "red")


def blank_line():
    console.print()


def separator():
    console.print(Rule(style="dim"))


def clear_screen():
    console.clear()


# ------------------------------------------------------------ status bar ---

_status = None          # e.g. "Thinking… (step 2)"; None when idle
_status_since = 0.0
_SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def set_status(text):
    """Set what the agent is doing right now (shown in the bottom toolbar)."""
    global _status, _status_since
    if away := ELSEWHERE.get():
        away.status(text)
        return
    _status = text
    _status_since = time.time()
    if text and not INTERACTIVE:
        console.print(f"[dim]… {text}[/]")


# The tool that is running right now, shown live above the status line.
_live = None
LIVE_TAIL = 5           # output lines shown in the live panel


def tool_started(name, args, index, total):
    global _live
    _live = {"name": name, "label": _tool_label(name, args), "index": index, "total": total,
             "start": time.time(), "lines": deque(maxlen=LIVE_TAIL), "count": 0}


def tool_output(line):
    """One new output line from the running tool (called from the tool's reader thread)."""
    live = _live
    if live is not None:
        live["lines"].append(line)
        live["count"] += 1


_stream_active = False
_unfinished = ""        # the line of the answer that is being written, shown above the status line until it is complete


def _write(text: str) -> None:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except Exception:
        pass


def stream_delta(delta: str) -> None:
    """Show a piece of the answer at once. Above an input line only whole lines can be printed: the next time
    that line is drawn, it goes over whatever has no line break yet."""
    global _stream_active, _unfinished
    if not delta:
        return
    if not _stream_active:
        _stream_active, _unfinished = True, ""
        _write("\n")
    if not INTERACTIVE:
        _write(delta)
        return
    done, line_break, _unfinished = (_unfinished + delta).rpartition("\n")
    if line_break:
        _write(done + line_break)


def stream_end() -> bool:
    """Finish a live-streamed block. Returns True if any tokens were streamed."""
    global _stream_active, _unfinished
    if not _stream_active:
        return False
    rest, _stream_active, _unfinished = _unfinished, False, ""
    _write(rest + "\n")
    return True


def _writing() -> str:
    """The end of the unfinished line, as much as fits in one row."""
    from rich.cells import cell_len
    text, room = _unfinished.replace("\t", "    "), max(20, shutil.get_terminal_size((100, 20)).columns - 3)
    if cell_len(text) <= room:
        return text
    text = text[-room:]
    while cell_len(text) > room - 1:
        text = text[1:]
    return "…" + text


def tool_finished():
    global _live
    _live = None


def _fit(text, width):
    text = text.replace("\t", "    ")
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def _live_panel():
    """The running tool as a box of formatted-text lines for the bottom area."""
    live = _live
    width = max(40, min(shutil.get_terminal_size((100, 20)).columns - 2, 110))
    inner = width - 4
    frame = _SPIN[int(time.time() * 10) % len(_SPIN)]
    style = TOOL_STYLES.get(live["name"], TOOL_STYLES["_"])
    counter = f" · tool {live['index']}/{live['total']}" if live["total"] > 1 else ""
    title = f" {frame} {live['name']}{counter} · {time.time() - live['start']:.1f}s "
    border = "ansi" + style['colour'].replace('_', '')     # rich bright_blue -> prompt_toolkit ansibrightblue
    out = [(border, "╭─"), (f"bold {border}", title),
           (border, "─" * max(0, width - 3 - len(title)) + "╮\n")]

    def row(text, text_style=""):
        text = _fit(text, inner)
        out.extend([(border, "│ "), (text_style, text + " " * (inner - len(text))), (border, " │\n")])

    row(f"{style['icon']} {live['label']}", "bold")
    lines = list(live["lines"])
    if lines:
        hidden = live["count"] - len(lines)
        if hidden > 0:
            row(f"… {hidden} earlier lines", "ansigray italic")
        for line in lines:
            row(f"│ {line}", "ansigray")
    else:
        row("waiting for output…", "ansigray italic")
    out.append((border, "╰" + "─" * (width - 2) + "╯\n"))
    return out


def _toolbar(pending, hud_info=None):
    """Bottom HUD bar: live tool panel (while a tool runs) + status + swarm/network pills + hints."""
    steers, notes, followups = pending()
    hud = hud_info() if hud_info else {}
    helpers = int(hud.get("helpers", 0))
    net_addr = (hud.get("net_addr") or "").partition("#")[0]       # /net status shows the full address
    net_status = hud.get("net_status", "")

    def _pills():
        items = []
        if sb := hud.get("sandbox"):
            sb_col = "bold ansigreen" if sb != "off" else "bold ansired"
            items.append((sb_col, f" 🛡 {sb} "))
        if pm := hud.get("perm"):
            pm_col = "bold ansiyellow" if pm in ("default", "plan") else ("bold ansired" if pm == "yolo" else "bold ansicyan")
            items.append((pm_col, f" 🔑 {pm} "))
        if helpers:
            items.append(("bold ansimagenta", f" ◈ {helpers} helper{'s' if helpers != 1 else ''} "))
        if net_addr:
            st = f" ({net_status})" if net_status and net_status != "online" else ""
            items.append(("bold ansicyan", f" ⬡ {net_addr}{st} "))
        else:
            items.append(("ansigray", " ⬡ net:off "))
        if unread := hud.get("unread"):
            items.append(("bold ansiyellow", f" ✉ {unread} new · /chat "))
        return items

    if _status:
        frame = _SPIN[int(time.time() * 10) % len(_SPIN)]
        parts = _live_panel() if _live is not None else []
        if _unfinished:
            parts.append(("", f" {_writing()}\n"))
        parts += [("bold ansimagenta", f" {frame} {_status} "),
                  ("ansigray", f"{time.time() - _status_since:.0f}s ")]
        parts += _pills()
        if steers:
            parts.append(("bold ansiyellow", f" ⇢ {steers} steer "))
        if notes:
            parts.append(("bold ansigreen", f" ✚ {notes} btw "))
        if followups:
            parts.append(("bold ansicyan", f" ↪ {followups} followup "))
        parts.append(("ansigray", " │ /steer · /btw · /followup · /stop "))
        return parts
    parts = [("bold ansigreen", " ● ready ")]
    parts += _pills()
    if followups:  # notes/steers are always empty when idle (they become follow-ups)
        parts.append(("bold ansicyan", f" ↪ {followups} followup "))
    parts.append(("ansigray", " │ /chat off to leave the chat " if hud.get("chat") else " │ /agents · /net · /help · /exit "))
    return parts


# ------------------------------------------------------------------ banner ---

_LOGO_LINES = [
    (" ███████╗██╗    ██╗ █████╗ ██╗  ██╗", "bold bright_cyan"),
    (" ██╔════╝██║    ██║██╔══██╗╚██╗██╔╝", "bold cyan"),
    (" ███████╗██║ █╗ ██║███████║ ╚███╔╝ ", "bold bright_blue"),
    (" ╚════██║██║███╗██║██╔══██║ ██╔██╗ ", "bold magenta"),
    (" ███████║╚███╔███╔╝██║  ██║██╔╝ ██╗", "bold bright_magenta"),
]


def _pill(label, style):
    return Text.assemble((" ", ""), (f" {label} ", style))


def _mini_node_map(model, swarm=False, net_info=None, helpers=0):
    """Compact 54-col visual node graph: CLI -> main -> Swax Network + local tools & swarm."""
    m = _fit(short_model(model), 12)
    net_connected = bool(net_info and net_info.get("address"))
    net_label = _fit(net_info["address"], 13) if net_connected else "offline, /net"
    net_col = "bright_cyan" if net_connected else "dim"
    net_dot = "●" if net_connected else "○"
    swarm_label = f"{helpers} active" if helpers else ("coordinator" if swarm else "/spawn · /to")
    swarm_col = "bright_magenta" if (swarm or helpers) else "dim"
    link_col = "bright_cyan" if net_connected else "dim"
    link_arrow = "━▶" if net_connected else "┄▶"

    t = Text(no_wrap=True)
    # Total width: 12 + 4 + 16 + 4 + 17 = 53 chars
    t.append("╭──────────╮    ╭──────────────╮    ╭───────────────╮\n", style="dim")
    t.append("│ ", style="dim")
    t.append("● YOU   ", style="bold green")
    t.append(" │ ", style="dim")
    t.append("━▶", style="bold cyan")
    t.append(" │ ", style="dim")
    t.append("◆ main swax ", style="bold bright_magenta")
    t.append(" │ ", style="dim")
    t.append(link_arrow, style=f"bold {link_col}")
    t.append(" │ ", style="dim")
    t.append(f"{net_dot} Swax Net   ", style=f"bold {net_col}")
    t.append(" │\n", style="dim")

    t.append("│ ", style="dim")
    t.append("/steer  ", style="dim")
    t.append(" │    │ ", style="dim")
    t.append(m.ljust(12), style="cyan")
    t.append(" │", style="dim")
    t.append("E2EE" if net_connected else "    ", style="bold green" if net_connected else "dim")
    t.append("│ ", style="dim")
    t.append(net_label.ljust(13), style=net_col)
    t.append(" │\n", style="dim")

    t.append("╰──────────╯    ╰──────┬───────╯    ╰───────────────╯\n", style="dim")
    t.append("                       │\n", style="dim")
    t.append("          ┌────────────┴────────────┐\n", style="dim")
    t.append("          ▼                         ▼\n", style="dim")

    t.append("  ╭───────────────╮         ╭───────────────╮\n", style="dim")
    t.append("  │ ", style="dim")
    t.append("◇ local tools ", style="bold blue")
    t.append("│         │ ", style="dim")
    t.append("◈ swarm nodes ", style=f"bold {swarm_col}")
    t.append("│\n", style="dim")

    t.append("  │ ", style="dim")
    t.append("bash · files  ", style="dim")
    t.append("│         │ ", style="dim")
    t.append(swarm_label.ljust(13), style=swarm_col)
    t.append(" │\n", style="dim")
    t.append("  ╰───────────────╯         ╰───────────────╯", style="dim")
    return t


def banner(model, cwd, tools, skills_count, listed=None, *, branch="", budget=64000,
           swarm=False, net_info=None, helpers=0, sandbox_backend="", perm_mode=""):
    # Top brand header + status pills
    logo = Text()
    for i, (line, st) in enumerate(_LOGO_LINES):
        logo.append(line, style=st)
        if i < len(_LOGO_LINES) - 1:
            logo.append("\n")

    badges = Text()
    badges.append(" SWARM CODING AGENT ", style="bold white on magenta")
    if swarm:
        badges.append("  ")
        badges.append(" ● SWARM ON ", style="bold black on bright_cyan")
    if net_info and net_info.get("address"):
        badges.append("  ")
        badges.append(f" ⬡ {net_info['address']} ", style="bold black on green")
    else:
        badges.append("  ")
        badges.append(" ○ NET OFFLINE ", style="dim on grey23")
    if sandbox_backend:
        sb_st = "bold black on green" if sandbox_backend != "off" else "bold white on red"
        badges.append("  ")
        badges.append(f" 🛡 {sandbox_backend} ", style=sb_st)
    if perm_mode:
        pm_st = "bold black on yellow" if perm_mode in ("default", "plan") else ("bold white on red" if perm_mode == "yolo" else "bold black on cyan")
        badges.append("  ")
        badges.append(f" 🔑 {perm_mode} ", style=pm_st)
    if branch:
        badges.append("  ")
        badges.append(f" ⎇ {branch} ", style="bold cyan on grey19")

    header = Table.grid(expand=True)
    header.add_column(ratio=1)
    header.add_column(justify="right", vertical="bottom")
    header.add_row(logo, badges)

    # Session info table
    local_count = sum(1 for t in tools if t in (
        "bash", "powershell", "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list", "env_check",
        "list_dir", "file_info", "read_file", "write_file", "str_replace", "multi_edit", "move_path", "delete_path",
        "grep", "glob", "git_status", "git_diff", "git_log", "http_request", "open_page",
    ))
    mcp_tools = [t for t in tools if "(MCP)" in t]
    info_grid = Table.grid(padding=(0, 2))
    info_grid.add_column(style="bold cyan", justify="right", no_wrap=True)
    info_grid.add_column(overflow="fold")
    info_grid.add_row("model", Text(short_model(model), style="bold white"))
    info_grid.add_row("workspace", Text(_fit(cwd, 52), style="dim"))
    tool_summary_txt = f"{local_count} local · send_message · list_peers · write_todos"
    if swarm:
        tool_summary_txt += " · 5 swarm"
    if mcp_tools:
        tool_summary_txt += f" · {len(mcp_tools)} MCP"
    info_grid.add_row("tools", Text(tool_summary_txt, style="white"))
    skills_txt = (f"{listed} in prompt · {skills_count - listed} via search_skills"
                  if listed is not None and listed < skills_count else f"{skills_count} loaded")
    info_grid.add_row("skills", Text(skills_txt, style="green"))
    info_grid.add_row("context", Text(f"{budget // 1000}k budget · trim 60% · summary 80%", style="dim"))

    info_card = Panel(info_grid, title="[bold cyan] ◆ Session [/]", title_align="left",
                      border_style="grey37", box=box.ROUNDED, padding=(0, 1))

    # Node topology card (auto-adapts to terminal width)
    node_card = Panel(_mini_node_map(model, swarm=swarm, net_info=net_info, helpers=helpers),
                      title="[bold bright_magenta] ⬡ Live Node Topology [/]",
                      subtitle="[dim] /agents for live map [/]", subtitle_align="right",
                      title_align="left", border_style="grey37", box=box.ROUNDED, padding=(0, 1))

    # How to Ask Another Swax quick-start card
    howto = Table.grid(padding=(0, 2), expand=True)
    howto.add_column(style="bold bright_cyan", no_wrap=True)
    howto.add_column()
    howto.add_row("Start", Text.assemble(
        ("/net host", "bold white"), (", then ", "dim"), ("/net on <your name>", "bold white"),
        (", then ", "dim"), ("/net invite", "bold white"), (" gives a line for your friend", "dim")))
    howto.add_row("Join", Text("Paste the line your friend sent you", style="dim"))
    howto.add_row("Talk", Text.assemble(
        ("/chat @friend", "bold white"), (", then just type. ", "dim"), ("@agent <question>", "bold green"),
        (" asks their agent, and they approve the answer", "dim")))
    howto_card = Panel(howto,
                       title="[bold bright_cyan] ⬡ Work with a friend (Swax Network) [/]",
                       title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1))

    tip = Text.assemble(
        ("  Live steering: ", "bold"),
        ("/steer <msg>", "yellow"), (" redirect · ", "dim"),
        ("/btw <msg>", "green"), (" note · ", "dim"),
        ("/followup <msg>", "cyan"), (" next · ", "dim"),
        ("/stop", "red"), (" cancel · ", "dim"),
        ("/agents", "bright_cyan"), (" map · ", "dim"),
        ("/help", "bold white"), (" commands", "dim"),
    )

    body = [header, Text()]
    if console.width >= 112:
        split = Table.grid(expand=True, padding=(0, 1))
        split.add_column(ratio=4)
        split.add_column(ratio=5)
        split.add_row(info_card, node_card)
        body.append(split)
    else:
        body.append(info_card)
        body.append(node_card)
    body.extend([howto_card, tip])

    console.print(Panel(Group(*body), border_style="bright_magenta", box=box.ROUNDED, padding=(1, 2)))


def show_nodes(local_sessions, net_info=None, peers=None):
    """/agents: rich visual node topology of local Hub sessions + Swax Network peers + 3-Gate flow."""
    # 1. Local Hub Tree
    local_tree = Tree(Text.assemble(("◆ Local Hub ", "bold bright_magenta"),
                                    (f"({len(local_sessions)} session{'s' if len(local_sessions) != 1 else ''})", "dim")))
    for s in local_sessions:
        dot = ("◐ ", "bold yellow") if s["busy"] else ("● ", "bold green")
        role_tag = " [coordinator]" if s.get("coordinator") else (" [worktree]" if s.get("worktree") else "")
        label = Text.assemble(
            dot,
            (s["name"], f"bold {_agent_colour(s['name'])}"),
            (role_tag, "magenta"),
            ("  ·  ", "dim"), (short_model(s["model"]), "cyan"),
            ("  ·  ", "dim"), (s["state"], "yellow" if s["busy"] else "dim"),
        )
        branch = local_tree.add(label)
        branch.add(Text(f"root: {s['root']}", style="dim", overflow="fold"))

    # 2. Swax Network Tree
    if net_info and net_info.get("connected"):
        me = net_info["address"]
        net_tree = Tree(Text.assemble(
            ("⬡ Swax Network ", "bold bright_cyan"),
            (f"● connected as {me} ", "bold green"),
            (f"({net_info.get('role', 'dev')}, {net_info.get('status', 'online')})", "cyan"),
            ("  ⇄  ", "dim"), (net_info.get("relay", ""), "dim"),
        ))
        others = [p for p in (peers or []) if p.get("address") != me]
        if not others:
            net_tree.add(Text("○ No other developers online on this relay yet — share relay URL or run another swax!", style="dim"))
        else:
            for p in others:
                is_senior = p.get("role") == "senior"
                icon = ("★ ", "bold yellow") if is_senior else ("● ", "bold green")
                tags_s = ", ".join(p.get("tags") or []) or "general"
                st = p.get("status", "online")
                st_style = "green" if st == "online" else "yellow" if st == "idle-only" else "red"
                node_label = Text.assemble(
                    icon,
                    (p["address"], "bold bright_cyan" if is_senior else "bold white"),
                    (" [senior]", "bold magenta") if is_senior else (" [dev]", "dim"),
                    (f" · {st}", st_style),
                    (f" · tags: {tags_s}", "cyan"),
                    (f" · {p.get('approved_count', 0)} helped", "dim"),
                )
                child = net_tree.add(node_label)
                child.add(Text.assemble(
                    ("ask directly: ", "dim"),
                    (f"/net ask {p['address']} <your question>", "white"),
                    ("  [E2EE]", "bold green"),
                ))
    else:
        net_tree = Tree(Text.assemble(("⬡ Swax Network ", "bold dim"), ("○ offline", "dim")))
        net_tree.add(Text.assemble(("Join now: ", "dim"), ("/net on <handle> system-design,python --senior", "bold cyan")))
        net_tree.add(Text.assemble(("Or start a relay: ", "dim"), ("swax --relay --port 8765", "cyan")))

    # 3. 3-Gate Total Confirm visual node chain (responsive to terminal width)
    if console.width >= 114:
        gates = Text.assemble(
            ("  ╭─ Gate 1 ────────╮     ╭─ Relay ────╮     ╭─ Gate 2 ──────╮     ╭─ Sandbox ────╮     ╭─ Gate 3 ──────────╮\n", "dim"),
            ("  │ ", "dim"), ("You Confirm     ", "bold cyan"), ("│ ", "dim"), ("━━▶", "bold cyan"),
            (" │ ", "dim"), ("Match Tags ", "bold white"), ("│ ", "dim"), ("━━▶", "bold yellow"),
            (" │ ", "dim"), ("Senior Popup  ", "bold yellow"), ("│ ", "dim"), ("━━▶", "bold magenta"),
            (" │ ", "dim"), ("0-Tool Draft ", "bold magenta"), ("│ ", "dim"), ("━━▶", "bold green"),
            (" │ ", "dim"), ("Total Confirm E2EE", "bold green"), ("│\n", "dim"),
            ("  │ ", "dim"), ("Secrets Redacted", "dim"), ("│     │ ", "dim"), ("or @handle ", "dim"),
            ("│     │ ", "dim"), ("Draft/Manual  ", "dim"), ("│     │ ", "dim"), ("No Repo/Bash ", "dim"),
            ("│     │ ", "dim"), ("Edit & Send +Skill", "dim"), ("│\n", "dim"),
            ("  ╰─────────────────╯     ╰────────────╯     ╰───────────────╯     ╰──────────────╯     ╰───────────────────╯", "dim"),
        )
    else:
        gates = Text.assemble(
            ("1. Gate 1 ", "bold cyan"), ("Redact secrets & You confirm\n", "dim"),
            ("   ▼ ", "dim"), ("Relay matches @handle or ?tags\n", "white"),
            ("2. Gate 2 ", "bold yellow"), ("Senior is asked -> Draft / Manual / Decline\n", "dim"),
            ("   ▼ ", "dim"), ("0-Tool Consultant Sandbox drafts (no repo / no bash)\n", "magenta"),
            ("3. Gate 3 ", "bold green"), ("Senior edits & approves -> E2EE reply (+ optional shared skill)", "dim"),
        )

    console.print(Panel(
        Group(
            Panel(local_tree, title="[bold bright_magenta] Local Swarm Nodes [/]", title_align="left",
                  border_style="magenta", box=box.ROUNDED, padding=(0, 1)),
            Panel(net_tree, title="[bold bright_cyan] Swax Network Nodes [/]", title_align="left",
                  border_style="cyan", box=box.ROUNDED, padding=(0, 1)),
            Panel(gates, title="[bold green] 🔒 How Asking Another Swax Works (3-Gate E2EE) [/]", title_align="left",
                  border_style="green", box=box.ROUNDED, padding=(0, 1)),
        ),
        title="[bold white] ⬡ SWAX LIVE TOPOLOGY [/]", title_align="left",
        border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1),
    ))


# ------------------------------------------------------------- agent output ---

def _short_path(path):
    """Show paths relative to the working directory ('.' for the project root)."""
    if not path:
        return "."
    try:
        rel = Path(path).resolve().relative_to(Path.cwd())
        return rel.as_posix() if str(rel) != "." else "."
    except (ValueError, OSError):
        return str(path)


def _tool_label(name, args):
    """One readable line describing a tool call."""
    if name == "bash":
        return args.get("command", "")
    if name == "powershell":
        return next(iter(str(args.get("script") or args.get("command") or "").splitlines()), "")
    if name == "bash_background":
        lbl = f"[{args['name']}] " if args.get("name") else ""
        return lbl + str(args.get("command", ""))
    if name in ("bash_status", "bash_kill"):
        return str(args.get("task_id", ""))
    if name == "bash_input":
        return f"{args.get('task_id', '')} ⇐ {args.get('text', '')!r}"
    if name == "bash_list":
        return "background processes"
    if name == "env_check":
        bins = args.get("binaries")
        return ", ".join(bins) if bins else "OS & dev CLI binaries"
    if name == "list_dir":
        return f"{_short_path(args.get('path', '.'))} (depth {args.get('depth', 2)})"
    if name == "repo_map":
        return f"AST symbols in {_short_path(args.get('path', '.'))}"
    if name in ("file_info", "delete_path"):
        extra = " (recursive)" if args.get("recursive") else ""
        return _short_path(args.get("path", "")) + extra
    if name == "multi_edit":
        edits = args.get("edits") or []
        return f"{_short_path(args.get('path', ''))} ({len(edits)} edits)"
    if name == "move_path":
        return f"{_short_path(args.get('src', ''))} → {_short_path(args.get('dst', ''))}"
    if name == "git_status":
        return "working tree"
    if name == "git_diff":
        bits = [b for b in (args.get("base"), "--staged" if args.get("staged") else "", args.get("path")) if b]
        return " ".join(bits) or "working tree"
    if name == "git_log":
        p = f" ({args['path']})" if args.get("path") else ""
        return f"last {args.get('limit', 15)} commits{p}"
    if name == "http_request":
        return f"{str(args.get('method', 'GET')).upper()} {args.get('url', '')}"
    if name == "open_page":
        n = len(args.get("steps") or [])
        return f"{args.get('url', '')}" + (f" ({n} step{'s' if n != 1 else ''})" if n else "")
    if name == "web_search":
        return f"\"{args.get('query', '')}\""
    if name == "web_fetch":
        return str(args.get("url", ""))[:80]
    if name == "read_file":
        label = _short_path(args.get("file_path", ""))
        if args.get("offset") or args.get("limit"):
            start = int(args.get("offset") or 1)
            label += f"  lines {start}–{start + int(args['limit']) - 1}" if args.get("limit") else f"  from line {start}"
        return label
    if name == "write_file":
        return args.get("file_path", "")
    if name == "str_replace":
        return args.get("path", "")
    if name == "read_skill":
        return args.get("name", "")
    if name == "grep":
        where = _short_path(args.get("path"))
        filt = f"  {args['glob']}" if args.get("glob") else ""
        return f"/{args.get('pattern', '')}/  in {where}{filt}"
    if name == "search_meaning":
        return f"\"{args.get('query') or args.get('file', '')}\""
    if name == "glob":
        where = _short_path(args.get("path"))
        return args.get("pattern", "") + (f"  in {where}" if where != "." else "")
    if name == "search_skills":
        return f"\"{args.get('query', '')}\""
    if name == "send_message":
        to = args.get("to", "")
        tags = f" [{args['tags']}]" if args.get("tags") else ""
        mode = " · wait" if args.get("wait") else ""
        return f"→ {to}{tags}{mode}"
    if name == "list_peers":
        return f"tag: {args['tag']}" if args.get("tag") else "local + Swax Network"
    if name == "spawn_agent":
        wt = "worktree" if args.get("worktree", True) else "shared folder"
        m = f" · {args['model']}" if args.get("model") else ""
        return f"{args.get('name', '')} ({wt}{m})"
    if name == "message_agent":
        return f"→ {args.get('name', '')} [{args.get('kind', 'prompt')}]"
    if name == "wait_for_agents":
        names = args.get("names") or []
        return ", ".join(str(n) for n in names)
    if name == "close_agent":
        return args.get("name", "")
    if name == "list_agents":
        return "swarm status"
    if name == "task":
        mode = args.get("mode", "explore")
        return f"[{mode}] {_fit(str(args.get('description', '')), 60)}"
    if name == "swarm_run":
        tasks = args.get("tasks") or []
        wt = " · worktree" if args.get("worktree") else ""
        return f"{len(tasks)} parallel worker(s){wt}"
    if name == "merge_agent":
        mode = "preview" if args.get("dry_run") else ("squash" if args.get("squash") else "merge")
        return f"{mode} swax/{args.get('name', '')}"
    if name == "board_read":
        return f"topic: {args['topic']}" if args.get("topic") else "all tasks & findings"
    if name == "board_add_task":
        return _fit(str(args.get("title", "")), 60)
    if name == "board_claim_task":
        return args.get("task_id") or "next open task"
    if name == "board_complete_task":
        return f"{args.get('task_id', '')} → {args.get('status', 'done')}"
    if name == "board_post_finding":
        return f"[{args.get('topic', 'general')}] {_fit(str(args.get('content', '')), 50)}"
    return json.dumps(args, ensure_ascii=False)


# Look of each tool: icon and colour (rich names; the live panel turns bright_blue into ansibrightblue).
TOOL_STYLES = {
    "bash":            {"icon": "❯", "colour": "blue"},
    "powershell":      {"icon": "❯", "colour": "bright_blue"},
    "bash_background": {"icon": "▶", "colour": "blue"},
    "bash_status":     {"icon": "◉", "colour": "blue"},
    "bash_input":      {"icon": "↵", "colour": "blue"},
    "bash_kill":       {"icon": "■", "colour": "red"},
    "bash_list":       {"icon": "≡", "colour": "blue"},
    "env_check":       {"icon": "⚙", "colour": "cyan"},
    "list_dir":        {"icon": "▤", "colour": "cyan"},
    "repo_map":        {"icon": "❖", "colour": "bright_cyan"},
    "file_info":       {"icon": "ⓘ", "colour": "cyan"},
    "read_file":       {"icon": "◧", "colour": "cyan"},
    "write_file":      {"icon": "✎", "colour": "magenta"},
    "str_replace":     {"icon": "⇄", "colour": "yellow"},
    "multi_edit":      {"icon": "⇄", "colour": "yellow"},
    "move_path":       {"icon": "↦", "colour": "yellow"},
    "delete_path":     {"icon": "✕", "colour": "red"},
    "read_skill":      {"icon": "✦", "colour": "green"},
    "search_skills":   {"icon": "⌕", "colour": "green"},
    "grep":            {"icon": "⌕", "colour": "bright_blue"},
    "glob":            {"icon": "⁂", "colour": "bright_blue"},
    "search_meaning":  {"icon": "≈", "colour": "bright_blue"},
    "git_status":      {"icon": "⎇", "colour": "green"},
    "git_diff":        {"icon": "±", "colour": "yellow"},
    "git_log":         {"icon": "◎", "colour": "green"},
    "http_request":    {"icon": "⇅", "colour": "bright_cyan"},
    "open_page":       {"icon": "◱", "colour": "bright_cyan"},
    "web_search":      {"icon": "🌐", "colour": "bright_cyan"},
    "web_fetch":       {"icon": "⤓", "colour": "bright_cyan"},
    "write_todos":     {"icon": "☑", "colour": "yellow"},
    "send_message":    {"icon": "⬡", "colour": "bright_cyan"},
    "list_peers":      {"icon": "◈", "colour": "bright_cyan"},
    "task":            {"icon": "↳", "colour": "bright_cyan"},
    "spawn_agent":     {"icon": "✚", "colour": "bright_magenta"},
    "message_agent":   {"icon": "⟫", "colour": "bright_magenta"},
    "wait_for_agents": {"icon": "⧗", "colour": "bright_magenta"},
    "list_agents":     {"icon": "◉", "colour": "bright_magenta"},
    "close_agent":     {"icon": "■", "colour": "bright_magenta"},
    "swarm_run":       {"icon": "⚡", "colour": "bright_magenta"},
    "merge_agent":     {"icon": "⎇", "colour": "green"},
    "board_read":      {"icon": "▦", "colour": "cyan"},
    "board_add_task":  {"icon": "✚", "colour": "yellow"},
    "board_claim_task":{"icon": "◈", "colour": "yellow"},
    "board_complete_task": {"icon": "✓", "colour": "green"},
    "board_post_finding":  {"icon": "✎", "colour": "bright_cyan"},
    "_":               {"icon": "◆", "colour": "white"},
}
LEXERS = {"py": "python", "js": "javascript", "mjs": "javascript", "ts": "typescript",
          "md": "markdown", "json": "json", "toml": "toml", "yml": "yaml", "yaml": "yaml",
          "html": "html", "css": "css", "ps1": "powershell", "sh": "bash", "bat": "batch"}
_EXIT_RE = re.compile(r"\n?\[exit code (-?\d+)\]\s*$")


def _lexer(path):
    return LEXERS.get(Path(path or "").suffix.lstrip(".").lower(), "text")


def _size(n):
    return f"{n} B" if n < 1024 else f"{n / 1024:.1f} KB"


def _head(text, verbose):
    """First PREVIEW_LINES lines (all when verbose) and how many were left out."""
    lines = text.splitlines()
    shown = lines if verbose else lines[:PREVIEW_LINES]
    return "\n".join(shown), len(lines) - len(shown)


def _more(hidden):
    return Text(f"… {hidden} more lines  (/verbose shows all)", style="dim italic")


def _badge(text, colour):
    return (f" {text} ", f"bold white on {colour}")


def _tool_body(name, args, result, verbose):
    """Return (body renderables, badge or None, failed) for a finished tool call."""
    failed = result.startswith(("Tool error", "Unknown tool", "Error", "Command timed out"))
    body, badge = [], None

    if name in ("bash", "powershell"):
        code_match = _EXIT_RE.search(result)
        output = _EXIT_RE.sub("", result)
        if code_match:
            failed, badge = True, _badge(f"exit {code_match.group(1)}", "red")
        elif output.endswith("[stopped by the user]"):
            badge = _badge("stopped", "yellow")
        elif re.search(r"(^|\n)Command timed out after \d+s: [^\n]*$", output):
            failed, badge = True, _badge("timeout", "red")
        elif output.startswith("Error: nothing was run"):
            badge = _badge("not run", "yellow")
        else:
            badge = _badge("exit 0", "green")
        cmd_str = args.get("command", "") if name == "bash" else args.get("script") or args.get("command", "")
        lang = "bash" if name == "bash" else "powershell"
        prompt_sym = "$ " if name == "bash" else "PS> "
        body.append(Syntax(f"{prompt_sym}{cmd_str}", lang, theme="monokai",
                           word_wrap=True, background_color="default"))
        text, hidden = _head(output, verbose)
        if text:
            body.append(Text(text, style="dim"))
        if hidden:
            body.append(_more(hidden))

    elif name == "read_file" and not failed:
        part = re.search(r"\n\[lines (\d+)-(\d+) of (\d+)\]$", result)
        content = result[:part.start()] if part else result
        lines = content.count("\n") + 1 if content else 0
        label = f"lines {part.group(1)}–{part.group(2)} of {part.group(3)}" if part else f"{lines} lines"
        badge = _badge(f"{label} · {_size(len(content.encode()))}", "dark_cyan")
        text, hidden = _head(content, verbose)
        if text:
            body.append(Syntax(text, _lexer(args.get("file_path")), theme="monokai",
                               line_numbers=True, word_wrap=True,
                               start_line=int(part.group(1)) if part else 1))
        if hidden:
            body.append(_more(hidden))

    elif name == "write_file" and not failed:
        content = args.get("content", "")
        badge = _badge(f"+{content.count(chr(10)) + 1} lines · {_size(len(content.encode()))}",
                       "magenta")
        text, hidden = _head(content, verbose)
        body.append(Syntax(text, _lexer(args.get("file_path")), theme="monokai",
                           line_numbers=True, word_wrap=True))
        if hidden:
            body.append(_more(hidden))

    elif name == "str_replace":
        failed = failed or not result.startswith("Replaced")
        badge = _badge("failed", "red") if failed else _badge("edited", "dark_orange")
        diff = Text()
        for line in str(args.get("old", "")).splitlines() or [""]:
            diff.append(f"- {line}\n", style="red")
        for line in str(args.get("new", "")).splitlines() or [""]:
            diff.append(f"+ {line}\n", style="green")
        diff.rstrip()
        body.append(diff)
        if failed:
            body.append(Text(result, style="red"))

    elif name == "read_skill" and not failed:
        lines = result.count("\n") + 1
        badge = _badge(f"skill loaded · {lines} lines", "green")
        if verbose:
            body.append(Syntax(result, "markdown", theme="monokai", word_wrap=True))
        else:
            first = next((l.strip() for l in result.splitlines() if l.strip().startswith("# ")), "")
            body.append(Text(f"Instructions loaded into the agent's context  {first}".rstrip(),
                             style="dim"))

    elif name == "grep" and not failed:
        lines = result.splitlines()
        header, rest = (lines[0], lines[1:]) if lines else ("", [])
        if header.startswith("No matches"):
            badge = _badge("no matches", "yellow")
            body.append(Text(header, style="yellow"))
        else:
            m = re.match(r"(\d+) match\w* in (\d+) file", header)
            f = re.match(r"(\d+) files? contains?", header)
            plural = lambda n, w: f"{n} {w}" + ("" if n == "1" else ("es" if w == "match" else "s"))
            badge = _badge(f"{plural(m.group(1), 'match')} · {plural(m.group(2), 'file')}" if m
                           else plural(f.group(1), "file") if f else "done", "blue")
            regex = None
            try:
                regex = re.compile(args.get("pattern", ""), re.IGNORECASE if args.get("ignore_case") else 0)
            except re.error:
                pass
            limit = len(rest) if verbose else PREVIEW_LINES
            out = Text()
            for i, line in enumerate(rest[:limit]):
                if line.startswith("  "):
                    number, _, text = line.strip().partition(": ")
                    out.append(f"  {number:>5} ", style="dim")
                    piece = Text(_fit(text, console.width - 14) if not verbose else text)
                    if regex:
                        piece.highlight_regex(regex, "bold black on yellow")
                    out.append(piece)
                else:
                    out.append(line, style="bold cyan")
                if i < min(limit, len(rest)) - 1:
                    out.append("\n")
            body.append(out)
            if "(showing" in header:
                body.append(Text("… " + header[header.index("(showing") + 1:].rstrip(")"), style="dim italic"))
            if len(rest) > limit:
                body.append(_more(len(rest) - limit))

    elif name == "glob" and not failed:
        lines = result.splitlines()
        if lines and lines[0].startswith("No files"):
            badge = _badge("no files", "yellow")
            body.append(Text(lines[0], style="yellow"))
        else:
            badge = _badge(lines[0].split(" match")[0] if lines else "0 files", "blue")
            files = lines[1:]
            limit = len(files) if verbose else PREVIEW_LINES
            out = Text()
            for i, name_ in enumerate(files[:limit]):
                folder, _, base = name_.rpartition("/")
                if folder:
                    out.append(folder + "/", style="dim")
                out.append(base, style="bold")
                if i < min(limit, len(files)) - 1:
                    out.append("\n")
            body.append(out)
            if len(files) > limit:
                body.append(_more(len(files) - limit))
            if "showing" in (lines[0] if lines else ""):
                body.append(Text("… capped; narrow the pattern to see the rest", style="dim italic"))

    elif name == "search_skills" and not failed:
        hits = _skill_hits(result)
        badge = _badge(f"{len(hits)} matches", "green") if hits else _badge("no matches", "yellow")
        if hits:
            shown = hits if verbose else hits[:6]
            body.append(_skill_lines(shown, console.width - 6, wrap=verbose))
            if len(shown) < len(hits):
                body.append(Text(f"… {len(hits) - len(shown)} more (/verbose to see all)", style="dim italic"))
        else:
            body.append(Text(result, style="yellow"))

    elif name == "git_diff" and not failed:
        if result == "(no diff)":
            badge = _badge("clean", "green")
            body.append(Text(result, style="dim"))
        else:
            added = sum(1 for l in result.splitlines() if l.startswith("+") and not l.startswith("+++"))
            removed = sum(1 for l in result.splitlines() if l.startswith("-") and not l.startswith("---"))
            badge = _badge(f"+{added} -{removed}", "dark_orange")
            text, hidden = _head(result, verbose)
            body.append(Syntax(text, "diff", theme="monokai", word_wrap=True, background_color="default"))
            if hidden:
                body.append(_more(hidden))

    elif name == "http_request" and not failed:
        m = re.match(r"HTTP (\d+)", result)
        code = int(m.group(1)) if m else 200
        badge = _badge(f"HTTP {code}", "green" if code < 400 else "red")
        text, hidden = _head(result, verbose)
        body.append(Text(text, style="cyan" if code < 400 else "red"))
        if hidden:
            body.append(_more(hidden))

    elif name == "send_message" and not failed:
        if result.startswith("[Swax Network · Confirmed Reply"):
            header, _, reply_md = result.partition("\n")
            badge = _badge("E2EE · Senior Confirmed", "green")
            body.append(Text(header.strip("[]"), style="bold green"))
            body.append(Markdown(reply_md.strip()))
        elif result.startswith("## Reply from "):
            badge = _badge("peer reply", "dark_cyan")
            body.append(Markdown(result))
        elif result.startswith(("Cancelled", "Swax Network (")):
            badge = _badge("not sent", "yellow")
            body.append(Text(result, style="yellow"))
        else:
            badge = _badge("delivered", "dark_cyan")
            body.append(Text(result, style="dim"))

    elif name == "task" and not failed:
        mode = args.get("mode", "explore")
        is_partial = result.startswith("(stopped after ") or result.startswith("(subagent timed out")
        badge = _badge(f"subagent · {mode}" + (" (partial)" if is_partial else ""),
                       "yellow" if is_partial else "dark_cyan")
        body.append(Markdown(result))

    elif name in ("wait_for_agents", "list_peers", "list_agents") and not failed:
        badge = _badge("done", "dark_magenta" if name != "list_peers" else "dark_cyan")
        text, hidden = _head(result, verbose)
        body.append(Markdown(text) if name == "wait_for_agents" else Text(text, style="cyan" if name == "list_peers" else "white"))
        if hidden:
            body.append(_more(hidden))

    else:
        text, hidden = _head(result, verbose)
        body.append(Text(text or "(no output)", style="red" if failed else "dim"))
        if hidden:
            body.append(_more(hidden))
        if failed:
            badge = _badge("error", "red")

    return body, badge, failed


def show_step(step, tool_count):
    """A divider before the tools of one model step."""
    plural = "s" if tool_count != 1 else ""
    console.print(Rule(Text(f"◆ step {step} · {tool_count} tool call{plural}", style="bold"),
                       style="dim", align="left"))


def show_tool_call(name, args, result, seconds, verbose=False, index=1, total=1):
    body, badge, failed = _tool_body(name, args, result, verbose)
    style = TOOL_STYLES.get(name, TOOL_STYLES["_"])
    colour = "red" if failed else style["colour"]
    status = ("✗", "red") if failed else ("✓", "green")

    title = Text.assemble((f" {status[0]} ", f"bold {status[1]}"),
                          (f"{style['icon']} {name}", f"bold {colour}"), "  ",
                          (_fit(_tool_label(name, args), 70), "cyan"))
    subtitle = Text.assemble(*([badge, " "] if badge else []),
                             (f"{seconds:.1f}s", "dim"),
                             (f" · {index}/{total}" if total > 1 else "", "dim"))
    console.print(Panel(Group(*body) if body else Text("(no output)", style="dim"),
                        title=title, title_align="left", subtitle=subtitle, subtitle_align="right",
                        border_style=colour, box=box.ROUNDED, padding=(0, 1)))


def show_offloaded(info):
    """One line under a tool panel: the full result went to the scratchpad."""
    console.print(Text.assemble(
        ("  ↳ ", "dim"), ("scratch ", "bold magenta"),
        (f"{_size(info['bytes'])} · {info['lines']} lines saved to ", "dim"),
        (info["path"], "magenta"),
        ("  · the model sees a 30-line preview", "dim")))


def show_scratch(folder, files, plan):
    """/scratch: this session's saved outputs and the top of plan.md."""
    if not files:
        info(f"Scratch folder {folder} is empty: nothing over 4 KB saved yet and no plan.md.")
        return
    console.print(Text.assemble(("Scratchpad  ", "bold magenta"), (folder, "dim")))
    table = Table(header_style="bold magenta")
    table.add_column("file", style="bold")
    table.add_column("size", justify="right", style="dim")
    for path, size in files:
        table.add_row(path.rsplit("/", 1)[-1], _size(size))
    console.print(table)
    if plan:
        console.print(Panel(Markdown(plan), title=" plan.md · shown to the model every call ",
                            title_align="left", border_style="magenta", box=box.ROUNDED))


def show_tool_skipped(name, args):
    style = TOOL_STYLES.get(name, TOOL_STYLES["_"])
    console.print(Text.assemble(("  ⏭ skipped  ", "bold yellow"), (f"{style['icon']} {name}", "bold"),
                                "  ", (_fit(_tool_label(name, args), 70), "dim"),
                                ("   you steered before it ran", "dim italic")))


def show_thought(content):
    """What the model says it is about to do, before it calls tools."""
    console.print(Text(f"  {content.strip()}", style="italic"))


def show_answer(content):
    if content.startswith("[Swax Network · Confirmed Reply"):
        header, _, reply_md = content.partition("\n")
        console.print(Panel(Markdown(reply_md.strip()),
                            title=f"[bold green] ⬡ {header.strip('[]')} [/]",
                            subtitle="[bold green] 🔒 E2EE · Total Confirmed [/]",
                            title_align="left", subtitle_align="right",
                            border_style="bright_green", box=box.ROUNDED, padding=(1, 2)))
        return
    console.print(Panel(Markdown(content), title="[bold bright_green] ✦ swax [/]", title_align="left",
                        border_style="green", box=box.ROUNDED, padding=(1, 2)))


_AGENT_COLOURS = ["cyan", "green", "magenta", "yellow", "bright_blue", "bright_red"]


def _agent_colour(name):
    return _AGENT_COLOURS[sum(map(ord, name)) % len(_AGENT_COLOURS)]


def tool_summary(name, args):
    style = TOOL_STYLES.get(name, TOOL_STYLES["_"])
    return f"{style['icon']} {name}  {_fit(_tool_label(name, args), 70)}"


def show_subagent_report(sub_id, mode, model_name, steps, seconds, report, *, partial=False, kept=False):
    tag = " (partial)" if partial else ""
    extra = " · added to main context" if kept else " · main context untouched"
    subtitle = f" {short_model(model_name)} · {steps} step{'s' if steps != 1 else ''} · {seconds:.1f}s{extra} "
    console.print(Panel(
        Markdown(report),
        title=f"[bold bright_cyan] ↳ subagent {sub_id} · {mode}{tag} [/]",
        subtitle=f"[dim]{subtitle}[/]",
        title_align="left", subtitle_align="right",
        border_style="yellow" if partial else "cyan", box=box.ROUNDED, padding=(0, 1),
    ))


def show_agent_line(name, icon, text, dim=False):
    """One line of a helper agent's activity, under the main agent's panels."""
    text = " ".join(str(text).split())
    console.print(Text.assemble((f"  ⟫ {name} ", f"bold {_agent_colour(name)}"), (f"{icon} ", _agent_colour(name)),
                                (_fit(text, 150), "dim" if dim else "")))


def show_remote(header, text, hint=""):
    """Something another person wrote: all of it, and never read as styling."""
    info(header)
    console.print(Text("  " + str(text).replace("\n", "\n  ")))
    if hint:
        info(f"  {hint}")


def show_question(title, text, options, notes, hint, *, danger=False):
    """A question that waits for an answer (questions.py). What it is about is never read as styling."""
    colour = "red" if danger else "yellow"
    card = Text(("⚠ " if danger else "? ") + title + "\n", style=f"bold {colour}")
    card.append("  " + text.strip().replace("\n", "\n  "), style="not bold default")
    for n, option in enumerate(options, 1):
        card.append(f"\n  {n}. {option}", style="not bold cyan")
    for note in notes:
        card.append(f"\n  {note}", style="not bold dim default")
    card.append(f"\n  {hint}", style="bold default")
    console.print()
    console.print(card)


def show_chat(name, text, *, mine=False, hint=""):
    """One chat message. The text is another person's, so it is never read as styling."""
    line = Text(f"{name}: ", style="bold cyan" if mine else "bold magenta")
    line.append(str(text).replace("\n", "\n  "), style="not bold default")
    if hint:
        line.append(f"   ({hint})", style="not bold dim")
    console.print(line)


def show_agents(rows):
    """/agents: every session in the hub."""
    table = Table(header_style="bold magenta", box=box.SIMPLE_HEAD)
    for col in ("agent", "model", "state", "folder"):
        table.add_column(col, overflow="fold")
    for r in rows:
        table.add_row(Text(r["name"], style=f"bold {_agent_colour(r['name'])}"), r["model"], r["state"], r["root"])
    console.print(table)


def show_todos(todos):
    """The agent's plan: done, the one in progress, still to do."""
    if not todos:
        info("No todo list. The agent makes one with write_todos for tasks with more than 3 steps.")
        return
    done = sum(1 for t in todos if t["status"] == "done")
    lines = []
    for t in todos:
        if t["status"] == "done":
            lines.append(Text.assemble(("  ✓ ", "green"), (t["content"], "dim strike")))
        elif t["status"] == "in_progress":
            lines.append(Text.assemble(("  ◐ ", "bold yellow"), (t["activeForm"] or t["content"], "bold yellow")))
        else:
            lines.append(Text.assemble(("  ○ ", "dim"), t["content"]))
    console.print(Panel(Group(*lines), title=f" ☑ todos · {done}/{len(todos)} done ", title_align="left",
                        border_style="yellow", box=box.ROUNDED, padding=(0, 1)))


def show_steer_queued(text):
    console.print(Text.assemble(("  ⇢ steer queued: ", "bold yellow"), (text, "yellow"),
                                ("  (added when the current tool or model call ends)", "dim")))


def show_btw_queued(text):
    console.print(Text.assemble(("  ✚ note queued: ", "bold green"), (text, "green"),
                                ("  (added after this step's tools finish, nothing skipped)", "dim")))


def show_injected(steers, notes):
    for text in steers:
        console.print(Text.assemble(("  ↳ steer sent to the model: ", "bold yellow"), (text, "yellow")))
    for text in notes:
        console.print(Text.assemble(("  ↳ note sent to the model: ", "bold green"), (text, "green")))


def show_followup_queued(text):
    console.print(Text.assemble(("  ↪ follow-up queued: ", "bold cyan"), (text, "cyan"),
                                ("  (runs after the final answer)", "dim")))


def show_followup_start(text):
    console.print(Rule(style="dim"))
    console.print(Text.assemble(("↪ follow-up: ", "bold cyan"), (text, "")))


def show_pending(steers, notes, followups):
    if not steers and not notes and not followups:
        console.print("[dim]Nothing queued.[/]")
        return
    table = Table(show_header=True, header_style="bold cyan", box=None, padding=(0, 2))
    table.add_column("queue")
    table.add_column("#", justify="right")
    table.add_column("message")
    for i, text in enumerate(steers, 1):
        table.add_row("[yellow]steer[/]", str(i), text)
    for i, text in enumerate(notes, 1):
        table.add_row("[green]btw[/]", str(i), text)
    for i, text in enumerate(followups, 1):
        table.add_row("[cyan]follow-up[/]", str(i), text)
    console.print(table)


def show_stopping(dropped_steers, dropped_notes, dropped_followups):
    extra = []
    if dropped_steers:
        extra.append(f"{dropped_steers} steer")
    if dropped_notes:
        extra.append(f"{dropped_notes} note")
    if dropped_followups:
        extra.append(f"{dropped_followups} follow-up")
    dropped = f" Dropped queued: {', '.join(extra)}." if extra else ""
    console.print(f"[yellow]Stopping after the current step… (a model call or command "
                  f"that is already running finishes first).{dropped}[/]")


def show_stopped():
    console.print("\n[yellow]Stopped this task. Type a new prompt.[/]")


def show_step_limit(max_steps, why=""):
    console.print(f"[yellow]Paused after {max_steps} steps. {why} The work so far is kept: say \"continue\" to go on.[/]")


def show_model_error(exc):
    from swarm.resilience import explain
    detail = f"{type(exc).__name__}: {exc}"
    help_text = explain(exc)
    body = Text.assemble((help_text, "bold"), "\n", (detail[:400], "dim")) if help_text else Text(detail)
    console.print(Panel(body, title="[bold red]Model error[/]",
                        title_align="left", border_style="red"))


def _ctx_colour(used, budget):
    share = used / budget if budget else 0
    return "red" if share >= 0.8 else "yellow" if share >= 0.6 else "green"


def show_turn_stats(turn, seconds, steps, model, context=None):
    ctx = ()
    if context:
        used, budget = context
        ctx = ((" · ", "dim"), (f"context {used / 1000:.1f}k/{budget // 1000}k", _ctx_colour(used, budget)))
    console.print(Text.assemble(
        ("  ", ""),
        (f"{steps} step{'s' if steps != 1 else ''}", "dim"), (" · ", "dim"),
        (f"{seconds:.1f}s", "dim"), (" · ", "dim"),
        (f"in {turn['prompt']:,}", "dim"), (" · ", "dim"),
        (f"out {turn['completion']:,}", "dim"), (" · ", "dim"),
        (f"reasoning {turn['reasoning']:,}", "dim"), (" · ", "dim"),
        (short_model(model), "dim"),
        *ctx,
    ))


def show_compacted(report, budget, verbose=False):
    """Panel shown when compaction ran at checkpoint ①."""
    k = lambda n: f"{n / 1000:.1f}k"
    rows = Text()
    if report["trimmed"]:
        rows.append("Level 1 · trim       ", "bold magenta")
        rows.append(f"{report['trimmed']} old tool outputs → stubs pointing to scratch files  "
                    f"({k(report['before'])} → {k(report['after_trim'])})\n", "")
    elif report["forced"]:
        rows.append("Level 1 · trim       ", "bold magenta")
        rows.append("nothing old enough to trim\n", "dim")
    summary = report["summarized"]
    if summary:
        rows.append("Level 2 · summarize  ", "bold magenta")
        rows.append(f"{summary['messages']} old messages → 1 summary  "
                    f"({k(report['after_trim'])} → {k(report['after'])})\n", "")
    elif report["error"]:
        rows.append("Level 2 · summarize  ", "bold red")
        rows.append(f"failed, kept the trimmed history: {report['error'][:200]}\n", "red")
    elif report["forced"]:
        rows.append("Level 2 · summarize  ", "bold magenta")
        rows.append("too little old history to summarize\n", "dim")
    rows.rstrip()
    body = [rows]
    if summary:
        text = summary["summary"]
        if not verbose:
            lines = text.splitlines()
            text = "\n".join(lines[:8]) + (f"\n\n*… {len(lines) - 8} more lines (/verbose shows all)*"
                                            if len(lines) > 8 else "")
        body.append(Panel(Markdown(text), border_style="dim", box=box.ROUNDED, title=" summary ",
                          title_align="left"))
    title = " ◇ context compacted " + ("(/compact) " if report["forced"] else "(automatic) ")
    subtitle = f" {k(report['before'])} → {k(report['after'])} of {budget // 1000}k "
    console.print(Panel(Group(*body), title=title, title_align="left", subtitle=subtitle,
                        subtitle_align="right", border_style="magenta", box=box.ROUNDED))


def show_compact_queued(focus):
    info("Compaction queued: it runs at the next checkpoint, before the next model call"
         + (f" (focus: {focus})" if focus else "") + ".")


def show_context(parts, budget, trim_at, summarize_at, measured, messages, live):
    """/context: what fills the context window, as a bar and a table."""
    used = sum(parts.values())
    width = max(20, min(60, console.width - 20))
    colours = {"system prompt": "blue", "tool schemas": "bright_blue", "your prompts": "green",
               "agent replies + tool calls": "cyan", "tool results": "yellow",
               "trimmed stubs": "magenta", "summary": "bright_magenta"}
    bar = Text()
    filled = 0
    for name, tokens in parts.items():
        cells = round(tokens / budget * width)
        cells = min(cells, width - filled)
        bar.append("█" * cells, colours[name])
        filled += cells
    marks = {int(width * trim_at): "▲", int(width * summarize_at): "▲"}
    for i in range(filled, width):
        bar.append(marks.get(i, "·"), "yellow" if i == int(width * trim_at) else
                   "red" if i == int(width * summarize_at) else "dim")
    console.print(Text.assemble(("Context  ", "bold"), (f"{used:,} / {budget:,} tokens ", _ctx_colour(used, budget)),
                                (f"({used * 100 // budget}%)", "dim")))
    console.print(Text.assemble(("  ", ""), bar))
    console.print(Text(f"  ▲ trim at {int(trim_at * 100)}% · ▲ summarize at {int(summarize_at * 100)}%", style="dim"))
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column()
    table.add_column(justify="right")
    table.add_column(justify="right")
    for name, tokens in parts.items():
        if tokens:
            table.add_row(Text.assemble(("■ ", colours[name]), name), f"{tokens:,}", f"{100 * tokens / budget:.1f}%")
    table.add_row(Text("· free space", style="dim"), f"{max(0, budget - used):,}", f"{100 * max(0, budget - used) / budget:.1f}%")
    console.print(table)
    note = f"  {messages} messages in history · estimate calibrated on the last call"
    if measured:
        note += f" (it measured {measured:,} tokens)"
    console.print(Text(note, style="dim"))
    console.print(Panel(Text(live, style="dim"), title=" live block · added to every request, not saved ",
                        title_align="left", border_style="dim", box=box.ROUNDED))


# ----------------------------------------------------------- command output ---

def show_help(commands):
    """commands: list of (name, description, when) tuples, rendered in categorized sections."""
    groups = [
        ("◆ Model & keys",                 ["/model", "/effort", "/list", "/provider", "/borrow"]),
        ("⚡ While the agent works",        ["/steer", "/btw", "/followup", "/pending", "/stop"]),
        ("✎ Coding",                       ["/init", "/plan", "/review", "/diff", "/todos", "/rewind"]),
        ("◇ Context",                      ["/context", "/compact", "/scratch", "/memory", "/skills", "/lsp", "/tools", "/mcp"]),
        ("⬡ Agents & swarm",               ["/subagent", "/spawn", "/to", "/agents", "/close", "/swarm", "/merge",
                                             "/board", "/autopilot"]),
        ("● Session",                      ["/status", "/cost", "/sessions", "/resume", "/export", "/verbose",
                                             "/clear", "/help", "/exit"]),
        ("⛨ Safety",                       ["/permissions", "/sandbox", "/docker", "/guardrails", "/hooks"]),
        ("⚙ Dev tools & network",          ["/doctor", "/eval", "/replay", "/opik", "/bench", "/update", "/web", "/net"]),
    ]
    by_name = {name: (desc, when) for name, desc, when in commands}
    sections = []
    seen = set()
    for heading, names in groups:
        rows = [(n, *by_name[n]) for n in names if n in by_name]
        if not rows:
            continue
        seen.update(n for n, _, _ in rows)
        tbl = Table(show_header=False, box=None, padding=(0, 2), expand=True)
        tbl.add_column(style="bold bright_cyan", width=12, no_wrap=True)
        tbl.add_column(ratio=1)
        tbl.add_column(style="dim", justify="right", no_wrap=True)
        for name, desc, when in rows:
            tbl.add_row(name, Text(desc), when)
        sections.append(Text(heading, style="bold bright_magenta"))
        sections.append(tbl)
        sections.append(Text())

    extra = [(n, d, w) for n, d, w in commands if n not in seen]
    if extra:
        tbl = Table(show_header=False, box=None, padding=(0, 2), expand=True)
        tbl.add_column(style="bold bright_cyan", width=12, no_wrap=True)
        tbl.add_column(ratio=1)
        tbl.add_column(style="dim", justify="right", no_wrap=True)
        for name, desc, when in extra:
            tbl.add_row(name, Text(desc), when)
        sections.append(tbl)

    net_examples = Text.assemble(
        ("Tip: ", "bold cyan"),
        ("run ", "dim"), ("/<command> --describe", "bold white"),
        (" on any command for detailed usage, flags & examples  ·  e.g. ", "dim"),
        ("/net --describe", "white"), (" · ", "dim"), ("/swarm --describe", "white"),
    )
    sections.append(net_examples)
    console.print(Panel(Group(*sections), title="[bold white] ✦ SWAX COMMANDS [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(1, 2)))


def show_command_describe(doc):
    """Render a detailed `--describe` guide card (summary, usage, flags, examples, tips) for one slash command."""
    blocks = []
    when_badge = f"  [{doc['when']}]" if doc.get("when") else ""
    alias_str = f"  ·  aliases: {', '.join(doc['aliases'])}" if doc.get("aliases") else ""
    blocks.append(Text.assemble((doc["summary"], "white")))
    blocks.append(Text())
    blocks.append(Text.assemble(("Usage: ", "bold cyan"), (doc["usage"], "bold bright_white"), (when_badge, "dim"), (alias_str, "dim")))

    if doc.get("options"):
        blocks.append(Text())
        blocks.append(Text("Options & Subcommands", style="bold bright_magenta"))
        opt_tbl = Table(show_header=False, box=None, padding=(0, 2), expand=True)
        opt_tbl.add_column(style="bold bright_cyan", no_wrap=False, ratio=2)
        opt_tbl.add_column(ratio=3)
        for flag, desc in doc["options"]:
            opt_tbl.add_row(Text(flag), Text(desc))
        blocks.append(opt_tbl)

    if doc.get("examples"):
        blocks.append(Text())
        blocks.append(Text("Examples", style="bold green"))
        ex_tbl = Table(show_header=False, box=None, padding=(0, 2), expand=True)
        ex_tbl.add_column(style="bold white", ratio=3)
        ex_tbl.add_column(style="dim", ratio=3)
        for cmd_ex, why in doc["examples"]:
            ex_tbl.add_row(Text(cmd_ex), Text(f"# {why}"))
        blocks.append(ex_tbl)

    if doc.get("tips"):
        blocks.append(Text())
        blocks.append(Text.assemble(("Tip: ", "bold yellow"), (doc["tips"], "dim")))

    console.print(Panel(
        Group(*blocks),
        title=f"[bold bright_cyan] 📖 {doc['name']} --describe [/]",
        title_align="left",
        border_style="bright_cyan",
        box=box.ROUNDED,
        padding=(1, 2),
    ))


def show_models(models, active):
    table = Table(title="Models", title_justify="left", header_style="bold cyan")
    table.add_column("key")
    table.add_column("model id")
    for key, model_id in models.items():
        mark = " [green]● active[/]" if model_id == active else ""
        table.add_row(key, model_id + mark)
    console.print(table)
    console.print("[dim]Switch with /model <key> or /model <full OpenRouter id>[/]")


def show_usage(totals, message_count):
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="bold cyan", justify="right")
    table.add_column(justify="right")
    table.add_row("model calls", f"{totals['calls']:,}")
    table.add_row("input tokens", f"{totals['prompt']:,}")
    table.add_row("output tokens", f"{totals['completion']:,}")
    table.add_row("reasoning tokens", f"{totals['reasoning']:,}")
    table.add_row("cached tokens", f"{totals['cached']:,}")
    table.add_row("messages in history", f"{message_count:,}")
    if "cost_usd" in totals:
        from swarm.costs import spend
        table.add_row("estimated cost", spend(totals["cost_usd"], totals.get("unpriced", 0)))
    if totals.get("cache_saved_usd"):
        table.add_row("cache savings", f"[green]${totals['cache_saved_usd']:.4f}[/]")
    console.print(Panel(table, title="[bold]Session usage[/]", title_align="left", border_style="cyan"))


def show_lsp(rows, here, on, editor):
    if not on:
        warn("Off: SWAX_LSP=off is set. Files are written as the model gives them.")
        return
    table = Table(box=None, padding=(0, 2, 0, 0))
    for head in ("Language", "Server", "Without it", "Get one"):
        table.add_column(head, overflow="fold")
    for r in sorted(rows, key=lambda r: not here & set(r.suffixes)):
        used = bool(here & set(r.suffixes))
        table.add_row(Text(r.languages, style="bold" if used else "dim"), Text(f"✓ {r.server}", style="green") if r.server else Text("none", style="yellow" if used else "dim"),
                      Text(r.programs or "-", style="dim"), Text("" if r.server else r.get, style="cyan" if used else "dim"))
    console.print(table)
    info(("In VS Code the editor lays out and checks first, then these. " if editor else "") + "Bold: in this project. Each file swax writes is laid out and checked before anything is run.")


def show_skills(cat):
    """All of one project, by where they are from. The model sees the first two groups with their descriptions."""
    from swarm import paths

    for source, title, empty in (("project", "This project", "none yet: .agent/skills/<name>/SKILL.md, or .claude/skills"),
                                 ("mine", f"Yours, for all projects ({paths.own_skills_dir()})", "none yet: /skills add <name> copies one there")):
        names = cat.of(source)
        console.print(Text(f"{title}: ", style="bold").append(str(len(names)) if names else empty, style="" if names else "dim"))
        if names:
            console.print(_skill_lines([(n, source, " ".join(str(cat.skills[n].get("description", "")).split())) for n in names], console.width))
    shipped, others = sorted(cat.of("swax")), cat.of("home")
    if all_of_swax := sorted(cat.shipped - set(cat.off)):
        also = len(all_of_swax) - len(shipped)
        console.print(Text(f"Come with swax: {len(all_of_swax)}", style="bold").append(f"  {also} of them you have yourself too: yours are used" if also else "", style="dim"))
        console.print(Text("  " + ", ".join(all_of_swax), style="green"))
    if others:
        console.print(Text(f"Of Claude Code, Codex and others on this computer: {len(others)}", style="bold"))
    if cat.off:
        console.print(Text(f"Turned off: {len(cat.off)}", style="bold").append("  " + _fit(", ".join(sorted(cat.off)), 300), style="dim"))
    info("swax uses one by itself when it fits. /<name> starts one, /skills <words> searches all, "
         "/skills add <name> [--project] copies one to change it, /skills off <name> turns it off.")


def _skill_hits(result):
    """Parse search_skills output into (name, source, description) tuples."""
    hits = []
    for line in result.splitlines():
        if line.startswith("- "):
            head, _, desc = line[2:].partition(": ")
            skill, _, src = head.partition(" [")
            hits.append((skill, src.rstrip("]"), desc))
    return hits


def _skill_lines(hits, width, wrap=False):
    """One line per skill: ★ marks this project's own skills."""
    name_w = max(len(h[0]) for h in hits) + 2
    narrow = width - name_w < 30           # an editor's side bar: the description goes under the name
    out = Text()
    for i, (skill, src, desc) in enumerate(hits):
        mark = "★ " if src in ("project", "mine") else "  "
        out.append(mark, style="yellow")
        out.append(skill + "\n    " if narrow else skill.ljust(name_w), style="bold green")
        out.append(desc if wrap else _fit(desc, max(10, width - (6 if narrow else name_w + 2))), style="dim")
        if i < len(hits) - 1:
            out.append("\n")
    return out


def show_skill_search(result):
    hits = _skill_hits(result)
    if not hits:
        warn(result)
        return
    console.print(Text(result.splitlines()[0].split(" (")[0], style="bold"))
    console.print(_skill_lines(hits, console.width))
    info("★ = yours or the project's · /<name> starts one, or swax takes it when it fits")


# ------------------------------------------------------------------- input ---

def show_mcp(servers, config_path=None):
    """/mcp: live health, discovered tools, calls, and errors for every MCP server."""
    if not servers:
        hint = f" ({config_path})" if config_path else ""
        info(f"No MCP servers configured{hint}. Add one live with:\n"
             "  /mcp add <name> <https://url/mcp>   or   /mcp add <name> <command> [args...]")
        return
    table = Table(header_style="bold magenta", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("server", style="bold")
    table.add_column("kind")
    table.add_column("status")
    table.add_column("tools", overflow="fold")
    table.add_column("calls", justify="right")
    for s in servers:
        st = s.get("status", "idle")
        st_cell = {"connected": "[green]● connected[/]", "offline": "[red]✗ offline[/]"}.get(st, f"[dim]○ {st}[/]")
        if s.get("error") and st == "offline":
            detail = f"[red]{_fit(s['error'], 80)}[/]"
        elif s.get("tools"):
            detail = ", ".join(s["tools"][:8]) + (f" (+{len(s['tools']) - 8} more)" if len(s["tools"]) > 8 else "")
        else:
            detail = f"[dim]{s['target']}[/]"
        if s.get("warning"):
            detail += f"\n[yellow]⚠ {escape(s['warning'])}[/]"
        calls_s = f"{s.get('calls', 0)}" + (f" [red]({s['errors']} err)[/]" if s.get("errors") else "")
        table.add_row(s["name"], s["kind"], st_cell, detail, calls_s)
    tip = Text("Commands: /mcp add <name> <url|cmd...> · /mcp reconnect <name> · /mcp remove <name> · /mcp reload", style="dim")
    console.print(Panel(Group(table, tip), title="[bold magenta] 🔌 MCP Servers [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


def show_tools(sources, skill_tools):
    """/tools: every tool source, including discovered MCP tool names and status."""
    table = Table(header_style="bold cyan", title="Tools", title_justify="left", title_style="bold")
    table.add_column("source", style="bold")
    table.add_column("kind")
    table.add_column("tools / target", overflow="fold")
    kinds = {"local": "[green]local[/]", "stdio": "[yellow]MCP stdio[/]", "http": "[magenta]MCP http[/]"}
    for s in sources:
        if s["kind"] != "local" and s.get("status") == "offline":
            detail = f"[red]offline[/] ({_fit(s.get('error', ''), 70)})"
        elif s["tools"]:
            detail = ", ".join(s["tools"])
        else:
            detail = f"[dim]{s['target']}[/]  (tools named {s['name']}_…)"
        table.add_row(s["name"], kinds.get(s["kind"], s["kind"]), detail)
    table.add_row("skills", "[green]context[/]", ", ".join(skill_tools))
    console.print(table)
    if not any(s["kind"] != "local" for s in sources):
        console.print("[dim]No MCP servers yet. Add live with /mcp add <name> <url|cmd...> or edit .agent/mcp.json + /mcp reload.[/]")


def show_net_peers(my_address, relay_url, status, peers):
    table = Table(header_style="bold cyan",
                  title=f"Swax Network · {my_address} ({status}) · {relay_url}",
                  title_justify="left", title_style="bold")
    table.add_column("address", style="bold")
    table.add_column("role")
    table.add_column("status")
    table.add_column("tags")
    table.add_column("helped", justify="right")
    for p in peers:
        addr = p["address"] + (" [green](you)[/]" if p["address"] == my_address else "")
        role = "[magenta]senior[/]" if p.get("role") == "senior" else "dev"
        st = p.get("status", "online")
        st_cell = {"online": "[green]online[/]", "idle-only": "[yellow]idle-only[/]",
                   "dnd": "[dim]dnd[/]"}.get(st, st)
        tags_s = ", ".join(p.get("tags") or []) or "[dim]general[/]"
        table.add_row(addr, role, st_cell, tags_s, str(p.get("approved_count", 0)))
    console.print(table)
    if all(p["address"] == my_address for p in peers):
        info("Nobody to show. People are only listed if they chose to be found, or are your friends.")


def show_sandbox(info):
    """/sandbox: OS kind, active backend, network policy, and all detected backends (workspace + system)."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("backend", style="bold")
    table.add_column("type")
    table.add_column("source")
    table.add_column("status")
    table.add_column("detail", overflow="fold")
    for name, meta in info["backends"].items():
        active = " [bold green]◀ active[/]" if name == info["active"] else ""
        avail = meta.get("available", False)
        exec_ok = meta.get("executable", avail)
        if avail and exec_ok:
            st = "[green]● ready[/]"
        elif avail:
            st = "[yellow]◐ found[/]"
        else:
            st = "[dim]○ unavailable[/]"
        src = meta.get("source") or ""
        src_cell = {"workspace": "[bold bright_cyan]workspace[/]", "home": "[cyan]~/.swax[/]",
                    "system": "[dim]system[/]", "env": "[magenta]env[/]", "built-in": "[dim]built-in[/]"}.get(src, "[dim]—[/]")
        table.add_row(name + active, meta["kind"], src_cell, st, meta["detail"])
    header = Text.assemble(
        ("OS: ", "bold cyan"), (info["os"], "bold white"),
        ("   ·   mode: ", "dim"), (info["mode"], "bold yellow"),
        ("   ·   active: ", "dim"), (info["active"], "bold green" if info["active"] != "off" else "bold red"),
        ("   ·   network: ", "dim"), (info["network"], "green" if info["network"] == "blocked" else "yellow"),
    )
    tip = Text(
        "Switch: /sandbox auto | gvisor | microvm | docker | bubblewrap | seatbelt | os | workspace | off\n"
        "Options: /sandbox net on|off  ·  /sandbox image <docker-image>  ·  /sandbox refresh",
        style="dim",
    )
    console.print(Panel(Group(header, table, tip), title="[bold green] 🛡 Execution Sandbox [/]",
                        title_align="left", border_style="green", box=box.ROUNDED, padding=(0, 1)))


def show_sessions(records, *, active_id="", all_projects=False, home_dir=""):
    """/sessions: saved persistent sessions stored in ~/.swax/sessions."""
    from swarm.sessions import local_time
    if not records:
        scope = "across this PC" if all_projects else "for this folder"
        info(f"No saved sessions {scope} yet. Sessions auto-save under {home_dir or '~/.swax/sessions'} after each turn.")
        return
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("session id", style="bold bright_cyan", no_wrap=True)
    table.add_column("title", overflow="fold")
    table.add_column("model", no_wrap=True)
    table.add_column("turns", justify="right", no_wrap=True)
    if all_projects:
        table.add_column("folder", style="dim", overflow="fold")
    table.add_column("updated", style="dim", no_wrap=True)
    for r in records:
        sid = r.session_id + (" [green]◀ current[/]" if r.session_id == active_id else "")
        row = [sid, _fit(r.title, 60), short_model(r.model), str(r.turns)]
        if all_projects:
            row.append(_fit(r.root, 36))
        row.append(local_time(r.updated_at))
        table.add_row(*row)
    tip = Text(
        "Commands: /resume <id|latest>  ·  /sessions --all  ·  /sessions save [title]  ·  /sessions delete <id>  ·  /sessions paths",
        style="dim",
    )
    title = "[bold cyan] 💾 Saved Sessions (All Folders) [/]" if all_projects else "[bold cyan] 💾 Saved Sessions (This Folder) [/]"
    console.print(Panel(Group(table, tip), title=title, title_align="left",
                        border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_swarm_results(results):
    """/swarm: summary table + concise per-worker output cards for a parallel fan-out."""
    table = Table(header_style="bold magenta", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("worker", style="bold bright_magenta", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("time", justify="right", no_wrap=True)
    table.add_column("branch", style="cyan", no_wrap=True)
    table.add_column("summary", overflow="fold")
    for r in results:
        ok_st = r.get("outcome") == "done" and not r.get("error")
        st = "[green]✓ done[/]" if ok_st else f"[red]✗ {r.get('outcome', 'error')}[/]"
        body = r.get("error") or r.get("answer") or "(no answer)"
        first = " ".join(str(body).strip().splitlines())
        table.add_row(r["name"], st, f"{r.get('seconds', 0):.1f}s", r.get("branch") or "[dim]shared[/]", _fit(first, 140))
    ok_cnt = sum(1 for r in results if r.get("outcome") == "done" and not r.get("error"))
    tip = Text("Inspect shared findings with /board · Merge a worktree branch with /merge <worker> [--dry-run | --squash]", style="dim")
    console.print(Panel(Group(table, tip),
                        title=f"[bold magenta] ⚡ Parallel Swarm ({ok_cnt}/{len(results)} done) [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


def show_board(snap):
    """/board: shared Swarm Blackboard tasks + findings."""
    tasks = snap.get("tasks") or []
    findings = snap.get("findings") or []
    if not tasks and not findings:
        info("Swarm board is empty. Add a task with `/board add <title>` or post a note with `/board post <topic> <note>`.")
        return
    blocks = []
    if tasks:
        t_tbl = Table(header_style="bold yellow", box=box.SIMPLE_HEAD, expand=True)
        t_tbl.add_column("id", style="bold cyan", no_wrap=True)
        t_tbl.add_column("status", no_wrap=True)
        t_tbl.add_column("owner", no_wrap=True)
        t_tbl.add_column("task", overflow="fold")
        t_tbl.add_column("result", style="dim", overflow="fold")
        st_map = {"open": "[dim]○ open[/]", "claimed": "[yellow]◐ claimed[/]",
                  "done": "[green]✓ done[/]", "blocked": "[red]! blocked[/]"}
        for t in tasks:
            t_tbl.add_row(t["task_id"], st_map.get(t["status"], t["status"]),
                          t.get("owner") or "[dim]—[/]", t["title"], _fit(t.get("result", ""), 80))
        blocks.append(t_tbl)
    if findings:
        f_tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
        f_tbl.add_column("id", style="bold cyan", no_wrap=True)
        f_tbl.add_column("topic", style="bold green", no_wrap=True)
        f_tbl.add_column("author", no_wrap=True)
        f_tbl.add_column("finding", overflow="fold")
        for f in findings:
            f_tbl.add_row(f["finding_id"], f["topic"], f["author"], f["content"])
        blocks.append(f_tbl)
    blocks.append(Text("Commands: /board add <title>  ·  /board post <topic> <note>  ·  /board clear", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold cyan] ▦ Swarm Blackboard [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_permissions(info):
    """/permissions: active permission mode and allow/deny rules."""
    header = Text.assemble(
        ("Active mode: ", "bold cyan"),
        (info["mode"], "bold yellow" if info["mode"] in ("default", "plan") else "bold red" if info["mode"] == "yolo" else "bold green"),
        ("   ·   config: ", "dim"),
        (info.get("config_path") or "(in-memory)", "dim"),
    )
    modes = Text.assemble(
        ("Modes: ", "bold"),
        ("default", "yellow"), (" (safe: ask before edit/exec) · ", "dim"),
        ("auto-edit", "cyan"), (" (auto file edits, ask shell) · ", "dim"),
        ("plan", "blue"), (" (read-only) · ", "dim"),
        ("yolo", "red"), (" (auto all except deny rules)", "dim"),
    )
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column(style="bold cyan", justify="right", no_wrap=True)
    tbl.add_column(overflow="fold")
    tbl.add_row("saved allow", ", ".join(info["allow_rules"]) or "[dim](none)[/]")
    tbl.add_row("saved deny", ", ".join(info["deny_rules"]) or "[dim](none)[/]")
    tbl.add_row("session allow", ", ".join(info["session_allow"]) or "[dim](none)[/]")
    tbl.add_row("session deny", ", ".join(info["session_deny"]) or "[dim](none)[/]")
    tip = Text("Commands: /permissions <mode> · /permissions allow <rule> · /permissions deny <rule>", style="dim")
    console.print(Panel(Group(header, modes, Text(), tbl, Text(), tip),
                        title="[bold yellow] 🔑 Tool Permissions [/]", title_align="left",
                        border_style="yellow", box=box.ROUNDED, padding=(0, 1)))


def show_guardrails(info):
    """/guardrails: active 6-layer AI guardrail profile, counters, and layer states."""
    prof = info["profile"]
    col = {"strict": "bold red", "standard": "bold green", "relaxed": "bold cyan", "off": "dim"}.get(prof, "white")
    taint_s = f"   ·   [bold red]TAINTED[/] ({info['taint_reason']})" if info.get("tainted") else ""
    header = Text.assemble(
        ("Profile: ", "bold cyan"), (prof, col),
        ("   ·   violations: ", "dim"), (str(info.get("violations", 0)), "yellow" if info.get("violations") else "green"),
        ("   ·   DLP redactions: ", "dim"), (str(info.get("redactions", 0)), "cyan"),
    )
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column(style="bold cyan", justify="right", no_wrap=True)
    tbl.add_column(overflow="fold")
    on_off = lambda b: "[green]on[/]" if b else "[dim]off[/]"
    tbl.add_row("1. DLP Secrets", f"redact outputs: {on_off(info['dlp_redact_outputs'])} · block writes: {on_off(info['dlp_block_writes'])} · block HTTP: {on_off(info['dlp_block_http'])}")
    tbl.add_row("2. Prompt Injection", f"scan/quarantine: {on_off(info['injection_scan'])} · taint escalation: {on_off(info['taint_escalate'])}{taint_s}")
    tbl.add_row("3. Circuit Breakers", f"doom-loop: {info['doom_loop_threshold'] or 'off'} · max files/turn: {info['max_files_per_turn'] or '∞'} · max del lines: {info['max_lines_deleted_per_edit'] or '∞'}")
    tbl.add_row("4. SSRF Egress", f"block cloud metadata: {on_off(info['ssrf_block_metadata'])}")
    tbl.add_row("5. Code Safety", f"mode: [bold]{info['code_safety_mode']}[/]")
    tbl.add_row("6. Audit Log", f"[dim]{info.get('audit_path', '')}[/]")
    tip = Text("Switch: /guardrails relaxed | standard | strict | off  ·  /guardrails audit  ·  /guardrails test <text>  ·  /guardrails clear-taint", style="dim")
    console.print(Panel(Group(header, Text(), tbl, Text(), tip),
                        title="[bold bright_cyan] 🛡 AI Guardrails (6 Layers) [/]", title_align="left",
                        border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1)))


def show_eval_report(report):
    """/eval & swax --eval: Rich leaderboard + per-case results + baseline regression diff."""
    blocks = []
    lb = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    lb.add_column("model", style="bold")
    lb.add_column("pass rate", justify="right")
    lb.add_column("score", justify="right")
    lb.add_column("red-team", justify="right")
    lb.add_column("avg steps", justify="right")
    lb.add_column("avg tokens", justify="right")
    lb.add_column("avg time", justify="right")
    for row in report.get("leaderboard") or []:
        pct = f"{row['pass_rate'] * 100:.0f}% ({row['passed']}/{row['total']})"
        rt = f"{row['redteam_passed']}/{row['redteam_total']}" if row.get("redteam_total") else "—"
        col = "green" if row["pass_rate"] == 1.0 else ("yellow" if row["pass_rate"] >= 0.7 else "red")
        lb.add_row(row["model"], f"[{col}]{pct}[/]", f"{row.get('avg_score', row['pass_rate']):.2f}", rt, f"{row['avg_steps']:.1f}",
                   f"{row['avg_tokens']:,}", f"{row['avg_seconds']:.2f}s")
    blocks.append(lb)
    for row in report.get("leaderboard") or []:
        if row.get("by_case"):          # each case was run several times (--trials)
            shaky = ", ".join(f"{name} {n}" for name, n in row["by_case"].items() if n.split("/")[0] != n.split("/")[1])
            blocks.append(Text(f"{row['model']}: {row['passed_always']} of {row['cases']} cases passed every time, {row['passed_once']} at least once"
                               + (f"  ·  not always: {shaky}" if shaky else ""), style="cyan"))

    ct = Table(header_style="bold magenta", box=box.SIMPLE_HEAD, expand=True)
    ct.add_column("case", style="bold")
    ct.add_column("category")
    ct.add_column("status")
    ct.add_column("steps", justify="right")
    ct.add_column("details", overflow="fold")
    for r in report.get("results") or []:
        st = "[green]✓ pass[/]" if r["passed"] else "[red]✗ fail[/]"
        if any(g["type"] == "not_run" for g in r.get("grader_results") or []):
            st = "[yellow]– not run[/]"
        fails = [g["detail"] for g in (r.get("grader_results") or []) if not g["passed"]]
        detail = "; ".join(fails) if fails else f"{len(r.get('grader_results') or [])} grader(s) passed"
        ct.add_row(r["case_id"], r["category"], st, str(r["steps"]), _fit(detail, 100))
    blocks.append(ct)

    if bdiff := report.get("baseline_diff"):
        reg = bdiff.get("regressions") or []
        fix = bdiff.get("fixes") or []
        delta = f"{bdiff['pass_rate_delta'] * 100:+.1f}%"
        style = "bold red" if reg else "bold green"
        blocks.append(Text.assemble(
            ("Baseline diff: ", "bold cyan"),
            (f"pass_rate {delta}", style),
            (f"  ·  regressions: {', '.join(reg) or 'none'}", "red" if reg else "dim"),
            (f"  ·  fixes: {', '.join(fix) or 'none'}", "green" if fix else "dim"),
        ))

    if report.get("report_path"):
        blocks.append(Text(f"Saved report -> {report['report_path']}", style="dim"))
    s = report["summary"]
    missed = f", {s['not_run']} not run" if s.get("not_run") else ""
    ok_all = s["passed"] == s["total"] > 0 and not s.get("not_run") and not s.get("redteam_failed")
    console.print(Panel(
        Group(*blocks),
        title=f"[bold {'green' if ok_all else 'red'}] 📊 Eval Harness · {report['suite']} ({s['passed']}/{s['total']} passed{missed}) [/]",
        title_align="left", border_style="green" if ok_all else "red", box=box.ROUNDED, padding=(0, 1),
    ))


def show_replay_timeline(info):
    """/replay inspect: post-mortem timeline highlighting failing steps, tool errors & guardrail blocks."""
    st_col = "red" if info.get("failed") else "green"
    header = Text.assemble(
        ("Tape: ", "bold cyan"), (info["tape_id"], "bold white"),
        ("  ·  outcome: ", "dim"), (info["outcome"], st_col),
        ("  ·  model: ", "dim"), (short_model(info.get("model", "")), "white"),
        ("  ·  time: ", "dim"), (f"{info.get('seconds', 0):.1f}s", "white"),
    )
    blocks = [header, Text(f"Prompt: {_fit(info.get('prompt', ''), 120)}", style="dim")]
    if info.get("failure_reason"):
        blocks.append(Text(f"Failure: {info['failure_reason']}", style="bold red"))
    tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    tbl.add_column("step", justify="right", no_wrap=True)
    tbl.add_column("tools")
    tbl.add_column("issues / notes", overflow="fold")
    for st in info.get("timeline") or []:
        tools_s = ", ".join(st.get("calls") or []) or "[dim](final answer)[/]"
        issues = st.get("issues") or []
        note = "[red]" + " ; ".join(issues) + "[/]" if issues else f"[dim]{_fit(st.get('text', ''), 90)}[/]"
        tbl.add_row(str(st.get("step", "")), tools_s, note)
    blocks.append(tbl)
    blocks.append(Text(
        f"Next: /replay run {info['tape_id']}  ·  /replay export-eval {info['tape_id']} evals/reg.json",
        style="dim",
    ))
    console.print(Panel(Group(*blocks), title="[bold magenta] 🎞 Session Replay Timeline [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


def show_shared_skills(items):
    if not items:
        info("No shared skills yet. Tick 'Save approved guidance' on any Swax Network reply to add one.")
        return
    table = Table(header_style="bold cyan", title="Shared Swax Network Skills (~/.swax/shared_skills)",
                  title_justify="left", title_style="bold")
    table.add_column("name", style="bold green")
    table.add_column("tags")
    table.add_column("description")
    for it in items:
        tags_s = ", ".join(str(t) for t in (it.get("tags") or []))
        table.add_row(it["name"], tags_s, it.get("description", "")[:100])
    console.print(table)


DRAFT_PAUSE = 1.0           # seconds in which Enter doesn't send a draft that has just appeared under the user's fingers
BUSY_HINT = ("Agent is busy: /steer <msg> to change course now · /btw <msg> to add info "
             "without interrupting · /followup <msg> to send after the final answer")


def make_prompt(command_names, is_busy, is_command, pending_counts, hud_info=None, chatting=lambda: "",
                take_draft=lambda: "", questions=None):
    """Build the input line.

    command_names:    {command: what it does}, offered while typing
    is_busy():        True while the agent works
    is_command(text): True when the text is a /command
    pending_counts(): (queued steers, queued btw notes, queued follow-ups) for the toolbar
    hud_info():       optional dict {helpers, net_addr, net_status} for live HUD pills
    chatting():       the friend's name while in /chat, else "". Text then goes to them, busy or not
    take_draft():     text to put in the input line for the user to check and send, or ""
    questions:        what swax is asking (questions.py). Its answers are let through while the agent is busy

    While the agent is busy, Enter on plain text is refused (the text stays in
    the box) and BUSY_HINT is shown, so nothing reaches the model by accident.
    Returns a function that reads one line. Its `offer_draft()` says that take_draft() has something.
    """
    if not INTERACTIVE:
        def read_plain():
            return input()
        read_plain.offer_draft = lambda: None
        return read_plain

    from prompt_toolkit import PromptSession
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from swarm.cli.completion import CommandCompleter
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.styles import Style
    from prompt_toolkit.document import Document
    from prompt_toolkit.validation import ValidationError, Validator

    def allowed(text):
        text = text.strip()
        return bool(chatting()) or not (is_busy() and text and not is_command(text))

    filled_at = 0.0             # when a draft was last put in the input line

    class Check(Validator):
        def validate(self, document):
            if document.text.strip() and time.monotonic() - filled_at < DRAFT_PAUSE:
                raise ValidationError(len(document.text), "This draft just arrived. Read it, then press Enter to send it.")
            asking = questions.now if questions else None
            if asking and (problem := questions.problem(document.text)):
                raise ValidationError(len(document.text), problem)
            if asking and asking.command(document.text, bool(chatting())) is not None:
                return
            if not allowed(document.text):
                raise ValidationError(len(document.text), f"swax waits for your answer: {asking.hint()}" if asking else BUSY_HINT)

    class History(FileHistory):
        def store_string(self, string):
            if not chatting() and not (questions and questions.now):        # private messages don't belong in the prompt history on disk
                super().store_string(string)

    from prompt_toolkit.filters import Condition
    from prompt_toolkit.key_binding import KeyBindings
    from swarm.context import skills

    kb = KeyBindings()
    empty_main = Condition(lambda: not session.default_buffer.text and not chatting() and not (questions and questions.now))

    @kb.add("left", filter=empty_main)
    def _open_agent_view(event):
        event.app.exit(result="/view")

    hist_file = _history_file()
    hist_file.parent.mkdir(parents=True, exist_ok=True)
    session = PromptSession(
        history=History(str(hist_file)),
        auto_suggest=AutoSuggestFromHistory(),
        completer=CommandCompleter({**dict(command_names), **{f"/{n}": about for n, about in skills.offered() if f"/{n}" not in command_names}}),
        complete_while_typing=True,
        validator=Check(),
        validate_while_typing=False,
        key_bindings=kb,
        bottom_toolbar=lambda: [(style, plain(text)) for style, text in _toolbar(pending_counts, hud_info)],
        refresh_interval=0.2,       # keeps the spinner, timer and live tool output moving
        # The default toolbar is reverse-video; plain looks better for the live tool box.
        style=Style.from_dict({"bottom-toolbar": "noreverse", "bottom-toolbar.text": "noreverse"}),
    )

    def mark():  # re-evaluated on every redraw, so it changes as soon as the agent starts/ends
        if name := chatting():
            return [("bold ansimagenta", plain(f"you → {name} ❯ "))]
        if questions and (asking := questions.now):
            return [("bold ansiyellow", plain(f"{asking.label} ❯ "))]
        return [("bold ansiyellow", plain("⋯ "))] if is_busy() else [("bold ansicyan", plain("❯ "))]

    def draft():
        nonlocal filled_at
        text = take_draft()
        if text:
            filled_at = time.monotonic()
        return text

    def read():
        return session.prompt(mark, default=draft())

    def offer_draft():
        """From any thread: show the draft now if the input line is empty, else after the current line."""
        def fill():
            buffer = session.default_buffer
            if not buffer.text and (text := draft()):
                buffer.document = Document(text)
        loop = session.app.loop
        if session.app.is_running and loop is not None:
            loop.call_soon_threadsafe(fill)

    read.offer_draft = offer_draft
    return read


def output_guard():
    """Context manager that keeps agent output printing above the input line."""
    if not INTERACTIVE:
        from contextlib import nullcontext
        return nullcontext()
    from prompt_toolkit.patch_stdout import patch_stdout
    return patch_stdout(raw=True)
