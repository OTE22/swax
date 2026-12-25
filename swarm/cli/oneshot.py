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


def strip_markdown_bold(text: str) -> str:
    """Remove raw Markdown bold markers (`**`) while preserving single `*` bullets/math."""
    return (text or "").replace("**", "")


class _PlainStreamFilter:
    """Zero-latency streaming stripper for `**` across arbitrary token chunk boundaries."""

    def __init__(self) -> None:
        self._carry = ""

    def feed(self, delta: str) -> str:
        if not delta:
            return ""
        buf = (self._carry + delta).replace("**", "")
        if buf.endswith("*"):
            self._carry = "*"
            return buf[:-1]
        self._carry = ""
        return buf

    def flush(self) -> str:
        out = self._carry
        self._carry = ""
        return out


_ONESHOT_SUFFIX = (
    "\n\n## One-Shot Print Mode (`swax -p`)\n"
    "- Return ONLY the final answer in clean plain text.\n"
    "- Do NOT use Markdown bold (`**`), do NOT narrate tool calls or steps, and do NOT add preamble or sign-offs."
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
    opik_url: str | None = None,
) -> dict[str, Any]:
    """Run a single headless prompt and return `{answer, model, steps, tokens, seconds, session_id, guardrail_blocks}`."""
    from swarm.harness import base_prompt
    from swarm.sessions import SessionStore

    _paths.ensure_home_dirs()
    resolved_root = Path(root).resolve() if root is not None else Path.cwd().resolve()
    sb = Sandbox(mode=sandbox_mode, workspace_root=resolved_root, lazy=True)  # type: ignore[arg-type]
    perms = PermissionPolicy(mode=permission_mode, root=resolved_root)      # type: ignore[arg-type]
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
            what = "no answer from the model" if data.get("why") else "too many requests this minute"
            print(f"swax: {what}, going on in {max(1, round(data['seconds']))}s", file=sys.stderr)
        elif kind == "model_switched":
            print(f"swax: {data['from']} is not answering, using {data['to']} (also free)", file=sys.stderr)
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

    h = Harness(
        model,
        workspace=ws,
        prompt=base_prompt(resolved_root) + _ONESHOT_SUFFIX,
        listener=_on_event,
        permissions=perms,
        guardrails=gr,
    )

    store = SessionStore()
    active_sid: str | None = session_id
    resumed_from: str | None = None
    if resume:
        rec = store.restore(h, query=resume, search_all=True)
        active_sid = rec.session_id
        resumed_from = rec.session_id
    elif session_id:
        try:
            rec = store.restore(h, query=session_id, search_all=True)
            active_sid = rec.session_id
            resumed_from = rec.session_id
        except FileNotFoundError:
            active_sid = session_id

    try:
        if bus is not None:
            bus.publish("oneshot", "turn_start", {"prompt": prompt})
        async with h:
            output = (await h.turn(prompt)) or ""
    finally:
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
    status, problem = "done", ""
    for kind, data in events:
        if kind == "error":
            status, problem = "error", f"{type(data['exc']).__name__}: {data['exc']}"
        elif kind == "step_limit":
            status = "step_limit"
            problem = (f"stopped after {data['max_steps']} steps, before the task was finished. Go on with "
                       "`swax -c -p \"continue\"`, or allow more with --max-steps N.")
        elif kind == "stopped":
            status, problem = "stopped", "the run was stopped"
    return {
        "status": status,
        "problem": problem,
        "answer": clean_answer,
        "model": h.model_name,
        "steps": h.last_steps,
        "tokens": h.ce.tokens(h.history),
        "seconds": seconds,
        "session_id": saved_id,
        "resumed": resumed_from,
        "guardrail_blocks": guardrail_blocks,
        "streamed": streamed[0],
    }


def _read_piped_stdin(has_prompt: bool) -> str:
    """Read piped stdin safely without hanging in non-TTY CI/IDE shells when a prompt is already given."""
    if sys.stdin.isatty():
        return ""
    if not has_prompt:
        try:
            return sys.stdin.read()
        except Exception:
            return ""
    # When a prompt arg is already supplied, only consume stdin if data/EOF arrives promptly.
    import threading

    buf: list[str] = []

    def _reader() -> None:
        try:
            buf.append(sys.stdin.read())
        except Exception:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout=0.15)
    return buf[0] if buf else ""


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
    opik_url: str | None = None,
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
            opik_url=opik_url,
        ))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"swax -p: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(res["answer"])
    if res["status"] != "done":
        print(f"swax -p: {res['problem']}", file=sys.stderr)
        return 1
    return 0
