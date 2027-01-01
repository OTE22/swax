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
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from rich.tree import Tree


def Markdown(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper so `rich.markdown` (markdown_it, ~125ms) only loads when rendering Markdown."""
    from rich.markdown import Markdown as _Markdown
    return _Markdown(*args, **kwargs)


def Syntax(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper so `rich.syntax` (pygments) only loads when rendering highlighted code."""
    from rich.syntax import Syntax as _Syntax
    return _Syntax(*args, **kwargs)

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


# A file name, a commit, an answer of a program or of a model can have codes in it that a terminal carries out: clear the
# screen, set the title, write over what is there, put something on the clipboard. Colours of swax are made by rich, after this.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_CODES = re.compile(r"\x1b[\]PX^_][^\x07\x1b]*(?:\x07|\x1b\\)?|[\x1b][\[][0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]")


def no_codes(text: str) -> str:
    """The text without what a terminal would carry out."""
    return _CONTROL.sub("", _CODES.sub("", text.replace("\r\n", "\n")))


def without_codes(buffer):
    """The same for what rich is about to write. Its own codes come later."""
    return [seg if seg.control or not _CONTROL.search(seg.text) else seg._replace(text=no_codes(seg.text)) for seg in buffer]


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
        buffer = without_codes(buffer)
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
    delta = no_codes(delta)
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


RECENT_SESSIONS = 4                 # shown at the start


def banner(model, cwd, *, budget=64000, recent=()):
    """The start: the name, the model, the workspace, the context budget and the last chats in this folder. No frames;
    network, sandbox and permissions are in the bar at the bottom. `recent`: saved sessions, newest first."""
    from swarm.sessions import local_time

    logo = Text("\n", no_wrap=True).join(Text(line, style=style) for line, style in _LOGO_LINES)
    side = console.width >= 84                            # next to the name, or below it
    room = max(20, console.width - (54 if side else 15))
    facts = Table.grid(padding=(0, 2))
    facts.add_column(style="cyan", no_wrap=True)
    facts.add_column(no_wrap=True, overflow="ellipsis")
    facts.add_row("model", Text(short_model(model), style="bold"))
    facts.add_row("workspace", Text(cwd if len(cwd) <= room else "…" + cwd[1 - room:]))      # its end says which one it is
    facts.add_row("context", Text(f"{budget // 1000}k tokens"))
    if side:
        top = Table.grid(padding=(0, 4))
        top.add_row(logo, Group(Text(), facts))
        console.print(top)
    else:
        console.print(logo)
        console.print()
        console.print(Padding(facts, (0, 0, 0, 1)))
    console.print()
    recent = list(recent)[:RECENT_SESSIONS]
    if recent:
        console.print(Text.assemble((" Recent sessions", "cyan"), ("  /resume opens one", "dim")))
        rows = Table.grid(padding=(0, 2))
        rows.add_column(style="dim", no_wrap=True, min_width=16)
        rows.add_column(no_wrap=True)
        for r in recent:
            title = Text(" ".join((r.title or r.session_id).split()))
            title.truncate(max(10, console.width - 21), overflow="ellipsis")
            rows.add_row(local_time(r.updated_at), title)
        console.print(Padding(rows, (0, 0, 0, 1)))
        console.print()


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
    if console.width >= 120:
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
        info(f"Scratch folder {escape(folder)} is empty: nothing over 4 KB saved yet and no plan.md.")
        return
    blocks = [Text.assemble(("Folder: ", "bold magenta"), (folder, "dim"))]
    table = Table(header_style="bold magenta", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("file", style="bold", overflow="fold")
    table.add_column("size", justify="right", style="dim", no_wrap=True)
    if len(files) > 30:
        table.add_row(f"[dim]… {len(files) - 30} older ones of {len(files)}[/]", "")
    for path, size in files[-30:]:
        table.add_row(escape(path.rsplit("/", 1)[-1]), _size(size))
    blocks.append(table)
    if plan:
        blocks.append(Panel(Markdown(re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", plan)), title=" plan.md · shown to the model every call ",
                            title_align="left", border_style="dim", box=box.ROUNDED))
    blocks.append(Text("Commands: /scratch clear-plan removes plan.md", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold magenta] 📝 Session Scratchpad [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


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
        title=f"[bold bright_cyan] ↳ subagent {escape(str(sub_id))} · {escape(str(mode))}{tag} [/]",
        subtitle=f"[dim]{escape(subtitle)}[/]",
        title_align="left", subtitle_align="right",
        border_style="yellow" if partial else "cyan", box=box.ROUNDED, padding=(0, 1),
    ))


def show_subagents_list(found, resumable=None):
    """/subagent --list: framed table of available subagent profiles and resumable sessions."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("agent", style="bold cyan", no_wrap=True)
    table.add_column("source", no_wrap=True)
    table.add_column("description", overflow="fold")
    for name in sorted(found):
        a = found[name]
        table.add_row(escape(str(a.name)), escape(str(a.source)), escape(" ".join((a.description or "").split())[:100]))
    blocks = [table]
    if resumable:
        blocks.append(Text())
        blocks.append(Text("Resumable subagent sessions:", style="bold"))
        for sid, meta in resumable.items():
            wt = f" · worktree={meta['worktree_branch']}" if meta.get("worktree_branch") else ""
            who = meta.get("agent_name") or meta.get("mode") or "explore"
            blocks.append(Text.assemble(
                ("  • ", "dim"),
                (str(sid), "bold cyan"),
                (f" ({who}, {len(meta.get('history') or [])} msgs{wt})", "dim"),
            ))
    blocks.append(Text("Commands: /subagent [--agent <name>] [--plan|--verify] [--worktree] [--keep] <question>", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] ↳ Available Subagents ({len(found)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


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
    from swarm.sessions import plain

    def words(text):
        return _fit(plain(str(text)), 300)
    done = sum(1 for t in todos if t["status"] == "done")
    lines = []
    at = next((n for n, t in enumerate(todos) if t["status"] != "done"), 0)
    first = max(0, min(at - 10, len(todos) - 40)) if len(todos) > 45 else 0           # a long list: around where it is
    shown = todos[first:first + 40] if len(todos) > 45 else todos
    if first:
        lines.append(Text(f"  … {first} more before", style="dim"))
    for t in shown:
        check = f"  ({words(t['check'])})" if t.get("check") and t["status"] != "done" else ""
        if t["status"] == "done":
            lines.append(Text.assemble(("  ✓ ", "green"), (words(t["content"]), "dim strike")))
        elif t["status"] == "in_progress":
            lines.append(Text.assemble(("  ◐ ", "bold yellow"), (words(t["activeForm"] or t["content"]), "bold yellow"), (check, "dim")))
        else:
            lines.append(Text.assemble(("  ○ ", "dim"), words(t["content"]), (check, "dim")))
    if rest := len(todos) - first - len(shown):
        lines.append(Text(f"  … {rest} more after", style="dim"))
    console.print(Panel(Group(*lines), title=f" ☑ todos · {done}/{len(todos)} done ", title_align="left",
                        border_style="yellow", box=box.ROUNDED, padding=(0, 1)))


def _brief(text, most=600):
    """A message of the user as one look at it: not all of a pasted log, and no codes that would change the screen."""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", str(text))
    return text if len(text) <= most else f"{text[:most]} … ({len(text):,} characters)"


def show_steer_queued(text):
    console.print(Text.assemble(("  ⇢ steer queued: ", "bold yellow"), (_brief(text), "yellow"),
                                ("  (added when the current tool or model call ends)", "dim")))


def show_btw_queued(text):
    console.print(Text.assemble(("  ✚ note queued: ", "bold green"), (_brief(text), "green"),
                                ("  (added after this step's tools finish, nothing skipped)", "dim")))


def show_injected(steers, notes):
    for text in steers:
        console.print(Text.assemble(("  ↳ steer sent to the model: ", "bold yellow"), (_brief(text), "yellow")))
    for text in notes:
        console.print(Text.assemble(("  ↳ note sent to the model: ", "bold green"), (_brief(text), "green")))


def show_followup_queued(text):
    console.print(Text.assemble(("  ↪ follow-up queued: ", "bold cyan"), (_brief(text), "cyan"),
                                ("  (runs after the final answer)", "dim")))


def show_followup_start(text):
    console.print(Rule(style="dim"))
    console.print(Text.assemble(("↪ follow-up: ", "bold cyan"), (_brief(text), "")))


def show_pending(steers, notes, followups, compact=None):
    if not steers and not notes and not followups and compact is None:
        console.print("[dim]Nothing queued.[/]")
        return
    total = len(steers) + len(notes) + len(followups) + (compact is not None)
    table = Table(show_header=True, header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, padding=(0, 2))
    table.add_column("queue", no_wrap=True)
    table.add_column("#", justify="right", no_wrap=True)
    table.add_column("message", overflow="fold")
    for i, text in enumerate(steers, 1):
        table.add_row("[yellow]steer[/]", str(i), escape(_brief(text, 300)))
    for i, text in enumerate(notes, 1):
        table.add_row("[green]btw[/]", str(i), escape(_brief(text, 300)))
    for i, text in enumerate(followups, 1):
        table.add_row("[cyan]follow-up[/]", str(i), escape(_brief(text, 300)))
    if compact is not None:
        table.add_row("[magenta]compact[/]", "1", escape(_brief(compact, 300)) if compact else "[dim]summarize the older messages[/]")
    tip = Text("Commands: /steer <msg> · /btw <msg> · /followup <msg> · /stop", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] ⏳ Queued Messages ({total}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_stopping(dropped_steers, dropped_notes, dropped_followups, dropped_compact=False):
    extra = []
    if dropped_steers:
        extra.append(f"{dropped_steers} steer")
    if dropped_notes:
        extra.append(f"{dropped_notes} note")
    if dropped_followups:
        extra.append(f"{dropped_followups} follow-up")
    if dropped_compact:
        extra.append("/compact")
    dropped = f" Dropped queued: {', '.join(extra)}." if extra else ""
    console.print(f"[yellow]Stopping… A command that is running is ended, and what was done until now is kept.{dropped}[/]")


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


TESTS_LOOK = {"passed": ("✓", "green"), "failed": ("✗", "bold red"), "not_run": ("○", "yellow")}


def show_turn_stats(turn, seconds, steps, model, context=None, tests=None):
    if tests and tests.get("text"):             # what swax saw, not what the model says
        from swarm.sessions import plain
        mark, colour = TESTS_LOOK.get(tests.get("state"), TESTS_LOOK["not_run"])
        console.print(Text.assemble(("  ", ""), (f"{mark} {_fit(plain(str(tests['text'])), 300)}", colour)))
    ctx = ()
    if context:
        used, budget = context
        ctx = ((" · ", "dim"), (f"context {used / 1000:.1f}k/{budget // 1000}k", _ctx_colour(used, budget)))
    console.print(Text.assemble(
        ("  ", ""),
        (f"{steps} step{'s' if steps != 1 else ''}", "dim"), (" · ", "dim"),
        (f"{seconds:.1f}s", "dim"), (" · ", "dim"),
        (f"in {turn['prompt'] - turn['cached']:,} new + {turn['cached']:,} cached" if turn.get("cached") else f"in {turn['prompt']:,}", "dim"), (" · ", "dim"),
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
            short = [_fit(line, 200) for line in lines[:8]]         # one line can be a message of many pages
            more = f"{len(lines) - 8} more lines " if len(lines) > 8 else "" if short == lines else "shortened "
            text = "\n".join(short) + (f"\n\n*… {more}(/verbose shows all)*" if more else "")
        body.append(Panel(Markdown(text), border_style="dim", box=box.ROUNDED, title=" summary ",
                          title_align="left"))
    title = " ◇ context compacted " + ("(/compact) " if report["forced"] else "(automatic) ")
    subtitle = f" {k(report['before'])} → {k(report['after'])} of {budget // 1000}k "
    console.print(Panel(Group(*body), title=title, title_align="left", subtitle=subtitle,
                        subtitle_align="right", border_style="magenta", box=box.ROUNDED))


def show_compact_queued(focus):
    info("Compaction queued: it runs before the next model call, or right after the answer"
         + (f" (focus: {escape(focus)})" if focus else "") + ".")


def show_context(parts, budget, trim_at, summarize_at, measured, messages, live, *, summary_lines=()):
    """/context: what fills the context window, as a bar and a table."""
    used = sum(parts.values())
    width = max(20, min(60, console.width - 24))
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
    blocks = [Text(line, style="dim") for line in summary_lines if line]
    if blocks:
        blocks.append(Text())
    blocks.append(Text.assemble(("Context  ", "bold"), (f"{used:,} / {budget:,} tokens ", _ctx_colour(used, budget)),
                                (f"({used * 100 // budget}%)", "dim")))
    blocks.append(Text.assemble(("  ", ""), bar))
    blocks.append(Text(f"  ▲ trim at {int(trim_at * 100)}% · ▲ summarize at {int(summarize_at * 100)}%", style="dim"))
    table = Table(box=None, show_header=False, padding=(0, 2))
    table.add_column()
    table.add_column(justify="right")
    table.add_column(justify="right")
    for name, tokens in parts.items():
        if tokens:
            table.add_row(Text.assemble(("■ ", colours[name]), name), f"{tokens:,}", f"{100 * tokens / budget:.1f}%")
    table.add_row(Text("· free space", style="dim"), f"{max(0, budget - used):,}", f"{100 * max(0, budget - used) / budget:.1f}%")
    blocks.append(table)
    note = f"  {messages} messages in history · estimate calibrated on the last call"
    if measured:
        note += f" (it measured {measured:,} tokens)"
    blocks.append(Text(note, style="dim"))
    blocks.append(Panel(Text(live, style="dim"), title=" live block · added to every request, not saved ",
                        title_align="left", border_style="dim", box=box.ROUNDED))
    blocks.append(Text("Commands: /context <size> (e.g. 200k) · /context auto · /compact", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold cyan] ◇ Context Window [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


# ----------------------------------------------------------- command output ---

def show_help(commands):
    """commands: list of (name, description, when) tuples, rendered in categorized sections."""
    groups = [
        ("◆ Model & keys",                 ["/model", "/effort", "/list", "/provider", "/route", "/budget", "/borrow"]),
        ("⚡ While the agent works",        ["/steer", "/btw", "/followup", "/pending", "/stop"]),
        ("✎ Coding",                       ["/init", "/find", "/plan", "/review", "/diff", "/changes", "/gates", "/pr", "/todos", "/rewind", "/artifact"]),
        ("◇ Context",                      ["/context", "/compact", "/scratch", "/memory", "/skills", "/lsp", "/tools", "/mcp"]),
        ("⬡ Agents & swarm",               ["/subagent", "/spawn", "/to", "/agents", "/view", "/bg", "/close", "/swarm", "/team",
                                             "/merge", "/board", "/autopilot", "/workflows"]),
        ("● Session",                      ["/status", "/cost", "/sessions", "/resume", "/fork", "/rename", "/export", "/verbose",
                                             "/clear", "/help", "/exit"]),
        ("⛨ Safety",                       ["/permissions", "/apps", "/sandbox", "/docker", "/guardrails", "/hooks"]),
        ("☍ Other people & programs",      ["/net", "/chat", "/peers", "/channels", "/web"]),
        ("⚙ Dev tools",                    ["/doctor", "/eval", "/replay", "/opik", "/bench", "/update"]),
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


def show_current_model(name, provider):
    """/model: active model name and provider in a framed card."""
    table = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    table.add_column("Field", style="bold cyan", no_wrap=True)
    table.add_column("Value", overflow="fold")
    table.add_row("Current Model", escape(name))
    table.add_row("Provider", escape(provider))
    tip = Text("Switch: /model <provider>/<id> · /model default · /list · /effort", style="dim")
    console.print(Panel(Group(table, Text(), tip), title="[bold cyan] ◆ Active Model [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_effort(name, current_label, levels):
    """/effort: active model's thinking effort level and choices in a framed card."""
    table = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    table.add_column("Field", style="bold cyan", no_wrap=True)
    table.add_column("Value", overflow="fold")
    table.add_row("Model", escape(name))
    table.add_row("Effort", escape(current_label))
    table.add_row("Levels", " · ".join((*levels, "default")))
    tip = Text(f"Choose with /effort <{' | '.join(levels)} | default>", style="dim")
    console.print(Panel(Group(table, Text(), tip), title="[bold cyan] ⚡ Thinking Effort [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_model_list(rows, *, subtitle="", status=""):
    """/list (non-interactive or while busy): framed model catalog table."""
    table = Table(show_header=True, header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
    table.add_column("Model", overflow="fold")
    table.add_column("Provider", no_wrap=True)
    table.add_column("Class", no_wrap=True)
    table.add_column("Price", overflow="fold")
    table.add_column("Context", justify="right", no_wrap=True)
    table.add_column("Can", overflow="fold")
    table.add_column("Write", overflow="fold")
    for model_label, prov_name, tier, price_s, ctx_s, can_s, spec in rows:
        table.add_row(escape(model_label), escape(prov_name), escape(tier),
                      escape(price_s), escape(ctx_s), escape(can_s), escape(spec))
    blocks = [table]
    if status:
        blocks.append(Text(status, style="dim"))
    blocks.append(Text("Switch: /model <Write> · Filter: /list [free | paid | plan | local | connected] [<provider>] [<part of a name>]", style="dim"))
    label = f" · {escape(subtitle)}" if subtitle else ""
    console.print(Panel(Group(*blocks), title=f"[bold cyan] ✦ Available Models{label} ({len(rows)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_providers(rows, *, ready_count=0):
    """/provider (or /provider list): framed provider status card."""
    table = Table(show_header=True, header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
    table.add_column("Provider", style="bold", no_wrap=True)
    table.add_column("Id", style="cyan", no_wrap=True)
    table.add_column("Status", overflow="fold")
    table.add_column("Last tested", style="dim", no_wrap=True)
    for name, pid, status_text, style, when in rows:
        cell = Text(status_text, style=style) if style else Text(status_text)
        table.add_row(escape(name), escape(pid), cell, escape(when))
    tip = Text("Commands: /provider connect <id> · /provider test <id> · /provider usage <id> · /provider refresh <id>", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 🔌 Model Providers ({ready_count}/{len(rows)} ready) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_find_status(state_label, state_style, details, *, problems=()):
    """/find (no args): semantic search status card."""
    table = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    table.add_column("Field", style="bold cyan", no_wrap=True)
    table.add_column("Value", overflow="fold")
    table.add_row("State", Text(state_label, style=state_style))
    for k, v in details:
        table.add_row(escape(k), escape(v))
    blocks = [table]
    for name, problem in problems:
        blocks.append(Text(f"⚠ {name}: {problem}", style="yellow"))
    blocks.append(Text())
    blocks.append(Text("Commands: /find <words | @file> · /find add <file> · /find setup [folder] · /find on | off | forget", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold cyan] 🔍 Search by Meaning [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_find_results(query, text):
    """/find <words | @file>: semantic search results card (markup-safe)."""
    body = Text(text or "No matching items found.")
    tip = Text("Commands: /find @<file> finds similar · /find add <file> indexes external files", style="dim")
    q_label = _fit(query, 60)
    console.print(Panel(Group(body, Text(), tip), title=f"[bold cyan] 🔍 Search by Meaning · {escape(q_label)} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_autopilot_start(goal, task_id, *, worktree=False, verify_peers=False, checkpoint_ok=True):
    """/autopilot: framed launch card before handing off to the guided pipeline."""
    tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    tbl.add_column("Field", style="bold magenta", no_wrap=True)
    tbl.add_column("Value", overflow="fold")
    tbl.add_row("Goal", escape(goal))
    tbl.add_row("Board task", escape(str(task_id)))
    tbl.add_row("Checkpoint", "[green]saved[/]" if checkpoint_ok else "[yellow]skipped[/]")
    opts = [name for name, on in (("worktree", worktree), ("verify-peers", verify_peers)) if on]
    tbl.add_row("Options", ", ".join(opts) if opts else "[dim]standard[/]")
    tip = Text("Pipeline: plan (write_todos) -> implement -> verify -> summarize  ·  /stop cancels anytime", style="dim")
    console.print(Panel(Group(tbl, Text(), tip), title="[bold magenta] ⚡ Autopilot Started [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


def show_workflows(builtins, custom):
    """/workflows (or /workflows list): framed recipes & custom slash commands card."""
    blocks = []
    b_tbl = Table(show_header=True, header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
    b_tbl.add_column("Recipe", style="bold bright_cyan", no_wrap=True)
    b_tbl.add_column("Args", style="dim", no_wrap=True)
    b_tbl.add_column("Description", overflow="fold")
    for w in sorted(builtins, key=lambda x: x.name):
        b_tbl.add_row(escape(w.name), escape(w.argument_hint or ""), escape(w.description))
    blocks.append(Text("Built-in workflow recipes (run via `/workflows run <name> [args]`):", style="bold cyan"))
    blocks.append(b_tbl)
    blocks.append(Text())
    if custom:
        c_tbl = Table(show_header=True, header_style="bold magenta", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
        c_tbl.add_column("Command", style="bold bright_magenta", no_wrap=True)
        c_tbl.add_column("Scope", style="dim", no_wrap=True)
        c_tbl.add_column("Description", overflow="fold")
        for w in sorted(custom, key=lambda x: x.name):
            hint = f" {w.argument_hint}" if w.argument_hint else ""
            c_tbl.add_row(escape(f"/{w.name}{hint}"), escape(w.source), escape(w.description))
        blocks.append(Text("Custom slash commands (run directly as `/<name> [args]`):", style="bold magenta"))
        blocks.append(c_tbl)
    else:
        blocks.append(Text("No custom commands yet. Create one with `/workflows new <name> [--project] <description>`.", style="dim"))
    blocks.append(Text())
    blocks.append(Text("Commands: /workflows run <name> [args] · /workflows new <name> [--project] <desc> · /workflows fanout <glob> :: <task>", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] ⚙ Workflow Recipes & Custom Commands ({len(builtins) + len(custom)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_pr_start(branch, base):
    """/pr: framed launch card before drafting the Pull Request summary."""
    tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    tbl.add_column("Field", style="bold cyan", no_wrap=True)
    tbl.add_column("Value", overflow="fold")
    tbl.add_row("Current branch", escape(branch))
    tbl.add_row("Base branch", escape(base))
    tip = Text("Inspecting branch diff & tests to draft a structured Pull Request  ·  /stop cancels", style="dim")
    console.print(Panel(Group(tbl, Text(), tip), title="[bold cyan] 🔀 Pull Request Draft [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_team_status(info, runner_name="main"):
    """/team (or /team status): framed Agent Team status card."""
    lead = "main" if info["lead"] == runner_name else str(info["lead"])
    hdr = Text.assemble(("Lead: ", "bold cyan"), (lead, "bold white"), ("  ·  dir: ", "dim"), (str(info["dir"]), "dim"))
    if info.get("delegate_mode"):
        hdr.append("  [DELEGATE MODE]", style="bold yellow")
    if info.get("auto_claim"):
        hdr.append("  [auto-claim]", style="bold green")
    blocks = [hdr]
    if info.get("lead_unread_mail"):
        blocks.append(Text(f"Unread lead mail: {info['lead_unread_mail']}  (/team mail)", style="yellow"))
    if info.get("members"):
        mt = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
        mt.add_column("Teammate", style="bold", no_wrap=True)
        mt.add_column("State", no_wrap=True)
        mt.add_column("Branch", style="cyan", no_wrap=True)
        mt.add_column("Role", overflow="fold")
        for m in info["members"]:
            st = "working" if m["busy"] else ("idle" if m["online"] else "offline")
            st_style = "yellow" if m["busy"] else ("green" if m["online"] else "dim")
            plan_s = " · plan pending" if (m["require_plan"] and not m["plan_approved"]) else ""
            mt.add_row(escape(str(m["name"])), Text(f"{st} ({m['perm_mode'] or '-'}){plan_s}", style=st_style),
                       escape(str(m["branch"] or "shared")), escape(str(m["role"][:90])))
        blocks.append(Text())
        blocks.append(mt)
    else:
        blocks.append(Text("No teammates yet — add one with `/team spawn <name> [--plan] <role>`", style="dim"))
    if info.get("pending_plans"):
        blocks.append(Text())
        blocks.append(Text("Pending Plans:", style="bold yellow"))
        for p in info["pending_plans"]:
            blocks.append(Text(f"  • {p['plan_id']} by {p['author']}: {p['plan'][:110]}"))
            blocks.append(Text(f"    -> /team approve {p['plan_id']}  or  /team reject {p['plan_id']} <feedback>", style="dim"))
    if info.get("pending_shutdowns"):
        blocks.append(Text())
        blocks.append(Text("Pending Shutdowns:", style="bold"))
        for s in info["pending_shutdowns"]:
            blocks.append(Text(f"  • {s['req_id']} -> {s['target']} ({s['status']})"))
    tasks = (info.get("board") or {}).get("tasks") or []
    if tasks:
        tt = Table(header_style="bold magenta", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
        tt.add_column("Task", style="bold cyan", no_wrap=True)
        tt.add_column("Status", no_wrap=True)
        tt.add_column("Owner", no_wrap=True)
        tt.add_column("Title", overflow="fold")
        for t in tasks:
            wait = f" (waiting: {', '.join(t['waiting_on'])})" if t.get("waiting_on") else ""
            tt.add_row(escape(str(t["task_id"])), escape(str(t["status"])),
                       escape(str(t.get("owner") or "—")), escape(f"{t['title']}{wait}"))
        blocks.append(Text())
        blocks.append(tt)
    blocks.append(Text())
    blocks.append(Text("Commands: /team spawn <name> <role> · /team task <title> · /team broadcast <msg> · /team mail · /team cleanup", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] ◆ Agent Team · {escape(str(info['name']))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_team_mail(msgs):
    """/team mail: framed mailbox table card."""
    tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, pad_edge=False, padding=(0, 1))
    tbl.add_column("Id", style="dim", no_wrap=True)
    tbl.add_column("From", style="bold", no_wrap=True)
    tbl.add_column("Kind", style="cyan", no_wrap=True)
    tbl.add_column("Message", overflow="fold")
    for m in msgs[-15:]:
        tbl.add_row(escape(str(m.msg_id)), escape(str(m.sender)), escape(str(m.kind)), escape(str(m.text)))
    console.print(Panel(tbl, title=f"[bold cyan] 📬 Team Mailbox ({len(msgs)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_merge_preview(info):
    """/merge <agent> --diff|--dry-run: framed branch preview card with syntax-highlighted diff."""
    from rich.syntax import Syntax

    blocks = []
    if info.get("commits"):
        blocks.append(Text("Commits:", style="bold cyan"))
        for c in info["commits"]:
            blocks.append(Text(f"  · {c}"))
    if info.get("dirty"):
        if blocks:
            blocks.append(Text())
        blocks.append(Text("Uncommitted edits:", style="bold yellow"))
        for d in info["dirty"]:
            blocks.append(Text(f"  · {d}"))
    if info.get("stat"):
        if blocks:
            blocks.append(Text())
        blocks.append(Text(str(info["stat"]), style="dim"))
    if info.get("diff"):
        if blocks:
            blocks.append(Text())
        blocks.append(Syntax(str(info["diff"]), "diff", theme="ansi_dark", word_wrap=True))
    if not blocks:
        blocks.append(Text("No commits or uncommitted changes on this branch.", style="dim"))
    blocks.append(Text())
    blocks.append(Text("Run `/merge <agent>` to merge, or add `--squash` / `--keep`.", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] 🔀 Merge Preview · {escape(str(info.get('branch', '')))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_checkpoints(recs, local_time_fn):
    """/rewind [list]: framed table of saved workspace + history checkpoints."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("id", style="bold cyan", no_wrap=True)
    table.add_column("label", overflow="fold")
    table.add_column("files", justify="right", no_wrap=True)
    table.add_column("msgs", justify="right", no_wrap=True)
    table.add_column("saved", style="dim", no_wrap=True)
    for r in recs[:15]:
        table.add_row(
            escape(str(r.cp_id)),
            escape(str(r.label or "manual")),
            str(r.file_count),
            str(r.message_count),
            escape(str(local_time_fn(r.created_at))),
        )
    tip = Text("Commands: /rewind <id>  ·  /rewind diff [id]  ·  /rewind save [label]", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] ⏪ Checkpoints ({len(recs)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_checkpoint_diff(diff_info):
    """/rewind diff [id]: framed diff summary of workspace changes since a checkpoint."""
    blocks = []
    label = str(diff_info.get("label") or "")
    if label:
        blocks.append(Text.assemble(("Label: ", "bold"), (label, "")))
    added = list(diff_info.get("added_since") or [])
    modified = list(diff_info.get("modified_since") or [])
    deleted = list(diff_info.get("deleted_since") or [])
    others = list(diff_info.get("others") or [])
    if not (added or modified or deleted or others):
        blocks.append(Text("No workspace file changes since this checkpoint.", style="dim"))
    else:
        table = Table(show_header=False, box=None, pad_edge=False)
        table.add_column("kind", style="bold", no_wrap=True)
        table.add_column("files", overflow="fold")
        table.add_row("[green]Added since[/]", escape(", ".join(added)) if added else "[dim](none)[/]")
        table.add_row("[yellow]Modified since[/]", escape(", ".join(modified)) if modified else "[dim](none)[/]")
        table.add_row("[red]Deleted since[/]", escape(", ".join(deleted)) if deleted else "[dim](none)[/]")
        if others:
            table.add_row("[magenta]By another window[/]", escape(", ".join(others)) + " [dim](stays, unless you add --all)[/]")
        blocks.append(table)
    blocks.append(Text())
    blocks.append(Text(f"Restore with `/rewind {diff_info.get('cp_id', 'latest')}`.", style="dim"))
    cp_id = escape(str(diff_info.get("cp_id", "")))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] ⏪ Checkpoint Diff · {cp_id} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_memories(mem, *, episodes_count: int = 0, pending_suggestion: dict | None = None):
    """/memory [list]: framed table of project and global durable rules."""
    proj = list(mem.get("project") or [])
    glob = list(mem.get("global") or [])
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("scope", no_wrap=True)
    table.add_column("rule", overflow="fold")
    for idx, item in enumerate(proj, 1):
        table.add_row(str(idx), "[cyan]project[/]", escape(str(item)))
    for idx, item in enumerate(glob, 1):
        table.add_row(str(idx), "[magenta]global[/]", escape(str(item)))
    blocks = [table]
    if pending_suggestion:
        blocks.append(Text(f"Pending suggestion ({pending_suggestion.get('scope', 'project')}): \"{pending_suggestion.get('rule', '')}\" -> run /memory accept or /memory dismiss", style="yellow"))
    ep_note = f"  ·  {episodes_count} learned error fix(es) (/memory episodes)" if episodes_count else ""
    blocks.append(Text(f"Commands: /memory add [--global] <rule>  ·  /memory forget [--global] <#|text>  ·  /memory episodes  ·  /memory path{ep_note}", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] 🧠 Durable Memory ({len(proj) + len(glob)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_episodes(episodes):
    """/memory episodes: framed table of auto-learned episodic error -> verified fix hints."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("hits", justify="right", style="green", no_wrap=True)
    table.add_column("error pattern", overflow="fold")
    table.add_column("verified fix", overflow="fold")
    for idx, ep in enumerate(episodes, 1):
        table.add_row(
            str(idx),
            f"{int(ep.get('hits') or 1)}×",
            escape(str(ep.get("error") or ep.get("signature") or ""))[:100],
            escape(str(ep.get("fix") or ""))[:140],
        )
    tip = Text("Injected only when a matching error recurs (0 tokens on normal turns). Remove: /memory forget-episode <#|text>  ·  /memory clear-episodes", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] ⚡ Episodic Error Memory ({len(episodes)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def pol_broken(info) -> bool:
    return info.get("problem") != (info.get("daily") or {}).get("problem")


def show_budget(info):
    """/budget & /route: framed panel showing spending caps, daily ledger, and Smart Cost Router."""
    pol = info.get("policy") or {}
    sess = info.get("session") or {}
    daily = info.get("daily") or {}
    route = info.get("route") or {}

    from swarm.budget import usd

    def _cap_usd(val):
        return usd(val) if val is not None else "[dim]unlimited[/]"

    def _cap_tok(val):
        return f"{int(val):,}" if val is not None else "[dim]unlimited[/]"

    tbl = Table(show_header=False, box=None, pad_edge=False)
    tbl.add_column("Field", style="bold cyan", no_wrap=True)
    tbl.add_column("Value", overflow="fold")
    tbl.add_row("Turn cap", f"{_cap_usd(pol.get('turn_usd'))}  ·  tokens: {_cap_tok(pol.get('turn_tokens'))}")
    tbl.add_row("Session cap", f"${float(sess.get('usd') or 0):.4f} / {_cap_usd(pol.get('session_usd'))}  ·  tokens: {int(sess.get('tokens') or 0):,} / {_cap_tok(pol.get('session_tokens'))}")
    tbl.add_row(f"Daily ({daily.get('date', 'UTC')})", f"${float(daily.get('usd') or 0):.4f} / {_cap_usd(pol.get('daily_usd'))}  ({int(daily.get('calls') or 0)} calls · {int(daily.get('tokens') or 0):,} tok)")
    tbl.add_row("Warning at", f"{int(round(float(pol.get('warn_pct') or 0.8) * 100))}% of active cap")
    rmode = str(route.get("mode") or "off")
    pinned = bool(route.get("pin_single"))
    mode_badge = "[bold green]smart (auto)[/]" if rmode == "auto" else ("[bold yellow]eco[/]" if rmode == "eco" else "[dim]single model (off)[/]")
    if pinned and rmode != "off":
        mode_badge += " [bold magenta](pinned single for this chat)[/]"
    fast_res = str(route.get("fast_model_resolved") or "") or "(auto / pool)"
    tbl.add_row("Strategy", f"{mode_badge}  ·  primary: {escape(str(route.get('primary_model') or '(current)'))}  ·  fallback fast: {escape(fast_res)}")
    cs_tok = int(route.get("cache_sticky_tokens") or 0)
    sub_on = bool(route.get("route_subagents", True))
    tbl.add_row("Guardrails", f"cache-sticky: {f'{cs_tok:,} tok' if cs_tok else 'off'}  ·  subagents: {'pool' if sub_on else 'inherit'}  ·  escalate: {int(route.get('escalate_after_failures') or 2)} fail / {int(route.get('escalate_after_steps') or 6)} steps")
    saved_sess = float(sess.get("router_saved_usd") or 0.0)
    saved_day = float(daily.get("router_saved_usd") or 0.0)
    tbl.add_row("Router stats", f"fast={int(sess.get('fast_turns') or 0)} · strong={int(sess.get('strong_turns') or 0)} · escalated={int(sess.get('escalations') or 0)} · saved=${saved_sess:.4f} (today ${saved_day:.4f})")

    pool = route.get("pool") or []
    parts = [tbl]
    if info.get("odd"):
        parts.insert(0, Text(f"⚠ Not understood in {info.get('config_path')}: {info['odd']}\n", style="yellow"))
    if info.get("problem"):
        where = info.get("config_path") if pol_broken(info) else "the file with today's spending"
        parts.insert(0, Text(f"⚠ Nothing is spent until this is repaired: {where} has a mistake in it ({info['problem']}).\n", style="yellow"))
    if pool:
        ptbl = Table(title="[bold]Registered Model Pool[/]", title_justify="left", box=box.SIMPLE, pad_edge=False)
        ptbl.add_column("#", style="dim", justify="right", no_wrap=True)
        ptbl.add_column("Model", style="bold")
        ptbl.add_column("Cost", no_wrap=True)
        ptbl.add_column("Tier", no_wrap=True)
        ptbl.add_column("Vision", no_wrap=True)
        ptbl.add_column("Status", no_wrap=True)
        for idx, row in enumerate(pool, 1):
            en = bool(row.get("enabled", True))
            ptbl.add_row(
                str(idx),
                escape(str(row.get("spec") or "")),
                escape(str(row.get("cost") or "paid")),
                escape(str(row.get("tier") or "balanced")),
                "yes" if row.get("effective_vision") else "no",
                "[green]active[/]" if en else "[dim]paused[/]",
            )
        parts.append(ptbl)
    tip = Text("Commands: /route single|smart|eco · /route pin on|off · /route pool detect|add <model> [--local|--subscribed|--free|--paid] · /budget turn|session|daily <$amt|off>", style="dim")
    parts.append(tip)
    console.print(Panel(Group(*parts), title="[bold green] 💰 Spending Caps, Strategy & Model Pool [/]",
                        title_align="left", border_style="green", box=box.ROUNDED, padding=(0, 1)))


def show_pool_candidates(candidates):
    """/route pool detect: show local & connected models ready to register in the pool."""
    if not candidates:
        info("No local or connected models detected. Start Ollama/LM Studio or connect a provider with `/provider connect`.")
        return
    tbl = Table(box=box.SIMPLE, pad_edge=False)
    tbl.add_column("#", style="dim", justify="right", no_wrap=True)
    tbl.add_column("Model Spec", style="bold")
    tbl.add_column("Cost", no_wrap=True)
    tbl.add_column("Tier", no_wrap=True)
    tbl.add_column("Vision", no_wrap=True)
    tbl.add_column("Pool", no_wrap=True)
    for idx, c in enumerate(candidates, 1):
        tbl.add_row(
            str(idx),
            escape(str(c.get("spec") or "")),
            escape(str(c.get("cost") or "paid")),
            escape(str(c.get("tier") or "balanced")),
            "yes" if c.get("vision") else "no",
            "[green]registered[/]" if c.get("already_in_pool") else "[dim]available[/]",
        )
    tip = Text("Register any model: /route pool add <spec> [--subscribed|--local|--free|--paid] [--tier fast|balanced|strong]", style="dim")
    console.print(Panel(Group(tbl, tip), title="[bold cyan] 🔍 Detected Models for Your Pool [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_memory_paths(proj_path, global_path):
    """/memory path: framed panel showing project and global memory file locations."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("scope", style="bold cyan", no_wrap=True)
    table.add_column("path", overflow="fold")
    table.add_row("Project", escape(str(proj_path)))
    table.add_row("Global", escape(str(global_path)))
    tip = Text("Project instruction docs (`SWAX.md`, `AGENTS.md`, `CLAUDE.md`) are also loaded automatically.", style="dim")
    console.print(Panel(Group(table, tip), title="[bold cyan] 🧠 Memory Paths [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_hooks(rows, status_tag):
    """/hooks [list]: framed table of configured lifecycle hooks."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("event", style="bold cyan", no_wrap=True)
    table.add_column("matcher", no_wrap=True)
    table.add_column("action", overflow="fold")
    table.add_column("flags", no_wrap=True)
    for r in rows:
        ht = str(r.get("type", "command"))
        prefix = f"[magenta][{escape(ht)}][/] " if ht != "command" else ""
        if_part = f" [dim]if={escape(str(r['if']))}[/]" if r.get("if") else ""
        flags = []
        if r.get("once"):
            flags.append("[dim]once:done[/]" if r.get("fired_ok") else "[cyan]once[/]")
        if r.get("block_on_fail"):
            flags.append("[red]block[/]")
        if r.get("async"):
            flags.append("[cyan]async[/]")
        table.add_row(
            f"#{r['index']}",
            escape(str(r["event"])),
            escape(str(r["matcher"])),
            f"{prefix}{escape(str(r['command']))}{if_part}",
            " ".join(flags) or "[dim]—[/]",
        )
    tip = Text("Commands: /hooks add <Event> <matcher> <cmd>  ·  /hooks remove <#>  ·  /hooks test <Event>  ·  /hooks on|off", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 🪝 Lifecycle Hooks ({len(rows)}) · {status_tag} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_hook_events(valid_events, blocking_events):
    """/hooks events: framed 2-column table of all lifecycle hook events."""
    evs = list(valid_events)
    half = (len(evs) + 1) // 2
    table = Table(show_header=False, box=None, pad_edge=False, expand=True)
    table.add_column("left", overflow="fold")
    table.add_column("right", overflow="fold")
    def _fmt(ev):
        blk = " [yellow](can block)[/]" if ev in blocking_events else ""
        return f"• [bold]{escape(str(ev))}[/]{blk}"
    for i in range(half):
        left = _fmt(evs[i])
        right = _fmt(evs[i + half]) if i + half < len(evs) else ""
        table.add_row(left, right)
    tip = Text("Add a hook with `/hooks add <Event> <matcher> <cmd>` or scaffold `.agent/hooks.json` via `/hooks init`.", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 🪝 Lifecycle Hook Events ({len(evs)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_hook_test_results(event, results):
    """/hooks test: framed summary of dry-run hook executions."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("status", no_wrap=True)
    table.add_column("exit", justify="right", no_wrap=True)
    table.add_column("command", overflow="fold")
    table.add_column("details", overflow="fold")
    for hr in results:
        tag = "[red]BLOCKED[/]" if hr.blocked else ("[cyan]ASYNC[/]" if hr.async_started else ("[green]OK[/]" if hr.ok else "[yellow]WARN[/]"))
        extra = []
        if hr.permission_decision:
            extra.append(f"permissionDecision={hr.permission_decision}")
        if hr.decision:
            extra.append(f"decision={hr.decision}")
        if hr.reason:
            extra.append(f"reason={hr.reason[:120]}")
        if hr.additional_context:
            extra.append(f"additionalContext={hr.additional_context[:120]!r}")
        if hr.system_message:
            extra.append(f"systemMessage={hr.system_message[:120]!r}")
        if hr.updated_input:
            extra.append(f"updatedInput={hr.updated_input}")
        if hr.output and not hr.reason and not hr.suppress_output:
            extra.append(hr.output[:160])
        table.add_row(tag, str(hr.exit_code), escape(str(hr.command)), escape(" · ".join(extra)) if extra else "[dim]—[/]")
    console.print(Panel(table, title=f"[bold cyan] 🪝 Hook Test · {escape(str(event))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_web_status(wc):
    """/web status: framed panel showing Live Web Mission Control Cockpit status."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value", overflow="fold")
    if wc is not None:
        table.add_row("Status", "[green]● running[/]")
        table.add_row("URL", escape(str(wc.link)))
    else:
        table.add_row("Status", "[dim]○ stopped[/]")
        table.add_row("URL", "[dim]Not running[/]")
    tip = Text("Commands: /web start [port]  ·  /web status  ·  /web stop", style="dim")
    console.print(Panel(Group(table, tip), title="[bold cyan] 🌐 Web Mission Control [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_artifacts(records, web_cockpit=None, local_time_fn=None):
    """/artifact [list]: framed table of published live artifacts."""
    fmt_ts = local_time_fn or (lambda s: s)
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("id", style="bold", no_wrap=True)
    table.add_column("kind", style="cyan", no_wrap=True)
    table.add_column("ver", style="green", justify="right", no_wrap=True)
    table.add_column("title", overflow="fold")
    table.add_column("updated", style="dim", no_wrap=True)
    for r in records:
        title = escape(str(r.title))
        if web_cockpit is not None:
            title += f"\n[dim]{escape(str(web_cockpit.artifact_link(r.artifact_id)))}[/]"
        table.add_row(
            escape(str(r.artifact_id)),
            escape(str(r.kind)),
            f"v{r.current_version}",
            title,
            escape(str(fmt_ts(r.updated_at))),
        )
    tip = Text(
        "Commands: /artifact open <id>  ·  /artifact history <id>  ·  /artifact update <id> :: <content>  ·  /artifact delete <id>",
        style="dim",
    )
    console.print(Panel(Group(table, tip), title=f"[bold cyan] ✦ Live Artifacts ({len(records)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_artifact_history(rec, local_time_fn=None):
    """/artifact history <id>: framed version history table for one artifact."""
    fmt_ts = local_time_fn or (lambda s: s)
    header = Text.assemble(("Title: ", "bold"), (str(rec.title), ""), ("  ·  current=", "dim"), (f"v{rec.current_version}", "green"))
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("ver", style="bold", no_wrap=True)
    table.add_column("kind", style="cyan", no_wrap=True)
    table.add_column("size", justify="right", no_wrap=True)
    table.add_column("author", no_wrap=True)
    table.add_column("created", style="dim", no_wrap=True)
    table.add_column("notes", overflow="fold")
    for v in reversed(rec.versions):
        ver_s = f"v{v.version}" + (" [green]◀[/]" if v.version == rec.current_version else "")
        notes = []
        if v.rollback_from:
            notes.append(f"[yellow]rollback from v{v.rollback_from}[/]")
        if v.summary:
            notes.append(escape(str(v.summary)))
        table.add_row(
            ver_s,
            escape(str(v.kind)),
            f"{v.size_bytes:,} B",
            escape(str(v.author)),
            escape(str(fmt_ts(v.created_at))),
            " · ".join(notes) if notes else "[dim]—[/]",
        )
    tip = Text(f"Rollback with `/artifact rollback {rec.artifact_id} <version>` or export with `/artifact export {rec.artifact_id}`.", style="dim")
    console.print(Panel(Group(header, table, tip), title=f"[bold cyan] ✦ Artifact History · {escape(str(rec.artifact_id))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_channels_status(rows, pending):
    """/channels [status|list]: framed table of active channels and pending pairing requests."""
    blocks = []
    if rows:
        table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
        table.add_column("channel", style="bold", no_wrap=True)
        table.add_column("kind", style="cyan", no_wrap=True)
        table.add_column("relay", no_wrap=True)
        table.add_column("endpoint", overflow="fold")
        table.add_column("paired senders", overflow="fold")
        for r in rows:
            relay = "[green]ON[/]" if r.get("permission_relay") else "[dim]off[/]"
            ep = escape(str(r.get("endpoint", "")))
            if r.get("secret_hint"):
                ep += f"\n[dim]secret={escape(str(r['secret_hint']))}[/]"
            if r.get("problem"):
                ep += f"\n[red]{escape(str(r['problem']))}[/]"
            senders = ", ".join(escape(str(s)) for s in (r.get("paired_senders") or [])) or "[dim]none paired[/]"
            table.add_row(escape(str(r["name"])), escape(str(r["kind"])), relay, ep, senders)
        blocks.append(table)
    if pending:
        if blocks:
            blocks.append(Text())
        blocks.append(Text("🔑 Pending Pairing Requests:", style="bold yellow"))
        for p in pending:
            who = f"{p['sender_id']} ({p['display_name']})" if p.get("display_name") else str(p["sender_id"])
            blocks.append(Text(f"  • {p['channel']} from {who} -> /channels pair {p['channel']} {p['code']}"))
    blocks.append(Text("Commands: /channels start <kind>  ·  /channels pair <ch> <code>  ·  /channels allowlist  ·  /channels stop <name>", style="dim"))
    title = f"[bold cyan] 📡 Active Channels ({len(rows)}) [/]" if rows else "[bold yellow] 🔑 Pending Channel Pairings [/]"
    console.print(Panel(Group(*blocks), title=title, title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_channels_allowlist(data):
    """/channels allowlist [channel]: framed table of paired/allowlisted senders."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("channel", style="bold cyan", no_wrap=True)
    table.add_column("allowed senders", overflow="fold")
    for ch_name, senders in sorted(data.items()):
        table.add_row(escape(str(ch_name)), escape(", ".join(senders)) if senders else "[dim](none)[/]")
    tip = Text("Commands: /channels allow <ch> <id>  ·  /channels revoke <ch> <id>", style="dim")
    console.print(Panel(Group(table, tip), title="[bold cyan] 🔑 Channel Sender Allowlists [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_agent_profiles(found, untrusted=()):
    """/agents list: framed table of built-in, user, and project custom subagent profiles."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("name", style="bold cyan", no_wrap=True)
    table.add_column("source", no_wrap=True)
    table.add_column("config", overflow="fold")
    table.add_column("description", overflow="fold")
    for name in sorted(found):
        a = found[name]
        meta = []
        if a.model:
            meta.append(f"model={a.model}")
        if a.effort:
            meta.append(f"effort={a.effort}")
        if a.memory:
            meta.append(f"memory={a.memory}")
        if a.isolation:
            meta.append(f"isolation={a.isolation}")
        if a.permission_mode:
            meta.append(f"perm={a.permission_mode}")
        if a.tools:
            meta.append(f"tools={len(a.tools)}")
        desc = (a.description or "").splitlines()[0][:100]
        table.add_row(
            escape(str(a.name)),
            escape(str(a.source)),
            escape(", ".join(meta)) if meta else "[dim]default[/]",
            escape(desc),
        )
    blocks = [table]
    if untrusted:
        blocks.append(Text(f"⚠ Skipped untrusted project agent(s): {', '.join(untrusted)} (restart with --trust to load).", style="yellow"))
    blocks.append(Text("Commands: /agents show <name>  ·  /agents new <name> [--project] <desc>  ·  /agents view", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] 🤖 Agent Profiles ({len(found)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_agent_profile(a):
    """/agents show <name>: framed inspection card for one subagent profile."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value", overflow="fold")
    src = f"{a.source} · {a.path}" if a.path else str(a.source)
    table.add_row("Source", escape(src))
    table.add_row("Description", escape(str(a.description or "—")))
    table.add_row("Model / Effort", f"{escape(str(a.model or 'inherit'))} · effort={escape(str(a.effort or 'default'))} · max_turns={a.max_turns or 12}")
    table.add_row("Tools", escape(", ".join(a.tools)) if a.tools else "all (minus disallowed)")
    if a.disallowed_tools:
        table.add_row("Disallowed", escape(", ".join(a.disallowed_tools)))
    if a.permission_mode:
        table.add_row("Permissions", f"{escape(str(a.permission_mode))} (monotonic — can only restrict)")
    if a.isolation:
        table.add_row("Isolation", escape(str(a.isolation)))
    if a.skills:
        table.add_row("Skills", escape(", ".join(a.skills)))
    if a.memory:
        table.add_row("Memory", escape(str(a.memory)))
    if a.omit_memory or a.omit_git:
        table.add_row("Light startup", f"omit_memory={a.omit_memory}, omit_git={a.omit_git}")
    blocks = [table]
    if a.prompt:
        blocks.append(Text())
        blocks.append(Text("Prompt:", style="bold cyan"))
        blocks.append(Text(str(a.prompt)[:1200]))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] 🤖 Agent Profile · {escape(str(a.name))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_agent_peek(item):
    """/bg peek <id>: framed live preview card of an active or background agent."""
    blocks = [Text.assemble(("Status: ", "bold"), (str(item.status_label), "cyan"))]
    if item.peek_lines:
        blocks.append(Text())
        for ln in item.peek_lines:
            blocks.append(Text(str(ln)))
    blocks.append(Text())
    blocks.append(Text(f"Commands: /to {item.id} <msg>  ·  /bg stop {item.id}  ·  /bg list", style="dim"))
    console.print(Panel(Group(*blocks), title=f"[bold cyan] 🔍 Agent Peek · {escape(str(item.id))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_peers(my_name, my_root, helpers, others, *, net_addr=None, net_peers=()):
    """/peers: framed summary of Hub helpers, other local swax terminals, and Swax Network peers."""
    blocks = [Text.assemble(("This terminal: ", "bold cyan"), (str(my_name), "bold"), (f"  ({my_root})", "dim"))]
    if helpers:
        blocks.append(Text())
        blocks.append(Text("Hub helpers (this process):", style="bold"))
        for h in helpers:
            blocks.append(Text.assemble(("  • ", "dim"), (str(h["name"]), "bold"), (f" ({h['state']}) · {h['model']}", "")))
    blocks.append(Text())
    blocks.append(Text("Other local swax sessions on this PC:", style="bold"))
    if not others:
        blocks.append(Text("  (none — start another `swax --name <name>` in a second terminal to message across sessions)", style="dim"))
    else:
        for p in others:
            blocks.append(Text.assemble(
                ("  • ", "dim"),
                (str(p.name), "bold cyan"),
                (f" ({p.status}) · {p.model or 'model'} · {p.root}", ""),
            ))
    if net_addr:
        blocks.append(Text())
        blocks.append(Text(f"Swax Network ({net_addr}):", style="bold magenta"))
        if not net_peers:
            blocks.append(Text("  (no other developers online)", style="dim"))
        else:
            for p in net_peers:
                tags = ", ".join(p.get("tags") or []) or "general"
                blocks.append(Text.assemble(
                    ("  • ", "dim"),
                    (str(p["address"]), "bold"),
                    (f" ({p.get('status', 'online')}) · tags: {tags}", ""),
                ))
    blocks.append(Text())
    blocks.append(Text("Commands: /peers send <session> <msg>  ·  /rename <name>  ·  /net peers", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold cyan] 🔗 Reachable Peers [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_loans(model_name, current, recent, daily_limit):
    """/borrow [status]: framed panel of active model borrowing, recent loans, and lending limit."""
    import time as _time

    blocks = []
    if current is not None:
        blocks.append(Text.assemble(
            ("Active: ", "bold cyan"),
            (f"Using {model_name}: {current.left:,} of {current.granted:,} tokens left. ", ""),
            ("/borrow stop to go back.", "dim"),
        ))
    else:
        blocks.append(Text.assemble(("Active: ", "bold cyan"), (f"Using your own model, {model_name}.", "")))
    if recent:
        tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
        for col in ("side", "who", "tokens used", "requests", "state"):
            tbl.add_column(col, overflow="fold")
        for ln in recent:
            hours = max(0.0, (ln.expires - _time.time()) / 3600)
            tbl.add_row(
                "lent to" if ln.side == "lent" else "borrowed from",
                escape(str(ln.peer)),
                f"{ln.used:,} / {ln.granted:,}",
                f"{ln.calls_used} / {ln.calls}",
                escape(str(ln.problem())) if ln.problem() else f"open, {hours:.0f}h left",
            )
        blocks.append(tbl)
    limit = f"{daily_limit:,} tokens a day for each friend" if daily_limit else "off"
    blocks.append(Text.assemble(("Lending: ", "bold"), (f"{limit}. You approve each loan.", "")))
    blocks.append(Text("Commands: /borrow @friend [tokens]  ·  /borrow limit <tokens|off>  ·  /borrow stop", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold cyan] 🤝 Model Borrowing & Lending [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_chat_friends(entries):
    """/chat: framed list of friends with unread counts and active chat indicator."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("friend", style="bold cyan", no_wrap=True)
    table.add_column("status", overflow="fold")
    for name, unread, active in entries:
        parts = []
        if active:
            parts.append("[green]● chatting now[/]")
        if unread:
            parts.append(f"[yellow]{unread} new[/]")
        table.add_row(escape(str(name)), " · ".join(parts) if parts else "[dim]idle[/]")
    tip = Text("Commands: /chat @name [message]  ·  /chat off  ·  /chat send|drop", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 💬 Chat Friends ({len(entries)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_docker_status(running, detail, sb):
    """/docker [status]: framed Docker engine status and execution target card."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value", overflow="fold")
    if running:
        table.add_row("Engine", f"[green]● {escape(str(detail))}[/]")
    else:
        hint = "" if detail == "not installed" else "  ·  Start it with /docker start"
        table.add_row("Engine", f"[yellow]○ {escape(str(detail))}[/][dim]{hint}[/]")
    where = f"in container image {escape(str(sb.docker_image))}" if sb.in_container else "on this PC (/sandbox to change it)"
    table.add_row("Execution", where)
    tip = Text("Commands: /docker status  ·  /docker start  ·  /sandbox docker  ·  /sandbox image <name>", style="dim")
    console.print(Panel(Group(table, tip), title="[bold cyan] 🐳 Docker Engine [/]",
                        title_align="left", border_style="green" if running else "yellow", box=box.ROUNDED, padding=(0, 1)))


def show_guardrails_audit(rows, local_time_fn):
    """/guardrails audit: framed table of recent guardrail audit events."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("time", style="dim", no_wrap=True)
    table.add_column("layer", style="cyan", no_wrap=True)
    table.add_column("action", no_wrap=True)
    table.add_column("detail", overflow="fold")
    for r in rows:
        what = r.get("reason") or r.get("secrets") or r.get("patterns") or r.get("risks") or ""
        if not what:
            what = ", ".join(f"{k} {r[k]}" for k in ("tool", "repeats", "edited", "by") if r.get(k))
        table.add_row(
            escape(str(local_time_fn(str(r.get("ts", ""))))),
            escape(str(r.get("layer", ""))),
            escape(str(r.get("action", ""))),
            escape(str(what)),
        )
    console.print(Panel(table, title=f"[bold cyan] 🛡 Guardrail Audit ({len(rows)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_guardrails_scan(secrets, injections, risks):
    """/guardrails test <text>: framed dry-run DLP/injection/code-safety scan card."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("layer", style="bold cyan", no_wrap=True)
    table.add_column("findings", overflow="fold")
    table.add_row("DLP secrets", f"[red]{escape(str(secrets))}[/]" if secrets else "[green](none)[/]")
    table.add_row("Prompt injection", f"[yellow]{escape(str(injections))}[/]" if injections else "[green](none)[/]")
    table.add_row("Code safety", f"[yellow]{escape(str(risks))}[/]" if risks else "[green](none)[/]")
    border = "yellow" if (secrets or injections or risks) else "green"
    console.print(Panel(table, title="[bold cyan] 🛡 Guardrail Scan [/]",
                        title_align="left", border_style=border, box=box.ROUNDED, padding=(0, 1)))


def show_opik_status(ping, tracing, base_url):
    """/opik [status]: framed Opik observability connection & live tracing card."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value", overflow="fold")
    if ping.get("ok"):
        table.add_row("Status", "[green]● connected[/]")
        table.add_row("API / UI", f"{escape(str(ping.get('url', '')))}  ·  UI: {escape(str(ping.get('ui_url', '')))}")
        table.add_row("Project", f"workspace={escape(str(ping.get('workspace', '')))} · project={escape(str(ping.get('project', '')))}")
        table.add_row("Tracing", "[green]ON[/]" if tracing else "[dim]OFF[/]")
    else:
        table.add_row("Status", f"[yellow]○ not reachable[/] ({escape(str(base_url))})")
        table.add_row("Looked at", escape(", ".join(str(u) for u in (ping.get("tried") or []))))
        table.add_row("Hint", "Start Opik in Docker Desktop (http://localhost:5173) or set `OPIK_URL_OVERRIDE`.")
    tip = Text("Commands: /opik on [url] [project]  ·  /opik off  ·  /opik sync-evals  ·  /opik pull-failures", style="dim")
    console.print(Panel(Group(table, tip), title="[bold cyan] 🔭 Opik Observability [/]",
                        title_align="left", border_style="green" if ping.get("ok") else "yellow", box=box.ROUNDED, padding=(0, 1)))


def show_replay_list(tapes):
    """/replay [list]: framed table of recorded session tapes."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("tape", style="bold cyan", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("steps", justify="right", no_wrap=True)
    table.add_column("prompt", overflow="fold")
    for t in tapes[:15]:
        badge = (
            "[cyan]… running[/]" if t.outcome == "running"
            else "[green]✓ ok[/]" if not t.failed
            else "[yellow]! finished, with a problem[/]" if t.outcome == "done"
            else "[yellow]‖ paused[/]" if t.outcome == "step_limit"
            else "[yellow]■ stopped by you[/]" if t.outcome == "stopped"
            else "[red]✗ cut off[/]" if t.outcome == "cut_off"
            else "[red]✗ fail[/]"
        )
        prompt = escape(" ".join(str(t.prompt).split())[:55])
        if t.failure_reason and t.outcome not in ("step_limit", "stopped"):
            prompt += f" [dim]· {escape(str(t.failure_reason)[:50])}[/]"
        table.add_row(escape(str(t.tape_id)), badge, str(len(t.steps)), prompt)
    tip = Text("Commands: /replay inspect <id>  ·  /replay run <id> [profile]  ·  /replay export-eval <id> [out.json]", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 🎞 Session Replay Tapes ({len(tapes)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_session_paths(info):
    """/sessions paths: framed table of swax home, sessions, skills, MCP, and permissions paths."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("label", style="bold cyan", no_wrap=True)
    table.add_column("paths", overflow="fold")
    table.add_row("Global swax home", escape(str(info["swax_home"])))
    table.add_row("Sessions root", escape(str(info["sessions_dir"])))
    table.add_row("This project's dir", escape(str(info["project_sessions_dir"])))
    table.add_row("Global skills dirs", escape(", ".join(info["global_skills"])))
    table.add_row("Project skills dirs", escape(", ".join(info["project_skills"])))
    table.add_row("Global MCP configs", escape(", ".join(info["global_mcp"])))
    table.add_row("Global permissions", escape(", ".join(info["global_permissions"])))
    console.print(Panel(table, title="[bold cyan] 📁 Swax Storage Paths [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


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
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, padding=(0, 2, 0, 0))
    for head in ("Language", "Server", "Without it", "Get one"):
        table.add_column(head, overflow="fold")
    for r in sorted(rows, key=lambda r: not here & set(r.suffixes)):
        used = bool(here & set(r.suffixes))
        table.add_row(Text(r.languages, style="bold" if used else "dim"), Text(f"✓ {r.server}", style="green") if r.server else Text("none", style="yellow" if used else "dim"),
                      Text(r.programs or "-", style="dim"), Text("" if r.server else r.get, style="cyan" if used else "dim"))
    tip = Text(("In VS Code the editor lays out and checks first, then these. " if editor else "")
               + "Bold: in this project. Each file swax writes is laid out and checked before anything is run.", style="dim")
    console.print(Panel(Group(table, tip), title="[bold bright_cyan] ⚙ Language Servers (LSP) [/]",
                        title_align="left", border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1)))


def show_skills(cat):
    """All of one project, by where they are from. The model sees the first two groups with their descriptions."""
    from swarm import paths

    inner_w = max(30, console.width - 6)
    blocks = []
    for source, title, empty in (("project", "This project", "none yet: .agent/skills/<name>/SKILL.md, or .claude/skills"),
                                 ("mine", f"Yours, for all projects ({paths.own_skills_dir()})", "none yet: /skills add <name> copies one there")):
        names = cat.of(source)
        blocks.append(Text(f"{title}: ", style="bold").append(str(len(names)) if names else empty, style="" if names else "dim"))
        if names:
            blocks.append(_skill_lines([(n, source, " ".join(str(cat.skills[n].get("description", "")).split())) for n in names], inner_w))
    shipped, others = sorted(cat.of("swax")), cat.of("home")
    if all_of_swax := sorted(cat.shipped - set(cat.off)):
        also = len(all_of_swax) - len(shipped)
        blocks.append(Text(f"Come with swax: {len(all_of_swax)}", style="bold").append(f"  {also} of them you have yourself too: yours are used" if also else "", style="dim"))
        blocks.append(Text("  " + ", ".join(all_of_swax), style="green"))
    if others:
        blocks.append(Text(f"Of Claude Code, Codex and others on this computer: {len(others)}", style="bold"))
    if cat.off:
        blocks.append(Text(f"Turned off: {len(cat.off)}", style="bold").append("  " + _fit(", ".join(sorted(cat.off)), 300), style="dim"))
    blocks.append(Text())
    blocks.append(Text("swax uses one by itself when it fits. /<name> starts one, /skills <words> searches all, "
                       "/skills audit checks token cost, /skills add <name> [--project] copies one to change it, /skills off <name> turns it off.", style="dim"))
    console.print(Panel(Group(*blocks), title="[bold bright_cyan] ✦ Skills [/]",
                        title_align="left", border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1)))


def show_skills_audit(rep):
    """/skills audit: token cost and layout recommendations in a framed card."""
    bs = rep["by_source"]
    tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    tbl.add_column("Metric", style="bold cyan", no_wrap=True)
    tbl.add_column("Value", overflow="fold")
    tbl.add_row("Skills total", f"{rep['total']}  (mine={bs.get('mine', 0)}, project={bs.get('project', 0)}, home/cold={bs.get('home', 0)}, swax={bs.get('swax', 0)})")
    tbl.add_row("Upfront prompt cost", f"~{rep['prompt_tokens']:,} tokens/call ({rep['prompt_chars']:,} chars across {rep['listed_count']} listed skill(s))")
    tbl.add_row("Gated skills", f"paths={rep['path_scoped']} · manual-only={rep['manual_only']} · forked-listed={rep['forked_listed']}")
    blocks = [tbl]
    if rep["oversized"]:
        blocks.append(Text())
        blocks.append(Text("Largest always-listed SKILL.md files (>8 KB):", style="bold yellow"))
        for item in rep["oversized"][:8]:
            blocks.append(Text(f"  • {item['name']} ({item['source']}): {item['bytes'] // 1024} KB (~{item['est_tokens']:,} tokens)"))
    blocks.append(Text())
    blocks.append(Text("Recommendations:", style="bold bright_magenta"))
    for rec in rep["recommendations"]:
        blocks.append(Text(f"  - {rec}"))
    console.print(Panel(Group(*blocks), title="[bold cyan] 📊 Skills Token Audit [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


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
    hits = [tuple(no_codes(str(x)) for x in h) for h in hits]           # before it is measured, or the frame around it is bent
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
        warn(escape(result))
        return
    header = Text(result.splitlines()[0].split(" (")[0], style="bold")
    body = _skill_lines(hits, max(30, console.width - 6))
    tip = Text("★ = yours or the project's · /<name> starts one, or swax takes it when it fits", style="dim")
    console.print(Panel(Group(header, body, Text(), tip), title="[bold cyan] 🔎 Skills Search [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


# ------------------------------------------------------------------- input ---

def show_mcp(servers, config_path=None, notes=()):
    """/mcp: live health, discovered tools, calls, and errors for every MCP server."""
    for note in notes:
        warn(escape(str(note)))
    if not servers:
        hint = f" ({escape(str(config_path))})" if config_path else ""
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
        st = str(s.get("status", "idle"))
        st_cell = {"connected": "[green]● connected[/]", "offline": "[red]✗ offline[/]"}.get(st, f"[dim]○ {escape(st)}[/]")
        if s.get("error") and st == "offline":
            detail = f"[red]{escape(str(s['error']))}[/]"
        elif s.get("tools"):
            detail = escape(", ".join(s["tools"][:8])) + (f" (+{len(s['tools']) - 8} more)" if len(s["tools"]) > 8 else "")
        else:
            detail = f"[dim]{escape(str(s['target']))}[/]"
        if s.get("warning"):
            detail += f"\n[yellow]⚠ {escape(str(s['warning']))}[/]"
        calls_s = f"{s.get('calls', 0)}" + (f" [red]({s['errors']} err)[/]" if s.get("errors") else "")
        table.add_row(escape(str(s["name"])), escape(str(s["kind"])), st_cell, detail, calls_s)
    tip = Text("Commands: /mcp add <name> <url|cmd...> · /mcp reconnect <name> · /mcp remove <name> · /mcp reload", style="dim")
    console.print(Panel(Group(table, tip), title="[bold magenta] 🔌 MCP Servers [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


def show_tools(sources, skill_tools):
    """/tools: every tool source, including discovered MCP tool names and status."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("source", style="bold", no_wrap=True)
    table.add_column("kind", no_wrap=True)
    table.add_column("tools / target", overflow="fold")
    kinds = {"local": "[green]local[/]", "stdio": "[yellow]MCP stdio[/]", "http": "[magenta]MCP http[/]"}
    for s in sources:
        if s["kind"] != "local" and s.get("status") == "offline":
            why = no_codes(str(s.get("error") or ""))
            detail = "[red]offline[/]" + (f" ({escape(_fit(why, 70))})" if why else "")
        elif s["tools"]:
            detail = escape(no_codes(", ".join(s["tools"])))
        else:
            detail = f"[dim]{escape(no_codes(str(s['target'] or 'no tools yet')))}[/]  (tools named {escape(no_codes(s['name']))}_…)"
        table.add_row(escape(no_codes(s["name"])), kinds.get(s["kind"], escape(str(s["kind"]))), detail)
    table.add_row("skills", "[green]context[/]", escape(", ".join(skill_tools)))
    tip = Text(
        "Manage MCP servers: /mcp status | add <name> <url|cmd...> | reconnect | reload"
        if any(s["kind"] != "local" for s in sources)
        else "No MCP servers yet. Add live with /mcp add <name> <url|cmd...> or edit .agent/mcp.json + /mcp reload.",
        style="dim",
    )
    console.print(Panel(Group(table, tip), title="[bold cyan] 🧰 Tools & MCP Sources [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_net_peers(my_address, relay_url, status, peers):
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("address", style="bold", overflow="fold")
    table.add_column("role", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("tags", overflow="fold")
    table.add_column("helped", justify="right", no_wrap=True)
    for p in peers:
        addr = escape(str(p["address"])) + (" [green](you)[/]" if p["address"] == my_address else "")
        role = "[magenta]senior[/]" if p.get("role") == "senior" else "dev"
        st = str(p.get("status", "online"))
        st_cell = {"online": "[green]online[/]", "idle-only": "[yellow]idle-only[/]",
                   "dnd": "[dim]dnd[/]"}.get(st, escape(st))
        tags_s = escape(", ".join(str(t) for t in (p.get("tags") or []))) or "[dim]general[/]"
        table.add_row(addr, role, st_cell, tags_s, str(p.get("approved_count", 0)))
    blocks = [table]
    if all(p["address"] == my_address for p in peers):
        blocks.append(Text("Nobody else to show. People are listed only if they chose to be found or are your friends.", style="dim"))
    title = f"[bold cyan] ⬡ Swax Network · {escape(str(my_address))} ({escape(str(status))}) · {escape(str(relay_url))} [/]"
    console.print(Panel(Group(*blocks), title=title, title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_net_status(node, relay_label="", path_desc=""):
    """/net [status]: framed Swax Network connection status card."""
    table = Table(show_header=False, box=None, pad_edge=False)
    table.add_column("field", style="bold cyan", no_wrap=True)
    table.add_column("value", overflow="fold")
    if node is None:
        table.add_row("Status", "[dim]○ offline[/]")
        table.add_row("Join", escape("/net on <handle> [tags] [--senior] [--relay ws://...]"))
    elif not node.connected:
        table.add_row("Status", "[yellow]○ disconnected[/]")
        table.add_row("Detail", escape(str(node.offline_reason)))
    else:
        table.add_row("Status", f"[green]● online[/] ({escape(str(node.status))})")
        table.add_row("Address", f"[bold]{escape(str(node.identity.address))}[/] ({escape(str(node.role))})")
        table.add_row("Tags", escape(", ".join(node.tags) or "general"))
        table.add_row("Relay", f"{escape(str(relay_label))}{escape(str(path_desc))}")
    tip = Text("Commands: /net on <handle>  ·  /net friends  ·  /net peers  ·  /net inbox  ·  /net off", style="dim")
    console.print(Panel(Group(table, tip), title="[bold cyan] ⬡ Swax Network [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_net_friends(rows):
    """/net friends: framed table of accepted Swax Network friends."""
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("address", style="bold cyan", overflow="fold")
    table.add_column("role", no_wrap=True)
    table.add_column("trust", justify="right", no_wrap=True)
    table.add_column("helped", justify="right", no_wrap=True)
    table.add_column("tags", overflow="fold")
    for r in rows:
        tags = escape(", ".join(str(t) for t in (r.get("tags") or []))) or "[dim]general[/]"
        table.add_row(
            escape(str(r["address"])),
            escape(str(r.get("role", "dev"))),
            str(r.get("trust_score", "")),
            f"{r.get('helped_them', 0)}/{r.get('they_helped_me', 0)}",
            tags,
        )
    tip = Text("Commands: /chat @name  ·  /net greet @handle  ·  /net unfriend @handle  ·  /net block @handle", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 🤝 Swax Network Friends ({len(rows)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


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
        table.add_row(name + active, meta.get("kind", "—"), src_cell, st, escape(str(meta.get("detail", ""))))
    header = Text.assemble(
        ("OS: ", "bold cyan"), (info["os"], "bold white"),
        ("   ·   mode: ", "dim"), (info["mode"], "bold yellow"),
        ("   ·   active: ", "dim"), (info["active"], "bold green" if info["active"] != "off" else "bold red"),
        ("   ·   network: ", "dim"), (info["network"], "green" if info["network"] == "blocked" else "yellow"),
    )
    tip = Text(
        "Switch: /sandbox auto | mxc | gvisor | microvm | docker | bubblewrap | seatbelt | os | workspace | off\n"
        "Options: /sandbox net on|off  ·  /sandbox folder <path> [write]  ·  /sandbox image <docker-image>  ·  /sandbox refresh",
        style="dim",
    )
    console.print(Panel(Group(header, table, tip), title="[bold green] 🛡 Execution Sandbox [/]",
                        title_align="left", border_style="green", box=box.ROUNDED, padding=(0, 1)))


def show_sessions(records, *, active_id="", all_projects=False, home_dir="", subtitle="", total=0, unreadable=()):
    """/sessions: saved persistent sessions stored in ~/.swax/sessions."""
    from swarm.sessions import local_time
    if unreadable:
        names = ", ".join(escape(p.name) for p in unreadable[:5]) + (" …" if len(unreadable) > 5 else "")
        warn(f"Left out, the file is damaged and can't be read: {names} in {escape(str(unreadable[0].parent))}")
    if not records:
        scope = "across this PC" if all_projects else "for this folder"
        extra = f" ({subtitle})" if subtitle else ""
        info(f"No saved sessions {scope}{extra} yet. Sessions auto-save under {home_dir or '~/.swax/sessions'} after each turn.")
        return
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("session id", style="bold bright_cyan", no_wrap=True)
    table.add_column("title", overflow="fold")
    table.add_column("model", no_wrap=True)
    table.add_column("turns", justify="right", no_wrap=True)
    if all_projects:
        table.add_column("folder", style="dim", overflow="fold")
    table.add_column("updated", style="dim", no_wrap=True)
    for n, r in enumerate(records, 1):
        prefix = f"[dim]{n}[/] " + ("[yellow]📌 [/]" if getattr(r, "pinned", False) else "")
        suffix = ""
        if r.session_id == active_id:
            suffix += " [green]◀ current[/]"
        if getattr(r, "archived", False):
            suffix += r" [dim]\[archived][/]"
        sid = f"{prefix}{r.session_id}{suffix}"
        title_text = escape(_fit(r.title, 54))
        tags = getattr(r, "tags", None) or []
        if tags:
            title_text += "  " + " ".join(f"[magenta]#{t}[/]" for t in tags[:5])
        parent = getattr(r, "forked_from", "") or ""
        if parent:
            ft = getattr(r, "fork_turn", 0) or 0
            at_s = f"@t{ft}" if ft else ""
            title_text += f"  [dim]↳ {parent[-12:]}{at_s}[/]"
        row = [sid, title_text, escape(short_model(r.model)), str(r.turns)]
        if all_projects:
            row.append(escape(_fit(r.root, 36)))
        row.append(local_time(r.updated_at))
        table.add_row(*row)
    tip = Text(
        "Commands: /resume <id|latest>  ·  /fork [title] [--at N]  ·  /sessions search <q>  ·  "
        "/sessions pin|archive|tag <id>  ·  /sessions --archived  ·  /sessions --all",
        style="dim",
    )
    if total > len(records):
        tip = Text.assemble((f"{len(records)} of {total} are shown. More: /sessions --limit {total}, or look for words: /sessions search <q>\n", "yellow"), (tip.plain, "dim"))
    scope_label = "All Folders" if all_projects else "This Folder"
    if subtitle:
        scope_label += f" · {subtitle}"
    title = f"[bold cyan] 💾 Saved Sessions ({scope_label}) [/]"
    console.print(Panel(Group(table, tip), title=title, title_align="left",
                        border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_session_search(query, matches, *, all_projects=False):
    """/sessions search <query>: full-text transcript search results across saved sessions."""
    from swarm.sessions import local_time
    if not matches:
        scope = "across all folders" if all_projects else "in this folder"
        info(f"No saved sessions {scope} matched {query!r}.")
        return
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("session id", style="bold bright_cyan", no_wrap=True)
    table.add_column("title & match", overflow="fold")
    table.add_column("at", no_wrap=True, style="dim")
    table.add_column("hits", justify="right", no_wrap=True)
    if all_projects:
        table.add_column("folder", style="dim", overflow="fold")
    table.add_column("updated", style="dim", no_wrap=True)
    for n, m in enumerate(matches, 1):
        r = m.session
        sid = f"[dim]{n}[/] " + ("[yellow]📌 [/]" if r.pinned else "") + r.session_id + (r" [dim]\[archived][/]" if r.archived else "")
        tags = (" " + " ".join(f"[magenta]#{t}[/]" for t in r.tags[:4])) if r.tags else ""
        detail = f"[bold]{escape(_fit(r.title, 48))}[/]{tags}\n[dim]{escape(_fit(m.snippet, 120))}[/]"
        where = f"t{m.turn} · {m.role}" if m.turn else m.role
        row = [sid, detail, where, str(m.match_count)]
        if all_projects:
            row.append(escape(_fit(r.root, 30)))
        row.append(local_time(r.updated_at))
        table.add_row(*row)
    tip = Text("Tip: run `/resume <session_id>` to open a match, or `/fork --from <session_id> --at <turn>` to branch from it.", style="dim")
    scope = "All Folders" if all_projects else "This Folder"
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 🔎 Session Search: {escape(query)} ({len(matches)} match(es) · {scope}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_swarm_help():
    """/swarm (no args): framed usage & examples card."""
    tbl = Table(show_header=False, box=None, pad_edge=False, padding=(0, 2))
    tbl.add_column("Example", style="bold bright_magenta", no_wrap=True)
    tbl.add_column("Description", overflow="fold")
    tbl.add_row("/swarm <task 1> | <task 2> | <task 3>", "Run parallel workers in one shot")
    tbl.add_row("/swarm --worktree api: add auth | tests: add tests", "Isolate each worker in its own git worktree")
    tbl.add_row("/swarm --model ollama:qwen3:8b audit | check perf", "Pin workers to a specific model")
    tbl.add_row("/swarm --keep-open <task 1> | <task 2>", "Keep worker sessions alive after completion")
    tip = Text("Tip: Start swax with `swax --swarm` to let the lead LLM call `swarm_run` & `merge_agent` autonomously.", style="dim")
    console.print(Panel(Group(tbl, Text(), tip), title="[bold magenta] ⚡ Parallel Swarm [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))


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
        st = "[green]✓ done[/]" if ok_st else f"[red]✗ {escape(str(r.get('outcome', 'error')))}[/]"
        body = r.get("error") or r.get("answer") or "(no answer)"
        first = " ".join(str(body).strip().splitlines())
        branch = escape(str(r["branch"])) if r.get("branch") else "[dim]shared[/]"
        table.add_row(escape(str(r["name"])), st, f"{r.get('seconds', 0):.1f}s", branch, escape(_fit(first, 140)))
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
            t_tbl.add_row(escape(str(t["task_id"])), st_map.get(t["status"], escape(str(t["status"]))),
                          escape(str(t["owner"])) if t.get("owner") else "[dim]—[/]", escape(str(t["title"])), escape(_fit(t.get("result", ""), 80)))
        blocks.append(t_tbl)
    if findings:
        f_tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
        f_tbl.add_column("id", style="bold cyan", no_wrap=True)
        f_tbl.add_column("topic", style="bold green", no_wrap=True)
        f_tbl.add_column("author", no_wrap=True)
        f_tbl.add_column("finding", overflow="fold")
        for f in findings:
            f_tbl.add_row(escape(str(f["finding_id"])), escape(str(f["topic"])), escape(str(f["author"])), escape(str(f["content"])))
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
    tbl.add_row("saved allow", escape(", ".join(info["allow_rules"])) if info["allow_rules"] else "[dim](none)[/]")
    tbl.add_row("saved deny", escape(", ".join(info["deny_rules"])) if info["deny_rules"] else "[dim](none)[/]")
    tbl.add_row("saved ask", escape(", ".join(info.get("ask_rules") or [])) or "[dim](none)[/]")
    tbl.add_row("session allow", escape(", ".join(info["session_allow"])) if info["session_allow"] else "[dim](none)[/]")
    tbl.add_row("session deny", escape(", ".join(info["session_deny"])) if info["session_deny"] else "[dim](none)[/]")
    if info.get("session_ask"):
        tbl.add_row("session ask", escape(", ".join(info["session_ask"])))
    if info.get("session_policy") not in (None, "default"):
        tbl.add_row("this session", escape(str(info["session_policy"])))
    tip = Text("Commands: /permissions <mode> · /permissions allow|ask|deny <rule> · /permissions remove <rule>", style="dim")
    console.print(Panel(Group(header, modes, Text(), tbl, Text(), tip),
                        title="[bold yellow] 🔑 Tool Permissions [/]", title_align="left",
                        border_style="yellow", box=box.ROUNDED, padding=(0, 1)))


def show_guardrails(info):
    """/guardrails: active 6-layer AI guardrail profile, counters, and layer states."""
    prof = info["profile"]
    col = {"strict": "bold red", "standard": "bold green", "relaxed": "bold cyan", "off": "dim"}.get(prof, "white")
    taint_s = f"   ·   [bold red]TAINTED[/] ({escape(str(info['taint_reason']))})" if info.get("tainted") else ""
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
    tbl.add_row("6. Audit Log", f"[dim]{escape(str(info.get('audit_path', '')))}[/]")
    for problem in info.get("problems", []):
        tbl.add_row("[yellow]Problem[/]", f"[yellow]{escape(problem)}[/]")
    tip = Text("Switch: /guardrails relaxed | standard | strict | off  ·  /guardrails audit  ·  /guardrails test <text>  ·  /guardrails clear-taint", style="dim")
    console.print(Panel(Group(header, Text(), tbl, Text(), tip),
                        title="[bold bright_cyan] 🛡 AI Guardrails (6 Layers) [/]", title_align="left",
                        border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1)))


def _pol_badge(val):
    if val == "allow":
        return "[green]allow[/]"
    if val == "block":
        return "[bold red]block[/]"
    if val == "deny":
        return "[bold red]deny[/]"
    return "[yellow]ask[/]"


def show_apps(info, *, computer_on=False, computer_supported=True):
    """/apps: Authorized Apps allowlist, enforcement mode, and per-app read/write/send policies."""
    strict = bool(info.get("strict"))
    mode_s = "strict (allowlist only)" if strict else "balanced (prefer authorized)"
    mode_col = "bold green" if strict else "bold yellow"
    comp_s = "on" if computer_on else ("off" if computer_supported else "unsupported")
    comp_col = "bold green" if computer_on else "dim"
    header = Text.assemble(
        ("Mode: ", "bold cyan"), (mode_s, mode_col),
        ("   ·   Computer: ", "dim"), (comp_s, comp_col),
        ("   ·   config: ", "dim"), (str(info.get("config_path") or ""), "dim"),
    )
    parts = [header]
    if info.get("load_error"):
        parts.append(Text(f"⚠ {info['load_error']} {' (failed closed in strict mode)' if info.get('failed_closed', True) else ''}", style="bold red"))
    rows = info.get("apps") or []
    if rows:
        tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
        tbl.add_column("Role", style="bold cyan", no_wrap=True)
        tbl.add_column("App", overflow="fold")
        tbl.add_column("Kind", no_wrap=True)
        tbl.add_column("Target", style="dim", overflow="fold")
        tbl.add_column("Read", justify="center", no_wrap=True)
        tbl.add_column("Write", justify="center", no_wrap=True)
        tbl.add_column("Send/Del", justify="center", no_wrap=True)
        tbl.add_column("State", no_wrap=True)
        for row in rows:
            pol = row.get("policy") or {}
            st = "[green]active[/]" if row.get("enabled", True) else "[dim]paused[/]"
            kind_s = {"desktop": "desktop", "web": "web", "mcp": "mcp"}.get(row.get("kind", ""), str(row.get("kind", "")))
            tbl.add_row(
                escape(str(row.get("role", ""))),
                escape(str(row.get("label", ""))),
                escape(kind_s),
                escape(str(row.get("target", ""))),
                _pol_badge(pol.get("read", "ask")),
                _pol_badge(pol.get("write", "ask")),
                _pol_badge(pol.get("risky", "ask")),
                st,
            )
        parts.extend([Text(), tbl])
    else:
        parts.extend([
            Text(),
            Text("No apps authorized yet.", style="yellow" if strict else "dim"),
            Text("Authorize apps by role so swax never guesses which app to use:", style="dim"),
            Text("  /apps wizard                        # Auto-detect your default & running apps (interactive)", style="cyan"),
            Text("  /apps suggest                       # Preview recommended apps on this computer", style="cyan"),
            Text("  /apps add mail Outlook              # Desktop app (auto-resolves executable)", style="cyan"),
            Text("  /apps add mail https://mail.google.com  # Authorized web app domain", style="cyan"),
        ])
    tip = Text(
        "Manage: /apps add <role> <app|url> · /apps policy <role> <read|write|risky> <allow|ask|block> · /apps scan · /apps check <target> · /apps mode strict|balanced",
        style="dim",
    )
    parts.extend([Text(), tip])
    console.print(Panel(Group(*parts),
                        title="[bold bright_cyan] 🔐 Authorized Apps [/]", title_align="left",
                        border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1)))


def show_apps_scan(items, *, query=""):
    """/apps scan: installed apps discovered on this computer (off-limits already excluded)."""
    head = Text(f"Installed apps{f' matching {query!r}' if query else ''} ({len(items)} shown; terminals, code editors, password managers & security tools excluded):", style="dim")
    if not items:
        console.print(Panel(Group(head, Text(), Text("No matching apps found on this computer.", style="yellow")),
                            title="[bold cyan] 🔍 Installed Apps [/]", title_align="left",
                            border_style="cyan", box=box.ROUNDED, padding=(0, 1)))
        return
    tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("App", style="bold", overflow="fold")
    tbl.add_column("Suggested role", style="cyan", no_wrap=True)
    tbl.add_column("Target", style="dim", overflow="fold")
    tbl.add_column("Status", no_wrap=True)
    for it in items:
        auth_roles = it.get("authorized_roles") or []
        status_s = f"[green]authorized ({escape(', '.join(auth_roles))})[/]" if auth_roles else "[dim]not authorized[/]"
        tbl.add_row(
            escape(str(it.get("name", ""))),
            escape(str(it.get("suggested_role", ""))),
            escape(str(it.get("target", ""))),
            status_s,
        )
    tip = Text("Authorize one: /apps add <role> \"<App Name>\"   (e.g. /apps add mail \"Outlook\")", style="dim")
    console.print(Panel(Group(head, Text(), tbl, Text(), tip),
                        title="[bold cyan] 🔍 Installed Apps [/]", title_align="left",
                        border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_apps_check(report):
    """/apps check <target>: dry-run policy inspection for any app, exe, or URL."""
    head = Text.assemble(
        ("Target: ", "bold cyan"), (str(report.get("target", "")), "bold"),
        ("   ·   kind: ", "dim"), (str(report.get("kind", "")), "cyan"),
        ("   ·   mode: ", "dim"), (str(report.get("mode", "")), "bold green" if report.get("mode") == "strict" else "bold yellow"),
    )
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column(style="bold cyan", justify="right", no_wrap=True)
    tbl.add_column(no_wrap=True)
    tbl.add_column(overflow="fold")
    for label, key in (("Read / Look", "read"), ("Write / Click", "write"), ("Send / Delete", "risky")):
        row = report.get(key) or {}
        tbl.add_row(label, _pol_badge(str(row.get("verdict", "ask"))), escape(str(row.get("reason", ""))))
    matched = report.get("matched_roles") or []
    match_txt = Text(
        "Matched role(s): " + (", ".join(f"{m['role']} ({m['label']})" for m in matched) if matched else "(none)"),
        style="dim",
    )
    border = "red" if report.get("off_limits") else "cyan"
    console.print(Panel(Group(head, match_txt, Text(), tbl),
                        title="[bold cyan] 🔎 App Policy Check [/]", title_align="left",
                        border_style=border, box=box.ROUNDED, padding=(0, 1)))


def show_apps_suggestions(result):
    """/apps suggest & /apps wizard: curated local recommendations (OS defaults, running apps, MCP)."""
    items = result.get("suggestions") or []
    scanned = int(result.get("total_scanned") or 0)
    head = Text(
        f"Detected locally on this computer ({len(items)} suggested from {scanned} scanned apps; nothing is uploaded).",
        style="dim",
    )
    if not items:
        console.print(Panel(
            Group(head, Text(), Text("No work apps auto-detected here. Add any app, web domain, or MCP server with `/apps add <role> <target>`.", style="yellow")),
            title="[bold bright_cyan] ✨ Recommended Apps [/]", title_align="left",
            border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1),
        ))
        return
    tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("#", justify="right", style="bold", no_wrap=True)
    tbl.add_column("Role", style="bold cyan", no_wrap=True)
    tbl.add_column("App", overflow="fold")
    tbl.add_column("Kind", no_wrap=True)
    tbl.add_column("Why suggested", overflow="fold")
    tbl.add_column("Default policy", style="dim", overflow="fold")
    for idx, it in enumerate(items, 1):
        badges = []
        if it.get("already_authorized"):
            badges.append("[green]authorized[/]")
        if it.get("is_default"):
            badges.append("[bold green]default[/]")
        if it.get("is_running"):
            badges.append("[yellow]running[/]")
        if it.get("recommended") and not it.get("already_authorized"):
            badges.append("[cyan]★[/]")
        name_s = escape(str(it.get("label", ""))) + (f" {' '.join(badges)}" if badges else "")
        pol = it.get("default_policy") or {}
        pol_s = f"r={pol.get('read', 'allow')} w={pol.get('write', 'allow')} send={pol.get('risky', 'ask')}"
        tbl.add_row(
            str(idx),
            escape(str(it.get("role", ""))),
            name_s,
            escape(str(it.get("kind", "desktop"))),
            escape(str(it.get("reason", ""))),
            pol_s,
        )
    tip = Text("Authorize interactively: /apps wizard   ·   Or pick one: /apps add <role> <target>", style="dim")
    console.print(Panel(Group(head, Text(), tbl, Text(), tip),
                        title="[bold bright_cyan] ✨ Recommended Apps [/]", title_align="left",
                        border_style="bright_cyan", box=box.ROUNDED, padding=(0, 1)))


def show_apps_audit(entries, *, audit_file=""):
    """/apps audit: recent Authorized Apps security audit trail (~/.swax/apps_audit.jsonl)."""
    head = Text(f"Audit log: {audit_file} ({len(entries)} recent event{'s' if len(entries) != 1 else ''})", style="dim")
    if not entries:
        console.print(Panel(Group(head, Text(), Text("No Authorized Apps audit events recorded yet.", style="dim")),
                            title="[bold cyan] 📜 Authorized Apps Audit Log [/]", title_align="left",
                            border_style="cyan", box=box.ROUNDED, padding=(0, 1)))
        return
    tbl = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
    tbl.add_column("Time (UTC)", style="dim", no_wrap=True)
    tbl.add_column("Event", no_wrap=True)
    tbl.add_column("Details", overflow="fold")
    for e in entries:
        ev = str(e.get("event", ""))
        col = "bold red" if "denied" in ev or "fail_closed" in ev else "green" if "authorized" in ev else "yellow"
        details = ", ".join(f"{k}={v}" for k, v in e.items() if k not in ("ts", "event"))
        tbl.add_row(escape(str(e.get("ts", ""))), f"[{col}]{escape(ev)}[/]", escape(details))
    console.print(Panel(Group(head, Text(), tbl),
                        title="[bold cyan] 📜 Authorized Apps Audit Log [/]", title_align="left",
                        border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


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
        lb.add_row(escape(str(row["model"])), f"[{col}]{pct}[/]", f"{row.get('avg_score', row['pass_rate']):.2f}", rt, f"{row['avg_steps']:.1f}",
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
        if r.get("error") and not r["passed"] and r["error"] not in fails:
            fails.insert(0, r["error"])             # all graders can be content with a case that was cut off
        detail = "; ".join(fails) if fails else f"{len(r.get('grader_results') or [])} grader(s) passed"
        ct.add_row(escape(str(r["case_id"])), escape(str(r["category"])), st, str(r["steps"]), escape(_fit(detail, 100)))
    blocks.append(ct)

    for row in report.get("reviewer") or []:
        blocks.append(Text(f"{row['model']}: found {row['found']} of {row['faults']} faults, missed {row['faults'] - row['found']}"
                           f"  ·  found fault with {row['invented']} of {row['right']} right changes" + (f"  ·  {row['not_asked']} without an answer" if row["not_asked"] else ""), style="bold"))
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
        title=f"[bold {'green' if ok_all else 'red'}] 📊 Eval Harness · {escape(str(report['suite']))} ({s['passed']}/{s['total']} passed{missed}) [/]",
        title_align="left", border_style="green" if ok_all else "red", box=box.ROUNDED, padding=(0, 1),
    ))


def show_replay_timeline(info):
    """/replay inspect: post-mortem timeline highlighting failing steps, tool errors & guardrail blocks."""
    st_col = "red" if info.get("failed") else "green"
    header = Text.assemble(
        ("Tape: ", "bold cyan"), (info["tape_id"], "bold white"),
        ("  ·  outcome: ", "dim"), (info["outcome"].replace("_", " "), st_col),
        (f"  ·  swax {info['version']}" if info.get("version") else "", "dim"),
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
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("name", style="bold green", no_wrap=True)
    table.add_column("tags", overflow="fold")
    table.add_column("description", overflow="fold")
    for it in items:
        tags_s = escape(", ".join(str(t) for t in (it.get("tags") or []))) or "[dim]—[/]"
        table.add_row(escape(str(it["name"])), tags_s, escape(str(it.get("description", ""))[:100]))
    tip = Text("Saved under ~/.swax/shared_skills and loaded automatically when matching tags.", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 📚 Shared Swax Network Skills ({len(items)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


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


# ---------------------------------------------------------------- /changes and /gates ---

def show_changes(files):
    """/changes: framed table of the files swax changed, with +added / -removed and the number of hunks."""
    if not files:
        info("No changed files to look at.")
        return
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("file", overflow="fold")
    table.add_column("change", no_wrap=True)
    table.add_column("hunks", justify="right", no_wrap=True)
    for n, f in enumerate(files, 1):
        kind = "[green]new[/]" if f.get("created") else "[red]deleted[/]" if f.get("deleted") else "edited"
        table.add_row(str(n), escape(str(f.get("name"))), f"{kind}  [green]+{int(f.get('added') or 0)}[/] [red]-{int(f.get('removed') or 0)}[/]",
                      str(int(f.get("hunk_count") or 0)))
    tip = Text("Look inside: /changes show <file>  ·  Take back: /changes revert <file> [hunk#]  ·  Accept: /changes keep <file|all>", style="dim")
    console.print(Panel(Group(table, tip), title=f"[bold cyan] 📝 Changed files ({len(files)}) [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_changed_file(entry, *, most=80):
    """/changes show <file>: every hunk of one file, with its number and its line numbers."""
    parts = []
    for hunk in entry.get("hunks") or []:
        head = Text(f"hunk #{hunk['index']}  {hunk['header']}  ", style="bold cyan")
        head.append(f"+{hunk['added']}", style="green")
        head.append(f" -{hunk['removed']}", style="red")
        parts.append(head)
        for n, line in enumerate(hunk.get("lines") or []):
            if n >= most:
                parts.append(Text(f"  … {len(hunk['lines']) - most} more lines of this hunk", style="dim"))
                break
            sign = line["type"]
            style = "green" if sign == "+" else "red" if sign == "-" else "dim"
            ln = line["new_ln"] if line["new_ln"] is not None else line["old_ln"]
            row = Text(f"{ln:>5} {sign} ", style="dim")
            row.append(str(line["text"]).replace("\t", "    "), style=style)
            row.no_wrap = False
            parts.append(row)
        parts.append(Text(""))
    if not parts:
        parts.append(Text("No differences left in this file.", style="dim"))
    tip = Text(f"Take one hunk back: /changes revert {entry.get('name')} <hunk#>  ·  the whole file: /changes revert {entry.get('name')}", style="dim")
    console.print(Panel(Group(*parts, tip), title=f"[bold cyan] 📝 {escape(str(entry.get('name')))} [/]",
                        title_align="left", border_style="cyan", box=box.ROUNDED, padding=(0, 1)))


def show_gates(cfg, results=None):
    """/gates: the verification gates of this project, and the result of the last run."""
    state = "[bold green]on[/]" if cfg.get("enabled") else "[bold yellow]off[/]"
    table = Table(header_style="bold cyan", box=box.SIMPLE_HEAD, expand=True)
    table.add_column("#", justify="right", style="dim", no_wrap=True)
    table.add_column("gate", style="bold", no_wrap=True)
    table.add_column("command", overflow="fold")
    table.add_column("when", overflow="fold")
    table.add_column("", no_wrap=True)
    by_name = {r["name"]: r for r in (results or [])}
    for n, g in enumerate(cfg.get("gates") or [], 1):
        r = by_name.get(g["name"])
        mark = "" if r is None else "[green]✓ passed[/]" if r["ok"] else f"[red]✗ failed ({r['exit_code']})[/]"
        flags = ", ".join(filter(None, [("optional" if not g.get("required", True) else ""), f"{g.get('timeout')}s", ("off" if not g.get("enabled", True) else "")]))
        table.add_row(str(n), escape(g["name"]), escape(g["command"]),
                      escape(", ".join(g.get("globs") or []) or "any edit") + f" [dim]({flags})[/]", mark)
    body = [table] if cfg.get("gates") else [Text("No gates yet. /gates init suggests some for this project.", style="dim")]
    for r in (results or []):
        if not r["ok"] and r.get("output"):
            body.append(Text(f"── {r['name']} ──", style="bold red"))
            body.append(Text(str(r["output"])[-1500:]))
    if cfg.get("note"):
        body.append(Text(str(cfg["note"]), style="yellow"))
    tip = Text("/gates add <name> <command> [--glob *.py] [--timeout N] [--optional] [--global]  ·  /gates run  ·  /gates remove <name>  ·  /gates on|off", style="dim")
    console.print(Panel(Group(*body, tip), title=f"[bold magenta] ✅ Verification gates ({state}[bold magenta]; up to {int(cfg.get('max_retries', 2))} repair rounds) [/]",
                        title_align="left", border_style="magenta", box=box.ROUNDED, padding=(0, 1)))