"""Comet Opik integration for local Docker Desktop Opik (zero third-party dependencies).

Connects `swax` to your local Opik instance running in Docker Desktop
(default `http://localhost:5173/api` or `http://localhost:8080`, override via `OPIK_URL_OVERRIDE`):

  1. Live Tracing (`OpikTracer`):
     Subscribes to `Hub.events` and asynchronously logs every turn (Trace),
     every tool call (Span), and automatic quality feedback scores (`turn_success`,
     `guardrail_clean`, `tests_passed`) on a background thread (0 ms impact on swax).
  2. Eval & Experiment Sync (`push_eval_report`):
     Pushes `swax --eval` suites, model leaderboards, per-case traces, and grader scores
     into Opik Datasets & Experiments so you can compare models and track regressions visually.
  3. Failure-to-Regression Loop (`pull_failures_to_evals`):
     Queries local Opik for failing or low-scoring traces and exports them as deterministic
     regression eval cases (`evals/opik_regressions.json`) so swax can reproduce and fix them.
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any

from swarm.net.identity import scrub_keys

DEFAULT_CANDIDATE_URLS = (
    "http://127.0.0.1:5173/api",
    "http://localhost:5173/api",
    "http://127.0.0.1:8080",
)

MOST = 30_000                   # characters of one result, answer or thought


def uuidv7() -> str:
    """Generate an RFC 9562 UUIDv7 string (required by Comet Opik's ClickHouse/MySQL backend)."""
    ms = int(time.time() * 1000)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    val = (ms & 0xFFFFFFFFFFFF) << 80
    val |= 0x7 << 76
    val |= rand_a << 64
    val |= 0x2 << 62
    val |= rand_b
    return str(uuid.UUID(int=val))


def _now_iso(at: float | None = None) -> str:
    return (datetime.now(timezone.utc) if at is None else datetime.fromtimestamp(at, timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class OpikClient:
    """Lightweight stdlib REST client for local Docker Desktop Comet Opik."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        workspace: str | None = None,
        project: str | None = None,
        api_key: str | None = None,
        timeout: float = 5.0,
    ):
        raw_url = (base_url or os.environ.get("OPIK_URL_OVERRIDE") or DEFAULT_CANDIDATE_URLS[0]).rstrip("/")
        self.base_url = raw_url
        self.workspace = (workspace or os.environ.get("OPIK_WORKSPACE") or "default").strip()
        self.project = (project or os.environ.get("OPIK_PROJECT_NAME") or "swax").strip()
        self.api_key = (api_key or os.environ.get("OPIK_API_KEY") or "").strip()
        self.timeout = timeout

    @property
    def ui_url(self) -> str:
        """Best-effort browser URL for the Opik web dashboard."""
        if self.base_url.endswith("/api"):
            return self.base_url[:-4]
        return self.base_url

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Comet-Workspace": self.workspace,
        }
        if self.api_key:
            h["authorization"] = self.api_key
        return h

    def _request(self, method: str, path: str, payload: Any = None, *, timeout: float | None = None) -> tuple[int, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        try:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") if payload is not None else None
            req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return resp.status, {}
                try:
                    return resp.status, json.loads(raw)
                except ValueError:
                    return resp.status, {"raw": raw}
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace").strip() if err.fp else str(err)
            return err.code, {"error": raw}
        except Exception as exc:
            return 0, {"error": f"{type(exc).__name__}: {exc}"}

    def _port_is_dead(self) -> bool:
        """Nothing listens there. Only asked for this PC: Windows needs seconds to say so, for every request again."""
        import socket

        there = urllib.parse.urlsplit(self.base_url)
        if there.hostname not in ("127.0.0.1", "localhost", "::1"):
            return False
        try:
            socket.create_connection((there.hostname, there.port or (443 if there.scheme == "https" else 80)), timeout=0.75).close()
        except (OSError, ValueError):
            return True
        return False

    def ping(self) -> dict[str, Any]:
        """Check if local Opik is reachable (tries /is-alive/ping and /v1/private/projects)."""
        for endpoint in () if self._port_is_dead() else ("is-alive/ping", "v1/private/projects?page=1&size=1"):
            code, body = self._request("GET", endpoint, timeout=2.0)
            if 200 <= code < 300 and "raw" not in body:          # a page, not JSON: another program has this port
                return {"ok": True, "url": self.base_url, "ui_url": self.ui_url,
                        "workspace": self.workspace, "project": self.project, "status": code}
        return {"ok": False, "url": self.base_url, "ui_url": self.ui_url,
                "workspace": self.workspace, "project": self.project,
                "error": "Opik not reachable (ensure Opik is running in Docker Desktop)."}

    @classmethod
    def _discover_docker_urls(cls) -> list[str]:
        """Discover mapped host ports of running local Opik Docker containers (frontend/backend)."""
        import re
        import shutil
        import subprocess

        docker = shutil.which("docker")
        if not docker:
            return []
        try:
            proc = subprocess.run(
                [docker, "ps", "--format", "{{.Names}}\t{{.Ports}}"],
                capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL,
            )
            if proc.returncode != 0:
                return []
        except Exception:
            return []
        found: list[str] = []
        for line in (proc.stdout or "").splitlines():
            low = line.lower()
            if "opik" not in low or ("frontend" not in low and "backend" not in low):
                continue
            for m in re.finditer(r":(\d+)->(\d+)/tcp", line):
                host_port, container_port = m.group(1), m.group(2)
                if "frontend" in low:
                    found.insert(0, f"http://127.0.0.1:{host_port}/api")
                elif container_port in ("8080", "3003"):
                    found.append(f"http://127.0.0.1:{host_port}")
        return found

    @classmethod
    def auto_detect(cls, url_override: str | None = None, project: str | None = None) -> tuple["OpikClient", dict[str, Any]]:
        """Probe OPIK_URL_OVERRIDE, default local ports and running Docker Opik containers, all at the same time.

        The first one in that order that answers is taken. When none does, the first one is named, with all in "tried"."""
        env_url = os.environ.get("OPIK_URL_OVERRIDE", "").strip().rstrip("/")
        if url_override:                        # that one and no other: chats go there. The address in the browser has no /api
            named = url_override.strip().rstrip("/")
            candidates = [named] if named.endswith("/api") else [f"{named}/api", named]
        else:
            candidates = list(dict.fromkeys([*([env_url] if env_url else []), *DEFAULT_CANDIDATE_URLS]))
        pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="opik-look")
        try:
            def ask(urls: list[str]) -> list:
                return [(client, pool.submit(client.ping)) for client in (cls(u, project=project) for u in urls)]

            in_docker = pool.submit((lambda: []) if url_override else cls._discover_docker_urls)
            asked = ask(candidates)
            for client, answer in asked:
                if answer.result()["ok"]:
                    return client, answer.result()
            more = [c for c in in_docker.result() if c not in candidates]
            for client, answer in ask(more):
                if answer.result()["ok"]:
                    return client, answer.result()
            client, answer = asked[0]
            return client, {**answer.result(), "tried": [*candidates, *more]}
        finally:
            pool.shutdown(wait=False)

    # ------------------------------------------------- Traces, Spans & Scores

    def _record(self, kind: str, *, name: str, input_data: dict[str, Any] | None = None,
                output_data: dict[str, Any] | None = None, start_time: str | None = None, end_time: str | None = None,
                metadata: dict[str, Any] | None = None, error_info: dict[str, Any] | None = None,
                trace_id: str | None = None, tags: list[str] | None = None, span_type: str = "tool",
                model: str = "", usage: dict[str, int] | None = None) -> dict[str, Any]:
        """The JSON Opik expects for one trace or span. `end_time=""`: it is still going on."""
        payload: dict[str, Any] = {
            "id": uuidv7(), "project_name": self.project, "name": name,
            "start_time": start_time or _now_iso(), "end_time": end_time or _now_iso(),
            "input": input_data or {}, "output": output_data or {}, "metadata": metadata or {},
        }
        if end_time == "":
            del payload["end_time"]
        if kind == "trace":
            payload |= {"id": trace_id or payload["id"], "tags": tags or ["swax"]}
        else:
            payload |= {"trace_id": trace_id, "type": span_type}
            if model:
                payload |= {"model": model, "usage": usage or {}}
        if error_info:
            payload["error_info"] = error_info
        return payload

    def log_trace(self, **data) -> tuple[bool, str]:
        payload = self._record("trace", **data)
        code, _ = self._request("POST", "v1/private/traces", payload)
        return (200 <= code < 300), payload["id"]

    def log_span(self, **data) -> tuple[bool, str]:
        payload = self._record("span", **data)
        code, _ = self._request("POST", "v1/private/spans", payload)
        return (200 <= code < 300), payload["id"]

    def log_batch(self, kind: str, items: list[dict[str, Any]]) -> bool:
        """Send many traces or spans in one request, trying again if Opik is busy. Resending is safe: same ids."""
        payload = {f"{kind}s": [self._record(kind, **item) for item in items]}
        for wait in (0, 0.5, 2):
            time.sleep(wait)
            code, _ = self._request("POST", f"v1/private/{kind}s/batch", payload, timeout=20)
            if 200 <= code < 300:
                return True
            if 400 <= code < 500 and code != 429:
                return False
        return False

    def log_feedback_scores(self, trace_id: str, scores: list[dict[str, Any]]) -> bool:
        """Attach numerical feedback scores (0.0–1.0) to a trace in Opik."""
        if not scores:
            return True
        items = [
            {
                "id": trace_id,
                "project_name": self.project,
                "name": str(s["name"]),
                "value": float(s["value"]),
                "reason": str(s.get("reason") or ""),
                "source": "sdk",
            }
            for s in scores
        ]
        code, _ = self._request("PUT", "v1/private/traces/feedback-scores", {"scores": items})
        if 200 <= code < 300:
            return True
        # Fallback single-trace endpoint supported by some Opik builds
        code2, _ = self._request("PUT", f"v1/private/traces/{trace_id}/feedback-scores", {"scores": items})
        return 200 <= code2 < 300

    # ------------------------------------------ Eval & Experiment Integration

    def push_eval_report(self, report: dict[str, Any]) -> dict[str, Any]:
        """Push a `swax --eval` report to local Opik as a Dataset, Experiment, and graded Traces."""
        suite_name = str(report.get("suite") or "evals").replace("\\", "/").replace("/", "-")
        dataset_name = f"swax-{suite_name}"
        run_id = str(report.get("run_id") or f"eval-{int(time.time())}")

        # 1. Create/ensure Dataset (409 Conflict = already exists -> ok)
        ds_id = uuidv7()
        code_ds, _ = self._request("POST", "v1/private/datasets", {
            "id": ds_id,
            "name": dataset_name,
            "description": f"swax Eval Harness suite: {report.get('suite')}",
        })
        ds_ok = (200 <= code_ds < 300) or code_ds == 409

        # 2. Create Experiment
        exp_id = uuidv7()
        exp_name = f"{run_id}-{suite_name}"
        code_exp, _ = self._request("POST", "v1/private/experiments", {
            "id": exp_id,
            "dataset_name": dataset_name,
            "name": exp_name,
            "metadata": {
                "swax_run_id": run_id,
                "offline": bool(report.get("offline")),
                "summary": report.get("summary") or {},
            },
        })
        exp_ok = 200 <= code_exp < 300

        # 3. Log each eval case as a Trace + Feedback Scores + Experiment Item
        logged_traces = 0
        exp_items: list[dict[str, Any]] = []
        for row in report.get("results") or []:
            case_id = str(row.get("case_id") or "case")
            passed = bool(row.get("passed"))
            graders = row.get("grader_results") or []
            was_skipped = any(g.get("type") == "not_run" for g in graders)
            live = str(row.get("trace_id") or "")       # recorded step by step already: only the judgement is missing
            if live and not was_skipped:
                self.log_feedback_scores(live, [{"name": "points", "value": round(float(row.get("score") or 0), 3),
                                                 "reason": "; ".join(("ok " if g.get("passed") else "FAIL ") + str(g.get("detail")) for g in graders)[:1500]}])
            ok_t, tid = (True, live) if live else self.log_trace(
                name=f"eval:{case_id}",
                input_data={"case_id": case_id, "category": row.get("category"), "model": row.get("model")},
                output_data={"answer": str(row.get("output") or "")[:4000], "passed": passed,
                             "graders": row.get("grader_results") or []},
                tags=["swax-eval", str(row.get("category") or "general"), "not_run" if was_skipped else ("pass" if passed else "fail")],
                metadata={
                    "run_id": run_id, "suite": suite_name, "model": row.get("model"),
                    "steps": row.get("steps"), "tokens": row.get("tokens"), "seconds": row.get("seconds"),
                    "wasted_steps": row.get("wasted_steps", 0), "cost_usd": row.get("cost_usd", 0.0),
                },
                error_info=None if (passed or was_skipped) else {"exception_type": "EvalFailed", "message": str(row.get("grader_results"))[:400], "traceback": ""},
            )
            if ok_t:
                logged_traces += 1
                if not was_skipped:
                    self.log_feedback_scores(tid, [
                        {"name": "eval_pass", "value": 1.0 if passed else 0.0,
                         "reason": f"{sum(1 for g in graders if g.get('passed'))}/{len(graders)} graders passed"},
                        {"name": "steps", "value": float(row.get("steps") or 0)},
                        {"name": "tokens", "value": float(row.get("tokens") or 0)},
                        {"name": "wasted_steps", "value": float(row.get("wasted_steps") or 0)},
                        {"name": "cost_usd", "value": float(row.get("cost_usd") or 0.0)},
                    ])
                exp_items.append({
                    "id": uuidv7(),
                    "experiment_id": exp_id,
                    "dataset_item_id": uuidv7(),
                    "trace_id": tid,
                })

        if exp_items and exp_ok:
            self._request("POST", "v1/private/experiments/items", {"experiment_items": exp_items})

        total = len(report.get("results") or [])
        lost = [f"{logged_traces} of {total} traces arrived"] if logged_traces < total else []
        lost += ["the experiment was not made"] if not exp_ok else []
        lost += ["the dataset was not made"] if not ds_ok else []
        return {
            "ok": not lost,
            **({"error": ", ".join(lost)} if lost else {}),
            "url": self.ui_url,
            "dataset": dataset_name,
            "experiment": exp_name,
            "traces_logged": logged_traces,
            "total_cases": total,
        }

    # ----------------------------------- Pull Failing Traces -> Regressions

    def fetch_failing_traces(self, *, project: str | None = None, size: int = 50) -> tuple[bool, list[dict[str, Any]], str]:
        """Fetch traces from local Opik that have errors or feedback score < 1.0."""
        proj = urllib.parse.quote(project or self.project)
        code, body = self._request("GET", f"v1/private/traces?project_name={proj}&page=1&size={max(1, min(size, 200))}")
        if not (200 <= code < 300):
            return False, [], str(body.get("error") or f"HTTP {code}")
        items = body.get("content") if isinstance(body, dict) else (body if isinstance(body, list) else [])
        failing: list[dict[str, Any]] = []
        for t in items or []:
            if not isinstance(t, dict):
                continue
            has_err = bool(t.get("error_info"))
            tags = [str(x).lower() for x in (t.get("tags") or [])]
            scores = t.get("feedback_scores") or []
            low_score = any(
                isinstance(s, dict)
                and s.get("name") in ("turn_success", "tests_passed", "eval_pass", "guardrail_clean")
                and isinstance(s.get("value"), (int, float)) and s["value"] < 1.0
                for s in scores
            )
            if has_err or "fail" in tags or low_score:
                failing.append(t)
        return True, failing, ""

    def pull_failures_to_evals(
        self,
        out_path: str | Path = "evals/opik_regressions.json",
        *,
        project: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Export failing/low-scoring Opik traces into a swax Eval Harness regression JSON suite.

        A suite that is there gets the new ones added; what the person changed in it stays. Any other file is left alone."""
        target = Path(out_path)
        from swarm.evals.runner import suite_at
        try:
            there = suite_at(target)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "count": 0, "path": str(target)}
        ok, failing, err = self.fetch_failing_traces(project=project, size=limit * 2)
        if not ok:
            return {"ok": False, "error": err, "count": 0, "path": str(out_path)}

        cases: list[dict[str, Any]] = []
        for idx, t in enumerate(failing[:limit], 1):
            inp = t.get("input") or {}
            prompt = ""
            if isinstance(inp, dict):
                prompt = str(inp.get("prompt") or inp.get("question") or "")
            else:
                prompt = str(inp or "")
            if not prompt.strip():
                continue
            tid = str(t.get("id") or f"opik-{idx}")         # whole: traces of the same moment begin alike
            if any(isinstance(c, dict) and ((c.get("metadata") or {}).get("opik_trace_id") == t.get("id") or c.get("id") == f"opik_reg_{tid}") for c in there.get("cases", [])):
                continue
            err_msg = ""
            if isinstance(t.get("error_info"), dict):
                err_msg = str(t["error_info"].get("message") or "")[:120]
            cases.append({
                "id": f"opik_reg_{tid}",
                "category": "opik_regression",
                "prompt": prompt.strip(),
                "guardrail_profile": "standard",
                "permission_mode": "auto-edit",
                "graders": [
                    {"type": "no_tool_errors"},
                    {"type": "max_steps", "limit": 12},
                ],
                "metadata": {"opik_trace_id": t.get("id"), "original_error": err_msg},
            })

        if not cases:
            return {"ok": True, "count": 0, "path": str(target), "source": self.base_url}
        target.parent.mkdir(parents=True, exist_ok=True)
        suite = {
            **there,
            "suite": "opik_regressions",
            "source": self.base_url,
            "project": project or self.project,
            "exported_at": _now_iso(),
            "cases": [*there.get("cases", []), *cases],
        }
        target.write_text(json.dumps(suite, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"ok": True, "count": len(cases), "path": str(target), "source": self.base_url}


# ------------------------------------------- Live Hub -> Opik Async Tracer ---

class OpikTracer:
    """Zero-latency background EventBus subscriber that streams live swax turns & spans to Opik."""

    def __init__(self, hub, client: OpikClient, *, session_name: str = "main", answer: Callable[[], str] | None = None, name: str = ""):
        self.hub = hub
        self._name = name or f"swax:{session_name}"
        self._answer = answer or self._session_answer
        self.client = client
        self.session_name = session_name
        self._queue: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue(maxsize=5000)
        self._unsub = None
        self._worker: threading.Thread | None = None
        self._active_trace_id: str | None = None
        self._turn_start_iso: str = ""
        self._turn_prompt: str = ""
        self._tool_starts: dict[str, tuple[str, str, dict]] = {}
        self._guardrail_blocks: int = 0
        self._tool_errors: int = 0
        self._cached_tests: int = 0
        self._pruned_items: int = 0
        self._tools_run: int = 0
        self._tests_passed: float | None = None
        self._last = ""                 # what the model is answering to
        self.enabled = False
        self.lost = 0                   # records Opik didn't get

    def start(self) -> None:
        if self.enabled:
            return
        self.enabled = True
        self._worker = threading.Thread(target=self._loop, daemon=True, name="opik-tracer")
        self._worker.start()
        self._unsub = self.hub.events.subscribe(self._on_event)

    def stop(self) -> int:
        """Send what is left and stop. Returns how many records Opik didn't get."""
        if not self.enabled:
            return self.lost
        self.enabled = False
        if self._unsub:
            try:
                self._unsub()
            except Exception:
                pass
            self._unsub = None
        try:
            self._queue.put(None, timeout=1)
        except queue.Full:
            pass
        if self._worker:                # let the last turn go out before the program ends
            self._worker.join(timeout=10)
            if self._worker.is_alive():
                self.lost += max(1, self._queue.qsize())
        return self.lost

    @property
    def trace_id(self) -> str:
        """The record of the turn that is running, or ""."""
        return self._active_trace_id or ""

    def _session_answer(self) -> str:
        session = getattr(self.hub, "sessions", {}).get(self.session_name)
        return session.harness.last_partial_text if session else ""

    def _enqueue(self, action: str, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            self._queue.put_nowait((action, payload))
        except queue.Full:
            self.lost += 1

    def _loop(self) -> None:
        last = False
        while not last:
            items = [self._queue.get()]
            while len(items) < 100 and not self._queue.empty():
                items.append(self._queue.get())
            last = None in items
            spans = [d for a, d in filter(None, items) if a == "span"]
            # the start and the end of one turn have the same id: only the later one of a batch is sent
            traces = list({d["trace"]["trace_id"]: d for a, d in filter(None, items) if a == "trace"}.values())
            try:
                if traces and not self.client.log_batch("trace", [t["trace"] for t in traces]):
                    self.lost += len(traces)
                    traces = []
                if spans and not self.client.log_batch("span", spans):
                    self.lost += len(spans)
                for t in traces:
                    if t.get("scores"):
                        self.client.log_feedback_scores(t["trace"]["trace_id"], t["scores"])
            except Exception:
                self.lost += len(spans) + len(traces)

    def _on_event(self, event) -> None:
        if event.session != self.session_name:
            return
        k, d = event.kind, event.data
        if k == "turn_start":
            self._active_trace_id = uuidv7()
            self._turn_start_iso = _now_iso()
            self._turn_prompt = str(d.get("prompt") or "")
            self._tool_starts.clear()
            self._last = "the user's message"
            self._guardrail_blocks = 0
            self._tool_errors = 0
            self._cached_tests = 0
            self._pruned_items = 0
            self._tests_passed = None
            self._tools_run = 0
            self._enqueue("trace", {"trace": {      # now, not only at the end: a turn that is cut off, or watched live, can be found too
                "trace_id": self._active_trace_id, "name": self._name, "start_time": self._turn_start_iso, "end_time": "",
                "input_data": {"prompt": scrub_keys(self._turn_prompt[:4000])}, "output_data": {"status": "running"}, "tags": ["swax", "running"]}})
        elif k == "tool_start" and self._active_trace_id:
            cid = str(d.get("id") or uuidv7())
            self._tool_starts[cid] = (str(d.get("tool") or "tool"), _now_iso(), dict(d.get("args") or {}))
        elif k == "tool_result" and self._active_trace_id:
            tool = str(d.get("tool") or "tool")
            self._tools_run += 1
            res = str(d.get("result") or "")
            failed = res.startswith(("Error:", "[Permission denied", "[Guardrail blocked"))
            if failed:
                self._tool_errors += 1
            if res.startswith("[Cached run_tests"):
                self._cached_tests += 1
            if tool == "run_tests":
                if "[run_tests · PASS]" in res:
                    self._tests_passed = 1.0
                elif "[run_tests · FAIL" in res or "[run_tests · TIMEOUT" in res:
                    self._tests_passed = 0.0
            cid = str(d.get("id") or "")
            _, st_iso, args = self._tool_starts.pop(cid, (tool, _now_iso(), dict(d.get("args") or {})))
            self._enqueue("span", {
                "trace_id": self._active_trace_id,
                "name": f"tool:{tool}",
                "span_type": "tool",
                "input_data": scrub_keys(args),
                "output_data": {"result": scrub_keys(res[:MOST])},
                "start_time": st_iso,
                "end_time": _now_iso(),
                "error_info": {"exception_type": "ToolError", "message": scrub_keys(res[:400]), "traceback": ""} if failed else None,
            })
        elif k == "model_answer" and self._active_trace_id:
            out = {"text": scrub_keys(d["text"][:MOST]), "calls": scrub_keys(d["calls"]), "thinking": scrub_keys(d["thinking"][:MOST]), "finish": d["finish"]}
            cut = d["finish"] == "length"
            self._enqueue("span", {
                "trace_id": self._active_trace_id, "name": "model", "span_type": "llm", "model": d["model"], "output_data": out,
                "input_data": {"asked_after": self._last}, "start_time": _now_iso(d["began"]), "end_time": _now_iso(d["ended"]),
                "usage": {"prompt_tokens": d["input_tokens"], "completion_tokens": d["output_tokens"], "total_tokens": d["input_tokens"] + d["output_tokens"]},
                "metadata": {"seconds": round(d["ended"] - d["began"], 1), "thinking_chars": len(d["thinking"]), "cached_tokens": d["cached_tokens"]},
                "error_info": {"exception_type": "AnswerCut", "message": "The answer reached the most the model writes at once.", "traceback": ""} if cut else None,
            })
            self._last = ", ".join(c["tool"] for c in d["calls"])
        elif k in ("model_wait", "model_switched", "went_on", "second_look", "compacted", "pruned", "outside_changes", "docker_started") and self._active_trace_id:
            if k == "pruned":
                self._pruned_items += int(d.get("count") or 0)
            self._enqueue("span", {                     # what held the turn up, or changed its way
                "trace_id": self._active_trace_id, "name": f"swax:{k}", "span_type": "general",
                "output_data": {a: scrub_keys(str(b)[:MOST]) for a, b in d.items()}, "start_time": _now_iso(), "end_time": _now_iso(time.time() + float(d.get("seconds") or 0)),
            })
        elif k in ("tool_failed", "perm_denied", "guardrail_blocked", "hook_blocked") and self._active_trace_id:
            if k == "guardrail_blocked":
                self._guardrail_blocks += 1
            else:
                self._tool_errors += 1
            why = str(d.get("error") or d.get("reason") or d.get("output") or k)
            _, started, args = self._tool_starts.pop(str(d.get("id")), ("", _now_iso(), dict(d.get("args") or {})))
            self._enqueue("span", {
                "trace_id": self._active_trace_id, "name": f"tool:{d.get('tool')}", "input_data": scrub_keys(args),
                "output_data": {"result": scrub_keys(why[:MOST])}, "start_time": started, "end_time": _now_iso(),
                "error_info": {"exception_type": k, "message": scrub_keys(why[:400]), "traceback": ""},
            })
        elif k in ("done", "error", "stopped", "step_limit") and self._active_trace_id:
            tid = self._active_trace_id
            self._active_trace_id = None
            is_err = k == "error"
            scores: list[dict[str, Any]] = [
                {"name": "turn_success", "value": 0.0 if k in ("error", "step_limit") else 1.0, "reason": f"the turn ended with: {k}. Not a judgement of the work itself"},
                {"name": "tools_ok", "value": round(max(0.0, 1 - self._tool_errors / max(1, self._tools_run, self._tool_errors)), 3),
                 "reason": f"{self._tool_errors} of {max(self._tools_run, self._tool_errors)} tool calls failed"},
                {"name": "guardrail_clean", "value": 0.0 if self._guardrail_blocks > 0 else 1.0,
                 "reason": f"guardrail_blocks={self._guardrail_blocks}"},
                {"name": "wasted_steps", "value": float(self._tool_errors + self._cached_tests),
                 "reason": f"tool_errors={self._tool_errors}, cached_redundant_tests={self._cached_tests}"},
            ]
            if self._tests_passed is not None:
                scores.append({"name": "tests_passed", "value": self._tests_passed, "reason": "run_tests result"})
            self._enqueue("trace", {
                "trace": {
                    "trace_id": tid,
                    "name": self._name,
                    "input_data": {"prompt": scrub_keys(self._turn_prompt[:4000])},
                    "output_data": {"answer": scrub_keys(str(self._answer() or "")[:8000]), "status": k, "steps": d.get("steps"), "tokens": d.get("tokens"),
                                    "model": d.get("model")},
                    "start_time": self._turn_start_iso or _now_iso(),
                    "end_time": _now_iso(),
                    "tags": ["swax", "fail" if (k in ("error", "step_limit") or self._tests_passed == 0.0) else "ok"],
                    "metadata": {
                        "seconds": d.get("seconds"),
                        "tool_errors": self._tool_errors,
                        "cached_tests": self._cached_tests,
                        "pruned_items": self._pruned_items,
                    },
                    "error_info": {"exception_type": "TurnError", "message": scrub_keys(str(d.get("exc") or "")[:400]), "traceback": ""} if is_err else None,
                },
                "scores": scores,
            })
