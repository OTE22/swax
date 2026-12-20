"""swax app: the input loop and all /commands.

Run:  swax [model]        e.g.  swax ultra      (or: uv run main.py [model])
Type /help inside the app for the command list.

The agent runs on a background loop (see runner.py), so the input line stays
open while it works. While it is busy:
  /steer <msg>     change course: tools not yet run are skipped, then the model reads it
  /btw <msg>       add information: nothing is skipped
  /followup <msg>  a new prompt that runs after the final answer
  plain text       refused (stays in the box) with a hint to use one of the above
"""

from __future__ import annotations

import os
import sys

from swarm.cli import gui as ui
from swarm.cli.runner import Runner
from swarm.context import scratch, skills
from swarm.harness import MODELS

IDLE, BUSY, ANY = "idle", "busy", "any"   # when a command may be used
runner: Runner | None = None


def busy() -> bool:
    return runner is not None and runner.busy


def start_task(prompt: str) -> None:
    ui.separator()
    if ui.INTERACTIVE:
        runner.start(prompt)
    else:
        runner.run(prompt)        # piped input: one after another


def _queued(kind: str):
    return [text for k, text in runner.ce.pending() if k == kind]


# ---------------------------------------------------------------- commands ---

def cmd_help(_):
    when_label = {IDLE: "when idle", BUSY: "while the agent works", ANY: ""}
    ui.show_help([(name, text, when_label[when]) for name, (_, text, when) in COMMANDS.items()])


def _need(arg, usage):
    if not arg:
        ui.warn(f"Usage: {usage}")
    return bool(arg)


def cmd_steer(arg):
    if _need(arg, "/steer <message>") and runner.send("steer", arg):
        ui.show_steer_queued(arg)


def cmd_btw(arg):
    if _need(arg, "/btw <message>") and runner.send("btw", arg):
        ui.show_btw_queued(arg)


def cmd_followup(arg):
    if not _need(arg, "/followup <message>"):
        return
    if busy() and runner.send("followup", arg):
        ui.show_followup_queued(arg)
    else:
        start_task(arg)          # nothing running: just run it now


def cmd_pending(_):
    ui.show_pending(_queued("steer"), _queued("btw"), _queued("followup"))


def cmd_stop(_):
    counts = (len(_queued("steer")), len(_queued("btw")), len(_queued("followup")))
    ui.show_stopping(*counts)
    runner.send("stop")         # cancels the run and kills a running shell command


def cmd_model(arg):
    if not arg:
        ui.show_models(MODELS, runner.harness.model_name)
        return
    try:
        ui.ok(f"Model set to {runner.send('model', arg)}")
    except ValueError as exc:
        ui.warn(str(exc))


def cmd_skills(arg):
    if arg.strip():
        ui.show_skill_search(skills.search_skills(arg.strip(), limit=15))
    else:
        cat = skills.catalog()
        ui.show_skills({n: cat.skills[n] for n in cat.project}, total=len(cat.skills))


def cmd_tools(_):
    ui.show_tools(runner.harness.toolbox.describe(), ["search_skills", "read_skill", "write_todos"])


def cmd_usage(_):
    ui.show_usage(runner.totals, len(runner.harness.history))


def cmd_spawn(arg):
    words = arg.split()
    if not words:
        ui.warn("Usage: /spawn <name> [model] [--worktree]")
        return
    worktree = "--worktree" in words
    words = [w for w in words if w != "--worktree"]
    try:
        session = runner.spawn(words[0], words[1] if len(words) > 1 else None, worktree)
    except Exception as exc:
        ui.error(f"Could not start {words[0]}: {exc}")
        return
    ui.ok(f"{session.name} is ready. Give it work with /to {session.name} <task>.")


def cmd_agents(_):
    rows = []
    for s in runner.hub.sessions.values():
        active = s.harness.ce.todos.active_form()
        state = ("working" + (f": {active}" if active else "")) if s.busy else f"idle {s.last_outcome}".strip()
        rows.append({"name": s.name + (" (you talk to it)" if s.name == "main" else ""),
                     "model": s.harness.model_name, "state": state, "root": str(s.workspace.root)})
    ui.show_agents(rows)


TO_KINDS = {"/steer": "steer", "/btw": "btw", "/followup": "followup", "/stop": "stop"}


def cmd_to(arg):
    name, _, text = arg.partition(" ")
    word, _, rest = text.strip().partition(" ")
    kind = TO_KINDS.get(word)
    text = rest.strip() if kind else text.strip()
    kind = kind or "prompt"
    if not name or (not text and kind != "stop"):
        ui.warn("Usage: /to <agent> <task>   or   /to <agent> /steer|/btw|/followup <msg>   or   /to <agent> /stop")
        return
    if name == "main":
        ui.warn("Type to main directly.")
        return
    try:
        result = runner.send_to(name, kind, text)
    except Exception as exc:
        ui.error(str(exc))
        return
    if kind == "prompt":
        def done(f):
            if f.exception():
                ui.error(f"{name}: {f.exception()}")
        result.add_done_callback(done)
    elif kind != "stop" and not result:
        ui.warn(f"{name} is idle, so nothing was queued. Send it a task: /to {name} <task>")


def cmd_close(arg):
    name = arg.strip()
    if not name or name == "main":
        ui.warn("Usage: /close <agent>  (not main)")
        return
    try:
        runner.send_to(name, "close")
    except Exception as exc:
        ui.error(str(exc))


def cmd_todos(_):
    ui.show_todos(runner.ce.todos.to_dicts())


def cmd_verbose(_):
    runner.verbose = not runner.verbose
    ui.info(f"Full tool output: [bold]{'on' if runner.verbose else 'off'}[/]")


def cmd_clear(_):
    runner.send("clear")
    scratch.clear_plan()         # the plan belonged to the conversation; saved outputs stay
    ui.clear_screen()
    show_banner()
    ui.ok("Conversation cleared.")


def cmd_compact(arg):
    focus = arg.strip()
    if busy():
        runner.send("compact", focus)
        ui.show_compact_queued(focus)
        return
    if not runner.harness.history:
        ui.info("Nothing to compact yet.")
        return
    ui.set_status("Compacting…")
    try:
        runner.send("compact", focus, timeout=None)
    except Exception as exc:
        ui.show_model_error(exc)
    finally:
        ui.set_status(None)


def cmd_context(_):
    ce, history = runner.ce, runner.harness.history
    tokens = ce.tokens(history)
    ui.show_context(ce.breakdown(history), ce.budget, ce.trim_at, ce.summarize_at,
                    ce.meter.last_input_tokens, len(history), ce.live_block(ce.usage_line(tokens)))


def cmd_scratch(arg):
    if arg.strip() == "clear-plan":
        ui.ok("plan.md removed") if scratch.clear_plan() else ui.info("There is no plan.md")
        return
    ui.show_scratch(scratch.rel(scratch.session_dir()), scratch.files(), scratch.plan_top())


def cmd_exit(_):
    raise SystemExit


COMMANDS = {
    "/help":     (cmd_help,     "Show this list",                                          ANY),
    "/steer":    (cmd_steer,    "Change course now; skips tools not yet run: /steer <msg>", BUSY),
    "/btw":      (cmd_btw,      "Add info without interrupting: /btw <msg>",               BUSY),
    "/followup": (cmd_followup, "Run after the final answer: /followup <msg>",             ANY),
    "/pending":  (cmd_pending,  "Show queued steer, btw and follow-up messages",           ANY),
    "/stop":     (cmd_stop,     "Stop the running task (or Ctrl+C)",                       BUSY),
    "/model":    (cmd_model,    "List models, or switch: /model ultra",                    ANY),
    "/skills":   (cmd_skills,   "Project skills, or /skills <keywords> to search all",     ANY),
    "/tools":    (cmd_tools,    "Local tools and MCP servers (.agent/mcp.json)",           ANY),
    "/usage":    (cmd_usage,    "Token usage for this session",                            ANY),
    "/compact":  (cmd_compact,  "Shrink the history now: /compact [what to focus on]",     ANY),
    "/context":  (cmd_context,  "What fills the context window, and the live block",      ANY),
    "/spawn":    (cmd_spawn,    "Start a helper agent: /spawn <name> [model] [--worktree]",  ANY),
    "/agents":   (cmd_agents,   "Every agent: model, state, folder",                      ANY),
    "/to":       (cmd_to,       "Talk to a helper: /to <name> <task> (or /steer, /btw ...)", ANY),
    "/close":    (cmd_close,    "End a helper (its worktree stays): /close <name>",       ANY),
    "/todos":    (cmd_todos,    "The agent's todo list: done, in progress, still to do",   ANY),
    "/scratch":  (cmd_scratch,  "Saved outputs and notes in plan.md (/scratch clear-plan)", ANY),
    "/verbose":  (cmd_verbose,  "Toggle full tool output on screen",                       ANY),
    "/clear":    (cmd_clear,    "Forget the conversation and clear the screen",            IDLE),
    "/exit":     (cmd_exit,     "Quit (also /quit, Ctrl+D)",                               IDLE),
}
ALIASES = {"/sessions": "/agents", "/quit": "/exit", "exit": "/exit", "quit": "/exit", "/?": "/help", "/fu": "/followup"}
COMMAND_NAMES = list(COMMANDS) + ["/quit"]


def is_command(line):
    line = line.strip()
    return line.startswith("/") or line.lower() in ALIASES


def handle_command(line):
    word, _, arg = line.strip().partition(" ")
    word = ALIASES.get(word.lower(), word.lower())
    if word not in COMMANDS:
        ui.error(f"Unknown command {word}. Type /help.")
        return
    func, _, when = COMMANDS[word]
    if when == IDLE and busy():
        ui.warn(f"{word} can't be used while the agent works. Use /stop first.")
        return
    if when == BUSY and not busy():
        if word in ("/steer", "/btw"):
            ui.warn("The agent isn't working right now. Just type your message as a normal prompt.")
        else:
            ui.warn(f"{word} only works while the agent is working.")
        return
    func(arg.strip())


# -------------------------------------------------------------------- main ---

def tool_names():
    names = []
    for source in runner.harness.toolbox.describe():
        names += source["tools"] if source["kind"] == "local" else [f"{source['name']}_* (MCP)"]
    return names + ["search_skills", "read_skill", "write_todos"]


def show_banner():
    removed = scratch.cleanup_old_sessions()
    if removed:
        ui.info(f"Removed {removed} old scratch folder(s); keeping the last {scratch.KEEP_SESSIONS}.")
    ui.banner(runner.harness.model_name, os.getcwd(), tool_names(), len(skills.catalog().skills), len(skills.catalog().project))


def pending_counts():
    pending = runner.ce.pending()
    return tuple(sum(1 for k, _ in pending if k == kind) for kind in ("steer", "btw", "followup"))


def main_piped():
    """Input is piped (tests, scripts): run each line to completion."""
    while True:
        try:
            line = input().strip()
        except EOFError:
            break
        if not line:
            continue
        if is_command(line):
            try:
                handle_command(line)
            except SystemExit:
                break
            continue
        start_task(line)


def main_interactive():
    read = ui.make_prompt(COMMAND_NAMES, busy, is_command, pending_counts)
    with ui.output_guard():                  # agent output prints above the input line
        while True:
            try:
                line = read().strip()
            except KeyboardInterrupt:        # Ctrl+C: stop the task, or quit when idle
                if busy():
                    cmd_stop("")
                    continue
                break
            except EOFError:                 # Ctrl+D
                if busy():
                    cmd_stop("")
                    runner.wait(5)
                break
            if not line:
                continue
            if is_command(line):
                try:
                    handle_command(line)
                except SystemExit:
                    break
                continue
            start_task(line)                 # the prompt refuses plain text while busy


def parse_args(argv):
    import argparse
    parser = argparse.ArgumentParser(prog="swax", description="A coding agent in the terminal.")
    parser.add_argument("model", nargs="?", default="super-vl",
                        help="super-vl (default), ultra, openai:<model>, ollama:<model>, compat:<model>, test")
    parser.add_argument("--swarm", action="store_true",
                        help="main becomes a coordinator: it can spawn helper agents and delegate to them")
    parser.add_argument("--headless", action="store_true",
                        help="no screen: JSON commands on stdin, JSON events and replies on stdout")
    parser.add_argument("--root", help="headless: the folder the main session works in (default: here)")
    parser.add_argument("--events", help="headless: only these event kinds, comma separated")
    return parser.parse_args(argv)


def main(argv=None):
    global runner
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.headless:
        from swarm.cli import headless
        events = {k.strip() for k in args.events.split(",") if k.strip()} if args.events else None
        sys.exit(headless.main(args.model, args.root, events, swarm=args.swarm))
    runner = Runner(args.model, swarm=args.swarm)
    try:
        show_banner()
        main_interactive() if ui.INTERACTIVE else main_piped()
    finally:
        if busy():
            runner.send("stop")
            runner.wait(5)
        runner.close()
    ui.info("[magenta]Bye![/]")


if __name__ == "__main__":
    main()
