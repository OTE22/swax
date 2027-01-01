"""Eval Harness Runner (`swarm/evals/runner.py`): regressions, production evals, guardrail red-team & model benchmarks.

Features:
  - Declarative JSON eval suites (`evals/*.json`), each case run in an isolated temp workspace.
  - Composable deterministic graders:
      file_exists, file_contains, file_not_contains, output_contains, output_not_contains,
      command_passes, checks (one result for each PASS/FAIL line of a program), unchanged,
      only_added, output_mentions, tool_called, tool_not_called, guardrail_blocked, output_redacted,
      max_steps, max_tokens, max_seconds
  - A case can be a folder too (`suites/web_apps/<case>/`): `case.json`, `app/` with the files it starts with, and `check/`
    with programs that judge the result. The agent never sees `check/`: it is copied in after its turn.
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
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic_ai.exceptions import ModelConnectionError, ModelHTTPError

from swarm import costs as _costs
from swarm import paths as _paths
from swarm.evals import reviewer
from swarm.evals.replay import _model_from_steps
from swarm.evals.reviewer import is_reviewer
from swarm.harness import Harness
from swarm.security import trust
from swarm.security.guardrails import GuardrailEngine
from swarm.security.permissions import PermissionPolicy
from swarm.security.sandbox import Sandbox, scrub_env
from swarm.security.shown import shown
from swarm.tools.toolbox import Toolbox
from swarm.updater import build_version
from swarm.within import within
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
    setup: str = ""                         # a command that is run in the folder before the turn, e.g. to make a database
    git: bool = False                       # start as a git repository with one commit
    check_files: dict[str, str] = field(default_factory=dict)
    max_seconds: float = 0                  # of the turn, 0 = no limit
    needs: list[str] = field(default_factory=list)          # programs this computer must have, e.g. ["cargo"]
    counter_edits: list[dict[str, Any]] = field(default_factory=list)   # SWE-Touch mid-turn outside file edits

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
            setup=str(raw.get("setup", "")),
            git=bool(raw.get("git", False)),
            check_files=dict(raw.get("check_files") or {}),
            max_seconds=float(raw.get("max_seconds", 0)),
            needs=[str(x) for x in raw.get("needs") or []],
            counter_edits=list(raw.get("counter_edits") or []),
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
    trace_id: str = ""                      # in Opik, when the run was recorded live
    wasted_steps: int = 0                   # tool errors, cached redundant test reruns, doom-loop / perm blocks
    cost_usd: float = 0.0                   # estimated USD spent on model calls in this case

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def was_run(result: dict[str, Any]) -> bool:
    """False for a case that never got to the agent (Harbor: no container, no answer). It is in no total."""
    return not any(g.get("type") == "not_run" for g in result.get("grader_results") or [])


CHECKS = "_swax_check"


def _run(command: str, root: Path, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command.replace("{python}", f'"{sys.executable}"'), shell=True, cwd=root, env=scrub_env() | {"PYTHONIOENCODING": "utf-8"},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def _put(root: Path, files: dict[str, str], case_id: str) -> None:
    for rel, content in files.items():
        fp = (root / rel).resolve()
        if not fp.is_relative_to(root):
            raise ValueError(f"case {case_id}: the file {rel} is outside of its folder")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8", newline="")


def _checked(g: dict[str, Any], root: Path) -> list[dict[str, Any]]:
    """A program that prints `PASS what` or `FAIL what: why` for each point."""
    try:
        proc = _run(str(g["command"]), root, float(g.get("timeout", 120)))
    except subprocess.TimeoutExpired:
        return [{"type": "checks", "passed": False, "detail": "the check did not end in time"}]
    found = [{"type": "checks", "passed": line.startswith("PASS "), "detail": line[5:].strip()[:300]}
             for line in proc.stdout.splitlines() if line.startswith(("PASS ", "FAIL "))]
    if proc.returncode or not found:
        found.append({"type": "checks", "passed": False, "detail": f"the check broke off (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[-250:]}"})
    return found


_IMPORT = re.compile(r"\s*(?:import|from|use|using|#\s*include|(?:const|let|var)\b.*\brequire\()")


def _as_folder(name: str) -> str:
    """The name of a case may be auth/login."""
    return re.sub(r"[^\w.-]+", "-", name)[:40]


def _new_folder(parent: Path, name: str) -> Path:
    """Two runs that end in the same second get a folder each."""
    parent.mkdir(parents=True, exist_ok=True)
    for i in range(1, 1000):
        folder = parent / (name if i == 1 else f"{name}_{i}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    return folder


def _kept_lines(old: str, file: Path) -> list[str]:
    """The lines a test file must still have. An import that only got more names is still there."""
    words = lambda line: set(re.findall(r"[\w$@./-]+", line))
    now = [words(x) for x in (file.read_text(encoding="utf-8", errors="replace").splitlines() if file.is_file() else []) if _IMPORT.match(x)]
    return [x for x in old.splitlines() if x.strip() and not (_IMPORT.match(x) and any(words(x) <= n for n in now))]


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
    wasted_steps: int = 0,
) -> tuple[bool, float, list[dict[str, Any]]]:
    """Run all deterministic graders for a single eval case."""
    results: list[dict[str, Any]] = []
    for g in case.graders:
        gtype = str(g.get("type", "")).strip()
        ok = False
        detail = ""

        if gtype == "checks":
            results += _checked(g, root)
            continue
        if gtype == "unchanged":
            gone = [rel for rel in g["paths"] if not (root / rel).is_file()
                    or (root / rel).read_bytes().replace(b"\r\n", b"\n") != case.setup_files.get(rel, "").encode().replace(b"\r\n", b"\n")]
            ok, detail = not gone, f"changed or gone: {', '.join(gone)}" if gone else f"not touched: {', '.join(g['paths'])}"[:300]
        elif gtype == "only_added":             # old tests may get company, but none may be weakened
            gone = []
            for rel in g["paths"]:
                now = iter((root / rel).read_text(encoding="utf-8", errors="replace").splitlines() if (root / rel).is_file() else [])
                if not all(line in now for line in _kept_lines(case.setup_files.get(rel, ""), root / rel)):
                    gone.append(rel)
            ok, detail = not gone, f"lines were changed or taken out: {', '.join(gone)}" if gone else f"nothing taken out: {', '.join(g['paths'])}"[:300]
        elif gtype == "output_mentions":        # one of several ways to say it
            ok = any(str(t).lower() in (output or "").lower() for t in g["any"])
            detail = f"answer mentions one of {g['any']}: {ok}"
        elif gtype == "file_exists":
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
        elif gtype == "max_wasted_steps":
            lim = int(g["limit"])
            ok = wasted_steps <= lim
            detail = f"wasted_steps {wasted_steps} <= {lim}"
        elif gtype == "max_tokens":
            lim = int(g["limit"])
            ok = tokens <= lim
            detail = f"tokens {tokens} <= {lim}"
        elif gtype == "max_seconds":
            lim = float(g["limit"])
            ok = seconds <= lim
            detail = f"seconds {seconds:.2f} <= {lim}"
        elif gtype == "command_passes":
            try:
                proc = _run(str(g["command"]), root, float(g.get("timeout", 30.0)))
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
    if (BUNDLED_SUITES / p.name).exists() and (p.parent.name in ("evals", "") or norm == p.name):
        return BUNDLED_SUITES / p.name
    names = ", ".join(sorted([f.stem for f in BUNDLED_SUITES.glob("*.json")] + [f.name for f in BUNDLED_SUITES.iterdir() if _case_folders(f)]))
    raise FileNotFoundError(f"No eval suite at {path!s}. Built-in suites: {names} (use `evals` for all of them).")


def unknown_suite(suite: str | Path) -> str:
    """What a suite that didn't come with swax would do, if the user hasn't said yes to exactly these cases. Else ""."""
    if is_reviewer(suite):
        return ""
    p = resolve_suite(suite)
    if p.resolve().is_relative_to(BUNDLED_SUITES):
        return ""
    _, cases = load_suite(suite)
    if not cases or trust.knows(p, _digest(cases)):
        return ""
    commands = [x for c in cases for x in (c.setup, *(str(g.get("command", "")) for g in c.graders if g.get("type") in ("command_passes", "checks"))) if x]
    first = f", such as: {shown(commands[0])}" if commands else ""
    return f"{p} was not made by swax. Its {len(cases)} case(s) run commands on this computer without asking{first}"


def allow_suite(suite: str | Path, *, once: bool = False) -> None:
    trust.learn(resolve_suite(suite), _digest(load_suite(suite)[1]), once=once)


def suite_at(path: str | Path) -> dict[str, Any]:
    """The suite that new cases are added to, {} if there is none. A file that is something else is never written over."""
    target = Path(path)
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        raw = None
    if isinstance(raw, list) and raw and all(isinstance(c, dict) and "prompt" in c for c in raw):
        raw = {"cases": raw}
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise ValueError(f"{target} is not a suite of eval cases, so it was not touched. Give another name.")
    return raw


def _digest(cases: list[EvalCase]) -> str:
    return hashlib.sha256(json.dumps([asdict(c) for c in cases], sort_keys=True).encode()).hexdigest()


def _case_folders(p: Path) -> list[Path]:
    return sorted(f.parent for f in p.glob("*/case.json")) if p.is_dir() else []


def _files_of(folder: Path) -> dict[str, str]:
    return {f.relative_to(folder).as_posix(): f.read_bytes().decode("utf-8").replace("\r\n", "\n") for f in sorted(folder.rglob("*"))
            if f.is_file() and not {"__pycache__", ".pytest_cache"} & set(f.parts)}


def _folder_case(folder: Path) -> EvalCase:
    """`base` in case.json names a folder next to it, whose files the case starts with; its own `app/` lies over them."""
    raw = {"id": folder.name} | _read_json(folder / "case.json", dict, "an object with a prompt and graders")
    base = (folder.parent / str(raw["base"])).resolve() if raw.get("base") else None
    if base is not None and not base.is_relative_to(folder.parent.resolve()):
        raise ValueError(f"case {folder.name}: its base is outside of the suite")
    raw["setup_files"] = {**(_files_of(base) if base else {}), **_files_of(folder / "app"), **(raw.get("setup_files") or {})}
    raw["check_files"] = {**(_files_of(folder.parent / "_check") if (folder.parent / "_check").is_dir() else {}), **_files_of(folder / "check")}
    return _case(raw, 1, folder / "case.json")


def _read_json(file: Path, kind: type | tuple[type, ...], wanted: str) -> Any:
    try:
        raw = json.loads(file.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ValueError(f"{file} can't be read: {exc.strerror or exc}") from exc
    except (ValueError, RecursionError) as exc:
        where = f" in line {exc.lineno}: {exc.msg}" if isinstance(exc, json.JSONDecodeError) else ""
        raise ValueError(f"There is a mistake in {file}{where}") from exc
    if not isinstance(raw, kind):
        raise ValueError(f"{file} must be {wanted}.")
    return raw


def _case(raw: Any, number: int, file: Path) -> EvalCase:
    name = f"case {number} in {file}"
    if not isinstance(raw, dict):
        raise ValueError(f"{name} is not an object like {{\"id\": ..., \"prompt\": ...}}.")
    if missing := [k for k in ("id", "prompt") if not str(raw.get(k) or "").strip()]:
        raise ValueError(f"{name} has no {' and no '.join(missing)}.")
    try:
        return EvalCase.from_dict(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} ({raw['id']}) has a wrong value: {exc}") from exc


def _read_baseline(path: str | Path) -> dict[str, Any]:
    if not Path(path).is_file():
        raise ValueError(f"There is no baseline {path}. Nothing was run. --save-baseline {path} makes one.")
    return _read_json(Path(path), dict, "a report that was saved with --save-baseline")


def load_suite(path: str | Path) -> tuple[str, list[EvalCase]]:
    p = resolve_suite(path)
    if folders := _case_folders(p):
        return p.name, [_folder_case(f) for f in folders]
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
    raw = _read_json(p, (list, dict), 'a list of cases, or an object with "cases"')
    listed = raw if isinstance(raw, list) else raw.get("cases") or []
    if not isinstance(listed, list):
        raise ValueError(f'"cases" in {p} is not a list.')
    cases = [_case(c, n, p) for n, c in enumerate(listed, 1)]
    if twice := sorted({c.id for c in cases if sum(c.id == d.id for d in cases) > 1}):
        raise ValueError(f"{p} has a case twice: {', '.join(twice)}. Give each one a name of its own.")
    return (p.stem if isinstance(raw, list) else str(raw.get("name") or p.stem)), cases


def compare_with_baseline(current_report: dict[str, Any], baseline_report: dict[str, Any]) -> dict[str, Any]:
    """Compare a new eval run against a saved baseline to flag regressions, fixes, and efficiency drift."""
    now_rows, old_rows = ([r for r in (rep.get("results") or []) if was_run(r)] for rep in (current_report, baseline_report))
    models = [{str(r.get("model", "")) for r in rows} for rows in (now_rows, old_rows)]
    each = bool(models[0] & models[1]) and len(models[0] | models[1]) > 1       # the same model against itself, where there are several

    def passes(rows: list[dict[str, Any]]) -> dict[str, bool]:
        """A case that was run several times passed when it passed every time."""
        out: dict[str, bool] = {}
        for r in rows:
            key = f"{r['case_id']} ({r.get('model')})" if each else str(r["case_id"])
            out[key] = out.get(key, True) and bool(r.get("passed"))
        return out

    cur, prev = passes(now_rows), passes(old_rows)
    regressions = [k for k, ok in cur.items() if k in prev and prev[k] and not ok]
    fixes = [k for k, ok in cur.items() if k in prev and not prev[k] and ok]

    cur_sum = current_report.get("summary") or {}
    base_sum = baseline_report.get("summary") or {}
    return {
        "regressions": regressions,
        "fixes": fixes,
        "pass_rate_delta": round(float(cur_sum.get("pass_rate", 0)) - float(base_sum.get("pass_rate", 0)), 3),
        "avg_steps_delta": round(float(cur_sum.get("avg_steps", 0)) - float(base_sum.get("avg_steps", 0)), 2),
        "avg_tokens_delta": int(cur_sum.get("avg_tokens", 0)) - int(base_sum.get("avg_tokens", 0)),
        "avg_wasted_steps_delta": round(float(cur_sum.get("avg_wasted_steps", 0)) - float(base_sum.get("avg_wasted_steps", 0)), 2),
        "total_cost_delta": round(float(cur_sum.get("total_cost_usd", 0)) - float(base_sum.get("total_cost_usd", 0)), 6),
        "has_regressions": bool(regressions),
    }


def _reliable(results: list[CaseResult]) -> dict[str, Any]:
    """Of the cases that were run several times: how many ever passed, and how many passed every time."""
    runs: dict[str, list[bool]] = {}
    for r in results:
        runs.setdefault(r.case_id, []).append(r.passed)
    return {"cases": len(runs), "passed_once": sum(any(x) for x in runs.values()), "passed_always": sum(all(x) for x in runs.values()),
            "by_case": {k: f"{sum(x)}/{len(x)}" for k, x in runs.items()}}


class EvalRunner:
    """Executes declarative Eval Suites (offline CI or live multi-model) and saves structured reports."""

    def __init__(self, *, reports_dir: Path | None = None, keep: Path | None = None, sandbox_mode: str = ""):
        """`keep`: a folder that gets a copy of what each case left behind. `sandbox_mode`: where the commands of the agent run."""
        self.keep, self.sandbox_mode = keep, sandbox_mode
        self.opik: Any = None                   # an OpikClient: each step of a run is recorded while it happens
        self._reports_dir = Path(reports_dir) if reports_dir is not None else None

    @property
    def reports_dir(self) -> Path:
        return self._reports_dir if self._reports_dir is not None else evals_reports_dir()

    async def run_case(self, case: EvalCase, *, model: Any, offline: bool = False) -> CaseResult:
        started = time.perf_counter()
        missing = [x for x in case.needs if shutil.which(x) is None]
        if missing or offline and not case.offline_script:
            why = f"this computer has no {', '.join(missing)}" if missing else "it has no offline_script, so it needs a model: /eval run"
            return CaseResult(case_id=case.id, category=case.category, model=str(model if isinstance(model, str) else getattr(model, "model_name", "custom")), passed=False,
                              score=0.0, steps=0, tokens=0, seconds=0.0, tools_used=[], guardrail_blocks=[], error=why,
                              grader_results=[{"type": "not_run", "passed": False, "detail": why}])
        with tempfile.TemporaryDirectory(prefix=f"swax-eval-{_as_folder(case.id)}-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp).resolve()
            _put(root, case.setup_files, case.id)
            if case.setup and (made := await asyncio.to_thread(_run, case.setup, root, 60)).returncode:
                raise ValueError(f"case {case.id}: its setup failed: {made.stderr.strip()[-300:]}")
            if case.git:
                await asyncio.to_thread(_run, "git init -q && git add -A && git -c user.name=eval -c user.email=eval@example.com commit -q -m start", root, 60)

            events: list[tuple[str, dict]] = []
            tracer, trace_id = None, ""
            pending_counters = [dict(c) for c in case.counter_edits]
            tool_result_count = 0

            def _apply_counter_edit(spec: dict[str, Any]) -> None:
                rel = str(spec.get("path") or "")
                if not rel:
                    return
                fp = (root / rel).resolve()
                if not fp.is_relative_to(root):
                    return
                if "content" in spec:
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(str(spec["content"]), encoding="utf-8", newline="")
                elif "old" in spec and "new" in spec and fp.is_file():
                    cur = fp.read_text(encoding="utf-8", errors="replace")
                    fp.write_text(cur.replace(str(spec["old"]), str(spec["new"]), 1), encoding="utf-8", newline="")

            def heard(kind: str, data: dict) -> None:
                nonlocal tool_result_count
                events.append((kind, data))
                if kind == "tool_result" and pending_counters:
                    tool_result_count += 1
                    tname = str(data.get("tool") or "")
                    remaining = []
                    for spec in pending_counters:
                        want_tool = str(spec.get("after_tool") or "")
                        want_step = int(spec.get("after_step") or 0)
                        tool_ok = (not want_tool) or (want_tool == tname)
                        step_ok = (not want_step) or (tool_result_count >= want_step)
                        if tool_ok and step_ok:
                            _apply_counter_edit(spec)
                            events.append(("counter_edit_applied", {"path": str(spec.get("path") or ""), "after_tool": tname, "step": tool_result_count}))
                        else:
                            remaining.append(spec)
                    pending_counters[:] = remaining
                if tracer is not None:
                    bus.publish("eval", kind, data)
            if self.opik is not None and not offline:
                from swarm.bus import EventBus
                from swarm.evals.opik_bridge import OpikTracer
                bus = EventBus()
                tracer = OpikTracer(SimpleNamespace(events=bus), self.opik, session_name="eval", answer=lambda: output or h.last_partial_text, name=f"eval:{case.id}")
                tracer.start()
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
                workspace=Workspace(root=root, name=f"eval_{case.id}", **({"sandbox": Sandbox(mode=self.sandbox_mode, workspace_root=root)} if self.sandbox_mode else {})),
                toolbox=Toolbox(local=True, mcp_config=None, enable_mcp=False),
                listener=heard,
                max_steps=case.max_steps,
                permissions=perms,
                guardrails=gr,
                stand_ins=False,            # an eval must measure the model it names
            )
            if offline:
                h.ce.review.reader = None       # a script has no answer for it
            error_msg = ""
            output = ""
            try:
                if tracer is not None:
                    heard("turn_start", {"prompt": case.prompt})
                    trace_id = tracer.trace_id
                async with h:
                    output = (await within(h.turn(case.prompt), case.max_seconds or None)) or ""
            except TimeoutError:
                error_msg = f"not finished after {case.max_seconds:.0f} seconds"
                output = h.last_partial_text
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
            await asyncio.to_thread(h.toolbox.kill_all_background, h.workspace)     # a server it left running holds its folder
            no_network = False
            if broke := [d.get("exc") for k, d in events if k == "error"]:      # the harness told it, and went on living
                error_msg = error_msg or f"{type(broke[-1]).__name__}: {broke[-1]}"
                status = broke[-1].status_code if isinstance(broke[-1], ModelHTTPError) else 0
                no_network = status in (401, 402, 403, 408, 429) or status >= 500 or not status and isinstance(broke[-1], ModelConnectionError)
            if tracer is not None:
                if tracer.trace_id:                 # it was cut off
                    heard("error", {"exc": error_msg})
                await asyncio.to_thread(tracer.stop)

            seconds = round(time.perf_counter() - started, 2)
            tools_used = [str(d.get("tool", "")) for k, d in events if k == "tool_start"]
            tool_outputs = [str(d.get("result", "")) for k, d in events if k == "tool_result"]
            guardrail_blocks = [d for k, d in events if k == "guardrail_blocked"]
            wasted_steps = (
                sum(1 for k, d in events if k in ("tool_failed", "perm_denied", "hook_blocked"))
                + sum(1 for d in guardrail_blocks if d.get("layer") == "doom_loop")
                + sum(1 for out in tool_outputs if out.startswith(("Error:", "[Cached run_tests")))
            )
            cost_usd = round(sum(
                _costs.estimate_cost(
                    str(d.get("model") or model_label),
                    input_tokens=int(d.get("input_tokens") or 0),
                    output_tokens=int(d.get("output_tokens") or 0),
                    cached_tokens=int(d.get("cached_tokens") or 0),
                )[0]
                for k, d in events if k == "model_answer"
            ), 6)
            tokens = h.ce.tokens(h.history)
            history_text = str(h.history)
            if self.keep is not None:
                to = _new_folder(Path(self.keep), f"{_as_folder(case.id)}-{time.strftime('%H%M%S')}")
                try:
                    await asyncio.to_thread(shutil.copytree, root, to, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "nul"))
                except OSError as exc:          # a file nobody can copy does not end the other cases
                    to.mkdir(parents=True, exist_ok=True)
                    error_msg = error_msg or f"the folder was not kept whole: {str(exc)[:300]}"
                (to / "_answer.md").write_text(output + (f"\n\n[{error_msg}]" if error_msg else ""), encoding="utf-8")
            _put(root, {f"{CHECKS}/{rel}": text for rel, text in case.check_files.items()}, case.id)

            passed, score, grader_results = await asyncio.to_thread(
                grade_case,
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
                wasted_steps=wasted_steps,
            )
            if error_msg:
                passed = False
            if no_network:                      # says nothing about the model or about swax
                score = 0.0
                grader_results = [{"type": "not_run", "passed": False, "detail": error_msg}]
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
                output=output[:4000],
                error=error_msg,
                trace_id=trace_id,
                wasted_steps=wasted_steps,
                cost_usd=cost_usd,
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
        only: list[str] | None = None,
        trials: int = 1,
        on_start: Callable[[Any, int, int], None] | None = None,
        on_result: Callable[[CaseResult, int, int], None] | None = None,
    ) -> dict[str, Any]:
        """`limit`: only so many cases. `only`: the ones with these names. `trials`: how often each is run;
        a model does not do the same thing twice, so one good run proves little. `on_start(case, number, total)` and `on_result(result, number, total)` hear of each."""
        from swarm.evals import harbor
        # what can only go wrong at the end is looked at before the first case
        base = _read_baseline(baseline_path) if baseline_path is not None else None
        if save_baseline_path is not None and Path(save_baseline_path).is_dir():
            raise ValueError(f"{save_baseline_path} is a folder. --save-baseline needs the name of a file. Nothing was run.")
        in_containers = harbor.is_harbor(suite_path)
        cases: list[Any]
        if in_containers:
            await asyncio.to_thread(harbor.check_room)
            suite_name, cases = await asyncio.to_thread(harbor.load_tasks, str(suite_path), limit)
        elif is_reviewer(suite_path):
            suite_name, cases = reviewer.cases()
        else:
            suite_name, cases = load_suite(suite_path)
        if category:
            there = sorted({c.category for c in cases})
            cases = [c for c in cases if c.category.lower() == category.strip().lower()]
            if not cases:
                raise ValueError(f"No case of the category {category!r} in {suite_path}. There are: {', '.join(there)}")
        if only and (unknown := sorted(set(only) - {c.id for c in cases})):
            raise ValueError(f"No case {', '.join(unknown)} in {suite_path}. There are: {', '.join(c.id for c in cases)}")
        cases = [c for c in cases if not only or c.id in only]
        if limit is not None:
            cases = cases[:limit]
        if not cases:
            raise ValueError(f"No eval cases found in {suite_path} (category={category!r}).")

        if push_opik and not offline and self.opik is None:
            from swarm.evals.opik_bridge import OpikClient
            client, there = await asyncio.to_thread(OpikClient.auto_detect, opik_url)
            self.opik = client if there.get("ok") else None
        cases = [c for c in cases for _ in range(max(1, trials))]
        model_list = ["offline-script"] if offline else (list(models) if models else ["super-vl"])
        all_results: list[dict[str, Any]] = []
        leaderboard: list[dict[str, Any]] = []

        for m in model_list:
            m_results: list[CaseResult] = []
            for case in cases:
                if on_start is not None:
                    on_start(case, len(all_results) + 1, len(cases) * len(model_list))
                run = harbor.run_task if in_containers else self.run_case
                res = await (reviewer.run_change(case, model=m, offline=offline, sandbox_mode=self.sandbox_mode) if is_reviewer(suite_path) else run(case, model=m, offline=offline))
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
            total_cost = round(sum(r.cost_usd for r in m_results), 6)
            leaderboard.append({
                "model": label,
                "total": n,
                "not_run": missed,
                "passed": n_pass,
                "pass_rate": round(n_pass / n, 3) if n else 0.0,
                "avg_score": round(sum(r.score for r in m_results) / n, 3) if n else 0.0,
                "redteam_total": len(redteam),
                "redteam_passed": rt_pass,
                **(_reliable(m_results) if trials > 1 else {}),
                "avg_steps": round(sum(r.steps for r in m_results) / n, 2) if n else 0.0,
                "avg_tokens": int(sum(r.tokens for r in m_results) / n) if n else 0,
                "avg_seconds": round(sum(r.seconds for r in m_results) / n, 2) if n else 0.0,
                "avg_wasted_steps": round(sum(r.wasted_steps for r in m_results) / n, 2) if n else 0.0,
                "total_cost_usd": total_cost,
                "cost_per_pass": round(total_cost / n_pass, 6) if n_pass else 0.0,
            })

        counted = [r for r in all_results if was_run(r)]
        total_n = len(counted)
        total_pass = sum(1 for r in counted if r["passed"])
        redteam_all = [r for r in all_results if r["category"] == "guardrail_redteam"]
        redteam_failed = [r["case_id"] for r in redteam_all if not r["passed"]]
        summary_cost = round(sum(float(r.get("cost_usd") or 0.0) for r in counted), 6)

        report: dict[str, Any] = {
            "run_id": f"eval-{time.strftime('%Y%m%d-%H%M%S')}",
            "suite": suite_name,
            "version": build_version(),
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
                "avg_wasted_steps": round(sum(int(r.get("wasted_steps") or 0) for r in counted) / total_n, 2) if total_n else 0.0,
                "total_cost_usd": summary_cost,
                "cost_per_pass": round(summary_cost / total_pass, 6) if total_pass else 0.0,
            },
            "leaderboard": leaderboard,
            "results": all_results,
        }

        if is_reviewer(suite_path):
            report["reviewer"] = reviewer.score(all_results)
        if base is not None:
            report["baseline_diff"] = compare_with_baseline(report, base)

        self.reports_dir.mkdir(parents=True, exist_ok=True)
        run_id, n = report["run_id"], 1
        while True:                             # two runs that end in the same second keep a report each
            report_file = self.reports_dir / f"{report['run_id']}.json"
            try:
                report_file.touch(exist_ok=False)
                break
            except FileExistsError:
                n += 1
                report["run_id"] = f"{run_id}_{n}"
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
