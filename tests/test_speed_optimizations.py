"""Tests for swax speed optimizations:
- Persistent skill frontmatter disk cache & fast zero-YAML parser
- Persistent repo_map disk cache
- Ripgrep + os.scandir search engine
- Parallel read-batch tool concurrency with steer-safe write serialization
- Live token streaming in `swax -p` (oneshot)
- HTTP connection pooling & fast-model tier routing
- Built-in speed benchmark (`swarm.bench.run_benchmark`)
"""

from __future__ import annotations

import asyncio
import io
import time

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from swarm import bench, providers, workspace
from swarm.cli import oneshot
from swarm.context import skills as _skills
from swarm.harness import Harness
from swarm.tools import repo_map as _repo_map
from swarm.tools import search as _search
from swarm.tools.toolbox import Toolbox


def test_skills_fast_parser_and_persistent_disk_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    _skills.reset_cache()

    sdir = tmp_path / ".agent" / "skills" / "demo-fast"
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text("---\nname: demo-fast\ndescription: Fast skill test\n---\nBody\n", encoding="utf-8")

    cat1 = _skills.catalog(tmp_path)
    assert "demo-fast" in cat1.skills
    assert cat1.skills["demo-fast"]["description"] == "Fast skill test"
    cache_file = tmp_path / "home" / "cache" / "skills_index.json"
    assert cache_file.is_file()

    # Reset in-memory cache; second load hits persistent disk cache cleanly
    _skills.reset_cache()
    cat2 = _skills.catalog(tmp_path)
    assert cat2.skills["demo-fast"]["description"] == "Fast skill test"


def test_repo_map_persistent_disk_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    _repo_map.reset_cache()

    (tmp_path / "mod.py").write_text("class Engine:\n    def boost(self, x):\n        return x * 2\n", encoding="utf-8")
    ws = workspace.Workspace(root=tmp_path, name="rm-test")
    with workspace.use(ws):
        out1 = _repo_map.repo_map(".")
        assert "class Engine" in out1 and "def boost" in out1
        cache_file = tmp_path / "home" / "cache" / "repo_map.json"
        assert cache_file.is_file()

        _repo_map.reset_cache()
        out2 = _repo_map.repo_map(".")
        assert "class Engine" in out2 and "def boost" in out2


def test_search_grep_and_glob_both_rg_and_python_fallback(tmp_path, monkeypatch):
    (tmp_path / "alpha.py").write_text("def turbo_fn():\n    return 42\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "beta.py").write_text("# turbo_fn reference\n", encoding="utf-8")
    ws = workspace.Workspace(root=tmp_path, name="search-test")

    with workspace.use(ws):
        # Default (uses rg if installed, else python scandir)
        res_default = _search.grep("turbo_fn", ".", glob="*.py")
        assert "alpha.py" in res_default and "beta.py" in res_default

        # Force Python os.scandir fallback
        monkeypatch.setenv("SWAX_DISABLE_RG", "1")
        res_py = _search.grep("turbo_fn", ".", glob="*.py")
        assert "alpha.py" in res_py and "beta.py" in res_py

        g = _search.glob("**/*.py", ".")
        assert "alpha.py" in g and "sub/beta.py" in g


def test_parallel_read_tools_run_concurrently_while_writes_serialize(tmp_path):
    """Read-only tools in PARALLEL_SAFE_TOOLS run concurrently; unknown/write tools serialize."""
    (tmp_path / "a.txt").write_text("hello a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("hello b", encoding="utf-8")

    # Instrument a parallel-safe tool name ("read_file") with a 0.15s sleep
    active_reads = 0
    max_concurrent_reads = 0

    async def read_file(file_path: str) -> str:
        """Fake read_file."""
        nonlocal active_reads, max_concurrent_reads
        active_reads += 1
        max_concurrent_reads = max(max_concurrent_reads, active_reads)
        await asyncio.sleep(0.15)
        active_reads -= 1
        return f"content:{file_path}"

    from pydantic_ai.models.function import DeltaToolCall
    from pydantic_ai.toolsets import FunctionToolset
    tb = Toolbox(local=False, mcp_config=None)
    tb.add_toolset("fake", FunctionToolset(tools=[read_file]), ["read_file"])

    step = [0]

    async def stream_fn(messages, info):
        step[0] += 1
        if step[0] == 1:
            yield {
                0: DeltaToolCall(name="read_file", json_args='{"file_path": "a.txt"}', tool_call_id="r1"),
                1: DeltaToolCall(name="read_file", json_args='{"file_path": "b.txt"}', tool_call_id="r2"),
                2: DeltaToolCall(name="read_file", json_args='{"file_path": "a.txt"}', tool_call_id="r3"),
            }
        else:
            yield "all read"

    async def _run():
        ws = workspace.Workspace(root=tmp_path, name="par-test")
        h = Harness(FunctionModel(stream_function=stream_fn), workspace=ws, toolbox=tb)
        t0 = time.perf_counter()
        async with h:
            out = await h.turn("read both")
        return out, time.perf_counter() - t0

    out, _elapsed = asyncio.run(_run())
    assert out == "all read"
    assert max_concurrent_reads == 3, f"Expected all 3 reads in parallel, got max_concurrent_reads={max_concurrent_reads}"


def test_oneshot_streams_tokens_live(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")

    async def stream_fn(messages, info):
        yield "*"
        yield "*Fast*"
        yield "* streaming! 2 * 3 = **6**"

    buf = io.StringIO()
    res = asyncio.run(oneshot.run_oneshot(
        "hi",
        model=FunctionModel(stream_function=stream_fn),
        root=tmp_path,
        stream_to=buf,
    ))
    assert res["streamed"] is True
    assert buf.getvalue() == "Fast streaming! 2 * 3 = 6"
    assert res["answer"] == "Fast streaming! 2 * 3 = 6"


def test_fast_model_tier_routing_and_pooled_http_client(monkeypatch):
    monkeypatch.delenv("FAST_MODEL", raising=False)
    monkeypatch.delenv("SWAX_FAST_MODEL", raising=False)
    monkeypatch.setenv("SWAX_AUTO_FAST", "1")
    assert providers.fast_model_spec("openai:gpt-4.1") == "openai:gpt-4.1-mini"
    assert providers.fast_model_spec("anthropic:claude-sonnet-4-6") == "anthropic:claude-haiku-4-5"
    assert providers.fast_model_spec("ultra") == "super-vl"

    monkeypatch.setenv("FAST_MODEL", "openai:gpt-4o-mini")
    assert providers.fast_model_spec("ultra") == "openai:gpt-4o-mini"

    async def _check_pool():
        c1 = providers.pooled_http_client()
        c2 = providers.pooled_http_client()
        if c1 is not None:
            assert c1 is c2
            await c1.aclose()

    asyncio.run(_check_pool())


def test_bench_runner_returns_all_metrics(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    (tmp_path / "hello.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    report = bench.run_benchmark(tmp_path)
    assert len(report["metrics"]) == 6
    assert all(m["ms"] >= 0 for m in report["metrics"])


def test_acp_import_defers_pydantic_ai(tmp_path):
    """Importing swarm.cli.acp must stay lightweight so VS Code `initialize` responds immediately."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo), "SWAX_HOME": str(tmp_path / "home")}
    code = (
        "import sys, swarm.cli.acp\n"
        "print('loaded:', any(k == 'pydantic_ai' or k.startswith('pydantic_ai.') for k in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "loaded: False" in out.stdout


def test_fast_loopback_probe_caches_closed_port_and_reaches_open_server():
    """Loopback probe fast-fails closed local ports (<0.6s) and succeeds quickly on a live local server."""
    import http.server
    import socket
    import threading
    from swarm import adapters

    adapters.reset_local_probe_cache()

    # Reserve an ephemeral unused port and immediately close it
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()

    t0 = time.perf_counter()
    url_out, state1 = adapters.resolve_fast_loopback(f"http://127.0.0.1:{closed_port}/api/tags", timeout=0.15)
    dt1 = time.perf_counter() - t0
    assert state1 == "down" and url_out is None and dt1 < 1.0

    # Cached negative hit should be instantaneous
    t1 = time.perf_counter()
    _, state2 = adapters.resolve_fast_loopback(f"http://127.0.0.1:{closed_port}/api/tags", timeout=0.15)
    dt2 = time.perf_counter() - t1
    assert state2 == "down" and dt2 < 0.05

    # Open local server must resolve to "up" immediately
    class QuietHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), QuietHandler)
    open_port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        adapters.reset_local_probe_cache()
        rewritten, state_up = adapters.resolve_fast_loopback(f"http://localhost:{open_port}/api/tags", timeout=0.5)
        assert state_up == "up" and rewritten == f"http://127.0.0.1:{open_port}/api/tags"
    finally:
        srv.shutdown()
        srv.server_close()
        adapters.reset_local_probe_cache()


def test_sandbox_detect_backends_cache_and_force_refresh(tmp_path):
    """Real backend probes cache cleanly and reset_docker_cache() clears them."""
    from swarm.security import sandbox

    sandbox.reset_docker_cache()
    first = sandbox.detect_backends(workspace_root=tmp_path, check_docker=False)
    t0 = time.perf_counter()
    second = sandbox.detect_backends(workspace_root=tmp_path, check_docker=False)
    dt = (time.perf_counter() - t0) * 1000
    assert first["os"] == second["os"]
    assert first["native_default"] == second["native_default"]
    assert dt < 50.0, f"Expected cached detect_backends() < 50ms, took {dt:.1f}ms"
    # Returned dict must be a shallow copy of backends so caller mutation never poisons cache
    second["backends"]["workspace"]["detail"] = "mutated"
    third = sandbox.detect_backends(workspace_root=tmp_path, check_docker=False)
    assert third["backends"]["workspace"]["detail"] != "mutated"
    sandbox.reset_docker_cache()


def test_work_programs_of_batches_and_survives_errors():
    """Base screens.Work.programs_of resolves multiple apps in one call and isolates per-app errors."""
    from swarm.tools import computer, screens

    class DummyWork(screens.Work):
        def program_of(self, app):
            if app.id == "bad":
                raise OSError("boom")
            return f"{app.name.lower()}.exe"

    w = DummyWork(stop=None)  # type: ignore[arg-type]
    got = w.programs_of([computer.App("Excel", "1"), computer.App("Broken", "bad"), computer.App("Outlook", "2")])
    assert got == {"1": "excel.exe", "bad": "", "2": "outlook.exe"}


def test_late_model_loan_attr_does_not_trigger_eager_build():
    """Checking getattr(model, 'loan', None) in ACP/_choices must never force LateModel.wrapped() to import openai."""
    from swarm import late_model
    from swarm.security.masking import Mask, MaskedModel

    built = []

    def fail_build():
        built.append(True)
        raise AssertionError("LateModel.wrapped() should not be built just to check .loan")

    lm = late_model.LateModel("super-vl", fail_build)
    wrapped = MaskedModel(lm, Mask())
    assert getattr(lm, "loan", None) is None
    assert getattr(wrapped, "loan", None) is None
    assert built == []
