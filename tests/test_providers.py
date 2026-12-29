"""Every provider in the list loads and answers (from a stand-in server), and an unknown price is never $0."""

import asyncio
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic_ai import Agent

from swarm import auth, catalog, costs, providers
from swarm.tools import mcp_client

ANSWERS = {
    "/v1/messages": {"id": "m", "type": "message", "role": "assistant", "model": "m", "stop_reason": "end_turn", "stop_sequence": None,
                     "content": [{"type": "text", "text": "hello"}], "usage": {"input_tokens": 3, "output_tokens": 2}},
    ":generateContent": {"candidates": [{"content": {"role": "model", "parts": [{"text": "hello"}]}, "finishReason": "STOP"}],
                         "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5}, "modelVersion": "m"},
    "/chat/completions": {"id": "c", "object": "chat.completion", "created": 1, "model": "m",
                          "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hello"}}],
                          "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
}


@pytest.fixture
def server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = self.path.split("?")[0]
            seen.append((path, str(dict(self.headers))))
            body = json.dumps(next(v for k, v in ANSWERS.items() if path.endswith(k))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}", seen
    s.shutdown()
    s.server_close()


NATIVE = sorted(providers._NATIVE)


@pytest.mark.parametrize("name", NATIVE)
def test_a_provider_answers_with_the_key_it_was_given(name, server, monkeypatch):
    url, seen = server
    keys, _, (module, cls) = providers._NATIVE[name]
    for p in providers._NATIVE.values():
        for k in p[0]:
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv(keys[0], "planted-key")
    provider = getattr(__import__(f"pydantic_ai.providers.{module}", fromlist=[cls]), cls)
    made = provider.__init__
    if name in ("deepseek", "together", "fireworks"):       # their address can't be set
        monkeypatch.setattr(provider, "_create_openai_client", lambda self, base_url, **k: made_client(self, base_url=url, **k), raising=True)
        from pydantic_ai.providers.openai import OpenAIProvider
        made_client = OpenAIProvider._create_openai_client
    else:
        monkeypatch.setattr(provider, "__init__", lambda self, **k: made(self, base_url=url, **k))

    async def ask():
        return (await Agent(providers.make_model(f"{name}:some-model")).run("hi")).output

    assert asyncio.run(asyncio.wait_for(ask(), 60)) == "hello"
    assert len(seen) == 1 and "planted-key" in seen[0][1]


@pytest.mark.parametrize("name", NATIVE)
def test_a_missing_key_is_named(name, monkeypatch):
    for k in providers._NATIVE[name][0]:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ValueError, match=providers._NATIVE[name][0][0]):
        providers.make_model(f"{name}:x")


def test_every_offered_provider_can_be_loaded():
    own = {"openrouter", "openai", "ollama", "compat", "opencode", "opencode-go", *providers._BY_ADDRESS}
    for p in auth.PROVIDERS:
        assert p.id in own or p.id in providers._NATIVE, p.id
        assert all(providers.resolve(m.spec)[0] == p.id for m in p.models)


def test_the_old_name_of_gemini_still_works(tmp_path, monkeypatch):
    assert providers.resolve("google-gla:gemini-2.5-pro") == ("google", "gemini-2.5-pro")
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text('{"google-gla": {"api_key": "k"}}', encoding="utf-8")
    assert auth.load_auth() == {"google": {"api_key": "k"}}


# ---------------------------------------------------------------- prices ---

@pytest.fixture
def listed(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    models = {"a/cheap": {"prompt": "0.000001", "completion": "0.000002", "input_cache_read": "0.0000001"},
              "a/varies": {"prompt": "-1", "completion": "-1"}, "a/odd": {}, "a/zero": {"prompt": "0", "completion": "0"},
              "anthropic/claude-sonnet-4.6": {"prompt": "0.000003", "completion": "0.000015"},
              "openai/gpt-4.1": {"prompt": "0.000009", "completion": "0.000009"}}
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "openrouter_models.json").write_text(json.dumps(
        {"fetched_at": 1, "data": {"data": [{"id": k, "pricing": v} for k, v in models.items()]}}), encoding="utf-8")


def test_prices_come_from_the_list(listed):
    assert costs.pricing_for("a/cheap") == (1.0, 2.0, 0.1)
    assert costs.pricing_for("anthropic:claude-sonnet-4-6") == costs.pricing_for("anthropic:claude-sonnet-4-6-20260101") == (3.0, 15.0, 3.0)
    assert costs.pricing_for("openai:gpt-4.1") == (9.0, 9.0, 9.0)             # the list wins over what is written in the code
    assert costs.pricing_for("openai:gpt-4.1-mini") == (0.4, 1.6, 0.1)
    assert costs.estimate_cost("a/cheap", input_tokens=1_000_000, output_tokens=500_000, cached_tokens=1_000_000) == (1.1, 0.9)


def test_an_unknown_price_is_not_zero(listed):
    for name in ("a/varies", "a/odd", "a/new", "nvidia/nemotron-9", "anthropic:claude-opus-9", "groq:llama", "compat:my-gpt-4.1", ""):
        assert costs.pricing_for(name) is None, name
    for name in ("a/new:free", "openrouter/free", "a/zero", "ollama:qwen3:8b", "test", "a/cheap via @omar"):
        assert costs.pricing_for(name) == costs.FREE, name


def test_what_is_not_known_is_said():
    assert costs.spend(0.5, 0) == "$0.5000"
    assert costs.spend(0.5, 2) == "$0.5000 + 2 calls with an unknown price"
    assert costs.spend(0.0, 1) == "unknown (1 call with an unknown price)"


def test_no_list_or_a_broken_one_is_no_problem(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    assert catalog.openrouter_prices() == {}
    (tmp_path / "cache").mkdir()
    for text in ("", "[]", '{"data": 3}', '{"data": {"data": [3, {"id": "x"}]}}'):
        (tmp_path / "cache" / "openrouter_models.json").write_text(text, encoding="utf-8")
        assert catalog.openrouter_prices() == {}


# ------------------------------------------------- keys and MCP servers ---

def test_an_mcp_server_gets_no_keys_but_the_named_ones(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "planted-1")
    monkeypatch.setenv("API_KEY", "planted-2")
    monkeypatch.setenv("MY_TOKEN", "planted-3")
    monkeypatch.setenv("SOME_SETTING", "kept")
    got = {}

    class Transport:
        def __init__(self, command, args, env, cwd, **more):
            got.update(env)
    monkeypatch.setattr("fastmcp.client.transports.StdioTransport", Transport)
    monkeypatch.setattr("pydantic_ai.mcp.MCPToolset", lambda *a, **k: None)
    spec = mcp_client.MCPServerSpec(name="x", kind="stdio", target="x", command="x", env={"NAMED_TOKEN": "yes"})
    spec.build_toolset()
    assert not [v for v in got.values() if "planted" in v]
    assert got["SOME_SETTING"] == "kept" and got["NAMED_TOKEN"] == "yes" and got.get("PATH", got.get("Path")) == os.environ["PATH"]
    note = spec.kept_back()
    assert "MY_TOKEN" in note and "planted" not in note and "ANTHROPIC" not in note


def test_a_server_that_needs_a_secret_says_how_to_give_it(monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "planted")

    async def go():
        client = mcp_client.ManagedMCPClient(mcp_client.MCPServerSpec(
            name="x", kind="stdio", target="x", command=sys.executable, args=["-c", "import os; os.environ['MY_TOKEN']"]))
        assert not await client.connect(20)
        return client.last_error

    error = asyncio.run(go())
    assert "MY_TOKEN" in error and "planted" not in error
    assert subprocess.run([sys.executable, "-c", "import os; os.environ['MY_TOKEN']"]).returncode == 0      # it is set here
