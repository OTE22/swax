"""One-shot print mode (`swax -p "<question>"`), just like `claude -p`.

Runs one prompt cleanly in the current directory (or `--root DIR`), prints ONLY the final answer
to stdout (no banner, no Rich chrome — safe for shell pipes and scripts), and exits 0.

Supports:
  swax -p "explain this repo"
  git diff | swax -p "review this diff for bugs"
  swax -p "fix auth.py" --permissions auto-edit
  swax -p "list API routes" --json
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from swarm import paths as _paths
from swarm.harness import Harness
from swarm.security.guardrails import GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.security.sandbox import Sandbox
from swarm.workspace import Workspace


# `code`, which stays, or **bold words**. In code ** is a power, or it unpacks: 2**8, f(**a, **b), {**x}.
_BOLD = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)|(?<![\w*\\])\*\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*\*(?![\w*])")
_FENCE = re.compile(r"[ \t>]*(```|~~~)")


def _is_json(text: str) -> bool:
    try:
        return isinstance(json.loads(text), (dict, list))
    except ValueError:
        return False


def strip_markdown_bold(text: str) -> str:
    """Bold words without their `**`. Code, and an answer that is JSON, stay as they are."""
    if not text or "**" not in text or text.lstrip()[:1] in "{[" and _is_json(text):
        return text or ""
    plain = _PlainStreamFilter()
    return plain.feed(text) + plain.flush()


class _PlainStreamFilter:
    """The same for an answer that comes in pieces. What stands before the first star of a line is passed on at once, the rest with
    the end of the line: only then is it clear what the stars mean."""

    def __init__(self) -> None:
        self._line, self._shown, self._fenced = "", 0, False

    def _end(self, line: str) -> str:
        if _FENCE.match(line):
            self._fenced = not self._fenced
        elif not self._fenced:
            line = _BOLD.sub(lambda m: m[0] if m[1] else m[2], line)
        return line

    def feed(self, delta: str) -> str:
        *whole, self._line = (self._line + (delta or "")).split("\n")
        out = []
        for line in whole:
            out.append(self._end(line)[self._shown:] + "\n")
            self._shown = 0
        sure = len(self._line) if self._fenced else min((n for n in map(self._line.find, "*`") if n >= 0), default=len(self._line))
        if sure > self._shown:
            out.append(self._line[self._shown:sure])
            self._shown = sure
        return "".join(out)

    def flush(self) -> str:
        out = self._end(self._line)[self._shown:]
        self._line, self._shown = "", 0
        return out


_ONESHOT_SUFFIX = (
    "\n\n## One-Shot Print Mode (`swax -p`)\n"
    "- Return ONLY the final answer in clean plain text.\n"
    "- Do NOT use Markdown bold (`**`), do NOT narrate tool calls or steps, and do NOT add preamble or sign-offs.\n"
    "- Nobody can answer a question or allow a step while you work: a step that is refused stays refused. Do what you can without it, then say in one sentence "
    "what was not done and that swax has to be started with `--permissions auto-edit` (files) or `--permissions yolo` (commands too) for it. "
    "When you can't know what is meant, for example because two entries or files fit the words, change none of them and say what is missing."
)


def _combine_prompt_and_stdin(prompt: str, stdin_text: str) -> str:
    p = (prompt or "").strip()
    s = (stdin_text or "").strip()
    if p and s:
        return f"{p}\n\n<piped_stdin>\n{s}\n</piped_stdin>"
    return p or s


async def run_oneshot(
    prompt: str,
    *,
    model: Any = "super-vl",
    root: str | Path | None = None,
    sandbox_mode: str = "auto",
    permission_mode: str = "default",
    guardrail_profile: str = "standard",
    stream_to: Any = None,
    plain: bool = True,
    resume: str | None = None,
    session_id: str | None = None,
    fork: bool = False,
    opik_url: str | None = None,
    agent: str = "",
) -> dict[str, Any]:
    """Run a single headless prompt and return `{answer, model, steps, tokens, seconds, session_id, guardrail_blocks}`."""
    from swarm.context import agents_def as _agents_def
    from swarm.harness import base_prompt
    from swarm.sessions import DamagedChat, SessionStore
    from swarm.tools import processes
    from swarm.tools.subagent import restrict_permissions
    from swarm.tools.toolbox import LOCAL_TOOLS, Toolbox
    from pydantic_ai.toolsets import FunctionToolset

    _paths.ensure_home_dirs()
    resolved_root = Path(root).resolve() if root is not None else Path.cwd().resolve()
    agent_spec = None
    if agent:
        agent_spec = _agents_def.get_agent(agent, resolved_root)
        if agent_spec is None:
            avail = ", ".join(sorted(_agents_def.discover_agents(resolved_root)))
            raise ValueError(f"Unknown agent {agent!r}. Available agents: {avail}")
    sb = Sandbox(mode=sandbox_mode, workspace_root=resolved_root, lazy=True)  # type: ignore[arg-type]
    perms = PermissionPolicy(mode=permission_mode, root=resolved_root)      # type: ignore[arg-type]
    if agent_spec is not None and agent_spec.permission_mode:
        perms = restrict_permissions(perms, agent_spec.permission_mode)
    gr = GuardrailEngine(profile=guardrail_profile, root=resolved_root)     # type: ignore[arg-type]
    ws = Workspace(root=resolved_root, name="oneshot", sandbox=sb)

    events: list[tuple[str, dict]] = []
    bus = tracer = None
    if opik_url is not None:
        from swarm.evals.opik_bridge import OpikClient, OpikTracer
        from swarm.bus import EventBus
        client, ping = OpikClient.auto_detect(opik_url)
        if ping.get("ok"):
            bus = EventBus()
            tracer = OpikTracer(SimpleNamespace(events=bus), client, session_name="oneshot", answer=lambda: h.last_partial_text)
            tracer.start()
        else:
            print(f"swax: Opik isn't reachable, so this run is not recorded: {ping.get('error')}", file=sys.stderr)
    streamed = [False]
    stream_filter = _PlainStreamFilter() if plain else None
    started = time.perf_counter()

    def _on_event(kind: str, data: dict) -> None:
        events.append((kind, data))
        if kind == "model_wait":
            what = {"": "too many requests this minute", "no connection": "no model can be reached, is the internet on?",
                    "overloaded": "the model is overloaded", "broke off": "the answer broke off in the middle, asking again"}.get(
                str(data.get("why") or ""), "no answer from the model")
            print(f"swax: {what}, going on in {max(1, round(data['seconds']))}s", file=sys.stderr)
        elif kind == "model_switched":
            print(f"swax: {data['from']} is not answering, using {data['to']} (also free)", file=sys.stderr)
        elif kind in ("went_on", "hooks_problem"):
            print(f"swax: {data['text']}", file=sys.stderr)
        if bus is not None:
            bus.publish("oneshot", kind, data)
        if stream_to is not None and kind == "text_delta":
            delta = data.get("delta", "")
            if stream_filter is not None:
                delta = stream_filter.feed(delta)
            if delta:
                try:
                    stream_to.write(delta)
                    stream_to.flush()
                    streamed[0] = True
                except Exception:
                    pass

    sys_parts = [base_prompt(resolved_root)]
    custom_tb = None
    if agent_spec is not None:
        if agent_spec.prompt:
            sys_parts.append(f"## Agent Profile ({agent_spec.name})\n{agent_spec.prompt.strip()}")
        if agent_spec.skills:
            from swarm.hooks import HookManager
            preloaded = await _agents_def.load_preloaded_skills(
                agent_spec, resolved_root, permissions=perms, guardrails=gr, hooks=HookManager(resolved_root))
            if preloaded:
                sys_parts.append(preloaded)
        if agent_spec.memory:
            amem = _agents_def.load_agent_memory(agent_spec, resolved_root)
            if amem:
                sys_parts.append(amem)
        if agent_spec.tools or agent_spec.disallowed_tools:
            allowed_local = set(agent_spec.tools) if agent_spec.tools else {fn.__name__ for fn in LOCAL_TOOLS}
            allowed_local -= set(agent_spec.disallowed_tools)
            selected = [fn for fn in LOCAL_TOOLS if fn.__name__ in allowed_local]
            custom_tb = Toolbox(local=False, mcp_config=resolved_root / ".agent" / "mcp.json")
            custom_tb.add_toolset("local", FunctionToolset(selected, id="local"), [fn.__name__ for fn in selected])

    h = Harness(
        model,
        workspace=ws,
        toolbox=custom_tb,
        prompt="\n\n".join(filter(None, sys_parts)) + _ONESHOT_SUFFIX,
        listener=_on_event,
        permissions=perms,
        guardrails=gr,
        effort_override=agent_spec.effort if agent_spec is not None else "",
        omit_memory=bool(agent_spec.omit_memory) if agent_spec is not None else False,
        omit_git=bool(agent_spec.omit_git) if agent_spec is not None else False,
    )

    store = SessionStore()
    active_sid: str | None = session_id
    resumed_from: str | None = None
    if fork:
        rec = store.fork_into(h, resume or session_id or "latest")
        active_sid = rec.session_id
        resumed_from = rec.forked_from
    elif resume:
        rec = store.restore(h, query=resume, search_all=True)
        active_sid = rec.session_id
        resumed_from = rec.session_id
    elif session_id:
        try:
            rec = store.restore(h, query=session_id, search_all=True)
            active_sid = rec.session_id
            resumed_from = rec.session_id
        except DamagedChat:
            raise
        except FileNotFoundError:
            active_sid = session_id

    try:
        if bus is not None:
            bus.publish("oneshot", "turn_start", {"prompt": prompt})
        with processes.ctrl_c():
            async with h:
                output = (await h.turn(prompt)) or ""
    finally:
        await asyncio.to_thread(h.toolbox.kill_all_background, ws)          # nobody is left who could end them
        if tracer is not None:
            if lost := await asyncio.to_thread(tracer.stop):
                print(f"swax: Opik didn't get {lost} record(s) of this run.", file=sys.stderr)

    if stream_to is not None and stream_filter is not None:
        tail = stream_filter.flush()
        if tail:
            try:
                stream_to.write(tail)
                stream_to.flush()
                streamed[0] = True
            except Exception:
                pass

    saved_id = active_sid
    if h.history:
        try:
            saved = store.save(h, session_id=active_sid)
            saved_id = saved.session_id
        except Exception:
            pass

    clean_answer = strip_markdown_bold(output.strip()) if plain else output.strip()
    seconds = round(time.perf_counter() - started, 2)
    guardrail_blocks = [d for k, d in events if k == "guardrail_blocked"]
    refused = sorted({str(d.get("tool") or "") for k, d in events if k == "perm_denied"} - {""})
    status, problem = "done", ""
    for kind, data in events:
        if kind == "error":
            status, problem = "error", f"{type(data['exc']).__name__}: {data['exc']}"
        elif kind == "step_limit":
            status = "step_limit"
            problem = (f"stopped after {data['max_steps']} steps, before the task was finished. {data.get('why', '')} Go on with "
                       "`swax -c -p \"continue\"`, or allow more with --max-steps N.")
        elif kind == "stopped":
            status, problem = "stopped", "the run was stopped"
    if status == "done" and h.last_cut:
        status, problem = "cut", CUT + " Ask for a shorter answer, or go on with `swax -c -p \"continue\"`."
    # The one that answered: a free model that is down is replaced by another free one.
    answered = next((d["model"] for kind, d in reversed(events) if kind == "done" and d.get("model")), h.model_name)
    tests = next((d["tests"] for kind, d in reversed(events) if kind == "done" and d.get("tests")), None)
    return {
        "status": status,
        "problem": problem,
        "answer": clean_answer,
        "model": answered,
        **({"model_asked": h.model_name} if answered != h.model_name else {}),
        "steps": h.last_steps,
        "tokens": h.ce.tokens(h.history),
        "seconds": seconds,
        "session_id": saved_id,
        "resumed": resumed_from,
        "guardrail_blocks": guardrail_blocks,
        "refused": refused,
        "streamed": streamed[0],
        **({"tests": tests} if tests else {}),              # what swax saw: a script need not believe the answer
    }


def _read_piped_stdin(has_prompt: bool) -> str:
    """The text piped to swax. With a question, too: `npm test | swax -p "why?"` waits for the tests to finish.

    An editor or a CI job may leave stdin open and never write to it. So the first text must come within STDIN_WAIT seconds;
    after it, everything is read. When nothing comes, that is said: an answer without the piped text must not look complete.
    """
    if sys.stdin.isatty():
        return ""
    if not has_prompt:
        try:
            return sys.stdin.read()
        except Exception:
            return ""
    import threading

    got: list[str] = []
    begun, over = threading.Event(), threading.Event()

    def _reader() -> None:
        try:
            while text := sys.stdin.read(1):        # comes back with the first character
                got.append(text)
                begun.set()
                got.append(sys.stdin.read())
        except Exception:
            pass
        finally:
            begun.set()
            over.set()

    threading.Thread(target=_reader, daemon=True).start()
    if not begun.wait(0.15) and _is_pipe(sys.stdin):
        try:
            most = float(os.environ.get("SWAX_STDIN_WAIT") or STDIN_WAIT)
        except ValueError:
            most = STDIN_WAIT
        if not begun.wait(most):
            print(f"swax: nothing was piped in within {most:.0f} seconds, so the answer is without it. For a slow command set "
                  "SWAX_STDIN_WAIT to more seconds; without a pipe, add < /dev/null.", file=sys.stderr)
    if begun.is_set():
        over.wait()
    return "".join(got)


STDIN_WAIT = 3.0
CUT = "The answer is not complete: it reached the most that this model writes at once."


def _is_pipe(stream: Any) -> bool:
    import stat
    try:
        return stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode)
    except (OSError, ValueError, AttributeError):
        return False


def main(
    prompt: str,
    *,
    model: Any = "super-vl",
    root: str | None = None,
    sandbox_mode: str = "auto",
    permission_mode: str = "default",
    guardrail_profile: str = "standard",
    as_json: bool = False,
    resume: str | None = None,
    session_id: str | None = None,
    fork: bool = False,
    opik_url: str | None = None,
    agent: str = "",
) -> int:
    import warnings

    warnings.filterwarnings("ignore", category=RuntimeWarning)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    stdin_text = _read_piped_stdin(bool((prompt or "").strip()))

    combined = _combine_prompt_and_stdin(prompt, stdin_text)
    if not combined:
        print("swax -p: provide a question argument or pipe text on stdin.", file=sys.stderr)
        return 2

    try:
        res = asyncio.run(run_oneshot(
            combined,
            model=model,
            root=root,
            sandbox_mode=sandbox_mode,
            permission_mode=permission_mode,
            guardrail_profile=guardrail_profile,
            stream_to=None,   # print ONLY the final answer, never intermediate tool-step thoughts
            resume=resume,
            session_id=session_id,
            fork=fork,
            opik_url=opik_url,
            agent=agent,
        ))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        problem = f"{type(exc).__name__}: {exc}"
        if as_json:
            print(json.dumps({"status": "error", "problem": problem, "answer": ""}, ensure_ascii=False))
        print(f"swax -p: {problem}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(res["answer"])
    if res["refused"]:
        print(f"swax -p: not allowed in this run: {', '.join(res['refused'])}. --permissions auto-edit allows edits of files, --permissions yolo commands too.", file=sys.stderr)
    if (res.get("tests") or {}).get("state") == "failed":
        print(f"swax -p: {res['tests']['text']}", file=sys.stderr)
    if res["status"] != "done":
        print(f"swax -p: {res['problem']}", file=sys.stderr)
        return 1
    return 0
