"""Models on this computer or on another one in the network: found, connected, and only offered when they can chat."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from swarm import adapters, auth, catalog, local_ai, providers
from swarm.adapters import ADAPTERS

REAL_FETCH, REAL_JSON = adapters.fetch, catalog._get_json


class Server:
    """Answers {path: what} on a free port, and keeps what it was asked."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _do(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(body) if body else None
                outer.asked.append((self.path, body))
                found = outer.answers.get(self.path)
                found = found(body) if callable(found) else found
                code, found = found if isinstance(found, tuple) else (200 if found is not None else 404, found)
                raw = found.encode() if isinstance(found, str) else json.dumps(found if found is not None else {"error": "no"}).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_POST = _do

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.http.server_port
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def serve():
    made = []

    def start(answers):
        made.append(Server(answers))
        return made[-1]
    yield start
    for s in made:
        s.close()


@pytest.fixture(autouse=True)
def own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SWAX_FIND_LOCAL", "1")
    monkeypatch.setattr(adapters, "fetch", REAL_FETCH)
    monkeypatch.setattr(catalog, "_get_json", REAL_JSON)
    for a in ADAPTERS.values():
        if a.local:
            monkeypatch.delenv(a.entry.base_url_env, raising=False)
            monkeypatch.setattr(a, "default", "http://localhost:1/v1")         # nobody answers there
    monkeypatch.setattr(local_ai, "program", lambda: "")
    monkeypatch.setattr(local_ai, "free_memory", lambda: None)              # differs from computer to computer
    monkeypatch.setattr(catalog, "openrouter_models", lambda **_: ([], "OpenRouter: 0 models"))
    adapters.forget_local()
    yield
    adapters.forget_local()


def at(monkeypatch, id, server, path="/v1"):
    monkeypatch.setattr(ADAPTERS[id], "default", f"http://localhost:{server.port}{path}")


OPENAI_LIST = {"object": "list", "data": [{"id": "qwen3-8b", "object": "model"}, {"id": "text-embedding-nomic", "object": "model"}]}
TOOLS, CHAT = ["completion", "tools"], ["completion"]


def ollama(**models):
    """{name: (abilities, window)} as Ollama tells them."""
    def show(body):
        can, window = models[body["model"]]
        if can is None:                             # an old Ollama, which does not say
            return {"model_info": {"general.architecture": "x", "x.context_length": window}}
        info = {"general.architecture": "x", "x.context_length": window} if window else {}
        return {"capabilities": can, "model_info": info}
    return {"/api/tags": {"models": [{"name": n, "model": n, "digest": f"d-{n}-{c}"} for n, c in models.items()]}, "/api/show": show,
            "/api/version": {"version": "0.12.3"}, "/api/ps": {"models": []}}


# ------------------------------------------------------- found by itself ---

@pytest.mark.parametrize("id", ["lmstudio", "vllm", "llamacpp", "jan", "koboldcpp", "gpt4all"])
def test_a_program_that_runs_is_found_without_connecting_it(id, serve, monkeypatch):
    at(monkeypatch, id, serve({"/v1/models": OPENAI_LIST}))
    assert not adapters.ready(id)
    specs = [e.spec for e in catalog.all_models()[0]]
    assert f"{id}:qwen3-8b" in specs and f"{id}:text-embedding-nomic" not in specs
    assert adapters.ready(id)
    assert catalog.parse_choice("local/qwen3") == f"{id}:qwen3-8b"
    model = providers.make_model(f"{id}:qwen3-8b")
    assert str(ADAPTERS[id].default) in str(getattr(model, "wrapped", model).base_url)


@pytest.mark.parametrize("answer", ["<html>my shop</html>", {"detail": "Not Found"}, {"data": []}, {"data": "x"}, [1, 2], (500, {"error": "x"}), (401, {"error": "key"})])
def test_another_program_on_that_port_is_not_taken_for_one(answer, serve, monkeypatch):
    at(monkeypatch, "vllm", serve({"/v1/models": answer}))
    assert adapters.look_around(refresh=True) == [] and not adapters.ready("vllm")
    assert not [e for e in catalog.all_models()[0] if e.provider == "vllm"]


def test_the_model_pool_sees_it_too(serve, monkeypatch):
    from swarm import budget
    at(monkeypatch, "vllm", serve({"/v1/models": OPENAI_LIST}))
    monkeypatch.setattr(budget, "_LOCAL_HEALTH_CACHE", {})
    assert "vllm:qwen3-8b" in [c["spec"] for c in budget.detect_pool_candidates(limit=50)]


def test_it_is_gone_when_the_program_is_closed(serve, monkeypatch):
    s = serve({"/v1/models": OPENAI_LIST})
    at(monkeypatch, "lmstudio", s)
    assert adapters.look_around(refresh=True) == ["lmstudio"]
    s.close()
    assert adapters.look_around(refresh=True) == [] and not adapters.ready("lmstudio")


def test_looking_around_can_be_switched_off(serve, monkeypatch):
    s = serve({"/v1/models": OPENAI_LIST})
    at(monkeypatch, "lmstudio", s)
    adapters.set_enabled("lmstudio", False)
    assert adapters.look_around(refresh=True) == [] and not s.asked
    adapters.set_enabled("lmstudio", True)
    monkeypatch.setenv("SWAX_FIND_LOCAL", "0")
    assert adapters.look_around(refresh=True) == [] and not s.asked


def test_only_this_computer_is_looked_at():
    """swax never knocks on the doors of a network by itself."""
    for a in map(type(ADAPTERS["ollama"]).entry.fget, (a for a in ADAPTERS.values() if a.local)):
        assert a.default_base_url.startswith("http://localhost:")


def test_lm_studio_tells_more_about_its_models(serve, monkeypatch):
    s = serve({"/v1/models": OPENAI_LIST, "/api/v0/models": {"object": "list", "data": [
        {"id": "a", "type": "llm", "max_context_length": 32768, "state": "loaded", "loaded_context_length": 4096, "capabilities": ["tool_use"]},
        {"id": "b", "type": "vlm", "max_context_length": 8192, "state": "not-loaded"}, {"id": "nomic", "type": "embeddings", "max_context_length": 2048}]}})
    at(monkeypatch, "lmstudio", s)
    found = {m.id: m for m in ADAPTERS["lmstudio"].models()}
    assert set(found) == {"a", "b"} and found["a"].tools and found["a"].context == 32768 and found["b"].vision
    assert catalog.window("lmstudio:a") == 4096                     # what it was loaded with counts


def test_llama_cpp_tells_the_room_it_was_started_with(serve, monkeypatch):
    at(monkeypatch, "llamacpp", serve({"/v1/models": OPENAI_LIST, "/props": {"default_generation_settings": {"n_ctx": 8192}}}))
    assert catalog.window("llamacpp:qwen3-8b") == 8192


# ------------------------------------------------------ on another computer ---

@pytest.mark.parametrize("typed", ["HOST", "http://HOST", "http://HOST/", "http://HOST/v1", "http://HOST/v1/", "  HOST/v1 ", "http://HOST/api"])
def test_an_address_may_be_typed_the_way_people_write_it(typed, serve, monkeypatch):
    s = serve(ollama(**{"m:1b": (TOOLS, 32768)}))
    adapters.connect("ollama", base_url=typed.replace("HOST", f"127.0.0.1:{s.port}"))
    assert ADAPTERS["ollama"].address() == f"http://127.0.0.1:{s.port}/v1"
    assert "ollama:m:1b" in [e.spec for e in catalog.all_models()[0]]
    model = providers.make_model("ollama:m:1b")
    assert str(getattr(model, "wrapped", model).base_url).rstrip("/") == f"http://127.0.0.1:{s.port}/v1"


@pytest.mark.parametrize("id, typed, is_", [
    ("ollama", "192.168.1.50", "http://192.168.1.50:11434/v1"), ("ollama", "gpu-box", "http://gpu-box:11434/v1"),
    ("ollama", "http://gpu-box.local", "http://gpu-box.local:11434/v1"), ("lmstudio", "10.0.0.7", "http://10.0.0.7:1234/v1"),
    ("ollama", "https://ai.example.com", "https://ai.example.com/v1"), ("ollama", "https://ai.example.com/ollama/v1", "https://ai.example.com/ollama/v1"),
    ("ollama", "[fd00::5]:11434", "http://[fd00::5]:11434/v1"), ("ollama", "0.0.0.0:11434", "http://localhost:11434/v1"),
    ("compat", "https://x.example.com/api", "https://x.example.com/api")])
def test_what_is_missing_in_an_address_is_added(id, typed, is_):
    assert adapters.neat_address(id, typed) == is_


def test_an_address_from_the_environment_is_completed_too(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://192.168.1.50:11434")
    assert ADAPTERS["ollama"].address() == "http://192.168.1.50:11434/v1"
    model = providers.make_model("ollama:m")
    assert str(getattr(model, "wrapped", model).base_url).rstrip("/") == "http://192.168.1.50:11434/v1"


def test_the_guard_still_refuses_what_it_refused():
    with pytest.raises(ValueError):
        adapters.connect("ollama", base_url="169.254.169.254")
    with pytest.raises(ValueError):
        adapters.connect("ollama", base_url="file:///etc/passwd")


def test_another_computer_that_does_not_answer_says_what_to_do_there(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.2:1")
    monkeypatch.setattr(local_ai, "on_this_computer", lambda: False)
    said = local_ai.hint()
    assert "OLLAMA_HOST" in said and "127.0.0.2" in said and "firewall" in said
    assert ADAPTERS["ollama"].test().state == adapters.FAILED and "OLLAMA_HOST" in adapters.status("ollama").detail


def test_without_any_ollama_it_says_that_it_may_be_elsewhere():
    assert local_ai.state() == "absent" and "another computer" in local_ai.hint() and "/provider connect ollama" in local_ai.hint()
    with pytest.raises(catalog.Unknown, match="another computer"):
        catalog.parse_choice("local/qwen")


# ------------------------------------------------- what an Ollama model can ---

def test_models_that_cannot_chat_are_not_offered(serve, monkeypatch):
    s = serve(ollama(**{"good:8b": (TOOLS, 32768), "talks:1b": (CHAT, 2048), "embed": (["embedding"], 2048), "speech": (CHAT, None),
                        "old": (None, 4096), "thinks": ([*TOOLS, "thinking", "vision"], 40960)}))
    at(monkeypatch, "ollama", s)
    found = {e.info.id: e for e in catalog.ollama_models()}
    assert set(found) == {"good:8b", "talks:1b", "old", "thinks"}
    assert found["good:8b"].info.tools is True and found["good:8b"].info.context == 32768
    assert found["talks:1b"].info.tools is False and "no tools" in found["talks:1b"].note
    assert found["old"].info.tools is None and "no tools" not in found["old"].note
    assert found["thinks"].info.vision and found["thinks"].info.reasoning
    asked = sum(p == "/api/show" for p, _ in s.asked)
    catalog.ollama_models(refresh=True)
    assert sum(p == "/api/show" for p, _ in s.asked) == asked        # the same file is asked about once


def test_a_list_is_still_shown_when_nothing_more_is_said(serve, monkeypatch):
    s = serve({"/api/tags": {"models": [{"name": "a"}, {"model": "b"}, "junk"]}, "/api/show": (500, {"error": "x"})})
    at(monkeypatch, "ollama", s)
    assert [e.info.id for e in catalog.ollama_models()] == ["a", "b"]


# --------------------------------------------------- installed, not running ---

def test_an_ollama_that_is_not_running_is_told_and_started(serve, monkeypatch):
    monkeypatch.setattr(local_ai, "program", lambda: "C:/x/ollama.exe")
    monkeypatch.setattr(local_ai, "as_a_service", lambda: False)
    assert local_ai.state() == "stopped" and "/provider start ollama" in local_ai.hint()
    assert "not running" in catalog.all_models()[1]
    started = []

    def popen(command, **how):
        started.append((command, how["env"]))
        at(monkeypatch, "ollama", serve(ollama(**{"m": (TOOLS, 32768)})))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-invented")
    monkeypatch.setattr(local_ai.subprocess, "Popen", popen)
    ok, said = local_ai.start(seconds=5)
    assert ok and "1 model" in said and local_ai.state() == "running"
    assert started[0][0] == ["C:/x/ollama.exe", "serve"] and "OPENAI_API_KEY" not in started[0][1]
    ok, said = local_ai.start(seconds=5)
    assert ok and len(started) == 1                                 # it runs already


def test_it_is_not_started_when_it_cannot_be(monkeypatch):
    def popen(*_, **__):
        raise AssertionError("started")
    monkeypatch.setattr(local_ai.subprocess, "Popen", popen)
    assert local_ai.start(seconds=0.2)[0] is False                  # not installed
    monkeypatch.setattr(local_ai, "program", lambda: "/usr/bin/ollama")
    monkeypatch.setattr(local_ai, "as_a_service", lambda: True)     # its models belong to another user of the system
    ok, said = local_ai.start(seconds=0.2)
    assert not ok and "systemctl start ollama" in said
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://192.0.2.7:11434")
    monkeypatch.setattr(local_ai, "state", lambda **_: "unreachable")
    assert local_ai.start(seconds=0.2)[0] is False                  # another computer


def test_one_that_ends_at_once_is_said(monkeypatch):
    monkeypatch.setattr(local_ai, "program", lambda: "ollama")
    monkeypatch.setattr(local_ai, "as_a_service", lambda: False)

    class Gone:
        def poll(self):
            return 1
    monkeypatch.setattr(local_ai.subprocess, "Popen", lambda *_, **__: Gone())
    ok, said = local_ai.start(seconds=3)
    assert not ok and "ended" in said


def test_the_terminal_says_what_is_wrong_with_it(serve, monkeypatch):
    from swarm.cli import app
    told = []
    monkeypatch.setattr(app.ui, "info", told.append)
    app.cmd_provider("status ollama")
    assert "another computer" in told[0]
    at(monkeypatch, "ollama", serve(ollama(a=(TOOLS, 32768), b=(CHAT, 2048))))
    app.cmd_provider("status ollama")
    assert "another computer" not in told[1]


def test_start_is_a_word_of_the_command_and_of_the_editor(monkeypatch):
    import asyncio

    from swarm.cli import acp, app
    said = []
    monkeypatch.setattr(local_ai, "start", lambda **_: (True, "Ollama is running, with 2 models."))
    monkeypatch.setattr(app.ui, "ok", said.append)
    app.cmd_provider("start ollama")
    assert said == ["Ollama is running, with 2 models."]
    warned = []
    monkeypatch.setattr(app.ui, "warn", warned.append)
    app.cmd_provider("start groq")
    assert len(said) == 1 and "Ollama" in warned[0]
    answer = asyncio.run(acp.ACPServer.provider(acp.ACPServer.__new__(acp.ACPServer), {"do": "start", "id": "ollama"}))
    assert answer["said"] == "Ollama is running, with 2 models." and answer["started"] is True
    assert all("canStart" in p for p in answer["providers"])
