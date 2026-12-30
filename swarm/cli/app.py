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

import contextvars
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from swarm.cli import gui as ui
from swarm.context import scratch, skills

if TYPE_CHECKING:
    from swarm.cli.runner import Runner         # loads Pydantic AI (seconds): main() imports it when it is needed

IDLE, BUSY, ANY = "idle", "busy", "any"   # when a command may be used
runner: Runner | None = None


def busy() -> bool:
    return runner is not None and runner.busy


def start_task(prompt: str) -> None:
    if getattr(runner, "screen", True):
        ui.separator()
    if ui.INTERACTIVE:
        runner.start(prompt)
    else:
        runner.run(prompt)        # piped input: one after another


def _queued(kind: str):
    return [text for k, text in runner.ce.pending() if k == kind] + list(runner.waiting if kind == "followup" else ())


_COUNCIL = {"VERIFIED": "Checked and approved", "CORRECTED": "Checked and corrected", "DISPUTED": "Others disagree",
            "PARTIAL": "Not checked by enough people"}


def _when_done(future, then) -> None:
    """Call `then(future)` when it is done. What it prints goes where this command's output goes."""
    here = contextvars.copy_context()
    future.add_done_callback(lambda f: here.run(then, f))


def _split(arg: str) -> list[str]:
    """Split command arguments like a shell: "quoted words" stay together; backslashes are kept
    (Windows paths). Unbalanced quotes fall back to plain whitespace splitting."""
    import shlex
    lex = shlex.shlex(arg, posix=True)
    lex.whitespace_split = True
    lex.escape = ""
    lex.commenters = ""         # a # is just a character here
    try:
        return list(lex)
    except ValueError:
        return arg.split()


def _exc_text(exc: BaseException) -> str:
    """An exception as a sentence: KeyError('x') prints as x, not 'x' in quotes."""
    if isinstance(exc, KeyError) and exc.args:
        return str(exc.args[0])
    return str(exc)


def _check_model_spec(spec: str) -> str | None:
    """A friendly problem description for a model that cannot work, else None."""
    try:
        _parse_choice(spec)
    except ValueError as exc:
        return str(exc)
    return None


def _parse_choice(text: str) -> str:
    from swarm import catalog
    return catalog.parse_choice(text)


# ---------------------------------------------------------------- commands ---

def cmd_help(arg):
    if word := (arg.split() or [""])[0].lower():               # /help /diff, /help diff: about this one
        word = "/" + word.lstrip("/")
        word = ALIASES.get(word, ARG_ALIASES.get(word, (word,))[0])
        if word in COMMANDS:
            handle_command(f"{word} --describe")
        elif word in IN_THE_EDITOR:
            handle_command(word)
        elif own := _own_command(word[1:]):
            ui.info(ui.escape(f"{word}: {own}"))
        else:
            ui.warn(f"There is no command {ui.escape(word[:80])}.{_near(word)} /help lists them all.")
        return
    when_label = {IDLE: "when idle", BUSY: "while the agent works", ANY: ""}
    ui.show_help([(name, text, when_label[when]) for name, (_, text, when) in COMMANDS.items()])


def _own_command(name: str) -> str:
    """What a skill or a command of this person or project does."""
    root = runner.harness.workspace.root
    if skill := skills.meta(name, root):
        return skill.description
    from swarm import workflows
    own = workflows.discover_custom_commands(root).get(name)
    return own.description if own else ""


def _near(word: str) -> str:
    from difflib import get_close_matches
    near = get_close_matches(word[:80], COMMAND_NAMES, 2, 0.6)
    return f" Did you mean {' or '.join(near)}?" if near else ""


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


def _switch_model(spec):
    """Switch the main session to `spec`, remember it as the default and as a recent model."""
    from swarm import auth as _auth, catalog as _catalog
    try:
        runner.send("model", spec)
    except ValueError as exc:
        ui.warn(_exc_text(exc))
        return False
    _auth.save_default_model(spec)
    _catalog.add_recent(spec)
    name, provider = _catalog.full_name(spec, fetch=True)
    ui.ok(f"Model changed to {name} ({provider}).")
    return True


def cmd_model(arg):
    """/model says which model is used, /model <provider/id> changes it. The list is /list."""
    from swarm import catalog
    from swarm.cli import models_ui

    raw = arg.strip()
    if raw.lower() == "list" or raw.lower() in models_ui.TAB_INDEX:         # how it was before /list
        cmd_list("" if raw.lower() == "list" else raw)
        return
    if not raw:
        used = runner.harness.model_name
        if not used:
            ui.info("No model selected")
            return
        name, provider = catalog.describe(used)
        ui.info(f"Current Model: {name}")
        ui.info(f"Provider: {provider}")
        return
    try:
        spec = catalog.parse_choice(raw)
    except catalog.Unknown as exc:
        ui.warn(_exc_text(exc))
        return
    gone, why = catalog.not_listed(spec)
    if why:
        ui.warn(why + ("" if gone else " Trying it anyway."))
        if gone:
            return
    if ui.INTERACTIVE and not models_ui.ensure_key(spec, console=ui.console):
        ui.warn("The provider is not connected, so the model was not changed.")
        return
    _switch_model(spec)


def cmd_effort(arg):
    """/effort shows how hard the model thinks and lets the user choose; /effort high sets it."""
    from swarm import catalog, effort
    from swarm.cli.picker import Choice, pick

    h = runner.harness
    if not h.model_name:
        ui.info("No model selected")
        return
    try:
        can = effort.choices(h.model, h.model_name)
    except (ValueError, ImportError) as exc:
        ui.warn(_exc_text(exc))
        return
    name = catalog.describe(h.model_name)[0]
    if not can.levels:
        ui.info(f"{name} has no effort to choose. /list shows other models.")
        return
    now, own = effort.chosen(h.model_name), "The model's own choice" + (f" ({effort.LABELS[can.default]})" if can.default else "")
    now = now if now in can.levels else ""
    level = arg.strip()
    if not level:
        ui.info(f"Effort of {name}: {effort.LABELS.get(now, own)}")
        if not ui.INTERACTIVE:
            ui.info(f"Choose with /effort <{' | '.join(can.levels)} | default>")
            return
        used = lambda x: "✓ in use" if x == now else ""
        level = pick("How hard should the model think?", [Choice("default", own, status=used("")),
                                                          *(Choice(x, effort.LABELS[x], effort.NOTES[x], status=used(x)) for x in can.levels)])
        if level is None:
            return
    try:
        level = effort.understood(level, can)
    except ValueError as exc:
        ui.warn(_exc_text(exc))
        return
    effort.choose(h.model_name, level)
    ui.ok(f"Effort of {name}: {effort.LABELS.get(level, own)}, from the next message on.")


def _provider_id(word: str) -> str | None:
    """The provider someone means: its id or name, in any case."""
    from swarm import auth as _auth
    w = word.strip().lower()
    hits = [p.id for p in _auth.PROVIDERS if w and w in (p.id, p.name.lower())] or \
           [p.id for p in _auth.PROVIDERS if w and p.name.lower().startswith(w)]
    return hits[0] if len(hits) == 1 else None


def cmd_list(arg):
    """/list opens the searchable list of models; choosing one switches to it."""
    from swarm import adapters
    from swarm.cli import models_ui

    raw = arg.strip().lower()
    tab = raw if raw in models_ui.TAB_INDEX else "all"
    provider = None if raw in models_ui.TAB_INDEX or not raw else _provider_id(raw)
    if raw and raw not in models_ui.TAB_INDEX and provider is None:
        ui.warn(f"/list {raw}: use {', '.join(models_ui.TAB_INDEX)} or a provider ({', '.join(adapters.ADAPTERS)}).")
        return
    if not ui.INTERACTIVE:
        _print_models(tab, provider)
        return
    spec = models_ui.choose_model(active=runner.harness.model_name, tab=tab, provider=provider, console=ui.console)
    if spec:
        _switch_model(spec)


def _print_models(tab, provider):
    from rich.table import Table
    from swarm import auth as _auth, catalog
    from swarm.cli import models_ui

    entries, status = catalog.all_models()
    choices = models_ui.model_choices([e for e in entries if provider in (None, e.provider)], [], runner.harness.model_name)
    keep = models_ui.TABS[models_ui.TAB_INDEX[tab]][1]
    shown = {c.value for c in choices if keep is None or keep(c)}
    if not shown:
        ui.info("No model to show here. /provider list shows which providers are connected.")
        return
    tbl = Table(show_header=True, header_style="bold cyan", box=None, pad_edge=False)
    for col in ("Model", "Provider", "Class", "Price", "Context", "Can", "Write"):
        tbl.add_column(col, overflow="fold")
    for e in entries:
        if e.spec in shown:
            m = e.info
            price = models_ui.price(m) or ("free" if e.tier == "free" else "unknown" if e.tier != "local" else "")
            tbl.add_row(e.label, _auth.PROVIDER_BY_ID[e.provider].name, e.tier, price,
                        catalog.size(m.context if m else None), models_ui.abilities(m), e.spec)
    ui.console.print(tbl)
    if status:
        ui.info(status)


def _print_providers():
    from rich.table import Table
    from swarm import adapters

    tbl = Table(show_header=True, header_style="bold cyan", box=None, pad_edge=False)
    for col in ("Provider", "Id", "Status", "Last tested"):
        tbl.add_column(col)
    colour = {adapters.CONNECTED: "green", adapters.REFUSED: "red", adapters.FAILED: "red", adapters.EXHAUSTED: "yellow", adapters.LIMITED: "yellow"}
    for pid, a in adapters.ADAPTERS.items():
        st = adapters.status(pid)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.at)) if st.at else ""
        style = colour.get(st.state, "dim" if st.state == adapters.MISSING else "")
        text = st.state.capitalize() + (f" ({st.detail})" if st.detail else "")
        tbl.add_row(a.entry.name, pid, f"[{style}]{text}[/]" if style else text, when)
    ui.console.print(tbl)
    ui.info("/provider connect <id> adds one · /provider test <id> checks it")


PROVIDER_WORDS = ("connect", "list", "status", "test", "refresh", "disconnect", "usage", "enable", "disable")


def cmd_provider(arg):
    """Everything about the services that run the models. Keys are asked for, never typed after the command."""
    from swarm import adapters, catalog, vault
    from swarm.cli import models_ui
    from swarm.cli.picker import ask_text

    words = _split(arg)
    what, rest = (words[0].lower(), words[1:]) if words else ("list", [])
    if what not in PROVIDER_WORDS:
        ui.warn(f"/provider {what}: use {', '.join(PROVIDER_WORDS)}.")
        return
    pid = _provider_id(rest[0]) if rest else None
    if rest and pid is None:
        ui.warn(f"There is no provider {rest[0]!r}. Use one of: {', '.join(adapters.ADAPTERS)}.")
        return
    if what == "connect" and len(rest) > 1:
        ui.warn("Don't type a key after the command: it would stay in the history. /provider connect asks for it.")
        return
    if what == "list" or what == "status" and pid is None:
        _print_providers()
        return
    if what == "connect":
        if busy():
            ui.warn("/provider connect can't be used while the agent works. Use /stop first.")
        elif not ui.INTERACTIVE:
            ui.warn("/provider connect needs an interactive terminal. Run `swax --setup` in one, or set the key in .env.")
        elif spec := models_ui.connect(provider=pid, active=runner.harness.model_name, console=ui.console):
            _switch_model(spec)
        return
    if pid is None and what in ("test", "refresh", "usage"):
        chosen = [p for p in adapters.ADAPTERS if adapters.ready(p)]
        if what == "test":                                      # only those that cost nothing to test
            chosen = [p for p in chosen if not models_ui.needs_an_answer(p)]
    elif pid is None:
        ui.warn(f"Which one? /provider {what} <provider>. /provider list shows them.")
        return
    else:
        chosen = [pid]
    told = False
    for p in chosen:
        name = adapters.ADAPTERS[p].entry.name
        if what == "status":
            ui.info(models_ui.status_line(p, adapters.status(p)))
        elif what == "test":
            agreed = "--yes" in rest
            model = next((w for w in rest[1:] if w != "--yes"), "").removeprefix(f"{p}/").removeprefix(f"{p}:")
            if models_ui.needs_an_answer(p) and not ui.INTERACTIVE and not agreed:
                ui.warn(f"Testing {name} sends one word to a model, which can cost a very small amount. Add --yes to do it.")
            else:
                models_ui.test_provider(p, model, active=runner.harness.model_name, agreed=agreed, say=ui.console.print)
        elif what == "refresh":
            models, problem = catalog.provider_models(p, refresh=True) if adapters.ready(p) else ([], f"{name}: {adapters.status(p).state}")
            (ui.warn if problem else ui.ok)(problem or f"{name}: {len(models)} models")
        elif what == "usage":
            try:
                lines = adapters.ADAPTERS[p].usage() if adapters.ready(p) else None
            except adapters.Refusal as exc:
                ui.warn(f"{name}: {_exc_text(exc)}")
                continue
            if lines:
                told = True
                ui.info(f"{name}: " + " · ".join(f"{k} {v}" for k, v in lines))
            elif pid:
                ui.info(f"{name} does not tell its usage to programs. /cost shows what this chat used." if adapters.ready(p)
                        else f"{name}: {adapters.status(p).state}")
        elif what in ("enable", "disable"):
            adapters.set_enabled(p, what == "enable")
            ui.ok(f"{name} is {'on' if what == 'enable' else 'off. Its key is kept'}.")
        elif what == "disconnect":
            if not ui.INTERACTIVE and "--yes" not in rest:
                ui.warn(f"This deletes the saved key of {name}. Add --yes to do it.")
                return
            if "--yes" not in rest and (ask_text(f"Delete the saved key and address of {name}? [y/N]") or "").strip().lower() not in ("y", "yes"):
                ui.info("Nothing was changed.")
                return
            try:
                gone = adapters.disconnect(p)
            except vault.VaultError as exc:
                ui.warn(f"{_exc_text(exc)} The key was not removed.")
                return
            catalog.forget_list(p)
            still = adapters.ADAPTERS[p].entry.env_var and adapters.ADAPTERS[p].key()
            ui.ok((f"{name}: the saved settings are deleted." if gone else f"{name}: nothing was saved.")
                  + (" A key from the environment or .env still applies." if still else ""))
    if pid is None and (what == "test" and not chosen or what == "usage" and not told):
        ui.info("No provider is connected" + (" that tells its usage" if what == "usage" else " yet") + ". /provider connect adds one.")


def _parse_new_skill(tokens: list[tuple[str, bool]]) -> tuple[str, str, dict]:
    """`/skills new`: the name, the description, and the options of `skills.create_skill_file`."""
    how: dict = {}
    rest: list[tuple[str, bool]] = []
    switches, values = ("--project", "--fork", "--manual"), {"--agent": "agent", "--model": "model", "--tools": "allowed_tools", "--paths": "paths"}
    i = 0
    while i < len(tokens):
        word, quoted = tokens[i]
        flag, given, value = word.partition("=")
        flag = "" if quoted else flag.lower()
        if flag in switches and not given:
            how[flag[2:]] = True
        elif flag in values:
            if not given:
                i += 1
                value = "" if i >= len(tokens) or tokens[i][0].startswith("--") and not tokens[i][1] else tokens[i][0]
            if not value.strip():
                raise ValueError(f"{flag} needs a value.")
            if flag in ("--tools", "--paths"):
                how.setdefault(values[flag], []).extend(v.strip() for v in value.split(",") if v.strip())
            else:
                how[values[flag]] = value
        elif re.match(r"--\w", flag):
            raise ValueError(f"{word} is not an option here. In the description, put it in quotes.")
        else:
            rest.append(tokens[i])
        i += 1
    if not rest:
        raise ValueError("The skill needs a name.")
    return rest[0][0], _title(rest[1:]) if len(rest) > 1 else "", how


def cmd_skills(arg):
    words = arg.split()
    if not words:
        ui.show_skills(skills.catalog())
    elif words[0].lower() == "audit":
        rep = skills.audit_skills(runner.harness.workspace.root, budget=runner.harness.ce.budget)
        bs = rep["by_source"]
        lines = [
            f"Skills total: {rep['total']}  (mine={bs.get('mine', 0)}, project={bs.get('project', 0)}, "
            f"home/cold={bs.get('home', 0)}, swax={bs.get('swax', 0)})",
            f"Upfront prompt cost: ~{rep['prompt_tokens']:,} tokens/call ({rep['prompt_chars']:,} chars across {rep['listed_count']} listed skill(s))",
            f"Gated skills: paths={rep['path_scoped']} · manual-only={rep['manual_only']} · forked-listed={rep['forked_listed']}",
        ]
        if rep["oversized"]:
            lines.append("Largest always-listed SKILL.md files (>8 KB):")
            for item in rep["oversized"][:8]:
                lines.append(f"  • {item['name']} ({item['source']}): {item['bytes'] // 1024} KB (~{item['est_tokens']:,} tokens)")
        lines.append("Recommendations:")
        for rec in rep["recommendations"]:
            lines.append(f"  - {rec}")
        ui.info("\n".join(lines))
    elif words[0].lower() == "new":
        try:
            name, desc, how = _parse_new_skill(_tokens(arg)[1:])
        except ValueError as exc:
            ui.warn(f"{exc} Usage: /skills new <name> [--project] [--fork] [--manual] [--agent <a>] [--model <m>] [--tools t1,t2] [--paths globs] <desc>")
            return
        try:
            created = skills.create_skill_file(
                name, desc or f"Custom skill {name}.", root=runner.harness.workspace.root, **how)
            ui.ok(f"Created skill `{created.parent.name}` at {created}")
            typed = f"/{created.parent.name}"
            if typed in COMMANDS or typed in ALIASES or typed in ARG_ALIASES:
                ui.warn(f"{typed} is a command of swax, so typing it does not start this skill. Give its folder another name.")
        except FileExistsError as exc:
            ui.error(f"There is already a skill `{name}`: {_exc_text(exc)}")
        except Exception as exc:
            ui.error(f"Could not create skill: {_exc_text(exc)}")
    elif words[0].lower() in ("add", "on", "off") and len(words) > 1:
        _change_skill(words[0].lower(), [w for w in words[1:] if not w.startswith("--")], "--project" in words)
    elif words[0].lower() in ("add", "on", "off"):
        ui.warn(f"Which skill? Usage: /skills {words[0].lower()} <name>. /skills shows them.")
    else:
        ui.show_skill_search(skills.search_skills(arg.strip(), limit=15))


def cmd_lsp(arg):
    """/lsp: what lays out and checks the files swax writes. /lsp install <name> puts a server into ~/.swax/servers."""
    from swarm.tools import lsp
    words = arg.split()
    if words[:1] == ["install"]:
        for name in words[1:]:
            try:
                ui.info(f"Downloading {name} into {lsp.own_folder()} ...")
                ui.ok(f"{lsp.install(name)} is ready. All your projects use it.")
            except (ValueError, OSError) as exc:
                ui.error(_exc_text(exc))
        if not words[1:]:
            ui.warn("Which one? /lsp all shows them. Example: /lsp install typescript")
        return
    here = lsp.suffixes_in(runner.harness.workspace.root)
    rows = [s for s in lsp.state() if words[:1] == ["all"] or s.server or here & set(s.suffixes)]
    ui.show_lsp(rows, here, lsp.on(), runner.harness.ce.edits is not None and runner.harness.ce.edits.editor is not None)


def _change_skill(what, names, project):
    for name in names:
        try:
            if what == "add":
                target = skills.add(name, project=project)
                ui.ok(f"{name} is now in {target}. " + ("Everyone who gets this project has it." if project else "All your projects use it."))
                if skills.catalog().paths.get(name) != target / "SKILL.md":
                    ui.info(f"Your own {name} in {skills.catalog().paths[name].parent} still comes first." if name in skills.catalog().paths
                            else f"{name} is turned off. /skills on {name} turns it on.")
            else:
                skills.turn(name, what == "on")
                ui.ok(("All skills that come with swax are" if name == skills.SHIPPED else f"{name} is") + f" {what}, in all projects.")
        except KeyError:
            ui.error(f"There is no skill {name[:80]}. /skills <words> searches them.")
        except FileExistsError as exc:
            ui.warn(f"{name} is already in {_exc_text(exc)}. Nothing was changed.")
        except OSError as exc:
            ui.error(f"{name}: {_exc_text(exc)}")


def cmd_tools(_):
    from swarm.meaning import client as _meaning
    from swarm.tools import computer as _computer

    rows = runner.harness.toolbox.describe()
    for row in rows:                                       # there, but the model does not see them while they are off
        if row["name"] == "computer" and not _computer.on():
            row["tools"] = ["off · /computer turns it on"]
        elif _meaning.TOOL in row["tools"] and not _meaning.on():
            row["tools"] = [f"{t} (off · /find turns it on)" if t == _meaning.TOOL else t for t in row["tools"]]
    ui.show_tools(rows, ["search_skills", "read_skill", "write_todos"])


def cmd_spawn(arg):
    words = _split(arg)
    if not words:
        ui.warn("Usage: /spawn <name> [model] [--worktree]")
        return
    worktree = "--worktree" in words
    words = [w for w in words if w != "--worktree"]
    if not words:
        ui.warn("Usage: /spawn <name> [model] [--worktree]")
        return
    if len(words) > 2:
        ui.warn(f"Too many words: {' '.join(words[2:])!r}. Usage: /spawn <name> [model] [--worktree]")
        return
    if len(words[0]) > 60:
        ui.warn("This name is too long: 60 characters at most. Usage: /spawn <name> [model] [--worktree]")
        return
    if len(words) > 1 and (problem := _check_model_spec(words[1])):
        ui.warn(problem)
        return
    if len(words) > 1:
        words[1] = _parse_choice(words[1])
    try:
        session = runner.spawn(words[0], words[1] if len(words) > 1 else None, worktree)
    except Exception as exc:
        ui.error(f"Could not start {words[0]}: {_exc_text(exc)}")
        return
    ui.ok(f"{session.name} is ready. Give it work with /to {session.name} <task>.")


def cmd_agents(arg):
    """Live agent node map (`/agents`), or manage custom subagent definitions (`list`, `show`, `new`)."""
    raw = (arg or "").strip()
    if raw:
        from swarm.context import agents_def as _agents_def
        from swarm.security import trust as _trust

        words = raw.split()
        sub = words[0].lower()
        root = runner.harness.workspace.root
        if sub == "view":
            cmd_view("")
            return
        if sub == "list":
            found = _agents_def.discover_agents(root)
            lines = []
            for name in sorted(found):
                a = found[name]
                meta = [a.source]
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
                lines.append(f"• [bold]{a.name}[/] [dim]({', '.join(meta)})[/] — {desc}")
            if not _trust.trusted(root):
                from swarm import paths as _paths
                untrusted = [p.stem for d in _paths.project_agent_dirs(root) if d.is_dir()
                             for p in sorted(d.glob("*.md")) if p.is_file()]
                if untrusted:
                    lines.append(f"\n[yellow]Skipped untrusted project agent(s): {', '.join(untrusted)} (restart with --trust to load).[/]")
            ui.info("\n".join(lines) if lines else "No agents found.")
            return
        if sub == "show" and len(words) >= 2:
            target = words[1]
            a = _agents_def.get_agent(target, root)
            if a is None and target in runner.hub.sessions:
                ui.info(f"`{target}` is a running agent, not a saved profile. `/bg peek {target}` shows what it does, "
                        "`/view` shows all that run. `/agents list` shows the saved profiles.")
                return
            if a is None:
                ui.warn(f"Unknown agent {target!r}. Use `/agents list` to see available agents.")
                return
            details = [
                f"[bold]{a.name}[/] [dim]({a.source}{f' · {a.path}' if a.path else ''})[/]",
                f"Description: {a.description}",
                f"Model: {a.model or 'inherit'}  ·  Effort: {a.effort or 'default'}  ·  Max turns: {a.max_turns or 12}",
                f"Tools: {', '.join(a.tools) if a.tools else 'all (minus disallowed)'}",
            ]
            if a.disallowed_tools:
                details.append(f"Disallowed tools: {', '.join(a.disallowed_tools)}")
            if a.permission_mode:
                details.append(f"Permission mode: {a.permission_mode} (monotonic — can only restrict)")
            if a.isolation:
                details.append(f"Isolation: {a.isolation}")
            if a.skills:
                details.append(f"Preloaded skills: {', '.join(a.skills)}")
            if a.memory:
                details.append(f"Persistent memory: {a.memory}")
            if a.omit_memory or a.omit_git:
                details.append(f"Light startup: omit_memory={a.omit_memory}, omit_git={a.omit_git}")
            if a.prompt:
                details.append(f"\nPrompt:\n{a.prompt[:1200]}")
            ui.info("\n".join(details))
            return
        if sub == "new" and len(words) >= 2:
            name = words[1]
            rest = words[2:]
            scope = "user"
            desc_words: list[str] = []
            for w in rest:
                if w == "--project":
                    scope = "project"
                elif w == "--user":
                    scope = "user"
                else:
                    desc_words.append(w)
            desc = " ".join(desc_words).strip() or f"Specialized {name} subagent."
            try:
                created = _agents_def.create_agent_file(name, desc, project=(scope == "project"), root=root)
                ui.ok(f"Created agent `{created.stem}` at {created}")
            except Exception as exc:
                ui.error(f"Could not create agent: {_exc_text(exc)}")
            return
        ui.warn("Usage: /agents [view | list | show <name> | new <name> [--project] <description>]")
        return

    local_sessions = []
    for s in runner.team():
        if s.sandboxed:
            continue
        active = s.harness.ce.todos.active_form()
        state = ("working: " + active) if (s.busy and active) else ("working" if s.busy else f"idle ({s.last_outcome or 'ready'})")
        local_sessions.append({
            "name": "main" if s.name == runner.name else s.name,
            "model": s.harness.model_name,
            "busy": s.busy,
            "state": state,
            "root": str(s.workspace.root),
            "coordinator": "agents" in s.harness.toolbox.sources,
            "worktree": ".agent" in s.workspace.root.parts and "worktrees" in s.workspace.root.parts,
        })
    from swarm.net.iroh_line import relay_name
    net_info, peers = None, []
    node = runner.network
    if node is not None and node.connected:
        net_info = {"connected": True, "address": node.identity.address, "role": node.role,
                    "status": node.status, "relay": relay_name(node.relay_url), "tags": node.tags}
        try:
            peers = runner.net_peers()
        except Exception:
            peers = []
    ui.show_nodes(local_sessions, net_info=net_info, peers=peers)


def _dispatch_bg_in_hub(task: str, *, worktree: bool | str = "auto", agent: str = "", model: str | None = None) -> str:
    """Spawn a background helper in the active Hub (auto-isolated in a git worktree) and dispatch `task`."""
    import uuid as _uuid
    from swarm import bg_agents

    root = runner.harness.workspace.root
    use_wt = bg_agents.is_git_repo(root) if worktree == "auto" else bool(worktree)
    name = f"bg-{_uuid.uuid4().hex[:5]}"
    sess = runner.spawn(name, model, use_wt, agent=agent)
    runner.send_to(sess.name, "prompt", task)
    where = f"worktree branch swax/{sess.name}" if use_wt else str(sess.workspace.root)
    return f"Started background agent `{sess.name}` ({where}) -> {task[:70]}"


def cmd_view(_):
    """Open the interactive Agent View dashboard (Needs Input · Working · Completed)."""
    from swarm.cli import agent_view

    if not ui.INTERACTIVE:
        items = agent_view.collect_items(runner)
        agent_view.render_snapshot(items, console=ui.console)
        return
    result = agent_view.open_agent_view(runner, dispatch_cb=lambda t: _dispatch_bg_in_hub(t))
    if result and result.get("action") == "attach":
        it = result["item"]
        body = "\n".join(it.peek_lines) if it.peek_lines else "(no output yet)"
        ui.info(f"[bold cyan]Attached view: {it.id}[/] ({it.status_label})\n{body}")
        if it.source == "hub" and not it.is_main:
            ui.info(f"[dim]Send follow-ups with `/to {it.id} <msg>` or merge worktree with `/merge {it.id}`.[/]")


def _strange(words, *known, usage):
    """Says so when a word looks like an option and is none. Else it would become a part of the task, and a model would start on it."""
    odd = next((w for w in words if w.startswith("--") and w not in known), None)
    if odd:
        ui.warn(f"There is no option {odd[:40]}. Usage: {usage}")
    return odd is not None


def _options(words):
    """The options in front of a task. What comes later belongs to the task: "add an option --json to app.py"."""
    return words[:next((n for n, w in enumerate(words) if not w.startswith("--")), len(words))]


def cmd_bg(arg):
    """Dispatch a background agent (`/bg <task>`) or open Agent View (`/bg`)."""
    from swarm import bg_agents
    from swarm.cli import agent_view

    raw = (arg or "").strip()
    if not raw:
        cmd_view("")
        return
    words = raw.split()
    sub = words[0].lower()
    if sub == "list":
        agent_view.render_snapshot(agent_view.collect_items(runner), console=ui.console)
        return
    if sub == "prune":
        n = bg_agents.prune_records()
        ui.ok(f"Pruned {n} finished background agent record(s).")
        return
    if sub in ("peek", "stop") and len(words) == 1:
        ui.warn(f"Which agent? Usage: /bg {sub} <id>. /bg list shows them.")
        return
    if sub == "peek" and len(words) >= 2:
        target = words[1]
        items = agent_view.collect_items(runner)
        hit = next((it for it in items if it.id == target), None)
        if hit is None:
            ui.warn(f"No active or background agent named {target!r}.")
            return
        ui.info(f"[bold cyan]{hit.id}[/] ({hit.status_label})\n" + "\n".join(hit.peek_lines))
        return
    if sub == "stop" and len(words) >= 2:
        target = words[1]
        if target in runner.hub.sessions and target != runner.name:
            runner.send_to(target, "stop", "")
            ui.ok(f"Sent stop to Hub agent `{target}`.")
            return
        rec = bg_agents.stop_record(target)
        if rec is not None:
            ui.ok(f"Stopped detached background agent `{target}`.")
            return
        ui.warn(f"No running agent named {target!r}.")
        return

    detach = False
    worktree: bool | str = "auto"
    agent_name = ""
    model_spec: str | None = None
    prompt_words: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        if w == "--detach":
            detach = True
        elif w == "--no-worktree":
            worktree = False
        elif w == "--worktree":
            worktree = True
        elif w == "--agent" and i + 1 < len(words):
            agent_name = words[i + 1]
            i += 1
        elif w == "--model" and i + 1 < len(words):
            model_spec = words[i + 1]
            i += 1
        elif w.startswith("--") and not prompt_words:
            ui.warn(f"There is no option {w[:40]}, or its value is missing. Usage: /bg [--detach] [--worktree|--no-worktree] [--agent <name>] [--model <spec>] <task>")
            return
        else:
            prompt_words.append(w)
        i += 1
    task = " ".join(prompt_words).strip()
    if not task:
        ui.warn("Usage: /bg [--detach] [--worktree|--no-worktree] [--agent <name>] [--model <spec>] <task>  |  /bg [list|peek <id>|stop <id>|prune]")
        return
    if model_spec and (problem := _check_model_spec(model_spec)):
        ui.warn(problem)
        return
    model_spec = _parse_choice(model_spec) if model_spec else model_spec
    try:
        if detach:
            rec = bg_agents.launch_detached(
                task,
                root=runner.harness.workspace.root,
                model=model_spec or runner.harness.model_name,
                agent=agent_name,
                worktree=worktree,  # type: ignore[arg-type]
                sandbox_mode=runner.sandbox.mode,
                permission_mode=runner.permissions.mode,
                guardrail_profile=runner.guardrails.config.profile,
            )
            wt = f" · branch `{rec.branch}`" if rec.branch else ""
            ui.ok(f"Launched detached background agent `{rec.agent_id}` (pid {rec.pid}{wt}). Open `/view` or `swax agents` to monitor.")
        else:
            msg = _dispatch_bg_in_hub(task, worktree=worktree, agent=agent_name, model=model_spec)
            ui.ok(msg + "  (open `/view` or press ← on an empty prompt to monitor)")
    except Exception as exc:
        ui.error(f"Could not launch background agent: {_exc_text(exc)}")


def cmd_team(arg):
    """Agent Teams: lead + autonomous teammates, shared task dependencies, mailboxes, plan approval, delegate mode & shutdown."""
    tm = runner.hub.team
    raw = (arg or "").strip()
    words = raw.split()
    sub = words[0].lower() if words else "status"

    if sub in ("", "status"):
        info = tm.status_summary()
        if not info["active"]:
            ui.info("No active Agent Team. Start one with `/team create <name> [--delegate] [--auto-claim]`.")
            return
        lines = [
            f"[bold cyan]◆ Agent Team `{info['name']}`[/]  ·  lead=`{'main' if info['lead'] == runner.name else info['lead']}`"
            + ("  [yellow][DELEGATE MODE][/]" if info["delegate_mode"] else "")
            + ("  [green][auto-claim][/]" if info["auto_claim"] else ""),
            f"  dir: [dim]{info['dir']}[/]",
        ]
        if info["lead_unread_mail"]:
            lines.append(f"  [yellow]Unread lead mail: {info['lead_unread_mail']}[/] (`/team mail`)")
        if info["members"]:
            lines.append("  [bold]Teammates:[/]")
            for m in info["members"]:
                st = "working" if m["busy"] else ("idle" if m["online"] else "offline")
                plan_tag = " [yellow][awaiting plan approval][/]" if (m["require_plan"] and not m["plan_approved"]) else ""
                wt = f" · {m['branch']}" if m["branch"] else ""
                lines.append(f"    • [bold]{m['name']}[/] ({st}, perm={m['perm_mode'] or '-'}){plan_tag}{wt} — {m['role'][:70]}")
        else:
            lines.append("  [dim]No teammates yet — add one with `/team spawn <name> [--plan] <role>`[/]")
        if info["pending_plans"]:
            lines.append("  [bold yellow]Pending Plans:[/]")
            for p in info["pending_plans"]:
                lines.append(f"    • [bold]{p['plan_id']}[/] by `{p['author']}`: {p['plan'][:110]}")
                lines.append(f"      -> `/team approve {p['plan_id']}`  or  `/team reject {p['plan_id']} <feedback>`")
        if info["pending_shutdowns"]:
            lines.append("  [bold]Pending Shutdowns:[/]")
            for s in info["pending_shutdowns"]:
                lines.append(f"    • {s['req_id']} -> `{s['target']}` ({s['status']})")
        tasks = (info.get("board") or {}).get("tasks") or []
        if tasks:
            lines.append("  [bold]Shared Tasks:[/]")
            for t in tasks:
                wait = f" [waiting on: {', '.join(t['waiting_on'])}]" if t.get("waiting_on") else ""
                own = f" (@{t['owner']})" if t.get("owner") else ""
                lines.append(f"    • {t['task_id']} [{t['status']}]{own}{wait} {t['title']}")
        ui.info("\n".join(lines))
        return

    if sub == "create":
        if len(words) < 2:
            ui.warn("Usage: /team create <name> [--delegate] [--auto-claim]")
            return
        tname = words[1]
        delegate = "--delegate" in words[2:]
        auto_claim = "--auto-claim" in words[2:]
        try:
            tm.create(tname, lead=runner.name, delegate_mode=delegate, auto_claim=auto_claim)
            ui.ok(f"Created Agent Team `{tm.name}`" + (" in Delegate Mode (lead coordination-only)" if delegate else "") + ".")
        except Exception as exc:
            ui.error(f"Could not create team: {_exc_text(exc)}")
        return

    if sub == "spawn":
        if len(words) < 2:
            ui.warn("Usage: /team spawn <name> [--plan] [--no-worktree] [--agent <profile>] [--model <spec>] [role]")
            return
        mname = words[1]
        req_plan, wt, agent_p, mspec = False, True, "", ""
        role_words: list[str] = []
        i = 2
        while i < len(words):
            w = words[i]
            if w == "--plan":
                req_plan = True
            elif w == "--no-worktree":
                wt = False
            elif w == "--worktree":
                wt = True
            elif w == "--agent" and i + 1 < len(words):
                agent_p = words[i + 1]
                i += 1
            elif w == "--model" and i + 1 < len(words):
                mspec = words[i + 1]
                i += 1
            else:
                role_words.append(w)
            i += 1
        role = " ".join(role_words).strip()
        try:
            m = runner.call(tm.spawn_teammate(
                mname, role=role, agent=agent_p, model=mspec, worktree=wt, require_plan=req_plan,
                initial_task=f"Start now with your part: {role}\nThe shared tasks are on the board: claim those that belong to your part, "
                             "one after the other, and complete them there." if role else "",
            ), timeout=120)
            ui.ok(f"Spawned teammate `{m.name}`" + (f" ({m.branch})" if m.branch else "") + (" [plan approval required]" if m.require_plan else "") + ".")
            if not role and not tm.auto_claim:
                ui.info(f"It waits for you: `/to {m.name} <what to do>`, or `/team broadcast <message>` for all.")
        except Exception as exc:
            ui.error(f"Could not spawn teammate: {_exc_text(exc)}")
        return

    if sub == "task":
        rest_words = words[1:]
        deps: list[str] = []
        title_words: list[str] = []
        i = 0
        while i < len(rest_words):
            w = rest_words[i]
            if w in ("--after", "--depends") and i + 1 < len(rest_words):
                deps.extend(d.strip() for d in rest_words[i + 1].split(",") if d.strip())
                i += 2
                continue
            title_words.append(w)
            i += 1
        title = " ".join(title_words).strip()
        if not title:
            ui.warn("Usage: /team task [--after T1,T2] <title>")
            return
        try:
            t = runner.hub.board.add_task(title, created_by=runner.name, depends_on=deps)
            dep_s = f" (after {', '.join(t.depends_on)})" if t.depends_on else ""
            ui.ok(f"Added task `{t.task_id}`: {t.title}{dep_s}")
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub == "broadcast":
        msg = raw[len("broadcast"):].strip()
        if not msg:
            ui.warn("Usage: /team broadcast <message>")
            return
        targets = tm.broadcast(runner.name, msg, wake=True)
        ui.ok(f"Broadcast delivered to: {', '.join(targets) or 'no active teammates'}.")
        return

    if sub == "mail":
        msgs = tm.read_mailbox(runner.name, unread_only=False)
        if not msgs:
            ui.info("Lead mailbox is empty.")
            return
        for m in msgs[-15:]:
            ui.info(f"[{m.msg_id} · {m.kind} · from {m.sender} · {m.created_at}]\n  {m.text}")
        return

    if sub == "delegate":
        val = words[1].lower() if len(words) >= 2 else ("off" if tm.delegate_mode else "on")
        if val not in ("on", "off"):
            ui.warn("Usage: /team delegate [on | off]")
            return
        if not tm.active:
            tm.create("default-team", lead=runner.name)
        enabled = tm.set_delegate_mode(val == "on")
        ui.ok(f"Lead Delegate Mode is now [bold]{'ON (coordination-only)' if enabled else 'OFF'}[/].")
        return

    if sub in ("approve", "reject"):
        if len(words) < 2:
            ui.warn(f"Usage: /team {sub} <plan_id> [feedback]")
            return
        pid = words[1]
        fb = " ".join(words[2:]).strip()
        try:
            p = tm.review_plan(pid, sub, feedback=fb, reviewer=runner.name)  # type: ignore[arg-type]
            ui.ok(f"Plan `{p.plan_id}` ({p.author}) marked {p.status}.")
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub == "shutdown":
        if len(words) < 2:
            ui.warn("Usage: /team shutdown <member> [reason]")
            return
        target = words[1]
        reason = " ".join(words[2:]).strip()
        try:
            req = tm.request_shutdown(target, reason=reason, sender=runner.name)
            ui.ok(f"Sent graceful shutdown request `{req.req_id}` to `{target}`.")
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub == "cleanup":
        force = "--force" in words[1:]
        try:
            res = runner.call(tm.cleanup(force=force), timeout=60)
            if res["cleaned"]:
                ui.ok(f"Cleaned up team `{res['team']}` (closed: {', '.join(res['closed']) or 'none'}).")
            else:
                ui.info("No active team to clean up.")
        except Exception as exc:
            ui.error(_exc_text(exc).replace("pass force=True", "use `/team cleanup --force`"))
        return

    ui.warn("Usage: /team [status | create <name> [--delegate] | spawn <name> [--plan] <role> | task [--after T1] <title> | broadcast <msg> | mail | delegate [on|off] | approve|reject <plan_id> | shutdown <member> | cleanup [--force]]")


def cmd_rename(arg):
    """Rename this session for cross-session messaging (`/rename <name>`)."""
    name = (arg or "").strip()
    if not name:
        bridge = getattr(runner.hub, "cross_session", None)
        cur = bridge.name if bridge is not None else "(not registered)"
        ui.info(f"Current cross-session name: [bold cyan]{cur}[/]. Rename with `/rename <new-name>`.")
        return
    try:
        renamed = runner.rename_session(name)
        ui.ok(f"Session renamed to [bold cyan]{renamed}[/]. Other local terminals can now reach it with `@{renamed}` or `send_message(to='{renamed}', ...)`.")
    except Exception as exc:
        ui.error(f"Could not rename session: {_exc_text(exc)}")


def cmd_peers(arg):
    """List reachable local Hub agents, other `swax` terminals on this PC, and Swax Network peers (`/peers [send <session> <msg>]`)."""
    from swarm.cross_session import discover_local_sessions, find_local_session, send_cross_session_message

    raw = (arg or "").strip()
    words = raw.split()
    bridge = getattr(runner.hub, "cross_session", None)
    my_inst = bridge.instance_id if bridge is not None else ""
    my_name = bridge.name if bridge is not None else "main"

    if words and words[0].lower() == "send":
        if len(words) < 3:
            ui.warn("Usage: /peers send <session> <message>")
            return
        target = words[1]
        msg = raw[raw.lower().find(target.lower(), 4) + len(target):].strip()
        peer = find_local_session(target, exclude_instance=my_inst)
        if peer is None:
            ui.warn(f"No live local swax session named {target!r}. Run `/peers` to list reachable sessions.")
            return
        try:
            res = runner.call(
                send_cross_session_message(
                    peer, sender_name=my_name, sender_root=str(runner.harness.workspace.root),
                    text=msg, wait=False,
                ),
                timeout=15,
            )
            if res.get("ok"):
                ui.ok(f"Sent cross-session message to `{peer.name}` ({res.get('delivered', 'delivered')}).")
            else:
                ui.error(f"Delivery failed: {res.get('error')}")
        except Exception as exc:
            ui.error(f"Could not message `{peer.name}`: {_exc_text(exc)}")
        return

    lines = [f"[bold cyan]This terminal:[/] `{my_name}` ({runner.harness.workspace.root})"]
    helpers = [s for s in runner.team() if not s.sandboxed and s.name != runner.name]
    if helpers:
        lines.append("\n[bold]Hub helpers (this process):[/]")
        for s in helpers:
            st = "working" if s.busy else f"idle ({s.last_outcome or 'ready'})"
            lines.append(f"  • [bold]{s.name}[/] ({st}) · {s.harness.model_name}")
    others = discover_local_sessions(exclude_instance=my_inst)
    lines.append("\n[bold]Other local swax sessions on this PC:[/]")
    if not others:
        lines.append("  [dim](none — start another `swax --name <name>` in a second terminal to message across sessions)[/]")
    else:
        for p in others:
            lines.append(f"  • [bold]{p.name}[/] ({p.status}) · {p.model or 'model'} · {p.root}  [dim](`/peers send {p.name} <msg>` or `@{p.name}`)[/]")
    node = runner.network
    if node is not None and node.connected:
        try:
            net_peers = [p for p in runner.net_peers() if p.get("address") != node.identity.address]
        except Exception:
            net_peers = []
        lines.append(f"\n[bold]Swax Network ({node.identity.address}):[/]")
        if not net_peers:
            lines.append("  [dim](no other developers online)[/]")
        for p in net_peers:
            lines.append(f"  • [bold]{p['address']}[/] ({p.get('status', 'online')}) · tags: {', '.join(p.get('tags') or []) or 'general'}")
    ui.info("\n".join(lines))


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
        ui.error(_exc_text(exc))
        return
    if kind == "prompt":
        def done(f):
            if f.exception():
                ui.error(f"{name}: {_exc_text(f.exception())}")
        if result.done() and result.exception():
            done(result)                               # e.g. no such agent: report it, no "sent"
            return
        _when_done(result, done)
        ui.info(f"[dim]→ sent to {name}[/]")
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
        ui.error(_exc_text(exc))


def cmd_swarm(arg):
    """Launch N parallel workers in one shot!

    Usage: /swarm [--worktree] [--keep-open] [--model <spec>] <task1> | <task2> [| <task3> ...]
    Optional worker naming: /swarm --worktree api: build /health | tests: write health tests
    """
    raw = arg.strip()
    if not raw:
        ui.info(
            "Run parallel workers in one shot:\n"
            "  /swarm <task 1> | <task 2> | <task 3>\n"
            "  /swarm --worktree api: add auth route | tests: write auth tests\n"
            "  /swarm --model ollama:qwen3:8b audit security | check perf\n"
            "Tip: Start swax with `swax --swarm` to let the lead LLM call `swarm_run` & `merge_agent` autonomously."
        )
        return
    worktree = False
    auto_close = True
    model = None
    tokens = raw.split()
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--worktree":
            worktree = True
            idx += 1
        elif tok == "--keep-open":
            auto_close = False
            idx += 1
        elif tok == "--model" and idx + 1 < len(tokens):
            model = tokens[idx + 1]
            idx += 2
        else:
            break
    how = "/swarm [--worktree] [--keep-open] [--model <spec>] <task 1> | <task 2>"
    if tokens[idx:] == ["--model"]:
        ui.warn(f"Which model? Usage: {how}")
        return
    if _strange(_options(tokens[idx:]), usage=how):
        return
    body = " ".join(tokens[idx:]).strip()
    chunks = [c.strip() for c in body.split("|") if c.strip()]
    if not chunks:
        ui.warn(f"Provide at least one task. Usage: {how}")
        return

    tasks = []
    for n, chunk in enumerate(chunks, 1):
        name = f"worker{n}"
        task_text = chunk
        if ":" in chunk:
            maybe_name, _, rest_text = chunk.partition(":")
            cand = maybe_name.strip()
            if cand and " " not in cand and len(cand) <= 20 and rest_text.strip():
                name, task_text = cand, rest_text.strip()
        tasks.append({"name": name, "task": task_text})

    ui.info(f"[magenta]Launching {len(tasks)} parallel worker(s)[/]" + (" (git worktrees)" if worktree else "") + "…")
    try:
        results = runner.run_swarm(tasks, worktree=worktree, model=model, auto_close=auto_close)
    except Exception as exc:
        ui.error(f"Swarm error: {_exc_text(exc)}")
        return
    ui.show_swarm_results(results)


def cmd_merge(arg):
    """Preview or safely merge a helper agent's git worktree branch (`swax/<name>`) into main.

    Usage: /merge <agent> [--dry-run | --diff] [--squash] [--keep]
    """
    words = arg.split()
    if not words:
        ui.warn("Usage: /merge <agent> [--dry-run | --diff] [--squash] [--keep]")
        return
    name = words[0].strip()
    flags = {w.lower() for w in words[1:]}
    dry_run = bool(flags & {"--dry-run", "--diff", "diff", "preview"})
    squash = "--squash" in flags
    cleanup = "--keep" not in flags

    if dry_run:
        try:
            info = runner.diff_agent(name)
        except Exception as exc:
            ui.error(_exc_text(exc))
            return
        lines = [f"[bold cyan]Branch {info['branch']}[/]"]
        if info["commits"]:
            lines.append("Commits:\n" + "\n".join(f"  · {c}" for c in info["commits"]))
        if info["dirty"]:
            lines.append("Uncommitted edits:\n" + "\n".join(f"  · {d}" for d in info["dirty"]))
        if info["stat"]:
            lines.append(info["stat"])
        if info["diff"]:
            lines.append(info["diff"])
        ui.info("\n\n".join(lines))
        return

    from swarm.hub import kept_for
    try:
        res = runner.merge_agent(name, squash=squash, cleanup=cleanup)
    except Exception as exc:
        ui.error(f"Merge failed: {_exc_text(exc)}")
        return
    if not res["merged"]:
        ui.info(f"Branch {res['branch']} had no new commits to merge." + (" Cleaned up." if res["cleaned"] else "") + ui.escape(kept_for(res)))
        return
    how = "Squashed" if res["squash"] else "Merged"
    tail = " (worktree + branch cleaned up)" if res["cleaned"] else f" (branch {res['branch']} kept)"
    ui.ok(f"{how} {len(res['commits'])} commit(s) from {res['branch']} into main{tail}.{ui.escape(kept_for(res))}")


def cmd_board(arg):
    """Inspect or write to the shared Swarm Blackboard.

    Usage: /board [add <title> | post <topic> <note> | clear]
    """
    board = runner.hub.board
    words = arg.split()
    if not words:
        ui.show_board(board.snapshot())
        return
    sub = words[0].lower()
    if sub == "add" and len(words) >= 2:
        task = board.add_task(" ".join(words[1:]), created_by="user")
        ui.ok(f"Added board task {task.task_id}: {task.title}")
        return
    if sub == "post" and len(words) >= 3:
        finding = board.post_finding(words[1], " ".join(words[2:]), author="user")
        ui.ok(f"Posted {finding.finding_id} [{finding.topic}] to swarm board.")
        return
    if sub == "clear":
        board.clear()
        ui.ok("Cleared swarm board.")
        return
    ui.warn("Usage: /board [add <title> | post <topic> <note> | clear]")


def cmd_rewind(arg):
    """Time-travel checkpoints: /rewind [id | list | diff <id> | save [label]]"""
    from swarm.sessions import local_time
    cp = runner.checkpoints
    words = arg.split()
    if not words or words[0].lower() == "list":
        recs = cp.list()
        if not recs:
            ui.info("No checkpoints yet. One is captured automatically before each turn, or run `/rewind save [label]`.")
            return
        for r in recs[:15]:
            ui.info(f"  [bold cyan]{r.cp_id}[/] · {r.label} · {r.file_count} files · {r.message_count} msgs · {local_time(r.created_at)}")
        ui.info("[dim]Restore with `/rewind <cp_id>` or preview changes with `/rewind diff <cp_id>`[/]")
        return
    sub = words[0].lower()
    rest = " ".join(words[1:]).strip()
    if sub == "save":
        rec = cp.create(runner.harness, label=rest or "manual")
        ui.ok(f"Saved checkpoint {rec.cp_id} ({rec.file_count} files, {rec.message_count} msgs).")
        return
    if sub == "diff":
        try:
            d = cp.diff(rest or "latest")
        except FileNotFoundError as exc:
            ui.warn(_exc_text(exc))
            return
        ui.info(f"Diff vs {d['cp_id']} ({d['label']}):\n"
                f"  added since:    {', '.join(d['added_since']) or '(none)'}\n"
                f"  modified since: {', '.join(d['modified_since']) or '(none)'}\n"
                f"  deleted since:  {', '.join(d['deleted_since']) or '(none)'}")
        return
    try:
        res = cp.rewind(words[0], runner.harness)
        ui.ok(f"Rewound to {res['cp_id']} ({res['label']}): "
              f"restored {res['files_restored']} file(s), removed {res['files_removed']} new file(s), "
              f"history={res['message_count']} msgs.")
    except FileNotFoundError as exc:
        ui.warn(_exc_text(exc))


def cmd_remember(arg):
    """Save a durable project (or --global) memory rule loaded automatically in future sessions."""
    from swarm.context import memory as _memory

    words = arg.split()
    global_scope = False
    if words and words[0] == "--global":
        global_scope = True
        words = words[1:]
    rule = " ".join(words).strip()
    if not rule:
        ui.warn("Usage: /memory add [--global] <rule or convention to remember>")
        return
    scope = "global" if global_scope else "project"
    plain = " ".join(rule.split()).casefold()
    if any(" ".join(re.sub(r"^\[\d{4}-\d\d-\d\d\] ", "", saved).split()).casefold() == plain for saved in _memory.list_memories(runner.harness.workspace.root)[scope]):
        ui.info(f"This rule is already in the {scope} memory.")
        return
    path = _memory.remember(runner.harness.workspace.root, rule, global_scope=global_scope)
    ui.ok(f"Saved {scope} memory -> {path}")


def cmd_memory(arg):
    """Inspect or forget durable memories: /memory [list | forget <idx|text> | path]"""
    from swarm.context import memory as _memory

    root = runner.harness.workspace.root
    words = arg.split()
    if not words or words[0].lower() == "list":
        mem = _memory.list_memories(root)
        if not mem["project"] and not mem["global"]:
            ui.info("No saved memories yet. Use `/memory add <rule>` or create `SWAX.md` in your repo root.")
            return
        if mem["project"]:
            ui.info("[bold cyan]Project memories:[/]")
            for idx, item in enumerate(mem["project"], 1):
                ui.info(f"  {idx}. {item}")
        if mem["global"]:
            ui.info("[bold magenta]Global memories:[/]")
            for idx, item in enumerate(mem["global"], 1):
                ui.info(f"  {idx}. {item}")
        return
    sub = words[0].lower()
    rest = " ".join(words[1:]).strip()
    if sub == "add":
        cmd_remember(rest)
        return
    if sub == "forget" and rest:
        g = rest.startswith("--global ")
        q = rest[9:].strip() if g else rest
        ok = _memory.forget_memory(root, q, global_scope=g)
        ui.ok("Memory removed.") if ok else ui.warn(f"No memory matching {q!r}.")
        return
    if sub in ("path", "paths"):
        ui.info(f"Project memory: {_memory.project_memory_path(root)}\nGlobal memory:  {_memory.global_memory_path()}")
        return
    ui.warn("Usage: /memory [list | add [--global] <rule> | forget [--global] <idx|text> | path]")


def cmd_hooks(arg):
    """Inspect, add, remove, toggle, reload, scaffold, or test lifecycle hooks (.agent/hooks.json, .claude/settings.json, ~/.swax/hooks.json)."""
    import shlex as _shlex
    from swarm.hooks import (
        BLOCKING_EVENTS,
        VALID_EVENTS,
        add_hook_entry,
        init_hooks_file,
        remove_hook_by_index,
    )

    hm = runner.harness.hooks
    if hm is None:
        ui.info("Hooks are disabled in sandboxed mode.")
        return
    raw = (arg or "").strip()
    try:
        words = _shlex.split(raw) if raw else []
    except ValueError:
        words = raw.split()
    sub = words[0].lower() if words else "list"

    if sub == "off":
        hm.disabled = True
        ui.ok("Lifecycle hooks paused for this session (`/hooks on` to re-enable).")
        return

    if sub == "on":
        hm.disabled = False
        if hm.config_disabled:
            ui.warn("Hooks re-enabled at runtime, but `disableAllHooks: true` is set in a config file.")
        else:
            ui.ok("Lifecycle hooks enabled.")
        return

    if sub == "events":
        lines = ["[bold cyan]Lifecycle Hook Events:[/]"]
        for ev in VALID_EVENTS:
            blk = " [yellow](can block)[/]" if ev in BLOCKING_EVENTS else ""
            lines.append(f"  • [bold]{ev}[/]{blk}")
        ui.info("\n".join(lines))
        return

    if sub == "reload":
        try:
            cc = runner.call(hm.trigger("ConfigChange", {"action": "reload", "source": "hooks"}), timeout=30)
            for hr in cc:
                if hr.blocked:
                    ui.warn(f"ConfigChange hook blocked reload: {hr.reason or hr.output or f'exit {hr.exit_code}'}")
                    return
        except Exception:
            pass
        n = hm.reload()
        ui.ok(f"Reloaded {n} lifecycle hook(s).")
        return

    if sub == "init":
        global_scope = "--global" in words[1:]
        try:
            created = init_hooks_file(runner.harness.workspace.root, global_scope=global_scope)
            ui.ok(f"Created starter hooks config at {created} (edit it, then run `/hooks reload`).")
        except Exception as exc:
            ui.error(f"Could not create hooks config: {_exc_text(exc)}")
        return

    if sub == "add":
        if len(words) < 4:
            ui.warn(
                "Usage: /hooks add <Event> <matcher> <command|url|prompt> "
                "[--type command|http|prompt|agent] [--if 'Bash(git *)'] [--once] [--async] [--status 'msg'] [--global]"
            )
            return
        ev = words[1]
        matcher = words[2]
        hook_type, if_expr, status_msg = "command", "", ""
        once = run_async = global_scope = False
        target_parts: list[str] = []
        i = 3
        while i < len(words):
            w = words[i]
            if w == "--type" and i + 1 < len(words):
                hook_type = words[i + 1].lower()
                i += 2
            elif w == "--if" and i + 1 < len(words):
                if_expr = words[i + 1]
                i += 2
            elif w == "--status" and i + 1 < len(words):
                status_msg = words[i + 1]
                i += 2
            elif w == "--once":
                once = True
                i += 1
            elif w == "--async":
                run_async = True
                i += 1
            elif w == "--global":
                global_scope = True
                i += 1
            else:
                target_parts.append(w)
                i += 1
        target = " ".join(target_parts).strip()
        if not target:
            ui.warn("Provide a command, URL, or prompt for the hook.")
            return
        try:
            saved = add_hook_entry(
                runner.harness.workspace.root,
                event=ev,
                matcher=matcher,
                command=target if hook_type == "command" else "",
                hook_type=hook_type,
                url=target if hook_type == "http" else "",
                prompt=target if hook_type in ("prompt", "agent") else "",
                if_expr=if_expr,
                once=once,
                run_async=run_async,
                status_message=status_msg,
                global_scope=global_scope,
            )
            hm.reload()
            ui.ok(f"Added {hook_type} hook on `{ev}` ({matcher}) -> {saved}")
        except Exception as exc:
            ui.error(f"Could not add hook: {_exc_text(exc)}")
        return

    if sub in ("remove", "rm", "delete"):
        if len(words) < 2 or not words[1].lstrip("#").isdigit():
            ui.warn("Usage: /hooks remove <index>  (run `/hooks list` to see hook numbers)")
            return
        idx = int(words[1].lstrip("#"))
        try:
            removed = remove_hook_by_index(hm, idx)
            ui.ok(f"Removed hook #{idx}: {removed['event']} ({removed['matcher']}) {removed['command']}")
        except Exception as exc:
            ui.error(f"Could not remove hook: {_exc_text(exc)}")
        return

    if sub == "test":
        if len(words) < 2:
            ui.warn(f"Usage: /hooks test <event> [tool] [path_or_cmd]\nEvents: {', '.join(VALID_EVENTS)}")
            return
        ev = words[1]
        tool = words[2] if len(words) >= 3 else ""
        arg3 = words[3] if len(words) >= 4 else ""
        is_shell = tool.lower() in ("bash", "powershell", "bash_background")
        try:
            results = runner.call(
                hm.test_event(ev, tool=tool, path="" if is_shell else arg3, command_arg=arg3 if is_shell else ""),
                timeout=60,
            )
        except Exception as exc:
            ui.error(f"Hook test failed: {_exc_text(exc)}")
            return
        if not results:
            ui.info(f"No hooks matched event `{ev}`" + (f" (tool={tool!r}, target={arg3!r})" if tool or arg3 else "") + ".")
            return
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
            suffix = (" · " + ", ".join(extra)) if extra else ""
            ui.info(f"  {tag} exit={hr.exit_code} -> {hr.command}{suffix}")
            if hr.output and not hr.reason and not hr.suppress_output:
                ui.info(f"    [dim]{hr.output[:240]}[/]")
        return

    if sub not in ("", "list"):
        ui.warn("Usage: /hooks [list | add ... | remove <idx> | on | off | events | reload | init [--global] | test <event> [tool] [path]]")
        return

    status_tag = (
        "[red]OFF (disableAllHooks)[/]" if hm.config_disabled
        else ("[yellow]PAUSED (/hooks on to resume)[/]" if hm.disabled else "[green]ACTIVE[/]")
    )
    rows = hm.describe()
    if not rows:
        ui.info(
            f"Hooks: {status_tag} · No lifecycle hooks configured. "
            "Run `/hooks init`, `/hooks add <Event> <matcher> <cmd>`, or drop hooks in `.agent/hooks.json` / `.claude/settings.json`."
        )
        return
    ui.info(f"[bold cyan]Hooks ({len(rows)})[/] · status={status_tag}")
    for r in rows:
        ht = r.get("type", "command")
        kind = f"[magenta][{ht}][/] " if ht != "command" else ""
        if_part = f" [dim]if={r['if']}[/]" if r.get("if") else ""
        once_part = " [dim][once:done][/]" if (r.get("once") and r.get("fired_ok")) else (" [cyan][once][/]" if r.get("once") else "")
        blk = " [red][block][/]" if r["block_on_fail"] else ""
        asy = " [cyan][async][/]" if r.get("async") else ""
        ui.info(f"  [dim]#{r['index']}[/] [bold cyan]{r['event']}[/] ({r['matcher']}){if_part} {kind}{r['command']}{once_part}{blk}{asy}")


def cmd_web(arg):
    """Start or stop the Live Web Mission Control Cockpit (on this computer only, port 8787)."""
    words = arg.split()
    sub = words[0].lower() if words else "start"
    if sub == "stop":
        ui.ok("Stopped Web Mission Control.") if runner.stop_web() else ui.info("Web Mission Control is not running.")
        return
    if sub == "status":
        wc = runner.web_cockpit
        ui.info(f"Web Mission Control running at {wc.link}" if wc else "Web Mission Control is not running. Use `/web start`.")
        return
    if sub != "start":
        ui.warn("Usage: /web [start [port] | status | stop]")
        return
    port = 8787
    if len(words) >= 2:
        if not words[1].isdigit() or not 1 <= int(words[1]) <= 65535:
            ui.warn(f"Port must be a number from 1 to 65535, not {words[1]!r}.")
            return
        port = int(words[1])
    if runner.web_cockpit:
        ui.info(f"Web Mission Control is already running at {runner.web_cockpit.link} "
                "(use `/web stop` first to change the port).")
        return
    try:
        url = runner.start_web(port=port)
        ui.ok(f"Web Mission Control live at {url}")
    except Exception as exc:
        ui.error(f"Could not start Web Mission Control: {_exc_text(exc)}")


def cmd_artifact(arg):
    """Manage Live Interactive Artifacts: list, open in browser, create, history, rollback, export, or delete."""
    from pathlib import Path
    from swarm.artifacts import VALID_KINDS

    def _file_content(name: str) -> str | None:
        path = Path(name).expanduser()
        if not path.is_absolute():
            path = (runner.harness.workspace.root / path).resolve()
        if not path.is_file():
            ui.warn(f"Provide inline content with `::` or an existing file path (not found: {name}).")
            return None
        return path.read_text(encoding="utf-8", errors="replace")

    store = runner.hub.artifacts
    raw = (arg or "").strip()
    words = raw.split()
    sub = words[0].lower() if words else "list"

    if sub in ("", "list", "ls"):
        records = store.list_all()
        if not records:
            ui.info(
                "No artifacts published yet. Ask the agent to publish a diagram, PR walkthrough, or dashboard, "
                "or run `/artifact create markdown Title :: # Hello`."
            )
            return
        wc = runner.web_cockpit
        lines = [f"[bold cyan]✦ Live Artifacts ({len(records)})[/]"]
        for r in records:
            link = f"  [dim]{wc.artifact_link(r.artifact_id)}[/]" if wc is not None else ""
            lines.append(
                f"  • [bold]{r.artifact_id}[/]  [cyan]{r.kind}[/]  [green]v{r.current_version}[/]  "
                f"{r.title}  [dim]({r.updated_at})[/]{link}"
            )
        if wc is None:
            lines.append("  [dim]Tip: run `/artifact open <id>` to start the live browser preview.[/]")
        ui.info("\n".join(lines))
        return

    if sub == "open":
        target_id = words[1] if len(words) >= 2 else ""
        records = store.list_all()
        if not target_id:
            if not records:
                ui.warn("No artifacts exist yet. Publish one first.")
                return
            target_id = records[0].artifact_id
        rec = store.get(target_id)
        if rec is None:
            ui.warn(f"Unknown artifact {target_id!r}. Run `/artifact list` to see available IDs.")
            return
        if runner.web_cockpit is None:
            try:
                runner.start_web(port=8787)
            except Exception:
                runner.start_web(port=0)
        link = runner.web_cockpit.artifact_link(rec.artifact_id)
        ui.ok(f"Live Artifact `{rec.artifact_id}` (v{rec.current_version}, {rec.kind}): {link}")
        return

    if sub in ("history", "versions", "log"):
        if len(words) < 2:
            ui.warn("Usage: /artifact history <artifact_id>")
            return
        rec = store.get(words[1])
        if rec is None:
            ui.warn(f"Unknown artifact {words[1]!r}.")
            return
        lines = [f"[bold cyan]✦ {rec.title}[/] (`{rec.artifact_id}`, current=v{rec.current_version})"]
        for v in reversed(rec.versions):
            cur = " [green]← current[/]" if v.version == rec.current_version else ""
            rb = f" [yellow](rollback from v{v.rollback_from})[/]" if v.rollback_from else ""
            note = f" — {v.summary}" if v.summary else ""
            lines.append(f"  • v{v.version}  [{v.kind}]  {v.size_bytes:,} B  by {v.author}  {v.created_at}{rb}{note}{cur}")
        ui.info("\n".join(lines))
        return

    if sub == "rollback":
        if len(words) < 3 or not words[2].lstrip("vV").isdigit():
            ui.warn("Usage: /artifact rollback <artifact_id> <version>")
            return
        aid = words[1]
        ver_num = int(words[2].lstrip("vV"))
        try:
            rec = store.rollback(aid, ver_num, author="user")
            ui.ok(f"Rolled back `{rec.artifact_id}` to v{ver_num} (published as v{rec.current_version}).")
        except Exception as exc:
            ui.error(f"Rollback failed: {_exc_text(exc)}")
        return

    if sub == "export":
        if len(words) < 2:
            ui.warn("Usage: /artifact export <artifact_id> [output.html]")
            return
        aid = words[1]
        dest = words[2] if len(words) >= 3 else None
        try:
            out = store.export_html(aid, dest)
            ui.ok(f"Exported standalone HTML -> {out}")
        except Exception as exc:
            ui.error(f"Export failed: {_exc_text(exc)}")
        return

    if sub in ("delete", "rm", "remove"):
        if len(words) < 2:
            ui.warn("Usage: /artifact delete <artifact_id>")
            return
        if store.delete(words[1]):
            ui.ok(f"Deleted artifact `{words[1]}`.")
        else:
            ui.warn(f"Unknown artifact {words[1]!r}.")
        return

    if sub in ("create", "publish", "new"):
        if len(words) < 3:
            ui.warn(
                "Usage: /artifact create <html|markdown|svg|mermaid|json> <title> :: <content>  "
                "OR  /artifact create <kind> <path/to/file>"
            )
            return
        kind = words[1]
        rest_str = raw.split(None, 2)[2].strip()
        if "::" in rest_str:
            title_part, content_part = rest_str.split("::", 1)
            title = title_part.strip()
            content = content_part.strip()
        else:
            title = Path(rest_str).stem.replace("_", " ").replace("-", " ").title()
            content = _file_content(rest_str)
            if content is None:
                return
        try:
            rec = store.publish(title=title, content=content, kind=kind, author="user")
            wc = runner.web_cockpit
            extra = f" -> {wc.artifact_link(rec.artifact_id)}" if wc is not None else f" (run `/artifact open {rec.artifact_id}`)"
            ui.ok(f"Published artifact `{rec.artifact_id}` (v{rec.current_version}, {rec.kind}){extra}")
        except Exception as exc:
            ui.error(f"Could not publish artifact (kinds: {', '.join(VALID_KINDS)}): {_exc_text(exc)}")
        return

    if sub == "update":
        if len(words) < 3:
            ui.warn("Usage: /artifact update <artifact_id> :: <new content>  OR  /artifact update <artifact_id> <path/to/file>")
            return
        rec = store.get(words[1])
        if rec is None:
            ui.warn(f"Unknown artifact {words[1]!r}. `/artifact list` shows them, `/artifact create` makes a new one.")
            return
        rest_str = raw.split(None, 2)[2].strip()
        if rest_str.startswith("::"):
            content = rest_str[2:].strip()
        elif (content := _file_content(rest_str)) is None:
            return
        try:
            rec = store.publish(title=rec.title, content=content, kind=rec.kind, artifact_id=rec.artifact_id, author="user")
            ui.ok(f"Updated artifact `{rec.artifact_id}` to v{rec.current_version} ({rec.kind}). "
                  f"`/artifact history {rec.artifact_id}` shows all versions.")
        except Exception as exc:
            ui.error(f"Could not update artifact: {_exc_text(exc)}")
        return

    if sub in ("pr", "diagram", "report"):
        topic = raw.split(None, 1)[1].strip() if len(words) > 1 else ""
        if sub == "pr":
            prompt = (
                "Inspect the current git diff (`git_status` and `git_diff`) and publish a rich, interactive "
                "PR Walkthrough artifact using `publish_artifact` (kind='markdown' or 'html', artifact_id='pr-walkthrough') "
                "with change summary, annotated diffs, risk notes, and a verification checklist."
            )
        elif sub == "diagram":
            prompt = (
                f"Analyze the codebase architecture{(' focusing on ' + topic) if topic else ''} and publish a clean "
                "Mermaid architecture diagram artifact using `publish_artifact` (kind='mermaid', artifact_id='architecture')."
            )
        else:
            prompt = (
                f"Create a structured visual report{(' on ' + topic) if topic else ''} and publish it via "
                "`publish_artifact` (kind='html' or 'markdown')."
            )
        if busy():
            COMMANDS["/followup"][0](prompt)
        else:
            start_task(prompt)
        return

    ui.warn("Usage: /artifact [list | open <id> | create <kind> <title> :: <content> | update <id> :: <content> | history <id> | rollback <id> <v> | export <id> [file] | delete <id> | pr | diagram | report]")


def cmd_channels(arg):
    """Manage Live Two-Way Channels (fakechat, webhook, telegram, MCP channels), pairing codes, allowlists & permission relay."""
    import shlex as _shlex

    mgr = runner.hub.channels
    raw = (arg or "").strip()
    try:
        words = _shlex.split(raw) if raw else []
    except ValueError:
        words = raw.split()
    sub = words[0].lower() if words else "status"

    if sub in ("", "status", "list", "ls"):
        rows = mgr.describe()
        pending = mgr.list_pending_pairings()
        if not rows and not pending:
            ui.info(
                "No active channels. Start one with `/channels start fakechat`, `/channels start webhook`, "
                "`/channels start telegram`, or `/channels start mcp --name mych --cmd \"...\"`."
            )
            return
        lines: list[str] = []
        if rows:
            lines.append(f"[bold cyan]📡 Active Channels ({len(rows)})[/]")
            for r in rows:
                relay = "[green]relay=ON[/]" if r["permission_relay"] else "[dim]relay=off[/]"
                senders = ", ".join(r["paired_senders"]) or "none paired"
                sec = f" · secret={r['secret_hint']}" if r.get("secret_hint") else ""
                lines.append(f"  • [bold]{r['name']}[/] ({r['kind']}) {relay} · {r['endpoint']}{sec}")
                lines.append(f"    paired senders: [cyan]{senders}[/]")
        if pending:
            lines.append("[bold yellow]🔑 Pending Pairing Requests:[/]")
            for p in pending:
                who = f"{p['sender_id']} ({p['display_name']})" if p.get("display_name") else p["sender_id"]
                lines.append(f"  • `{p['channel']}` from {who} -> `/channels pair {p['channel']} {p['code']}`")
        ui.info("\n".join(lines))
        return

    if sub == "start":
        if len(words) < 2:
            ui.warn("Usage: /channels start <fakechat|webhook|telegram|mcp> [--name N] [--port P] [--secret S] [--token T] [--relay] [--cmd '...']")
            return
        kind = words[1].lower()
        name = secret = token = cmd_str = ""
        port: int | None = None
        relay = kind in ("fakechat", "telegram")
        i = 2
        while i < len(words):
            w = words[i]
            if w == "--name" and i + 1 < len(words):
                name = words[i + 1]
                i += 2
            elif w == "--port" and i + 1 < len(words) and words[i + 1].isdigit():
                port = int(words[i + 1])
                i += 2
            elif w == "--secret" and i + 1 < len(words):
                secret = words[i + 1]
                i += 2
            elif w == "--token" and i + 1 < len(words):
                token = words[i + 1]
                i += 2
            elif w == "--cmd" and i + 1 < len(words):
                cmd_str = words[i + 1]
                i += 2
            elif w == "--relay":
                relay = True
                i += 1
            elif w == "--no-relay":
                relay = False
                i += 1
            else:
                i += 1
        cmd_list = _shlex.split(cmd_str) if cmd_str else []
        try:
            ch = runner.call(
                mgr.start_channel(
                    kind,
                    name=name,
                    port=port,
                    secret=secret,
                    token=token,
                    command=cmd_list,
                    permission_relay=relay,
                    cwd=runner.harness.workspace.root,
                    main=runner.name,
                ),
                timeout=20,
            )
            extra = f" · secret=`{ch.secret}`" if hasattr(ch, "secret") and ch.kind == "webhook" else ""
            shown_url = ch.link if hasattr(ch, "link") else ch.endpoint
            ui.ok(f"Channel `{ch.name}` ({ch.kind}) live at {shown_url}{extra} (permission_relay={'ON' if ch.permission_relay else 'off'})")
        except Exception as exc:
            ui.error(f"Could not start channel: {_exc_text(exc)}")
        return

    if sub == "stop":
        if len(words) < 2:
            ui.warn("Usage: /channels stop <name>")
            return
        stopped = runner.call(mgr.stop_channel(words[1]), timeout=10)
        ui.ok(f"Stopped channel `{words[1]}`.") if stopped else ui.warn(f"Channel {words[1]!r} is not running.")
        return

    if sub == "pair":
        if len(words) < 3:
            ui.warn("Usage: /channels pair <channel> <code>")
            return
        try:
            p = mgr.approve_pairing(words[1], words[2])
            ui.ok(f"Paired sender `{p.sender_id}` on channel `{p.channel}` (saved to ~/.swax/channels/allowlist.json).")
        except Exception as exc:
            ui.error(f"Pairing failed: {_exc_text(exc)}")
        return

    if sub == "allow":
        if len(words) < 3:
            ui.warn("Usage: /channels allow <channel> <sender_id>")
            return
        added = mgr.allowlist.add(words[1], words[2])
        ui.ok(f"Allowlisted sender `{words[2]}` on `{words[1]}`." if added else f"`{words[2]}` is already allowlisted on `{words[1]}`.")
        return

    if sub in ("revoke", "disallow"):
        if len(words) < 3:
            ui.warn("Usage: /channels revoke <channel> <sender_id>")
            return
        removed = mgr.allowlist.remove(words[1], words[2])
        ui.ok(f"Revoked sender `{words[2]}` from `{words[1]}`." if removed else f"`{words[2]}` was not on `{words[1]}` allowlist.")
        return

    if sub == "allowlist":
        ch_filter = words[1] if len(words) >= 2 else None
        data = mgr.allowlist.list_senders(ch_filter)
        if not any(data.values()):
            ui.info("Channel allowlist is empty.")
            return
        lines = ["[bold cyan]Channel Sender Allowlists:[/]"]
        for ch_name, senders in sorted(data.items()):
            lines.append(f"  • [bold]{ch_name}[/]: {', '.join(senders) or '(none)'}")
        ui.info("\n".join(lines))
        return

    if sub == "relay":
        if len(words) < 3 or words[2].lower() not in ("on", "off"):
            ui.warn("Usage: /channels relay <channel> on|off")
            return
        ch = mgr.channels.get(words[1])
        if ch is None:
            ui.warn(f"Channel {words[1]!r} is not running.")
            return
        ch.permission_relay = words[2].lower() == "on"
        ui.ok(f"Permission Relay for `{ch.name}` set to {'ON' if ch.permission_relay else 'OFF'}.")
        return

    if sub == "send":
        if len(words) < 4:
            ui.warn("Usage: /channels send <channel> <chat_id> <message>")
            return
        ch_name, chat_id = words[1], words[2]
        msg = " ".join(words[3:])
        try:
            ok = runner.call(mgr.send_reply(ch_name, chat_id, msg), timeout=15)
            ui.ok(f"Sent message to `{ch_name}` ({chat_id}).") if ok else ui.warn(f"Failed to send to `{ch_name}`.")
        except Exception as exc:
            ui.error(f"Could not send reply: {_exc_text(exc)}")
        return

    ui.warn("Usage: /channels [status | start <kind> ... | stop <name> | pair <ch> <code> | allow <ch> <id> | revoke <ch> <id> | allowlist | relay <ch> on|off | send <ch> <chat> <msg>]")


def cmd_workflows(arg):
    """Discover, run, or scaffold workflow recipes and custom slash commands, or run parallel fan-out sweeps."""
    from pathlib import Path
    from swarm import workflows as _wf

    raw = (arg or "").strip()
    words = raw.split()
    sub = words[0].lower() if words else "list"
    root = runner.harness.workspace.root

    if sub in ("", "list"):
        found = _wf.discover_workflows(root)
        custom = [w for w in found.values() if w.source != "builtin"]
        builtins = [w for w in found.values() if w.source == "builtin"]
        lines = ["[bold cyan]Built-in workflow recipes[/] (run via `/workflows run <name> [args]`):"]
        for w in sorted(builtins, key=lambda x: x.name):
            hint = f" {w.argument_hint}" if w.argument_hint else ""
            lines.append(f"  • [bold]{w.name}[/][dim]{hint}[/] — {w.description}")
        if custom:
            lines.append("\n[bold magenta]Custom slash commands[/] (run directly as `/<name> [args]`):")
            for w in sorted(custom, key=lambda x: x.name):
                hint = f" {w.argument_hint}" if w.argument_hint else ""
                lines.append(f"  • [bold]/{w.name}[/][dim]{hint} ({w.source})[/] — {w.description}")
        else:
            lines.append("\n[dim]No custom commands yet. Create one with `/workflows new <name> [--project] <description>`.[/]")
        ui.info("\n".join(lines))
        return

    if sub == "run" and len(words) >= 2:
        name = words[1]
        rest = raw[raw.lower().find(name.lower(), 3) + len(name):].strip()
        wf = _wf.get_workflow(name, root)
        if wf is None:
            ui.warn(f"Unknown workflow {name!r}. Run `/workflows` to see available recipes and custom commands.")
            return
        rendered = wf.render(rest)
        COMMANDS["/followup"][0](rendered) if busy() else start_task(rendered)
        return

    if sub == "new" and len(words) >= 2:
        name = words[1]
        rest = words[2:]
        is_proj = "--project" in rest
        desc = " ".join(w for w in rest if w not in ("--project", "--user")).strip() or f"Custom workflow /{name}"
        try:
            created = _wf.create_command_file(name, desc, project=is_proj, root=root)
            ui.ok(f"Created custom slash command `/{created.stem}` at {created}")
        except Exception as exc:
            ui.error(f"Could not create workflow command: {_exc_text(exc)}")
        return

    if sub == "fanout":
        body = raw[len("fanout"):].strip()
        if "::" not in body:
            ui.warn("Usage: /workflows fanout <glob-pattern> :: <instruction>")
            return
        glob_pat, _, instr = body.partition("::")
        glob_pat, instr = glob_pat.strip(), instr.strip()
        matches = sorted(
            p.relative_to(root).as_posix()
            for p in Path(root).glob(glob_pat)
            if p.is_file()
        )
        if not matches:
            ui.warn(f"No files matched `{glob_pat}` inside {root}.")
            return
        ui.set_status(f"Running fan-out workflow across {min(len(matches), _wf.MAX_FANOUT_ITEMS)} file(s)…")
        try:
            report = runner.call(_wf.run_fanout(runner.harness, matches, instr), timeout=900)
            ui.info(report["summary"])
        except Exception as exc:
            ui.error(f"Fan-out workflow failed: {_exc_text(exc)}")
        finally:
            ui.set_status(None)
        return

    ui.warn("Usage: /workflows [list | run <name> [args] | new <name> [--project] <desc> | fanout <glob> :: <instruction>]")


def cmd_pr(arg):
    """Run the built-in Pull Request summary workflow (`/pr [base-branch]`)."""
    from swarm import workflows as _wf

    wf = _wf.get_workflow("pr", runner.harness.workspace.root)
    if wf is None:
        ui.error("PR workflow unavailable.")
        return
    base = (arg or "").strip()
    if base:
        from swarm.cli import power_cmds as _pc
        there = not base.startswith("-") and any(_pc._git(runner.harness.workspace.root, "rev-parse", "--verify", "-q", f"{b}^{{commit}}", timeout=5)[0] == 0
                                                 for b in (base, f"origin/{base}"))
        if not there:
            ui.warn(f"There is no branch {base[:80]!r} to compare with. Usage: /pr [base branch]")
            return
    rendered = wf.render(base or "main")
    COMMANDS["/followup"][0](rendered) if busy() else start_task(rendered)


def cmd_autopilot(arg):
    """Guided autonomous pipeline: Spec -> Parallel Swarm -> Verify Subagent -> Optional PoPV Peer Review.

    Usage: /autopilot [--worktree] [--verify-peers] <goal>
    """
    words = arg.split()
    if _strange(_options(words), "--worktree", "--verify-peers", usage="/autopilot [--worktree] [--verify-peers] <goal>"):
        return
    worktree = "--worktree" in words
    verify_peers = "--verify-peers" in words
    goal = " ".join(w for w in words if w not in ("--worktree", "--verify-peers")).strip()
    if not goal:
        ui.warn("Usage: /autopilot [--worktree] [--verify-peers] <goal>")
        return
    runner.checkpoints.create(runner.harness, label=f"autopilot: {goal[:48]}")
    t = runner.hub.board.add_task(f"Autopilot goal: {goal[:72]}", goal, created_by="user")
    ui.info(f"[bold magenta]⚡ Autopilot started[/] (checkpoint saved · board task {t.task_id})")
    guidance = (
        f"AUTOPILOT GOAL: {goal}\n\n"
        "Follow this structured pipeline:\n"
        "1. Call `repo_map` / `task` to understand the codebase quickly and lay out your plan with `write_todos`.\n"
        + ("2. Execute independent coding subtasks in parallel using `swarm_run(..., worktree=True)` and review/merge with `merge_agent`.\n"
           if worktree and runner.swarm else "2. Implement the changes cleanly step by step.\n")
        + "3. Run verification using `task(description='Run tests and report any failures', mode='verify')` until green.\n"
        + ("4. Ask the Swax Network peers for a review if connected.\n" if verify_peers else "")
        + "5. Summarize changed files, verification results, and remaining risks."
    )
    start_task(guidance)


# What each /net verb means at each stage; anything else is a mistake and must not use up the request.
_NET_DECISIONS = {
    "outbound": {"send": {"approved": True}, "approve": {"approved": True}, "decline": {"approved": False}},
    "inbound": {"draft": {"action": "draft"}, "approve": {"action": "draft"},
                "reply": {"action": "manual"}, "decline": {"action": "decline"}},
    "reply": {"approve": {"approved": True}, "send": {"approved": True}, "reply": {"approved": True},
              "decline": {"approved": False}},
    "loan": {"approve": {"approved": True}, "decline": {"approved": False}},
    "greet": {"accept-friend": {"accepted": True}, "approve": {"accepted": True}, "decline": {"accepted": False}},
}


def _net_decide(verb: str, rest: list[str], text: str) -> None:
    files = verb == "draft" and "--files" in rest
    rest = [w for w in rest if w != "--files"] if verb == "draft" else rest
    node = runner.network
    handler = getattr(node.confirm, "fallback", node.confirm) if node is not None else None
    waiting = {it["req_id"]: it["stage"] for it in handler.list_pending()} if hasattr(handler, "list_pending") else {}
    if not rest and verb != "reply":            # the id can be left out when only one request fits
        rest = [rid for rid, stage in waiting.items() if stage != "loan" and verb in _NET_DECISIONS[stage]]
        if len(rest) != 1:
            ui.warn(f"{len(rest)} requests are waiting. Say which: /net {verb} <id>. See /net inbox." if rest
                    else "Nothing is waiting for that. See /net inbox.")
            return
    if not rest:
        ui.warn("Usage: /net reply <id> <answer text>")
        return
    hits = [rid for rid in waiting if rid.startswith(rest[0].strip("[]"))]
    if len(hits) != 1:
        ui.warn(f"No pending Swax Net request {rest[0]!r}. See /net inbox." if not hits
                else f"{rest[0]!r} matches {len(hits)} requests. Type more of the id.")
        return
    req_id, stage = hits[0], waiting[hits[0]]
    decision = _NET_DECISIONS[stage].get(verb)
    if decision is None:
        ui.warn(f"/net {verb} doesn't fit this request. Use: "
                + " | ".join(f"/net {v} {req_id}" for v in _NET_DECISIONS[stage]))
        return
    if verb == "reply" and not text:
        ui.warn(f"Usage: /net reply {req_id} <answer text>")
        return
    who = next((it.get("from") or it.get("to") for it in handler.list_pending() if it["req_id"] == req_id), "")
    if runner.net_decide(req_id, {**decision, "answer": text, "question": text, "files": files}):
        if "decline" == verb:
            ui.ok(f"Declined. Nothing was sent to {who}." if stage == "outbound" else f"Declined the request from {who}.")
        elif stage == "greet":
            ui.ok(f"You and {who} are now friends. Type /chat {who.partition('#')[0]}")
    else:
        ui.warn(f"Request {req_id} has already expired.")


def _show_loans():
    from rich.markup import escape
    from rich.table import Table
    from swarm.net.borrow import LoanBook

    node = runner.network
    book = node.loans if node is not None else LoanBook(None)
    current = runner.borrowing
    if current is not None:
        ui.info(f"Using {runner.harness.model_name}: {current.left:,} of {current.granted:,} tokens left. /borrow stop to go back.")
    else:
        ui.info(f"Using your own model, {runner.harness.model_name}.")
    recent = sorted(book.loans.values(), key=lambda ln: -ln.created)[:12]
    if recent:
        tbl = Table(header_style="bold cyan", box=None, pad_edge=False)
        for col in ("", "who", "tokens used", "requests", "state"):
            tbl.add_column(col)
        for ln in recent:
            hours = max(0.0, (ln.expires - time.time()) / 3600)
            tbl.add_row("lent to" if ln.side == "lent" else "borrowed from", escape(ln.peer), f"{ln.used:,} / {ln.granted:,}",
                        f"{ln.calls_used} / {ln.calls}", escape(ln.problem()) or f"open, {hours:.0f}h left")
        ui.console.print(tbl)
    limit = f"{book.daily_limit:,} tokens a day for each friend" if book.daily_limit else "off"
    ui.info(f"Lending: {limit}. You approve each loan. Change it with /borrow limit <tokens|off>.")


def cmd_borrow(arg):
    from swarm.net.borrow import parse_tokens

    words = arg.split()
    sub = words[0].lower() if words else "status"
    rest = words[1:]
    node = runner.network
    try:
        if sub == "status":
            _show_loans()
            return

        if sub == "stop":
            dropped = node.loans.forget_requests() if node is not None else 0
            loan = runner.borrowing
            if loan is not None and runner.harness.use_own_model():
                ui.ok(f"Back to your own model, {runner.harness.model_name}."
                      + (f" {loan.left:,} borrowed tokens stay available today: /borrow {loan.peer}" if not loan.problem() else ""))
            elif dropped:
                ui.ok("Loan request withdrawn.")
            else:
                ui.info("You aren't borrowing.")
            return

        if node is None or not node.connected:
            ui.warn(node.offline_reason if node is not None else
                    "Borrowing works between friends on the Swax Network. Join first with /net on <handle>.")
            return

        if sub in ("approve", "decline"):
            handler = getattr(node.confirm, "fallback", node.confirm)
            loans = [it["req_id"] for it in handler.list_pending() if it["stage"] == "loan"]
            hits = [r for r in loans if rest and r.startswith(rest[0].strip("[]"))]
            if len(hits) != 1:
                ui.warn(f"Usage: /borrow {sub} <id>" + (" [tokens] [--calls N]" if sub == "approve" else "")
                        + f". Waiting: {', '.join(loans) or 'nothing'}")
                return
            tokens = calls = None
            if sub == "approve":
                more = rest[1:]
                if "--calls" in more:
                    i = more.index("--calls")
                    if i + 1 >= len(more) or not more[i + 1].isdecimal() or not 1 <= int(more[i + 1]) <= 100_000:
                        ui.warn("--calls needs a number of requests, e.g. --calls 50")
                        return
                    calls = int(more[i + 1])
                    del more[i:i + 2]
                if len(more) > 1:
                    ui.warn(f"I don't understand {' '.join(more[1:])!r}. Usage: /borrow approve <id> [tokens] [--calls N]")
                    return
                offer = handler.pending[hits[0]][1]
                tokens = parse_tokens(more[0]) if more else offer.suggested
                if tokens > offer.room:
                    ui.warn(f"Your daily limit leaves {offer.room:,} tokens for {offer.sender}. "
                            "Give less, or raise it with /borrow limit <tokens>.")
                    return
            if not runner.net_decide(hits[0], {"approved": sub == "approve", "tokens": tokens, "calls": calls}):
                ui.warn(f"Request {hits[0]} has already expired.")
            elif sub == "decline":
                ui.ok("Declined.")
            return

        if sub == "limit":
            if rest:
                node.loans.set_limit(0 if rest[0].lower() in ("off", "0", "none") else parse_tokens(rest[0]))
            n = node.loans.daily_limit
            ui.ok(f"Each friend can borrow up to {n:,} tokens a day, if you approve." if n else "Lending is off.")
            return

        if sub == "revoke":
            if not rest:
                ui.warn("Usage: /borrow revoke <@friend>")
                return
            n = runner.call(node.loans.revoke(rest[0]), timeout=20)
            ui.ok(f"Stopped {n} loan(s) to {rest[0]}.") if n else ui.info(f"{rest[0]} has no open loan from you.")
            return

        if not sub.startswith("@") or len(rest) > 1:
            names = ", ".join(a.partition("#")[0] for a in node.friends.friend_addresses()[:5])
            ui.warn("Usage: /borrow @friend [tokens] | status | stop | approve <id> [tokens] | decline <id> | "
                    f"limit <tokens|off> | revoke @friend. Your friends: {names or 'none yet, see /net greet'}")
            return
        tokens = parse_tokens(rest[0]) if rest else None
        if why := runner.borrow_blocked():
            ui.warn(why)
            return
        loan = node.loans.usable(sub)
        if loan is not None and (tokens is None or tokens <= loan.left):
            runner.borrow_use(loan)
            return
        peer = runner.call(node.loans.ask(sub, tokens), timeout=20)
        ui.ok(f"Asked {peer} for {f'{tokens:,} tokens' if tokens else 'tokens (they choose how many)'}.")
        ui.warn(f"If they say yes, swax switches to their model. {peer.partition('#')[0]} will then be able to see this whole "
                "conversation, including code and files your agent reads. /borrow stop cancels.")
    except Exception as exc:
        ui.warn(_exc_text(exc) or "No answer from the network.")


def cmd_chat(arg):
    chat = runner.chat
    name, _, text = arg.partition(" ")
    if not name:
        chat.show_friends()
    elif name.lower() == "off":
        if not chat.close():
            ui.info("You aren't in a chat.")
    elif name.lower() in ("send", "drop"):
        draft = chat.take_draft()
        chat.forget_offer()
        if not draft:
            ui.info("There is no draft for this chat. @me <request> asks your agent for one.")
        elif name.lower() == "send":
            _say(draft)
        else:
            ui.ok("Draft dropped.")
    elif chat.open(name) and text.strip():
        _say(text.strip())


def _say(text):
    future = runner.chat.say(text)
    if future is not None and not ui.INTERACTIVE:       # piped input: one after another
        try:
            future.result(20)
        except Exception:
            pass                                        # the chat reports it


def _net_join(handle, *, relay_url=None, tags=(), role="dev", visibility="private") -> bool:
    """Join, remember how, and say so."""
    from swarm.net import prefs
    if not relay_url and runner.relay is not None:
        relay_url = runner.relay.url
    if not relay_url and not os.environ.get("SWAX_RELAY"):
        relay_url = prefs.load().relay or None
    try:
        first = not prefs.load().auto
        info = runner.net_connect(handle, relay_url=relay_url, tags=list(tags), role=role,
                                  visibility=visibility, remember=True)
        mode = "swax asks you here" if runner.screen else "questions wait on the Network page"
        ui.ok(f"Joined Swax Network as {info['address']} ({role}, visibility={info['visibility']}, {mode}) "
              f"· {info['peers_online']} online")
        if first and prefs.load().auto:
            ui.info("Swax will join by itself from now on. /net off stops that.")
        return True
    except Exception as exc:
        why = _exc_text(exc) or "no answer (timed out)"
        ui.error(f"Could not join Swax Network: {why}")
        if isinstance(exc, (OSError, TimeoutError)):
            ui.info("Is a relay running? /net host starts one in this swax, and `swax --relay` in a second terminal "
                    "(not in this chat) runs one on its own. Also check the address after --relay, and that no firewall blocks the port.")
        return False


def _net_known() -> bool:
    from swarm.net import prefs
    return bool(prefs.load().handle)


def _net_rejoin(relay_url=None) -> bool:
    """Join as we joined last time."""
    from swarm.net import prefs
    p = prefs.load()
    return _net_join(p.handle, relay_url=relay_url, tags=p.tags, role=p.role, visibility=p.visibility)


def _net_host(rest):
    from swarm.net import prefs
    from swarm.net.relay import lan_addresses
    word = rest[0].lower() if rest else ""
    if word == "off":
        remembered = prefs.load().host_port
        prefs.update(host_port=0)
        if runner.net_host_stop():
            ui.ok("Your relay is stopped. Everyone who used it is disconnected.")
        else:
            ui.info("Swax won't start a relay any more." if remembered else "You aren't running a relay.")
        return
    anywhere = word == "anywhere"
    if anywhere:
        word = rest[1].lower() if len(rest) > 1 else ""
    if word and not (word.isdigit() and 0 < int(word) < 65536):
        ui.warn("Usage: /net host [port] | /net host anywhere | /net host off")
        return
    try:
        port = runner.net_host(int(word) if word else prefs.load().host_port or 8765, anywhere)
    except Exception as exc:
        ui.error(f"Your relay didn't start: {_exc_text(exc)}.")
        ui.info("If it is your own relay, just use /net on <name>. Otherwise pick another port, e.g. /net host 9000.")
        return
    if runner.screen:                       # an editor doesn't start a relay by itself, so the terminal shouldn't either
        prefs.update(host_port=port, host_anywhere=anywhere)
    if anywhere:
        ui.ok("Your network is open for friends anywhere who have your invitation. It starts and stops with swax. /net host off ends it.")
        if not runner.door.online:
            ui.warn("The servers that help friends to find this PC don't answer. Is the internet connected?")
        ui.info("iroh's public servers help both PCs to find each other. They see your IP addresses, never your messages.")
        _net_host_next()
        return
    ui.ok(f"Your relay is running on port {port}. It starts and stops with swax. /net host off ends it.")
    where = lan_addresses()
    ui.info(f"People on your network can reach it at ws://{where[0]}:{port}. If Windows Firewall asks, allow private networks."
            if where else "This PC has no network address, so only this PC can reach it.")
    ui.info("It has no password: anyone on your network can join it. They can't read your messages.")
    _net_host_next()


def _net_host_next():
    """After /net host: join the network that runs here now, or say how."""
    from swarm.net.iroh_line import relay_name
    node = runner.network
    if node is not None and node.connected:
        if node.relay_url != runner.relay.url:
            ui.info(f"You are still connected to {relay_name(node.relay_url)}. To move here: /net on {node.identity.handle} --relay {runner.relay.url}")
            return
    elif not _net_known():
        ui.info("Now choose your name: /net on <name>. Then /net invite shows the line to send a friend.")
        return
    elif not _net_rejoin(runner.relay.url):
        return
    ui.info("/net invite shows the line to send a friend.")


def _net_invite():
    from urllib.parse import urlsplit
    from swarm.net.relay import lan_addresses
    node = runner.network
    if node is None or not node.connected:
        ui.warn("Connect first: /net on <name>, or /net host to run the relay here too.")
        return
    if runner.door is not None and node.relay_url == runner.relay.url:
        ui.info("Send this line to your friend, privately. It works from any network while your swax is open:")
        ui.console.print(f"  /net join {runner.door.address} {node.identity.address}", markup=False, soft_wrap=True)
        return
    url = urlsplit(node.relay_url)
    relays = [node.relay_url]
    if url.hostname in ("127.0.0.1", "localhost", "::1"):
        relays = [f"{url.scheme}://{a}:{url.port or 80}" for a in lan_addresses()]
        if not relays:
            ui.warn("The relay is on this PC, and this PC has no network address others could use.")
            return
    ui.info("Send this line to your friend. They paste it into their swax:")
    ui.console.print(f"  /net join {relays[0]} {node.identity.address}", markup=False, soft_wrap=True)
    if len(relays) > 1:
        ui.info(f"If it can't connect, use one of these addresses instead: {', '.join(relays[1:])}")
    if url.hostname != urlsplit(relays[0]).hostname:
        ui.info("This works for a PC on the same network as yours.")


def _net_accept_invite(rest):
    """/net join <relay> <@friend#fingerprint> [--as name]"""
    from swarm.net import prefs
    from swarm.net.node import normalize_relay_url
    handle = prefs.load().handle
    if "--as" in rest:
        i = rest.index("--as")
        handle = rest[i + 1] if i + 1 < len(rest) else ""
        rest = rest[:i] + rest[i + 2:]
    if len(rest) != 2 or not re.fullmatch(r"@[a-z0-9_-]+#[0-9a-f]+", rest[1].lower()):
        ui.warn("Usage: /net join <relay> <@friend#fingerprint> [--as yourname]. Your friend gets this line from /net invite.")
        return
    if not handle:
        ui.warn("Choose your name too: add --as and a name to the end of that line, e.g. --as walid")
        return
    relay_url, friend = normalize_relay_url(rest[0]), rest[1].lower()
    node = runner.network
    if node is None or not node.connected or node.relay_url != relay_url or node.identity.handle != handle.lower().lstrip("@"):
        p = prefs.load()
        if not _net_join(handle, relay_url=relay_url, tags=p.tags, role=p.role, visibility=p.visibility):
            return
        node = runner.network
    if friend == node.identity.address:
        ui.warn("That is your own invitation. Send it to a friend.")
    elif node.friends.is_friend(friend):
        ui.ok(f"You are already friends. Type /chat {runner.chat.short(friend)}")
    else:
        _net_greet(friend, "")


def _net_greet(target, intro):
    def done(f):
        try:
            res = f.result()
        except Exception as exc:
            ui.error(_exc_text(exc) or type(exc).__name__)
            return
        st = res.get("status")
        if res.get("ok") and st == "accepted":
            who = res.get("from", target)
            ui.ok(f"You and {who} are now friends (keys pinned in ~/.swax/friends.json)! Type /chat {runner.chat.short(who)}")
        elif st == "queued_offline":
            ui.info(f"{target} is offline. Your request waits on the relay for up to 24 hours.")
        elif st == "waiting":
            ui.info(f"Friend request to {target}: {res['reason']}")
        else:
            ui.warn(f"Friend request to {target}: {res.get('reason') or st}")
    try:
        _when_done(runner.net_greet(target, intro), done)
        ui.info(f"Friend request sent to {target}. Waiting for them to accept…")
    except Exception as exc:
        ui.error(_exc_text(exc))


PATHS = {"direct": ", directly", "relay": ", through a public iroh server (sealed)"}


def cmd_net(arg):
    from swarm.net.identity import list_shared_skills
    from swarm.net.iroh_line import relay_name

    words = arg.split()
    sub = words[0].lower() if words else "status"
    rest = words[1:]
    parts = arg.split(None, 2)
    text = parts[2].strip() if len(parts) > 2 else ""       # everything after the 2nd word, spacing kept

    if sub == "host":
        _net_host(rest)
        return
    if sub == "invite":
        _net_invite()
        return
    if sub == "join":
        try:
            _net_accept_invite(rest)
        except ValueError as exc:
            ui.warn(_exc_text(exc))
        return

    if sub == "on":
        if not rest and _net_known():
            _net_rejoin()
            return
        if not rest or rest[0].startswith("--"):
            ui.warn("Usage: /net on <handle> [tag1,tag2] [--senior] [--discoverable] [--relay ws://...]")
            return
        handle = rest[0]
        relay_url, tags, role, visibility = None, [], "dev", "private"
        i = 1
        while i < len(rest):
            tok = rest[i]
            if tok == "--senior":
                role = "senior"
            elif tok == "--discoverable":
                visibility = "public"
            elif tok == "--fof":
                visibility = "friends-of-friends"
            elif tok == "--no-popup":
                pass                            # swax opens no windows any more
            elif tok == "--relay":
                if i + 1 >= len(rest) or rest[i + 1].startswith("--"):
                    ui.warn("--relay needs an address, e.g. --relay ws://192.168.1.5:8765")
                    return
                relay_url = rest[i + 1]
                i += 1
            elif tok.startswith("--"):
                ui.warn(f"Unknown option {tok}. See /net --describe.")
                return
            else:
                tags += [t.strip().lower() for t in tok.split(",") if t.strip()]
            i += 1
        _net_join(handle, relay_url=relay_url, tags=tags, role=role, visibility=visibility)
        return

    if sub == "off":
        from swarm.net import prefs
        auto = prefs.load().auto
        if auto:
            prefs.update(auto=False)
        if runner.net_disconnect():
            ui.ok("Disconnected from Swax Network." + (" Swax won't join by itself any more. /net on joins again." if auto else ""))
        else:
            ui.info("Not connected to Swax Network." + (" Swax won't join by itself any more." if auto else ""))
        if runner.relay is not None:
            ui.info("Your relay is still running for others. /net host off stops it.")
        return

    if sub == "skills":
        ui.show_shared_skills(list_shared_skills())
        return

    if sub == "peers":
        tag = rest[0] if rest else ""
        try:
            peers = runner.net_peers(tag)
            node = runner.network
            ui.show_net_peers(node.identity.address, relay_name(node.relay_url), node.status, peers)
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub == "status":
        node = runner.network
        if node is not None and not node.connected:
            ui.warn(node.offline_reason)
            return
        if node is None:
            ui.info("Swax Network: offline. Join with /net on <handle> [tags] [--senior] [--relay ws://...]")
            return
        if rest:
            try:
                runner.net_status(rest[0])
                ui.ok(f"Swax Network status set to {rest[0]}.")
            except Exception as exc:
                ui.error(_exc_text(exc))
            return
        ui.info(f"Swax Network: [green]online[/] as [bold]{node.identity.address}[/] "
                f"({node.role}, status={node.status}, tags={', '.join(node.tags) or 'general'}) -> {relay_name(node.relay_url)}{PATHS.get(node.path, '')}")
        return

    if sub == "ask":
        if len(rest) < 2:
            ui.warn("Usage: /net ask <@handle|?tags> <question>")
            return
        to, question = rest[0], text
        try:
            fut = runner.net_ask(to, question)
            def _done(f):
                try:
                    ui.show_answer(f.result())
                except Exception as exc:
                    ui.error(f"Swax Net ask failed: {_exc_text(exc)}")
            _when_done(fut, _done)
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub in ("send", "approve", "draft", "decline", "reply", "accept-friend"):
        _net_decide(sub, rest, text)
        return

    if sub == "note":
        if len(rest) < 2:
            ui.warn("Usage: /net note <@friend> <text>")
            return
        try:
            res = runner.net_note(rest[0], text)
        except Exception as exc:
            ui.error(_exc_text(exc) or "The relay did not answer.")
            return
        if res.get("delivered"):
            ui.ok(f"Note sent to {rest[0]}.")
        elif res.get("queued"):
            ui.ok(f"{rest[0]} is offline. The note waits on the relay for up to 24 hours.")
        else:
            ui.warn(f"The note was not sent to {rest[0]}: {res.get('reason') or 'their inbox is full'}.")
        return

    if sub == "discover":
        tag = rest[0] if rest else ""
        try:
            peers = runner.net_discover(tag)
            node = runner.network
            ui.show_net_peers(node.identity.address, relay_name(node.relay_url), f"{node.status} · {node.visibility}", peers)
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub in ("discoverable", "visibility"):
        if not rest:
            node = runner.network
            ui.info(f"Current visibility: {node.visibility if node else 'disconnected'} "
                    "(use /net discoverable on|off|fof)")
            return
        val = rest[0].lower()
        vis = {"on": "public", "public": "public", "off": "private", "private": "private",
               "fof": "friends-of-friends", "friends-of-friends": "friends-of-friends"}.get(val)
        if not vis:
            ui.warn("Usage: /net discoverable on | off | fof")
            return
        try:
            runner.net_visibility(vis)
            from swarm.net import prefs
            if prefs.load().auto:
                prefs.update(visibility=vis)
            ui.ok(f"Swax Network visibility set to: {vis}.")
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub == "greet":
        if not rest:
            ui.warn("Usage: /net greet @handle[#fp] [intro message]")
            return
        _net_greet(rest[0], text)
        return

    if sub == "friends":
        node = runner.network
        from swarm.net.social import FriendStore
        store = node.friends if node is not None else FriendStore()
        rows = store.describe()
        if not rows:
            ui.info("No friends yet. Run `/net discover` and `/net greet @handle` to connect.")
            return
        for r in rows:
            ui.info(f"  {r['address']} [{r['role']}] · trust={r['trust_score']} · "
                    f"helped={r['helped_them']}/{r['they_helped_me']} · tags={', '.join(r['tags']) or 'general'}")
        return

    if sub in ("block", "unblock", "unfriend"):
        if not rest:
            ui.warn(f"Usage: /net {sub} <@handle#fingerprint>")
            return
        node = runner.network
        from swarm.net.social import FriendStore
        store = node.friends if node is not None else FriendStore()
        try:
            if sub == "block" and node is not None:
                ui.ok(f"Blocked {runner.call(node.block(rest[0]), timeout=20)}.")
                return
            if sub == "unblock":
                bare = "@" + rest[0].strip().lower().lstrip("@")
                hits = [a for a in store.blocked if a == bare or a.startswith(f"{bare}#")]
                if len(hits) != 1:
                    ui.warn(f"{len(hits) or 'No'} blocked people match {rest[0]}. "
                            f"Blocked: {', '.join(sorted(store.blocked)) or 'nobody'}")
                    return
                store.unblock(hits[0])
                ui.ok(f"Unblocked {hits[0]}.")
                return
            address = store.resolve(rest[0])
            if sub == "block":
                if "#" not in address:
                    ui.warn(f"Can't tell which {address} you mean while offline. Use the full address.")
                    return
                store.block(address)
                ui.ok(f"Blocked {address}.")
            elif store.remove_friend(address):
                if node is not None and node.connected:
                    runner.net_status()
                ui.ok(f"Removed {address} from your friends.")
            else:
                ui.warn(f"{address} is not in your friends list.")
        except Exception as exc:
            ui.error(_exc_text(exc))
        return

    if sub == "council":
        if not rest:
            ui.warn("Usage: /net council [--no-verify] [--friends] [--save] <question>")
            return
        verify = "--no-verify" not in rest
        friends_only = "--friends" in rest
        save_skill = "--save" in rest
        q_words = [w for w in rest if w not in ("--no-verify", "--friends", "--save", "--diverse")]
        question = " ".join(q_words).strip()
        if not question:
            ui.warn("Provide a question for /net council.")
            return
        try:
            fut = runner.net_council(question, verify=verify, friends_only=friends_only, save_skill=save_skill)
        except Exception as exc:
            ui.error(_exc_text(exc))
            return
        ui.info("Several people get the question, answer it" + (" and check the first answer" if verify else "") + ". This can take some minutes.")
        def _done_council(f):
            try:
                res = f.result()
                if not res.get("ok"):
                    ui.warn(res.get("error") or "Council failed.")
                    return
                rcpt = res.get("receipt")
                if rcpt:
                    ui.ok(f"{_COUNCIL[rcpt['quorum_status']]}: {rcpt['approvals']} agree, {rcpt['corrections']} corrected it, "
                          f"{rcpt['disputes']} disagree. Answer of {rcpt['claim']['author']}, receipt {rcpt['receipt_id']}.")
                    ui.show_remote("Answer:", rcpt["final_answer"])
                else:
                    for r in res.get("responses") or []:
                        if r.get("ok"):
                            ui.show_remote(f"{r['peer']}:", r["answer"])
            except Exception as exc:
                ui.error(f"Council error: {_exc_text(exc)}")
        _when_done(fut, _done_council)
        return

    if sub == "verify-receipt" and rest:
        import json as _json
        from swarm.net.social import verify_receipt_offline
        try:
            raw = _json.loads(Path(rest[0]).read_text(encoding="utf-8"))
            ok, info = verify_receipt_offline(raw)
            if ok:
                ui.ok(f"VALID PoPV Receipt {info['receipt_id']} [{info['quorum_status']}] · "
                      f"author={info['author']} · {info['approvals']}✓ {info['corrections']}✎ {info['disputes']}✕")
            else:
                ui.error(f"INVALID PoPV Receipt: {info.get('error')}")
        except Exception as exc:
            ui.error(f"Could not verify receipt: {_exc_text(exc)}")
        return

    if sub == "inbox":
        node = runner.network
        if node is None:
            ui.info("Not connected to Swax Network.")
            return
        try:
            for q in runner.net_inbox():
                if q["kind"] == "greet":
                    continue                    # listed below, with the id needed to accept it
                body = q.get("body")
                said = body.get("text", "") if isinstance(body, dict) else "accepted your friend request"
                ui.show_remote(f"[cyan]{q.get('from')}:[/]", said)
        except Exception as exc:
            ui.warn(_exc_text(exc) or "The relay did not answer.")
        handler = getattr(node.confirm, "fallback", node.confirm)
        items = handler.list_pending() if hasattr(handler, "list_pending") else []
        if not items:
            ui.info("No pending Swax Network confirmations.")
        for it in items:
            verbs = " | ".join(f"/net {v} {it['req_id']}" for v in _NET_DECISIONS[it["stage"]] if v != "approve"
                               or it["stage"] in ("reply", "loan"))
            ui.show_remote(f"{it.get('from') or it.get('to')}:", it.get("question", ""), verbs)
        return

    ui.warn("Usage: /net host | invite | join | on <handle> [--senior] [--discoverable] [--relay URL] | off | status [online|idle-only|dnd] | "
            "peers | discover | discoverable on|off|fof | greet | friends | unfriend | block | unblock | ask | note | "
            "inbox | send | draft | reply | approve | decline | accept-friend | council | verify-receipt | skills")


def _start_docker_and_wait() -> bool:
    from swarm import machine

    ui.set_status("Starting Docker… (this can take a minute or two, Ctrl+C to stop waiting)")
    try:
        problem = machine.start_docker()
        if not problem and not machine.wait_for_docker():
            problem = "Docker is not ready yet. Look at its window, then try again."
    except KeyboardInterrupt:
        problem = "Stopped waiting. Docker goes on starting by itself."
    finally:
        ui.set_status(None)
    if problem:
        ui.warn(problem)
        return False
    runner.sandbox.docker_refused = False
    runner.sandbox.refresh()
    ui.ok("Docker is ready.")
    return True


def cmd_docker(arg):
    """/docker shows whether Docker runs; /docker start starts it and waits."""
    from swarm import machine

    sub = arg.strip().lower()
    if sub not in ("", "status", "start"):
        ui.warn("Usage: /docker [status | start]")
        return
    running, detail = machine.docker_state(timeout=20)
    if sub == "start":
        if running:
            ui.ok(f"Docker is already {detail}.")
        else:
            ui.info(machine.WARNING)
            _start_docker_and_wait()
        return
    ui.ok(f"Docker: {detail}.") if running else ui.info(f"Docker: {detail}." + (
        "" if detail == "not installed" else " Start it with /docker start"))
    sb = runner.sandbox
    ui.info(f"Commands run {'in the image ' + sb.docker_image if sb.in_container else 'on this PC'} (/sandbox to change it).")


def _tip_image(sb) -> None:
    from swarm import machine

    image, why = machine.suggest_image(os.getcwd())
    if image and image != sb.docker_image:
        ui.info(f"For this project {image} fits better ({why}): /sandbox image {image}. The first use downloads it, often over 1 GB.")


def cmd_sandbox(arg):
    words = arg.split()
    sb = runner.sandbox
    if not words:
        ui.show_sandbox(sb.describe())
        return
    sub = words[0].lower()
    if sub == "net" and len(words) >= 2:
        val = words[1].lower()
        if val in ("on", "true", "allow"):
            sb.allow_network = True
            ui.ok("Sandbox network access: enabled.")
        elif val in ("off", "false", "deny", "block"):
            sb.allow_network = False
            if sb.network == "blocked":
                ui.ok("Sandbox network access: blocked (isolated).")
            else:
                ui.warn(f"Off, but the {sb.active_backend} sandbox can't block the network. /sandbox docker can.")
        else:
            ui.warn("Usage: /sandbox net on|off")
        return
    if sub == "image" and len(words) >= 2:
        from swarm.machine import valid_image
        if not valid_image(words[1]):
            ui.warn(f"{words[1]!r} is not an image name. Example: /sandbox image node:22")
            return
        sb.docker_image, sb.image_chosen = words[1].strip(), True
        ui.ok(f"Sandbox Docker/gVisor/Kata image set to: {sb.docker_image}")
        if sb.mode == "auto":
            ui.info("In auto mode, commands now run in this image whenever Docker is running. /sandbox os runs them on this PC.")
        return
    if sub == "net":
        ui.info(f"Sandbox network access: {sb.network}. Change it with /sandbox net on|off")
        return
    if sub == "image":
        ui.info(f"Sandbox image: {sb.docker_image}. Change it with /sandbox image <name>")
        _tip_image(sb)
        return
    if sub == "refresh":
        sb.refresh()
        ui.show_sandbox(sb.describe())
        return
    if sub == "docker" and ui.INTERACTIVE:
        from swarm import machine
        from swarm.cli.picker import Choice, pick
        running, detail = machine.docker_state(timeout=20)
        if not running and detail != "not installed":
            yes = pick("Docker is off. Start it now?", [Choice(True, "Yes, start Docker", machine.WARNING), Choice(False, "No")])
            if not yes or not _start_docker_and_wait():
                ui.info(f"The sandbox stays {sb.mode}.")
                return
    try:
        active = sb.set_mode(sub)
        ui.ok(f"Sandbox mode set to {sb.mode} (active backend: {active}).")
        if sb.in_container:
            _tip_image(sb)
    except Exception as exc:
        ui.error(_exc_text(exc))


def _tokens(text: str) -> list[tuple[str, bool]]:
    """The words of a line, and whether they stood in quotes. Several "words in quotes" are one."""
    return [(phrase or word, bool(phrase)) for phrase, word in re.findall(r'"([^"]*\S[^"]*)"(?!\S)|(\S+)', text)]


def _title(tokens: list[tuple[str, bool]]) -> str:
    """The rest of a line as a title. Quotes around all of it are not a part of it."""
    return tokens[0][0].strip() if len(tokens) == 1 else " ".join(f'"{t}"' if quoted else t for t, quoted in tokens)


def _row(query: str) -> str:
    """A number means that line of the list that was shown last, whatever was filtered out or has changed since."""
    shown = getattr(runner, "shown_sessions", None) or []
    return shown[int(query) - 1] if query.isdigit() and 1 <= int(query) <= len(shown) else query


def _names_a_session(word: str) -> bool:
    """`/sessions fork <id> title` or `/sessions fork title`? IDs and row numbers have digits in them; one that a person chose
    may not, so it has to be there."""
    return any(c.isdigit() for c in word) or runner.sessions.exact(word, root=runner.harness.workspace.root) is not None


def _parse_fork_args(tokens: list[tuple[str, bool]], *, allow_positional_source: bool = False) -> tuple[str, int | None, str]:
    """Parse fork arguments: `[--from <src>] [--at <turn>] [title]`.

    When `allow_positional_source=True` (for `/sessions fork <src> ...`), the first non-flag token is `source`, if it names a session.
    """
    words = [t for t, _ in tokens]
    source = ""
    at_turn: int | None = None
    title_parts: list[tuple[str, bool]] = []
    i = 0
    while i < len(words):
        w = words[i]
        wl = "" if tokens[i][1] else w.lower()           # in quotes: a part of the title
        if wl in ("--at", "-t"):
            if i + 1 >= len(words):
                raise ValueError("`--at` requires a 1-based turn number (e.g. `--at 2`).")
            try:
                at_turn = int(words[i + 1])
            except ValueError as exc:
                raise ValueError(f"Invalid turn number {words[i + 1]!r}: must be an integer >= 1.") from exc
            if at_turn < 1:
                raise ValueError(f"Invalid turn number {at_turn}: must be >= 1.")
            i += 2
            continue
        if wl.startswith("--at="):
            raw_n = w.split("=", 1)[1]
            try:
                at_turn = int(raw_n)
            except ValueError as exc:
                raise ValueError(f"Invalid turn number {raw_n!r}: must be an integer >= 1.") from exc
            if at_turn < 1:
                raise ValueError(f"Invalid turn number {at_turn}: must be >= 1.")
            i += 1
            continue
        if wl in ("--from", "-f"):
            if i + 1 >= len(words):
                raise ValueError("`--from` requires a session ID, index, or title.")
            source = words[i + 1]
            i += 2
            continue
        if wl.startswith("--from="):
            source = w.split("=", 1)[1]
            i += 1
            continue
        if allow_positional_source and not source and not title_parts and _names_a_session(w):
            source = w
        else:
            title_parts.append(tokens[i])
        i += 1
    return source, at_turn, _title(title_parts) if title_parts else ""


def cmd_fork(arg):
    try:
        source, at_turn, title = _parse_fork_args(_tokens(arg), allow_positional_source=False)
        rec = runner.fork_session(_row(source), title=title, at_turn=at_turn)
    except (OSError, ValueError) as exc:
        ui.warn(_exc_text(exc))
        return
    if rec is None:
        return
    origin = f" from {rec.forked_from}" if rec.forked_from else ""
    at_s = f" at turn {rec.fork_turn}" if at_turn is not None else ""
    ui.ok(f"Forked session -> {rec.session_id} · {rec.title} ({rec.turns} turn(s){origin}{at_s})")
    ui.info(f"  [dim]Saved to {rec.path} (original session untouched)[/]")


def cmd_sessions(arg):
    from swarm import paths as _paths

    tokens = _tokens(arg)
    words = [t for t, _ in tokens]
    list_flags = {"list", "--all", "-a", "--archived", "--include-archived", "--pinned", "--tag"}
    if not words or words[0].lower() in list_flags or words[0].lower().startswith("--tag="):
        all_flag = False
        archived_only = False
        include_archived = False
        pinned_only = False
        tag_filter = ""
        i = 0
        while i < len(words):
            wl = words[i].lower()
            if wl == "list":
                i += 1
            elif wl in ("--all", "-a"):
                all_flag = True
                i += 1
            elif wl == "--archived":
                archived_only = True
                i += 1
            elif wl == "--include-archived":
                include_archived = True
                i += 1
            elif wl == "--pinned":
                pinned_only = True
                i += 1
            elif wl == "--tag":
                if i + 1 >= len(words):
                    ui.warn("Usage: /sessions --tag <tag>")
                    return
                tag_filter = words[i + 1]
                i += 2
            elif wl.startswith("--tag="):
                tag_filter = words[i].split("=", 1)[1]
                i += 1
            else:
                ui.warn(f"Unknown /sessions option {words[i]!r}.")
                return
        records = runner.list_sessions(
            all_projects=all_flag,
            include_archived=include_archived,
            archived_only=archived_only,
            tag=tag_filter,
            pinned_only=pinned_only,
        )
        parts = []
        if archived_only:
            parts.append("archived")
        elif include_archived:
            parts.append("incl. archived")
        if pinned_only:
            parts.append("pinned")
        if tag_filter:
            parts.append(f"#{tag_filter.lstrip('#').lower()}")
        ui.show_sessions(
            records,
            active_id=runner.session_id or "",
            all_projects=all_flag,
            home_dir=str(_paths.sessions_root()),
            subtitle=", ".join(parts),
        )
        runner.shown_sessions = [r.session_id for r in records]
        return

    sub = words[0].lower()
    tail = words[1:]
    rest = " ".join(tail).strip()
    if sub in ("fork", "load", "resume") and busy():      # like /fork and /resume: the turn that runs would end in the other chat
        ui.warn(f"/sessions {sub} can't be used while the agent works. Use /stop first.")
        return

    if sub == "search":
        all_flag = False
        include_archived = False
        tag_filter = ""
        q_parts: list[str] = []
        i = 0
        while i < len(tail):
            wl = tail[i].lower()
            if tokens[i + 1][1]:                          # "in quotes": looked for as it is, also when it looks like an option
                q_parts.append(f'"{tail[i]}"')
                i += 1
            elif wl == "--":                              # what follows are words to look for
                q_parts += tail[i + 1:]
                break
            elif wl in ("--all", "-a"):
                all_flag = True
                i += 1
            elif wl in ("--archived", "--include-archived"):
                include_archived = True
                i += 1
            elif wl == "--tag":
                if i + 1 >= len(tail):
                    ui.warn("Usage: /sessions search <query> [--all] [--archived] [--tag <tag>]")
                    return
                tag_filter = tail[i + 1]
                i += 2
            elif wl.startswith("--tag="):
                tag_filter = tail[i].split("=", 1)[1]
                i += 1
            else:
                q_parts.append(tail[i])
                i += 1
        query = " ".join(q_parts).strip()
        if not query:
            ui.warn("Usage: /sessions search <query> [--all] [--archived] [--tag <tag>]")
            return
        skipped: list = []
        try:
            matches = runner.search_sessions(
                query, all_projects=all_flag, include_archived=include_archived, tag=tag_filter, skipped=skipped
            )
        except ValueError as exc:
            ui.warn(_exc_text(exc))
            return
        ui.show_session_search(query, matches, all_projects=all_flag)
        if matches:
            runner.shown_sessions = [m.session.session_id for m in matches]
        if skipped:
            ui.warn(f"Not searched, too big: {', '.join(r.session_id for r in skipped[:5])}{' …' if len(skipped) > 5 else ''}")
        return

    if sub == "fork":
        try:
            source, at_turn, title = _parse_fork_args(tokens[1:], allow_positional_source=True)
            rec = runner.fork_session(_row(source), title=title, at_turn=at_turn)
        except (OSError, ValueError) as exc:
            ui.warn(_exc_text(exc))
            return
        if rec is None:
            return
        origin = f" from {rec.forked_from}" if rec.forked_from else ""
        at_s = f" at turn {rec.fork_turn}" if at_turn is not None else ""
        ui.ok(f"Forked session -> {rec.session_id} · {rec.title} ({rec.turns} turn(s){origin}{at_s})")
        return

    if sub in ("pin", "unpin"):
        if not rest:
            ui.warn(f"Usage: /sessions {sub} <session-id>")
            return
        try:
            rec = runner.pin_session(_row(rest), sub == "pin")
            verb = "Pinned" if sub == "pin" else "Unpinned"
            ui.ok(f"{verb} session {rec.session_id} ({rec.title}).")
        except (OSError, ValueError) as exc:
            ui.warn(_exc_text(exc))
        return

    if sub in ("archive", "unarchive"):
        if not rest:
            ui.warn(f"Usage: /sessions {sub} <session-id>")
            return
        try:
            rec = runner.archive_session(_row(rest), sub == "archive")
            verb = "Archived" if sub == "archive" else "Unarchived"
            ui.ok(f"{verb} session {rec.session_id} ({rec.title}).")
        except (OSError, ValueError) as exc:
            ui.warn(_exc_text(exc))
        return

    if sub in ("tag", "untag"):
        if len(tail) < 2:
            ui.warn(f"Usage: /sessions {sub} <session-id> <tag1> [tag2 ...]")
            return
        target_id, tags_in = _row(tail[0]), tail[1:]
        try:
            rec = runner.tag_session(target_id, tags_in, remove=(sub == "untag"))
            tag_str = " ".join(f"#{t}" for t in rec.tags) if rec.tags else "(none)"
            ui.ok(f"Updated tags for {rec.session_id} ({rec.title}): {tag_str}")
        except (OSError, ValueError) as exc:
            ui.warn(_exc_text(exc))
        return

    if sub in ("title", "rename"):
        if len(tail) < 2:
            ui.warn("Usage: /sessions title <session-id> <new title>")
            return
        target_id, new_title = _row(tail[0]), _title(tokens[2:])
        try:
            rec = runner.retitle_session(target_id, new_title)
            ui.ok(f"Renamed session {rec.session_id} -> {rec.title}")
        except (OSError, ValueError) as exc:
            ui.warn(_exc_text(exc))
        return

    if sub == "save":
        if not runner.harness.history:
            ui.warn("Nothing in conversation history to save yet.")
            return
        rec = runner.save_session(title=_title(tokens[1:]))
        ui.ok(f"Saved session {rec.session_id} ({rec.turns} turn(s)) -> {rec.path}")
        return
    if sub in ("load", "resume"):
        cmd_resume(rest or "latest")
        return
    if sub in ("delete", "rm"):
        if not rest:
            ui.warn("Usage: /sessions delete <session-id>")
            return
        try:
            rec = runner.delete_session(_row(rest))
            ui.ok(f"Deleted session {rec.session_id} ({rec.title}).")
        except OSError as exc:
            ui.warn(_exc_text(exc))
        return
    if sub in ("paths", "home"):
        info = _paths.describe_paths(runner.harness.workspace.root)
        lines = [
            f"Global swax home:    {info['swax_home']}",
            f"Sessions root:       {info['sessions_dir']}",
            f"This project's dir:  {info['project_sessions_dir']}",
            f"Global skills dirs:  {', '.join(info['global_skills'])}",
            f"Project skills dirs: {', '.join(info['project_skills'])}",
            f"Global MCP configs:  {', '.join(info['global_mcp'])}",
            f"Global permissions:  {', '.join(info['global_permissions'])}",
        ]
        ui.info("\n".join(lines))
        return
    ui.warn(
        "Usage: /sessions [--all] [--archived] [--pinned] [--tag <t>] | search <q> | "
        "fork [<id>] [--at N] [title] | pin|unpin|archive|unarchive <id> | tag|untag <id> <t...> | "
        "title <id> <name> | save [title] | resume <id> | delete <id> | paths"
    )


def _pick_session():
    """A searchable picker over this folder's saved sessions (newest first). Returns an id or None."""
    from swarm.sessions import local_time
    from swarm.cli.picker import Choice, pick

    records = runner.list_sessions(all_projects=False)
    if not records:
        ui.info("No saved sessions for this folder yet. Use `/sessions --all` to see other folders.")
        return None
    choices = [Choice(r.session_id, r.title or r.session_id,
                      f"{local_time(r.updated_at)} · {r.turns} turn(s) · {r.model}",
                      status="✓ current" if r.session_id == runner.session_id else "")
               for r in records]
    return pick("Resume a session", choices)


def cmd_resume(arg):
    from swarm import paths as _paths
    from swarm.sessions import last_exchange

    raw = arg.strip()
    if raw.lower() in ("list", "--list", "-l"):
        records = runner.list_sessions(all_projects=False)
        if not records:
            ui.info("No saved sessions for this folder yet. Use `/sessions --all` to check other folders.")
            return
        ui.show_sessions(records, active_id=runner.session_id or "", all_projects=False,
                         home_dir=str(_paths.sessions_root()))
        runner.shown_sessions = [r.session_id for r in records]
        ui.info("[dim]Tip: run `/resume 1` (the first one here), `/resume <number>`, or `/resume <id-prefix>`.[/]")
        return

    target = raw or "latest"
    if not raw and ui.INTERACTIVE:
        target = _pick_session()
        if target is None:
            return
    try:
        rec = runner.resume_session(_row(target))
    except FileNotFoundError as exc:
        ui.warn(_exc_text(exc))
        return
    if rec is None:                         # an editor opens it as a chat of its own
        return
    ui.ok(f"Resumed session {rec.session_id} · {rec.title} ({rec.turns} turn(s), {rec.message_count} messages)")
    u_txt, a_txt = last_exchange(runner.harness.history)
    if u_txt:
        ui.info(f"  [dim]Last prompt:[/] {u_txt}")
    if a_txt:
        ui.info(f"  [dim]Last answer:[/] {a_txt}")
    if runner.harness.ce.todos:
        ui.show_todos(runner.harness.ce.todos.to_dicts())


DELEGATING = "Delegate Mode is on: the lead only reads and coordinates. `/team delegate off` ends that."


def _delegating() -> bool:
    team = getattr(runner.hub, "team", None)
    return team is not None and team.leads_only(runner.name)


def cmd_permissions(arg):
    from swarm.security.permissions import rule_gap, rule_problem

    words = arg.split()
    pm = runner.permissions
    if not words:
        ui.show_permissions(pm.describe())
        if _delegating():
            ui.info(f"{DELEGATING} The mode above is that of its teammates; the rules hold for all.")
        return
    sub = words[0].lower()
    rest = " ".join(words[1:]).strip()
    if sub in ("default", "auto-edit", "plan", "yolo"):
        pm.set_mode(sub)
        ui.ok(f"Permission mode set to {sub}{' for the teammates' if _delegating() else ''}.")
        if _delegating():
            ui.info(DELEGATING)
        if sub == "yolo" and hasattr(runner, "full_access"):
            runner.full_access()
        return
    if sub == "session":
        if not rest:
            ui.info(f"Session execution policy: [bold]{pm.session_policy}[/] "
                    "(change with: /permissions session approved | always-ask | deny | default | reset)")
            return
        try:
            pol = pm.set_session_policy(words[1])
            ui.ok(f"Session execution policy set to `{pol}`.")
        except ValueError as exc:
            ui.warn(_exc_text(exc))
        return
    if sub in ("allow", "deny", "ask") and rest:
        known = [t for source in runner.harness.toolbox.describe() for t in source["tools"]]
        servers = [s["name"] for s in runner.harness.toolbox.mcp.describe()]
        if problem := rule_problem(rest.replace("--save", "").strip(), known, servers):
            ui.warn(f"Not saved: {problem}")
            return
        if sub != "allow" and (note := rule_gap(rest)):
            ui.info(note)
    if sub == "allow" and rest:
        pm.add_allow(rest, persist=True)
        ui.ok(f"Saved allow rule: {rest}")
        return
    if sub == "deny" and rest:
        pm.add_deny(rest, persist=True)
        ui.ok(f"Saved deny rule: {rest}")
        return
    if sub == "ask" and rest:
        persist = "--save" in words[1:]
        rule = " ".join(w for w in words[1:] if w != "--save").strip()
        if rule:
            pm.add_ask(rule, persist=persist)
            ui.ok(f"{'Saved' if persist else 'Session'} always-ask rule: {rule}")
            return
    if sub in ("allow-once", "allow-session", "allow-always", "always-ask", "deny-session", "deny-req") and rest:
        req_id = words[1]
        action = "deny" if sub == "deny-req" else sub.replace("-", "_")
        ok = runner.perm_decide(req_id, action)
        ui.ok(_DECIDED[action]) if ok else ui.warn(f"No pending permission request {req_id!r}.")
        return
    ui.warn("Usage: /permissions [default|auto-edit|plan|yolo | session approved|always-ask|deny|reset | allow|ask|deny <rule>]")


def cmd_guardrails(arg):
    """6-layer AI Guardrails: /guardrails [relaxed|standard|strict|off | audit | test <text> | clear-taint]"""
    from swarm.sessions import local_time
    from swarm.security.guardrails import (
        DLPScanner,
        InjectionScanner,
        StaticCodeSafetyScanner,
        VALID_PROFILES,
    )

    gr = runner.guardrails
    words = arg.split()
    if not words or words[0].lower() == "status":
        ui.show_guardrails(gr.describe())
        return
    sub = words[0].lower()
    rest = " ".join(words[1:]).strip()
    if sub in VALID_PROFILES:
        gr.set_profile(sub)
        ui.ok(f"Guardrail profile set to {sub}.")
        return
    if sub == "clear-taint":
        gr.clear_taint()
        ui.ok("Cleared prompt-injection taint state.")
        return
    if sub == "audit":
        rows = gr.recent_audit(20)
        if not rows:
            ui.info("No guardrail audit entries yet.")
            return
        for r in rows:
            what = r.get("reason") or r.get("secrets") or r.get("patterns") or r.get("risks") or ""
            if not what:                                # the numbers and the tool say it then
                what = ", ".join(f"{k} {r[k]}" for k in ("tool", "repeats", "edited", "by") if r.get(k))
            ui.info(f"  {local_time(r.get('ts', ''))}  [cyan]{r.get('layer')}[/] {r.get('action')}: {what}")
        return
    if sub == "test" and rest:
        sec = DLPScanner.find_secrets(rest)
        inj = InjectionScanner.scan(rest)
        risk = StaticCodeSafetyScanner.scan("sample.py", rest)
        ui.info(f"Guardrail scan:\n  DLP secrets:      {sec or '(none)'}\n"
                f"  Prompt injection: {inj or '(none)'}\n  Code safety:      {risk or '(none)'}")
        return
    ui.warn("Usage: /guardrails [status | relaxed|standard|strict|off | audit | test <text> | clear-taint]")


_DECIDED = {"allow_once": "Allowed once.", "allow_session": "Allowed until swax closes.", "allow_always": "Allowed, and remembered for this project.",
            "always_ask": "Allowed once. swax asks again every time.", "deny_session": "Not allowed until swax closes.", "deny": "Not allowed."}


def _may_run(suite: str, yes: bool, again: str) -> bool:
    """Cases run commands, so a suite that swax didn't bring needs the user's yes (for exactly these cases)."""
    from swarm.evals.runner import allow_suite, unknown_suite
    what = unknown_suite(suite)
    if what and not yes:
        ui.warn(f"{what}. Nothing was run. If you know who wrote it: {again} --trust")
        return False
    if what:
        allow_suite(suite)
    return True


def cmd_eval(arg):
    """Run Eval Harness suites (offline regression, red-team, live multi-model leaderboard, baseline diff)."""
    from swarm.evals.runner import EvalRunner

    words = arg.split()
    yes = "--trust" in words
    words = [w for w in words if w != "--trust"]
    offline = not words or words[0].lower() == "offline" or "--offline" in words
    push_opik = "--opik" in words
    suite = "evals"
    category = ""
    models = None
    baseline = None
    save_baseline = None
    only = None
    limit = None
    trials = 1
    i = 1 if (words and words[0].lower() in ("offline", "run")) else 0
    while i < len(words):
        w = words[i]
        if w in ("--offline", "--opik"):
            i += 1
        elif w == "--suite" and i + 1 < len(words):
            suite = words[i + 1]
            i += 2
        elif w == "--category" and i + 1 < len(words):
            category = words[i + 1]
            i += 2
        elif w in ("--models", "--model") and i + 1 < len(words):
            models = [m.strip() for m in words[i + 1].split(",") if m.strip()]
            i += 2
        elif w == "--only" and i + 1 < len(words):
            only = [c.strip() for c in words[i + 1].split(",") if c.strip()]
            i += 2
        elif w == "--limit" and i + 1 < len(words):
            try:
                limit = int(words[i + 1])
            except ValueError:
                pass
            i += 2
        elif w == "--trials" and i + 1 < len(words):
            try:
                trials = max(1, int(words[i + 1]))
            except ValueError:
                pass
            i += 2
        elif w == "--baseline" and i + 1 < len(words):
            baseline = words[i + 1]
            i += 2
        elif w == "--save-baseline" and i + 1 < len(words):
            save_baseline = words[i + 1]
            i += 2
        elif not w.startswith("--"):
            suite = w
            i += 1
        else:
            i += 1
    from swarm.evals.harbor import is_harbor
    if is_harbor(suite):
        ui.warn("These tasks take minutes each. Run them in a terminal of their own: "
                f"swax --eval --suite {suite} --limit 10{' --offline' if offline else ''}")
        return
    if not models and not offline:
        models = [runner.harness.model]
    try:
        if not _may_run(suite, yes, f"/eval {arg.strip() or 'offline'}"):
            return
        ev = EvalRunner()
        report = runner.call(ev.run_suite(
            suite, models=models, offline=offline, category=category,
            only=only, limit=limit, trials=trials, push_opik=push_opik,
            baseline_path=baseline, save_baseline_path=save_baseline,
        ), timeout=600)
        ui.show_eval_report(report)
    except Exception as exc:
        ui.error(f"Eval error: {_exc_text(exc)}")


def cmd_replay(arg):
    """Flight Recorder & Session Replay: /replay [list [--failed] | inspect <id> | run <id> | export-eval <id> [out]]"""
    from swarm.evals.replay import ReplayStore

    store = ReplayStore()
    words = arg.split()
    if not words or words[0].lower() == "list":
        failed_only = "--failed" in words
        tapes = store.list(failed_only=failed_only)
        if problem := getattr(getattr(runner, "recorder", None), "save_error", ""):
            ui.warn(f"The last turn could not be saved: {problem}")
        if not tapes:
            ui.info("No matching session tapes recorded yet (tapes auto-save in ~/.swax/replays/ after each turn).")
            return
        for t in tapes[:15]:
            # A tool that failed on the way is worth a look, but the turn itself was finished.
            badge = ("[green]✓ ok[/]" if not t.failed else "[yellow]! finished, with a problem[/]" if t.outcome == "done"
                     else "[yellow]‖ paused[/]" if t.outcome == "step_limit" else "[yellow]■ stopped by you[/]" if t.outcome == "stopped" else "[red]✗ fail[/]")
            why = f" · {t.failure_reason[:60]}" if t.failure_reason and t.outcome not in ("step_limit", "stopped") else ""
            ui.info(f"  [bold cyan]{t.tape_id}[/] {badge} · {len(t.steps)} steps · {' '.join(t.prompt.split())[:50]}{why}")
        return
    sub = words[0].lower()
    rest = words[1:]
    try:
        if sub == "inspect":
            info = store.inspect(rest[0] if rest else "latest")
            ui.show_replay_timeline(info)
            return
        if sub == "run":
            target = rest[0] if rest else "latest"
            profile = rest[1] if len(rest) >= 2 else "standard"
            res = runner.call(store.replay_frozen(target, guardrail_profile=profile), timeout=120)
            ui.ok(f"Replay {res['tape_id']} -> status={res['status']} "
                  f"(guardrail_blocks={len(res['guardrail_blocks'])}, tool_errors={len(res['tool_errors'])})")
            return
        if sub == "export-eval":
            target = rest[0] if rest else "latest-failed"
            out = rest[1] if len(rest) >= 2 else None
            path, case = store.export_to_eval(target, out_path=out)
            ui.ok(f"Exported regression eval `{case['id']}` -> {path}")
            return
    except Exception as exc:
        ui.error(f"Replay error: {_exc_text(exc)}")
        return
    ui.warn("Usage: /replay [list [--failed] | inspect <id> | run <id> [profile] | export-eval <id> [out.json]]")


def cmd_mcp(arg):
    words = _split(arg)
    mcp = runner.harness.toolbox.mcp
    if not words or words[0].lower() == "status":
        ui.show_mcp(mcp.describe(), mcp.config_path)
        return
    sub = words[0].lower()
    rest = words[1:]
    try:
        if sub == "add":
            if len(rest) < 2:
                ui.warn("Usage: /mcp add <name> <https://url/mcp | command [args...]>")
                return
            info = runner.mcp_add(rest[0], rest[1:])
            if info["status"] == "connected":
                ui.ok(f"Connected MCP server {info['name']} ({len(info['tools'])} tool(s)).")
            else:
                ui.warn(f"Added MCP server {info['name']}, currently offline: {info['error']}")
            return
        if sub == "remove":
            if not rest:
                ui.warn("Usage: /mcp remove <name>")
                return
            ok = runner.mcp_remove(rest[0])
            ui.ok(f"Removed MCP server {rest[0]}.") if ok else ui.warn(f"No MCP server named {rest[0]!r}.")
            return
        if sub == "reconnect":
            if not rest:
                ui.warn("Usage: /mcp reconnect <name>")
                return
            info = runner.mcp_reconnect(rest[0])
            if info["status"] == "connected":
                ui.ok(f"Reconnected MCP server {info['name']} ({len(info['tools'])} tool(s)).")
            else:
                ui.error(f"Reconnect failed for {info['name']}: {info['error']}")
            return
        if sub == "reload":
            servers = runner.mcp_reload()
            ui.ok(f"Reloaded MCP config ({len(servers)} server(s)).")
            ui.show_mcp(servers, mcp.config_path)
            return
    except Exception as exc:
        ui.error(f"MCP error: {_exc_text(exc) or 'no answer in time. It goes on trying; /mcp shows how it is'}")
        return
    ui.warn("Usage: /mcp [status | add <name> <url|cmd...> | reconnect <name> | remove <name> | reload]")


def cmd_subagent(arg):
    words = arg.split()
    keep, mode, model_spec = False, "explore", None
    agent_name, resume_id, isolation = None, None, None
    prompt_words: list[str] = []
    i = 0
    while i < len(words):
        w = words[i]
        if w == "--list":
            from swarm.context import agents_def as _agents_def
            found = _agents_def.discover_agents(runner.harness.workspace.root)
            lines = ["[bold]Available subagents:[/]"]
            for name in sorted(found):
                a = found[name]
                lines.append(f"  • [bold]{a.name}[/] [dim]({a.source})[/] — {(a.description or '').splitlines()[0][:90]}")
            resumable = getattr(runner.harness, "_subagent_sessions", {})
            if resumable:
                lines.append("\n[bold]Resumable subagent sessions:[/]")
                for sid, meta in resumable.items():
                    wt = f" · worktree={meta['worktree_branch']}" if meta.get("worktree_branch") else ""
                    lines.append(f"  • [bold]{sid}[/] [dim]({meta.get('agent_name') or meta.get('mode')}, {len(meta.get('history') or [])} msgs{wt})[/]")
            ui.info("\n".join(lines))
            return
        if w == "--keep":
            keep = True
        elif w == "--verify":
            mode = "verify"
        elif w == "--plan":
            mode = "plan"
        elif w == "--worktree":
            isolation = "worktree"
        elif w == "--agent" and i + 1 < len(words):
            agent_name = words[i + 1]
            i += 1
        elif w == "--resume" and i + 1 < len(words):
            resume_id = words[i + 1]
            i += 1
        elif w == "--model" and i + 1 < len(words):
            model_spec = words[i + 1]
            i += 1
        else:
            prompt_words.append(w)
        i += 1
    question = " ".join(prompt_words).strip()
    if not question:
        ui.warn("Usage: /subagent [--agent <name>] [--resume <sub-id>] [--worktree] [--plan|--verify] [--keep] [--model <spec>] <question>  |  /subagent --list")
        return
    if model_spec and (problem := _check_model_spec(model_spec)):
        ui.warn(problem)
        return
    model_spec = _parse_choice(model_spec) if model_spec else model_spec
    label = agent_name or mode
    ui.set_status(f"Subagent ({label}) working…")
    try:
        res = runner.run_subagent(
            question, mode=mode, agent=agent_name, resume=resume_id,
            isolation=isolation, model=model_spec, keep=keep,
        )
        ui.show_subagent_report(res.sub_id, res.agent_name or res.mode, res.model_name, res.steps, res.seconds,
                                res.report, partial=res.partial, kept=keep)
        if res.worktree_branch:
            ui.info(f"Subagent modified files in worktree branch [bold]{res.worktree_branch}[/] ({res.worktree_path}).")
    except Exception as exc:
        ui.error(f"Subagent failed: {_exc_text(exc)}")
    finally:
        ui.set_status(None)


def cmd_todos(_):
    ui.show_todos(runner.ce.todos.to_dicts())


def cmd_verbose(arg):
    word = arg.strip().lower()
    if word not in ("", "on", "off"):
        ui.warn("Usage: /verbose [on | off]")
        return
    runner.verbose = word == "on" if word else not runner.verbose
    ui.info(f"Full tool output: [bold]{'on' if runner.verbose else 'off'}[/]")


def cmd_clear(_):
    runner.send("clear")
    runner.session_id = None
    scratch.clear_plan()         # the plan belonged to the conversation; saved outputs stay
    ui.clear_screen()
    show_banner()
    ui.ok("Conversation cleared (new session started).")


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


def cmd_context(arg):
    from swarm import catalog, costs
    from swarm.context import size
    h = runner.harness
    if word := arg.strip():
        try:
            limit = size.understood(word.removeprefix("limit").strip() or word)
        except ValueError as exc:
            ui.warn(_exc_text(exc))
            return
        size.choose(h.model_name, limit)
    h._refit()
    window, limit, rates = catalog.window(h.model_name), size.chosen(h.model_name), costs.pricing_for(h.model_name)
    ce, history = runner.ce, h.so_far()
    if word:
        ui.ok(f"{h.model_name} now remembers up to {ce.budget:,} tokens" + (", all that it can take." if not limit else "."))
        return
    tokens = ce.tokens(history)
    ui.info((f"{h.model_name} takes {window:,} tokens at once. " if window else f"Nobody says how much {h.model_name} takes. ")
            + f"The chat may use {ce.budget:,}" + (", the rest is room for the answer." if window and not limit and ce.budget < window else "."))
    if rates and rates[0] and ce.budget > 64_000:
        ui.info(f"A full chat costs about ${ce.budget * rates[0] / 1e6:.2f} at every step, less with the prompt cache. /context 200k keeps it smaller.")
    ui.show_context(ce.breakdown(history), ce.budget, ce.trim_at, ce.summarize_at,
                    ce.meter.last_input_tokens, len(history), ce.live_block(ce.usage_line(tokens)))


def cmd_scratch(arg):
    if arg.strip() == "clear-plan":
        ui.ok("plan.md removed") if scratch.clear_plan() else ui.info("There is no plan.md")
        return
    if arg.strip():
        ui.warn("Usage: /scratch [clear-plan]")
        return
    ui.show_scratch(scratch.rel(scratch.session_dir()), scratch.files(), scratch.plan_top())


def cmd_bench(_):
    from swarm import bench as _bench
    report = _bench.run_benchmark(runner.harness.workspace.root if runner else None)
    _bench.print_benchmark(report, console=ui.console)


def cmd_update(arg):
    from swarm import updater as _updater

    words = arg.split()
    check_only = False
    method = "auto"
    i = 0
    while i < len(words):
        w = words[i].lower()
        if w in ("--check", "check", "-c"):
            check_only = True
        elif w == "--method" and i + 1 < len(words):
            method = words[i + 1].lower()
            i += 1
        elif w in ("git", "uv", "pipx", "npm", "pip"):
            method = w
        else:
            ui.warn(f"Unknown /update option {words[i]!r}. Usage: /update [--check] [--method git|uv|pipx|npm|pip]")
            return
        i += 1
    if method not in _updater.VALID_METHODS:
        ui.warn(f"Unknown update method {method!r}. Use one of: {', '.join(_updater.VALID_METHODS)}")
        return
    ui.set_status("Checking for updates…" if check_only else "Updating swax…")
    try:
        res = _updater.run_update(method=method, check_only=check_only)
        _updater.print_update_result(res, console=ui.console)
    finally:
        ui.set_status(None)


def cmd_init(arg):
    from swarm.cli import power_cmds as _pc

    if arg not in ("", "--force", "-f"):
        ui.warn(f"/init does not know {ui.escape(arg[:60])}. Usage: /init [--force]")
        return
    force = bool(arg)
    res = _pc.generate_swax_md(runner.harness.workspace.root, force=force)
    if res["ok"]:
        ui.ok(f"{res['message']} -> {res['path']}")
        if res.get("copy"):
            ui.info(f"What was in it is kept in {ui.escape(res['copy'])}")
        ui.info("[dim]swax automatically loads SWAX.md into every session and subagent.[/]")
    else:
        ui.warn(res["message"])


def cmd_doctor(arg):
    from rich.markup import escape
    from rich.panel import Panel
    from rich.table import Table
    from swarm.cli import power_cmds as _pc

    if arg:
        ui.warn(f"/doctor does not know {ui.escape(arg[:60])}. Usage: /doctor")
        return
    checks = _pc.run_doctor(runner)
    narrow = ui.console.width < 100
    tbl = Table(show_header=not narrow, header_style="bold cyan", box=None, pad_edge=False)
    if narrow:
        tbl.add_column(no_wrap=True)
        tbl.add_column(overflow="fold")
    else:
        tbl.add_column("Check", style="bold", no_wrap=True)
        tbl.add_column("Status", no_wrap=True)
        tbl.add_column("Details", overflow="fold", ratio=3)
        tbl.add_column("Fix / Tip", style="dim", overflow="fold", ratio=2)
    badges = {"ok": "[green]✓ ok[/]", "warn": "[yellow]! warn[/]", "fail": "[red]✗ fail[/]", "info": "[cyan]· info[/]"}
    for c in checks:
        badge, detail, fix = badges.get(c["status"], c["status"]), escape(c["detail"]), escape(c["fix"])
        if narrow:
            tbl.add_row(badge, f"[bold]{c['check']}[/]\n{detail}" + (f"\n[dim]→ {fix}[/]" if fix else ""))
        else:
            tbl.add_row(c["check"], badge, detail, fix)
    ui.console.print(Panel(tbl, title="🩺 swax doctor", border_style="bright_cyan"))
    look = [c["check"] for c in checks if c["status"] in ("fail", "warn")]
    if look:
        ui.warn(f"{len(look)} to look at: {', '.join(look)}")
    else:
        ui.ok("Nothing to look at: swax has what it needs.")


DIFF_LINES = 180


def cmd_diff(arg):
    from rich.markup import escape
    from rich.panel import Panel
    from rich.syntax import Syntax
    from swarm.cli import power_cmds as _pc

    words = _split(arg)
    end = words.index("--") if "--" in words else len(words)
    if unknown := [w for w in words[:end] if w.startswith("-") and w not in ("--staged", "--cached", "--stat")]:
        ui.warn(f"/diff does not know {ui.escape(unknown[0])}. Usage: /diff [--staged] [--stat] [<file or commit> ...]")
        return
    staged = "--staged" in words[:end] or "--cached" in words[:end]
    stat = "--stat" in words[:end]
    targets = [w for w in words[:end] if not w.startswith("-")] + words[end:]
    res = _pc.get_git_diff(runner.harness.workspace.root, staged=staged, stat=stat, target=targets, width=min(ui.console.width - 6, 160))
    if not res["ok"]:
        ui.warn(ui.escape(res["message"]))
        return
    named = " ".join(w for w in targets if w != "--")
    status = res["status"].splitlines()
    if not res["diff"] and not status:
        ui.info(f"git ignores {ui.escape(named)}, so there is nothing to compare." if res["ignored"] else f"No changes in {ui.escape(named)}." if named else "Nothing is staged." if staged else "Working tree is clean (no uncommitted changes).")
        return
    if status and not named:
        ui.info(f"[bold cyan]Git status:[/]\n{escape(_pc.seen(res['status']))}")
    if res["diff"]:
        lines = _pc.seen(res["diff"]).split("\n")
        if len(lines) > DIFF_LINES:
            left = len(lines) - DIFF_LINES
            lines[DIFF_LINES:] = [f"... {left:,} more lines: name one file, or add --stat for a short list"]
        ui.console.print(Panel(Syntax("\n".join(lines), "diff", theme="ansi_dark", word_wrap=True),
                               title=f"± git diff{' --staged' if staged else ''}{' --stat' if stat else ''}",
                               border_style="cyan"))
        if res["more"]:
            ui.info(f"{res['more']:,} more new files are not shown.")
    elif staged:
        ui.info("Nothing is staged." if not named else f"Nothing is staged in {ui.escape(named)}.")
    elif any(line[0] not in " ?" for line in status):
        ui.info("The changes are staged: /diff --staged shows them.")
    elif any(not line.startswith("??") for line in status):
        ui.info("The text is the same: only the line ends (CRLF or LF) or the rights of the file differ, and git does not count that here.")
    if not named and not staged and any(line.startswith("??") for line in status):
        ui.info("[dim]?? is a new file, which git diff leaves out: /diff <file> shows it.[/]")


def cmd_review(arg):
    from swarm.cli import power_cmds as _pc

    words = _split(arg)
    end = words.index("--") if "--" in words else len(words)
    if unknown := [w for w in words[:end] if w.startswith("-") and w not in ("--staged", "--cached")]:
        ui.warn(f"/review does not know {ui.escape(unknown[0])}. Usage: /review [--staged | <branch or commit>] [<file> ...]")
        return
    staged = "--staged" in words[:end] or "--cached" in words[:end]
    res = _pc.review_of(runner.harness.workspace.root, [w for w in words[:end] if not w.startswith("-")] + words[end:],
                        staged=staged, redact=runner.guardrails.config.dlp_redact_outputs)
    if not res["prompt"]:
        ui.warn(ui.escape(res["error"]))
        return
    ui.ok(f"Starting senior code review of the {ui.escape(res['label'])}: {res['notes'][0]}")
    for note in res["notes"][1:]:
        ui.info(ui.escape(note))
    start_task(res["prompt"])


def cmd_plan(arg):
    goal = arg.strip()
    pm = runner.permissions
    before = getattr(runner, "mode_before_plan", "default")
    if _delegating() and goal.lower() in ("", "on", "off"):         # the mode is the one of the teammates now
        ui.info(DELEGATING)
        return
    if goal.lower() in ("on", "off"):                     # the word is not a goal
        if (goal.lower() == "on") == (pm.mode == "plan"):
            ui.ok("Plan Mode is on already." if pm.mode == "plan" else f"Plan Mode is off already (permissions: `{pm.mode}`).")
            return
        goal = ""
    if goal:
        if pm.mode != "plan" and not _delegating():
            runner.mode_before_plan = pm.mode
            pm.set_mode("plan")
        ui.ok("Plan Mode ON (read-only) — designing plan without modifying files.")
        start_task(
            "Enter Plan Mode (read-only). Analyze the codebase and produce a crisp, step-by-step "
            f"implementation plan with exact file paths, risks, and test strategy for:\n\n{goal}"
        )
        return
    if pm.mode == "plan":
        restore = before if before != "plan" else "default"
        pm.set_mode(restore)
        ui.ok(f"Plan Mode OFF -> permissions restored to `{restore}`.")
    else:
        runner.mode_before_plan = pm.mode
        pm.set_mode("plan")
        ui.ok(f"Plan Mode ON (read-only). Run `/plan` again to restore `{runner.mode_before_plan}`.")


def cmd_cost(_):
    from rich.panel import Panel
    from rich.table import Table
    from swarm.cli import power_cmds as _pc

    c = _pc.cost_summary(runner)
    tbl = Table(show_header=False, box=None, pad_edge=False)
    tbl.add_column("Metric", style="bold cyan")
    tbl.add_column("Value")
    rates = "price unknown" if c["input_rate_per_m"] is None else f"${c['input_rate_per_m']:.2f} in / ${c['output_rate_per_m']:.2f} out per 1M"
    tbl.add_row("Model", f"{c['model']}  ({rates})")
    tbl.add_row("Model calls / history", f"{c['calls']} calls · {len(runner.harness.so_far())} messages in history")
    tbl.add_row("Tokens", f"in={c['prompt_tokens']:,} · out={c['completion_tokens']:,} · cached={c['cached_tokens']:,} · reasoning={c['reasoning_tokens']:,}")
    tbl.add_row("Estimated spend", f"[bold green]{c['spend']}[/]")
    tbl.add_row("Prompt-cache savings", f"[green]${c['cache_saved_usd']:.4f}[/]")
    pct = (100.0 * c["context_tokens"] / max(1, c["context_budget"]))
    tbl.add_row("Context window", f"{c['context_tokens']:,} / {c['context_budget']:,} ({pct:.1f}%)")
    ui.console.print(Panel(tbl, title="💰 Session Cost & Token Economics", border_style="green"))


def cmd_export(arg):
    from swarm.cli import power_cmds as _pc

    words = _split(arg)
    if _strange(words, "--json", usage="/export [--json] [filename]"):
        return
    if not runner.harness.history:
        ui.warn("Nothing in conversation history to export yet.")
        return
    as_json = "--json" in words
    paths = [w for w in words if not w.startswith("-")]
    out_arg = paths[0] if paths else None
    try:
        out_path = _pc.export_conversation(runner.harness, out_arg, as_json=as_json)
    except ValueError as exc:
        ui.warn(_exc_text(exc))
        return
    ui.ok(f"Exported conversation ({len(runner.harness.history)} messages) -> {out_path}")


def cmd_status(arg):
    from rich.markup import escape
    from rich.panel import Panel
    from rich.table import Table
    from swarm.cli import power_cmds as _pc

    if arg:
        ui.warn(f"/status does not know {ui.escape(arg[:60])}. Usage: /status")
        return
    tbl = Table(show_header=False, box=None, pad_edge=False)
    tbl.add_column("Field", style="bold cyan")
    tbl.add_column("Value", overflow="fold")
    for name, value in _pc.status_rows(runner, {k: len(_queued(k)) for k in ("steer", "btw", "followup")}, delegating=_delegating()):
        tbl.add_row(name, escape(value))
    ui.console.print(Panel(tbl, title="🧭 swax Session Status", border_style="bright_magenta"))


def cmd_opik(arg):
    from swarm.evals.opik_bridge import OpikClient
    from swarm.evals.runner import EvalRunner

    words = arg.split()
    sub = words[0].lower() if words else "status"
    rest = words[1:]

    if sub == "status":
        url = runner.opik_tracer.client.base_url if runner.opik_tracer else None
        client, ping = OpikClient.auto_detect(url, runner.opik_tracer.client.project if runner.opik_tracer else None)
        tracing = bool(runner.opik_tracer and runner.opik_tracer.enabled)
        if ping.get("ok"):
            ui.ok(f"Opik connected -> {ping['url']}  (UI: {ping['ui_url']} · workspace={ping['workspace']} · project={ping['project']})")
            ui.info(f"  Live tracing: [bold]{'ON' if tracing else 'OFF'}[/]  (use `/opik on`, `/opik sync-evals`, `/opik pull-failures`)")
        else:
            ui.warn(f"Opik not reachable at {client.base_url}. Looked at: {', '.join(ping['tried'])}")
            ui.info("  Start Opik in Docker Desktop (usually http://localhost:5173) or set `OPIK_URL_OVERRIDE`.")
        return

    if sub == "on":
        url = rest.pop(0) if rest and "://" in rest[0] else None
        res = runner.opik_start(url, " ".join(rest) or None)
        if res.get("ok"):
            ui.ok(f"Live Opik tracing ON -> {res['url']} (project={res['project']}). View at {res['ui_url']}")
        else:
            ui.warn(f"Could not connect to Opik at {res.get('url')}: {res.get('error')}")
        return

    if sub == "off":
        ui.ok("Live Opik tracing stopped.") if runner.opik_stop() else ui.info("Opik tracing is already off.")
        return

    if sub in ("sync-evals", "sync", "eval"):
        names = [w for w in rest if w != "--trust"]
        suite = names[0] if names else "evals"
        try:
            if not _may_run(suite, "--trust" in rest, f"/opik {arg.strip()}"):
                return
        except Exception as exc:
            ui.error(f"Eval error: {_exc_text(exc)}")
            return
        ui.set_status(f"Running offline evals ({suite}) and syncing to Opik…")
        try:
            ev = EvalRunner()
            url = runner.opik_tracer.client.base_url if runner.opik_tracer else None
            report = runner.call(ev.run_suite(suite, offline=True, push_opik=True, opik_url=url), timeout=180)
            ui.show_eval_report(report)
            op = report.get("opik") or {}
            if op.get("ok"):
                ui.ok(f"Synced to Opik -> dataset `{op['dataset']}`, experiment `{op['experiment']}` "
                      f"({op['traces_logged']}/{op['total_cases']} traces) · {op['url']}")
            else:
                ui.warn(f"Eval finished locally, but Opik sync failed: {op.get('error')}")
        except Exception as exc:
            ui.error(f"Opik eval sync failed: {_exc_text(exc)}")
        finally:
            ui.set_status(None)
        return

    if sub in ("pull-failures", "pull", "regressions"):
        out_file = rest[0] if rest else "evals/opik_regressions.json"
        url = runner.opik_tracer.client.base_url if runner.opik_tracer else None
        client, ping = OpikClient.auto_detect(url)
        if not ping.get("ok"):
            ui.warn(f"Opik not reachable: {ping.get('error')}")
            return
        res = client.pull_failures_to_evals(out_file)
        if res.get("ok"):
            ui.ok(f"Pulled {res['count']} failing trace(s) from Opik -> {res['path']}")
            if res["count"] > 0:
                ui.info(f"  Run `/eval run {res['path']}` or `swax --eval --suite {res['path']} --opik` to reproduce & fix.")
        else:
            ui.error(f"Failed to pull Opik traces: {res.get('error')}")
        return

    ui.warn("Usage: /opik [status | on [url] [project] | off | sync-evals [suite] | pull-failures [out.json]]")


def cmd_exit(_):
    raise SystemExit


FIND_WORDS = {"status", "setup", "stop", "on", "off", "add", "forget"}


def cmd_find(arg):
    """Search by meaning: text, code, chats, pictures, sound and video in one space (swarm/meaning)."""
    from swarm.meaning import client, setup
    words, arg = _split(arg), arg.strip()
    sub, rest = (words[0].lower(), words[1:]) if words else ("status", [])
    download, root = setup.download, runner.harness.workspace.root
    if sub not in FIND_WORDS or (rest and sub not in ("setup", "add")):             # "/find off by one errors" is a question
        sub, rest = "", words
    try:
        if sub == "setup":
            if setup.installed() and not rest:
                setup.remember(search_on=True)
                client.look_again()
                ui.ok(f"The search is ready, in {setup.home()}.")
                return
            here = contextvars.copy_context()
            done = lambda: None if download.running else (client.look_again(), ui.warn(download.problem) if download.problem else
                           ui.ok("Search by meaning is ready. Try /find <what you are looking for>."))
            download.start(" ".join(rest), lambda: here.copy().run(done))
            ui.info("Downloading Google's EmbeddingGemma 2 in the background, about 600 MB in all. You can go on working; /find shows how far it is.")
        elif sub == "status":
            if download.running:
                ui.info(f"{download.text} ({download.part:.0%}). /find stop pauses it.")
            elif not setup.installed():
                ui.info("Search by meaning finds code, texts, earlier chats, pictures, sound and video by what they are about, on this computer. "
                        "It is optional: /find setup downloads it (about 600 MB), /find setup <folder> puts it on another drive.")
            elif not setup.on():
                ui.info("Search by meaning is off. /find on turns it on.")
            else:
                now = client.state(root)
                have = ", ".join(f"{n} {client.NAMES[k].lower()}" for k, n in now["files"].items()) or "nothing read yet: the first search does that"
                ui.info(f"Search by meaning is on, in {setup.home()}. This project: {have}. {client.waiting(now)}")
                for name, problem in now["problems"]:
                    ui.warn(f"{name}: {problem}")
        elif sub == "stop":
            download.stop()
            ui.info("Paused. /find setup goes on from there.")
        elif sub in ("on", "off"):
            if sub == "on" and not setup.installed():
                ui.warn("It is not downloaded yet: /find setup")
                return
            setup.remember(search_on=sub == "on")
            client.look_again()
            if sub == "off":
                client.program.close()
            ui.ok(f"Search by meaning is {sub}.")
        elif sub == "forget":
            client.forget(root)
            ui.ok("The index of this project and the copies of what you added are deleted. Your project is as it was.")
        elif not setup.on():
            ui.warn("Search by meaning is not ready. /find shows why.")
        elif sub == "add":
            path = Path(" ".join(rest).removeprefix("@")).expanduser()
            got = client.add(root, path if path.is_absolute() else root / path)
            ui.ok(f"Added {got['name']}. Find things like it with /find @{got['path']}")
        else:
            ui.set_status("Searching…")
            as_file = arg.removeprefix("@").strip('"') if arg.startswith("@") else ""
            ui.console.print(client.as_text(client.search(root, "" if as_file else arg, as_file, limit=5), lines=6), markup=False, highlight=False)
    except (client.SearchError, setup.SetupError, OSError) as exc:
        ui.warn(_exc_text(exc))
    finally:
        ui.set_status(None)


def offer_search() -> None:
    """Asked once, when swax is used for the first time: the model is large, so nothing is downloaded without a yes."""
    from swarm import auth
    from swarm.cli.picker import Choice, pick
    from swarm.meaning import setup
    if setup.wanted():
        cmd_find("setup")                                           # goes on where it was when swax was closed
        return
    if auth.load_config().get("search_offered") or setup.installed():
        return
    try:
        yes = pick("Do you want to download Google's EmbeddingGemma 2?",
                   [Choice(False, "Not now", "you can do it later with /find setup"),
                    Choice(True, "Yes, download it", f"about 600 MB, to {setup.home()} ({setup.free() / 1e9:.0f} GB free)")],
                   hint="swax can then find code, chats, pictures, voice and video by meaning. It runs on this computer")
    except Exception:
        return
    setup.remember(search_offered=True)
    if yes:
        cmd_find("setup")


COMMANDS = {
    "/help":     (cmd_help,     "Show this list, or all about one command: /help [command]",                                          ANY),
    "/init":     (cmd_init,     "Scan repo & generate SWAX.md project guide: /init [--force]", IDLE),
    "/doctor":   (cmd_doctor,   "Health check: model key, settings files, git, disk, sandbox & MCP, with a tip for each problem", ANY),
    "/status":   (cmd_status,   "Unified session HUD (model, session, git, sandbox, cost)",  ANY),
    "/diff":     (cmd_diff,     "Show syntax-highlighted git diff: /diff [--staged|--stat|FILE]", ANY),
    "/review":   (cmd_review,   "Senior code review on diff: /review [--staged | <base>] [<file>]",   IDLE),
    "/plan":     (cmd_plan,     "Toggle read-only Plan Mode: /plan [on | off], or /plan <goal> to plan now",   IDLE),
    "/cost":     (cmd_cost,     "Tokens, USD spend, cache savings and model rates (also /usage)", ANY),
    "/export":   (cmd_export,   "Export chat transcript: /export [--json] [filename]",       ANY),
    "/steer":    (cmd_steer,    "Change course now; skips tools not yet run: /steer <msg>", BUSY),
    "/btw":      (cmd_btw,      "Add info without interrupting: /btw <msg>",               BUSY),
    "/followup": (cmd_followup, "Run after the final answer: /followup <msg>",             ANY),
    "/pending":  (cmd_pending,  "Show queued steer, btw and follow-up messages",           ANY),
    "/stop":     (cmd_stop,     "Stop the running task (or Ctrl+C)",                       BUSY),
    "/model":    (cmd_model,    "The model in use, or switch: /model [<provider>/<id> | default]", ANY),
    "/effort":   (cmd_effort,   "How hard the model thinks: /effort [off | low | medium | high | ... | default]", ANY),
    "/list":     (cmd_list,     "Choose a model: /list [free | paid | plan | local | connected | <provider>]", ANY),
    "/provider": (cmd_provider, "Providers and keys: /provider [connect | list | test | refresh | usage | disconnect ...]", ANY),
    "/find":     (cmd_find,     "Search by meaning: /find <words | @file> | setup [folder] | add <file> | on | off | forget", ANY),
    "/lsp":      (cmd_lsp,      "Language servers that lay out and check what swax writes: /lsp [all | install <name>]", IDLE),
    "/skills":   (cmd_skills,   "Show, search, audit, scaffold, add or toggle skills: /skills [words | audit | new | add | on | off]", ANY),
    "/tools":    (cmd_tools,    "Local tools and MCP servers (.agent/mcp.json)",           ANY),
    "/compact":  (cmd_compact,  "Shrink the history now: /compact [what to focus on]",     ANY),
    "/context":  (cmd_context,  "What fills the context window. /context 200k: use less of it",      ANY),
    "/autopilot":    (cmd_autopilot,   "Guided pipeline: /autopilot [--worktree] [--verify-peers] <goal>", IDLE),
    "/workflows":    (cmd_workflows,   "Workflow recipes, custom /commands & parallel fan-out: /workflows [list|run|new|fanout]", ANY),
    "/pr":           (cmd_pr,          "Draft a structured Pull Request summary from branch diff: /pr [base]", IDLE),
    "/swarm":        (cmd_swarm,       "Parallel fan-out: /swarm [--worktree] [--model M] <task1> | <task2> | ...", ANY),
    "/team":         (cmd_team,        "Agent Teams: /team [create|spawn|task|broadcast|mail|delegate|approve|reject|shutdown|cleanup]", ANY),
    "/merge":        (cmd_merge,       "Preview or merge a worker worktree: /merge <agent> [--diff|--squash|--keep]", IDLE),
    "/board":        (cmd_board,       "Shared Swarm Blackboard: /board [add <title> | post <topic> <note> | clear]", ANY),
    "/rewind":       (cmd_rewind,      "Time-travel checkpoints: /rewind [id | list | diff <id> | save [label]]", IDLE),
    "/memory":       (cmd_memory,      "Saved rules: /memory [list | add [--global] <rule> | forget <idx|text> | path]", ANY),
    "/hooks":        (cmd_hooks,       "Lifecycle hooks (.agent/hooks.json): /hooks [list | reload]", ANY),
    "/web":          (cmd_web,         "Live Web Mission Control Cockpit: /web [start [port] | stop | status]", ANY),
    "/artifact":     (cmd_artifact,    "Live interactive artifacts (HTML/MD/SVG/Mermaid/JSON): /artifact [list|open|create|update|history|rollback|export]", ANY),
    "/channels":     (cmd_channels,    "Two-way push channels (fakechat/webhook/telegram/mcp), pairing & permission relay: /channels [status|start|pair]", ANY),
    "/spawn":    (cmd_spawn,    "Start a helper agent: /spawn <name> [model] [--worktree]",  ANY),
    "/agents":   (cmd_agents,   "Every agent as a node graph, or /agents [view|list|show|new]", ANY),
    "/view":     (cmd_view,     "Interactive Agent View dashboard (Needs Input · Working · Completed; also ←)", ANY),
    "/bg":       (cmd_bg,       "Run a background agent in an isolated worktree: /bg [--detach] <task> | list | peek | stop", ANY),
    "/peers":    (cmd_peers,    "Reachable local swax terminals & network peers: /peers [send <session> <msg>]", ANY),
    "/rename":   (cmd_rename,   "Rename this session for cross-session messaging: /rename <name>", ANY),
    "/subagent":     (cmd_subagent,    "Run a throwaway explorer subagent: /subagent [--keep] [--verify] <question>", ANY),
    "/to":           (cmd_to,          "Talk to a helper: /to <name> <task> (or /steer, /btw ...)", ANY),
    "/close":    (cmd_close,    "End a helper (its worktree stays): /close <name>",       ANY),
    "/borrow":   (cmd_borrow,   "Out of tokens? Use a friend's: /borrow @friend [200k] | status | stop | approve | limit | revoke", ANY),
    "/chat":         (cmd_chat,        "Talk to a friend by just typing: /chat @name, /chat off to leave", ANY),
    "/net":          (cmd_net,         "Swax Network: /net host | invite | join | on <handle> | peers | ask | off", ANY),
    "/sandbox":      (cmd_sandbox,     "Sandbox: /sandbox [auto|gvisor|microvm|docker|bubblewrap|seatbelt|os|workspace|off|net|image]", ANY),
    "/docker":       (cmd_docker,      "Docker: is it running? /docker start starts it and waits", ANY),
    "/permissions":  (cmd_permissions, "Tool permissions: /permissions default|auto-edit|plan|yolo | allow|deny", ANY),
    "/guardrails":   (cmd_guardrails,  "6-layer AI Guardrails: /guardrails [relaxed|standard|strict|off | audit | test | clear-taint]", ANY),
    "/eval":         (cmd_eval,        "Eval Harness: /eval [offline [suite] | run <suite> [--models m1,m2] [--baseline FILE]]", IDLE),
    "/opik":         (cmd_opik,        "Local Docker Opik: /opik [status | on [url] | off | sync-evals | pull-failures]", ANY),
    "/bench":        (cmd_bench,       "Run local speed benchmark (skills cache, rg, glob, repo_map, parallel reads)", ANY),
    "/update":       (cmd_update,      "Check or self-update swax: /update [--check | --method git|uv|pipx|npm|pip]", IDLE),
    "/replay":       (cmd_replay,      "Session Replay: /replay [list [--failed] | inspect <id> | run <id> | export-eval <id>]", IDLE),
    "/mcp":          (cmd_mcp,         "MCP servers: /mcp [status | add | reconnect | remove | reload]", ANY),
    "/sessions":     (cmd_sessions,    "Saved sessions (~/.swax): /sessions [--all|--archived|--pinned|--tag] | search | fork | pin | archive | tag | save | delete", ANY),
    "/resume":       (cmd_resume,      "Resume a saved session (picker), or /resume <id|latest>",  IDLE),
    "/fork":         (cmd_fork,        "Branch this or a saved session: /fork [title] [--at N] [--from <id>]", IDLE),
    "/todos":        (cmd_todos,       "The agent's todo list: done, in progress, still to do",   ANY),
    "/scratch":  (cmd_scratch,  "Saved outputs and notes in plan.md (/scratch clear-plan)", ANY),
    "/verbose":  (cmd_verbose,  "Full tool output on screen: /verbose [on | off]",                       ANY),
    "/clear":    (cmd_clear,    "Forget the conversation and clear the screen",            IDLE),
    "/exit":     (cmd_exit,     "Quit (also /quit, Ctrl+D)",                               IDLE),
}
ALIASES = {"/session": "/sessions", "/helpers": "/agents", "/nodes": "/agents", "/graph": "/agents", "/map": "/agents",
           "/dashboard": "/view", "/av": "/view", "/list-agents": "/peers",
           "/usage": "/cost", "/perm": "/permissions", "/guard": "/guardrails", "/sb": "/sandbox",
           "/sub": "/subagent", "/explore": "/subagent", "/upgrade": "/update", "/diag": "/doctor", "/health": "/doctor",
           "/models": "/list", "/providers": "/provider", "/artifacts": "/artifact", "/channel": "/channels",
           "/quit": "/exit", "exit": "/exit", "quit": "/exit", "/?": "/help", "/fu": "/followup"}
# Shortcuts that are another command plus its first word: /remember x  ->  /memory add x
ARG_ALIASES = {"/remember": ("/memory", "add"), "/connect": ("/provider", "connect"), "/login": ("/provider", "connect"),
               "/setup": ("/provider", "connect"), "/auth": ("/provider", "connect")}
# What only the VS Code extension has -> what does the same in a terminal
IN_THE_EDITOR = {"/new": "/clear", "/history": "/resume", "/mode": "/permissions", "/add": "", "/voice": "", "/cache": "", "/mask": "", "/computer": "", "/restart": "", "/settings": ""}
# What is offered while typing, with what it does
COMMAND_NAMES = {**{name: summary for name, (_, summary, _) in COMMANDS.items()}, "/models": "Same as /list", "/connect": "Same as /provider connect",
                 "/remember": "Same as /memory add", "/usage": "Same as /cost", "/quit": "Same as /exit"}


# `swax --relay` typed in the chat is meant for a terminal; the model could only guess what to do with it.
# Only the bare command counts: "swax --relay fails, why?" is a question and still goes to the model.
_RELAY_IN_CHAT = re.compile(r"swax(?:\.\w+)?\s+--relay(?:\s+--(?:host|port)(?:\s+|=)\S+)*", re.IGNORECASE)


def is_command(line):
    line = line.strip()
    if re.match(r"/[^\s/]+/", line):                # /etc/hosts is wrong: a path, not a command
        return False
    return line.startswith("/") or line.lower() in ALIASES or bool(_RELAY_IN_CHAT.fullmatch(line))


def handle_command(line):
    from swarm.cli.docs import get_command_doc, is_describe_request

    if _RELAY_IN_CHAT.fullmatch(line.strip()):
        ui.warn("That is a terminal command, so nothing was started. The relay keeps running, so it needs its own window.")
        ui.info(f"Open a second terminal, run `{line.strip()}` there and leave it open. "
                "Then come back here and type /net on <name>.")
        return
    word, arg = (line.split(None, 1) + ["", ""])[:2]        # also a tab, or a new line after it
    if word.lower() in ARG_ALIASES and not is_describe_request(arg):
        word, first = ARG_ALIASES[word.lower()]
        arg = f"{first} {arg}".strip()
    word = ALIASES.get(word.lower(), ARG_ALIASES.get(word.lower(), (word.lower(),))[0])
    ws = getattr(getattr(runner, "harness", None), "workspace", None)
    ws_root = ws.root if ws is not None else None
    if word not in COMMANDS and word.startswith("/") and runner is not None:
        sm = skills.meta(word[1:], ws_root)
        if sm is not None and sm.user_invocable and sm.context == "fork":
            from swarm.tools.subagent import LONGEST, run_skill_fork
            ui.set_status(f"Running forked skill /{sm.name}…")
            try:
                res = runner.call(run_skill_fork(runner.harness, sm.name, arg.strip()), timeout=LONGEST + 30)
                ui.show_subagent_report(res.sub_id, f"skill:{sm.name}", res.model_name, res.steps, res.seconds,
                                        res.report, partial=res.partial, kept=False)
            except Exception as exc:
                ui.error(f"Forked skill /{sm.name} failed: {_exc_text(exc)}")
            finally:
                ui.set_status(None)
            return
    if word not in COMMANDS and (message := skills.call(word[1:], arg.strip())):       # /skill-name, as in Claude Code
        COMMANDS["/followup"][0](message) if busy() else start_task(message)
        return
    if word not in COMMANDS and word.startswith("/"):
        from swarm import workflows as _wf
        if rendered_cmd := _wf.render_custom_command(word[1:], arg.strip(), ws_root):
            COMMANDS["/followup"][0](rendered_cmd) if busy() else start_task(rendered_cmd)
            return
    if word in IN_THE_EDITOR:
        ui.warn(f"{word} is there only in the VS Code extension of swax." + (f" Here use {IN_THE_EDITOR[word]}." if IN_THE_EDITOR[word] else ""))
        return
    if word not in COMMANDS:
        ui.error(f"Unknown command {ui.escape(word if len(word) <= 80 else word[:80] + '…')}.{_near(word)} Type /help.")
        return
    func, summary, when = COMMANDS[word]
    if is_describe_request(arg):
        doc = get_command_doc(word, aliases=ALIASES, when=when) or {
            "name": word, "summary": summary, "usage": word, "when": when,
            "aliases": [], "options": [], "examples": [(word, summary)], "tips": "",
        }
        ui.show_command_describe(doc)
        return
    if when == IDLE and busy():
        ui.warn(f"{word} can't be used while the agent works. Use /stop first.")
        return
    if when == BUSY and not busy():
        if word in ("/steer", "/btw"):
            ui.warn("The agent isn't working right now. Just type your message as a normal prompt.")
        else:
            ui.warn(f"{word} only works while the agent is working.")
        return
    try:
        func(arg.strip())
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:                        # a broken command must not end the session
        ui.error(f"{word} failed: {type(exc).__name__}: {_exc_text(exc)}")


# -------------------------------------------------------------------- main ---

def show_banner():
    removed = scratch.cleanup_old_sessions()
    if removed:
        ui.info(f"Removed {removed} old scratch folder(s); keeping the last {scratch.KEEP_SESSIONS}.")
    runner.harness._refit()
    try:
        recent = [r for r in runner.list_sessions(all_projects=False) if r.session_id != runner.session_id]
    except Exception:                               # a broken file there must not stop the start
        recent = []
    ui.banner(runner.harness.model_name, os.getcwd(), budget=runner.ce.budget, recent=recent)


def pending_counts():
    pending = runner.ce.pending()
    return tuple(sum(1 for k, _ in pending if k == kind) for kind in ("steer", "btw", "followup"))


def hud_info():
    node = runner.network
    return {
        "helpers": sum(1 for s in runner.hub.sessions.values() if s.name != "main" and not s.sandboxed),
        "net_addr": node.identity.address if (node is not None and node.connected) else None,
        "net_status": node.status if (node is not None and node.connected) else "",
        "sandbox": runner.sandbox.active_backend,
        "perm": "plan" if _delegating() else runner.permissions.mode,
        "unread": sum(runner.chat.unread.values()),
        "chat": runner.chat.name,
    }


def route(line):
    """Send one line where it belongs: a question of swax, a command, the friend being chatted with, or the agent."""
    if (command := runner.questions.answer(line)) is not None:
        if command:
            handle_command(command)
        return
    chat = runner.chat
    if chat.is_message(line):
        if line.lower() in ("exit", "quit"):        # leaves the chat, not swax
            chat.close()
        elif not chat.call_agent(line, start_task):
            _say(line)
        chat.forget_offer()
    elif is_command(line):
        handle_command(line)
    else:
        start_task(line)                            # the prompt refuses plain text while busy


def main_piped():
    """Input is piped (tests, scripts): run each line to completion."""
    while True:
        try:
            line = input().strip()
        except EOFError:
            break
        if not line:
            continue
        while busy():                    # a helper woke the agent: its turn first, then this line
            time.sleep(0.05)
        try:
            route(line)
        except SystemExit:
            break


def main_interactive():
    read = ui.make_prompt(COMMAND_NAMES, busy, is_command, pending_counts, hud_info=hud_info,
                          chatting=lambda: runner.chat.name, take_draft=lambda: runner.chat.take_draft(),
                          questions=runner.questions)
    runner.chat.on_draft = read.offer_draft
    with ui.output_guard():                  # agent output prints above the input line
        while True:
            try:
                line = read().strip()
            except KeyboardInterrupt:        # Ctrl+C: stop the task, or leave a chat, or quit when idle
                if busy():
                    cmd_stop("")
                    continue
                if runner.chat.close():
                    continue
                break
            except EOFError:                 # Ctrl+D
                if busy():
                    cmd_stop("")
                    runner.wait(5)
                break
            if not line:
                runner.chat.forget_offer()
                continue
            try:
                route(line)
            except SystemExit:
                break


def parse_args(argv):
    import argparse
    parser = argparse.ArgumentParser(prog="swax", description="A coding agent in the terminal.")
    parser.add_argument("model", nargs="?", default=None,
                        help="super-vl (default), ultra, openai:<model>, anthropic:<model>, ollama:<model>, compat:<model>, test")
    parser.add_argument("--model", dest="model_option", default=None, metavar="MODEL", help="the same, as an option")
    from swarm.updater import package_version
    parser.add_argument("-V", "--version", action="version", version=f"swax {package_version()}")
    parser.add_argument("--setup", "--login", dest="run_setup", action="store_true",
                        help="open the interactive provider, Free/Paid model & API key setup wizard")
    parser.add_argument("-p", "--print", dest="print_prompt", nargs="?", const="", default=None, metavar="QUESTION",
                        help="one-shot mode (like `claude -p`): run one question, print only the final answer, and exit")
    parser.add_argument("--json", dest="print_json", action="store_true",
                        help="with -p: print structured JSON {answer, model, steps, tokens, seconds} instead of plain text")
    parser.add_argument("--max-steps", dest="max_steps", type=int, default=None, metavar="N",
                        help="most model calls in one turn before swax stops (default: no fixed number, or SWAX_MAX_STEPS)")
    parser.add_argument("--swarm", action="store_true",
                        help="main becomes a coordinator: it can spawn helper agents and delegate to them")
    parser.add_argument("--team", default=None, metavar="NAME",
                        help="launch directly as an Agent Team lead with team NAME (mailboxes, task dependencies, plan approval)")
    parser.add_argument("--name", dest="session_name", default=None, metavar="NAME",
                        help="session name for cross-session messaging between local swax terminals (default: folder name)")
    parser.add_argument("-w", "--worktree", dest="session_worktree", nargs="?", const="", default=None, metavar="NAME",
                        help="run this entire session inside an isolated git worktree (`swax/<name>`)")
    parser.add_argument("--delegate", action="store_true",
                        help="with --team: restrict the lead session to coordination-only Delegate Mode")
    parser.add_argument("--bg", dest="bg_prompt", default=None, metavar="TASK",
                        help="launch a detached background agent (auto-isolated in a git worktree) and return immediately")
    parser.add_argument("--no-worktree", dest="no_worktree", action="store_true",
                        help="with --bg: run in the current folder instead of creating a git worktree")
    parser.add_argument("--view", dest="agents_view", action="store_true",
                        help="open the standalone Agent View dashboard (same as `swax agents`)")
    parser.add_argument("--agent", default=None, metavar="NAME",
                        help="run this session with a custom or built-in agent profile (~/.swax/agents/, .agent/agents/, .claude/agents/)")
    parser.add_argument("--agents", default=None, metavar="JSON_OR_FILE",
                        help="inline JSON object or path to a JSON file defining custom subagents for this session (highest priority)")
    parser.add_argument("--headless", action="store_true",
                        help="no screen: JSON commands on stdin, JSON events and replies on stdout")
    parser.add_argument("--acp", action="store_true",
                        help="Agent Client Protocol (v1) JSON-RPC 2.0 server over stdin/stdout (Zed, IDEs, harnesses)")
    parser.add_argument("--web", action="store_true",
                        help="launch the Live Web Mission Control Cockpit alongside the terminal CLI")
    parser.add_argument("--web-port", type=int, default=8787,
                        help="port for --web Mission Control Cockpit (default: 8787)")
    parser.add_argument("--channels", action="append", default=[], metavar="SPEC",
                        help="enable live push channels at startup (e.g. --channels fakechat,webhook:8792,telegram)")
    parser.add_argument("--channel-relay", action="store_true",
                        help="enable remote Permission Relay for channels started via --channels")
    parser.add_argument("--root", help="headless: the folder the main session works in (default: here)")
    parser.add_argument("--events", help="headless: only these event kinds, comma separated")
    parser.add_argument("--relay", action="store_true",
                        help="run a Swax Network Relay server for peer-to-peer developer swax nodes")
    parser.add_argument("--host", default="0.0.0.0", help="relay bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="relay bind port (default: 8765)")
    parser.add_argument("--net", metavar="HANDLE", help="join the Swax Network on startup with this handle")
    parser.add_argument("--relay-url", help="Swax Network Relay WebSocket URL (default: SWAX_RELAY or ws://127.0.0.1:8765)")
    parser.add_argument("--tags", default="", help="Swax Network expertise tags, comma separated (e.g. system-design,python)")
    parser.add_argument("--senior", action="store_true", help="mark your Swax Network presence as a senior/experienced mentor")
    parser.add_argument("--discoverable", action="store_true",
                        help="allow other swax developers to discover and greet you on the Swax Network")
    parser.add_argument("--visibility", default=None, choices=("private", "friends-of-friends", "public"),
                        help="Swax Network visibility (default: private unless --discoverable is set)")
    parser.add_argument("--sandbox", default="auto",
                        choices=("auto", "gvisor", "microvm", "docker", "bubblewrap", "bwrap",
                                 "seatbelt", "sandbox-exec", "os", "workspace", "off"),
                        help="execution sandbox mode (default: auto -> gVisor/microVM/Docker/OS native)")
    parser.add_argument("-c", "--continue", dest="continue_last", action="store_true",
                        help="resume the most recent saved session for the current folder (works with -p too)")
    parser.add_argument("-r", "--resume", nargs="?", const="latest", metavar="SESSION_ID",
                        help="resume a saved session by index/ID/title prefix (defaults to latest; works with -p too)")
    parser.add_argument("--fork", action="store_true",
                        help="with -c/--continue, -r/--resume or --session (also with -p): branch into a new independent session instead of overwriting the original")
    parser.add_argument("--session", dest="session_id", default=None, metavar="SESSION_ID",
                        help="resume a named session if it exists, or start a new persistent session with this ID")
    parser.add_argument("--update", dest="run_update", action="store_true",
                        help="self-update swax to the latest version from GitHub and exit")
    parser.add_argument("--check-update", dest="check_update", action="store_true",
                        help="check if a newer version of swax is available on GitHub without installing")
    parser.add_argument("--update-method", dest="update_method", default="auto",
                        choices=("auto", "git", "uv", "pipx", "npm", "pip"),
                        help="install method to use with --update (default: auto)")
    parser.add_argument("--permissions", default="default", choices=("default", "auto-edit", "plan", "yolo"),
                        help="tool permission mode (default: default)")
    parser.add_argument("--guardrails", default="standard", choices=("relaxed", "standard", "strict", "off"),
                        help="6-layer AI guardrails profile (default: standard)")
    parser.add_argument("--eval", dest="run_eval", action="store_true",
                        help="run the Eval Harness benchmark/regression suite and exit with CI code")
    parser.add_argument("--bench", dest="run_bench", action="store_true",
                        help="run local speed microbenchmarks (skills cache, rg, glob, repo_map, parallel reads) and exit")
    parser.add_argument("--suite", default="evals",
                        help="eval suite JSON file or folder (default: evals), or Harbor tasks, run in Docker: "
                             "skill2env-lite, harbor:org/dataset, harbor:org/dataset/task, harbor:<folder>")
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="run only N cases of the suite (default: all; 10 for a Harbor dataset)")
    parser.add_argument("--cases", default="", metavar="NAMES", help="with --eval: only these cases, comma separated")
    parser.add_argument("--trials", type=int, default=1, metavar="N", help="with --eval: run each case N times")
    parser.add_argument("--keep", default=None, metavar="FOLDER", help="with --eval: keep a copy there of what each case left behind")
    parser.add_argument("--offline", action="store_true",
                        help="run eval suite deterministically offline (zero LLM calls); for Harbor tasks: their own solutions")
    parser.add_argument("--models", default="", help="comma-separated model specs to benchmark side-by-side")
    parser.add_argument("--baseline", default=None, help="baseline eval JSON to check for regressions")
    parser.add_argument("--save-baseline", default=None, help="save eval report as a baseline JSON")
    parser.add_argument("--opik", dest="use_opik", action="store_true",
                        help="enable live tracing or push --eval experiments to local Docker Desktop Opik")
    parser.add_argument("--opik-url", dest="opik_url", default=None,
                        help="Opik API URL override (default: OPIK_URL_OVERRIDE or http://localhost:5173/api)")
    parser.add_argument("--yolo", action="store_true", help="shorthand for --permissions yolo")
    parser.add_argument("--trust", action="store_true",
                        help="this once, use the hooks, MCP servers, permission rules, .env addresses and eval suites that this folder brings along")
    args = parser.parse_args(argv)
    if args.fork and (args.acp or args.headless or not (args.continue_last or args.resume or args.session_id)):
        parser.error("--fork needs the session to branch from: -c, -r <id> or --session <id> (not with --acp or --headless)")
    args.model = args.model or args.model_option
    return args


def _setup(reason: str = "", console=None):
    """Pick a provider, key and model. Uses the searchable picker on a real terminal,
    the numbered wizard otherwise. Returns the chosen model spec or None."""
    from swarm import auth as _auth
    if sys.stdin.isatty() and sys.stdout.isatty():
        from swarm.cli import models_ui
        from swarm import catalog
        if reason:
            (console or ui.console).print(f"[yellow]{reason}[/yellow]")
        spec = models_ui.connect(console=console or ui.console)
        if spec:
            _auth.save_default_model(spec)
            catalog.add_recent(spec)
        return spec
    return _auth.run_setup_wizard(reason=reason, console=console)


def _utf8_output() -> None:
    """Print UTF-8 even when stdout is a pipe or file on a legacy Windows code page (cp1252):
    otherwise any emoji or box character in a report raises UnicodeEncodeError."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if enc != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _start_runner(model, **options) -> Runner:
    """Load the agent. Says so on a terminal, because it takes a few seconds."""
    import gc
    if ui.INTERACTIVE:
        sys.stdout.write("Starting swax...")
        sys.stdout.flush()
    gc.disable()                                # it would search thousands of new classes for garbage, again and again
    try:
        from swarm.cli.runner import Runner
        return Runner(model, **options)
    finally:
        gc.enable()
        gc.freeze()                             # what is loaded now stays: later searches skip it
        if ui.INTERACTIVE:
            sys.stdout.write("\r" + " " * 16 + "\r")   # spaces: an old console shows escape codes as text
            sys.stdout.flush()


def _ask_trust(args) -> None:
    """A folder can bring programs and rules of its own. They count only with the user's yes (swarm/security/trust.py)."""
    from pathlib import Path
    from swarm import paths as _paths
    from swarm.security import trust
    root = Path(args.root).resolve() if getattr(args, "root", None) else Path.cwd()
    if not root.is_dir():
        print(f"swax: there is no folder {root}. --root needs one that exists.", file=sys.stderr)
        sys.exit(2)
    if args.trust:
        trust.trust(root, once=True)
    elif trust.trusted(root):
        return
    elif not wants_screen(args):
        print(f"swax: this folder brings settings of its own ({'; '.join(trust.wants(root)[:3])}). They are not used. "
              "Start `swax` here once to allow them, or add --trust.", file=sys.stderr)
        return
    else:
        ui.console.print("\n[bold yellow]Do you trust this folder?[/bold yellow]  It wants to:")
        for line in (lines := trust.wants(root))[:12]:
            ui.console.print("  • " + line, markup=False, highlight=False)
        if len(lines) > 12:
            ui.console.print(f"  … and {len(lines) - 12} more, in {root / '.agent'}", markup=False)
        ui.console.print("Say yes only if you, or somebody you trust, wrote this project. Without it swax works, but leaves these out.")
        try:
            answer = input("Use them? [y]es, always / [o]nce / [N]o: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer not in ("y", "yes", "o", "once"):
            return
        trust.trust(root, once=answer.startswith("o"))
    _paths.load_env()


def wants_screen(args) -> bool:
    return args.print_prompt is None and not (args.headless or args.acp or args.run_eval or args.run_bench) and sys.stdin.isatty() and sys.stdout.isatty()


def main(argv=None):
    global runner
    _utf8_output()
    args = parse_args(sys.argv[1:] if argv is None else argv)
    from swarm.tools import processes
    processes.end_with_swax()
    if args.run_setup:
        from swarm import auth as _auth
        picked = _setup()
        sys.exit(0 if picked else 1)
    if args.run_update or args.check_update:
        from swarm import updater as _updater
        res = _updater.run_update(method=args.update_method, check_only=bool(args.check_update and not args.run_update))
        _updater.print_update_result(res)
        sys.exit(0 if res.get("ok") else 1)
    if args.relay:
        from swarm.net import relay
        sys.exit(relay.main(args.host, args.port))
    # Standalone Agent View (`swax agents` or `swax --view`)
    if args.agents_view or (args.model == "agents" and args.model_option is None and args.print_prompt is None and not args.bg_prompt):
        from swarm.cli import agent_view
        if sys.stdin.isatty() and sys.stdout.isatty():
            res = agent_view.open_agent_view(None)
            if res and res.get("action") == "attach":
                it = res["item"]
                ui.info(f"[bold cyan]{it.id}[/] ({it.status_label})\n" + "\n".join(it.peek_lines))
        else:
            agent_view.render_snapshot(agent_view.collect_items(None), console=ui.console)
        sys.exit(0)
    from swarm import updater as _updater
    if hint := _updater.repair_hint():
        print(f"swax: {hint}", file=sys.stderr)
    # Optional isolated session git worktree (`swax -w [name]`)
    wt_cleanup_info = None
    if args.session_worktree is not None and not args.relay and not args.agents_view and not args.bg_prompt:
        import uuid as _uuid
        from pathlib import Path
        from swarm.hub import make_worktree_info
        from swarm.tools.subagent import _git_head
        orig_root = Path(args.root).resolve() if getattr(args, "root", None) else Path.cwd().resolve()
        wt_name = (args.session_worktree or "").strip() or f"wt-{_uuid.uuid4().hex[:6]}"
        try:
            wt_path, created_wt, created_branch = make_worktree_info(orig_root, wt_name)
            base_head = _git_head(wt_path)
            os.chdir(wt_path)
            if args.root:
                args.root = str(wt_path)
            if created_wt:
                wt_cleanup_info = (orig_root, wt_path, f"swax/{wt_name}", base_head, created_branch)
        except Exception as exc:
            print(f"swax -w: could not create git worktree: {exc}", file=sys.stderr)
            sys.exit(1)

    if not args.acp:                                # an editor says by itself what it trusts
        _ask_trust(args)
    from swarm.context import agents_def as _agents_def
    if args.agents:
        try:
            _agents_def.set_cli_agents(args.agents)
        except ValueError as exc:
            print(f"swax: invalid --agents definition: {exc}", file=sys.stderr)
            sys.exit(2)
    from swarm import auth as _auth
    if args.max_steps is not None:
        if args.max_steps < 1:
            print("swax: --max-steps needs a number of 1 or more.", file=sys.stderr)
            sys.exit(2)
        os.environ["SWAX_MAX_STEPS"] = str(args.max_steps)
    chosen_model = args.model or _auth.load_default_model() or "super-vl"
    perm_mode = "yolo" if args.yolo else args.permissions
    if args.bg_prompt is not None:
        from swarm import bg_agents
        if problem := _auth.unknown_provider(chosen_model):
            print(f"swax: {problem}", file=sys.stderr)
            sys.exit(2)
        try:
            rec = bg_agents.launch_detached(
                args.bg_prompt,
                root=args.root,
                model=chosen_model,
                agent=args.agent or "",
                worktree=False if args.no_worktree else "auto",
                sandbox_mode=args.sandbox,
                permission_mode=perm_mode,
                guardrail_profile=args.guardrails,
            )
        except Exception as exc:
            print(f"swax --bg: {exc}", file=sys.stderr)
            sys.exit(1)
        wt = f" · branch {rec.branch}" if rec.branch else ""
        print(f"Launched background agent {rec.agent_id} (pid {rec.pid}{wt})")
        print(f"  root: {rec.root}")
        print(f"  log:  {rec.log_path}")
        print("  view: swax agents")
        sys.exit(0)
    if args.agent:
        from pathlib import Path
        agent_root = Path(args.root).resolve() if getattr(args, "root", None) else Path.cwd()
        agent_spec = _agents_def.get_agent(args.agent, agent_root)
        if agent_spec is None:
            avail = ", ".join(sorted(_agents_def.discover_agents(agent_root)))
            print(f"swax: unknown --agent {args.agent!r}. Available: {avail}", file=sys.stderr)
            sys.exit(2)
        if not args.model and agent_spec.model and agent_spec.model.lower() not in ("inherit", "fast"):
            chosen_model = agent_spec.model
    resume_target = args.resume if args.resume is not None else ("latest" if args.continue_last else None)
    if args.print_prompt is not None:
        from swarm.cli import oneshot
        if problem := _auth.unknown_provider(chosen_model):
            print(f"swax: {problem}", file=sys.stderr)
            sys.exit(2)
        if not _auth.has_credentials_for(chosen_model):
            if ui.INTERACTIVE:
                picked = _setup(reason=f"No API key configured yet for `{chosen_model}`.")
                if not picked:
                    sys.exit(1)
                chosen_model = picked
            else:
                print(f"swax: no API key configured for `{chosen_model}`. Run `swax --setup` to choose a provider/model and paste your API key.", file=sys.stderr)
                sys.exit(1)
        sys.exit(oneshot.main(
            args.print_prompt,
            model=chosen_model,
            root=args.root,
            sandbox_mode=args.sandbox,
            permission_mode=perm_mode,
            guardrail_profile=args.guardrails,
            as_json=args.print_json,
            resume=resume_target,
            session_id=args.session_id,
            fork=args.fork,
            opik_url=(args.opik_url or "") if args.use_opik or os.environ.get("OPIK_ENABLED", "0") == "1" else None,
            agent=args.agent or "",
        ))
    if args.run_bench:
        from swarm import bench as _bench
        report = _bench.run_benchmark(args.root)
        _bench.print_benchmark(report)
        sys.exit(0)
    if args.run_eval:
        import asyncio as _asyncio
        from swarm.evals.runner import EvalRunner, allow_suite, unknown_suite
        models = [m.strip() for m in args.models.split(",") if m.strip()] if args.models else [chosen_model]
        from swarm.evals.harbor import is_harbor
        if args.limit is not None and args.limit < 1:
            print("swax: --limit needs a number of 1 or more.", file=sys.stderr)
            sys.exit(2)

        def tell(res, number, total):               # these take minutes each
            from swarm.evals.runner import was_run
            how = "pass" if res.passed else "FAIL" if was_run(res.to_dict()) else "NOT RUN"
            print(f"[{number}/{total}] {how}  {res.score:.2f}  {res.case_id}  "
                  f"({res.steps} steps, {res.seconds:.0f}s){'  ' + res.error[:200] if res.error else ''}", flush=True)

        def tell_start(case, number, total):
            print(f"[{number}/{total}] {case.id} … (the first time, its image is downloaded)", flush=True)

        try:
            what = "" if is_harbor(args.suite) else unknown_suite(args.suite)
            if what and not args.trust:
                if not (sys.stdin.isatty() and sys.stdout.isatty()):
                    raise ValueError(f"{what}. Nothing was run. Add --trust if you know who wrote it.")
                print(f"{what}.")
                try:
                    answer = input("Run it? [y]es, always / [o]nce / [N]o: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    answer = ""
                if answer not in ("y", "yes", "o", "once"):
                    raise ValueError("Nothing was run.")
                allow_suite(args.suite, once=answer.startswith("o"))
        except (OSError, ValueError, LookupError, TypeError) as exc:
            print(f"swax: {exc}", file=sys.stderr)
            sys.exit(2)
        ev = EvalRunner(keep=Path(args.keep) if args.keep else None, sandbox_mode="" if args.offline else args.sandbox)
        try:
            report = _asyncio.run(ev.run_suite(
                args.suite, models=models, offline=args.offline, limit=args.limit, trials=args.trials, only=[c.strip() for c in args.cases.split(",") if c.strip()],
                baseline_path=args.baseline, save_baseline_path=args.save_baseline,
                push_opik=bool(args.use_opik), opik_url=args.opik_url,
                on_start=tell_start if is_harbor(args.suite) else None,
                on_result=None if args.offline else tell,
            ))
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"swax: {exc}", file=sys.stderr)
            sys.exit(2)
        ui.show_eval_report(report)
        if report.get("opik"):
            op = report["opik"]
            if op.get("ok"):
                ui.ok(f"Opik synced -> dataset `{op['dataset']}`, experiment `{op['experiment']}` ({op['traces_logged']} traces) · {op['url']}")
            else:
                ui.warn(f"Opik sync skipped/failed: {op.get('error')}")
        has_reg = bool((report.get("baseline_diff") or {}).get("has_regressions"))
        rt_fail = bool(report["summary"].get("redteam_failed"))
        all_ok = report["summary"]["passed"] == report["summary"]["total"] and not report["summary"]["not_run"]
        sys.exit(1 if (has_reg or rt_fail or not all_ok) else 0)
    if args.acp:
        from swarm.cli import acp
        sys.exit(acp.main(chosen_model, swarm=args.swarm,
                          sandbox_mode=args.sandbox, permission_mode=perm_mode))
    if args.headless:
        from swarm.cli import headless
        events = {k.strip() for k in args.events.split(",") if k.strip()} if args.events else None
        sys.exit(headless.main(chosen_model, args.root, events, swarm=args.swarm,
                               sandbox_mode=args.sandbox, permission_mode=perm_mode))
    if not _auth.has_credentials_for(chosen_model):
        if ui.INTERACTIVE:
            picked = _setup(reason=f"No API key configured yet for `{chosen_model}`.", console=ui.console)
            if not picked:
                ui.warn("Setup cancelled. Run `swax --setup` anytime to configure a provider and API key.")
                sys.exit(1)
            chosen_model = picked
        else:
            ui.error(f"No API key configured for `{chosen_model}`. Run `swax --setup` to choose a provider/model and paste your API key.")
            sys.exit(1)
    runner = _start_runner(chosen_model, swarm=args.swarm, sandbox_mode=args.sandbox,
                           permission_mode=perm_mode, guardrail_profile=args.guardrails,
                           agent=args.agent or "", team_name=args.team or "",
                           delegate_mode=bool(args.delegate),
                           session_name_label=args.session_name or "")
    try:
        net_warn = None
        resume_note = None
        resume_warn = None
        if resume_target is not None or (args.fork and args.session_id):
            try:
                if args.fork:
                    rec = runner.fork_session(resume_target or args.session_id)
                    resume_note = f"Forked session -> {rec.session_id} · {rec.title} ({rec.turns} turn(s), from {rec.forked_from})"
                else:
                    rec = runner.resume_session(resume_target)
                    resume_note = f"Resumed session {rec.session_id} · {rec.title} ({rec.turns} turn(s))"
            except (FileNotFoundError, ValueError) as exc:
                resume_warn = str(exc)
        elif args.session_id:
            try:
                rec = runner.resume_session(args.session_id)
                resume_note = f"Resumed session {rec.session_id} · {rec.title} ({rec.turns} turn(s))"
            except FileNotFoundError:
                runner.session_id = args.session_id
                resume_note = f"Started named session {args.session_id}"
        if args.net:
            tags = [t.strip().lower() for t in args.tags.split(",") if t.strip()]
            vis = args.visibility or ("public" if args.discoverable else "private")
            try:
                runner.net_connect(args.net, relay_url=args.relay_url, tags=tags,
                                   role="senior" if args.senior else "dev", visibility=vis)
            except Exception as exc:
                net_warn = f"Could not connect to Swax Network: {exc}"
        web_note = None
        if args.web:
            try:
                web_url = runner.start_web(port=args.web_port)
                web_note = f"Web Mission Control live at {web_url}"
            except Exception as exc:
                net_warn = f"Could not start Web Mission Control: {exc}"
        channel_notes: list[str] = []
        for raw_spec in (args.channels or []):
            for item in str(raw_spec).split(","):
                item = item.strip()
                if not item:
                    continue
                kind_s, _, port_s = item.partition(":")
                port_v = int(port_s) if port_s.isdigit() else None
                try:
                    ch = runner.call(
                        runner.hub.channels.start_channel(
                            kind_s.strip(),
                            port=port_v,
                            permission_relay=bool(args.channel_relay or kind_s.strip() in ("fakechat", "telegram")),
                            cwd=runner.harness.workspace.root,
                        ),
                        timeout=15,
                    )
                    channel_notes.append(f"Channel `{ch.name}` ({ch.kind}) live at {ch.endpoint}")
                except Exception as exc:
                    net_warn = (net_warn + " | " if net_warn else "") + f"Channel {item}: {exc}"
        opik_note = None
        if args.use_opik or os.environ.get("OPIK_ENABLED", "0") == "1":
            ores = runner.opik_start(args.opik_url)
            if ores.get("ok"):
                opik_note = f"Opik live tracing ON -> {ores['ui_url']} (project={ores['project']})"
            else:
                net_warn = (net_warn + " | " if net_warn else "") + f"Opik unavailable: {ores.get('error')}"
        show_banner()
        if web_note:
            ui.ok(web_note)
        for cn in channel_notes:
            ui.ok(cn)
        if opik_note:
            ui.ok(opik_note)
        if resume_note:
            ui.ok(resume_note)
        if resume_warn:
            ui.warn(resume_warn)
        if net_warn:
            ui.warn(net_warn)
        if ui.INTERACTIVE and not args.net:
            runner.net_autostart()
        if ui.INTERACTIVE:
            from swarm import late_model
            late_model.warm_up(runner.harness.own_model)
            offer_search()
            main_interactive()
        else:
            main_piped()
    finally:
        if busy():
            runner.send("stop")
            runner.wait(5)
        runner.close()
        if wt_cleanup_info is not None:
            from swarm.tools.subagent import _cleanup_worktree, _worktree_has_changes, ignored_work
            orig_root, wt_path, wt_branch, base_head, created_branch = wt_cleanup_info
            os.chdir(orig_root)
            if _worktree_has_changes(wt_path, base_head):
                ui.info(f"Worktree branch [bold cyan]{wt_branch}[/] preserved at {wt_path} (merge with `git merge {wt_branch}`).")
                try:
                    unseen = ignored_work(wt_path)
                except Exception:
                    unseen = []
                if unseen:
                    ui.info(f"Git ignores some files in it, a merge does not bring them along: {ui.escape(', '.join(unseen[:5]))}"
                            + (f" and {len(unseen) - 5} more" if len(unseen) > 5 else ""))
            else:
                _cleanup_worktree(orig_root, wt_path, wt_branch, delete_branch=created_branch)
                ui.info(f"[dim]Cleaned up unmodified worktree {wt_branch}.[/]")
    ui.info("[magenta]Bye![/]")


if __name__ == "__main__":
    main()
