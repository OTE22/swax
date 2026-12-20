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
) -> dict[str, Any]:
    """Run a single headless prompt and return `{answer, model, steps, tokens, seconds, guardrail_blocks}`."""
    _paths.ensure_home_dirs()
    resolved_root = Path(root).resolve() if root is not None else Path.cwd().resolve()
    sb = Sandbox(mode=sandbox_mode, workspace_root=resolved_root, lazy=True)  # type: ignore[arg-type]
    perms = PermissionPolicy(mode=permission_mode, root=resolved_root)      # type: ignore[arg-type]
    gr = GuardrailEngine(profile=guardrail_profile, root=resolved_root)     # type: ignore[arg-type]
    ws = Workspace(root=resolved_root, name="oneshot", sandbox=sb)

    events: list[tuple[str, dict]] = []
    streamed = [False]
    stream_filter = _PlainStreamFilter() if plain else None
    started = time.perf_counter()

    def _on_event(kind: str, data: dict) -> None:
        events.append((kind, data))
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
        listener=_on_event,
        permissions=perms,
        guardrails=gr,
    )
    async with h:
        output = (await h.turn(prompt)) or ""

    if stream_to is not None and stream_filter is not None:
        tail = stream_filter.flush()
        if tail:
            try:
                stream_to.write(tail)
                stream_to.flush()
                streamed[0] = True
            except Exception:
                pass

    clean_answer = strip_markdown_bold(output.strip()) if plain else output.strip()
    seconds = round(time.perf_counter() - started, 2)
    guardrail_blocks = [d for k, d in events if k == "guardrail_blocked"]
    return {
        "answer": clean_answer,
        "model": h.model_name,
        "steps": h.last_steps,
        "tokens": h.ce.tokens(h.history),
        "seconds": seconds,
        "guardrail_blocks": guardrail_blocks,
        "streamed": streamed[0],
    }


def main(
    prompt: str,
    *,
    model: Any = "super-vl",
    root: str | None = None,
    sandbox_mode: str = "auto",
    permission_mode: str = "default",
    guardrail_profile: str = "standard",
    as_json: bool = False,
) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    stdin_text = ""
    if not sys.stdin.isatty():
        try:
            stdin_text = sys.stdin.read()
        except Exception:
            stdin_text = ""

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
            stream_to=None if as_json else sys.stdout,
        ))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"swax -p: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    elif res.get("streamed"):
        print()
    else:
        print(res["answer"])
    return 0
