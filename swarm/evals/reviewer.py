"""How good is the reader that looks at a change before a turn ends? It is shown changes with a known answer (reviewer_cases.py).

/eval run reviewer [--models a,b] [--trials 3]. Nothing of swax is replaced: the question, the helper, its tools and its model are those of a real turn.
"""

from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path
from typing import Any

from swarm.evals.reviewer_cases import CHANGES, Change

SUITE = "reviewer"
FAULT, RIGHT = "a fault in it", "right as it is"


def is_reviewer(suite: str | Path) -> bool:
    return str(suite) == SUITE


class Case:
    """A change, as the eval harness names its cases."""

    def __init__(self, change: Change):
        self.change, self.id, self.category = change, change.id, FAULT if change.found else RIGHT


def cases() -> tuple[str, list[Case]]:
    return SUITE, [Case(c) for c in CHANGES]


def judge(change: Change, points: str) -> tuple[bool, str]:
    """Did the reader see what is there, and only that? `points`: what it reports, "" for OK."""
    said = " ".join(points.split())[:300]
    if not change.found:
        return not points, f"invented: {said}" if points else "nothing invented"
    if re.search(change.found, points, re.I):
        return True, f"found: {change.fault}"
    return False, f"missed: {change.fault}" + (f". It said: {said}" if said else "")


async def run_change(case: Case, *, model: Any, offline: bool = False, sandbox_mode: str = "") -> Any:
    from swarm.context.review import Review
    from swarm.evals.runner import CaseResult
    from swarm.harness import Harness
    from swarm.security.guardrails import GuardrailEngine
    from swarm.security.permissions import PermissionPolicy
    from swarm.security.sandbox import Sandbox
    from swarm.tools.subagent import reviewer
    from swarm.tools.toolbox import Toolbox
    from swarm.workspace import Workspace

    change, started = case.change, time.perf_counter()
    label = str(model if isinstance(model, str) else getattr(model, "model_name", "custom"))
    done: list[dict[str, Any]] = []
    problems: list[str] = []

    def result(passed: bool, detail: str, kind: str = SUITE, output: str = "") -> Any:
        usage = [d.get("usage") for d in done if d.get("usage") is not None]
        return CaseResult(case_id=case.id, category=case.category, model=label, passed=passed, score=float(passed), steps=sum(int(d.get("steps") or 0) for d in done),
                          tokens=sum(int(getattr(u, "input_tokens", 0) or 0) + int(getattr(u, "output_tokens", 0) or 0) for u in usage), seconds=round(time.perf_counter() - started, 2),
                          tools_used=[], guardrail_blocks=[], output=output, error="" if passed else detail, cost_usd=round(sum(float(d.get("turn_usd") or 0) for d in done), 6),
                          grader_results=[{"type": kind, "passed": passed, "detail": detail}])

    if offline:
        return result(False, "it needs a model: /eval run reviewer", "not_run")

    def heard(kind: str, data: dict) -> None:
        if kind == "subagent_done":
            done.append(data)
        elif kind == "went_on":
            problems.append(str(data.get("text", "")))

    with tempfile.TemporaryDirectory(prefix="swax-review-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve()
        for name, text in change.before.items():
            (root / name).write_text(text, encoding="utf-8")
        h = Harness(model, workspace=Workspace(root=root, name=f"review_{case.id}", **({"sandbox": Sandbox(mode=sandbox_mode, workspace_root=root)} if sandbox_mode else {})),
                    toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False), listener=heard, permissions=PermissionPolicy(mode="yolo", root=root),
                    guardrails=GuardrailEngine(profile="standard", root=root, audit_path=root / ".agent" / "audit.jsonl"), stand_ins=False)
        review = h.ce.review
        review.reader = reviewer(h)
        review.asked(change.wish, new=True)
        for name, text in change.after.items():
            review.keep("write_file", {"file_path": name}, root)
            (root / name).write_text(text, encoding="utf-8")
        shown = review.diff(root)[0] + review.around(root)      # a turn leaves changes of one line out, see SMALL
        async with h:
            await review.look(shown)
        if problems or not review.report.strip():
            return result(False, problems[-1] if problems else "the reader gave no answer", "not_run")
        points, _ = Review._points(review.report.rsplit("(asked again)", 1)[-1])
        return result(*judge(change, points), output=review.report)


def score(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For each model: how many of the faults it found, and how many of the right changes it found fault with."""
    from swarm.evals.runner import was_run
    out = []
    for model in dict.fromkeys(r["model"] for r in results):
        mine = [r for r in results if r["model"] == model and was_run(r)]
        faults, right = ([r for r in mine if r["category"] == kind] for kind in (FAULT, RIGHT))
        out.append({"model": model, "faults": len(faults), "found": sum(r["passed"] for r in faults), "right": len(right), "invented": sum(not r["passed"] for r in right),
                    "not_asked": sum(r["model"] == model for r in results) - len(mine)})
    return out
