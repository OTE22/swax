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
"""

from __future__ import annotations

import asyncio
import json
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
        cmd = (
            spec.command
            .replace("{event}", spec.event)
            .replace("{tool}", str(payload.get("tool", "")))
            .replace("{path}", str(payload.get("path", "")))
            .replace("{root}", str(self.root))
        )
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=self.root,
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
