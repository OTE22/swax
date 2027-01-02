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

import functools
import contextvars
import difflib
import errno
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


def _as_typed(arg: str) -> list[str]:
    """The same words as `_split`, with their quotes still on them: for a command that a shell will read."""
    if len(words := re.findall(r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""", arg)) == len(_split(arg)) and not re.search(r"""["']""", re.sub(r""""[^"]*"|'[^']*'""", "", arg)):
        return words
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
    if runner is None:                      # asked before a chat has begun
        return ""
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
    if not _need(arg, "/steer <message>"):
        return
    if runner.send("steer", arg):
        ui.show_steer_queued(arg)
    else:
        ui.warn("The turn just finished — nothing was queued. Send your message as a normal prompt.")


def cmd_btw(arg):
    if not _need(arg, "/btw <message>"):
        return
    if runner.send("btw", arg):
        ui.show_btw_queued(arg)
    else:
        ui.warn("The turn just finished — nothing was queued. Send your message as a normal prompt.")


def cmd_followup(arg):
    if not _need(arg, "/followup <message>"):
        return
    if busy() and runner.send("followup", arg):
        ui.show_followup_queued(arg)
    else:
        runner.wait()            # too late for the queue: the turn is just ending
        start_task(arg)          # nothing running: just run it now


def cmd_pending(arg):
    if arg.strip():
        ui.warn(f"/pending does not know {ui.escape(arg.strip()[:60])}. Usage: /pending")
        return
    ui.show_pending(_queued("steer"), _queued("btw"), _queued("followup"), runner.ce.compact_wanted)


def cmd_stop(arg):
    counts = (len(_queued("steer")), len(_queued("btw")), len(_queued("followup")))
    ui.show_stopping(*counts, runner.ce.compact_wanted is not None)
    if arg.strip():
        ui.info(f"/stop ends all of the work, not only “{ui.escape(arg.strip()[:60])}”.")
    runner.send("stop")         # cancels the run and kills a running shell command


def _say_kept_config():
    from swarm import auth as _auth
    if said := _auth.kept_config():
        ui.warn(ui.escape(said))


def _switch_model(spec):
    """Switch the main session to `spec`, remember it as the default and as a recent model."""
    from pydantic_ai.exceptions import UserError
    from swarm import auth as _auth, catalog as _catalog
    try:
        runner.send("model", spec)
    except (ValueError, UserError) as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return False
    unsaved = ""
    try:
        _auth.save_default_model(spec)
        _catalog.add_recent(spec)
    except OSError as exc:
        unsaved = exc.strerror or str(exc)
    name, provider = _catalog.full_name(spec, fetch=True)
    ui.ok(f"Model changed to {ui.escape(name)} ({ui.escape(provider)}).")
    if unsaved:
        ui.warn(f"It is used now, but it could not be saved for the next start: {ui.escape(unsaved)}")
    _say_kept_config()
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
        ui.show_current_model(name, provider)
        return
    if raw.startswith("-"):
        ui.warn(f"/model does not know {ui.escape(raw[:60])}. Usage: /model [<provider>/<model id> | default]")
        return
    if busy():
        ui.warn("Wait for the model to finish (or use /stop) before switching models.")
        return
    try:
        spec = catalog.parse_choice(raw)
    except catalog.Unknown as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return
    gone, why = catalog.not_listed(spec)
    if why:
        ui.warn(ui.escape(why) + ("" if gone else " Trying it anyway."))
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

    level = arg.strip()
    if level.startswith("-"):
        ui.warn(f"/effort does not know {ui.escape(level[:60])}. Usage: /effort [<level> | default]")
        return
    h = runner.harness
    if not h.model_name:
        ui.info("No model selected")
        return
    try:
        can = effort.choices(h.model, h.model_name)
    except (ValueError, ImportError) as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return
    name = catalog.describe(h.model_name)[0]
    if not can.levels:
        ui.info(f"{ui.escape(name)} has no effort to choose. /list shows other models.")
        return
    default_key = "off" if can.default == "none" else can.default
    default_label = effort.LABELS.get(default_key, "")
    now, own = effort.chosen(h.model_name), "The model's own choice" + (f" ({default_label})" if default_label else "")
    now = now if now in can.levels else ""
    if not level:
        ui.show_effort(name, effort.LABELS.get(now, own), can.levels)
        if not ui.INTERACTIVE or busy():
            return
        used = lambda x: "✓ in use" if x == now else ""
        level = pick("How hard should the model think?", [Choice("default", own, status=used("")),
                                                          *(Choice(x, effort.LABELS[x], effort.NOTES[x], status=used(x)) for x in can.levels)])
        if level is None:
            return
    try:
        level = effort.understood(level, can)
    except ValueError as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return
    try:
        effort.choose(h.model_name, level)
    except OSError as exc:
        ui.warn(f"Could not save effort: {ui.escape(exc.strerror or str(exc))}")
        return
    ui.ok(f"Effort of {ui.escape(name)}: {effort.LABELS.get(level, own)}, from the next message on.")
    _say_kept_config()


def _provider_matches(word: str) -> list[str]:
    """Provider ids matching `word` by exact id/name or prefix, in any case."""
    from swarm import auth as _auth
    w = word.strip().lower()
    if not w:
        return []
    return [p.id for p in _auth.PROVIDERS if w in (p.id, p.name.lower())] or \
           [p.id for p in _auth.PROVIDERS if p.id.startswith(w) or p.name.lower().startswith(w)]


def _provider_id(word: str) -> str | None:
    """The provider someone means: its id or name, in any case."""
    hits = _provider_matches(word)
    return hits[0] if len(hits) == 1 else None


def cmd_list(arg):
    """/list opens the searchable list of models; choosing one switches to it. Words: a class, a provider, and the rest is
    searched in the names."""
    from swarm.cli import models_ui

    raw = " ".join(arg.lower().split())
    words = [w.removeprefix("--") for w in raw.split()]
    tab = next((w for w in words if w in models_ui.TAB_INDEX), "all")
    words = [w for w in words if w and w != tab]
    provider, find = None, " ".join(words)
    if words:
        hits = _provider_matches(find)
        if len(hits) > 1:
            ui.warn(f"/list {ui.escape(raw[:60])}: matches several providers ({', '.join(hits)}). Type the full id.")
            return
        if hits:
            provider, find = hits[0], ""
        else:
            at = next((w for w in words if len(_provider_matches(w)) == 1), None)
            if at:
                provider, find = _provider_matches(at)[0], " ".join(w for w in words if w != at)
    if not ui.INTERACTIVE or busy():
        if find:
            _print_found(tab, provider, find, raw, " ".join(words))
        else:
            _print_models(tab, provider)
        return
    spec = models_ui.choose_model(active=runner.harness.model_name, tab=tab, provider=provider, console=ui.console, **({"find": find} if find else {}))
    if spec:
        _switch_model(spec)


def _print_found(tab, provider, find, typed, words):
    """/list with a part of a name."""
    from swarm import adapters
    from swarm.cli import models_ui
    if _print_models(tab, provider, find) or provider and _print_models(tab, None, words):      # "mistral large" may be a model of somebody else
        return
    ui.warn(f"/list {ui.escape(typed[:60])}: use {', '.join(models_ui.TAB_INDEX)} or a provider ({', '.join(adapters.ADAPTERS)}), or a part of a model's name. No model has this.")


def _print_models(tab, provider, find=""):
    from swarm import auth as _auth, catalog
    from swarm.cli import models_ui
    from swarm.cli.picker import filter_choices

    entries, status = catalog.all_models()
    pool = [e for e in entries if provider in (None, e.provider)]
    choices = models_ui.model_choices(pool, [], runner.harness.model_name)
    keep = models_ui.TABS[models_ui.TAB_INDEX[tab]][1]
    shown = {c.value for c in filter_choices(choices, find, keep)}
    if not shown:
        if not find:
            ui.info("No model to show here. /provider list shows which providers are connected.")
        return False
    rows = []
    seen_specs = set()
    for e in pool:
        if e.spec in shown and e.spec not in seen_specs:
            seen_specs.add(e.spec)
            m = e.info
            price = models_ui.price(m) or ("free" if e.tier == "free" else "unknown" if e.tier != "local" else "")
            prov_name = _auth.PROVIDER_BY_ID[e.provider].name if e.provider in _auth.PROVIDER_BY_ID else e.provider
            rows.append((e.label, prov_name, e.tier, price,
                         catalog.size(m.context if m else None), models_ui.abilities(m) + (" (no tools)" if m is not None and m.tools is False else ""), e.spec))
    subtitle = (_auth.PROVIDER_BY_ID[provider].name if provider in _auth.PROVIDER_BY_ID else provider) if provider else (tab.capitalize() if tab != "all" else "All")
    subtitle += f" · {find[:40]}" if find else ""
    ui.show_model_list(rows, subtitle=subtitle, status=status)
    return True


def _print_providers():
    from swarm import adapters

    adapters.look_around()
    colour = {adapters.CONNECTED: "green", adapters.REFUSED: "red", adapters.FAILED: "red", adapters.EXHAUSTED: "yellow", adapters.LIMITED: "yellow"}
    rows = []
    ready_count = 0
    for pid, a in adapters.ADAPTERS.items():
        st = adapters.status(pid)
        if adapters.ready(pid):
            ready_count += 1
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.at)) if st.at else ""
        style = colour.get(st.state, "dim" if st.state == adapters.MISSING else "")
        text = st.state.capitalize() + (f" ({st.detail})" if st.detail else "")
        rows.append((a.entry.name, pid, text, style, when))
    ui.show_providers(rows, ready_count=ready_count)
    from swarm import auth as _auth
    if _auth.broken_auth():
        ui.warn(f"There is a mistake in {ui.escape(str(_auth.auth_path()))}: the addresses in it can't be read. Repair it, or connect a provider again.")


def _still_used(provider, name):
    """The model of this chat is made already: switching its provider off changes what is offered, not the chat."""
    from swarm.cli import models_ui
    now = runner.harness.model_name
    if now and " via @" not in now and getattr(models_ui._provider_of(now), "id", "") == provider:
        ui.warn(f"This chat still uses a model of {name}. /model or /list chooses another one.")


PROVIDER_WORDS = ("connect", "list", "status", "test", "refresh", "disconnect", "usage", "enable", "disable", "start")


def cmd_provider(arg):
    """Everything about the services that run the models. Keys are asked for, never typed after the command."""
    from swarm import adapters, catalog, vault
    from swarm.cli import models_ui
    from swarm.cli.picker import ask_text

    words = _split(arg)
    if words and words[0].lower() not in PROVIDER_WORDS and len(_provider_matches(words[0])) == 1:      # "/provider groq", "/provider groq test"
        words = [words[1], words[0], *words[2:]] if len(words) > 1 and words[1].lower() in PROVIDER_WORDS else ["status", *words]
    what, rest = (words[0].lower(), words[1:]) if words else ("list", [])
    if what not in PROVIDER_WORDS:
        ui.warn(f"/provider {ui.escape(what[:60])}: use {', '.join(PROVIDER_WORDS)}.")
        return
    if what == "list":
        if rest:
            ui.warn(f"/provider list does not know {ui.escape(' '.join(rest)[:60])}. Usage: /provider list")
            return
        _print_providers()
        return
    if what == "connect" and len(rest) > 1:
        ui.warn("Don't type a key after the command: it would stay in the history. /provider connect asks for it.")
        return
    pid = None
    if rest:
        hits = _provider_matches(rest[0])
        if len(hits) > 1:
            ui.warn(f"Several providers match {ui.escape(repr(rest[0][:60]))}: {', '.join(hits)}. Type the full id.")
            return
        if not hits:
            ui.warn(f"There is no provider {ui.escape(repr(rest[0][:60]))}. Use one of: {', '.join(adapters.ADAPTERS)}.")
            return
        pid = hits[0]
    extra = rest[1:]
    if what in ("status", "refresh", "usage") and extra:
        ui.warn(f"/provider {what} does not know {ui.escape(' '.join(extra)[:60])}. Usage: /provider {what} [<provider>]")
        return
    if what == "start":
        from swarm import local_ai
        if pid not in (None, "ollama") or extra:
            ui.warn("swax can start Ollama only: /provider start ollama. Other programs are found by themselves once their server runs.")
            return
        ui.set_status("Starting Ollama…")
        try:
            ok, said = local_ai.start()
        finally:
            ui.set_status(None)
        (ui.ok if ok else ui.warn)(ui.escape(said))
        return
    if what in ("enable", "disable") and extra:
        ui.warn(f"/provider {what} does not know {ui.escape(' '.join(extra)[:60])}. Usage: /provider {what} <provider>")
        return
    if what == "disconnect" and any(w != "--yes" for w in extra):
        bad = next(w for w in extra if w != "--yes")
        ui.warn(f"/provider disconnect does not know {ui.escape(bad[:60])}. Usage: /provider disconnect <provider> [--yes]")
        return
    if what == "test":
        if bad_flag := [w for w in extra if w.startswith("-") and w != "--yes"]:
            ui.warn(f"/provider test does not know {ui.escape(bad_flag[0][:60])}. Usage: /provider test [<provider>] [<model id>] [--yes]")
            return
        non_flags = [w for w in extra if w != "--yes"]
        if len(non_flags) > 1:
            ui.warn(f"/provider test does not know {ui.escape(' '.join(non_flags[1:])[:60])}. Usage: /provider test [<provider>] [<model id>] [--yes]")
            return
    if what == "status" and pid is None:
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
            said = models_ui.status_line(p, adapters.status(p))
            if p == "ollama" and not adapters.disabled(p):
                from swarm import local_ai
                said = f"{said}. {local_ai.hint()}" if local_ai.hint() else said
            ui.info(ui.escape(said))
        elif what == "test":
            agreed = "--yes" in extra
            model = next((w for w in extra if w != "--yes"), "").removeprefix(f"{p}/").removeprefix(f"{p}:")
            if models_ui.needs_an_answer(p) and (not ui.INTERACTIVE or busy()) and not agreed:
                ui.warn(f"Testing {name} sends one word to a model, which can cost a very small amount. Add --yes to do it.")
            else:
                models_ui.test_provider(p, model, active=runner.harness.model_name, agreed=agreed, say=models_ui._say(ui.console))
        elif what == "refresh":
            models, problem = catalog.provider_models(p, refresh=True) if adapters.ready(p) else ([], f"{name}: {adapters.status(p).state}")
            (ui.warn if problem else ui.ok)(ui.escape(problem) if problem else f"{name}: {len(models)} models")
        elif what == "usage":
            try:
                lines = adapters.ADAPTERS[p].used() if adapters.ready(p) else None
            except adapters.Refusal as exc:
                ui.warn(f"{name}: {ui.escape(_exc_text(exc))}")
                continue
            if lines:
                told = True
                ui.info(ui.escape(f"{name}: " + " · ".join(f"{k} {v}" for k, v in lines)))
            elif pid:
                ui.info(f"{name} does not tell its usage to programs. /cost shows what this chat used." if adapters.ready(p)
                        else f"{name}: {adapters.status(p).state}")
        elif what in ("enable", "disable"):
            try:
                adapters.set_enabled(p, what == "enable")
            except OSError as exc:
                ui.warn(f"{name} was not changed. The settings could not be saved: {ui.escape(exc.strerror or str(exc))}")
                return
            _say_kept_config()
            ui.ok(f"{name} is {'on' if what == 'enable' else 'off. Its key is kept'}.")
            if what == "disable":
                _still_used(p, name)
        elif what == "disconnect":
            if (not ui.INTERACTIVE or busy()) and "--yes" not in extra:
                ui.warn(f"This deletes the saved key of {name}. Add --yes to do it.")
                return
            if "--yes" not in extra and (ask_text(f"Delete the saved key and address of {name}? [y/N]") or "").strip().lower() not in ("y", "yes"):
                ui.info("Nothing was changed.")
                return
            try:
                gone = adapters.disconnect(p)
            except vault.VaultError as exc:
                ui.warn(f"{ui.escape(_exc_text(exc))} The key was not removed.")
                return
            except OSError as exc:
                ui.warn(f"{name} was not changed, the key is still there: {ui.escape(exc.strerror or str(exc))}")
                return
            _say_kept_config()
            catalog.forget_list(p)
            still = adapters.ADAPTERS[p].entry.env_var and adapters.ADAPTERS[p].key()
            ui.ok((f"{name}: the saved settings are deleted." if gone else f"{name}: nothing was saved.")
                  + (" A key from the environment or .env still applies." if still else ""))
            if gone and not still:
                _still_used(p, name)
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
        for path, why in [(p, w) for p, w in skills.skipped.items() if Path(p).is_file()][:8]:
            ui.warn(f"Not used: {ui.escape(path)}: {ui.escape(why)}")
    elif words[0].lower() == "audit":
        if len(words) > 1:
            ui.warn(f"/skills audit does not know {ui.escape(' '.join(words[1:])[:60])}. Usage: /skills audit")
            return
        rep = skills.audit_skills(runner.harness.workspace.root, budget=runner.harness.ce.budget)
        ui.show_skills_audit(rep)
    elif words[0].lower() == "new":
        try:
            name, desc, how = _parse_new_skill(_tokens(arg)[1:])
        except ValueError as exc:
            ui.warn(f"{exc} Usage: /skills new <name> [--project] [--fork] [--manual] [--agent <a>] [--model <m>] [--tools t1,t2] [--paths globs] <desc>")
            return
        try:
            created = skills.create_skill_file(
                name, desc or f"Custom skill {name}.", root=runner.harness.workspace.root, **how)
            ui.ok(f"Created skill `{created.parent.name}` at {ui.escape(str(created))}")
            typed = f"/{created.parent.name}"
            if typed in COMMANDS or typed in ALIASES or typed in ARG_ALIASES:
                ui.warn(f"{typed} is a command of swax, so typing it does not start this skill. Give its folder another name.")
        except FileExistsError as exc:
            ui.error(f"There is already a skill `{ui.escape(name)}`: {ui.escape(_exc_text(exc))}")
        except Exception as exc:
            ui.error(f"Could not create skill: {ui.escape(_exc_text(exc))}")
    elif words[0].lower() in ("add", "on", "off") and len(words) > 1:
        sub = words[0].lower()
        allowed_flags = {"--project"} if sub == "add" else set()
        if unknown := [w for w in words[1:] if w.startswith("-") and w not in allowed_flags]:
            ui.warn(f"/skills {sub} does not know {ui.escape(unknown[0])}. Usage: /skills {sub} <name>{' [--project]' if sub == 'add' else ''}")
            return
        names = [w for w in words[1:] if not w.startswith("-")]
        if not names:
            ui.warn(f"Which skill? Usage: /skills {sub} <name>. /skills shows them.")
            return
        _change_skill(sub, names, "--project" in words)
    elif words[0].lower() in ("add", "on", "off"):
        ui.warn(f"Which skill? Usage: /skills {words[0].lower()} <name>. /skills shows them.")
    else:
        ui.show_skill_search(skills.search_skills(arg.strip(), limit=15))


def cmd_lsp(arg):
    """/lsp: what lays out and checks the files swax writes. /lsp install <name> puts a server into ~/.swax/servers."""
    from swarm.tools import lsp
    words = arg.split()
    if words and words[0].lower() in ("install", "all"):
        words[0] = words[0].lower()
    if words[:1] == ["install"]:
        done = set()
        for name in words[1:]:
            try:
                server = lsp.meant(name)
                if server.name in done:
                    continue
                done.add(server.name)
                if server.get.startswith(("npm:", "pip:")):
                    ui.info(f"Downloading {server.name} into {ui.escape(str(lsp.own_folder()))} ...")
                ui.ok(f"{ui.escape(lsp.install(server.name))} is ready. All your projects use it.")
            except (ValueError, OSError) as exc:
                ui.error(ui.escape(_exc_text(exc)))
        if not words[1:]:
            ui.warn("Which one? /lsp all shows them. Example: /lsp install typescript")
        return
    if words and words != ["all"]:
        ui.warn(f"/lsp does not know {ui.escape(' '.join(words)[:60])}. Usage: /lsp [all | install <name>]")
        return
    here = lsp.suffixes_in(runner.harness.workspace.root)
    rows = [s for s in lsp.state() if words[:1] == ["all"] or s.server or here & set(s.suffixes)]
    ui.show_lsp(rows, here, lsp.on(), runner.harness.ce.edits is not None and runner.harness.ce.edits.editor is not None)


def _change_skill(what, names, project):
    for name in dict.fromkeys(names):
        try:
            name = skills.called(name)
            if what == "add" and name in skills.catalog().off:
                ui.warn(f"{ui.escape(name)} is turned off. /skills on {ui.escape(name)} turns it on, then it can be added.")
                continue
            if what == "add":
                target = skills.add(name, project=project)
                ui.ok(f"{ui.escape(name)} is now in {ui.escape(str(target))}. " + ("Everyone who gets this project has it." if project else "All your projects use it."))
                if skills.catalog().paths.get(name) != target / "SKILL.md":
                    ui.info(f"Your own {name} in {ui.escape(str(skills.catalog().paths[name].parent))} still comes first." if name in skills.catalog().paths
                            else f"{name} is turned off. /skills on {name} turns it on.")
            else:
                skills.turn(name, what == "on")
                ui.ok(("All skills that come with swax are" if name == skills.SHIPPED else f"{name} is") + f" {what}, in all projects.")
        except KeyError:
            ui.error(f"There is no skill {ui.escape(name[:80])}. /skills <words> searches them.")
        except FileExistsError as exc:
            ui.warn(f"{ui.escape(name)} is already in {ui.escape(_exc_text(exc))}. Nothing was changed.")
        except OSError as exc:
            ui.error(f"{ui.escape(name)} was not changed: {ui.escape(exc.strerror or _exc_text(exc))}")
    _say_kept_config()


def cmd_tools(arg):
    from swarm.meaning import client as _meaning
    from swarm.tools import computer as _computer

    if arg.strip():
        ui.warn(f"/tools does not know {ui.escape(arg.strip()[:60])}. Usage: /tools")
        return
    rows = runner.harness.toolbox.describe()
    for row in rows:                                       # there, but the model does not see them while they are off
        if row["name"] == "computer" and not _computer.on():
            row["tools"] = ["off · /computer turns it on"]
        elif _meaning.TOOL in row["tools"] and not _meaning.on():
            row["tools"] = [f"{t} (off · /find turns it on)" if t == _meaning.TOOL else t for t in row["tools"]]
    ui.show_tools(rows, ["search_skills", "read_skill", "write_todos"])


def cmd_spawn(arg):
    usage = "Usage: /spawn <name> [model] [--worktree]"
    words = _split(arg)
    if not words:
        ui.warn(usage)
        return
    if unknown := [w for w in words if w.startswith("-") and w.lower() != "--worktree"]:
        ui.warn(f"/spawn does not know {ui.escape(unknown[0])}. {usage}")
        return
    worktree = len(words) != len(words := [w for w in words if w.lower() != "--worktree"])
    if not words:
        ui.warn(usage)
        return
    if len(words) > 2:
        ui.warn(f"Too many words: {ui.escape(repr(' '.join(words[2:])))}. {usage}")
        return
    if len(words[0]) > 60:
        ui.warn(f"This name is too long: 60 characters at most. {usage}")
        return
    if len(words) > 1 and (problem := _check_model_spec(words[1])):
        ui.warn(problem)
        return
    if len(words) > 1:
        words[1] = _parse_choice(words[1])
    try:
        session = runner.spawn(words[0], words[1] if len(words) > 1 else None, worktree)
    except Exception as exc:
        ui.error(f"Could not start {ui.escape(words[0])}: {ui.escape(_exc_text(exc))}")
        return
    ui.ok(f"{ui.escape(session.name)} is ready. Give it work with /to {ui.escape(session.name)} <task>.")


def cmd_agents(arg):
    """Live agent node map (`/agents`), or manage custom subagent definitions (`list`, `show`, `new`)."""
    raw = (arg or "").strip()
    if raw:
        from swarm.context import agents_def as _agents_def
        from swarm.security import trust as _trust

        usage = "Usage: /agents [view | list | show <name> | new <name> [--project|--user] <description>]"
        words = raw.split()
        sub = words[0].lower()
        root = runner.harness.workspace.root
        if sub == "view":
            if len(words) > 1:
                ui.warn(f"/agents view does not know {ui.escape(words[1])}. {usage}")
                return
            cmd_view("")
            return
        if sub == "list":
            if len(words) > 1:
                ui.warn(f"/agents list does not know {ui.escape(words[1])}. {usage}")
                return
            for wrong in _agents_def.mistakes(root):
                ui.warn(ui.escape(wrong))
            found = _agents_def.discover_agents(root)
            untrusted = []
            if not _trust.trusted(root):
                from swarm import paths as _paths
                untrusted = [p.stem for d in _paths.project_agent_dirs(root) if d.is_dir()
                             for p in sorted(d.glob("*.md")) if p.is_file()]
            if not found and not untrusted:
                ui.info("No agents found.")
                return
            ui.show_agent_profiles(found, untrusted=untrusted)
            return
        if sub == "show":
            if len(words) != 2 or words[1].startswith("-"):
                ui.warn(f"Usage: /agents show <name>. {usage}")
                return
            target = words[1]
            a = _agents_def.get_agent(target, root)
            if a is None and target in runner.hub.sessions:
                ui.info(f"`{ui.escape(target)}` is a running agent, not a saved profile. `/bg peek {ui.escape(target)}` shows what it does, "
                        "`/view` shows all that run. `/agents list` shows the saved profiles.")
                return
            if a is None:
                ui.warn(f"Unknown agent {ui.escape(repr(target))}. Use `/agents list` to see available agents.")
                return
            ui.show_agent_profile(a)
            return
        if sub == "new":
            if len(words) < 2 or words[1].startswith("-"):
                ui.warn(f"Usage: /agents new <name> [--project|--user] <description>. {usage}")
                return
            name = words[1]
            rest = words[2:]
            scope = "user"
            desc_words: list[str] = []
            for w in rest:
                if w.lower() == "--project" and not desc_words:
                    scope = "project"
                elif w.lower() == "--user" and not desc_words:
                    scope = "user"
                elif w.startswith("-") and not desc_words:
                    ui.warn(f"/agents new does not know {ui.escape(w)}. {usage}")
                    return
                else:
                    desc_words.append(w)
            desc = " ".join(desc_words).strip() or f"Specialized {name} subagent."
            try:
                created = _agents_def.create_agent_file(name, desc, project=(scope == "project"), root=root)
                ui.ok(f"Created agent `{ui.escape(created.stem)}` at {ui.escape(str(created))}")
                if created.stem in _agents_def.builtin_agents():
                    ui.info(f"It is used instead of the built-in `{ui.escape(created.stem)}` from now on.")
            except Exception as exc:
                ui.error(f"Could not create agent: {ui.escape(_exc_text(exc))}")
            return
        ui.warn(usage)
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


def cmd_view(arg):
    """Open the interactive Agent View dashboard (Needs Input · Working · Completed)."""
    from swarm.cli import agent_view

    if (arg or "").strip():
        ui.warn(f"/view does not know {ui.escape(arg.strip()[:60])}. Usage: /view")
        return
    if not ui.INTERACTIVE:
        items = agent_view.collect_items(runner)
        agent_view.render_snapshot(items, console=ui.console)
        return
    result = agent_view.open_agent_view(runner, dispatch_cb=lambda t: _dispatch_bg_in_hub(t))
    if result and result.get("action") == "attach":
        it = result["item"]
        body = "\n".join(it.peek_lines) if it.peek_lines else "(no output yet)"
        ui.info(f"[bold cyan]Attached view: {ui.escape(str(it.id))}[/] ({ui.escape(str(it.status_label))})\n{ui.escape(body)}")
        if it.source == "hub" and not it.is_main:
            ui.info(f"[dim]Send follow-ups with `/to {ui.escape(str(it.id))} <msg>` or merge worktree with `/merge {ui.escape(str(it.id))}`.[/]")


def _strange(words, *known, usage):
    """Says so when a word looks like an option and is none. Else it would become a part of the task, and a model would start on it."""
    odd = next((w for w in words if w.startswith("--") and w not in known), None)
    if odd:
        ui.warn(f"There is no option {ui.escape(odd[:40])}. Usage: {usage}")
    return odd is not None


def _options(words):
    """The options in front of a task. What comes later belongs to the task: "add an option --json to app.py"."""
    return words[:next((n for n, w in enumerate(words) if not w.startswith("--")), len(words))]


def cmd_bg(arg):
    """Dispatch a background agent (`/bg <task>`) or open Agent View (`/bg`)."""
    from swarm import bg_agents
    from swarm.cli import agent_view

    usage = "Usage: /bg [--detach] [--worktree|--no-worktree] [--agent <name>] [--model <spec>] <task>  |  /bg [list|peek <id>|stop <id>|prune]"
    raw = (arg or "").strip()
    if not raw:
        cmd_view("")
        return
    words = raw.split()
    sub = words[0].lower()
    if sub == "list":
        if len(words) > 1:
            ui.warn(f"/bg list does not know {ui.escape(words[1])}. {usage}")
            return
        agent_view.render_snapshot(agent_view.collect_items(runner), console=ui.console)
        return
    if sub == "prune":
        if len(words) > 1:
            ui.warn(f"/bg prune does not know {ui.escape(words[1])}. {usage}")
            return
        n = bg_agents.prune_records()
        ui.ok(f"Pruned {n} finished background agent record(s).")
        return
    if sub in ("peek", "stop") and len(words) == 1:
        ui.warn(f"Which agent? Usage: /bg {sub} <id>. /bg list shows them.")
        return
    if sub == "peek":
        if len(words) != 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /bg peek <id>. {usage}")
            return
        target = words[1]
        items = agent_view.collect_items(runner)
        hit = next((it for it in items if it.id.lower() == target.lower()), None)
        if hit is None:
            ui.warn(f"No active or background agent named {ui.escape(repr(target))}.")
            return
        ui.show_agent_peek(hit)
        return
    if sub == "stop":
        if len(words) != 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /bg stop <id>. {usage}")
            return
        target = words[1].lower()
        if target in ("main", runner.name):
            ui.info("This is the chat here: /stop ends its work.")
            return
        if target in runner.hub.sessions:
            runner.send_to(target, "stop", "")
            ui.ok(f"Sent stop to Hub agent `{ui.escape(target)}`.")
            return
        before = bg_agents.load_record(target)
        try:
            rec = bg_agents.stop_record(target)
        except RuntimeError as exc:
            ui.warn(f"`{ui.escape(target)}` was not ended: {ui.escape(str(exc))}.")
            return
        if before is not None and before.status not in ("working", "needs_input"):
            ui.info(f"`{ui.escape(target)}` is not working any more ({before.status}).")
            return
        if rec is not None:
            ui.ok(f"Stopped detached background agent `{ui.escape(target)}`.")
            return
        ui.warn(f"No running agent named {ui.escape(repr(target))}.")
        return

    detach = False
    worktree: bool | str = "auto"
    agent_name = ""
    model_spec: str | None = None
    prompt_words: list[str] = []
    places = [m.start() for m in re.finditer(r"\S+", raw)]
    i = 0
    while i < len(words):
        w = words[i] if prompt_words or not words[i].startswith("-") else words[i].lower()
        if w == "--detach" and not prompt_words:
            detach = True
        elif w == "--no-worktree" and not prompt_words:
            worktree = False
        elif w == "--worktree" and not prompt_words:
            worktree = True
        elif w == "--agent" and not prompt_words and i + 1 < len(words):
            agent_name = words[i + 1]
            i += 1
        elif w == "--model" and not prompt_words and i + 1 < len(words):
            model_spec = words[i + 1]
            i += 1
        elif w.startswith("-") and not prompt_words:
            ui.warn(f"There is no option {ui.escape(words[i][:40])}, or its value is missing. Usage: /bg [--detach] [--worktree|--no-worktree] [--agent <name>] [--model <spec>] <task>")
            return
        else:
            prompt_words.append(raw[places[i]:])        # the rest is the task, with its lines and spaces
            break
        i += 1
    task = " ".join(prompt_words).strip()
    if not task:
        ui.warn(usage)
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
        ui.error(f"Could not launch background agent: {ui.escape(_exc_text(exc))}")


def cmd_team(arg):
    """Agent Teams: lead + autonomous teammates, shared task dependencies, mailboxes, plan approval, delegate mode & shutdown."""
    tm = runner.hub.team
    raw = (arg or "").strip()
    words = raw.split()
    sub = words[0].lower() if words else "status"

    if sub in ("", "status"):
        if len(words) > 1:
            ui.warn(f"/team status does not know {ui.escape(' '.join(words[1:])[:60])}. Usage: /team status")
            return
        info = tm.status_summary()
        if not info["active"]:
            ui.info("No active Agent Team. Start one with `/team create <name> [--delegate] [--auto-claim]`.")
            return
        ui.show_team_status(info, runner_name=runner.name)
        return

    if sub == "create":
        if len(words) < 2 or words[1].startswith("-"):
            ui.warn("Usage: /team create <name> [--delegate] [--auto-claim]")
            return
        tname = words[1]
        extra = [w.lower() for w in words[2:]]
        if bad := [w for w in extra if w not in ("--delegate", "--auto-claim")]:
            ui.warn(f"/team create does not know {ui.escape(bad[0][:60])}. Usage: /team create <name> [--delegate] [--auto-claim]")
            return
        delegate = "--delegate" in extra
        auto_claim = "--auto-claim" in extra
        try:
            tm.create(tname, lead=runner.name, delegate_mode=delegate, auto_claim=auto_claim)
            ui.ok(f"Created Agent Team `{ui.escape(tm.name)}`" + (" in Delegate Mode (lead coordination-only)" if delegate else "") + ".")
        except Exception as exc:
            ui.error(f"Could not create team: {ui.escape(_exc_text(exc))}")
        return

    if sub == "spawn":
        if len(words) < 2 or words[1].startswith("-"):
            ui.warn("Usage: /team spawn <name> [--plan] [--no-worktree] [--agent <profile>] [--model <spec>] [role]")
            return
        mname = words[1]
        req_plan, wt, agent_p, mspec = False, True, "", ""
        role_words: list[str] = []
        i = 2
        cut = 2                                     # where the role begins, when nothing but options stands before it
        while i < len(words):
            w = words[i].lower() if words[i].startswith("--") else words[i]
            cut = i if not role_words else cut
            if w == "--plan":
                req_plan = True
            elif w == "--no-worktree":
                wt = False
            elif w == "--worktree":
                wt = True
            elif w == "--agent":
                if i + 1 >= len(words) or words[i + 1].startswith("-"):
                    ui.warn("Usage: /team spawn <name> [--plan] [--no-worktree] [--agent <profile>] [--model <spec>] [role]")
                    return
                agent_p = words[i + 1]
                i += 1
            elif w == "--model":
                if i + 1 >= len(words) or words[i + 1].startswith("-"):
                    ui.warn("Usage: /team spawn <name> [--plan] [--no-worktree] [--agent <profile>] [--model <spec>] [role]")
                    return
                mspec = words[i + 1]
                i += 1
            elif w.startswith("--") and not role_words:
                ui.warn(f"/team spawn does not know {ui.escape(w[:60])}. Usage: /team spawn <name> [--plan] [--no-worktree] [--agent <profile>] [--model <spec>] [role]")
                return
            else:
                role_words.append(w)
            i += 1
        if mspec:
            if problem := _check_model_spec(mspec):
                ui.warn(ui.escape(problem))
                return
            mspec = _parse_choice(mspec)
        role = " ".join(role_words).strip()
        if role_words == words[cut:]:               # as it was typed: it can hold code
            role = re.sub(rf"^(?:\s*\S+){{{cut}}}", "", raw).strip()
        try:
            m = runner.call(tm.spawn_teammate(
                mname, role=role, agent=agent_p, model=mspec, worktree=wt, require_plan=req_plan,
                initial_task=f"Start now with your part: {role}\nThe shared tasks are on the board: claim those that belong to your part, "
                             "one after the other, and complete them there." if role else "",
            ), timeout=120)
            ui.ok(f"Spawned teammate `{ui.escape(m.name)}`" + (f" ({ui.escape(m.branch)})" if m.branch else "") + (" [plan approval required]" if m.require_plan else "") + ".")
            if not role and not tm.auto_claim:
                ui.info(f"It waits for you: `/to {ui.escape(m.name)} <what to do>`, or `/team broadcast <message>` for all.")
        except Exception as exc:
            ui.error(f"Could not spawn teammate: {ui.escape(_exc_text(exc))}")
        return

    if sub == "task":
        rest_words = words[1:]
        deps: list[str] = []
        title_words: list[str] = []
        i = 0
        while i < len(rest_words):
            w = rest_words[i]
            if not title_words and w.startswith("--") and (
                    w.lower() not in ("--after", "--depends") or i + 1 >= len(rest_words) or rest_words[i + 1].startswith("-")):
                title_words.clear()
                break
            if w.lower() in ("--after", "--depends") and i + 1 < len(rest_words):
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
            ui.ok(f"Added task `{ui.escape(t.task_id)}`: {ui.escape(t.title)}{ui.escape(dep_s)}")
        except Exception as exc:
            ui.error(ui.escape(_exc_text(exc)))
        return

    if sub == "broadcast":
        msg = raw[len("broadcast"):].strip()
        if not msg:
            ui.warn("Usage: /team broadcast <message>")
            return
        if not tm.members:
            ui.warn("There is nobody to tell it to. Add a teammate first: /team spawn <name> <role>")
            return
        targets = tm.broadcast(runner.name, msg, wake=True)
        ui.ok(f"Broadcast delivered to: {ui.escape(', '.join(targets)) or 'no active teammates'}.")
        return

    if sub == "mail":
        if len(words) > 1:
            ui.warn(f"/team mail does not know {ui.escape(' '.join(words[1:])[:60])}. Usage: /team mail")
            return
        msgs = tm.read_mailbox(runner.name, unread_only=False)
        if not msgs:
            ui.info("Lead mailbox is empty.")
            return
        ui.show_team_mail(msgs)
        return

    if sub == "delegate":
        if len(words) > 2:
            ui.warn("Usage: /team delegate [on | off]")
            return
        val = words[1].lower() if len(words) == 2 else ("off" if tm.delegate_mode else "on")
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
            ui.ok(f"Plan `{ui.escape(p.plan_id)}` ({ui.escape(p.author)}) marked {ui.escape(p.status)}.")
        except Exception as exc:
            ui.error(ui.escape(_exc_text(exc)))
        return

    if sub == "shutdown":
        if len(words) < 2:
            ui.warn("Usage: /team shutdown <member> [reason]")
            return
        target = next((n for n in runner.hub.sessions if n.lower() == words[1].lower()), words[1])
        reason = " ".join(words[2:]).strip()
        try:
            req = tm.request_shutdown(target, reason=reason, sender=runner.name)
            ui.ok(f"Sent graceful shutdown request `{ui.escape(req.req_id)}` to `{ui.escape(target)}`.")
        except Exception as exc:
            ui.error(ui.escape(_exc_text(exc)))
        return

    if sub == "cleanup":
        extra = [w.lower() for w in words[1:]]
        if bad := [w for w in extra if w != "--force"]:
            ui.warn(f"/team cleanup does not know {ui.escape(bad[0][:60])}. Usage: /team cleanup [--force]")
            return
        force = "--force" in extra
        try:
            res = runner.call(tm.cleanup(force=force), timeout=60)
            if res["cleaned"]:
                ui.ok(f"Cleaned up team `{ui.escape(res['team'])}` (closed: {ui.escape(', '.join(res['closed'])) or 'none'}).")
            else:
                ui.info("No active team to clean up.")
        except Exception as exc:
            ui.error(ui.escape(_exc_text(exc).replace("pass force=True", "use `/team cleanup --force`")))
        return

    ui.warn("Usage: /team [status | create <name> [--delegate] | spawn <name> [--plan] <role> | task [--after T1] <title> | broadcast <msg> | mail | delegate [on|off] | approve|reject <plan_id> | shutdown <member> | cleanup [--force]]")


def cmd_rename(arg):
    """Rename this session for cross-session messaging (`/rename <name>`)."""
    usage = "Usage: /rename <new-name>"
    words = (arg or "").strip().split()
    if not words:
        bridge = getattr(runner.hub, "cross_session", None)
        cur = bridge.name if bridge is not None else "(not registered)"
        ui.info(f"Current cross-session name: [bold cyan]{ui.escape(str(cur))}[/]. Rename with `/rename <new-name>`.")
        return
    if words[0].startswith("-"):
        ui.warn(f"/rename does not know {ui.escape(words[0])}. {usage}")
        return
    if len(words) > 1:
        ui.warn(f"/rename takes one name, not {ui.escape(repr(' '.join(words)))}. {usage}")
        return
    name = words[0]
    try:
        renamed = str(runner.rename_session(name))
        ui.ok(f"Session renamed to [bold cyan]{ui.escape(str(renamed))}[/]. Other local terminals can now reach it with `@{ui.escape(str(renamed))}` or `send_message(to='{ui.escape(str(renamed))}', ...)`.")
        from swarm.cross_session import MAX_NAME_CHARS, normalize_session_name
        if (could := normalize_session_name(name)) != renamed:
            ui.info(f"Another window already has the name {ui.escape(could)}.")
        elif renamed != name.lower():
            ui.info(f"A name has up to {MAX_NAME_CHARS} letters (a to z), digits, - and _.")
    except Exception as exc:
        ui.error(f"Could not rename session: {ui.escape(_exc_text(exc))}")


def cmd_peers(arg):
    """List reachable local Hub agents, other `swax` terminals on this PC, and Swax Network peers (`/peers [send <session> <msg>]`)."""
    from swarm.cross_session import discover_local_sessions, find_local_session, send_cross_session_message

    usage = "Usage: /peers [send <session> <message>]"
    raw = (arg or "").strip()
    words = raw.split()
    bridge = getattr(runner.hub, "cross_session", None)
    my_inst = bridge.instance_id if bridge is not None else ""
    my_name = bridge.name if bridge is not None else "main"

    if words and words[0].lower() == "send":
        if len(words) < 3 or words[1].startswith("-"):
            ui.warn(f"Usage: /peers send <session> <message>. {usage}")
            return
        target = words[1]
        parts = raw.split(None, 2)
        msg = parts[2].strip() if len(parts) >= 3 else ""
        peer = find_local_session(target, exclude_instance=my_inst)
        if peer is None:
            bare = target.removeprefix("session:").removeprefix("@").lower()
            if bare == my_name.lower() and bridge is not None:
                ui.warn(f"{ui.escape(my_name)} is this window. Type to it directly.")
                return
            if "#" in target:
                ui.warn(f"{ui.escape(target)} is somebody on the Swax Network: /chat {ui.escape(target)}")
                return
            if any(s.name.lower() == bare for s in runner.team() if not s.sandboxed):
                ui.warn(f"{ui.escape(bare)} is an agent in this window: /to {ui.escape(bare)} <task>")
                return
            near = difflib.get_close_matches(bare, [p.name for p in discover_local_sessions(exclude_instance=my_inst)], n=1)
            ui.warn(f"No live local swax session named {ui.escape(repr(target))}. "
                    + (f"Did you mean `{ui.escape(near[0])}`?" if near else "Run `/peers` to list reachable sessions."))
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
                how = "it is working and reads it at its next step" if res.get("delivered") == "btw" else "it starts on it now"
                ui.ok(f"Sent cross-session message to `{ui.escape(str(peer.name))}`: {how}.")
            else:
                ui.error(f"Delivery failed: {ui.escape(str(res.get('error')))}")
        except (ConnectionError, TimeoutError):
            ui.error(f"Could not message `{ui.escape(str(peer.name))}`: it does not answer. Its window may just have been closed.")
        except Exception as exc:
            ui.error(f"Could not message `{ui.escape(str(peer.name))}`: {ui.escape(_exc_text(exc))}")
        return

    if words:
        ui.warn(f"/peers does not know {ui.escape(words[0])}. {usage}")
        return

    helpers = [
        {"name": s.name, "state": "working" if s.busy else f"idle ({s.last_outcome or 'ready'})", "model": s.harness.model_name}
        for s in runner.team() if not s.sandboxed and s.name != runner.name
    ]
    others = discover_local_sessions(exclude_instance=my_inst)
    net_addr = None
    net_peers = []
    node = runner.network
    if node is not None and node.connected:
        net_addr = node.identity.address
        try:
            net_peers = [p for p in runner.net_peers() if p.get("address") != node.identity.address]
        except Exception:
            net_peers = []
    ui.show_peers(my_name, runner.harness.workspace.root, helpers, others, net_addr=net_addr, net_peers=net_peers)


def _first_word(text: str) -> tuple[str, str]:
    """The first word, and the rest as it was typed: lines and spaces in it can be code."""
    parts = text.strip().split(None, 1)
    return parts[0] if parts else "", parts[1] if len(parts) > 1 else ""


def _agent_called(typed: str) -> str:
    """The agent of this window that is meant: @Scout is scout."""
    bare = typed.removeprefix("@")
    names = list(runner.hub.sessions)
    return next((n for n in names if n == bare), None) or next((n for n in names if n.lower() == bare.lower()), typed)


def _no_agent(name: str) -> str:
    there = [s.name for s in runner.team() if not s.sandboxed and s.name != "main"]
    near = difflib.get_close_matches(name.lower().removeprefix("@"), there, n=1)
    return (f"No agent is called {ui.escape(repr(name))}. "
            + (f"Did you mean {ui.escape(near[0])}?" if near else f"There are: {ui.escape(', '.join(there))}." if there else "/spawn <name> starts one."))


TO_KINDS = {"/steer": "steer", "/btw": "btw", "/followup": "followup", "/stop": "stop"}


def cmd_to(arg):
    usage = "Usage: /to <agent> <task>   or   /to <agent> /steer|/btw|/followup <msg>   or   /to <agent> /stop"
    name, text = _first_word(arg)
    word, rest = _first_word(text)
    kind = TO_KINDS.get(word.lower())
    text = rest if kind else text
    kind = kind or "prompt"
    if not name or (not text and kind != "stop"):
        ui.warn(usage)
        return
    if name.startswith("-"):
        ui.warn(f"/to does not know {ui.escape(name)}. {usage}")
        return
    if kind == "stop" and text:
        ui.warn(f"/to {ui.escape(name)} /stop does not know {ui.escape(text[:40])}. {usage}")
        return
    name = _agent_called(name)
    if name == "main":
        ui.warn("Type to main directly.")
        return
    if name not in runner.hub.sessions:
        ui.warn(_no_agent(name))
        return
    if kind == "prompt" and re.fullmatch(r"/[A-Za-z-]+", word) and (
            not rest or word.lower() in COMMAND_NAMES or difflib.get_close_matches(word.lower(), TO_KINDS, n=1, cutoff=0.8)):
        ui.warn(f"{ui.escape(word)} is not for an agent: only /steer, /btw, /followup and /stop are. {usage}")
        return
    if kind == "prompt" and runner.hub.sessions[name].busy:
        ui.warn(f"{ui.escape(name)} is still working. /to {ui.escape(name)} /followup <task> does it afterwards, /steer <msg> changes what it does now.")
        return
    try:
        result = runner.send_to(name, kind, text)
    except Exception as exc:
        ui.error(ui.escape(_exc_text(exc)))
        return
    if kind == "prompt":
        def done(f):
            if f.exception():
                ui.error(f"{ui.escape(name)}: {ui.escape(_exc_text(f.exception()))}")
        if result.done() and result.exception():
            done(result)                               # e.g. no such agent: report it, no "sent"
            return
        _when_done(result, done)
        ui.info(f"[dim]→ sent to {ui.escape(name)}[/]")
    elif kind == "stop":
        ui.ok(f"Sent stop to {ui.escape(name)}.") if result else ui.info(f"{ui.escape(name)} is idle.")
    elif result:
        ui.ok(f"Queued for {ui.escape(name)}: " + ("its next task." if kind == "followup" else "it reads it at its next step."))
    else:
        ui.warn(f"{ui.escape(name)} is idle, so nothing was queued. Send it a task: /to {ui.escape(name)} <task>")


def cmd_close(arg):
    usage = "Usage: /close <agent>  (not main)"
    words = (arg or "").strip().split()
    if not words or words[0].lower().removeprefix("@") == "main":
        ui.warn(usage)
        return
    if words[0].startswith("-"):
        ui.warn(f"/close does not know {ui.escape(words[0])}. {usage}")
        return
    if len(words) > 1:
        ui.warn(f"/close takes one agent name, not {ui.escape(repr(' '.join(words)))}. {usage}")
        return
    name = _agent_called(words[0])
    if name not in runner.hub.sessions:
        ui.warn(_no_agent(name))
        return
    try:
        runner.send_to(name, "close")
    except Exception as exc:
        ui.error(ui.escape(_exc_text(exc)))


def _tasks_of(text: str) -> list[str]:
    """The tasks between the | signs. One in `code`, in "quotes" or in || belongs to its task."""
    parts, start = [], 0
    for m in re.finditer(r'```.*?```|`[^`\n]*`|"[^"\n]*"|\|{2,}|\|', text, re.S):
        if m[0] == "|":
            parts.append(text[start:m.start()])
            start = m.end()
    return [p.strip() for p in (*parts, text[start:]) if p.strip()]


def cmd_swarm(arg):
    """Launch N parallel workers in one shot!

    Usage: /swarm [--worktree] [--keep-open] [--model <spec>] <task1> | <task2> [| <task3> ...]
    Optional worker naming: /swarm --worktree api: build /health | tests: write health tests
    """
    raw = arg.strip()
    if not raw:
        ui.show_swarm_help()
        return
    worktree = False
    auto_close = True
    model = None
    tokens = raw.split()
    idx = 0
    how = "/swarm [--worktree] [--keep-open] [--model <spec>] <task 1> | <task 2>"
    while idx < len(tokens):
        tok = tokens[idx].lower()
        if tok == "--worktree":
            worktree = True
            idx += 1
        elif tok == "--keep-open":
            auto_close = False
            idx += 1
        elif tok == "--model":
            if idx + 1 >= len(tokens) or tokens[idx + 1].startswith("-"):
                ui.warn(f"Which model? Usage: {how}")
                return
            model = tokens[idx + 1]
            idx += 2
        else:
            break
    if idx < len(tokens) and tokens[idx].startswith("-"):
        ui.warn(f"/swarm does not know {ui.escape(tokens[idx][:60])}. Usage: {how}")
        return
    if model:
        if problem := _check_model_spec(model):
            ui.warn(ui.escape(problem))
            return
        model = _parse_choice(model)
    body = re.sub(rf"^(?:\s*\S+){{{idx}}}", "", raw).strip()                     # as it was typed: it can hold code
    chunks = _tasks_of(body)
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
            if cand and re.fullmatch(r"[A-Za-z0-9_-]{1,20}", cand) and rest_text.strip() and not rest_text.startswith("//") \
                    and not (len(cand) == 1 and rest_text[0] in "\\/"):                 # C:\x is a file, not a worker
                name, task_text = cand, rest_text.strip()
        tasks.append({"name": name, "task": task_text})

    ui.info(f"[magenta]Launching {len(tasks)} parallel worker(s)[/]" + (" (git worktrees)" if worktree else "") + "…")
    try:
        results = runner.run_swarm(tasks, worktree=worktree, model=model, auto_close=auto_close)
    except Exception as exc:
        ui.error(f"Swarm error: {ui.escape(_exc_text(exc))}")
        return
    ui.show_swarm_results(results)


def cmd_merge(arg):
    """Preview or safely merge a helper agent's git worktree branch (`swax/<name>`) into main.

    Usage: /merge <agent> [--dry-run | --diff] [--squash] [--keep]
    """
    words = arg.split()
    if not words or words[0].startswith("-"):
        ui.warn("Usage: /merge <agent> [--dry-run | --diff] [--squash] [--keep]")
        return
    name = words[0].strip()
    allowed = {"--dry-run", "--diff", "diff", "preview", "--squash", "--keep"}
    if bad := [w for w in words[1:] if w.lower() not in allowed]:
        ui.warn(f"/merge does not know {ui.escape(bad[0][:60])}. Usage: /merge <agent> [--dry-run | --diff] [--squash] [--keep]")
        return
    flags = {w.lower() for w in words[1:]}
    dry_run = bool(flags & {"--dry-run", "--diff", "diff", "preview"})
    squash = "--squash" in flags
    cleanup = "--keep" not in flags

    if dry_run:
        try:
            info = runner.diff_agent(name)
        except Exception as exc:
            ui.error(ui.escape(_exc_text(exc)))
            return
        ui.show_merge_preview(info)
        return

    from swarm.cli import power_cmds as _pc
    from swarm.hub import kept_for
    try:
        res = runner.merge_agent(name, squash=squash, cleanup=cleanup)
    except Exception as exc:
        ui.error(f"Merge failed: {ui.escape(_exc_text(exc))}")
        return
    br = ui.escape(str(res["branch"]))
    if not res["merged"]:
        ui.info(f"Branch {br} had no new commits to merge." + (" Cleaned up." if res["cleaned"] else "") + ui.escape(kept_for(res)))
        return
    rc_cur, cur_br = _pc._git(runner.harness.workspace.root, "symbolic-ref", "--short", "HEAD", timeout=5)
    into = cur_br.strip() if rc_cur == 0 and cur_br.strip() else "main"
    how = "Squashed" if res["squash"] else "Merged"
    tail = " (worktree + branch cleaned up)" if res["cleaned"] else f" (branch {br} kept)"
    ui.ok(f"{how} {len(res['commits'])} commit(s) from {br} into {ui.escape(into)}{tail}.{ui.escape(kept_for(res))}")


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
        ui.ok(f"Added board task {ui.escape(task.task_id)}: {ui.escape(task.title)}")
        return
    if sub == "post" and len(words) >= 3:
        finding = board.post_finding(words[1], " ".join(words[2:]), author="user")
        ui.ok(f"Posted {ui.escape(finding.finding_id)} {ui.escape('[' + finding.topic + ']')} to swarm board.")
        return
    if sub == "clear":
        if len(words) > 1:
            ui.warn(f"/board clear does not know {ui.escape(' '.join(words[1:])[:60])}. Usage: /board [add <title> | post <topic> <note> | clear]")
            return
        board.clear()
        ui.ok("Cleared swarm board.")
        return
    ui.warn("Usage: /board [add <title> | post <topic> <note> | clear]")


def cmd_rewind(arg):
    """Time-travel checkpoints: /rewind [id [--all] | list | diff [id] | save [label]]"""
    from swarm.sessions import local_time
    usage = "Usage: /rewind [id [--all] | list | diff [id] | save [label]]"
    cp = runner.checkpoints
    words = _split(arg)
    if not words or words[0].strip().lower() in ("", "list"):
        if len(words) > 1:
            ui.warn(f"/rewind list does not know {ui.escape(words[1])}. {usage}")
            return
        recs = cp.list()
        if not recs:
            ui.info("No checkpoints yet. One is captured automatically before each turn, or run `/rewind save [label]`.")
            return
        ui.show_checkpoints(recs, local_time)
        return
    sub = words[0].lower()
    if sub.startswith("-"):
        ui.warn(f"/rewind does not know {ui.escape(words[0])}. {usage}")
        return
    rest = " ".join(words[1:]).strip()
    if sub == "save":
        try:
            rec = cp.create(runner.harness, label=rest or "manual", keep=True)
        except OSError as exc:
            ui.warn(f"Could not save checkpoint: {ui.escape(exc.strerror or str(exc))}")
            return
        ui.ok(f"Saved checkpoint {ui.escape(rec.cp_id)} ({rec.file_count} files, {rec.message_count} msgs).")
        return
    if sub == "diff":
        if len(words) > 2 or (len(words) == 2 and words[1].startswith("-")):
            bad = words[1] if len(words) == 2 and words[1].startswith("-") else words[2]
            ui.warn(f"/rewind diff does not know {ui.escape(bad)}. {usage}")
            return
        try:
            d = cp.diff(words[1] if len(words) == 2 else "latest", runner.harness)
        except (FileNotFoundError, OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
            return
        ui.show_checkpoint_diff(d)
        return
    everything = words[1:] == ["--all"]
    if len(words) > 1 and not everything:
        ui.warn(f"/rewind does not know extra argument {ui.escape(words[1])}. {usage}")
        return
    if runner.busy:
        ui.warn("Wait for the current turn to finish (or /stop) before rewinding.")
        return
    try:
        res = cp.rewind(words[0], runner.harness, everything=everything)
        ui.ok(f"Rewound to {ui.escape(res['cp_id'])} ({ui.escape(str(res['label']))}): "
              f"restored {res['files_restored']} file(s), removed {res['files_removed']} new file(s), "
              f"history={res['message_count']} msgs.")
        for names, what in ((res["kept"], "new, but too large or a link, so it was left where it is"), (res["failed"], "could not be changed")):
            if names:
                ui.warn(f"{len(names)} file(s) {what}: {ui.escape(', '.join(names[:8]))}{', …' if len(names) > 8 else ''}")
        if left := res["others"]:
            ui.warn(f"{len(left)} file(s) were also changed by another swax window that is or was open beside this one, so they were left as they are: "
                    f"{ui.escape(', '.join(left[:8]))}{', …' if len(left) > 8 else ''}. To put these back too: /rewind {ui.escape(res['cp_id'])} --all")
        ui.info(f"To take this back: /rewind {res['undo']}")
    except (FileNotFoundError, OSError, ValueError) as exc:
        ui.warn(ui.escape(_exc_text(exc)))


def cmd_remember(arg):
    """Save a durable project (or --global) memory rule loaded automatically in future sessions."""
    from swarm.context import memory as _memory

    words = arg.split()
    global_scope = False
    if words and words[0] == "--global":
        global_scope = True
        words = words[1:]
    if words and words[0].startswith("-"):
        ui.warn(f"/memory add does not know {ui.escape(words[0])}. Usage: /memory add [--global] <rule or convention to remember>")
        return
    rule = " ".join(words).strip()
    if not rule:
        ui.warn("Usage: /memory add [--global] <rule or convention to remember>")
        return
    scope = "global" if global_scope else "project"
    plain = " ".join(rule.split()).casefold()
    if any(" ".join(re.sub(r"^\[\d{4}-\d\d-\d\d\] ", "", saved).split()).casefold() == plain for saved in _memory.list_memories(runner.harness.workspace.root)[scope]):
        ui.info(f"This rule is already in the {scope} memory.")
        return
    try:
        path = _memory.remember(runner.harness.workspace.root, rule, global_scope=global_scope)
    except (OSError, ValueError) as exc:
        ui.warn(f"Could not save memory: {ui.escape(_exc_text(exc))}")
        return
    ui.ok(f"Saved {scope} memory -> {ui.escape(str(path))}")


def cmd_memory(arg):
    """Inspect, accept, or forget durable memories & episodic error fixes."""
    from swarm.context import learned_memory as _learned
    from swarm.context import memory as _memory

    usage = (
        "Usage: /memory [list | add [--global] <rule> | accept [--global] | dismiss | "
        "forget [--global] <idx|text> | episodes | forget-episode <idx|text> | clear-episodes | path]"
    )
    root = runner.harness.workspace.root
    words = arg.split()
    ep_tracker = getattr(runner.harness.ce, "episodes", None)
    if not words or words[0].lower() == "list":
        if len(words) > 1:
            ui.warn(f"/memory list does not know {ui.escape(words[1])}. {usage}")
            return
        mem = _memory.list_memories(root)
        eps = _learned.list_episodes(root)
        pending = ep_tracker.last_suggestion.to_dict() if (ep_tracker and ep_tracker.last_suggestion) else None
        if not mem["project"] and not mem["global"] and not pending:
            ep_hint = f" ({len(eps)} learned error fix(es) in `/memory episodes`.)" if eps else ""
            ui.info(f"No saved memories yet. Use `/memory add <rule>` or create `SWAX.md` in your repo root.{ep_hint}")
            return
        ui.show_memories(mem, episodes_count=len(eps), pending_suggestion=pending)
        for scope in _memory.too_long(root):
            ui.warn(f"The {scope} memory is too long: the model gets only its newest rules. Remove old ones with /memory forget{' --global' if scope == 'global' else ''} <#>.")
        return
    sub = words[0].lower()
    rest = " ".join(words[1:]).strip()
    if sub == "add":
        cmd_remember(rest)
        return
    if sub == "accept":
        if ep_tracker is None or ep_tracker.last_suggestion is None:
            ui.info("No pending memory suggestion right now. Use `/memory add <rule>` to save one directly.")
            return
        sug = ep_tracker.last_suggestion
        force_global = "--global" in words[1:]
        if [w for w in words[1:] if w != "--global"]:
            ui.warn(usage)
            return
        use_global = force_global or sug.scope == "global"
        try:
            target = _memory.remember(root, sug.rule, global_scope=use_global)
        except (OSError, ValueError) as exc:
            ui.warn(f"Could not save memory: {ui.escape(_exc_text(exc))}")
            return
        ep_tracker.last_suggestion = None
        ui.ok(f"Saved to {'global' if use_global else 'project'} memory ({target.name}): {ui.escape(sug.rule)}")
        return
    if sub == "dismiss":
        if len(words) > 1:
            ui.warn(usage)
            return
        if ep_tracker is None or ep_tracker.last_suggestion is None:
            ui.info("No pending memory suggestion to dismiss.")
            return
        ep_tracker.dismissed_rules.add(ep_tracker.last_suggestion.rule.lower())
        ep_tracker.last_suggestion = None
        ui.ok("Dismissed memory suggestion for this session.")
        return
    if sub == "episodes":
        if len(words) > 1:
            ui.warn(usage)
            return
        eps = _learned.list_episodes(root)
        if not eps:
            ui.info("No episodic error fixes learned for this project yet. They are captured automatically when swax resolves a failing command.")
            return
        ui.show_episodes(eps)
        return
    if sub in ("forget-episode", "rm-episode"):
        q = rest
        if not q:
            ui.warn("Usage: /memory forget-episode <index|text>")
            return
        ok = _learned.forget_episode(root, q)
        ui.ok("Episodic error fix removed.") if ok else ui.warn(f"No episodic error fix matching {ui.escape(repr(q))}.")
        return
    if sub == "clear-episodes":
        if len(words) > 1:
            ui.warn("Usage: /memory clear-episodes")
            return
        n = _learned.clear_episodes(root)
        ui.ok(f"Cleared {n} episodic error fix(es) for this project.")
        return
    if sub == "forget":
        fwords = words[1:]
        g = False
        if fwords and fwords[0] == "--global":
            g = True
            fwords = fwords[1:]
        if fwords and fwords[0].startswith("-"):
            ui.warn(f"/memory forget does not know {ui.escape(fwords[0])}. {usage}")
            return
        q = " ".join(fwords).strip()
        if not q:
            ui.warn(usage)
            return
        try:
            ok = _memory.forget_memory(root, q, global_scope=g)
        except OSError as exc:
            ui.warn(f"Could not update memory: {ui.escape(_exc_text(exc))}")
            return
        ui.ok("Memory removed.") if ok else ui.warn(f"No memory matching {ui.escape(repr(q))}.")
        return
    if sub in ("path", "paths"):
        if len(words) > 1:
            ui.warn(f"/memory path does not know {ui.escape(words[1])}. {usage}")
            return
        ui.show_memory_paths(_memory.project_memory_path(root), _memory.global_memory_path())
        return
    ui.warn(usage)


_HOOK_WORD = re.compile(r'''(?:"(?:\\.|[^"\\])*"|'[^']*'|[^\s"']|["'])+''')
_HOOK_QUOTED = re.compile(r'''"((?:\\.|[^"\\])*)"|'([^']*)[']''')


def _hook_plain(word):
    """A typed word without its quotes. Backslashes stay: they are folders on Windows."""
    return _HOOK_QUOTED.sub(lambda m: m[1].replace('\\"', '"') if m[1] is not None else m[2], word)


def _hook_target(raw, words):
    """The command as it was typed: its quotes, backslashes and spaces are for the shell. Quotes around all of it are not."""
    text = raw[words[0].start():words[-1].end()]
    inside = _hook_plain(text)
    if len(words) == 1 and _HOOK_QUOTED.fullmatch(text) and not (" " in inside and os.path.isfile(inside)):     # "C:\\Program Files\\x.exe" needs them
        return inside.strip()
    return text


def _hook_options(raw, words):
    """The options of /hooks add that start at words[0]: (what they say, how many words they took). "error" says what is missing."""
    found, i = {}, 0
    while i < len(words):
        w = words[i][0].lower()
        if w in ("--once", "--async", "--global"):
            found[w], i = True, i + 1
        elif w in ("--type", "--if", "--status"):
            if i + 1 >= len(words):
                return {**found, "error": w}, len(words)
            end = i + 1
            if w == "--if" and words[end][0][0] not in "\"'":           # --if Bash(git *) without quotes
                while end + 1 < len(words) and raw[words[i + 1].start():words[end].end()].count("(") > raw[words[i + 1].start():words[end].end()].count(")"):
                    end += 1
            found[w], i = _hook_plain(raw[words[i + 1].start():words[end].end()]), end + 1
        else:
            break
    return found, i


def _say_hook_problems(hm):
    for one in hm.problems:
        ui.warn(ui.escape(one))


def cmd_hooks(arg):
    """Inspect, add, remove, toggle, reload, scaffold, or test lifecycle hooks (.agent/hooks.json, .claude/settings.json, ~/.swax/hooks.json)."""
    from swarm.hooks import (
        BLOCKING_EVENTS,
        VALID_EVENTS,
        add_hook_entry,
        event_name,
        init_hooks_file,
        remove_hook_by_index,
    )

    hm = runner.harness.hooks
    if hm is None:
        ui.info("Hooks are disabled in sandboxed mode.")
        return
    usage = "Usage: /hooks [list | add ... | remove <idx> | on | off | events | reload | init [--global] | test <event> [tool] [path]]"
    raw = (arg or "").strip()
    typed = list(_HOOK_WORD.finditer(raw))
    words = [_hook_plain(w[0]) for w in typed]
    sub = words[0].lower() if words else "list"

    if sub == "off":
        if len(words) > 1:
            ui.warn(f"/hooks off does not know {ui.escape(words[1])}. {usage}")
            return
        hm.disabled = True
        ui.ok("Lifecycle hooks paused for this session (`/hooks on` to re-enable).")
        return

    if sub == "on":
        if len(words) > 1:
            ui.warn(f"/hooks on does not know {ui.escape(words[1])}. {usage}")
            return
        hm.disabled = False
        if hm.config_disabled:
            ui.warn("Hooks re-enabled at runtime, but `disableAllHooks: true` is set in a config file.")
        else:
            ui.ok("Lifecycle hooks enabled.")
        return

    if sub == "events":
        if len(words) > 1:
            ui.warn(f"/hooks events does not know {ui.escape(words[1])}. {usage}")
            return
        ui.show_hook_events(VALID_EVENTS, BLOCKING_EVENTS)
        return

    if sub == "reload":
        if len(words) > 1:
            ui.warn(f"/hooks reload does not know {ui.escape(words[1])}. {usage}")
            return
        try:
            cc = runner.call(hm.trigger("ConfigChange", {"action": "reload", "source": "hooks"}), timeout=30)
            for hr in cc:
                if hr.blocked:
                    ui.warn(f"ConfigChange hook blocked reload: {ui.escape(str(hr.reason or hr.output or f'exit {hr.exit_code}'))}")
                    return
        except Exception:
            pass
        n = hm.reload()
        ui.ok(f"Reloaded {n} lifecycle hook(s).")
        _say_hook_problems(hm)
        return

    if sub == "init":
        bad = [w for w in words[1:] if w.lower() != "--global"]
        if bad:
            ui.warn(f"/hooks init does not know {ui.escape(bad[0])}. {usage}")
            return
        global_scope = len(words) > 1
        try:
            created = init_hooks_file(runner.harness.workspace.root, global_scope=global_scope)
            ui.ok(f"Created starter hooks config at {ui.escape(str(created))} (edit it, then run `/hooks reload`).")
        except Exception as exc:
            ui.error(f"Could not create hooks config: {ui.escape(_exc_text(exc))}")
        return

    if sub == "add":
        add_usage = (
            "Usage: /hooks add <Event> <matcher> <command|url|prompt> "
            "[--type command|http|prompt|agent] [--if 'Bash(git *)'] [--once] [--async] [--status 'msg'] [--global]"
        )
        if len(words) < 4 or words[1].startswith("-"):
            ui.warn(add_usage)
            return
        ev = event_name(words[1])
        matcher = words[2]
        first, n = _hook_options(raw, typed[3:])
        rest, last = typed[3 + n:], {}
        for i in range(1, len(rest)):                       # options stand before the command or at its end; in between they are its own
            last, n = _hook_options(raw, rest[i:])
            if i + n == len(rest):
                rest = rest[:i]
                break
            last = {}
        said = {**first, **last}
        if "error" in said:
            ui.warn(f"/hooks add {said['error']} needs a value. {add_usage}")
            return
        if not rest:
            ui.warn("Provide a command, URL, or prompt for the hook.")
            return
        if rest[0][0].startswith("--"):
            ui.warn(f"/hooks add does not know {ui.escape(rest[0][0])}. {add_usage}")
            return
        hook_type = str(said.get("--type", "command")).lower()
        if_expr, status_msg = said.get("--if", "").strip(), said.get("--status", "")
        once, run_async, global_scope = (o in said for o in ("--once", "--async", "--global"))
        target = _hook_target(raw, rest)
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
            ui.ok(f"Added {ui.escape(hook_type)} hook on `{ui.escape(ev)}` ({ui.escape(matcher)}) -> {ui.escape(str(saved))}")
        except Exception as exc:
            ui.error(f"Could not add hook: {ui.escape(_exc_text(exc))}")
        return

    if sub in ("remove", "rm", "delete"):
        if len(words) != 2 or not words[1].lstrip("#").isdigit():
            ui.warn(f"Usage: /hooks remove <index>  (run `/hooks list` to see hook numbers). {usage}")
            return
        idx = int(words[1].lstrip("#"))
        try:
            removed = remove_hook_by_index(hm, idx)
            ui.ok(f"Removed hook #{idx}: {ui.escape(str(removed['event']))} ({ui.escape(str(removed['matcher']))}) {ui.escape(str(removed['command']))}")
        except Exception as exc:
            ui.error(f"Could not remove hook: {ui.escape(_exc_text(exc))}")
        return

    if sub == "test":
        if len(words) < 2 or len(words) > 4 or words[1].startswith("-"):
            ui.warn(f"Usage: /hooks test <event> [tool] [path_or_cmd]\nEvents: {', '.join(VALID_EVENTS)}")
            return
        ev = event_name(words[1])
        tool = words[2] if len(words) >= 3 else ""
        arg3 = words[3] if len(words) >= 4 else ""
        is_shell = tool.lower() in ("bash", "powershell", "bash_background")
        try:
            results = runner.call(
                hm.test_event(ev, tool=tool, path="" if is_shell else arg3, command_arg=arg3 if is_shell else ""),
                timeout=60,
            )
        except Exception as exc:
            ui.error(f"Hook test failed: {ui.escape(_exc_text(exc))}")
            return
        if not results:
            extra = f" (tool={ui.escape(repr(tool))}, target={ui.escape(repr(arg3))})" if tool or arg3 else ""
            ui.info(f"No hooks matched event `{ui.escape(ev)}`{extra}.")
            return
        ui.show_hook_test_results(ev, results)
        return

    if sub not in ("", "list"):
        ui.warn(usage)
        return
    if len(words) > 1:
        ui.warn(f"/hooks list does not know {ui.escape(words[1])}. {usage}")
        return

    status_tag = (
        "[red]OFF (disableAllHooks)[/]" if hm.config_disabled
        else ("[yellow]PAUSED (/hooks on to resume)[/]" if hm.disabled else "[green]ACTIVE[/]")
    )
    rows = hm.describe()
    _say_hook_problems(hm)
    if not rows:
        ui.info(
            f"Hooks: {status_tag} · No lifecycle hooks configured. "
            "Run `/hooks init`, `/hooks add <Event> <matcher> <cmd>`, or drop hooks in `.agent/hooks.json` / `.claude/settings.json`."
        )
        return
    ui.show_hooks(rows, status_tag)


def _start_web(port=None):
    """The address of the page. Without a port: the usual one, or the next that is free (another swax may have it)."""
    from swarm.cli.web import DEFAULT_WEB_PORT
    if port is not None:
        try:
            return runner.start_web(port=port)
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, 10048):
                raise RuntimeError(f"port {port} is already in use. Take another one, or type /web without a port") from exc
            if exc.errno in (errno.EACCES, 10013):
                raise RuntimeError(f"the system does not allow port {port}. Take another one, or type /web without a port") from exc
            raise
    for one in (*range(DEFAULT_WEB_PORT, min(DEFAULT_WEB_PORT + 10, 65536)), 0):
        try:
            return runner.start_web(port=one)
        except OSError:
            if not one:
                raise


def cmd_web(arg):
    """Start or stop the Live Web Mission Control Cockpit (on this computer only, port 8787)."""
    usage = "Usage: /web [start [port] | status | stop]"
    words = arg.split()
    if words and re.fullmatch(r"[0-9]+", words[0]):         # /web 8790
        words.insert(0, "start")
    sub = words[0].lower() if words else "start"
    if sub == "stop":
        if len(words) > 1:
            ui.warn(f"/web stop does not know {ui.escape(words[1])}. {usage}")
            return
        ui.ok("Stopped Web Mission Control.") if runner.stop_web() else ui.info("Web Mission Control is not running.")
        return
    if sub == "status":
        if len(words) > 1:
            ui.warn(f"/web status does not know {ui.escape(words[1])}. {usage}")
            return
        ui.show_web_status(runner.web_cockpit)
        return
    if sub != "start":
        ui.warn(usage)
        return
    if len(words) > 2:
        ui.warn(f"/web start does not know {ui.escape(words[2])}. {usage}")
        return
    port = None
    if len(words) == 2:
        if not re.fullmatch(r"[0-9]{1,9}", words[1]) or not 1 <= int(words[1]) <= 65535:
            ui.warn(f"Port must be a number from 1 to 65535, not {ui.escape(repr(words[1]))}.")
            return
        port = int(words[1])
    if runner.web_cockpit:
        ui.info(f"Web Mission Control is already running at {ui.escape(str(runner.web_cockpit.link))} "
                "(use `/web stop` first to change the port).")
        return
    try:
        from swarm.cli import web as _web
        url = _start_web(port)
        other = port is None and runner.web_cockpit is not None and runner.web_cockpit.port != _web.DEFAULT_WEB_PORT
        ui.ok(f"Web Mission Control live at {ui.escape(str(url))}" + (f" (port {_web.DEFAULT_WEB_PORT} is used by another program)" if other else ""))
    except Exception as exc:
        ui.error(f"Could not start Web Mission Control: {ui.escape(_exc_text(exc))}")


def cmd_artifact(arg):
    """Manage Live Interactive Artifacts: list, open in browser, create, history, rollback, export, or delete."""
    from pathlib import Path
    from swarm.artifacts import VALID_KINDS
    from swarm.sessions import local_time

    usage = "Usage: /artifact [list | open [id] | create <kind> <title> :: <content> | update <id> :: <content> | history <id> | rollback <id> <v> | export <id> [file] | delete <id> | pr | diagram | report]"

    def _file_content(name: str) -> str | None:
        name = name.strip()
        if len(name) > 1 and name[0] == name[-1] and name[0] in "\"'":
            name = name[1:-1]
        path = Path(name).expanduser()
        if not path.is_absolute():
            path = (runner.harness.workspace.root / path).resolve()
        if not path.is_file():
            ui.warn(f"Provide inline content with `::` or an existing file path (not found: {ui.escape(name)}).")
            return None
        data = path.read_bytes()
        try:
            return data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
        except ValueError:
            if b"\0" in data:
                ui.warn(f"{ui.escape(name)} is no text file.")
                return None
            return data.decode("cp1252", "replace")             # an older Windows text

    def _find(name):
        """The artifact with this id, in any case. Says so if there is none."""
        rec = store.get(name.lower())
        if rec is None:
            near = difflib.get_close_matches(name.lower(), [r.artifact_id for r in store.list_all()], n=1)
            ui.warn(f"Unknown artifact {ui.escape(repr(name))}." + (f" Did you mean `{ui.escape(near[0])}`?" if near else "") + " `/artifact list` shows them, `/artifact create` makes a new one.")
        return rec

    store = runner.hub.artifacts
    raw = (arg or "").strip()
    words = raw.split()
    sub = words[0].lower() if words else "list"

    if sub in ("", "list", "ls"):
        if len(words) > 1:
            ui.warn(f"/artifact list does not know {ui.escape(words[1])}. {usage}")
            return
        records = store.list_all()
        if not records:
            ui.info(
                "No artifacts published yet. Ask the agent to publish a diagram, PR walkthrough, or dashboard, "
                "or run `/artifact create markdown Title :: # Hello`."
            )
            return
        ui.show_artifacts(records, runner.web_cockpit, local_time)
        return

    if sub == "open":
        if len(words) > 2 or (len(words) == 2 and words[1].startswith("-")):
            bad = words[1] if len(words) == 2 and words[1].startswith("-") else words[2]
            ui.warn(f"/artifact open does not know {ui.escape(bad)}. {usage}")
            return
        target_id = words[1] if len(words) == 2 else ""
        records = store.list_all()
        if not target_id:
            if not records:
                ui.warn("No artifacts exist yet. Publish one first.")
                return
            target_id = records[0].artifact_id
        if (rec := _find(target_id)) is None:
            return
        if runner.web_cockpit is None:
            _start_web()
        link = runner.web_cockpit.artifact_link(rec.artifact_id)
        ui.ok(f"Live Artifact `{ui.escape(rec.artifact_id)}` (v{rec.current_version}, {ui.escape(rec.kind)}): {ui.escape(str(link))}")
        return

    if sub in ("history", "versions", "log"):
        if len(words) != 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /artifact history <artifact_id>. {usage}")
            return
        if (rec := _find(words[1])) is None:
            return
        ui.show_artifact_history(rec, local_time)
        return

    if sub == "rollback":
        if len(words) != 3 or words[1].startswith("-") or not re.fullmatch(r"[vV]?[0-9]{1,9}", words[2]):
            ui.warn(f"Usage: /artifact rollback <artifact_id> <version>. {usage}")
            return
        if (rec := _find(words[1])) is None:
            return
        aid = rec.artifact_id
        ver_num = int(words[2].lstrip("vV"))
        try:
            rec = store.rollback(aid, ver_num, author="user")
            ui.ok(f"Rolled back `{ui.escape(rec.artifact_id)}` to v{ver_num} (published as v{rec.current_version}).")
        except Exception as exc:
            ui.error(f"Rollback failed: {ui.escape(_exc_text(exc))}")
        return

    if sub == "export":
        if len(words) < 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /artifact export <artifact_id> [output.html] [--force]. {usage}")
            return
        if (rec := _find(words[1])) is None:
            return
        aid = rec.artifact_id
        dest = raw.split(None, 2)[2].strip() if len(words) >= 3 else ""
        bare = re.sub(r"(?:^|\s+)--force$", "", dest, flags=re.I)
        force, dest = bare != dest, bare.strip()
        if len(dest) > 1 and dest[0] == dest[-1] and dest[0] in "\"'":
            dest = dest[1:-1]
        try:
            out = store.export_html(aid, dest or None, force=force)
            ui.ok(f"Exported standalone HTML -> {ui.escape(str(out))}")
        except Exception as exc:
            ui.error(f"Export failed: {ui.escape(_exc_text(exc))}")
        return

    if sub in ("delete", "rm", "remove"):
        if len(words) != 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /artifact delete <artifact_id>. {usage}")
            return
        if (rec := _find(words[1])) is None:
            return
        try:
            store.delete(rec.artifact_id)
            ui.ok(f"Deleted artifact `{ui.escape(rec.artifact_id)}`.")
        except OSError as exc:
            ui.error(f"Could not remove all of `{ui.escape(rec.artifact_id)}`: {ui.escape(_exc_text(exc))}")
        return

    if sub in ("create", "publish", "new"):
        if len(words) < 3 or words[1].startswith("-"):
            ui.warn(
                "Usage: /artifact create <html|markdown|svg|mermaid|json> <title> :: <content>  "
                "OR  /artifact create <kind> <path/to/file>"
            )
            return
        kind = words[1]
        rest_str = raw.split(None, 2)[2].strip()
        if "::" in rest_str:                        # with spaces around it if there is one like that: std::vector is no border
            title_part, content_part = re.split(r"\s::(?:\s|$)" if re.search(r"\s::(?:\s|$)", rest_str) else "::", rest_str, maxsplit=1)
            title = title_part.strip()
            content = content_part.strip()
        else:
            title = Path(rest_str.strip("\"'")).stem.replace("_", " ").replace("-", " ").title()
            content = _file_content(rest_str)
            if content is None:
                return
        try:
            rec = store.publish(title=title, content=content, kind=kind, author="user")
            wc = runner.web_cockpit
            extra = f" -> {ui.escape(str(wc.artifact_link(rec.artifact_id)))}" if wc is not None else f" (run `/artifact open {ui.escape(rec.artifact_id)}`)"
            ui.ok(f"Published artifact `{ui.escape(rec.artifact_id)}` (v{rec.current_version}, {ui.escape(rec.kind)}){extra}")
        except Exception as exc:
            ui.error(f"Could not publish artifact (kinds: {', '.join(VALID_KINDS)}): {ui.escape(_exc_text(exc))}")
        return

    if sub == "update":
        if len(words) < 3 or words[1].startswith("-"):
            ui.warn("Usage: /artifact update <artifact_id> :: <new content>  OR  /artifact update <artifact_id> <path/to/file>")
            return
        if (rec := _find(words[1])) is None:
            return
        rest_str = raw.split(None, 2)[2].strip()
        if rest_str.startswith("::"):
            content = rest_str[2:].strip()
        elif (content := _file_content(rest_str)) is None:
            return
        try:
            rec = store.publish(title=rec.title, content=content, kind=rec.kind, artifact_id=rec.artifact_id, author="user")
            ui.ok(f"Updated artifact `{ui.escape(rec.artifact_id)}` to v{rec.current_version} ({ui.escape(rec.kind)}). "
                  f"`/artifact history {ui.escape(rec.artifact_id)}` shows all versions.")
        except Exception as exc:
            ui.error(f"Could not update artifact: {ui.escape(_exc_text(exc))}")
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

    ui.warn(usage)


def cmd_channels(arg):
    """Manage Live Two-Way Channels (fakechat, webhook, telegram, MCP channels), pairing codes, allowlists & permission relay."""
    usage = "Usage: /channels [status | start <kind> ... | stop <name> | pair <ch> <code> | allow <ch> <id> | revoke <ch> <id> | allowlist [ch] | relay <ch> on|off | send <ch> <chat> <msg>]"
    mgr = runner.hub.channels
    raw = (arg or "").strip()
    typed = list(_HOOK_WORD.finditer(raw))
    words = [_hook_plain(w[0]) for w in typed]
    sub = words[0].lower() if words else "status"

    if sub in ("", "status", "list", "ls"):
        if len(words) > 1:
            ui.warn(f"/channels status does not know {ui.escape(words[1])}. {usage}")
            return
        rows = mgr.describe()
        pending = mgr.list_pending_pairings()
        if mgr.allowlist.problem:
            ui.warn(ui.escape(mgr.allowlist.problem))
        if not rows and not pending:
            ui.info(
                "No active channels. Start one with `/channels start fakechat`, `/channels start webhook`, "
                "`/channels start telegram`, or `/channels start mcp --name mych --cmd \"...\"`."
            )
            return
        ui.show_channels_status(rows, pending)
        return

    if sub == "start":
        start_usage = "Usage: /channels start <fakechat|webhook|telegram|mcp> [--name N] [--port P] [--secret S] [--token T] [--relay|--no-relay] [--cmd '...']"
        if len(words) < 2 or words[1].startswith("-"):
            ui.warn(start_usage)
            return
        kind = words[1].lower()
        name = secret = token = cmd_str = ""
        port: int | None = None
        relay = kind in ("fakechat", "telegram")
        i = 2
        while i < len(words):
            w = words[i].lower()
            if only := {"--cmd": "mcp", "--token": "telegram", "--port": "fakechat webhook", "--secret": "fakechat webhook"}.get(w):
                if kind not in only.split():
                    ui.warn(f"{w} is not for {ui.escape(kind)}, only for {' and '.join(only.split())}. {start_usage}")
                    return
            if w in ("--name", "--port", "--secret", "--token", "--cmd"):
                if i + 1 >= len(words):
                    ui.warn(f"/channels start {w} needs a value. {start_usage}")
                    return
                val = words[i + 1]
                if w == "--name":
                    name = val
                elif w == "--port":
                    if not re.fullmatch(r"[0-9]{1,9}", val) or not 0 <= int(val) <= 65535:
                        ui.warn(f"--port must be a number from 0 to 65535, not {ui.escape(repr(val))}.")
                        return
                    port = int(val)
                elif w == "--secret":
                    secret = val
                elif w == "--token":
                    token = val
                else:
                    cmd_str = val
                i += 2
            elif w == "--relay":
                relay = True
                i += 1
            elif w == "--no-relay":
                relay = False
                i += 1
            else:
                ui.warn(f"/channels start does not know {ui.escape(words[i])}. {usage}")
                return
        cmd_list = [_hook_plain(w[0]) for w in _HOOK_WORD.finditer(cmd_str)]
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
            extra = f" · secret=`{ui.escape(str(ch.secret))}`" if hasattr(ch, "secret") and ch.kind == "webhook" else ""
            shown_url = ch.link if hasattr(ch, "link") else ch.endpoint
            ui.ok(f"Channel `{ui.escape(str(ch.name))}` ({ui.escape(str(ch.kind))}) live at {ui.escape(str(shown_url))}{extra} (permission_relay={'ON' if ch.permission_relay else 'off'})")
        except Exception as exc:
            ui.error(f"Could not start channel: {ui.escape(_exc_text(exc))}")
        return

    if sub == "stop":
        if len(words) != 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /channels stop <name>. {usage}")
            return
        stopped = runner.call(mgr.stop_channel(words[1]), timeout=10)
        ui.ok(f"Stopped channel `{ui.escape(words[1])}`.") if stopped else ui.warn(f"Channel {ui.escape(repr(words[1]))} is not running.")
        return

    if sub == "pair":
        if len(words) != 3 or words[1].startswith("-"):
            ui.warn(f"Usage: /channels pair <channel> <code>. {usage}")
            return
        try:
            p = mgr.approve_pairing(words[1], words[2])
            ui.ok(f"Paired sender `{ui.escape(str(p.sender_id))}` on channel `{ui.escape(str(p.channel))}` (saved to ~/.swax/channels/allowlist.json).")
        except Exception as exc:
            ui.error(f"Pairing failed: {ui.escape(_exc_text(exc))}")
        return

    if sub == "allow":
        if len(words) != 3 or words[1].startswith("-"):
            ui.warn(f"Usage: /channels allow <channel> <sender_id>. {usage}")
            return
        added = mgr.allowlist.add(words[1], words[2])
        _say_kept_config()
        ui.ok(f"Allowlisted sender `{ui.escape(words[2])}` on `{ui.escape(words[1])}`." if added else f"`{ui.escape(words[2])}` is already allowlisted on `{ui.escape(words[1])}`.")
        return

    if sub in ("revoke", "disallow"):
        if len(words) != 3 or words[1].startswith("-"):
            ui.warn(f"Usage: /channels revoke <channel> <sender_id>. {usage}")
            return
        removed = mgr.allowlist.remove(words[1], words[2])
        ui.ok(f"Revoked sender `{ui.escape(words[2])}` from `{ui.escape(words[1])}`." if removed else f"`{ui.escape(words[2])}` was not on `{ui.escape(words[1])}` allowlist.")
        return

    if sub == "allowlist":
        if len(words) > 2 or (len(words) == 2 and words[1].startswith("-")):
            bad = words[1] if len(words) == 2 and words[1].startswith("-") else words[2]
            ui.warn(f"/channels allowlist does not know {ui.escape(bad)}. {usage}")
            return
        ch_filter = words[1] if len(words) == 2 else None
        data = mgr.allowlist.list_senders(ch_filter)
        if mgr.allowlist.problem:
            ui.warn(ui.escape(mgr.allowlist.problem))
            return
        if not any(data.values()):
            ui.info("Channel allowlist is empty.")
            return
        ui.show_channels_allowlist(data)
        return

    if sub == "relay":
        if len(words) != 3 or words[1].startswith("-") or words[2].lower() not in ("on", "off"):
            ui.warn(f"Usage: /channels relay <channel> on|off. {usage}")
            return
        ch = mgr.channels.get(words[1].lower())
        if ch is None:
            ui.warn(f"Channel {ui.escape(repr(words[1]))} is not running.")
            return
        ch.permission_relay = words[2].lower() == "on"
        ui.ok(f"Permission Relay for `{ui.escape(str(ch.name))}` set to {'ON' if ch.permission_relay else 'OFF'}.")
        return

    if sub == "send":
        if len(words) < 4 or words[1].startswith("-"):
            ui.warn(f"Usage: /channels send <channel> <chat_id> <message>. {usage}")
            return
        ch_name, chat_id = words[1], words[2]
        msg = _hook_plain(typed[3][0]) if len(typed) == 4 else raw[typed[3].start():]
        try:
            ok = runner.call(mgr.send_reply(ch_name, chat_id, msg), timeout=60)
            ui.ok(f"Sent message to `{ui.escape(ch_name)}` ({ui.escape(chat_id)}).") if ok else ui.warn(f"Failed to send to `{ui.escape(ch_name)}`.")
        except Exception as exc:
            ui.error(f"Could not send reply: {ui.escape(_exc_text(exc))}")
        return

    ui.warn(usage)


def cmd_workflows(arg):
    """Discover, run, or scaffold workflow recipes and custom slash commands, or run parallel fan-out sweeps."""
    from pathlib import Path
    from swarm import workflows as _wf

    raw = (arg or "").strip()
    words = raw.split()
    sub = words[0].lower() if words else "list"
    root = runner.harness.workspace.root

    if sub in ("", "list"):
        if len(words) > 1:
            ui.warn(f"/workflows list does not know {ui.escape(' '.join(words[1:])[:60])}. Usage: /workflows list")
            return
        found = _wf.discover_workflows(root)
        custom = [w for w in found.values() if w.source != "builtin"]
        builtins = [w for w in found.values() if w.source == "builtin"]
        ui.show_workflows(builtins, custom)
        for path, why in [(p, w) for p, w in _wf.skipped.items() if Path(p).is_file()][:8]:
            ui.warn(f"Not used: {ui.escape(path)}: {ui.escape(why)}")
        return

    if sub == "run" and len(words) >= 2:
        name = words[1]
        rest = raw[raw.lower().find(name.lower(), 3) + len(name):].strip()
        wf = _wf.get_workflow(name, root)
        if wf is None:
            ui.warn(f"Unknown workflow {ui.escape(repr(name[:60]))}. Run `/workflows` to see available recipes and custom commands.")
            return
        rendered = wf.render(rest)
        COMMANDS["/followup"][0](rendered) if busy() else start_task(rendered)
        return

    if sub == "new" and len(words) >= 2:
        name = words[1]
        if name.startswith("-"):
            ui.warn(f"/workflows new does not know {ui.escape(name[:60])}. Usage: /workflows new <name> [--project] <desc>")
            return
        rest = [w.lower() if w.lower() in ("--project", "--user") else w for w in words[2:]]
        if bad_flag := [w for w in rest if re.match(r"--\w", w) and w not in ("--project", "--user")]:
            ui.warn(f"/workflows new does not know {ui.escape(bad_flag[0][:60])}. Usage: /workflows new <name> [--project] <desc>")
            return
        is_proj = "--project" in rest
        desc = " ".join(w for w in rest if w not in ("--project", "--user")).strip() or f"Custom workflow /{name}"
        try:
            if (own := f"/{_wf.normalize_command_name(name)}") in COMMANDS or own in ALIASES or own in ARG_ALIASES:
                ui.warn(f"{own} is a command of swax, so one of yours with this name could never be used. Choose another name.")
                return
            created = _wf.create_command_file(name, desc, project=is_proj, root=root)
            ui.ok(f"Created custom slash command `/{ui.escape(created.stem)}` at {ui.escape(str(created))}")
            if is_proj:
                from swarm.security import trust as _trust
                if not _trust.trusted(root):
                    ui.info("This folder is not trusted yet, so project commands are hidden until you allow it (or start swax with --trust).")
        except Exception as exc:
            ui.error(f"Could not create workflow command: {ui.escape(_exc_text(exc))}")
        return

    if sub == "fanout":
        body = raw[len("fanout"):].strip()
        if "::" not in body:
            ui.warn("Usage: /workflows fanout <glob-pattern> :: <instruction>")
            return
        glob_pat, _, instr = body.partition("::")
        glob_pat, instr = glob_pat.strip(), instr.strip()
        if not glob_pat or not instr:
            ui.warn("Usage: /workflows fanout <glob-pattern> :: <instruction>")
            return
        try:
            matches, outside = _wf.fanout_files(root, glob_pat)
        except (ValueError, NotImplementedError, OSError) as exc:
            ui.warn(f"Invalid glob pattern {ui.escape(repr(glob_pat[:60]))}: {ui.escape(_exc_text(exc))}")
            return
        if outside:
            ui.warn(f"{outside} file(s) lie outside this project and are left out.")
        if not matches:
            ui.warn(f"No files matched `{ui.escape(glob_pat)}` inside {ui.escape(str(root))}.")
            return
        more = len(matches) - _wf.MAX_FANOUT_ITEMS
        if more > 0:
            ui.warn(f"Only the first {_wf.MAX_FANOUT_ITEMS} of {len(matches)} files are looked at. A narrower pattern reaches the {more} more.")
        ui.set_status(f"Running fan-out workflow across {min(len(matches), _wf.MAX_FANOUT_ITEMS)} file(s)…")
        try:
            report = runner.call(_wf.run_fanout(runner.harness, matches, instr), timeout=900)
            ui.info(ui.escape(str(report["summary"])))
        except Exception as exc:
            ui.error(f"Fan-out workflow failed: {ui.escape(_exc_text(exc))}")
        finally:
            ui.set_status(None)
        return

    ui.warn("Usage: /workflows [list | run <name> [args] | new <name> [--project] <desc> | fanout <glob> :: <instruction>]")


def cmd_pr(arg):
    """Run the built-in Pull Request summary workflow (`/pr [base-branch]`)."""
    from swarm import workflows as _wf
    from swarm.cli import power_cmds as _pc

    root = runner.harness.workspace.root
    words = _split(arg)
    if words and words[0].startswith("-"):
        ui.warn(f"/pr does not know {ui.escape(words[0][:60])}. Usage: /pr [base branch]")
        return
    if len(words) > 1:
        ui.warn(f"/pr takes at most one base branch, not {ui.escape(' '.join(words[1:])[:60])}. Usage: /pr [base branch]")
        return
    if _pc._git(root, "rev-parse", "--is-inside-work-tree", timeout=5)[0] != 0:
        ui.warn(f"{ui.escape(_pc._no_work_tree(root) or 'Not inside a git repository.')} `/pr` needs a git repo to compare branches.")
        return
    wf = _wf.get_workflow("pr", root)
    if wf is None:
        ui.error("PR workflow unavailable.")
        return
    def there(name):                                    # a branch that only the server has is called origin/<name>
        return next((b for b in (name, f"origin/{name}") if _pc._git(root, "rev-parse", "--verify", "-q", f"{b}^{{commit}}", timeout=5)[0] == 0), "")

    if not there("HEAD"):
        ui.warn("There is no commit yet, so there is nothing to compare. Commit something first.")
        return
    base = words[0] if words else ""
    if base:
        base, typed = there(base), base
        if not base:
            base = typed
            ui.warn(f"There is no branch {ui.escape(repr(base[:80]))} to compare with. Usage: /pr [base branch]")
            return
    else:
        rc, default = _pc._git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", timeout=5)
        base = next(filter(None, map(there, ([default.strip().removeprefix("origin/")] if rc == 0 else []) + ["main", "master"])), "")
        if not base:
            rc, names = _pc._git(root, "for-each-ref", "--format=%(refname:short)", "--count=8", "--sort=-committerdate", "refs/heads", timeout=5)
            others = [n for n in names.splitlines() if n and n != _pc._git(root, "symbolic-ref", "--short", "HEAD", timeout=5)[1].strip()] if rc == 0 else []
            ui.warn("Which branch should it be compared with? Usage: " + (" or ".join(f"/pr {ui.escape(n)}" for n in others[:4]) or "/pr <base branch>"))
            return
        if _pc._git(root, "rev-list", "--count", f"{base}..HEAD")[1].strip() == "0" and _pc._git(root, "status", "--porcelain") == (0, ""):
            ui.info(f"There is nothing to describe: no commit that {ui.escape(base)} does not have, and no change in the files.")
            return
    rc_br, branch = _pc._git(root, "symbolic-ref", "--short", "HEAD", timeout=5)
    cur_branch = branch.strip() if rc_br == 0 and branch.strip() else "HEAD (detached)"
    ui.show_pr_start(cur_branch, base)
    rendered = wf.render(base)
    COMMANDS["/followup"][0](rendered) if busy() else start_task(rendered)


def cmd_autopilot(arg):
    """Guided autonomous pipeline: Spec -> Parallel Swarm -> Verify Subagent -> Optional PoPV Peer Review.

    Usage: /autopilot [--worktree] [--verify-peers] <goal>
    """
    words = arg.split()
    opts = [w.lower() for w in _options(words)]
    if _strange(opts, "--worktree", "--verify-peers", usage="/autopilot [--worktree] [--verify-peers] <goal>"):
        return
    worktree = "--worktree" in opts
    verify_peers = "--verify-peers" in opts
    goal = re.sub(r"^(?:\s*--\S*(?!\S))*", "", arg).strip()           # as it was typed: it can hold code
    if not goal:
        ui.warn("Usage: /autopilot [--worktree] [--verify-peers] <goal>")
        return
    title, no_ckpt = goal.splitlines()[0], ""
    try:
        runner.checkpoints.create(runner.harness, label=f"autopilot: {title[:48]}")
    except Exception as exc:
        no_ckpt = _exc_text(exc) or type(exc).__name__
    t = runner.hub.board.add_task(f"Autopilot goal: {title[:72]}", goal, created_by="user")
    ui.show_autopilot_start(goal, t.task_id, worktree=worktree, verify_peers=verify_peers, checkpoint_ok=not no_ckpt)
    if no_ckpt:
        ui.warn(f"No checkpoint could be saved, so /rewind can not undo this work: {ui.escape(no_ckpt)}")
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
    typed = rest[0].strip("[]").lower()
    hits = [rid for rid in waiting if typed and rid.lower().startswith(typed)]
    if len(hits) != 1:
        ui.warn(f"No pending Swax Net request {rest[0]!r}. See /net inbox." if not hits
                else f"{rest[0]!r} matches {len(hits)} requests. Type more of the id.")
        return
    if verb in ("decline", "accept-friend") and len(rest) > 1:      # the other verbs may have a text after the id
        ui.warn(f"/net {verb} does not know {ui.escape(rest[1])}: one request at a time. Usage: /net {verb} <id>")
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
    from swarm.net.borrow import LoanBook

    node = runner.network
    book = node.loans if node is not None else LoanBook(None)
    recent = sorted(book.loans.values(), key=lambda ln: -ln.created)[:12]
    ui.show_loans(runner.harness.model_name, runner.borrowing, recent, book.daily_limit)


def cmd_borrow(arg):
    from swarm.net.borrow import parse_tokens

    usage = "Usage: /borrow @friend [tokens] | status | stop | approve <id> [tokens] [--calls N] | decline <id> | limit <tokens|off> | revoke @friend"
    words = arg.split()
    sub = words[0].lower() if words else "status"
    rest = words[1:]
    node = runner.network
    try:
        if sub.startswith("-"):
            ui.warn(f"/borrow does not know {ui.escape(words[0])}. {usage}")
            return

        if sub == "status":
            if rest:
                ui.warn(f"/borrow status does not know {ui.escape(rest[0])}. {usage}")
                return
            _show_loans()
            return

        if sub == "stop":
            if rest:
                ui.warn(f"/borrow stop does not know {ui.escape(rest[0])}. {usage}")
                return
            dropped = node.loans.forget_requests() if node is not None else 0
            loan = runner.borrowing
            if loan is not None and runner.harness.use_own_model():
                ui.ok(f"Back to your own model, {ui.escape(str(runner.harness.model_name))}."
                      + (f" {loan.left:,} borrowed tokens stay available today: /borrow {ui.escape(str(loan.peer))}" if not loan.problem() else ""))
            elif dropped:
                ui.ok("Loan request withdrawn.")
            else:
                ui.info("You aren't borrowing.")
            return

        if node is None or not node.connected:
            ui.warn(ui.escape(str(node.offline_reason)) if node is not None else
                    "Borrowing works between friends on the Swax Network. Join first with /net on <handle>.")
            return

        if sub in ("approve", "decline"):
            handler = getattr(node.confirm, "fallback", node.confirm)
            loans = [it["req_id"] for it in handler.list_pending() if it["stage"] == "loan"]
            typed = rest[0].strip("[]").lower() if rest else ""
            hits = [r for r in loans if typed and r.lower().startswith(typed)]
            if len(hits) != 1:
                ui.warn(f"Usage: /borrow {sub} <id>" + (" [tokens] [--calls N]" if sub == "approve" else "")
                        + f". Waiting: {', '.join(loans) or 'nothing'}")
                return
            tokens = calls = None
            if sub == "decline" and len(rest) > 1:
                ui.warn(f"/borrow decline does not know {ui.escape(rest[1])}. {usage}")
                return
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
                    ui.warn(f"I don't understand {ui.escape(repr(' '.join(more[1:])))}. Usage: /borrow approve <id> [tokens] [--calls N]")
                    return
                offer = handler.pending[hits[0]][1]
                tokens = parse_tokens(more[0]) if more else offer.suggested
                if tokens > offer.room:
                    ui.warn(f"Your daily limit leaves {offer.room:,} tokens for {ui.escape(str(offer.sender))}. "
                            "Give less, or raise it with /borrow limit <tokens>.")
                    return
            if not runner.net_decide(hits[0], {"approved": sub == "approve", "tokens": tokens, "calls": calls}):
                ui.warn(f"Request {ui.escape(hits[0])} has already expired.")
            elif sub == "decline":
                ui.ok("Declined.")
            return

        if sub == "limit":
            if len(rest) > 1:
                ui.warn(f"/borrow limit does not know {ui.escape(rest[1])}. {usage}")
                return
            if rest:
                node.loans.set_limit(0 if rest[0].lower() in ("off", "0", "none") else parse_tokens(rest[0]))
                _say_kept_config()
            n = node.loans.daily_limit
            ui.ok(f"Each friend can borrow up to {n:,} tokens a day, if you approve." if n else "Lending is off.")
            return

        if sub == "revoke":
            if len(rest) != 1 or rest[0].startswith("-"):
                ui.warn("Usage: /borrow revoke <@friend>")
                return
            n = runner.call(node.loans.revoke(rest[0]), timeout=20)
            ui.ok(f"Stopped {n} loan(s) to {ui.escape(rest[0])}.") if n else ui.info(f"{ui.escape(rest[0])} has no open loan from you.")
            return

        if not sub.startswith("@") and node.friends.is_friend(node.friends.resolve(sub)):
            ui.warn(f"Did you mean /borrow @{ui.escape(' '.join(words))}?")
            return
        if not sub.startswith("@") or len(rest) > 1:
            names = ", ".join(a.partition("#")[0] for a in node.friends.friend_addresses()[:5])
            ui.warn(f"{usage}. Your friends: {ui.escape(names) or 'none yet, see /net greet'}")
            return
        tokens = parse_tokens(rest[0]) if rest else None
        if why := runner.borrow_blocked():
            ui.warn(ui.escape(str(why)))
            return
        loan = node.loans.usable(sub)
        if loan is not None and (tokens is None or tokens <= loan.left):
            runner.borrow_use(loan)
            return
        peer = runner.call(node.loans.ask(sub, tokens), timeout=20)
        ui.ok(f"Asked {ui.escape(str(peer))} for {f'{tokens:,} tokens' if tokens else 'tokens (they choose how many)'}.")
        ui.warn(f"If they say yes, swax switches to their model. {ui.escape(str(peer).partition('#')[0])} will then be able to see this whole "
                "conversation, including code and files your agent reads. /borrow stop cancels.")
    except Exception as exc:
        ui.warn(ui.escape(_exc_text(exc)) or "No answer from the network.")


def cmd_chat(arg):
    usage = "Usage: /chat [@friend [message] | off | send | drop]"
    chat = runner.chat
    name, text = _first_word(arg)
    if not name:
        chat.show_friends()
    elif name.startswith("-"):
        ui.warn(f"/chat does not know {ui.escape(name)}. {usage}")
    elif name.lower() == "off":
        if text.strip():
            ui.warn(f"/chat off does not know {ui.escape(text.strip()[:40])}. {usage}")
            return
        if not chat.close():
            ui.info("You aren't in a chat.")
    elif name.lower() in ("send", "drop"):
        if text.strip():
            ui.warn(f"/chat {name.lower()} does not know {ui.escape(text.strip()[:40])}. {usage}")
            return
        chat.forget_offer()
        none = "There is no draft for this chat. @me <request> asks your agent for one."
        if name.lower() == "send":
            if not chat.send_draft(_say):
                ui.info(none)
        elif chat.take_draft():
            chat.forget_offer()
            ui.ok("Draft dropped.")
        else:
            ui.info(none)
    elif chat.open(name) and text.strip():
        _say(text.strip())


def _say(text):
    """The future of the message, None if it was not sent."""
    future = runner.chat.say(text)
    if future is not None and not ui.INTERACTIVE:       # piped input: one after another
        try:
            future.result(20)
        except Exception:
            pass                                        # the chat reports it
    return future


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

    usage = (
        "Usage: /net host | invite | join | on <handle> [--senior] [--discoverable] [--relay URL] | off | status [online|idle-only|dnd] | "
        "peers | discover | discoverable on|off|fof | greet | friends | unfriend | block | unblock | ask | note | "
        "inbox | send | draft | reply | approve | decline | accept-friend | council | verify-receipt | skills"
    )
    one_word = {"unfriend": "<@handle>", "block": "<@handle#fingerprint>", "unblock": "<@handle>", "discover": "[tag]",
                "discoverable": "on | off | fof", "visibility": "on | off | fof"}
    if sub in one_word and len(rest) > 1:
        ui.warn(f"/net {sub} does not know {ui.escape(rest[1])}. Usage: /net {sub} {one_word[sub]}")
        return
    if sub == "host":
        _net_host(rest)
        return
    if sub == "invite":
        if rest:
            ui.warn(f"/net invite does not know {ui.escape(rest[0])}. {usage}")
            return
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
            elif tok.startswith("-"):
                ui.warn(f"Unknown option {ui.escape(tok)}. See /net --describe.")
                return
            else:
                tags += [t.strip().lower() for t in tok.split(",") if t.strip()]
            i += 1
        _net_join(handle, relay_url=relay_url, tags=tags, role=role, visibility=visibility)
        return

    if sub == "off":
        if rest:
            ui.warn(f"/net off does not know {ui.escape(rest[0])}. {usage}")
            return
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
        if rest:
            ui.warn(f"/net skills does not know {ui.escape(rest[0])}. {usage}")
            return
        ui.show_shared_skills(list_shared_skills())
        return

    if sub == "peers":
        if len(rest) > 1 or (rest and rest[0].startswith("-")):
            ui.warn(f"Usage: /net peers [tag]. {usage}")
            return
        tag = rest[0] if rest else ""
        try:
            peers = runner.net_peers(tag)
            node = runner.network
            ui.show_net_peers(node.identity.address, relay_name(node.relay_url), node.status, peers)
        except Exception as exc:
            ui.error(ui.escape(_exc_text(exc)))
        return

    if sub == "status":
        if len(rest) > 1 or (rest and rest[0].startswith("-")):
            ui.warn(f"Usage: /net status [online|idle-only|dnd]. {usage}")
            return
        node = runner.network
        if node is None or not node.connected:
            ui.show_net_status(node)
            return
        if rest:
            try:
                runner.net_status(rest[0].lower())
                ui.ok(f"Swax Network status set to {ui.escape(rest[0].lower())}.")
            except Exception as exc:
                ui.error(ui.escape(_exc_text(exc)))
            return
        ui.show_net_status(node, relay_name(node.relay_url), PATHS.get(node.path, ""))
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
        if rest:
            ui.warn(f"/net friends does not know {ui.escape(rest[0])}. {usage}")
            return
        node = runner.network
        from swarm.net.social import FriendStore
        store = node.friends if node is not None else FriendStore()
        rows = store.describe()
        if not rows:
            ui.info("No friends yet. Run `/net discover` and `/net greet @handle` to connect.")
            return
        ui.show_net_friends(rows)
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
        given, question = set(), arg.strip().split(None, 1)[1]          # options come first; after that it is the question, as typed
        while question.startswith("--"):
            option, more = _first_word(question)
            if option.lower() not in ("--no-verify", "--friends", "--save", "--diverse"):
                ui.warn(f"/net council does not know {ui.escape(option)}. Usage: /net council [--no-verify] [--friends] [--save] <question>")
                return
            given.add(option.lower())
            question = more
        verify, friends_only, save_skill = "--no-verify" not in given, "--friends" in given, "--save" in given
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

    if sub == "verify-receipt":
        if not rest:
            ui.warn("Usage: /net verify-receipt <file>")
            return
        import json as _json
        from swarm.net.social import verify_receipt_offline
        try:
            raw = _json.loads(Path(arg.strip().split(None, 1)[1].strip("\"'")).expanduser().read_text(encoding="utf-8-sig"))
            ok, info = verify_receipt_offline(raw) if isinstance(raw, dict) else (False, {"error": "it is not a receipt"})
            if ok:
                ui.ok(f"VALID PoPV Receipt {info['receipt_id']} [{info['quorum_status']}] · "
                      f"author={info['author']} · {info['approvals']}✓ {info['corrections']}✎ {info['disputes']}✕")
            else:
                ui.error(f"INVALID PoPV Receipt: {info.get('error')}")
        except Exception as exc:
            ui.error(f"Could not verify receipt: {_exc_text(exc)}")
        return

    if sub == "inbox":
        if rest:
            ui.warn(f"/net inbox does not know {ui.escape(rest[0])}. {usage}")
            return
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

    near = difflib.get_close_matches(sub, [
        "host", "invite", "join", "on", "off", "status", "peers", "discover", "discoverable", "greet", "friends", "unfriend", "block",
        "unblock", "ask", "note", "inbox", "send", "draft", "reply", "approve", "decline", "accept-friend", "council", "verify-receipt", "skills"], n=1)
    if near:
        ui.warn(f"/net does not know {ui.escape(words[0])}. Did you mean /net {near[0]}? /net --describe explains all of them.")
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
    runner.sandbox.refresh(force=True)
    ui.ok("Docker is ready.")
    return True


def cmd_docker(arg):
    """/docker shows whether Docker runs; /docker start starts it and waits."""
    from swarm import machine

    raw = (arg or "").strip()
    sub = raw.lower()
    if sub not in ("", "status", "start"):
        near = difflib.get_close_matches(sub, ("status", "start"), n=1)
        ui.warn(f"/docker does not know {ui.escape(raw[:60])}. " + (f"Did you mean /docker {near[0]}? " if near else "") + "Usage: /docker [status | start]")
        return
    running, detail = machine.docker_state(timeout=20)
    if sub == "start":
        if running:
            ui.ok(f"Docker is already {ui.escape(str(detail))}.")
        else:
            ui.info(machine.WARNING)
            _start_docker_and_wait()
        return
    ui.show_docker_status(running, detail, runner.sandbox)


def _tip_image(sb) -> None:
    from swarm import machine

    image, why = machine.suggest_image(getattr(sb, "workspace_root", None) or os.getcwd())
    if image and image != sb.docker_image:
        ui.info(f"For this project {image} fits better ({why}): /sandbox image {image}. The first use downloads it, often over 1 GB.")


def _sandbox_mxc(sb) -> None:
    """/sandbox mxc: download it after a yes, then switch to it."""
    from swarm.security import mxc
    if why := mxc.supported():
        ui.warn(f"The Windows sandbox can't be used on this computer: {ui.escape(why)}. The sandbox stays {ui.escape(str(sb.mode))}.")
        return
    try:
        if mxc.find() is None:
            if not ui.INTERACTIVE:              # an editor: the command itself is the yes, as its list says what is downloaded
                going = mxc.progress()
                sb.use_mxc()
                ui.info(f"Downloading the Windows sandbox: {going['percent']}%." if going["running"] else f"Downloading the Windows sandbox. {mxc.ABOUT}")
                ui.info("It is switched on when it is there. Until then commands run as before.")
                return
            from swarm.cli.picker import Choice, pick
            if not pick("Download the Windows sandbox now?", [Choice(True, f"Yes, download {mxc.SIZE // 1_000_000} MB", mxc.ABOUT), Choice(False, "No")]):
                ui.info(f"The sandbox stays {ui.escape(str(sb.mode))}.")
                return
            shown = [-1]

            def tell(have: int) -> None:
                if (now := have * 100 // mxc.SIZE) != shown[0]:
                    shown[0] = now
                    ui.set_status(f"Downloading the Windows sandbox… {now}% (Ctrl+C stops, the next try goes on from there)")
            try:
                mxc.install(tell)
            except KeyboardInterrupt:
                ui.info(f"Stopped. The sandbox stays {ui.escape(str(sb.mode))}.")
                return
            finally:
                ui.set_status(None)
        sb.set_mode("mxc")
    except (mxc.MxcError, ValueError, RuntimeError) as exc:
        ui.error(ui.escape(_exc_text(exc)))
        return
    ui.ok("Commands and tests now run in the Windows sandbox. They can change only this project, and read only it and your programs.")
    ui.info(f"Network for them: {ui.escape(sb.network)}. A command that needs more is asked about; with full access it runs, and swax says so. "
            "Git Bash can't start in there, so swax writes for PowerShell. /sandbox auto turns it off.")


def _sandbox_folder(sb, rest: str) -> None:
    """/sandbox folder: what the Windows sandbox may reach besides the project, in this chat."""
    from swarm.security import mxc
    if not rest:
        ui.info("\n".join(f"{ui.escape(p)} ({'read and write' if change else 'read only'})" for p, change in sb.folders.items())
                or "No other folder is allowed. Allow one with /sandbox folder <path>, or <path> write to let commands change it.")
        return
    change = rest.lower().endswith(" write")
    place = Path((rest[:-6] if change else rest).strip().strip('"')).expanduser()
    try:
        real = place.resolve()
        if not place.is_absolute() or not real.exists():
            ui.warn(f"{ui.escape(str(place))} is not there. Write the whole path, as in /sandbox folder D:\\data")
            return
    except OSError as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return
    if mxc._too_much(real):
        ui.warn(f"{ui.escape(str(real))} holds all your files or a whole drive, so the sandbox would protect nothing. Choose a smaller folder.")
        return
    sb.folders[str(real)] = change
    ui.ok(f"Commands in the Windows sandbox may now {'read and change' if change else 'read'} {ui.escape(str(real))}, in this chat.")
    if sb.mode != "mxc":
        ui.info(f"It counts only for the Windows sandbox, and the sandbox is {ui.escape(str(sb.mode))}. /sandbox mxc switches to it.")


def cmd_sandbox(arg):
    usage = "Usage: /sandbox [auto|mxc|gvisor|microvm|docker|bubblewrap|seatbelt|os|workspace|off | net [on|off] | folder [path] [write] | image [name] | refresh]"
    words = arg.split()
    sb = runner.sandbox
    if not words:
        ui.show_sandbox(sb.describe())
        return
    sub = words[0].lower()
    if sub.startswith("-"):
        ui.warn(f"/sandbox does not know {ui.escape(words[0])}. {usage}")
        return
    if sub == "net":
        if len(words) > 2:
            ui.warn(f"/sandbox net does not know {ui.escape(words[2])}. {usage}")
            return
        if len(words) == 1:
            ui.info(f"Sandbox network access: {ui.escape(str(sb.network))}. Change it with /sandbox net on|off")
            return
        val = words[1].lower()
        sb._ensure_docker_probed()
        if val in ("on", "true", "allow"):
            open_already = sb.network == "not blocked"
            sb.allow_network = True
            ui.ok(f"On. Commands could already reach the network: the {ui.escape(str(sb.active_backend))} sandbox can't block it."
                  if open_already else "Sandbox network access: enabled.")
        elif val in ("off", "false", "deny", "block"):
            sb.allow_network = False
            if sb.network == "blocked":
                ui.ok("Sandbox network access: blocked (isolated).")
            else:
                ui.warn(f"Off, but the {ui.escape(str(sb.active_backend))} sandbox can't block the network. /sandbox docker can.")
        else:
            ui.warn(f"Usage: /sandbox net on|off. {usage}")
        return
    if sub == "image":
        if len(words) > 2:
            ui.warn(f"/sandbox image does not know {ui.escape(words[2])}. {usage}")
            return
        if len(words) == 1:
            ui.info(f"Sandbox image: {ui.escape(str(sb.docker_image))}. Change it with /sandbox image <name>")
            _tip_image(sb)
            return
        from swarm.machine import valid_image
        if not valid_image(words[1]):
            name, colon, tag = words[1].rpartition(":") if ":" in words[1].rpartition("/")[2] else (words[1], "", "")
            small = name.lower() + colon + tag
            ui.warn(f"{ui.escape(repr(words[1]))} is not an image name. "
                    + (f"Docker wants it in small letters: /sandbox image {small}" if valid_image(small) else "Example: /sandbox image node:22"))
            return
        sb.docker_image, sb.image_chosen = words[1].strip(), True
        ui.ok(f"Sandbox Docker/gVisor/Kata image set to: {ui.escape(str(sb.docker_image))}")
        if sb.mode == "auto":
            ui.info("In auto mode, commands now run in this image whenever Docker is running. /sandbox os runs them on this PC.")
        elif sb.mode in ("os", "workspace", "off", "bubblewrap", "seatbelt", "mxc"):
            ui.info(f"Commands still run on this PC, as the sandbox is {ui.escape(str(sb.mode))}. /sandbox docker runs them in the image.")
        return
    if sub == "folder":
        _sandbox_folder(sb, arg.split(None, 1)[1].strip() if len(words) > 1 else "")
        return
    if sub == "refresh":
        if len(words) > 1:
            ui.warn(f"/sandbox refresh does not know {ui.escape(words[1])}. {usage}")
            return
        sb.refresh(force=True)
        ui.show_sandbox(sb.describe())
        return
    from swarm.security.sandbox import _MODE_ALIASES, VALID_SANDBOX_MODES
    if sub not in _MODE_ALIASES and sub not in VALID_SANDBOX_MODES:
        near = difflib.get_close_matches(sub, [*VALID_SANDBOX_MODES, *_MODE_ALIASES, "net", "folder", "image", "refresh"], n=1)
        ui.warn(f"/sandbox does not know {ui.escape(words[0][:60])}. " + (f"Did you mean /sandbox {near[0]}? " if near else "") + usage)
        return
    if len(words) > 1:
        ui.warn(f"/sandbox {ui.escape(words[0])} does not know {ui.escape(words[1])}. {usage}")
        return
    if sub == "mxc":
        _sandbox_mxc(sb)
        return
    if sub == "docker" and ui.INTERACTIVE:
        from swarm import machine
        from swarm.cli.picker import Choice, pick
        running, detail = machine.docker_state(timeout=20)
        if not running and detail != "not installed":
            yes = pick("Docker is off. Start it now?", [Choice(True, "Yes, start Docker", machine.WARNING), Choice(False, "No")])
            if not yes or not _start_docker_and_wait():
                ui.info(f"The sandbox stays {ui.escape(str(sb.mode))}.")
                return
    try:
        active = sb.set_mode(sub)
        ui.ok(f"Sandbox mode set to {ui.escape(str(sb.mode))} (active backend: {ui.escape(str(active))}).")
        if sb.in_container:
            _tip_image(sb)
        if sb.mode == "off":
            ui.warn("Commands now also get the API keys and passwords in swax's environment. /sandbox auto keeps them out.")
    except Exception as exc:
        ui.error(ui.escape(_exc_text(exc)))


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


def _remember_rows(records) -> None:
    """What the numbers of the list just shown mean. An ID, or the very file when the same ID is in several folders."""
    ids = [r.session_id for r in records]
    here = runner.sessions.project_dir(runner.harness.workspace.root)
    runner.shown_sessions = [r.path if r.path and (ids.count(r.session_id) > 1 or Path(r.path).parent != here and (here / f"{r.session_id}.json").exists())
                             else r.session_id for r in records]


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
        if wl == "--" and not title_parts:
            title_parts.extend(tokens[i + 1:])
            break
        if wl.startswith("-") and not title_parts:
            raise ValueError(f"Unknown option {w}. Usage: /fork [--from <src>] [--at <turn>] [title]")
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
        ui.warn(ui.escape(_exc_text(exc)))
        return
    if rec is None:
        return
    origin = f" from {ui.escape(str(rec.forked_from))}" if rec.forked_from else ""
    at_s = f" at turn {rec.fork_turn}" if at_turn is not None else ""
    ui.ok(f"Forked session -> {ui.escape(str(rec.session_id))} · {ui.escape(str(rec.title))} ({rec.turns} turn(s){origin}{at_s})")
    ui.info(f"  [dim]Saved to {ui.escape(str(rec.path))} (original session untouched)[/]")


def cmd_sessions(arg):
    from swarm import paths as _paths

    tokens = _tokens(arg)
    words = [t for t, _ in tokens]
    list_flags = {"list", "--all", "-a", "--archived", "--include-archived", "--pinned", "--tag", "--limit"}
    if not words or words[0].lower() in list_flags or words[0].lower().startswith(("--tag=", "--limit=")):
        from swarm.sessions import EVERY, normalize_tag
        limit = 30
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
                if not tag_filter:
                    ui.warn("Usage: /sessions --tag <tag>")
                    return
                i += 1
            elif wl == "--limit" or wl.startswith("--limit="):
                number = wl.split("=", 1)[1] if "=" in wl else words[i + 1] if i + 1 < len(words) else ""
                if not (number.isascii() and number.isdigit() and int(number)):
                    ui.warn("Usage: /sessions --limit <how many chats to show, 1 or more>")
                    return
                limit = int(number)
                i += 1 if "=" in wl else 2
            else:
                ui.warn(f"Unknown /sessions option {ui.escape(repr(words[i]))}.")
                return
        try:
            tag_filter = tag_filter and normalize_tag(tag_filter)
        except ValueError as exc:
            ui.warn(ui.escape(_exc_text(exc)))
            return
        unreadable: list = []
        found = runner.list_sessions(
            limit=EVERY,
            unreadable=unreadable,
            all_projects=all_flag,
            include_archived=include_archived,
            archived_only=archived_only,
            tag=tag_filter,
            pinned_only=pinned_only,
        )
        records = found[:limit]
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
            total=len(found),
            unreadable=unreadable,
        )
        _remember_rows(records)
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
            if tag_filter:
                from swarm.sessions import normalize_tag
                normalize_tag(tag_filter)
            matches = runner.search_sessions(
                query, all_projects=all_flag, include_archived=include_archived, tag=tag_filter, skipped=skipped
            )
        except ValueError as exc:
            ui.warn(ui.escape(_exc_text(exc)))
            return
        ui.show_session_search(query, matches, all_projects=all_flag)
        if matches:
            _remember_rows([m.session for m in matches])
        if skipped:
            ui.warn(f"Not searched, too big: {', '.join(r.session_id for r in skipped[:5])}{' …' if len(skipped) > 5 else ''}")
        return

    if sub == "fork":
        try:
            source, at_turn, title = _parse_fork_args(tokens[1:], allow_positional_source=True)
            rec = runner.fork_session(_row(source), title=title, at_turn=at_turn)
        except (OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
            return
        if rec is None:
            return
        origin = f" from {ui.escape(str(rec.forked_from))}" if rec.forked_from else ""
        at_s = f" at turn {rec.fork_turn}" if at_turn is not None else ""
        ui.ok(f"Forked session -> {ui.escape(str(rec.session_id))} · {ui.escape(str(rec.title))} ({rec.turns} turn(s){origin}{at_s})")
        return

    if sub in ("pin", "unpin"):
        if len(tail) != 1 or tail[0].startswith("-"):
            ui.warn(f"Usage: /sessions {sub} <session-id>")
            return
        try:
            rec = runner.pin_session(_row(tail[0]), sub == "pin")
            verb = "Pinned" if sub == "pin" else "Unpinned"
            ui.ok(f"{verb} session {ui.escape(str(rec.session_id))} ({ui.escape(str(rec.title))}).")
        except (OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
        return

    if sub in ("archive", "unarchive"):
        if len(tail) != 1 or tail[0].startswith("-"):
            ui.warn(f"Usage: /sessions {sub} <session-id>")
            return
        try:
            rec = runner.archive_session(_row(tail[0]), sub == "archive")
            verb = "Archived" if sub == "archive" else "Unarchived"
            ui.ok(f"{verb} session {ui.escape(str(rec.session_id))} ({ui.escape(str(rec.title))}).")
        except (OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
        return

    if sub in ("tag", "untag"):
        if len(tail) < 2 or tail[0].startswith("-"):
            ui.warn(f"Usage: /sessions {sub} <session-id> <tag1> [tag2 ...]")
            return
        target_id, tags_in = _row(tail[0]), [t for w in tail[1:] for t in w.split(",") if t.strip()]
        try:
            rec = runner.tag_session(target_id, tags_in, remove=(sub == "untag"))
            tag_str = " ".join(f"#{t}" for t in rec.tags) if rec.tags else "(none)"
            ui.ok(f"Updated tags for {ui.escape(str(rec.session_id))} ({ui.escape(str(rec.title))}): {ui.escape(tag_str)}")
        except (OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
        return

    if sub in ("title", "rename"):
        if len(tail) < 2 or tail[0].startswith("-"):
            ui.warn("Usage: /sessions title <session-id> <new title>")
            return
        target_id, new_title = _row(tail[0]), _title(tokens[2:])
        try:
            rec = runner.retitle_session(target_id, new_title)
            ui.ok(f"Renamed session {ui.escape(str(rec.session_id))} -> {ui.escape(str(rec.title))}")
        except (OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
        return

    if sub == "save":
        if not runner.harness.history:
            ui.warn("Nothing in conversation history to save yet.")
            return
        try:
            rec = runner.save_session(title=_title(tokens[1:]))
        except OSError as exc:
            ui.warn(f"This chat could not be saved: {ui.escape(exc.strerror or str(exc))}")
            return
        ui.ok(f"Saved session {ui.escape(str(rec.session_id))} ({rec.turns} turn(s)) -> {ui.escape(str(rec.path))}")
        return
    if sub in ("load", "resume"):
        cmd_resume(rest or "latest")
        return
    if sub in ("delete", "rm"):
        if len(tail) != 1 or tail[0].startswith("-"):
            ui.warn("Usage: /sessions delete <session-id>")
            return
        try:
            was = runner.session_id
            rec = runner.delete_session(_row(tail[0]))
            elsewhere = f" It was of the folder {ui.escape(rec.root)}." if rec.root and Path(rec.root) != runner.harness.workspace.root.resolve() else ""
            ui.ok(f"Deleted session {ui.escape(str(rec.session_id))} ({ui.escape(str(rec.title))}).{elsewhere}")
            if was and rec.session_id == was and runner.session_id != was:
                ui.info("It is still open in this window: what you write next saves it again, with all that was said. /clear starts an empty one.")
        except (OSError, ValueError) as exc:
            ui.warn(ui.escape(_exc_text(exc)))
        return
    if sub in ("paths", "home"):
        if tail:
            ui.warn(f"/sessions {sub} does not know {ui.escape(tail[0])}. Usage: /sessions paths")
            return
        info = _paths.describe_paths(runner.harness.workspace.root)
        ui.show_session_paths(info)
        return
    near = difflib.get_close_matches(sub, ["list", "search", "fork", "pin", "unpin", "archive", "unarchive", "tag", "untag", "title", "save", "resume", "delete", "paths"], 1, 0.6)
    ui.warn(
        f"/sessions does not know {ui.escape(words[0][:60])}. " + (f"Did you mean /sessions {near[0]}? " if near else "") +
        "Usage: /sessions [--all] [--archived] [--pinned] [--tag <t>] [--limit <n>] | search <q> | "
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

    usage = "Usage: /resume [list | latest | <id|number>]"
    raw = arg.strip()
    words = raw.split()
    if words and words[0].lower() in ("list", "--list", "-l"):
        if len(words) > 1:
            ui.warn(f"/resume list does not know {ui.escape(words[1])}. {usage}")
            return
        from swarm.sessions import EVERY
        unreadable: list = []
        found = runner.list_sessions(all_projects=False, limit=EVERY, unreadable=unreadable)
        records = found[:30]
        if not records and not unreadable:
            ui.info("No saved sessions for this folder yet. Use `/sessions --all` to check other folders.")
            return
        ui.show_sessions(records, active_id=runner.session_id or "", all_projects=False,
                         home_dir=str(_paths.sessions_root()), total=len(found), unreadable=unreadable)
        _remember_rows(records)
        ui.info("[dim]Tip: run `/resume 1` (the first one here), `/resume <number>`, or `/resume <id-prefix>`.[/]")
        return
    if words and words[0].startswith("-"):
        ui.warn(f"/resume does not know {ui.escape(words[0])}. {usage}")
        return

    if len(raw) > 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1].strip()
    target = raw or "latest"
    if not raw and ui.INTERACTIVE:
        target = _pick_session()
        if target is None:
            return
    try:
        rec = runner.resume_session(_row(target))
    except (OSError, ValueError) as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return
    if rec is None:                         # an editor opens it as a chat of its own
        return
    ui.ok(f"Resumed session {ui.escape(str(rec.session_id))} · {ui.escape(str(rec.title))} ({rec.turns} turn(s), {rec.message_count} messages)")
    if rec.root and Path(rec.root) != runner.harness.workspace.root.resolve():
        ui.warn(f"This chat was made in another folder, {ui.escape(rec.root)}. From now on it works in this folder and is saved with its chats. "
                "The one over there stays as it is.")
    u_txt, a_txt = last_exchange(runner.harness.history)
    if u_txt:
        ui.info(f"  [dim]Last prompt:[/] {ui.escape(u_txt)}")
    if a_txt:
        ui.info(f"  [dim]Last answer:[/] {ui.escape(a_txt)}")
    if runner.harness.ce.todos:
        ui.show_todos(runner.harness.ce.todos.to_dicts())


DELEGATING = "Delegate Mode is on: the lead only reads and coordinates. `/team delegate off` ends that."


def _delegating() -> bool:
    team = getattr(runner.hub, "team", None)
    return team is not None and team.leads_only(runner.name)


def cmd_permissions(arg):
    from swarm.security.permissions import rule_gap, rule_problem

    usage = "Usage: /permissions [default|auto-edit|plan|yolo | session approved|always-ask|deny|reset | allow|ask|deny|remove <rule>]"
    words = arg.split()
    pm = runner.permissions
    if not words:
        ui.show_permissions(pm.describe())
        if _delegating():
            ui.info(f"{DELEGATING} The mode above is that of its teammates; the rules hold for all.")
        return
    sub = words[0].lower()
    rest = _first_word(arg)[1]
    if sub in ("allow", "deny"):                # both are always saved
        rest = re.sub(r"\s+--save$|^--save\s+", "", rest)
    if sub in ("default", "auto-edit", "plan", "yolo"):
        if len(words) > 1:
            ui.warn(f"/permissions {sub} does not know {ui.escape(words[1])}. {usage}")
            return
        pm.set_mode(sub)
        ui.ok(f"Permission mode set to {sub}{' for the teammates' if _delegating() else ''}.")
        if _delegating():
            ui.info(DELEGATING)
        if sub == "yolo" and hasattr(runner, "full_access"):
            runner.full_access()
        return
    if sub == "session":
        if len(words) > 2:
            ui.warn(f"/permissions session does not know {ui.escape(words[2])}. {usage}")
            return
        if not rest:
            ui.info(f"Session execution policy: [bold]{ui.escape(str(pm.session_policy))}[/] "
                    "(change with: /permissions session approved | always-ask | deny | default | reset)")
            return
        try:
            pol = pm.set_session_policy(words[1])
            ui.ok(f"Session execution policy set to `{ui.escape(str(pol))}`.")
        except ValueError as exc:
            ui.warn(ui.escape(_exc_text(exc)))
        return
    if sub in ("allow", "deny", "ask") and rest:
        known = [t for source in runner.harness.toolbox.describe() for t in source["tools"]]
        servers = [s["name"] for s in runner.harness.toolbox.mcp.describe()]
        if problem := rule_problem(rest.replace("--save", "").strip(), known, servers):
            ui.warn(f"Not saved: {ui.escape(str(problem))}")
            return
        if sub != "allow" and (note := rule_gap(rest)):
            ui.info(ui.escape(str(note)))
    if sub == "remove" and rest:
        every = [*pm.allow_rules, *pm.deny_rules, *pm.ask_rules, *pm.session_allow, *pm.session_deny, *pm.session_ask]
        was = pm.remove(rest)
        if not was:
            near = difflib.get_close_matches(rest, every, n=1)
            ui.warn(f"There is no rule {ui.escape(rest)}. " + (f"Did you mean: {ui.escape(near[0])}" if near else "/permissions shows them all."))
            return
        ui.ok(f"Removed {ui.escape(rest)} from {' and '.join(was)}.")
        _say_kept_config()
        return
    if sub == "allow" and rest:
        pm.add_allow(rest, persist=True)
        ui.ok(f"Saved allow rule: {ui.escape(rest)}")
        _say_kept_config()
        if re.fullmatch(r"[*?]+(:[*?]*)?", rest):
            ui.warn("This allows every tool without a question, except what is dangerous or touches secrets. /permissions remove takes it back.")
        if rest in (*pm.deny_rules, *pm.session_deny):
            ui.warn(f"There is a deny rule for the same, and deny wins. /permissions remove {ui.escape(rest)} takes out both.")
        return
    if sub == "deny" and rest:
        pm.add_deny(rest, persist=True)
        ui.ok(f"Saved deny rule: {ui.escape(rest)}")
        _say_kept_config()
        return
    if sub == "ask" and rest:
        persist = "--save" in words[1:]
        rule = " ".join(w for w in words[1:] if w != "--save").strip()
        if rule:
            pm.add_ask(rule, persist=persist)
            ui.ok(f"{'Saved' if persist else 'Session'} always-ask rule: {ui.escape(rule)}")
            return
    if sub in ("allow-once", "allow-session", "allow-always", "always-ask", "deny-session", "deny-req"):
        if len(words) != 2 or words[1].startswith("-"):
            ui.warn(f"Usage: /permissions {sub} <request_id>. {usage}")
            return
        req_id = words[1]
        action = "deny" if sub == "deny-req" else sub.replace("-", "_")
        ok = runner.perm_decide(req_id, action)
        ui.ok(_DECIDED[action]) if ok else ui.warn(f"No pending permission request {ui.escape(repr(req_id))}.")
        return
    ui.warn(usage)


def cmd_guardrails(arg):
    """6-layer AI Guardrails: /guardrails [relaxed|standard|strict|off | audit | test <text> | clear-taint]"""
    from swarm.sessions import local_time
    from swarm.security.guardrails import (
        DLPScanner,
        InjectionScanner,
        StaticCodeSafetyScanner,
        VALID_PROFILES,
    )

    usage = "Usage: /guardrails [status | relaxed|standard|strict|off | audit | test <text> | clear-taint]"
    gr = runner.guardrails
    words = arg.split()
    if not words or words[0].lower() == "status":
        if len(words) > 1:
            ui.warn(f"/guardrails status does not know {ui.escape(words[1])}. {usage}")
            return
        ui.show_guardrails(gr.describe())
        return
    sub = words[0].lower()
    rest = _first_word(arg)[1].strip()
    if sub in VALID_PROFILES:
        if len(words) > 1:
            ui.warn(f"/guardrails {sub} does not know {ui.escape(words[1])}. {usage}")
            return
        gr.set_profile(sub)
        ui.ok(f"Guardrail profile set to {sub}.")
        if sub == "off":
            ui.warn("Nothing is checked now: API keys in files and output go to the model, and swax may edit .env and .git. /guardrails standard turns it on again.")
        return
    if sub == "clear-taint":
        if len(words) > 1:
            ui.warn(f"/guardrails clear-taint does not know {ui.escape(words[1])}. {usage}")
            return
        was = gr._tainted_reason
        gr.clear_taint()
        ui.ok(f"Unlocked. It was locked because {ui.escape(was)}." if was else "Nothing was locked.")
        return
    if sub == "audit":
        if len(words) > 1:
            ui.warn(f"/guardrails audit does not know {ui.escape(words[1])}. {usage}")
            return
        rows = gr.recent_audit(20)
        if not rows:
            ui.info("No guardrail audit entries yet.")
            return
        ui.show_guardrails_audit(rows, local_time)
        return
    if sub == "test" and rest:
        sec = DLPScanner.find_secrets(rest)
        inj = InjectionScanner.scan(rest) + (["hidden_characters"] if InjectionScanner.strip_bidi(rest)[1] else [])
        risk = StaticCodeSafetyScanner.scan("sample.py", rest)
        ui.show_guardrails_scan(sec, inj, risk)
        return
    near = difflib.get_close_matches(sub, [*VALID_PROFILES, "status", "audit", "test", "clear-taint"], n=1)
    ui.warn((f"/guardrails does not know {ui.escape(words[0][:60])}. " + (f"Did you mean /guardrails {near[0]}? " if near else "") if sub != "test" else "") + usage)


def cmd_apps(arg):
    """Authorize and scope external apps by role (desktop, web, MCP) so swax never guesses."""
    from swarm.security import apps as _apps
    from swarm.tools import computer as _computer

    reg = _apps.registry()
    tokens = _split(arg) if arg else []
    sub = tokens[0].lower() if tokens else "list"

    if sub in ("list", "status", "show"):
        if len(tokens) > 1:
            ui.warn(f"/apps {ui.escape(sub)} takes no extra arguments. Usage: /apps [list | suggest | wizard | scan | add | policy | enable | disable | remove | mode | check | clear --yes]")
            return
        ui.show_apps(reg.describe(), computer_on=_computer.on(), computer_supported=_computer.supported())
        return

    if sub in ("suggest", "wizard", "discover"):
        if len(tokens) > 1:
            ui.warn(f"/apps {ui.escape(sub)} takes no extra arguments.")
            return
        mcp_rows = []
        try:
            mcp_rows = runner.harness.toolbox.mcp.describe()
        except Exception:
            pass
        result = _apps.suggest_apps(mcp_servers=mcp_rows, limit=8)
        ui.show_apps_suggestions(result)
        if sub != "wizard":
            return
        items = result.get("suggestions") or []
        if not items:
            reg.mark_onboarded(True)
            return
        if not sys.stdin.isatty():
            ui.info("Interactive wizard requires a terminal. In VS Code, run `/apps` to use the visual setup panel, or authorize directly with `/apps add <role> <target>`.")
            return
        try:
            choice = input("Authorize which? (numbers e.g. 1,2 | r = recommended | s = skip): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ui.info("Skipped.")
            return
        if not choice or choice in ("s", "skip", "q", "quit", "n", "no"):
            reg.mark_onboarded(True)
            ui.info("Skipped. You can run `/apps wizard` anytime.")
            return
        if choice in ("r", "rec", "recommended"):
            selected = [it for it in items if it.get("recommended") and not it.get("already_authorized")]
            if not selected:
                selected = [it for it in items if not it.get("already_authorized")][:3]
        else:
            nums: list[int] = []
            for part in re.split(r"[\s,]+", choice):
                if not part:
                    continue
                if not part.isdigit():
                    ui.warn(f"Invalid selection {ui.escape(part)}. Enter numbers like 1,2, 'r', or 's'.")
                    return
                idx = int(part)
                if idx < 1 or idx > len(items):
                    ui.warn(f"Number {idx} is out of range (1..{len(items)}).")
                    return
                if idx not in nums:
                    nums.append(idx)
            selected = [items[idx - 1] for idx in nums]
        if not selected:
            reg.mark_onboarded(True)
            ui.info("Nothing new selected.")
            return
        batch_items = [
            {
                "role": it["role"],
                "kind": it["kind"],
                "target": it["target"],
                "label": it["label"],
                "exact": True,
                "read": (it.get("default_policy") or {}).get("read"),
                "write": (it.get("default_policy") or {}).get("write"),
                "risky": (it.get("default_policy") or {}).get("risky"),
            }
            for it in selected
        ]
        res = reg.add_batch(batch_items)
        if res["added"]:
            names = ", ".join(f"{a['role']} ({a['label']})" for a in res["added"])
            ui.ok(f"Authorized {len(res['added'])} app(s): {ui.escape(names)}. Mode is now [bold]{reg.mode}[/].")
        for err in res["errors"]:
            ui.warn(f"Skipped {ui.escape(err.get('target', ''))}: {ui.escape(err.get('error', ''))}")
        return

    if sub == "scan":
        if not _computer.supported():
            ui.warn("Desktop app scanning is unavailable in this environment (no desktop UI session).")
            return
        query = " ".join(tokens[1:]).strip()
        items = _apps.scan_installed_apps(query, limit=60)
        ui.show_apps_scan(items, query=query)
        return

    if sub == "mode":
        if len(tokens) == 1:
            ui.info(f"Authorized Apps mode is currently [bold]{reg.mode}[/]. Switch with `/apps mode strict` or `/apps mode balanced`.")
            return
        if len(tokens) != 2:
            ui.warn("Usage: /apps mode [strict | balanced]")
            return
        try:
            new_mode = reg.set_mode(tokens[1])
            desc = "only authorized apps are visible and usable" if new_mode == "strict" else "authorized apps are preferred; unlisted apps ask once per chat"
            ui.ok(f"Authorized Apps mode set to [bold]{new_mode}[/] ({desc}).")
        except _apps.AppAuthError as exc:
            ui.warn(ui.escape(str(exc)))
        return

    if sub == "add":
        pos: list[str] = []
        kind: str = ""
        read_p: str | None = None
        write_p: str | None = None
        risky_p: str | None = None
        label = ""
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--kind", "--read", "--write", "--risky", "--send", "--label"):
                if i + 1 >= len(tokens):
                    ui.warn(f"Missing value after {ui.escape(tok)}.")
                    return
                val = tokens[i + 1]
                if tok == "--kind":
                    kind = val.strip().lower()
                elif tok == "--read":
                    read_p = val
                elif tok == "--write":
                    write_p = val
                elif tok in ("--risky", "--send"):
                    risky_p = val
                elif tok == "--label":
                    label = val
                i += 2
            elif tok.startswith("-"):
                ui.warn(f"/apps add does not know flag {ui.escape(tok)}. Valid flags: --kind, --read, --write, --risky, --label.")
                return
            else:
                pos.append(tok)
                i += 1
        if len(pos) < 2:
            ui.warn('Usage: /apps add <role> <app-or-url> [--kind desktop|web|mcp] [--read allow|ask|block] [--write allow|ask|block] [--risky ask|block] [--label "Name"]')
            return
        role = pos[0]
        raw_target = " ".join(pos[1:]).strip()
        if not kind:
            if re.match(r"(?i)^(?:[a-z][a-z0-9+.-]*:|\*\.)", raw_target):
                kind = "web"
            else:
                mcp_names = set()
                try:
                    mcp_names = {str(r.get("name", "")).lower() for r in runner.harness.toolbox.mcp.describe()}
                except Exception:
                    pass
                kind = "mcp" if raw_target.lower() in mcp_names else "desktop"
                if kind == "desktop" and _apps.looks_like_web(raw_target):
                    try:                                            # paint.net is a program when it is installed
                        found = _apps.resolve_desktop_target(raw_target)[0]
                    except _apps.AppAuthError:
                        found = ""
                    if found in ("", raw_target.lower()):
                        kind = "web"
        try:
            _apps.normalize_role(role)
            if kind == "desktop":
                target, auto_label = _apps.resolve_desktop_target(raw_target)
                display = label or auto_label
            elif kind == "web":
                target = raw_target
                display = label or raw_target.removeprefix("https://").removeprefix("http://").split("/")[0]
            elif kind == "mcp":
                target = raw_target
                display = label or raw_target
            else:
                raise _apps.AppAuthError(f"Unknown kind {kind!r}. Choose desktop, web, or mcp.")
            entry = reg.add(
                role, target, kind=kind, label=display,  # type: ignore[arg-type]
                read=read_p, write=write_p, risky=risky_p,
            )
            ui.ok(
                f"Authorized [bold]{ui.escape(entry.role)}[/] -> {ui.escape(entry.label)} "
                f"([dim]{entry.kind}: {ui.escape(entry.target)}[/], read={entry.policy.read}, write={entry.policy.write}, send/del={entry.policy.risky}, mode={reg.mode})."
            )
        except _apps.AppAuthError as exc:
            ui.warn(ui.escape(str(exc)))
        return

    if sub == "policy":
        if len(tokens) != 4:
            ui.warn("Usage: /apps policy <role> <read|write|risky> <allow|ask|block>")
            return
        role, field_name, value = tokens[1], tokens[2].lower(), tokens[3].lower()
        if field_name in ("send", "delete", "send/delete"):
            field_name = "risky"
        if field_name not in ("read", "write", "risky"):
            ui.warn(f"Unknown policy field {ui.escape(tokens[2])}. Choose read, write, or risky.")
            return
        try:
            entry = reg.update(role, **{field_name: value})
            ui.ok(
                f"Updated [bold]{ui.escape(entry.role)}[/] ({ui.escape(entry.label)}): "
                f"read={entry.policy.read}, write={entry.policy.write}, send/del={entry.policy.risky}."
            )
        except _apps.AppAuthError as exc:
            ui.warn(ui.escape(str(exc)))
        return

    if sub in ("enable", "disable", "pause", "resume"):
        if len(tokens) != 2:
            ui.warn(f"Usage: /apps {sub} <role>")
            return
        enable = sub in ("enable", "resume")
        try:
            entry = reg.update(tokens[1], enabled=enable)
            ui.ok(f"{'Enabled' if enable else 'Paused'} authorized app [bold]{ui.escape(entry.role)}[/] ({ui.escape(entry.label)}).")
        except _apps.AppAuthError as exc:
            ui.warn(ui.escape(str(exc)))
        return

    if sub in ("remove", "rm", "delete"):
        if len(tokens) != 2:
            ui.warn("Usage: /apps remove <role>")
            return
        try:
            removed = reg.remove(tokens[1])
            ui.ok(f"Removed authorized app [bold]{ui.escape(removed.role)}[/] ({ui.escape(removed.label)}).")
        except _apps.AppAuthError as exc:
            ui.warn(ui.escape(str(exc)))
        return

    if sub == "check":
        if len(tokens) < 2:
            ui.warn("Usage: /apps check <app-exe-or-url>")
            return
        target = " ".join(tokens[1:]).strip()
        ui.show_apps_check(reg.check_diagnostic(target))
        return

    if sub == "audit":
        if len(tokens) > 2:
            ui.warn("Usage: /apps audit [limit]")
            return
        lim = 30
        if len(tokens) == 2:
            if not tokens[1].isdigit() or int(tokens[1]) < 1:
                ui.warn(f"Invalid audit limit {ui.escape(tokens[1])}. Usage: /apps audit [1..200]")
                return
            lim = min(200, int(tokens[1]))
        ui.show_apps_audit(_apps.recent_audit(lim), audit_file=str(_apps.audit_path()))
        return

    if sub == "clear":
        if len(tokens) != 2 or tokens[1] != "--yes":
            ui.warn("Refused: pass `/apps clear --yes` to remove all authorized apps.")
            return
        n = reg.clear()
        ui.ok(f"Cleared {n} authorized app(s). Mode is now {reg.mode}.")
        return

    ui.warn(
        f"/apps does not know {ui.escape(sub)}. "
        "Usage: /apps [list | suggest | wizard | scan [query] | add <role> <app|url> | policy <role> <read|write|risky> <allow|ask|block> | enable <role> | disable <role> | remove <role> | mode strict|balanced | check <target> | audit [N] | clear --yes]"
    )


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

    usage = "Usage: /eval [offline|run] [suite] [--suite <name>] [--category <cat>] [--models <a,b>] [--only <ids>] [--limit N] [--trials N] [--baseline <file>] [--save-baseline <file>] [--opik] [--trust]"
    words = _split(arg)
    yes = "--trust" in words
    words = [w for w in words if w != "--trust"]
    offline = not words or words[0].lower() == "offline" or "--offline" in words
    push_opik = "--opik" in words
    suite = "evals"
    suite_set = False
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
        elif w in ("--suite", "--category", "--models", "--model", "--only", "--limit", "--trials", "--baseline", "--save-baseline"):
            if i + 1 >= len(words) or words[i + 1].startswith("-"):
                ui.warn(f"/eval {w} needs a value. {usage}")
                return
            val = words[i + 1]
            if w in ("--models", "--model", "--only") and not val.strip(" ,"):
                ui.warn(f"/eval {w} needs a name. {usage}")
                return
            if w == "--suite":
                suite, suite_set = val, True
            elif w == "--category":
                category = val
            elif w in ("--models", "--model"):
                models = [m.strip() for m in val.split(",") if m.strip()]
            elif w == "--only":
                only = [c.strip() for c in val.split(",") if c.strip()]
            elif w == "--limit":
                if not (val.isascii() and val.isdigit()) or int(val) < 1:
                    ui.warn(f"/eval --limit must be a positive integer, not {ui.escape(repr(val))}. {usage}")
                    return
                limit = int(val)
            elif w == "--trials":
                if not (val.isascii() and val.isdigit()) or int(val) < 1:
                    ui.warn(f"/eval --trials must be a positive integer, not {ui.escape(repr(val))}. {usage}")
                    return
                trials = int(val)
            elif w == "--baseline":
                baseline = val
            else:
                save_baseline = val
            i += 2
        elif w.startswith("-"):
            near = difflib.get_close_matches(w, re.findall(r"--[a-z-]+", usage), n=1)
            ui.warn(f"/eval does not know {ui.escape(w[:40])}. " + (f"Did you mean {near[0]}? " if near else "") + usage)
            return
        elif not suite_set:
            suite, suite_set = w, True
            i += 1
        else:
            ui.warn(f"/eval does not know extra argument {ui.escape(w[:40])}. {usage}")
            return
    from swarm.evals.harbor import is_harbor
    if is_harbor(suite):
        ui.warn("These tasks take minutes each. Run them in a terminal of their own: "
                f"swax --eval --suite {ui.escape(suite)} --limit 10{' --offline' if offline else ''}")
        return
    if not models and not offline:
        models = [runner.harness.model]
    try:
        if not _may_run(suite, yes, f"/eval {arg.strip() or 'offline'}"):
            return
        ev = EvalRunner()
        started = lambda case, number, total: ui.set_status(f"Eval {number} of {total}: {ui.escape(str(case.id))}…")
        report = runner.call(ev.run_suite(
            suite, models=models, offline=offline, category=category,
            only=only, limit=limit, trials=trials, push_opik=push_opik,
            baseline_path=baseline, save_baseline_path=save_baseline, on_start=started,
        ), timeout=600)
        ui.show_eval_report(report)
    except TimeoutError:
        ui.error("The cases did not end within 10 minutes, so there is no report. Take fewer with --limit or --only, or run them in a terminal of their own: "
                 f"swax --eval --suite {ui.escape(suite)}{' --offline' if offline else ''}")
    except Exception as exc:
        ui.error(f"Eval error: {ui.escape(_exc_text(exc))}")
    finally:
        ui.set_status(None)


def cmd_replay(arg):
    """Flight Recorder & Session Replay: /replay [list [--failed] | inspect <id> | run <id> | export-eval <id> [out]]"""
    from swarm.evals.replay import ReplayStore

    usage = "Usage: /replay [list [--failed] | inspect <id> | run <id> [profile] | export-eval <id> [out.json]]"
    store = ReplayStore()
    words = _split(arg)
    if words[:1] == ["--failed"]:
        words.insert(0, "list")
    if not words or words[0].lower() == "list":
        extra = [w for w in words[1:] if w != "--failed"]
        if extra:
            ui.warn(f"/replay list does not know {ui.escape(extra[0])}. {usage}")
            return
        failed_only = "--failed" in words[1:]
        tapes = store.list(failed_only=failed_only)
        if problem := getattr(getattr(runner, "recorder", None), "save_error", ""):
            ui.warn(f"The last turn could not be saved: {ui.escape(str(problem))}")
        if not tapes:
            ui.info("No matching session tapes recorded yet (tapes auto-save in ~/.swax/replays/ during each turn).")
            return
        ui.show_replay_list(tapes)
        return
    sub = words[0].lower()
    rest = words[1:]
    try:
        if sub == "inspect":
            if len(rest) > 1 or (rest and rest[0].startswith("-")):
                bad = rest[0] if rest and rest[0].startswith("-") else rest[1]
                ui.warn(f"/replay inspect does not know {ui.escape(bad)}. {usage}")
                return
            info = store.inspect(rest[0] if rest else "latest")
            ui.show_replay_timeline(info)
            return
        if sub == "run":
            if len(rest) > 2 or any(w.startswith("-") for w in rest):
                bad = next((w for w in rest if w.startswith("-")), rest[2])
                ui.warn(f"/replay run does not know {ui.escape(bad)}. {usage}")
                return
            target = rest[0] if rest else "latest"
            from swarm.security.guardrails import VALID_PROFILES
            profile = rest[1].lower() if len(rest) == 2 else "standard"
            if profile not in VALID_PROFILES:
                ui.warn(f"There is no guardrail profile {ui.escape(repr(rest[1]))}. It is one of: {', '.join(VALID_PROFILES)}")
                return
            res = runner.call(store.replay_frozen(target, guardrail_profile=profile), timeout=120)
            ui.ok(f"Replay {ui.escape(str(res['tape_id']))} -> status={ui.escape(str(res['status']))} "
                  f"(guardrail_blocks={len(res['guardrail_blocks'])}, tool_errors={len(res['tool_errors'])})")
            ui.info("It ran on a copy of the project, which is deleted again. Your files were not touched.")
            if res.get("not_run"):
                ui.warn(f"{len(res['not_run'])} step(s) were not run, as they could reach out of the copy ({ui.escape(', '.join(sorted(set(res['not_run']))))}), so the result may differ.")
            return
        if sub == "export-eval":
            if len(rest) > 2 or any(w.startswith("-") for w in rest):
                bad = next((w for w in rest if w.startswith("-")), rest[2])
                ui.warn(f"/replay export-eval does not know {ui.escape(bad)}. {usage}")
                return
            target = rest[0] if rest else "latest-failed"
            out = rest[1] if len(rest) == 2 else None
            path, case = store.export_to_eval(target, out_path=out)
            ui.ok(f"Exported regression eval `{ui.escape(str(case['id']))}` -> {ui.escape(str(path))}")
            return
    except Exception as exc:
        ui.error(f"Replay error: {ui.escape(_exc_text(exc))}")
        return
    near = difflib.get_close_matches(sub, ("list", "inspect", "run", "export-eval"), n=1)
    ui.warn(f"/replay does not know {ui.escape(words[0])}. " + (f"Did you mean /replay {near[0]}? " if near else "") + usage)


def cmd_mcp(arg):
    usage = "Usage: /mcp [status | list | add <name> <url|cmd...> | reconnect <name> | remove <name> | reload]"
    words = _split(arg)
    mcp = runner.harness.toolbox.mcp
    sub = words[0].lower() if words else "status"
    rest = words[1:]
    if sub in ("status", "list"):
        if rest:
            ui.warn(f"/mcp {sub} does not know {ui.escape(rest[0])}. {usage}")
            return
        ui.show_mcp(mcp.describe(), mcp.config_path, mcp.notes())
        return

    def key(name):
        return name.strip().lower().replace("-", "_")

    def unknown(name):
        near = difflib.get_close_matches(key(name), list(mcp.clients), 1, 0.5)
        ui.warn(f"No MCP server named {ui.escape(repr(name))}. " + (f"Did you mean {near[0]}?" if near else "/mcp lists them."))

    own_file = ui.escape(str(mcp.config_path or ".agent/mcp.json"))
    try:
        if sub == "add":
            if len(rest) < 2 or rest[0].startswith("-"):
                ui.warn(f"Usage: /mcp add <name> <https://url/mcp | command [args...]>. {usage}")
                return
            if key(rest[0]) in mcp.clients:
                ui.warn(f"There is already an MCP server named {key(rest[0])}. To replace it, first /mcp remove {key(rest[0])}")
                return
            info = runner.mcp_add(rest[0], rest[1:])
            if info["status"] == "connected":
                ui.ok(f"Connected MCP server {ui.escape(str(info['name']))} ({len(info['tools'])} tool(s)).")
            else:
                ui.warn(f"Added MCP server {ui.escape(str(info['name']))}, currently offline: {ui.escape(str(info['error']))}")
            ui.info(f"It is there until swax ends. To have it every time, write it into {own_file}")
            return
        if sub == "remove":
            if len(rest) != 1 or rest[0].startswith("-"):
                ui.warn(f"Usage: /mcp remove <name>. {usage}")
                return
            client = mcp.clients.get(key(rest[0]))
            if client is None or not runner.mcp_remove(rest[0]):
                unknown(rest[0])
                return
            ui.ok(f"Removed MCP server {client.spec.name}." + (" It stands in an mcp.json, so it is back at the next start: "
                  f'delete it there, or give it "disabled": true' if client.from_file else ""))
            return
        if sub == "reconnect":
            if len(rest) != 1 or rest[0].startswith("-"):
                ui.warn(f"Usage: /mcp reconnect <name>. {usage}")
                return
            if key(rest[0]) not in mcp.clients:
                unknown(rest[0])
                return
            info = runner.mcp_reconnect(rest[0])
            if info["status"] == "connected":
                ui.ok(f"Reconnected MCP server {ui.escape(str(info['name']))} ({len(info['tools'])} tool(s)).")
            else:
                ui.error(f"Reconnect failed for {ui.escape(str(info['name']))}: {ui.escape(str(info['error']))}")
            return
        if sub == "reload":
            if rest:
                ui.warn(f"/mcp reload does not know {ui.escape(rest[0])}. {usage}")
                return
            servers = runner.mcp_reload()
            ui.ok(f"Reloaded MCP config ({len(servers)} server(s)).")
            ui.show_mcp(servers, mcp.config_path, mcp.notes())
            return
    except Exception as exc:
        ui.error(f"MCP error: {ui.escape(_exc_text(exc)) or 'no answer in time. It goes on trying; /mcp shows how it is'}")
        return
    near = difflib.get_close_matches(sub, ["status", "list", "add", "reconnect", "remove", "reload"], 1, 0.5)
    ui.warn(f"/mcp does not know {ui.escape(words[0])}. " + (f"Did you mean /mcp {near[0]}? " if near else "") + usage)


def cmd_subagent(arg):
    usage = "Usage: /subagent [--agent <name>] [--resume <sub-id>] [--worktree] [--plan|--verify] [--keep] [--model <spec>] <question>  |  /subagent --list"
    typed = list(re.finditer(r"\S+", arg))
    words = [w[0] for w in typed]
    if words and words[0].lower() == "--list":
        if len(words) > 1:
            ui.warn(f"/subagent --list does not know {ui.escape(words[1])}. {usage}")
            return
        from swarm.context import agents_def as _agents_def
        found = _agents_def.discover_agents(runner.harness.workspace.root)
        resumable = getattr(runner.harness, "_subagent_sessions", {})
        ui.show_subagents_list(found, resumable)
        return
    given: dict[str, str] = {}
    i = 0
    while i < len(words) and words[i].startswith("-"):
        w = words[i].lower()
        if w in ("--keep", "--verify", "--plan", "--worktree"):
            given[w] = ""
            i += 1
        elif w in ("--agent", "--resume", "--model"):
            if i + 1 >= len(words) or words[i + 1].startswith("-"):
                ui.warn(f"/subagent {w} needs a value. {usage}")
                return
            given[w] = words[i + 1]
            i += 2
        else:
            ui.warn(f"/subagent does not know {ui.escape(words[i][:40])}. {usage}")
            return
    question = arg[typed[i].start():].strip() if i < len(words) else ""        # as typed: it can be code
    # Each of these says who it is, or where it works. One that goes on is who and where it was.
    for group in (("--resume", "--agent", "--plan", "--verify"), ("--resume", "--worktree")):
        if len(both := [f for f in group if f in given]) > 1:
            ui.warn(f"{' and '.join(both)} do not go together: give one of them, not together. {usage}")
            return
    keep, model_spec = "--keep" in given, given.get("--model")
    mode = "verify" if "--verify" in given else "plan" if "--plan" in given else "explore"
    isolation = "worktree" if "--worktree" in given else None
    agent_name, resume_id = given.get("--agent"), given.get("--resume")
    if agent_name:
        from swarm.context import agents_def as _agents_def
        there = _agents_def.discover_agents(runner.harness.workspace.root)
        hit = agent_name if agent_name in there else next((n for n in there if n.lower() == agent_name.lower()), None)
        if hit is None:
            near = difflib.get_close_matches(agent_name.lower(), list(there), n=1)
            ui.warn(f"No agent is called {ui.escape(repr(agent_name))}. "
                    + (f"Did you mean {ui.escape(near[0])}?" if near else f"There are: {ui.escape(', '.join(sorted(there)))}."))
            return
        agent_name = hit
    if resume_id:
        resume_id = resume_id.lower()
        if resume_id not in (getattr(runner.harness, "_subagent_sessions", None) or {}):
            ui.warn(f"No subagent {ui.escape(resume_id)} to go on with. /subagent --list shows those that can.")
            return
    if not question:
        ui.warn(usage)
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
        if getattr(res, "error", "") and not res.steps:                 # it did not even start
            ui.error(f"Subagent failed: {ui.escape(str(res.report).strip('()'))}")
            return
        ui.show_subagent_report(res.sub_id, res.agent_name or res.mode, res.model_name, res.steps, res.seconds,
                                res.report, partial=res.partial, kept=keep)
        if res.worktree_branch:
            ui.info(f"Subagent modified files in worktree branch [bold]{ui.escape(str(res.worktree_branch))}[/] ({ui.escape(str(res.worktree_path))}).")
    except Exception as exc:
        ui.error(f"Subagent failed: {ui.escape(_exc_text(exc))}")
    finally:
        ui.set_status(None)


def cmd_todos(arg):
    if arg.strip():
        ui.warn(f"/todos does not know {ui.escape(arg.strip()[:60])}. Usage: /todos")
        return
    ui.show_todos(runner.ce.todos.to_dicts())


def cmd_verbose(arg):
    word = arg.strip().lower()
    if word not in ("", "on", "off"):
        ui.warn("Usage: /verbose [on | off]")
        return
    runner.verbose = word == "on" if word else not runner.verbose
    ui.info(f"Full tool output: [bold]{'on' if runner.verbose else 'off'}[/]")


def cmd_clear(arg):
    if arg.strip():
        ui.warn(f"/clear does not know {ui.escape(arg.strip()[:60])}. Usage: /clear")
        return
    was = runner.session_id if runner.harness.history else None
    runner.send("clear")
    scratch.change_plan(runner.session_id)         # the plan belonged to the conversation; saved outputs stay
    runner.session_id = None
    ui.clear_screen()
    show_banner()
    ui.ok("Conversation cleared (new session started)." + (f" The one before is saved: /resume {ui.escape(was)}" if was else ""))


def cmd_compact(arg):
    focus = arg.strip()
    if focus and (first := focus.split()[0]).startswith("-"):
        ui.warn(f"/compact does not know {ui.escape(first[:60])}. Usage: /compact [what to focus on]")
        return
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
            limit = size.understood(re.sub(r"(?i)^limit\s*", "", word) or word)
        except ValueError as exc:
            ui.warn(ui.escape(_exc_text(exc)))
            return
        if not h.model_name:
            ui.warn("No model is chosen yet, and the size belongs to a model. Choose one first: /model")
            return
        try:
            size.choose(h.model_name, limit)
        except OSError as exc:
            ui.warn(f"Nothing was changed. The settings could not be saved: {ui.escape(exc.strerror or str(exc))}")
            return
        _say_kept_config()
    h._refit()
    window, limit, rates = catalog.window(h.model_name), size.chosen(h.model_name), costs.pricing_for(h.model_name)
    ce, history = runner.ce, h.so_far()
    mname = ui.escape(h.model_name)
    if word:
        ui.ok(f"{mname} now remembers up to {ce.budget:,} tokens" + (", all that it can take." if not limit else "."))
        fixed = ce.tokens([])
        if fixed > ce.trim_at * ce.budget:
            ui.warn(f"The rules and tools alone take about {fixed:,} of that, so older messages would be shortened at every step. "
                    f"From about {-(-2 * fixed // 1000)}k on there is room for a conversation.")
        return
    tokens = ce.tokens(history)
    summary = ["No model is chosen yet: /model" if not h.model_name else
               (f"{h.model_name} takes {window:,} tokens at once. " if window else f"Nobody says how much {h.model_name} takes. ")
               + f"The chat may use {ce.budget:,}" + (", the rest is room for the answer." if window and not limit and ce.budget < window else ".")]
    if rates and rates[0] and ce.budget > 64_000:
        summary.append(f"A full chat costs about ${ce.budget * rates[0] / 1e6:.2f} at every step, less with the prompt cache. /context 200k keeps it smaller.")
    ui.show_context(ce.breakdown(history), ce.budget, ce.trim_at, ce.summarize_at,
                    ce.meter.last_input_tokens, len(history), ce.live_block(ce.usage_line(tokens)),
                    summary_lines=summary)


def cmd_scratch(arg):
    if arg.strip().lower() == "clear-plan":
        try:
            ui.ok("plan.md removed") if scratch.clear_plan() else ui.info("There is no plan.md")
        except OSError as exc:
            ui.warn(f"plan.md could not be removed: {ui.escape(exc.strerror or str(exc))}")
        return
    if arg.strip():
        ui.warn("Usage: /scratch [clear-plan]")
        return
    ui.show_scratch(scratch.rel(scratch.session_dir()), scratch.files(), scratch.plan_top())


def cmd_bench(arg):
    from swarm import bench as _bench

    if arg.strip():
        ui.warn(f"/bench does not know {ui.escape(arg.strip()[:60])}. Usage: /bench")
        return
    report = _bench.run_benchmark(runner.harness.workspace.root if runner else None)
    _bench.print_benchmark(report, console=ui.console)


def cmd_update(arg):
    from swarm import updater as _updater

    usage = "Usage: /update [--check] [--method git|uv|pipx|npm|pip]"
    words = [part for w in arg.split() for part in (w.split("=", 1) if w.startswith("--method=") else [w])]
    named = [w for w in words if w.lower() in ("git", "uv", "pipx", "npm", "pip", "auto")]
    if len(named) > 1:
        ui.warn(f"/update takes one method, not {ui.escape(' and '.join(named))}. {usage}")
        return
    check_only = False
    method = "auto"
    i = 0
    while i < len(words):
        w = words[i].lower()
        if w in ("--check", "check", "-c"):
            check_only = True
        elif w == "--method":
            if i + 1 >= len(words) or not words[i + 1] or words[i + 1].startswith("-"):
                ui.warn(f"/update --method needs a value. {usage}")
                return
            method = words[i + 1].lower()
            i += 1
        elif w in ("git", "uv", "pipx", "npm", "pip"):
            method = w
        else:
            near = difflib.get_close_matches(w, ("--check", "--method", "git", "uv", "pipx", "npm"), n=1)
            ui.warn(f"Unknown /update option {ui.escape(repr(words[i]))}. " + (f"Did you mean {near[0]}? " if near else "") + usage)
            return
        i += 1
    if method not in _updater.VALID_METHODS:
        ui.warn(f"Unknown update method {ui.escape(repr(method))}. Use one of: {', '.join(_updater.VALID_METHODS)}")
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
    root, pm = runner.harness.workspace.root, runner.permissions
    denied = (lambda name: pm.evaluate("read_file", {"file_path": name}, root)[0] == "deny") if pm.deny_rules or pm.session_deny else None
    res = _pc.review_of(root, [w for w in words[:end] if not w.startswith("-")] + words[end:],
                        staged=staged, redact=runner.guardrails.config.dlp_redact_outputs, denied=denied)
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
    usage = "Usage: /plan [on | off | <goal>]"
    if goal.lower() in ("help", "?"):
        ui.info(ui.escape(usage))
        return
    goal = {"start": "on", "enable": "on", "stop": "off", "exit": "off", "quit": "off", "end": "off", "disable": "off"}.get(goal.lower(), goal)
    if _delegating() and goal.lower() in ("", "on", "off"):         # the mode is the one of the teammates now
        ui.info(DELEGATING)
        return
    if goal.lower() in ("on", "off"):                     # the word is not a goal
        if (goal.lower() == "on") == (pm.mode == "plan"):
            ui.ok("Plan Mode is on already." if pm.mode == "plan" else f"Plan Mode is off already (permissions: `{pm.mode}`).")
            return
        goal = ""
    if goal:
        first = goal.split(None, 1)[0]
        if re.match(r"--?[A-Za-z]", first):             # "- add a login" is the first line of a list
            ui.warn(f"/plan does not know {ui.escape(first[:60])}. {ui.escape(usage)}")
            return
        if pm.mode != "plan" and not _delegating():
            pm.set_mode("plan")
        ui.ok("Plan Mode ON (read-only) — designing plan without modifying files.")
        start_task(
            "Enter Plan Mode (read-only). Analyze the codebase and produce a crisp, step-by-step "
            f"implementation plan with exact file paths, risks, and test strategy for:\n\n{goal}"
        )
        return
    if pm.mode == "plan":
        ui.ok(f"Plan Mode OFF -> permissions restored to `{pm.leave_plan()}`.")
    else:
        pm.set_mode("plan")
        ui.ok(f"Plan Mode ON (read-only). Run `/plan` again to restore `{pm.before_plan}`.")


def cmd_cost(arg):
    from rich.markup import escape
    from rich.panel import Panel
    from rich.table import Table
    from swarm.budget import usd
    from swarm.cli import power_cmds as _pc
    from swarm.costs import money

    if arg.strip():
        ui.warn(f"/cost does not know {ui.escape(arg.strip()[:60])}. Usage: /cost")
        return
    c = _pc.cost_summary(runner)
    tbl = Table(show_header=False, box=None, pad_edge=False)
    tbl.add_column("Metric", style="bold cyan")
    tbl.add_column("Value", overflow="fold")
    rates = "price unknown" if c["input_rate_per_m"] is None else f"{usd(c['input_rate_per_m'])} in / {usd(c['output_rate_per_m'])} out per 1M"
    tbl.add_row("Model", f"{escape(c['model'])}  ({rates})")
    tbl.add_row("Model calls / history", f"{c['calls']} call{'s' if c['calls'] != 1 else ''} since this chat was opened · {len(runner.harness.so_far())} messages in history")
    tbl.add_row("Tokens", f"in={c['prompt_tokens']:,} · out={c['completion_tokens']:,} · cached={c['cached_tokens']:,} · reasoning={c['reasoning_tokens']:,}")
    tbl.add_row("Estimated spend", f"[bold green]{escape(c['spend'])}[/]")
    tbl.add_row("Prompt-cache savings", f"[green]{money(c['cache_saved_usd'])}[/]")
    if getattr(runner.harness, "budget", None) is not None:
        binfo = runner.harness.budget.describe(primary_model=runner.harness.model_spec or runner.harness.model_name)
        daily = binfo["daily"]
        pol = binfo["policy"]
        caps = ", ".join(filter(None, [
            f"turn={usd(pol['turn_usd'])}" if pol.get("turn_usd") is not None else "",
            f"session={usd(pol['session_usd'])}" if pol.get("session_usd") is not None else "",
            f"daily={usd(pol['daily_usd'])}" if pol.get("daily_usd") is not None else "",
            f"turn={pol['turn_tokens']:,}tok" if pol.get("turn_tokens") is not None else "",
            f"session={pol['session_tokens']:,}tok" if pol.get("session_tokens") is not None else "",
        ])) or "unlimited (/budget to set)"
        tbl.add_row("Daily spend / caps", "[yellow]not known: a file cannot be read, and nothing is spent until it is repaired (see /budget)[/]" if binfo["problem"]
                    else f"{money(float(daily.get('usd') or 0))} today · caps: {escape(caps)}")
        if binfo["route"]["mode"] != "off" or binfo["session"]["router_saved_usd"] > 0:
            tbl.add_row("Smart Router", f"mode={escape(binfo['route']['mode'])} · saved={money(binfo['session']['router_saved_usd'])} (today {money(float(daily.get('router_saved_usd') or 0))})")
    pct = (100.0 * c["context_tokens"] / max(1, c["context_budget"]))
    tbl.add_row("Context window", f"{c['context_tokens']:,} / {c['context_budget']:,} ({pct:.1f}%)")
    ui.console.print(Panel(tbl, title="💰 Session Cost & Token Economics", border_style="green"))


def _pick_change(files, ref, root, listed=None):
    """The changed files that are meant: by the number in the list that was shown last (`listed`), or by name (also the end of it)."""
    ref = ref.strip().replace("\\", "/")
    if exact := [f for f in files if f["name"] == ref]:
        return exact
    if ref.isdecimal():
        names = [f["name"] for f in files] if listed is None else listed
        name = names[int(ref) - 1] if 1 <= int(ref) <= len(names) else None
        return [f for f in files if f["name"] == name]
    same = os.path.normcase(os.path.normpath(os.path.join(root, ref)))
    return [f for f in files if os.path.normcase(os.path.join(root, f["name"])) == same] or [f for f in files if f["name"].endswith("/" + ref)]


def cmd_changes(arg):
    """/changes [list | show <file|#> | revert <file|#> [hunk#] [--force] | keep <file|#|all>] [--git]"""
    from swarm import changes as _changes
    from swarm.cli import power_cmds as _pc

    usage = "Usage: /changes [list | show <file|#> | revert <file|#> [hunk#] [--force] | keep <file|#|all>] [--git]"
    words = _split(arg)
    git, force = "--git" in words, "--force" in words
    words = [w for w in words if w not in ("--git", "--force")]
    verb = words[0].lower() if words else "list"
    if verb not in ("list", "show", "revert", "undo", "keep", "accept") or (verb == "list" and len(words) > 1):
        ui.warn(usage)
        return
    tracker, root = runner.harness.ce.changes, runner.harness.workspace.root
    if force and verb not in ("revert", "undo"):
        ui.warn(usage)
        return
    files = tracker.describe(root, include_git_fallback=git, looking=verb == "show")
    if git and not files and (why := _pc._no_work_tree(root)):
        ui.warn(ui.escape(why))
        return
    if verb == "list":
        if not files and not git:
            ui.info("swax has changed no file in this chat yet. /changes --git looks at everything git sees as changed.")
            return
        ui.show_changes(files)
        tracker.listed = (git, [f["name"] for f in files])
        return
    if verb in ("keep", "accept") and len(words) == 2 and words[1].lower() == "all":
        ui.ok(f"Accepted {tracker.keep_all()} file(s): they are no longer listed.")
        return
    if len(words) < 2 or (verb == "show" and len(words) != 2) or (verb in ("keep", "accept") and len(words) != 2) or len(words) > 3:
        ui.warn(usage)
        return
    shown = tracker.listed[1] if tracker.listed and tracker.listed[0] == git else None
    found = _pick_change(files, words[1], root, shown)
    if len(found) > 1:
        ui.warn(f"`{ui.escape(words[1][:80])}` fits more than one: {ui.escape(', '.join(f['name'] for f in found[:8]))}. Write more of the name.")
        return
    entry = found[0] if found else None
    if entry is None and shown and words[1].isdecimal() and 1 <= int(words[1]) <= len(shown):
        ui.warn(f"Number {words[1]} was {ui.escape(shown[int(words[1]) - 1])}, and that file is not changed any more. /changes shows the list as it is now.")
        return
    if entry is None:
        ui.warn(f"No changed file `{ui.escape(words[1][:80])}`. Use a number or the name from /changes{' --git' if git else ''}.")
        return
    if verb == "show":
        ui.show_changed_file(entry)
        return
    if runner.busy:
        ui.warn("The model is working. Take a change back when it is done, or /stop first.")
        return
    try:
        if verb in ("keep", "accept"):
            tracker.keep_file(root, entry["name"])
            ui.ok(f"Accepted {ui.escape(entry['name'])}: it is no longer listed.")
        elif len(words) == 3:
            if not words[2].isdigit():
                ui.warn(usage)
                return
            res = tracker.revert_hunk(root, entry["name"], int(words[2]))
            ui.ok(f"{ui.escape(res['name'])}: {res['action']}; {res['remaining_hunks']} hunk(s) left.")
        else:
            res = tracker.revert_file(root, entry["name"], force=force)
            ui.ok(f"{ui.escape(res['name'])}: {res['action']}.")
    except OSError as exc:
        ui.warn(f"{ui.escape(entry['name'])} can't be written: {ui.escape(exc.strerror or str(exc))}.")
    except _changes.ChangeError as exc:
        ui.warn(ui.escape(_exc_text(exc)))


def cmd_gates(arg):
    """/gates [list | init [--force] | run | add <name> <command> | remove <name|#> | on | off]"""
    from swarm import gates as _gates

    usage = "Usage: /gates [list | init [--force] | run | add <name> <command> [--glob PAT] [--timeout N] [--optional] [--global] | remove <name|#> [--global] | on | off [--global]]"
    words = _split(arg)
    verb = words[0].lower() if words else "list"
    root = runner.harness.workspace.root
    rest = words[1:]
    flag_global = "--global" in rest
    rest = [w for w in rest if w != "--global"]
    try:
        if verb in ("list", "status", "show"):
            if rest:
                ui.warn(usage)
                return
            ui.show_gates(_gates.describe(root))
        elif verb == "run":
            if rest:
                ui.warn(usage)
                return
            before = _gates.describe(root)
            if before.get("gates") and not before.get("enabled", True):
                ui.info("The gates are off, so none was run. /gates on turns them on.")
                return
            if before["active"]:
                ui.info("Running the gates …")
            data, results = _gates.run_now(root, sandbox=runner.harness.workspace.sandbox)
            if not results:
                ui.info("No gate to run." + (f" {ui.escape(data['note'])}" if data.get("note") else ""))
                return
            ui.show_gates(data, [r.to_dict() for r in results])
        elif verb == "init":
            if set(rest) - {"--force"}:
                ui.warn(usage)
                return
            ui.ok(ui.escape(_gates.apply(root, "init", force="--force" in rest)))
            ui.show_gates(_gates.describe(root))
        elif verb == "add":
            typed = [w for w in _as_typed(arg)[1:] if w != "--global"]          # the shell needs the quotes of the command
            if len(typed) != len(rest):
                typed = rest
            opts = {"glob": [], "timeout": _gates.DEFAULT_GATE_TIMEOUT, "optional": False}
            plain, i = [], 0
            while i < len(rest):
                w = rest[i]
                if w == "--optional":
                    opts["optional"] = True
                elif w in ("--glob", "--timeout"):
                    if i + 1 >= len(rest):
                        ui.warn(usage)
                        return
                    i += 1
                    if w == "--glob":
                        opts["glob"].append(rest[i])
                    else:
                        if not rest[i].isdecimal():
                            ui.warn(f"--timeout is a number of seconds (5 to 600), not {ui.escape(rest[i][:40])}.")
                            return
                        opts["timeout"] = int(rest[i])
                else:
                    plain.append(w if not plain else typed[i])
                i += 1
            if len(plain) == 2:
                plain[1] = (_split(plain[1]) or [""])[0] if plain[1][:1] in "\"'" else plain[1]          # "npm run lint"
            if len(plain) < 2:
                ui.warn(usage)
                return
            ui.ok(ui.escape(_gates.apply(root, "add", name=plain[0], command=" ".join(plain[1:]), globs=opts["glob"],
                                         timeout=opts["timeout"], required=not opts["optional"], global_scope=flag_global)))
        elif verb in ("remove", "rm", "delete"):
            if len(rest) != 1:
                ui.warn(usage)
                return
            ui.ok(ui.escape(_gates.apply(root, "remove", name=rest[0], global_scope=flag_global)))
        elif verb in ("on", "off"):
            if rest:
                ui.warn(usage)
                return
            ui.ok(ui.escape(_gates.apply(root, verb, global_scope=flag_global)))
        else:
            ui.warn(usage)
    except (ValueError, OSError) as exc:
        ui.warn(ui.escape(_exc_text(exc)))


def _says_what_was_lost(command):
    """A change writes budget.json anew: what was written wrong in the old one is named once, whatever was changed."""
    @functools.wraps(command)
    def run(arg):
        command(arg)
        bc = getattr(runner.harness, "budget", None)
        if bc is not None and bc.lost:
            ui.warn(ui.escape(bc.lost))
            bc.lost = ""
    return run


@_says_what_was_lost
def cmd_budget(arg):
    """Hard spending guardrails: /budget [status | turn|session|daily <$amt|off> | tokens <turn|session> <N|off> | warn <pct> | allow-once | reset-daily | off]"""
    from swarm import budget as _budget

    usage = "Usage: /budget [status | turn|session|daily <$amt|off> | tokens <turn|session> <N|off> | warn <pct> | allow-once | reset-daily | off]"
    bc = getattr(runner.harness, "budget", None)
    if bc is None:
        ui.info("Budget guardrails are not active in sandboxed mode.")
        return
    primary = runner.harness.model_spec or runner.harness.model_name
    words = _split(arg)
    if not words or words[0].lower() in ("status", "show", "list"):
        if len(words) > 1:
            ui.warn(usage)
            return
        ui.show_budget(bc.describe(primary_model=primary))
        return
    sub = words[0].lower()
    try:
        if sub in ("turn", "session", "daily"):
            if len(words) == 3 and "$" in words[1:]:            # "5 $", "$ 5"
                words = [sub, "".join(words[1:])]
            if len(words) != 2:
                ui.warn(f"Usage: /budget {sub} <$amount | off>")
                return
            amt = _budget.parse_usd_arg(words[1])
            bc.update(**{f"{sub}_usd": amt})
            ui.ok(f"Updated {sub} USD cap -> {'unlimited' if amt is None else _budget.usd(amt)}.")
            return
        if sub == "tokens":
            if len(words) != 3 or words[1].lower() not in ("turn", "session"):
                ui.warn("Usage: /budget tokens <turn | session> <count | off>  (e.g. 150k, 1m, off)")
                return
            scope = words[1].lower()
            lim = _budget.parse_tokens_arg(words[2])
            bc.update(**{f"{scope}_tokens": lim})
            ui.ok(f"Updated {scope} token cap -> {'unlimited' if lim is None else f'{lim:,} tokens'}.")
            return
        if sub == "warn":
            if len(words) != 2:
                ui.warn("Usage: /budget warn <percent>  (10 to 100)")
                return
            try:
                num = float(words[1].rstrip("%"))
            except ValueError:
                raise ValueError(f"{words[1][:40]!r} is not a percentage. Usage: /budget warn <percent>  (10 to 100)") from None
            pct = num / 100.0 if num >= 1.0 or "%" in words[1] else num          # 0.8 is 80 %, and 1 is 1 %
            if not (0.10 <= pct <= 1.0):
                raise ValueError("Warning threshold must be between 10% and 100%.")
            bc.update(warn_pct=round(pct, 3))
            ui.ok(f"Soft warning threshold set to {pct * 100:g}%.")
            return
        if sub in ("off", "clear", "unlimited"):
            if len(words) > 1:
                ui.warn(usage)
                return
            bc.update(turn_usd=None, session_usd=None, daily_usd=None, turn_tokens=None, session_tokens=None)
            ui.ok("All spending caps cleared (unlimited).")
            return
        if sub in ("allow-once", "once", "bypass", "reset-daily") and len(words) > 1:
            ui.warn(usage)
            return
        if sub in ("allow-once", "once", "bypass"):
            bc.allow_next_turn_overrun()
            ui.ok("Next turn is allowed to exceed active spending caps once.")
            return
        if sub == "reset-daily":
            _budget.reset_today_spend()
            ui.ok("Reset today's UTC daily spend ledger to $0.00.")
            return
    except ValueError as exc:
        ui.warn(ui.escape(str(exc)))
        return
    except OSError as exc:
        ui.warn(f"Could not save budget settings: {ui.escape(_exc_text(exc))}")
        return
    ui.warn(usage)


@_says_what_was_lost
def cmd_route(arg):
    """Strategy & User-Registered Model Pool: /route [status | single|smart|eco | pin [on|off] | pool ... | subagents on|off | cache-sticky <N|off> | fast <model|auto> | escalate <failures> [steps] | test <prompt>]"""
    from swarm import budget as _budget

    usage = (
        "Usage: /route [status | single|smart|eco | pin [on|off] | "
        "pool [list|detect|add <model> [--cost local|subscribed|free|paid] [--tier fast|balanced|strong] [--vision|--no-vision] [--ctx N]|remove <model|#>|enable <model|#>|disable <model|#>|clear] | "
        "subagents on|off | cache-sticky <25k|off> | fast <model|auto> | escalate <failures> [steps] | test <prompt>]"
    )
    bc = getattr(runner.harness, "budget", None)
    if bc is None:
        ui.info("Smart Cost Router is not active in sandboxed mode.")
        return
    primary = runner.harness.model_spec or runner.harness.model_name
    def _sync_sum() -> None:
        if hasattr(runner.harness, "_sync_summary_model"):
            try:
                runner.harness._sync_summary_model()
            except Exception:
                pass
    words = _split(arg)
    if not words or words[0].lower() in ("status", "show"):
        if len(words) > 1:
            ui.warn(usage)
            return
        ui.show_budget(bc.describe(primary_model=primary))
        return
    sub = words[0].lower()
    try:
        if sub in _budget.ROUTE_MODE_ALIASES:
            if len(words) > 1:
                ui.warn(usage)
                return
            norm_mode = _budget.normalize_route_mode(sub)
            bc.update(route_mode=norm_mode)
            _sync_sum()
            if norm_mode == "off":
                ui.ok("Strategy set to `single` (OFF — always uses your chosen primary model).")
            elif bc.policy.pool:
                active_n = sum(1 for e in bc.policy.pool if e.enabled)
                lbl = "smart" if norm_mode == "auto" else "eco"
                ui.ok(f"Strategy set to `{lbl}` (`{norm_mode}`) across your {active_n} active pool model(s) (primary: `{ui.escape(primary)}`).")
            else:
                fast = _budget.resolve_fast_target(primary, bc.policy.fast_model)
                if fast:
                    ui.ok(f"Smart Cost Router set to `{norm_mode}` (fast tier -> `{ui.escape(fast)}`, escalates to `{ui.escape(primary)}`). Tip: register your own models with `/route pool detect`.")
                else:
                    ui.ok(f"Smart Cost Router set to `{norm_mode}` (register your local/subscribed models with `/route pool detect` or `/route pool add <model>`).")
            return
        if sub == "pin":
            if len(words) > 2:
                ui.warn("Usage: /route pin [on | off]")
                return
            if len(words) == 1:
                pinned = bc.set_pin_single(not bc.pin_single)
            else:
                val = words[1].lower()
                if val not in ("on", "off", "true", "false"):
                    ui.warn("Usage: /route pin [on | off]")
                    return
                pinned = bc.set_pin_single(val in ("on", "true"))
            _sync_sum()
            ui.ok("Pinned this chat to single-model mode (global strategy unchanged)." if pinned else "Unpinned this chat — global routing strategy applies again.")
            return
        if sub == "subagents":
            if len(words) != 2 or words[1].lower() not in ("on", "off"):
                ui.warn("Usage: /route subagents <on | off>")
                return
            on = words[1].lower() == "on"
            bc.update(route_subagents=on)
            ui.ok(f"Read-only subagent pool routing is {'ON' if on else 'OFF'}.")
            return
        if sub in ("cache-sticky", "cache"):
            if len(words) != 2:
                ui.warn("Usage: /route cache-sticky <tokens | off>  (e.g. 25k, 50k, off)")
                return
            raw = words[1].lower()
            val = 0 if raw in ("off", "none", "0") else (_budget.parse_tokens_arg(raw) or 0)
            if val > 5_000_000:
                raise ValueError("The cache-sticky threshold must be between 0 and 5,000,000 tokens.")
            bc.update(cache_sticky_tokens=val)
            ui.ok("Cache-sticky protection disabled." if val == 0 else f"Cache-sticky threshold set to {val:,} tokens.")
            return
        if sub == "pool":
            pwords = words[1:]
            pverb = pwords[0].lower() if pwords else "list"
            if len(pwords) > 1 and pverb in ("list", "show", "status", "detect", "scan", "discover"):
                ui.warn(f"Usage: /route pool {pverb}")
                return
            if pverb in ("list", "show", "status"):
                ui.show_budget(bc.describe(primary_model=primary))
                return
            if pverb in ("detect", "scan", "discover"):
                cands = _budget.detect_pool_candidates(bc.policy.pool)
                ui.show_pool_candidates(cands)
                return
            if pverb == "add":
                pos: list[str] = []
                cost_v: str | None = None
                tier_v: str | None = None
                label_v = ""
                vision_v: bool | None = None
                ctx_v: int | None = None
                i = 1
                while i < len(pwords):
                    tok = pwords[i]
                    if tok in ("--cost", "--tier", "--label", "--ctx", "--context"):
                        if i + 1 >= len(pwords):
                            ui.warn(f"Missing value after {ui.escape(tok)}.")
                            return
                        val = pwords[i + 1]
                        if tok == "--cost":
                            cost_v = val
                        elif tok == "--tier":
                            tier_v = val
                        elif tok == "--label":
                            label_v = val
                        else:
                            ctx_v = _budget.parse_tokens_arg(val)
                        i += 2
                    elif tok in ("--local", "--subscribed", "--free", "--paid"):
                        cost_v = tok.lstrip("-")
                        i += 1
                    elif tok == "--vision":
                        vision_v = True
                        i += 1
                    elif tok == "--no-vision":
                        vision_v = False
                        i += 1
                    elif tok.startswith("-"):
                        ui.warn(f"/route pool add does not know {ui.escape(tok)}.")
                        return
                    else:
                        pos.append(tok)
                        i += 1
                if len(pos) != 1:
                    ui.warn("Usage: /route pool add <model> [--cost local|subscribed|free|paid] [--tier fast|balanced|strong] [--vision|--no-vision] [--ctx 32k]")
                    return
                try:
                    spec = _parse_choice(pos[0])
                except Exception:
                    spec = _budget.validate_pool_spec(pos[0])
                entry = bc.pool_add(spec, cost=cost_v, tier=tier_v, label=label_v, vision=vision_v, max_context=ctx_v)
                _sync_sum()
                ui.ok(f"Added `{ui.escape(entry.spec)}` to your Model Pool (cost={entry.cost}, tier={entry.tier}, vision={'yes' if entry.effective_vision() else 'no'}).")
                if note := _budget.pool_warning(entry):
                    ui.warn(ui.escape(note))
                if not _budget.is_model_available(entry.spec):
                    ui.warn("This model is not connected right now, so swax passes over it until it is: check the name, connect its provider with /provider connect, or start its local server.")
                return
            if pverb in ("remove", "rm", "delete"):
                if len(pwords) != 2:
                    ui.warn("Usage: /route pool remove <model | #>")
                    return
                rem = bc.pool_remove(pwords[1])
                _sync_sum()
                ui.ok(f"Removed `{ui.escape(rem.spec)}` from your Model Pool.")
                return
            if pverb in ("enable", "disable", "pause", "resume"):
                if len(pwords) != 2:
                    ui.warn(f"Usage: /route pool {pverb} <model | #>")
                    return
                en = pverb in ("enable", "resume")
                upd = bc.pool_update(pwords[1], enabled=en)
                _sync_sum()
                ui.ok(f"{'Enabled' if en else 'Paused'} `{ui.escape(upd.spec)}` in your Model Pool.")
                return
            if pverb == "clear":
                if len(pwords) > 1:
                    ui.warn("Usage: /route pool clear")
                    return
                n = bc.pool_clear()
                _sync_sum()
                ui.ok(f"Cleared {n} model(s) from your Model Pool.")
                return
            ui.warn(usage)
            return
        if sub == "fast":
            if len(words) != 2:
                ui.warn("Usage: /route fast <model | auto>")
                return
            target = words[1].strip()
            if target.lower() in ("auto", "default", "clear", "off", "none"):
                bc.update(fast_model="")
                _sync_sum()
                ui.ok("Fast-tier model reset to automatic selection.")
                return
            spec = _parse_choice(target)
            if not _budget.is_model_available(spec):
                ui.warn(f"Model `{ui.escape(spec)}` is not connected or reachable. Connect its provider with `/provider connect` or start your local server.")
                return
            bc.update(fast_model=spec)
            _sync_sum()
            ui.ok(f"Fast-tier model set to `{ui.escape(spec)}`.")
            if bc.policy.pool:
                ui.info("It is used only while your model pool is empty: now the models of the pool are chosen from. /route pool add puts it there.")
            return
        if sub == "escalate":
            if len(words) not in (2, 3):
                ui.warn("Usage: /route escalate <failures> [max_fast_steps]")
                return
            if not all(w.isdecimal() for w in words[1:]):
                ui.warn("Both are whole numbers. Usage: /route escalate <failures 1-10> [max_fast_steps 2-30]")
                return
            fails = int(words[1])
            steps = int(words[2]) if len(words) == 3 else bc.policy.escalate_after_steps
            if not (1 <= fails <= 10) or not (2 <= steps <= 30):
                raise ValueError("Failures must be 1..10 and fast steps must be 2..30.")
            bc.update(escalate_after_failures=fails, escalate_after_steps=steps)
            ui.ok(f"Escalation thresholds updated: {fails} consecutive failure(s) or {steps} fast step(s).")
            return
        if sub == "test":
            sample = arg.strip()[len(words[0]):].strip()
            if not sample:
                ui.warn("Usage: /route test <sample prompt>")
                return
            mode_for_test = bc.policy.route_mode if bc.policy.route_mode != "off" else "auto"
            test_pol = _budget.BudgetPolicy.from_dict({**bc.policy.to_dict(), "route_mode": mode_for_test})
            dec = _budget.choose_turn_route(sample, primary, test_pol, allow_routing=True)
            note = " (preview using `smart` because `/route` is currently single-model)" if bc.policy.route_mode == "off" else ""
            ladder_txt = f" · ladder: {' → '.join(dec.ladder)}" if dec.ladder else ""
            ui.info(f"Route preview{note}: tier=[bold]{dec.tier}[/] · model=`{ui.escape(dec.spec)}` · {ui.escape(dec.reason)}{ui.escape(ladder_txt)}")
            return
    except ValueError as exc:
        ui.warn(ui.escape(str(exc)))
        return
    except OSError as exc:
        ui.warn(f"Could not save router settings: {ui.escape(_exc_text(exc))}")
        return
    ui.warn(usage)


def cmd_export(arg):
    from swarm.cli import power_cmds as _pc

    words = _split(arg)
    if _strange(words, "--json", "--force", usage="/export [--json] [--force] [filename]"):
        return
    as_json = "--json" in words
    paths = [w for w in words if not w.startswith("-")]
    if len(paths) > 1:
        ui.warn(f"/export takes at most one filename, not {ui.escape(' '.join(paths[1:])[:60])}. A name with spaces needs \"quotes\". Usage: /export [--json] [--force] [filename]")
        return
    msgs = runner.harness.so_far() if hasattr(runner.harness, "so_far") else runner.harness.history
    if not msgs:
        ui.warn("Nothing in conversation history to export yet.")
        return
    out_arg = paths[0] if paths else None
    found = []
    rails = getattr(runner, "guardrails", None)
    try:
        out_path = _pc.export_conversation(runner.harness, out_arg, as_json=as_json, force="--force" in words,
                                           redact=rails is None or rails.config.dlp_redact_outputs, found=found)
    except ValueError as exc:
        ui.warn(ui.escape(_exc_text(exc)))
        return
    except OSError as exc:
        ui.warn(f"Could not export conversation: {ui.escape(exc.strerror or str(exc))}")
        return
    ui.ok(f"Exported conversation ({len(msgs)} messages) -> {ui.escape(str(out_path))}")
    if found:
        ui.info(f"Keys and passwords in it are hidden ({', '.join(found)}).")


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
    for name, value in _pc.status_rows(runner, {k: len(_queued(k)) for k in ("steer", "btw", "followup")} | {"compact": int(runner.ce.compact_wanted is not None)}, delegating=_delegating()):
        tbl.add_row(name, escape(value))
    ui.console.print(Panel(tbl, title="🧭 swax Session Status", border_style="bright_magenta"))


def cmd_opik(arg):
    from swarm.evals.opik_bridge import OpikClient
    from swarm.evals.runner import EvalRunner

    usage = "Usage: /opik [status | on [url] [project] | off | sync-evals [suite] | pull-failures [out.json]]"
    words = _split(arg)
    sub = words[0].lower() if words else "status"
    rest = words[1:]

    if sub == "status":
        if rest:
            ui.warn(f"/opik status does not know {ui.escape(rest[0])}. {usage}")
            return
        url = runner.opik_tracer.client.base_url if runner.opik_tracer else None
        client, ping = OpikClient.auto_detect(url, runner.opik_tracer.client.project if runner.opik_tracer else None)
        tracing = bool(runner.opik_tracer and runner.opik_tracer.enabled)
        ui.show_opik_status(ping, tracing, client.base_url)
        return

    if sub == "on":
        if rest and rest[0].startswith("-"):
            ui.warn(f"/opik on does not know {ui.escape(rest[0])}. {usage}")
            return
        url = rest.pop(0) if rest and ("://" in rest[0] or re.fullmatch(r"[\w.-]+:\d{2,5}(?:/\S*)?", rest[0])) else None
        if url and "://" not in url:
            url = f"http://{url}"
        if url and not url.lower().startswith(("http://", "https://")):
            ui.warn(f"{ui.escape(url)} is not an address of Opik. Example: /opik on http://localhost:5173")
            return
        res = runner.opik_start(url, " ".join(rest) or None)
        if res.get("ok"):
            ui.ok(f"Live Opik tracing ON -> {ui.escape(str(res['url']))} (project={ui.escape(str(res['project']))}). View at {ui.escape(str(res['ui_url']))}")
        else:
            ui.warn(f"Could not connect to Opik at {ui.escape(str(res.get('url')))}: {ui.escape(str(res.get('error')))}")
            if runner.opik_tracer is not None:
                ui.info(f"Live tracing still goes to {ui.escape(runner.opik_tracer.client.base_url)}.")
        return

    if sub == "off":
        if rest:
            ui.warn(f"/opik off does not know {ui.escape(rest[0])}. {usage}")
            return
        ui.ok("Live Opik tracing stopped.") if runner.opik_stop() else ui.info("Opik tracing is already off.")
        return

    if sub in ("sync-evals", "sync", "eval"):
        names = [w for w in rest if w != "--trust"]
        if len(names) > 1 or any(w.startswith("-") for w in names):
            bad = next((w for w in names if w.startswith("-")), names[1])
            ui.warn(f"/opik {sub} does not know {ui.escape(bad)}. {usage}")
            return
        suite = names[0] if names else "evals"
        try:
            if not _may_run(suite, "--trust" in rest, f"/opik {arg.strip()}"):
                return
        except Exception as exc:
            ui.error(f"Eval error: {ui.escape(_exc_text(exc))}")
            return
        ui.set_status(f"Running offline evals ({suite}) and syncing to Opik…")
        try:
            ev = EvalRunner()
            url = runner.opik_tracer.client.base_url if runner.opik_tracer else None
            report = runner.call(ev.run_suite(suite, offline=True, push_opik=True, opik_url=url), timeout=180)
            ui.show_eval_report(report)
            op = report.get("opik") or {}
            if op.get("ok"):
                ui.ok(f"Synced to Opik -> dataset `{ui.escape(str(op['dataset']))}`, experiment `{ui.escape(str(op['experiment']))}` "
                      f"({op['traces_logged']}/{op['total_cases']} traces) · {ui.escape(str(op['url']))}")
            else:
                ui.warn(f"Eval finished locally, but Opik sync failed: {ui.escape(str(op.get('error')))}")
        except Exception as exc:
            ui.error(f"Opik eval sync failed: {ui.escape(_exc_text(exc))}")
        finally:
            ui.set_status(None)
        return

    if sub in ("pull-failures", "pull", "regressions"):
        if len(rest) > 1 or (rest and rest[0].startswith("-")):
            bad = rest[0] if rest and rest[0].startswith("-") else rest[1]
            ui.warn(f"/opik {sub} does not know {ui.escape(bad)}. {usage}")
            return
        out_file = rest[0] if rest else "evals/opik_regressions.json"
        url = runner.opik_tracer.client.base_url if runner.opik_tracer else None
        client, ping = OpikClient.auto_detect(url)
        if not ping.get("ok"):
            ui.warn(f"Opik not reachable: {ui.escape(str(ping.get('error')))}")
            return
        res = client.pull_failures_to_evals(out_file)
        if res.get("ok") and not res["count"]:
            ui.info("There are no failing traces in Opik that are not pulled yet. No file was written.")
        elif res.get("ok"):
            ui.ok(f"Pulled {res['count']} failing trace(s) from Opik -> {ui.escape(str(res['path']))}")
            if res["count"]:
                ui.info(f"  Run `/eval run {ui.escape(str(res['path']))}` or `swax --eval --suite {ui.escape(str(res['path']))} --opik` to reproduce & fix.")
        else:
            ui.error(f"Failed to pull Opik traces: {ui.escape(str(res.get('error')))}")
        return

    near = difflib.get_close_matches(sub, ("status", "on", "off", "sync-evals", "pull-failures"), n=1)
    ui.warn(f"/opik does not know {ui.escape(words[0])}. " + (f"Did you mean /opik {near[0]}? " if near else "") + usage)


def cmd_exit(arg):
    if (arg or "").strip():
        ui.warn(f"/exit does not know {ui.escape(arg.strip()[:60])}. Usage: /exit")
        return
    raise SystemExit


FIND_WORDS = {"status", "setup", "stop", "on", "off", "add", "forget"}


def cmd_find(arg):
    """Search by meaning: text, code, chats, pictures, sound and video in one space (swarm/meaning)."""
    from swarm.meaning import client, setup
    words, arg = _split(arg), arg.strip()
    if words and words[0].startswith("-"):
        ui.warn(f"/find does not know {ui.escape(words[0][:60])}. Usage: /find <words | @file> | setup [folder] | add <file> | on | off | forget")
        return
    sub, rest = (words[0].lower(), words[1:]) if words else ("status", [])
    download, root = setup.download, runner.harness.workspace.root
    if sub not in FIND_WORDS or (rest and sub not in ("setup", "add")):             # "/find off by one errors" is a question
        sub, rest = "", words
    try:
        if sub == "setup":
            if rest:
                folder = " ".join(rest).strip()
                if not Path(folder).expanduser().is_absolute():
                    ui.warn("Give a full folder path, e.g. /find setup D:\\swax-models (or /find setup for the default folder).")
                    return
            if setup.installed() and not rest:
                setup.remember(search_on=True)
                client.look_again()
                ui.ok(f"The search is ready, in {ui.escape(str(setup.home()))}.")
                return
            here = contextvars.copy_context()
            done = lambda: None if download.running else (client.look_again(), ui.warn(ui.escape(download.problem)) if download.problem else
                           ui.ok("Search by meaning is ready. Try /find <what you are looking for>."))
            download.start(" ".join(rest), lambda: here.copy().run(done))
            ui.info("Downloading Google's EmbeddingGemma 2 in the background, about 600 MB in all. You can go on working; /find shows how far it is.")
        elif sub == "status":
            if download.running:
                ui.show_find_status("Downloading", "yellow", [
                    ("Progress", f"{download.text} ({download.part:.0%})"),
                    ("Action", "/find stop pauses it"),
                ])
            elif not setup.installed():
                ui.show_find_status("Not installed", "dim", [
                    ("About", "Finds code, texts, earlier chats, pictures, sound and video by meaning on this computer."),
                    ("Install", "Optional: /find setup downloads EmbeddingGemma 2 (~600 MB), or /find setup <folder> for another drive."),
                ])
            elif not setup.on():
                ui.show_find_status("Off", "yellow", [
                    ("Model folder", str(setup.home())),
                    ("Action", "/find on turns it on"),
                ])
            else:
                now = client.state(root)
                have = ", ".join(f"{n} {client.NAMES[k].lower()}" for k, n in now["files"].items()) or "nothing read yet: the first search does that"
                details = [("Model folder", str(setup.home())), ("This project", have)]
                if wait_s := client.waiting(now):
                    details.append(("Queue", wait_s))
                ui.show_find_status("On", "bold green", details, problems=now["problems"])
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
            raw_path = " ".join(rest).strip()
            if not raw_path:
                ui.warn("Which file? Usage: /find add <file>")
                return
            path = Path(raw_path.removeprefix("@")).expanduser()
            full = path if path.is_absolute() else root / path
            try:
                got = client.add(root, full)
            except FileNotFoundError:
                ui.warn(f"There is no file {ui.escape(raw_path)}.")
                return
            ui.ok(f"Added {ui.escape(str(got['name']))}. Find things like it with /find @{ui.escape(str(got['path']))}")
        else:
            ui.set_status("Searching…")
            as_file = arg.removeprefix("@").strip('"') if arg.startswith("@") else ""
            res_text = client.as_text(client.search(root, "" if as_file else arg, as_file, limit=5), lines=6)
            ui.show_find_results(arg, res_text)
    except (client.SearchError, setup.SetupError, OSError) as exc:
        ui.warn(ui.escape(_exc_text(exc)))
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
    "/changes":  (cmd_changes,  "Review what swax changed, file by file and hunk by hunk: /changes [list | show | revert | keep] [--git]", ANY),
    "/gates":    (cmd_gates,    "Checks that must pass before the work is done: /gates [list | init | run | add | remove | on | off]", ANY),
    "/budget":   (cmd_budget,   "Hard USD/token spending caps & daily spend ledger: /budget [turn|session|daily <$amt|off>]", ANY),
    "/route":    (cmd_route,    "Smart Cost Router (fast/strong auto-escalation): /route [auto | eco | off | fast <model> | test <prompt>]", ANY),
    "/export":   (cmd_export,   "Export chat transcript: /export [--json] [--force] [filename]", ANY),
    "/steer":    (cmd_steer,    "Change course now; skips tools not yet run: /steer <msg>", BUSY),
    "/btw":      (cmd_btw,      "Add info without interrupting: /btw <msg>",               BUSY),
    "/followup": (cmd_followup, "Run after the final answer: /followup <msg>",             ANY),
    "/pending":  (cmd_pending,  "Show queued steer, btw and follow-up messages",           ANY),
    "/stop":     (cmd_stop,     "Stop the running task (or Ctrl+C)",                       BUSY),
    "/model":    (cmd_model,    "The model in use, or switch: /model [<provider>/<id> | default]", ANY),
    "/effort":   (cmd_effort,   "How hard the model thinks: /effort [off | low | medium | high | ... | default]", ANY),
    "/list":     (cmd_list,     "Choose a model: /list [free | paid | plan | local | connected] [<provider>] [<part of a name>]", ANY),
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
    "/rewind":       (cmd_rewind,      "Time-travel checkpoints: /rewind [id [--all] | list | diff <id> | save [label]]", IDLE),
    "/memory":       (cmd_memory,      "Saved rules & learned error fixes: /memory [list | add | accept | episodes | forget | path]", ANY),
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
    "/sandbox":      (cmd_sandbox,     "Sandbox: /sandbox [auto|mxc|gvisor|microvm|docker|bubblewrap|seatbelt|os|workspace|off|net|folder|image]", ANY),
    "/docker":       (cmd_docker,      "Docker: is it running? /docker start starts it and waits", ANY),
    "/permissions":  (cmd_permissions, "Tool permissions: /permissions default|auto-edit|plan|yolo | allow|deny", ANY),
    "/apps":         (cmd_apps,        "Authorized apps by role: /apps [list | suggest | wizard | scan | add | policy | mode | check | remove]", ANY),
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
           "/usage": "/cost", "/perm": "/permissions", "/app": "/apps", "/guard": "/guardrails", "/sb": "/sandbox",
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
    runner.harness.tell_hook_problems()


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
    line = line.lstrip("\ufeff")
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
            line = input().lstrip("\ufeff").strip()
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
    parser.add_argument("--web-port", type=int, default=None,
                        help="port for --web Mission Control Cockpit (default: 8787, or the next free one)")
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
                                 "seatbelt", "sandbox-exec", "mxc", "os", "workspace", "off"),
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
                        help="eval suite JSON file or folder (default: evals), `reviewer` (how well a model finds faults in a change), or Harbor tasks, run in Docker: "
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
        print(f"swax: this folder brings settings of its own ({trust.brief(root)}). They are not used. "
              "Start `swax` here once to allow them, or add --trust.", file=sys.stderr)
        return
    else:
        ui.console.print("\n[bold yellow]Do you trust this folder?[/bold yellow]  It wants to:")
        for line in (lines := trust.wants(root)):
            ui.console.print("  • " + line, markup=False, highlight=False)
        if len(lines) > 12:
            ui.console.print(f"  These are {len(lines)} things. The first ones matter most: scroll up to see them.", markup=False)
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
    wt_cleanup_info, ask_again = None, True
    if args.session_worktree is not None and not args.relay and not args.agents_view and not args.bg_prompt:
        import uuid as _uuid
        from pathlib import Path
        from swarm.hub import make_worktree_info
        from swarm.tools.subagent import _git_head
        from swarm.security import trust as _trust
        if not args.acp:                            # git does not run in an unknown folder whose settings start programs
            _ask_trust(args)
        orig_root = Path(args.root).resolve() if getattr(args, "root", None) else Path.cwd().resolve()
        ask_again = _trust.trusted(orig_root)       # a no is for the work tree too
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

    if not args.acp and ask_again:                  # an editor says by itself what it trusts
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
                web_url = _start_web(args.web_port)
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
                try:
                    if port_s and not (re.fullmatch(r"[0-9]{1,9}", port_s) and int(port_s) <= 65535):
                        raise ValueError(f"the port must be a number from 0 to 65535, not {port_s!r}")
                    port_v = int(port_s) if port_s else None
                    ch = runner.call(
                        runner.hub.channels.start_channel(
                            kind_s.strip(),
                            port=port_v,
                            permission_relay=bool(args.channel_relay or kind_s.strip().lower() in ("fakechat", "telegram")),
                            main=runner.name,
                            cwd=runner.harness.workspace.root,
                        ),
                        timeout=15,
                    )
                    channel_notes.append(f"Channel `{ch.name}` ({ch.kind}) live at {getattr(ch, 'link', ch.endpoint)}"
                                         + (f" · secret=`{ch.secret}`" if ch.kind == "webhook" else ""))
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
            late_model.get_ready(runner.harness.workspace.root, runner.sandbox)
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
