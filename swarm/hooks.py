"""Lifecycle Hooks Engine (`~/.swax/hooks.json` & `<project>/.agent/hooks.json`).

Supported hook events:
    PreToolUse      Runs before a tool executes; if `block_on_fail: true` and exit != 0, blocks the tool!
    PostToolUse     Runs after any tool executes.
    PostEdit        Runs after file-editing tools (`write_file`, `str_replace`, `multi_edit`, `move_path`).
    OnTurnDone      Runs when a turn completes.
    OnSwarmDone     Runs when a parallel `swarm_run` finishes.
    OnPoPVVerified  Runs when a PoPV VerificationReceipt is minted.

Hook JSON schema:
    {
      "hooks": {
        "PostEdit": [
          {"matcher": "*.py", "command": "ruff format {path}", "timeout": 15}
        ],
        "PreToolUse": [
          {"matcher": "write_file", "command": "python scripts/check_policy.py", "block_on_fail": true}
        ]
      }
    }

{path}, {tool}, {event} and {root} are put in as one word each, with quotes where they need them: a file name can't add a
command. That holds for the command itself. A command that hands its text to another shell (`sh -c "..."`) should use the
variables SWAX_HOOK_PATH, SWAX_HOOK_TOOL, SWAX_HOOK_EVENT and SWAX_HOOK_ROOT. All details also come as JSON on stdin.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from swarm import paths as _paths

VALID_EVENTS = ("PreToolUse", "PostToolUse", "PostEdit", "OnTurnDone", "OnSwarmDone", "OnPoPVVerified")
EDIT_TOOLS = {"write_file", "str_replace", "multi_edit", "move_path", "delete_path"}
DEFAULT_HOOK_TIMEOUT = 15.0


@dataclass
class HookSpec:
    event: str
    command: str
    matcher: str = "*"
    timeout: float = DEFAULT_HOOK_TIMEOUT
    block_on_fail: bool = False
    source: str = ""

    def matches(self, *, tool: str = "", path: str = "") -> bool:
        m = (self.matcher or "*").strip()
        if not m or m == "*":
            return True
        if tool and fnmatch(tool, m):
            return True
        if path and (fnmatch(path, m) or fnmatch(Path(path).name, m)):
            return True
        return False


@dataclass
class HookResult:
    event: str
    command: str
    ok: bool
    exit_code: int
    output: str
    blocked: bool = False


def _fill(command: str, values: dict[str, str], windows: bool = os.name == "nt") -> str:
    """The command with its {names} replaced. Raises ValueError for a value that Windows' shell can't take safely."""
    out, quote, i, percents = [], "", 0, 0
    while i < len(command):
        m = re.compile(r"\{(event|tool|path|root)\}").match(command, i)
        if m is None:
            c = command[i]
            if c == "\\" and not windows and quote != "'":
                out.append(command[i:i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
            elif not quote and (c == '"' or c == "'" and not windows):
                quote = c
            out.append(c)
            i += 1
            continue
        i, value = m.end(), values[m[1]]
        if m[1] == "path" and value.startswith("-"):
            value = "./" + value                            # a file, not an option
        if windows:
            percents += value.count("%")                    # two of them, also from two values, can name a variable
            if re.search(r'["\r\n\0]', value) or percents > 1:
                raise ValueError(f"the {m[1]} {value!r} holds signs that Windows' shell would run")
            if not quote and value and not re.fullmatch(r"[\w.:\\/+@-]+", value):
                value = f'"{value}"' if not value.endswith("\\") else f'"{value}\\"'
            elif quote and command[i:i + 1] == '"' and value.endswith("\\"):
                value += "\\"
        elif quote == '"':
            value = re.sub(r'([\\"$`])', r"\\\1", value)
        elif quote:
            value = value.replace("'", "'\"'\"'")
        elif value:
            value = shlex.quote(value)
        out.append(value)
    return "".join(out)


class HookManager:
    """Loads global + project hooks and executes matching hooks safely with timeout."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root).resolve() if root is not None else Path.cwd().resolve()
        self.hooks: dict[str, list[HookSpec]] = {e: [] for e in VALID_EVENTS}
        self.reload()

    def config_paths(self) -> list[Path]:
        return [_paths.swax_home() / "hooks.json", self.root / ".agent" / "hooks.json"]

    def reload(self) -> int:
        self.hooks = {e: [] for e in VALID_EVENTS}
        total = 0
        seen: set[Path] = set()
        from swarm.security import trust
        for cfg in self.config_paths()[:None if trust.trusted(self.root) else 1]:       # the project's own: only with the user's yes
            rp = cfg.resolve()
            if rp in seen or not rp.is_file():
                continue
            seen.add(rp)
            try:
                raw = json.loads(rp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            mapping = raw.get("hooks") if isinstance(raw, dict) and isinstance(raw.get("hooks"), dict) else raw
            if not isinstance(mapping, dict):
                continue
            for ev, entries in mapping.items():
                if ev not in self.hooks or not isinstance(entries, list):
                    continue
                for item in entries:
                    if not isinstance(item, dict) or not item.get("command"):
                        continue
                    self.hooks[ev].append(HookSpec(
                        event=ev,
                        command=str(item["command"]),
                        matcher=str(item.get("matcher", "*")),
                        timeout=float(item.get("timeout", DEFAULT_HOOK_TIMEOUT)),
                        block_on_fail=bool(item.get("block_on_fail", ev == "PreToolUse")),
                        source=str(rp),
                    ))
                    total += 1
        return total

    def describe(self) -> list[dict[str, Any]]:
        rows = []
        for ev, specs in self.hooks.items():
            for s in specs:
                rows.append({
                    "event": ev, "matcher": s.matcher, "command": s.command,
                    "timeout": s.timeout, "block_on_fail": s.block_on_fail, "source": s.source,
                })
        return rows

    def _run_one_sync(self, spec: HookSpec, payload: dict[str, Any]) -> HookResult:
        values = {"event": spec.event, "tool": str(payload.get("tool", "")), "path": str(payload.get("path", "")), "root": str(self.root)}
        try:
            cmd = _fill(spec.command, values)
        except ValueError as exc:
            return HookResult(event=spec.event, command=spec.command, ok=False, exit_code=-1,
                              output=f"hook not run: {exc}", blocked=spec.block_on_fail)
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=self.root,
                env={**os.environ, **{f"SWAX_HOOK_{k.upper()}": v.replace("\0", "") for k, v in values.items()}},
                input=json.dumps(payload, ensure_ascii=False, default=str),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(1.0, spec.timeout),
            )
            out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()[:2000]
            ok = proc.returncode == 0
            return HookResult(
                event=spec.event, command=cmd, ok=ok, exit_code=proc.returncode,
                output=out, blocked=(not ok and spec.block_on_fail),
            )
        except subprocess.TimeoutExpired:
            return HookResult(
                event=spec.event, command=cmd, ok=False, exit_code=-1,
                output=f"hook timed out after {spec.timeout:.0f}s", blocked=spec.block_on_fail,
            )
        except Exception as exc:
            return HookResult(
                event=spec.event, command=cmd, ok=False, exit_code=-1,
                output=f"{type(exc).__name__}: {exc}", blocked=False,
            )

    async def trigger(self, event: str, payload: dict[str, Any]) -> list[HookResult]:
        specs = self.hooks.get(event) or []
        if not specs:
            return []
        tool = str(payload.get("tool", ""))
        path = str(payload.get("path", ""))
        matched = [s for s in specs if s.matches(tool=tool, path=path)]
        if not matched:
            return []
        results: list[HookResult] = []
        for spec in matched:
            res = await asyncio.to_thread(self._run_one_sync, spec, {"event": event, **payload})
            results.append(res)
            if res.blocked:
                break
        return results
