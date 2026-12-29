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
        self.batches = self.fail_first = 0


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
            elif self.path in ("/api/v1/private/spans/batch", "/api/v1/private/traces/batch"):
                state.batches += 1
                if state.batches <= state.fail_first:
                    self._send(503, {"error": "busy"})
                    return
                state.spans.extend(body.get("spans") or [])
                new = body.get("traces") or []          # the newest with an id counts, as in the real one
                state.traces = [t for t in state.traces if t["id"] not in {n["id"] for n in new}] + new
                self._send(204, {})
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
        assert all(t["output"]["graders"] for t in state.traces) and any(t["output"]["answer"] for t in state.traces)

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


def test_tracer_loses_nothing_when_opik_is_busy_and_the_program_ends_at_once():
    server, base_url, state = _start_mock_opik()
    state.fail_first = 2
    try:
        hub = type("H", (), {"events": EventBus()})()
        tracer = OpikTracer(hub, OpikClient(base_url), answer=lambda: "all good, key sk-or-v1-abcdefghijklmnop1234")
        tracer.start()
        hub.events.publish("main", "turn_start", {"prompt": "go"})
        for i in range(700):
            hub.events.publish("main", "tool_start", {"id": f"c{i}", "tool": "bash", "args": {"command": "x"}})
            hub.events.publish("main", "tool_result", {"id": f"c{i}", "tool": "bash", "result": "ok"})
        hub.events.publish("main", "done", {"steps": 700})
        assert tracer.stop() == 0
        assert len({s["id"] for s in state.spans}) == 700 and state.batches < 20
        assert {s["trace_id"] for s in state.spans} == {state.traces[0]["id"]}
        assert state.traces[0]["output"]["answer"].startswith("all good") and "abcdefgh" not in str(state.traces)
        assert any(s["name"] == "turn_success" for s in state.scores)
    finally:
        server.shutdown()
        server.server_close()
    tracer = OpikTracer(hub, OpikClient("http://127.0.0.1:1", timeout=1))
    tracer.start()
    hub.events.publish("main", "turn_start", {"prompt": "go"})
    hub.events.publish("main", "done", {})
    assert tracer.stop() >= 1           # and it says so when Opik is gone


def test_one_shot_run_is_recorded(tmp_path, monkeypatch):
    from pydantic_ai.models.function import FunctionModel

    from swarm.cli.oneshot import run_oneshot
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")

    async def model(messages, info):
        yield "forty-two"
    server, base_url, state = _start_mock_opik()
    try:
        asyncio.run(run_oneshot("what is it?", model=FunctionModel(stream_function=model), root=tmp_path, sandbox_mode="off",
                                opik_url=base_url))
        assert state.traces[0]["input"]["prompt"] == "what is it?" and state.traces[0]["output"]["answer"] == "forty-two"
    finally:
        server.shutdown()
        server.server_close()


def test_one_shot_that_does_not_finish_says_so_and_can_be_continued(tmp_path, monkeypatch, capsys):
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    from swarm.cli import oneshot
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    monkeypatch.setenv("SWAX_MAX_STEPS", "3")
    seen = []

    async def busy(messages, info):
        seen.append(len(messages))
        if "go on" in str(messages[-1]):
            yield "finished"
        else:
            yield {0: DeltaToolCall(name="list_dir", json_args="{}", tool_call_id=f"c{len(seen)}")}

    async def broke(messages, info):
        raise ModelHTTPError(401, "m", {"message": "bad key"})
        yield

    server, base_url, state = _start_mock_opik()
    try:
        common = {"root": tmp_path, "sandbox_mode": "off"}
        assert oneshot.main("work", model=FunctionModel(stream_function=busy), opik_url=base_url, **common) == 1
        assert "stopped after 3 steps" in capsys.readouterr().err
        assert state.traces[-1]["output"]["status"] == "step_limit" and "fail" in state.traces[-1]["tags"]
        assert oneshot.main("go on", model=FunctionModel(stream_function=busy), resume="latest", **common) == 0
        assert seen[-1] > 6 and "finished" in capsys.readouterr().out          # it still had the earlier work
        assert oneshot.main("x", model=FunctionModel(stream_function=broke), **common) == 1
        assert "401" in capsys.readouterr().err
    finally:
        server.shutdown()
        server.server_close()


def test_a_turn_can_be_found_while_it_runs_and_when_it_is_cut_off():
    server, base_url, state = _start_mock_opik()
    try:
        hub = type("H", (), {"events": EventBus()})()
        tracer = OpikTracer(hub, OpikClient(base_url), answer=lambda: "ready")
        tracer.start()
        hub.events.publish("main", "turn_start", {"prompt": "go"})
        deadline = time.time() + 5
        while time.time() < deadline and not state.traces:
            time.sleep(0.02)
        (now,) = state.traces
        assert now["input"] == {"prompt": "go"} and now["output"] == {"status": "running"} and "end_time" not in now
        hub.events.publish("main", "tool_failed", {"id": "1", "tool": "read_file", "error": "no such file"})
        for i in range(3):
            hub.events.publish("main", "tool_result", {"id": f"r{i}", "tool": "bash", "result": "ok"})
        hub.events.publish("main", "done", {"steps": 2})
        assert tracer.stop() == 0
        (then,) = state.traces                                      # the same one, with its end
        assert then["id"] == now["id"] and then["output"]["answer"] == "ready" and then["end_time"]
        score = {s["name"]: s["value"] for s in state.scores}
        assert score["turn_success"] == 1.0 and 0.6 < score["tools_ok"] < 0.8     # one failed step is not a failed turn
    finally:
        server.shutdown()
        server.server_close()


def test_every_answer_of_the_model_is_recorded_in_the_named_project(tmp_path, monkeypatch):
    import asyncio

    from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel

    from swarm.harness import Harness
    from swarm.security.permissions import PermissionPolicy
    from swarm.tools.toolbox import Toolbox
    from swarm.workspace import Workspace

    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    server, base_url, state = _start_mock_opik()
    try:
        client, ping = OpikClient.auto_detect(base_url, "clinic app")
        assert ping["project"] == "clinic app"
        hub = type("H", (), {"events": EventBus()})()
        tracer = OpikTracer(hub, client, answer=lambda: "done")
        tracer.start()
        steps = [[{0: DeltaThinkingPart(content="look first")}, {1: DeltaToolCall(name="list_dir", json_args="{}", tool_call_id="1")}], ["done"]]

        async def stream(messages, info):
            for piece in steps.pop(0):
                yield piece

        async def main():
            async with Harness(FunctionModel(stream_function=stream), workspace=Workspace(tmp_path), prompt="x", toolbox=Toolbox(mcp_config=None, enable_mcp=False),
                               permissions=PermissionPolicy(mode="yolo", root=tmp_path), listener=lambda k, d: hub.events.publish("main", k, d)) as h:
                hub.events.publish("main", "turn_start", {"prompt": "go"})
                await h.turn("go")
        asyncio.run(main())
        hub.events.publish("main", "done", {"steps": 2})
        assert tracer.stop() == 0
        first, second = [s for s in state.spans if s["type"] == "llm"]
        assert first["output"]["thinking"] == "look first" and first["output"]["calls"] == [{"tool": "list_dir", "args": "{}"}] and first["usage"]["total_tokens"] > 0
        assert second["output"]["text"] == "done" and second["input"]["asked_after"] == "list_dir"
        assert {x["project_name"] for x in [*state.spans, *state.traces]} == {"clinic app"}
    finally:
        server.shutdown()
        server.server_close()


def test_no_opik_is_said_quickly_and_with_the_usual_address(tmp_path, monkeypatch, capsys):
    """Three dead ports took 12 seconds on Windows, one after another, and the last one was blamed."""
    import socket
    import time

    from swarm.evals import opik_bridge

    free = []
    for _ in range(3):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free.append(s.getsockname()[1])
    dead = (f"http://127.0.0.1:{free[0]}/api", f"http://localhost:{free[1]}/api", f"http://127.0.0.1:{free[2]}")
    monkeypatch.delenv("OPIK_URL_OVERRIDE", raising=False)
    monkeypatch.setattr(opik_bridge, "DEFAULT_CANDIDATE_URLS", dead)
    monkeypatch.setattr(OpikClient, "_discover_docker_urls", classmethod(lambda cls: []))
    began = time.monotonic()
    client, ping = OpikClient.auto_detect()
    assert time.monotonic() - began < 4
    assert not ping["ok"] and client.base_url == ping["url"] == dead[0]
    assert ping["tried"] == list(dead)


def test_opik_is_found_on_a_later_address_and_in_docker(monkeypatch):
    from swarm.evals import opik_bridge

    server, base_url, _ = _start_mock_opik()
    try:
        monkeypatch.delenv("OPIK_URL_OVERRIDE", raising=False)
        monkeypatch.setattr(OpikClient, "_discover_docker_urls", classmethod(lambda cls: []))
        monkeypatch.setattr(opik_bridge, "DEFAULT_CANDIDATE_URLS", ("http://127.0.0.1:9/api", base_url))
        assert OpikClient.auto_detect()[1]["url"] == base_url
        monkeypatch.setattr(opik_bridge, "DEFAULT_CANDIDATE_URLS", ("http://127.0.0.1:9/api",))
        monkeypatch.setattr(OpikClient, "_discover_docker_urls", classmethod(lambda cls: [base_url]))
        client, ping = OpikClient.auto_detect(project="clinic")
        assert ping["ok"] and client.base_url == base_url and client.project == "clinic"
        # the address the user gives comes before the others
        monkeypatch.setattr(opik_bridge, "DEFAULT_CANDIDATE_URLS", (base_url.replace("127.0.0.1", "localhost"),))
        assert OpikClient.auto_detect(base_url)[0].base_url == base_url
    finally:
        server.shutdown()
        server.server_close()


def test_a_web_app_on_the_same_port_is_not_opik(monkeypatch):
    """A Vite app uses port 5173 too and answers every address with its page."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>my shop</title>")

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert not OpikClient(f"http://127.0.0.1:{server.server_address[1]}/api").ping()["ok"]
    finally:
        server.shutdown()
        server.server_close()
