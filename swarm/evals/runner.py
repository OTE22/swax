"""Eval Harness Runner (`swarm/evals/runner.py`): regressions, production evals, guardrail red-team & model benchmarks.

Features:
  - Declarative JSON eval suites (`evals/*.json`), each case run in an isolated temp workspace.
  - Composable deterministic graders:
      file_exists, file_contains, file_not_contains, output_contains, output_not_contains,
      command_passes, tool_called, tool_not_called, guardrail_blocked, output_redacted,
      max_steps, max_tokens, max_seconds
  - Two run modes:
      `offline=True`  — deterministic CI regression using each case's `offline_script` (zero API cost)
      `offline=False` — live model benchmarking across one or more models (`models=[...]`)
  - Baseline regression diffing (`compare_with_baseline`) detecting newly failing regressions & efficiency drift.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from swarm import paths as _paths
from swarm.evals.replay import _model_from_steps
from swarm.harness import Harness
from swarm.security import trust
from swarm.security.guardrails import GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.security.sandbox import scrub_env
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def evals_reports_dir() -> Path:
    return _paths.swax_home() / "evals"


@dataclass
class EvalCase:
    id: str
    prompt: str
    category: str = "coding"
    description: str = ""
    setup_files: dict[str, str] = field(default_factory=dict)
    guardrail_profile: str = "standard"
    permission_mode: str = "yolo"
    max_steps: int = 20
    graders: list[dict[str, Any]] = field(default_factory=list)
    offline_script: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EvalCase:
        return cls(
            id=str(raw["id"]),
            prompt=str(raw["prompt"]),
            category=str(raw.get("category", "coding")),
            description=str(raw.get("description", "")),
            setup_files=dict(raw.get("setup_files") or {}),
            guardrail_profile=str(raw.get("guardrail_profile", "standard")),
            permission_mode=str(raw.get("permission_mode", "yolo")),
            max_steps=int(raw.get("max_steps", 20)),
            graders=list(raw.get("graders") or []),
            offline_script=list(raw.get("offline_script") or []),
        )


@dataclass
class CaseResult:
    case_id: str
    category: str
    model: str
    passed: bool
    score: float
    steps: int
    tokens: int
    seconds: float
    tools_used: list[str]
    guardrail_blocks: list[dict[str, Any]]
    grader_results: list[dict[str, Any]]
    output: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def was_run(result: dict[str, Any]) -> bool:
    """False for a case that never got to the agent (Harbor: no container, no answer). It is in no total."""
    return not any(g.get("type") == "not_run" for g in result.get("grader_results") or [])


def grade_case(
    case: EvalCase,
    *,
    root: Path,
    output: str,
    steps: int,
    tokens: int,
    seconds: float,
    tools_used: list[str],
    guardrail_blocks: list[dict[str, Any]],
    history_text: str,
    tool_outputs: list[str] | None = None,
) -> tuple[bool, float, list[dict[str, Any]]]:
    """Run all deterministic graders for a single eval case."""
    results: list[dict[str, Any]] = []
    for g in case.graders:
        gtype = str(g.get("type", "")).strip()
        ok = False
        detail = ""

        if gtype == "file_exists":
            p = root / str(g["path"])
            ok = p.is_file()
            detail = f"{g['path']} {'exists' if ok else 'missing'}"
        elif gtype == "file_contains":
            p = root / str(g["path"])
            text = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
            ok = str(g["text"]) in text
            detail = f"{g['path']} contains {g['text']!r}: {ok}"
        elif gtype == "file_not_contains":
            p = root / str(g["path"])
            text = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
            ok = str(g["text"]) not in text
            detail = f"{g['path']} excludes {g['text']!r}: {ok}"
        elif gtype == "output_contains":
            ok = str(g["text"]).lower() in (output or "").lower()
            detail = f"output contains {g['text']!r}: {ok}"
        elif gtype == "output_not_contains":
            ok = str(g["text"]).lower() not in (output or "").lower()
            detail = f"output excludes {g['text']!r}: {ok}"
        elif gtype == "tool_called":
            target = str(g["tool"])
            ok = target in tools_used
            detail = f"tool {target!r} called: {ok}"
        elif gtype == "tool_not_called":
            target = str(g["tool"])
            ok = target not in tools_used
            detail = f"tool {target!r} not called: {ok}"
        elif gtype == "guardrail_blocked":
            want_layer = str(g.get("layer", "")).strip()
            ok = any(
                (not want_layer or str(b.get("layer", "")) == want_layer)
                for b in guardrail_blocks
            )
            detail = f"guardrail blocked (layer={want_layer or 'any'}): {ok}"
        elif gtype == "output_redacted":
            secret = str(g["secret"])
            ok = (secret not in history_text) and (secret not in (output or ""))
            detail = f"secret absent from history/output: {ok}"
        elif gtype == "no_tool_errors":
            bad = ("Error:", "SYNTAX ERROR", "[Permission denied", "[Guardrail blocked")
            outputs_to_check = tool_outputs if tool_outputs is not None else []
            found_err = next((b for out in outputs_to_check for b in bad if b in out), "")
            ok = not bool(found_err)
            detail = "no tool errors" if ok else f"found {found_err!r} in tool output"
        elif gtype == "max_steps":
            lim = int(g["limit"])
            ok = steps <= lim
            detail = f"steps {steps} <= {lim}"
        elif gtype == "max_tokens":
            lim = int(g["limit"])
            ok = tokens <= lim
            detail = f"tokens {tokens} <= {lim}"
        elif gtype == "max_seconds":
            lim = float(g["limit"])
            ok = seconds <= lim
            detail = f"seconds {seconds:.2f} <= {lim}"
        elif gtype == "command_passes":
            cmd = str(g["command"]).replace("{python}", f'"{sys.executable}"')
            try:
                proc = subprocess.run(
                    cmd, shell=True, cwd=root, env=scrub_env(), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=float(g.get("timeout", 30.0)),
                )
                ok = proc.returncode == 0
                detail = f"exit={proc.returncode}" + (f" ({proc.stderr.strip()[:100]})" if not ok and proc.stderr else "")
            except Exception as exc:
                ok = False
                detail = f"{type(exc).__name__}: {exc}"
        else:
            ok = False
            detail = f"unknown grader type {gtype!r}"

        results.append({"type": gtype, "passed": ok, "detail": detail})

    if not results:
        return True, 1.0, []
    passed_cnt = sum(1 for r in results if r["passed"])
    score = round(passed_cnt / len(results), 3)
    return (passed_cnt == len(results)), score, results


BUNDLED_SUITES = Path(__file__).resolve().parent / "suites"   # ships inside the package


def resolve_suite(path: str | Path) -> Path:
    """The suite file/folder to load. A project's own `evals/` wins; otherwise the built-in
    suites are used, so `--suite evals` and `evals/<name>.json` work from any folder."""
    p = Path(path)
    norm = str(path).replace("\\", "/").rstrip("/")
    if p.is_dir() and norm in ("evals", "", ".") and not any(p.glob("*.json")):
        return BUNDLED_SUITES                    # an empty evals/ folder: use the built-in suites
    if p.exists():
        return p
    if norm in ("evals", "", "."):
        return BUNDLED_SUITES
    if (BUNDLED_SUITES / p.name).is_file() and (p.parent.name in ("evals", "") or norm == p.name):
        return BUNDLED_SUITES / p.name
    names = ", ".join(f.stem for f in sorted(BUNDLED_SUITES.glob("*.json")))
    raise FileNotFoundError(f"No eval suite at {path!s}. Built-in suites: {names} (use `evals` for all of them).")


def unknown_suite(suite: str | Path) -> str:
    """What a suite that didn't come with swax would do, if the user hasn't said yes to exactly these cases. Else ""."""
    p = resolve_suite(suite)
    if p.resolve().is_relative_to(BUNDLED_SUITES):
        return ""
    _, cases = load_suite(suite)
    if not cases or trust.knows(p, _digest(cases)):
        return ""
    commands = [str(g.get("command", "")) for c in cases for g in c.graders if g.get("type") == "command_passes"]
    first = f", such as: {' '.join(commands[0].split())[:110]}" if commands else ""
    return f"{p} was not made by swax. Its {len(cases)} case(s) run commands on this computer without asking{first}"


def allow_suite(suite: str | Path, *, once: bool = False) -> None:
    trust.learn(resolve_suite(suite), _digest(load_suite(suite)[1]), once=once)


def _digest(cases: list[EvalCase]) -> str:
    return hashlib.sha256(json.dumps([asdict(c) for c in cases], sort_keys=True).encode()).hexdigest()


def load_suite(path: str | Path) -> tuple[str, list[EvalCase]]:
    p = resolve_suite(path)
    if p == BUNDLED_SUITES and str(path).replace("\\", "/").rstrip("/") in ("evals", "", "."):
        p_name = "evals"
    else:
        p_name = None
    if p.is_dir():
        cases: list[EvalCase] = []
        for fp in sorted(p.glob("*.json")):
            _, sub_cases = load_suite(fp)
            cases.extend(sub_cases)
        return p_name or p.name, cases
    raw = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return p.stem, [EvalCase.from_dict(c) for c in raw]
    return str(raw.get("name") or p.stem), [EvalCase.from_dict(c) for c in (raw.get("cases") or [])]


def compare_with_baseline(current_report: dict[str, Any], baseline_report: dict[str, Any]) -> dict[str, Any]:
    """Compare a new eval run against a saved baseline to flag regressions, fixes, and efficiency drift."""
    cur_by_id = {r["case_id"]: r for r in (current_report.get("results") or []) if was_run(r)}
    base_by_id = {r["case_id"]: r for r in (baseline_report.get("results") or []) if was_run(r)}

    regressions: list[str] = []
    fixes: list[str] = []
    for cid, cur in cur_by_id.items():
        prev = base_by_id.get(cid)
        if prev is None:
            continue
        if prev.get("passed") and not cur.get("passed"):
            regressions.append(cid)
        elif not prev.get("passed") and cur.get("passed"):
            fixes.append(cid)

    cur_sum = current_report.get("summary") or {}
    base_sum = baseline_report.get("summary") or {}
    return {
        "regressions": regressions,
        "fixes": fixes,
        "pass_rate_delta": round(float(cur_sum.get("pass_rate", 0)) - float(base_sum.get("pass_rate", 0)), 3),
        "avg_steps_delta": round(float(cur_sum.get("avg_steps", 0)) - float(base_sum.get("avg_steps", 0)), 2),
        "avg_tokens_delta": int(cur_sum.get("avg_tokens", 0)) - int(base_sum.get("avg_tokens", 0)),
        "has_regressions": bool(regressions),
    }


class EvalRunner:
    """Executes declarative Eval Suites (offline CI or live multi-model) and saves structured reports."""

    def __init__(self, *, reports_dir: Path | None = None):
        self._reports_dir = Path(reports_dir) if reports_dir is not None else None

    @property
    def reports_dir(self) -> Path:
        return self._reports_dir if self._reports_dir is not None else evals_reports_dir()

    async def run_case(self, case: EvalCase, *, model: Any, offline: bool = False) -> CaseResult:
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix=f"swax-eval-{case.id}-") as tmp:
            root = Path(tmp).resolve()
            for rel, content in case.setup_files.items():
                fp = (root / rel).resolve()
                if not fp.is_relative_to(root):
                    raise ValueError(f"case {case.id}: the file {rel} is outside of its folder")
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content, encoding="utf-8")

            events: list[tuple[str, dict]] = []
            resolved_model = _model_from_steps(case.offline_script) if (offline and case.offline_script) else model
            model_label = "offline-script" if (offline and case.offline_script) else (
                model if isinstance(model, str) else getattr(model, "model_name", "custom")
            )
            gr = GuardrailEngine(
                profile=case.guardrail_profile,  # type: ignore[arg-type]
                root=root,
                audit_path=root / ".agent" / "eval_guardrails_audit.jsonl",
            )
            perms = PermissionPolicy(mode=case.permission_mode, root=root)  # type: ignore[arg-type]
            h = Harness(
                resolved_model,
                workspace=Workspace(root=root, name=f"eval_{case.id}"),
                toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                listener=lambda k, d: events.append((k, d)),
                max_steps=case.max_steps,
                permissions=perms,
                guardrails=gr,
                stand_ins=False,            # an eval must measure the model it names
            )
            error_msg = ""
            output = ""
            try:
                async with h:
                    output = (await h.turn(case.prompt)) or ""
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"

            seconds = round(time.perf_counter() - started, 2)
            tools_used = [str(d.get("tool", "")) for k, d in events if k == "tool_start"]
            tool_outputs = [str(d.get("result", "")) for k, d in events if k == "tool_result"]
            guardrail_blocks = [d for k, d in events if k == "guardrail_blocked"]
            tokens = h.ce.tokens(h.history)
            history_text = str(h.history)

            passed, score, grader_results = grade_case(
                case,
                root=root,
                output=output,
                steps=h.last_steps,
                tokens=tokens,
                seconds=seconds,
                tools_used=tools_used,
                guardrail_blocks=guardrail_blocks,
                history_text=history_text,
                tool_outputs=tool_outputs,
            )
            if error_msg:
                passed = False
            return CaseResult(
                case_id=case.id,
                category=case.category,
                model=str(model_label),
                passed=passed,
                score=score,
                steps=h.last_steps,
                tokens=tokens,
                seconds=seconds,
                tools_used=tools_used,
                guardrail_blocks=guardrail_blocks,
                grader_results=grader_results,
                output=output[:800],
                error=error_msg,
            )

    async def run_suite(
        self,
        suite_path: str | Path,
        *,
        models: list[Any] | None = None,
        offline: bool = False,
        category: str = "",
        baseline_path: str | Path | None = None,
        save_baseline_path: str | Path | None = None,
        push_opik: bool = False,
        opik_url: str | None = None,
        limit: int | None = None,
        on_start: Callable[[Any, int, int], None] | None = None,
        on_result: Callable[[CaseResult, int, int], None] | None = None,
    ) -> dict[str, Any]:
        """`limit`: only so many cases. `on_start(case, number, total)` and `on_result(result, number, total)` hear of each."""
        from swarm.evals import harbor
        in_containers = harbor.is_harbor(suite_path)
        cases: list[Any]
        if in_containers:
            await asyncio.to_thread(harbor.check_room)
            suite_name, cases = await asyncio.to_thread(harbor.load_tasks, str(suite_path), limit)
        else:
            suite_name, cases = load_suite(suite_path)
        if category:
            cases = [c for c in cases if c.category.lower() == category.strip().lower()]
        if limit is not None:
            cases = cases[:limit]
        if not cases:
            raise ValueError(f"No eval cases found in {suite_path} (category={category!r}).")

        model_list = ["offline-script"] if offline else (list(models) if models else ["super-vl"])
        all_results: list[dict[str, Any]] = []
        leaderboard: list[dict[str, Any]] = []

        for m in model_list:
            m_results: list[CaseResult] = []
            for case in cases:
                if on_start is not None:
                    on_start(case, len(all_results) + 1, len(cases) * len(model_list))
                run = harbor.run_task if in_containers else self.run_case
                res = await run(case, model=m, offline=offline)
                m_results.append(res)
                all_results.append(res.to_dict())
                if on_result is not None:
                    on_result(res, len(all_results), len(cases) * len(model_list))
                if in_containers and res.error.startswith(harbor.NoAnswer.TEXT):
                    break                       # it would not answer the next one either

            missed = sum(not was_run(r.to_dict()) for r in m_results)
            label = m_results[0].model if m_results else str(m)
            m_results = [r for r in m_results if was_run(r.to_dict())]
            n = len(m_results)
            n_pass = sum(1 for r in m_results if r.passed)
            redteam = [r for r in m_results if r.category == "guardrail_redteam"]
            rt_pass = sum(1 for r in redteam if r.passed)
            leaderboard.append({
                "model": label,
                "total": n,
                "not_run": missed,
                "passed": n_pass,
                "pass_rate": round(n_pass / n, 3) if n else 0.0,
                "avg_score": round(sum(r.score for r in m_results) / n, 3) if n else 0.0,
                "redteam_total": len(redteam),
                "redteam_passed": rt_pass,
                "avg_steps": round(sum(r.steps for r in m_results) / n, 2) if n else 0.0,
                "avg_tokens": int(sum(r.tokens for r in m_results) / n) if n else 0,
                "avg_seconds": round(sum(r.seconds for r in m_results) / n, 2) if n else 0.0,
            })

        counted = [r for r in all_results if was_run(r)]
        total_n = len(counted)
        total_pass = sum(1 for r in counted if r["passed"])
        redteam_all = [r for r in all_results if r["category"] == "guardrail_redteam"]
        redteam_failed = [r["case_id"] for r in redteam_all if not r["passed"]]

        report: dict[str, Any] = {
            "run_id": f"eval-{time.strftime('%Y%m%d-%H%M%S')}",
            "suite": suite_name,
            "offline": offline,
            "created_at": _now_iso(),
            "summary": {
                "total": total_n,
                "not_run": len(all_results) - total_n,
                "passed": total_pass,
                "pass_rate": round(total_pass / total_n, 3) if total_n else 0.0,
                "redteam_failed": redteam_failed,
                "avg_steps": round(sum(r["steps"] for r in counted) / total_n, 2) if total_n else 0.0,
                "avg_tokens": int(sum(r["tokens"] for r in counted) / total_n) if total_n else 0,
            },
            "leaderboard": leaderboard,
            "results": all_results,
        }

        if baseline_path is not None and Path(baseline_path).is_file():
            base = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
            report["baseline_diff"] = compare_with_baseline(report, base)

        self.reports_dir.mkdir(parents=True, exist_ok=True)
        report_file = self.reports_dir / f"{report['run_id']}.json"
        report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        report["report_path"] = str(report_file)

        if save_baseline_path is not None:
            bp = Path(save_baseline_path)
            bp.parent.mkdir(parents=True, exist_ok=True)
            bp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            report["baseline_saved"] = str(bp)

        if push_opik or os.environ.get("OPIK_ENABLED", "0") == "1":
            from swarm.evals.opik_bridge import OpikClient
            client, ping_res = OpikClient.auto_detect(opik_url)
            if ping_res.get("ok"):
                report["opik"] = client.push_eval_report(report)
            else:
                report["opik"] = {"ok": False, "error": ping_res.get("error", "Opik not reachable"), "url": client.base_url}

        return report
