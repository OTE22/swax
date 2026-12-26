"""Flight Recorder, Deterministic Session Replay, Fork-at-Step & Trace-to-Eval (`swarm/evals/replay.py`).

Observes live sessions via `Hub.events`, records every turn/step/tool/guardrail event into a
DLP-scrubbed Session Tape (`~/.swax/replays/<tape-id>.json`), and lets developers:
  1. Inspect failing sessions step-by-step (`ReplayStore.inspect`)
  2. Re-run a session offline deterministically via frozen model steps (`ReplayStore.replay_frozen`)
  3. Fork right before a diverging step with a new model or guardrail profile (`ReplayStore.fork_at_step`)
  4. Export any real failure into a secret-scrubbed regression Eval Case (`ReplayStore.export_to_eval`)
"""

from __future__ import annotations

import dataclasses
import json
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

from swarm import paths as _paths
from swarm.security.guardrails import DLPScanner, GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox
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


@dataclass
class RecordedStep:
    step: int
    text: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    guardrail_blocks: list[dict[str, Any]] = field(default_factory=list)
    perm_denials: list[dict[str, Any]] = field(default_factory=list)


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
            created_at=str(raw.get("created_at") or _now_iso()),
            seconds=float(raw.get("seconds", 0.0)),
            tokens=int(raw.get("tokens", 0)),
            steps=list(raw.get("steps") or []),
            events=list(raw.get("events") or []),
            final_answer=str(raw.get("final_answer", "")),
            setup_files=dict(raw.get("setup_files") or {}),
            path=path or str(raw.get("path", "")),
        )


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
                return
            if self._active is None:
                return
            act = self._active
            act["events"].append({"kind": kind, "data": _scrub_obj(d)})

            if kind == "step":
                st = {
                    "step": int(d.get("step") or len(act["steps"]) + 1),
                    "text": str(d.get("text") or ""),
                    "calls": _scrub_obj(list(d.get("calls") or [])),
                    "tool_results": [],
                    "guardrail_blocks": [],
                    "perm_denials": [],
                }
                act["steps"].append(st)
                act["cur_step"] = st
            elif kind == "answer":
                act["final_answer"] = str(d.get("text") or "")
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
                tape = SessionTape(
                    tape_id=act["tape_id"],
                    session=act["session"],
                    root=act["root"],
                    model=act["model"],
                    prompt=_scrub_obj(act["prompt"]),
                    outcome=act["outcome"],
                    failed=act["failed"],
                    failure_reason=_scrub_obj(act["failure_reason"]),
                    created_at=_now_iso(),
                    seconds=round(time.perf_counter() - act["started"], 2),
                    tokens=act["tokens"],
                    steps=act["steps"],
                    events=act["events"][-100:],
                    final_answer=_scrub_obj(act["final_answer"]),
                )
                self._active = None
                try:
                    self.last_tape = self.store.save(tape)
                    self.save_error = ""
                except Exception as exc:
                    self.last_tape = tape
                    self.save_error = f"{type(exc).__name__}: {exc}"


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
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(tape.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)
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
            except (OSError, ValueError, KeyError):
                continue
        tapes.sort(key=lambda t: (t.created_at, t.tape_id), reverse=True)
        return tapes[: max(1, limit)]

    def load(self, query: str = "latest") -> SessionTape:
        q = (query or "latest").strip().lower()
        if q == "latest-failed":
            failed = self.list(failed_only=True, limit=1)
            if not failed:
                raise FileNotFoundError("No failing session tapes recorded yet.")
            return failed[0]
        all_tapes = self.list(limit=200)
        if not all_tapes:
            raise FileNotFoundError("No session tapes recorded yet.")
        if not q or q == "latest":
            return all_tapes[0]
        for t in all_tapes:
            if t.tape_id.lower() == q or t.tape_id.lower().startswith(q) or t.tape_id.lower().endswith(q):
                return t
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
        """Deterministic offline cassette replay: runs the tape's recorded model steps through the CURRENT Harness."""
        from swarm.harness import Harness

        tape = self.load(query)
        root = Path(workspace_root).resolve() if workspace_root is not None else Path(tape.root or Path.cwd()).resolve()
        root.mkdir(parents=True, exist_ok=True)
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
        root = Path(workspace_root).resolve() if workspace_root is not None else Path(tape.root or Path.cwd()).resolve()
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
            {"text": st.get("text", ""), "calls": st.get("calls") or []}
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
        suite = {"name": f"regression-{cid}", "cases": [case]}
        target = Path(out_path) if out_path is not None else (self.root_dir / f"{cid}.eval.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(suite, indent=2, ensure_ascii=False), encoding="utf-8")
        from swarm.evals.runner import allow_suite
        allow_suite(target)                             # the user's own session
        return target, case
