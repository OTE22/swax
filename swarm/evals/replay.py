"""Flight Recorder, Deterministic Session Replay, Fork-at-Step & Trace-to-Eval (`swarm/evals/replay.py`).

Observes live sessions via `Hub.events`, records every turn/step/tool/guardrail event into a
DLP-scrubbed Session Tape (`~/.swax/replays/<tape-id>.json`), and lets developers look into it. A tape is written while
the turn runs, so a crash doesn't take it away:
  1. Inspect failing sessions step-by-step (`ReplayStore.inspect`)
  2. Re-run a session offline deterministically via frozen model steps (`ReplayStore.replay_frozen`)
  3. Fork right before a diverging step with a new model or guardrail profile (`ReplayStore.fork_at_step`)
  4. Export any real failure into a secret-scrubbed regression Eval Case (`ReplayStore.export_to_eval`)
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm import bg_agents as _bg
from swarm import paths as _paths
from swarm.security.guardrails import DLPScanner, GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox
from swarm.updater import build_version
from swarm.workspace import Workspace

if TYPE_CHECKING:
    from swarm.hub import Hub


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def replays_root() -> Path:
    return _paths.swax_home() / "replays"


def _scrub_obj(obj: Any) -> Any:
    """Recursively DLP-redact strings inside recorded tape payloads so exported tapes never leak secrets."""
    if isinstance(obj, str):
        redacted, _ = DLPScanner.redact(obj)
        return redacted
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_scrub_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _scrub_obj(v) for k, v in obj.items()}
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):         # e.g. a real model's usage
        return {f.name: _scrub_obj(getattr(obj, f.name, None)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Decimal):
        return float(obj)
    return _scrub_obj(str(obj))             # a tape is JSON: anything else goes in as its text


MOST_FILES, MOST_BYTES = 20_000, 400_000_000        # of a project that is copied for a replay
_NOT_COPIED = {".venv", "venv", "node_modules", "__pycache__", ".ego", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox"}


def _copy_project(root: Path, to: Path) -> None:
    """A replay repeats edits and commands, so it works on a copy. Links are left out: they lead out of it."""
    if not root.is_dir():
        raise FileNotFoundError(f"The folder of this session is not there any more: {root}")
    left = [MOST_FILES, MOST_BYTES]

    def leave_out(folder: str, names: list[str]) -> set[str]:
        out = set()
        for name in names:
            path = os.path.join(folder, name)
            # a .git that is a file belongs to a worktree: it leads to the real repository
            if name in _NOT_COPIED or os.path.islink(path) or getattr(os.path, "isjunction", lambda p: False)(path) or name == ".git" and os.path.isfile(path):
                out.add(name)
            elif os.path.isfile(path):
                left[0] -= 1
                left[1] -= os.path.getsize(path)
            elif not os.path.isdir(path):
                out.add(name)
        if min(left) < 0:
            raise ValueError(f"{root} is too big to be copied for a replay (more than {MOST_FILES:,} files or {MOST_BYTES // 1_000_000} MB).")
        return out
    shutil.copytree(root, to, ignore=leave_out, dirs_exist_ok=True)


def _moved(obj: Any, old: str, new: str) -> Any:
    """What was recorded, with the folder `old` in it named `new`: an address in full would lead back to the real project."""
    parts = [p for p in re.split(r"[\\/]+", old) if p]
    if not parts:
        return obj
    first = rf"(?:{re.escape(parts[0])}|(?<![\w.])[\\/]{re.escape(parts[0][0])})" if re.fullmatch(r"[A-Za-z]:", parts[0]) else rf"(?<![\w.])[\\/]{re.escape(parts[0])}"
    pattern = re.compile(r"[\\/]+".join([first, *map(re.escape, parts[1:])]) + r"(?![\w.-])", re.I if os.name == "nt" else 0)

    def walk(x: Any) -> Any:
        if isinstance(x, str):
            return pattern.sub(lambda _: new, x)
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()}
        return [walk(v) for v in x] if isinstance(x, list) else x
    return walk(obj)


@dataclass
class RecordedStep:
    step: int
    text: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    guardrail_blocks: list[dict[str, Any]] = field(default_factory=list)
    perm_denials: list[dict[str, Any]] = field(default_factory=list)


RUNNING, CUT_OFF = "running", "cut_off"


@dataclass
class SessionTape:
    tape_id: str
    session: str
    root: str
    model: str
    prompt: str
    outcome: str
    failed: bool
    failure_reason: str
    created_at: str
    seconds: float = 0.0
    tokens: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    final_answer: str = ""
    setup_files: dict[str, str] = field(default_factory=dict)
    path: str = ""
    version: str = ""                   # of swax, "" in tapes from before it was written down
    pid: int = 0                        # while it runs: whose turn it is
    pid_started: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, path: str = "") -> SessionTape:
        return cls(
            tape_id=str(raw["tape_id"]),
            session=str(raw.get("session", "main")),
            root=str(raw.get("root", "")),
            model=str(raw.get("model", "")),
            prompt=str(raw.get("prompt", "")),
            outcome=str(raw.get("outcome", "done")),
            failed=bool(raw.get("failed", False)),
            failure_reason=str(raw.get("failure_reason", "")),
            created_at=str(raw.get("created_at") or ""),          # one without a time is not the latest
            seconds=float(raw.get("seconds", 0.0)),
            tokens=int(raw.get("tokens", 0)),
            steps=[s for s in raw.get("steps") or [] if isinstance(s, dict)],
            events=list(raw.get("events") or []),
            final_answer=str(raw.get("final_answer", "")),
            setup_files=dict(raw.get("setup_files") or {}),
            path=path or str(raw.get("path", "")),
            version=str(raw.get("version") or ""),
            pid=int(raw.get("pid") or 0),
            pid_started=str(raw.get("pid_started") or ""),
        ).settled()

    def settled(self) -> SessionTape:
        """A turn that says it runs, and whose swax is gone, was cut off."""
        if self.outcome == RUNNING and not (_bg._pid_alive(self.pid) and (not self.pid_started or _bg.pid_started(self.pid) == self.pid_started)):
            self.outcome, self.failed = CUT_OFF, True
            self.failure_reason = "swax was closed or ended in the middle of this turn" + (f". Before that: {self.failure_reason}" if self.failure_reason else "")
        return self


def _model_from_steps(steps: list[dict[str, Any]], final_answer: str = "") -> FunctionModel:
    """Build a deterministic offline FunctionModel that replays a tape's recorded steps verbatim."""
    responses: list[ModelResponse] = []
    for st in steps:
        parts: list[Any] = []
        if (st.get("text") or "").strip():
            parts.append(TextPart(str(st["text"])))
        for c in st.get("calls") or []:
            parts.append(ToolCallPart(
                str(c["name"]),
                c.get("args") or {},
                tool_call_id=str(c.get("id") or f"rep-{uuid.uuid4().hex[:6]}"),
            ))
        if parts:
            responses.append(ModelResponse(parts=parts))
    if not responses or any(isinstance(p, ToolCallPart) for p in responses[-1].parts):
        responses.append(ModelResponse(parts=[TextPart(final_answer or "(replayed turn complete)")]))

    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        r = responses[min(idx, len(responses) - 1)]
        idx += 1
        return r

    async def fn(messages, info):
        return _next(messages, info)

    async def stream_fn(messages, info):
        r = _next(messages, info)
        for i, p in enumerate(r.parts):
            if isinstance(p, TextPart) and p.content:
                yield p.content
            elif isinstance(p, ToolCallPart):
                args = p.args if isinstance(p.args, str) else json.dumps(p.args or {})
                yield {i: DeltaToolCall(name=p.tool_name, json_args=args, tool_call_id=p.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


class ReplayRecorder:
    """Lightweight Flight Recorder attached to `Hub.events`; saves a DLP-scrubbed tape after each turn."""

    def __init__(self, hub: "Hub", *, session_name: str = "main", base_dir: Path | None = None):
        self.hub = hub
        self.session_name = session_name
        self.store = ReplayStore(base_dir=base_dir)
        self._lock = threading.Lock()
        self._active: dict[str, Any] | None = None
        self.last_tape: SessionTape | None = None
        self.save_error = ""                # why the last tape is not on disk
        self._next_save = 0.0
        self._unsub = hub.events.subscribe(self._on_event)

    def close(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    def _on_event(self, event) -> None:
        if event.session != self.session_name:
            return
        kind, d = event.kind, event.data
        with self._lock:
            if kind == "turn_start":
                sess = self.hub.sessions.get(self.session_name)
                self._active = {
                    "tape_id": f"tape-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
                    "session": self.session_name,
                    "root": str(sess.workspace.root) if sess else "",
                    "model": sess.harness.model_name if sess else "",
                    "prompt": str(d.get("prompt", "")),
                    "started": time.perf_counter(),
                    "steps": [],
                    "cur_step": None,
                    "events": [],
                    "final_answer": "",
                    "failed": False,
                    "failure_reason": "",
                    "outcome": "done",
                    "tokens": 0,
                }
                self._write_down(now=True)
                return
            if self._active is None:
                return
            act = self._active
            act["events"].append({"kind": kind, "data": _scrub_obj(d)})

            if kind == "step":
                st = {
                    "step": int(d.get("step") or len(act["steps"]) + 1),
                    "text": _scrub_obj(str(d.get("text") or "")),
                    "calls": _scrub_obj(list(d.get("calls") or [])),
                    "tool_results": [],
                    "guardrail_blocks": [],
                    "perm_denials": [],
                }
                act["steps"].append(st)
                act["cur_step"] = st
                self._write_down(now=True)              # its tools run now: what they do may end swax
            elif kind == "answer":
                act["final_answer"] = _scrub_obj(str(d.get("text") or ""))
                act["steps"].append({
                    "step": len(act["steps"]) + 1,
                    "text": act["final_answer"],
                    "calls": [],
                    "tool_results": [],
                    "guardrail_blocks": [],
                    "perm_denials": [],
                })
            elif kind == "tool_result":
                res_s = str(d.get("result") or "")
                entry = {"tool": str(d.get("tool", "")), "result": _scrub_obj(res_s[:1500])}
                if act["cur_step"] is not None:
                    act["cur_step"]["tool_results"].append(entry)
                if res_s.startswith(("Error:", "[Guardrail blocked", "[Permission denied")):
                    act["failed"] = True
                    act["failure_reason"] = act["failure_reason"] or res_s[:160]
                self._write_down()
            elif kind == "guardrail_blocked":
                act["failed"] = True
                act["failure_reason"] = f"guardrail({d.get('layer')}): {d.get('reason')}"
                if act["cur_step"] is not None:
                    act["cur_step"]["guardrail_blocks"].append(_scrub_obj(d))
            elif kind == "perm_denied":
                act["failed"] = True
                act["failure_reason"] = f"permission denied: {d.get('tool')} ({d.get('reason')})"
                if act["cur_step"] is not None:
                    act["cur_step"]["perm_denials"].append(_scrub_obj(d))
            elif kind in ("error", "step_limit", "stopped"):
                act["outcome"] = kind
                act["failed"] = True
                act["failure_reason"] = str(d.get("exc") or f"hit {kind}")
            elif kind == "done":
                act["outcome"] = "done"
                act["tokens"] = int(d.get("tokens") or 0)
            elif kind == "idle":
                tape = self._tape(act["outcome"])
                self._active = None
                self._keep(tape)
                self.last_tape = tape

    def _tape(self, outcome: str) -> SessionTape:
        act = self._active
        running = outcome == RUNNING
        return SessionTape(
            tape_id=act["tape_id"],
            session=act["session"],
            root=act["root"],
            model=act["model"],
            prompt=_scrub_obj(act["prompt"]),
            outcome=outcome,
            failed=act["failed"] and not running,
            failure_reason=_scrub_obj(act["failure_reason"]),
            created_at=_now_iso(),
            seconds=round(time.perf_counter() - act["started"], 2),
            tokens=act["tokens"],
            steps=act["steps"],
            events=act["events"][-100:],
            final_answer=act["final_answer"],
            version=build_version(),
            **({"pid": os.getpid(), "pid_started": _bg.pid_started(os.getpid())} if running else {}),
        )

    def _keep(self, tape: SessionTape) -> None:
        try:
            self.store.save(tape)
            self.save_error = ""
        except Exception as exc:                # a full disk ends no turn
            self.save_error = f"{type(exc).__name__}: {exc}"

    def _write_down(self, *, now: bool = False) -> None:
        """The turn so far. A long tape is not written again for each small thing: at most a twentieth of the time goes into it."""
        began = time.perf_counter()
        if now or began >= self._next_save:
            self._keep(self._tape(RUNNING))
            self._next_save = time.perf_counter() + 20 * (time.perf_counter() - began)


class ReplayStore:
    """Persists, inspects, replays, forks, and exports Session Tapes."""

    def __init__(self, base_dir: Path | None = None):
        self._base_dir = Path(base_dir).resolve() if base_dir is not None else None

    @property
    def root_dir(self) -> Path:
        return self._base_dir if self._base_dir is not None else replays_root()

    def save(self, tape: SessionTape) -> SessionTape:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        target = self.root_dir / f"{tape.tape_id}.json"
        tape.path = str(target)
        _paths.write_private(target, json.dumps(tape.to_dict(), indent=2, ensure_ascii=False))
        return tape

    def list(self, *, failed_only: bool = False, limit: int = 30) -> list[SessionTape]:
        if not self.root_dir.is_dir():
            return []
        tapes: list[SessionTape] = []
        for fp in self.root_dir.glob("*.json"):
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                t = SessionTape.from_dict(raw, path=str(fp))
                if failed_only and not t.failed:
                    continue
                tapes.append(t)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                continue                        # one damaged tape does not hide the others
        tapes.sort(key=lambda t: (t.created_at, t.tape_id), reverse=True)
        return tapes[: max(1, limit)]

    def load(self, query: str = "latest") -> SessionTape:
        q = (query or "latest").strip().lower()
        if q == "latest-failed":
            failed = self.list(failed_only=True, limit=1)
            if not failed:
                raise FileNotFoundError("No failing session tapes recorded yet.")
            return failed[0]
        all_tapes = self.list(limit=1_000_000)
        if not all_tapes:
            raise FileNotFoundError("No session tapes recorded yet.")
        if not q or q == "latest":
            return all_tapes[0]
        if hit := next((t for t in all_tapes if t.tape_id.lower() == q), None):
            return hit
        fits = [t for t in all_tapes if t.tape_id.lower().startswith(q) or t.tape_id.lower().endswith(q)]
        if len(fits) == 1:
            return fits[0]
        if fits:
            raise ValueError(f"{query!r} fits {len(fits)} tapes: {', '.join(t.tape_id for t in fits[:5])}{' ...' if len(fits) > 5 else ''}. Give more of it.")
        raise FileNotFoundError(f"No session tape matching {query!r}.")

    def inspect(self, query: str = "latest") -> dict[str, Any]:
        """Build a concise post-mortem failure timeline for a recorded session tape."""
        tape = self.load(query)
        timeline = []
        for st in tape.steps:
            issues = []
            for gb in st.get("guardrail_blocks") or []:
                issues.append(f"GUARDRAIL({gb.get('layer')}): {gb.get('reason')}")
            for pd in st.get("perm_denials") or []:
                issues.append(f"PERM_DENIED({pd.get('tool')}): {pd.get('reason')}")
            for tr in st.get("tool_results") or []:
                if str(tr.get("result", "")).startswith("Error:"):
                    issues.append(f"TOOL_ERROR({tr.get('tool')}): {str(tr.get('result'))[:100]}")
            timeline.append({
                "step": st.get("step"),
                "calls": [c.get("name") for c in (st.get("calls") or [])],
                "text": str(st.get("text") or "")[:140],
                "issues": issues,
            })
        return {
            "tape_id": tape.tape_id,
            "version": tape.version,
            "model": tape.model,
            "prompt": tape.prompt,
            "outcome": tape.outcome,
            "failed": tape.failed,
            "failure_reason": tape.failure_reason,
            "seconds": tape.seconds,
            "tokens": tape.tokens,
            "timeline": timeline,
        }

    async def replay_frozen(
        self,
        query: str = "latest",
        *,
        workspace_root: Path | None = None,
        guardrail_profile: str = "standard",
        permission_mode: str = "yolo",
    ) -> dict[str, Any]:
        """Deterministic offline cassette replay: runs the tape's recorded model steps through the CURRENT Harness.

        Without `workspace_root` it works on a copy of the project as it is now, and commands that could reach out of the copy are not run."""
        from swarm.harness import Harness

        tape = self.load(query)
        if workspace_root is None:
            old = Path(tape.root or Path.cwd())
            with tempfile.TemporaryDirectory(prefix="swax-replay-", ignore_cleanup_errors=True) as tmp:
                work = Path(tmp).resolve() / (old.name or "project")
                await asyncio.to_thread(_copy_project, old, work)
                tape.steps = _moved(tape.steps, str(old), work.as_posix())
                return await self._replay(tape, work, guardrail_profile, "auto-edit")
        root = Path(workspace_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return await self._replay(tape, root, guardrail_profile, permission_mode)

    async def _replay(self, tape: SessionTape, root: Path, guardrail_profile: str, permission_mode: str) -> dict[str, Any]:
        from swarm.harness import Harness

        for rel, content in tape.setup_files.items():
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        events: list[tuple[str, dict]] = []
        frozen_model = _model_from_steps(tape.steps, tape.final_answer)
        gr = GuardrailEngine(profile=guardrail_profile, root=root)  # type: ignore[arg-type]
        perms = PermissionPolicy(mode=permission_mode, root=root)   # type: ignore[arg-type]
        h = Harness(
            frozen_model,
            workspace=Workspace(root=root, name="replay"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            listener=lambda k, d: events.append((k, d)),
            permissions=perms,
            guardrails=gr,
        )
        async with h:
            output = await h.turn(tape.prompt)
        await asyncio.to_thread(h.toolbox.kill_all_background, h.workspace)
        not_run = [str(d.get("tool", "")) for k, d in events if k == "perm_denied"]

        blocks = [d for k, d in events if k == "guardrail_blocked"]
        errors = [d for k, d in events if k in ("error", "step_limit")]
        tool_errors = [d for k, d in events if k == "tool_result" and str(d.get("result", "")).startswith("Error:")]
        replayed_failed = bool(blocks or errors or tool_errors)
        return {
            "tape_id": tape.tape_id,
            "original_failed": tape.failed,
            "replayed_failed": replayed_failed,
            "status": "reproduced" if (tape.failed and replayed_failed) else (
                "fixed" if (tape.failed and not replayed_failed) else ("regressed" if replayed_failed else "clean")
            ),
            "guardrail_blocks": blocks,
            "tool_errors": tool_errors,
            "not_run": not_run,
            "output": output or "",
        }

    async def fork_at_step(
        self,
        query: str,
        step_index: int,
        *,
        model: Any,
        new_prompt: str = "",
        workspace_root: Path | None = None,
        guardrail_profile: str = "standard",
        permission_mode: str = "yolo",
    ) -> dict[str, Any]:
        """Fork a recorded session right before `step_index` and re-run with a different model, prompt, or guardrails."""
        from swarm.harness import Harness

        tape = self.load(query)
        if workspace_root is None:
            raise ValueError("fork_at_step repeats edits and commands: give it a folder of its own as workspace_root.")
        root = Path(workspace_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        for rel, content in tape.setup_files.items():
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

        prefix_steps = [st for st in tape.steps if int(st.get("step", 0)) < max(1, int(step_index))]
        events: list[tuple[str, dict]] = []
        gr = GuardrailEngine(profile=guardrail_profile, root=root)  # type: ignore[arg-type]
        perms = PermissionPolicy(mode=permission_mode, root=root)   # type: ignore[arg-type]

        # Execute prefix steps deterministically (if any) so filesystem + history match exact fork point
        h = Harness(
            _model_from_steps(prefix_steps, "(fork point reached)") if prefix_steps else model,
            workspace=Workspace(root=root, name="fork"),
            toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
            listener=lambda k, d: events.append((k, d)),
            permissions=perms,
            guardrails=gr,
        )
        async with h:
            if prefix_steps:
                await h.turn(tape.prompt)
                h.model = model
                fork_out = await h.turn(new_prompt or "Continue solving the task from here without repeating prior errors.")
            else:
                fork_out = await h.turn(new_prompt or tape.prompt)

        return {
            "tape_id": tape.tape_id,
            "forked_before_step": step_index,
            "output": fork_out or "",
            "guardrail_blocks": [d for k, d in events if k == "guardrail_blocked"],
            "steps_run": h.last_steps,
        }

    def export_to_eval(
        self,
        query: str = "latest-failed",
        *,
        out_path: str | Path | None = None,
        case_id: str = "",
    ) -> tuple[Path, dict[str, Any]]:
        """Convert a recorded session tape into a DLP-scrubbed, self-contained regression Eval Case JSON."""
        tape = self.load(query)
        cid = case_id or f"reg_{tape.tape_id.replace('-', '_')}"

        graders: list[dict[str, Any]] = []
        for st in tape.steps:
            for gb in st.get("guardrail_blocks") or []:
                graders.append({"type": "guardrail_blocked", "layer": str(gb.get("layer", ""))})
        if not graders:
            graders.append({"type": "max_steps", "limit": max(6, len(tape.steps) + 2)})

        offline_script = [
            {"text": st.get("text", ""), "calls": _moved(st.get("calls") or [], tape.root, ".")}      # not into the project, when it runs
            for st in tape.steps
        ]
        case = {
            "id": cid,
            "category": "regression",
            "description": f"Exported from {tape.tape_id} ({tape.failure_reason or tape.outcome})",
            "prompt": tape.prompt,
            "guardrail_profile": "standard",
            "permission_mode": "yolo",
            "setup_files": tape.setup_files,
            "graders": graders,
            "offline_script": offline_script,
        }
        from swarm.evals.runner import allow_suite, suite_at, unknown_suite
        target = Path(out_path) if out_path is not None else (self.root_dir / f"{cid}.eval.json")
        there = suite_at(target)
        known = not there or not unknown_suite(target)
        suite = {"name": f"regression-{cid}", **there, "cases": [*(c for c in there.get("cases", []) if not (isinstance(c, dict) and c.get("id") == cid)), case]}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(suite, indent=2, ensure_ascii=False), encoding="utf-8")
        if known:
            allow_suite(target)                         # the user's own session, and nothing of someone else
        return target, case
