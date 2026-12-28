"""Background Agent Registry & Detached Worker Runner (`swax --bg` & `/bg`).

Tracks detached OS-level background sessions in `~/.swax/bg-agents/<id>.json` so agents:
  - keep running even after you close the launching terminal or exit Agent View
  - automatically isolate file edits inside a dedicated git worktree (`swax/<id>`) when in a git repo
  - surface live state (`working`, `needs_input`, `done`, `failed`, `stopped`), latest output,
    branch, and log tail inside `swax agents` / `/view` Agent View.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from swarm import paths as _paths

BgStatus = Literal["working", "needs_input", "done", "failed", "stopped"]


@dataclass
class BgAgentRecord:
    agent_id: str
    prompt: str
    root: str
    worktree: bool = False
    branch: str = ""
    model: str = "super-vl"
    agent_profile: str = ""
    sandbox_mode: str = "auto"
    permission_mode: str = "default"
    guardrail_profile: str = "standard"
    status: BgStatus = "working"
    pid: int = 0
    started_at: float = 0.0
    updated_at: float = 0.0
    finished_at: float = 0.0
    steps: int = 0
    session_id: str = ""
    answer: str = ""
    error: str = ""
    log_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BgAgentRecord":
        fields = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in fields})


def bg_dir() -> Path:
    d = _paths.swax_home() / "bg-agents"
    d.mkdir(parents=True, exist_ok=True)
    return d


def record_path(agent_id: str) -> Path:
    safe = "".join(c for c in agent_id if c.isalnum() or c in "-_")
    if not safe:
        raise ValueError(f"Invalid agent_id {agent_id!r}")
    return bg_dir() / f"{safe}.json"


def log_file_for(agent_id: str) -> Path:
    safe = "".join(c for c in agent_id if c.isalnum() or c in "-_")
    if not safe:
        raise ValueError(f"Invalid agent_id {agent_id!r}")
    return bg_dir() / f"{safe}.log"


def save_record(rec: BgAgentRecord) -> Path:
    rec.updated_at = time.time()
    p = record_path(rec.agent_id)
    _paths.write_private(p, json.dumps(rec.to_dict(), indent=2, ensure_ascii=False))
    return p


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return False
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def load_record(agent_id: str, *, reconcile: bool = True) -> BgAgentRecord | None:
    p = record_path(agent_id)
    if not p.is_file():
        return None
    try:
        rec = BgAgentRecord.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None
    if reconcile and rec.status in ("working", "needs_input") and rec.pid and not _pid_alive(rec.pid):
        rec.status = "stopped"
        rec.finished_at = rec.finished_at or time.time()
        if not rec.error:
            rec.error = "process exited before writing final status"
        try:
            save_record(rec)
        except OSError:
            pass
    return rec


def list_records(*, reconcile: bool = True) -> list[BgAgentRecord]:
    out: list[BgAgentRecord] = []
    d = bg_dir()
    for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.name.endswith(".tmp"):
            continue
        rec = load_record(p.stem, reconcile=reconcile)
        if rec is not None:
            out.append(rec)
    return out


def read_log(agent_id: str, *, tail: int = 60) -> str:
    p = log_file_for(agent_id)
    if not p.is_file():
        return ""
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max(1, tail):])


def stop_record(agent_id: str) -> BgAgentRecord | None:
    rec = load_record(agent_id, reconcile=True)
    if rec is None:
        return None
    if rec.pid and _pid_alive(rec.pid):
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(rec.pid), "/T", "/F"], capture_output=True, timeout=10)
            else:
                os.kill(rec.pid, signal.SIGTERM)
        except Exception:
            pass
    rec.status = "stopped"
    rec.finished_at = time.time()
    save_record(rec)
    return rec


def prune_records(*, include_stopped: bool = True) -> int:
    """Remove finished (and optionally stopped/failed) background agent records and logs."""
    removed = 0
    done_states = {"done", "failed", "stopped"} if include_stopped else {"done"}
    for rec in list_records(reconcile=True):
        if rec.status in done_states:
            record_path(rec.agent_id).unlink(missing_ok=True)
            log_file_for(rec.agent_id).unlink(missing_ok=True)
            removed += 1
    return removed


def is_git_repo(root: Path) -> bool:
    if (root / ".git").exists():
        return True
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=root, capture_output=True, text=True, timeout=5,
        )
        return r.returncode == 0 and r.stdout.strip() == "true"
    except Exception:
        return False


def launch_detached(
    prompt: str,
    *,
    root: str | Path | None = None,
    model: str = "super-vl",
    agent: str = "",
    worktree: bool | Literal["auto"] = "auto",
    sandbox_mode: str = "auto",
    permission_mode: str = "default",
    guardrail_profile: str = "standard",
) -> BgAgentRecord:
    """Spawn a detached background `swax` worker process that outlives the launching terminal."""
    from swarm.hub import make_worktree

    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise ValueError("Provide a non-empty prompt to launch a background agent.")

    base_root = Path(root).resolve() if root is not None else Path.cwd().resolve()
    agent_id = f"bg-{uuid.uuid4().hex[:6]}"
    use_wt = is_git_repo(base_root) if worktree == "auto" else bool(worktree)
    work_root = base_root
    branch = ""
    if use_wt:
        try:
            work_root = make_worktree(base_root, agent_id)
            branch = f"swax/{agent_id}"
        except Exception:
            if worktree is True:
                raise
            use_wt = False

    now = time.time()
    lp = log_file_for(agent_id)
    rec = BgAgentRecord(
        agent_id=agent_id,
        prompt=clean_prompt,
        root=str(work_root),
        worktree=use_wt,
        branch=branch,
        model=model,
        agent_profile=agent,
        sandbox_mode=sandbox_mode,
        permission_mode=permission_mode,
        guardrail_profile=guardrail_profile,
        status="working",
        pid=0,
        started_at=now,
        updated_at=now,
        log_path=str(lp),
    )
    save_record(rec)

    popen_kwargs: dict[str, Any] = {
        "cwd": str(work_root),
        "stdin": subprocess.DEVNULL,
        "env": {**os.environ, "PYTHONIOENCODING": "utf-8"},
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(lp, "a", encoding="utf-8") as log_fh:
        log_fh.write(f"[swax --bg] {agent_id} started in {work_root}\n")
        log_fh.write(f"prompt: {clean_prompt}\n\n")
        log_fh.flush()
        proc = subprocess.Popen(
            [sys.executable, "-m", "swarm.bg_agents", "--run", agent_id],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
    rec.pid = int(proc.pid)
    save_record(rec)
    return rec


async def execute_worker(agent_id: str, *, model_override: Any = None) -> BgAgentRecord:
    """Run one background agent record to completion and persist its final answer/status."""
    from swarm.cli.oneshot import run_oneshot

    rec = load_record(agent_id, reconcile=False)
    if rec is None:
        raise FileNotFoundError(f"Unknown background agent {agent_id!r}")
    rec.pid = os.getpid()
    rec.status = "working"
    save_record(rec)

    try:
        res = await run_oneshot(
            rec.prompt,
            model=model_override if model_override is not None else rec.model,
            root=rec.root,
            sandbox_mode=rec.sandbox_mode,
            permission_mode=rec.permission_mode,
            guardrail_profile=rec.guardrail_profile,
            agent=rec.agent_profile,
        )
        rec.steps = int(res.get("steps") or 0)
        rec.session_id = str(res.get("session_id") or "")
        rec.answer = str(res.get("answer") or "").strip()
        status = str(res.get("status") or "done")
        if status == "done":
            rec.status = "done"
            rec.error = ""
        elif status == "stopped":
            rec.status = "stopped"
            rec.error = str(res.get("problem") or "stopped")
        else:
            rec.status = "failed"
            rec.error = str(res.get("problem") or status)
    except Exception as exc:
        rec.status = "failed"
        rec.error = f"{type(exc).__name__}: {exc}"
    finally:
        rec.finished_at = time.time()
        save_record(rec)
        try:
            with open(log_file_for(agent_id), "a", encoding="utf-8") as fh:
                fh.write(f"\n--- status: {rec.status} ({rec.steps} steps) ---\n")
                if rec.answer:
                    fh.write(rec.answer + "\n")
                if rec.error:
                    fh.write(f"error: {rec.error}\n")
        except OSError:
            pass
    return rec


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="swarm.bg_agents")
    parser.add_argument("--run", required=True, metavar="AGENT_ID")
    args = parser.parse_args(argv)
    rec = asyncio.run(execute_worker(args.run))
    return 0 if rec.status == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
