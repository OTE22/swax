"""Tests for Comet Opik Docker Desktop integration (`swarm/evals/opik_bridge.py`).

Uses a real local stdlib `ThreadingHTTPServer` mocking Opik's REST API endpoints so
everything is verified end-to-end offline with zero external dependencies.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarm.bus import EventBus
from swarm.cli import app as cli_app
from swarm.cli import docs as cli_docs
from swarm.evals.opik_bridge import OpikClient, OpikTracer, uuidv7
from swarm.evals.runner import EvalRunner


class _MockOpikState:
    def __init__(self):
        self.traces: list[dict] = []
        self.spans: list[dict] = []
        self.scores: list[dict] = []
        self.datasets: list[dict] = []
        self.experiments: list[dict] = []
        self.exp_items: list[dict] = []


def _start_mock_opik():
    state = _MockOpikState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: dict):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path.startswith("/api/is-alive/ping"):
                self._send(200, {"status": "ok"})
            elif self.path.startswith("/api/v1/private/traces"):
                self._send(200, {"content": state.traces})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/api/v1/private/traces":
                state.traces.append(body)
                self._send(201, {"id": body.get("id")})
            elif self.path == "/api/v1/private/spans":
                state.spans.append(body)
                self._send(201, {"id": body.get("id")})
            elif self.path == "/api/v1/private/datasets":
                state.datasets.append(body)
                self._send(201, {"id": body.get("id")})
            elif self.path == "/api/v1/private/experiments":
                state.experiments.append(body)
                self._send(201, {"id": body.get("id")})
            elif self.path == "/api/v1/private/experiments/items":
                state.exp_items.extend(body.get("experiment_items") or [])
                self._send(201, {"ok": True})
            else:
                self._send(404, {"error": "unknown post"})

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if "feedback-scores" in self.path:
                state.scores.extend(body.get("scores") or [])
                self._send(204, {})
            else:
                self._send(404, {"error": "unknown put"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, f"http://127.0.0.1:{port}/api", state


def test_opik_uuidv7_ping_eval_push_and_failure_pull(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")

    uid = uuidv7()
    assert len(uid) == 36 and uid[14] == "7"

    server, base_url, state = _start_mock_opik()
    try:
        client = OpikClient(base_url, project="swax-test")
        ping = client.ping()
        assert ping["ok"] is True

        # 1. Run built-in offline eval suite and push directly to mock Opik
        ev = EvalRunner()
        report = asyncio.run(ev.run_suite("evals", offline=True, push_opik=True, opik_url=base_url))
        assert report["opik"]["ok"] is True
        assert report["opik"]["traces_logged"] == report["summary"]["total"]
        assert len(state.datasets) == 1
        assert len(state.experiments) == 1
        assert len(state.exp_items) == report["summary"]["total"]
        assert any(s["name"] == "eval_pass" for s in state.scores)

        # 2. Inject a failing trace into Opik and pull it back as a regression eval suite
        state.traces.append({
            "id": uuidv7(),
            "name": "swax:main",
            "input": {"prompt": "Fix the division by zero bug in calc.py"},
            "error_info": {"exception_type": "TurnError", "message": "ZeroDivisionError"},
            "tags": ["swax", "fail"],
            "feedback_scores": [{"name": "tests_passed", "value": 0.0}],
        })
        out_json = tmp_path / "opik_regressions.json"
        pulled = client.pull_failures_to_evals(out_json)
        assert pulled["ok"] is True and pulled["count"] == 1
        suite = json.loads(out_json.read_text(encoding="utf-8"))
        assert suite["cases"][0]["prompt"] == "Fix the division by zero bug in calc.py"
        assert suite["cases"][0]["category"] == "opik_regression"
    finally:
        server.shutdown()
        server.server_close()


def test_opik_live_tracer_streams_turns_spans_and_run_tests_scores():
    server, base_url, state = _start_mock_opik()
    try:
        class DummyHub:
            def __init__(self):
                self.events = EventBus()

        hub = DummyHub()
        client = OpikClient(base_url, project="swax-live")
        tracer = OpikTracer(hub, client, session_name="main")
        tracer.start()

        hub.events.publish("main", "turn_start", {"prompt": "fix failing test"})
        hub.events.publish("main", "tool_start", {"id": "c1", "tool": "run_tests", "args": {"target": "tests/"}})
        hub.events.publish("main", "tool_result", {"id": "c1", "tool": "run_tests", "result": "[run_tests · PASS] 5 passed"})
        hub.events.publish("main", "done", {"steps": 2, "tokens": 1200, "model": "test", "seconds": 0.5})

        deadline = time.time() + 5
        while time.time() < deadline and not (state.traces and state.spans and state.scores):
            time.sleep(0.05)
        tracer.stop()

        assert len(state.traces) == 1
        assert len(state.spans) == 1 and state.spans[0]["name"] == "tool:run_tests"
        score_map = {s["name"]: s["value"] for s in state.scores}
        assert score_map["turn_success"] == 1.0
        assert score_map["tests_passed"] == 1.0
        assert score_map["guardrail_clean"] == 1.0
    finally:
        server.shutdown()
        server.server_close()


def test_opik_cli_command_and_describe_doc_registered():
    assert "/opik" in cli_app.COMMANDS
    doc = cli_docs.get_command_doc("/opik", aliases=cli_app.ALIASES)
    assert doc is not None and "Docker" in doc["summary"]
    args = cli_app.parse_args(["--eval", "--offline", "--opik", "--opik-url", "http://localhost:5173/api"])
    assert args.use_opik is True and args.opik_url == "http://localhost:5173/api"
