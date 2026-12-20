"""swax - all user-interface code (terminal UI built with rich + prompt_toolkit).

Nothing in here talks to the model or runs tools; agent.py and main.py call these
functions to show things on screen and to read what the user types.

While the agent works (in a background thread) the input line stays open, and
the current status is shown in a bottom toolbar instead of a spinner.
"""

import json
import re
import shutil
import sys
import time
from collections import deque
from pathlib import Path

from rich import box
from rich.console import Console, Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

APP_NAME = "swax"
PREVIEW_LINES = 12      # tool output lines shown on screen (the model always gets the full output)
HISTORY_FILE = Path(".agent") / "history.txt"
INTERACTIVE = sys.stdin.isatty() and sys.stdout.isatty()

# force_terminal keeps colours when prompt_toolkit's patch_stdout wraps stdout.
console = Console(highlight=False, force_terminal=True if INTERACTIVE else None)


# ------------------------------------------------------------- small bits ---

def short_model(name):
    return name.split("/")[-1]


def info(text):
    console.print(text)


def ok(text):
    console.print(f"[green]{text}[/]")


def warn(text):
    console.print(f"[yellow]{text}[/]")


def error(text):
    console.print(f"[red]{text}[/]")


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


def _toolbar(pending):
    """Bottom area: live tool panel (while a tool runs) + status + queue counts + hints."""
    steers, notes, followups = pending()
    if _status:
        frame = _SPIN[int(time.time() * 10) % len(_SPIN)]
        parts = _live_panel() if _live is not None else []
        parts += [("bold ansimagenta", f" {frame} {_status} "),
                  ("ansigray", f"{time.time() - _status_since:.0f}s ")]
        if steers:
            parts.append(("bold ansiyellow", f" ⇢ {steers} steer queued "))
        if notes:
            parts.append(("bold ansigreen", f" ✚ {notes} note queued "))
        if followups:
            parts.append(("bold ansicyan", f" ↪ {followups} follow-up queued "))
        parts.append(("ansigray", " │ /steer · /btw · /followup <msg> · /stop "))
        return parts
    parts = [("ansigreen", " ● ready ")]
    if followups:  # notes/steers are always empty when idle (they become follow-ups)
        parts.append(("bold ansicyan", f" ↪ {followups} follow-up queued "))
    parts.append(("ansigray", " │ /help for commands · /exit to quit "))
    return parts


# ------------------------------------------------------------------ banner ---

def banner(model, cwd, tools, skills_count, listed=None):
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold cyan", justify="right")
    grid.add_column()
    grid.add_row("model", short_model(model))
    grid.add_row("cwd", cwd)
    grid.add_row("tools", ", ".join(tools))
    grid.add_row("skills", f"{listed} in prompt · {skills_count - listed} by search_skills" if listed is not None and listed < skills_count else f"{skills_count} loaded")
    tip = Text("While the agent works: /steer <msg> changes its course now · /btw <msg> adds "
               "info without interrupting · /followup <msg> runs after the final answer · "
               "/stop or Ctrl+C stops it", style="dim")
    console.print(Panel(Group(grid, Text(), tip),
                        title=f"[bold magenta]{APP_NAME}[/]", title_align="left",
                        border_style="magenta", padding=(1, 2)))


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
    if name == "glob":
        where = _short_path(args.get("path"))
        return args.get("pattern", "") + (f"  in {where}" if where != "." else "")
    if name == "search_skills":
        return f"\"{args.get('query', '')}\""
    return json.dumps(args, ensure_ascii=False)


# Look of each tool: icon and colour (rich names; the live panel turns bright_blue into ansibrightblue).
TOOL_STYLES = {
    "bash":        {"icon": "❯", "colour": "blue"},
    "read_file":   {"icon": "◧", "colour": "cyan"},
    "write_file":  {"icon": "✎", "colour": "magenta"},
    "str_replace": {"icon": "⇄", "colour": "yellow"},
    "read_skill":  {"icon": "✦", "colour": "green"},
    "search_skills": {"icon": "⌕", "colour": "green"},
    "grep":        {"icon": "⌕", "colour": "bright_blue"},
    "glob":        {"icon": "⁂", "colour": "bright_blue"},
    "write_todos": {"icon": "☑", "colour": "yellow"},
    "_":           {"icon": "◆", "colour": "white"},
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

    if name == "bash":
        code_match = _EXIT_RE.search(result)
        output = _EXIT_RE.sub("", result)
        if code_match:
            failed, badge = True, _badge(f"exit {code_match.group(1)}", "red")
        elif output.endswith("[stopped by the user]"):
            badge = _badge("stopped", "yellow")
        elif re.search(r"(^|\n)Command timed out after \d+s: [^\n]*$", output):
            failed, badge = True, _badge("timeout", "red")
        else:
            badge = _badge("exit 0", "green")
        body.append(Syntax(f"$ {args.get('command', '')}", "bash", theme="monokai",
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
    console.print(Panel(Markdown(content), title="[bold green]Agent[/]", title_align="left",
                        border_style="green", padding=(1, 2)))


_AGENT_COLOURS = ["cyan", "green", "magenta", "yellow", "bright_blue", "bright_red"]


def _agent_colour(name):
    return _AGENT_COLOURS[sum(map(ord, name)) % len(_AGENT_COLOURS)]


def tool_summary(name, args):
    style = TOOL_STYLES.get(name, TOOL_STYLES["_"])
    return f"{style['icon']} {name}  {_fit(_tool_label(name, args), 70)}"


def show_agent_line(name, icon, text, dim=False):
    """One line of a helper agent's activity, under the main agent's panels."""
    text = " ".join(str(text).split())
    console.print(Text.assemble((f"  ⟫ {name} ", f"bold {_agent_colour(name)}"), (f"{icon} ", _agent_colour(name)),
                                (_fit(text, 150), "dim" if dim else "")))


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


def show_step_limit(max_steps):
    console.print(f"[yellow]Stopped after {max_steps} steps (safety limit).[/]")


def show_model_error(exc):
    console.print(Panel(f"{type(exc).__name__}: {exc}", title="[bold red]Model error[/]",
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
    for name, tokens in parts.items():
        if tokens:
            table.add_row(Text.assemble(("■ ", colours[name]), name), f"{tokens:,}")
    console.print(table)
    note = f"  {messages} messages in history · estimate calibrated on the last call"
    if measured:
        note += f" (it measured {measured:,} tokens)"
    console.print(Text(note, style="dim"))
    console.print(Panel(Text(live, style="dim"), title=" live block · added to every request, not saved ",
                        title_align="left", border_style="dim", box=box.ROUNDED))


# ----------------------------------------------------------- command output ---

def show_help(commands):
    """commands: list of (name, description, when) tuples."""
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column(style="bold cyan")
    table.add_column()
    table.add_column(style="dim")
    for name, text, when in commands:
        table.add_row(name, text, when)
    console.print(Panel(table, title="[bold]Commands[/]", title_align="left", border_style="cyan"))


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
    console.print(Panel(table, title="[bold]Session usage[/]", title_align="left", border_style="cyan"))


def show_skills(skills, total=None):
    table = Table(header_style="bold cyan", title="Project skills (always in the prompt)",
                  title_justify="left", title_style="bold")
    table.add_column("skill", style="bold")
    table.add_column("description")
    for name, data in skills.items():
        table.add_row(name, str(data.get("description", ""))[:120])
    console.print(table)
    others = (total or len(skills)) - len(skills)
    if others:
        info(f"+ {others} more skills found by search. Try /skills <keywords>, e.g. /skills pdf tables")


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
    out = Text()
    for i, (skill, src, desc) in enumerate(hits):
        mark = "★ " if src == "project" else "  "
        out.append(mark, style="yellow")
        out.append(skill.ljust(name_w), style="bold green")
        out.append(desc if wrap else _fit(desc, max(10, width - name_w - 2)), style="dim")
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
    info("★ = project skill · load one by asking the agent, it calls read_skill")


# ------------------------------------------------------------------- input ---

def show_tools(sources, skill_tools):
    """/tools: every tool source. MCP servers list their tools when the agent connects."""
    table = Table(header_style="bold cyan", title="Tools", title_justify="left", title_style="bold")
    table.add_column("source", style="bold")
    table.add_column("kind")
    table.add_column("tools / target")
    kinds = {"local": "[green]local[/]", "stdio": "[yellow]MCP stdio[/]", "http": "[magenta]MCP http[/]"}
    for s in sources:
        detail = ", ".join(s["tools"]) if s["tools"] else f"[dim]{s['target']}[/]  (tools named {s['name']}_…)"
        table.add_row(s["name"], kinds.get(s["kind"], s["kind"]), detail)
    table.add_row("skills", "[green]context[/]", ", ".join(skill_tools))
    console.print(table)
    if not any(s["kind"] != "local" for s in sources):
        console.print("[dim]No MCP servers yet. Add them to .agent/mcp.json "
                      '({"mcpServers": {"name": {"command": ..., "args": [...]}} or {"url": ...}}) and restart.[/]')


BUSY_HINT = ("Agent is busy: /steer <msg> to change course now · /btw <msg> to add info "
             "without interrupting · /followup <msg> to send after the final answer")


def make_prompt(command_names, is_busy, is_command, pending_counts):
    """Build the input line.

    is_busy():        True while the agent works
    is_command(text): True when the text is a /command
    pending_counts(): (queued steers, queued btw notes, queued follow-ups) for the toolbar

    While the agent is busy, Enter on plain text is refused (the text stays in
    the box) and BUSY_HINT is shown, so nothing reaches the model by accident.
    Returns a function that reads one line.
    """
    if not INTERACTIVE:
        return lambda: input()

    from prompt_toolkit import PromptSession
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import WordCompleter
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.styles import Style
    from prompt_toolkit.validation import Validator

    def allowed(text):
        text = text.strip()
        return not (is_busy() and text and not is_command(text))

    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    session = PromptSession(
        history=FileHistory(str(HISTORY_FILE)),
        auto_suggest=AutoSuggestFromHistory(),
        completer=WordCompleter(list(command_names), sentence=True),
        complete_while_typing=True,
        validator=Validator.from_callable(allowed, error_message=BUSY_HINT, move_cursor_to_end=True),
        validate_while_typing=False,
        bottom_toolbar=lambda: _toolbar(pending_counts),
        refresh_interval=0.2,       # keeps the spinner, timer and live tool output moving
        # The default toolbar is reverse-video; plain looks better for the live tool box.
        style=Style.from_dict({"bottom-toolbar": "noreverse", "bottom-toolbar.text": "noreverse"}),
    )

    def mark():  # re-evaluated on every redraw, so it changes as soon as the agent starts/ends
        return [("bold ansiyellow", "⋯ ")] if is_busy() else [("bold ansicyan", "❯ ")]

    def read():
        return session.prompt(mark)

    return read


def output_guard():
    """Context manager that keeps agent output printing above the input line."""
    if not INTERACTIVE:
        from contextlib import nullcontext
        return nullcontext()
    from prompt_toolkit.patch_stdout import patch_stdout
    return patch_stdout(raw=True)
