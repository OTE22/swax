"""Providers: testing a key, their lists of models, /provider, /list, /model and completion. The provider is a small server here."""

from __future__ import annotations

import ast
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from swarm import adapters, auth, catalog
from swarm.adapters import ADAPTERS, Adapter, Model, OpenCode, Refusal
from swarm.adapters import fetch as real_fetch
from swarm.catalog import _get_json as real_get_json
from swarm.cli import app as cli_app
from swarm.cli import completion, models_ui
from swarm.cli.docs import COMMAND_DOCS

KEY = "sk-invented-0123456789"
OPENROUTER = {"data": [
    {"id": "openai/gpt-4.1", "name": "OpenAI: GPT-4.1", "pricing": {"prompt": "0.000002", "completion": "0.000008"}, "context_length": 1000000,
     "supported_parameters": ["tools"], "architecture": {"input_modalities": ["text", "image"]}},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "name": "NVIDIA: Nemotron 3 Ultra (free)", "pricing": {"prompt": "0", "completion": "0"}},
    {"id": "openrouter/auto", "name": "Auto Router", "pricing": {"prompt": "-1", "completion": "-1"}},
]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    for p in auth.PROVIDERS:
        for var in (p.env_var, *p.alt_env_vars, p.base_url_env):
            if var:
                monkeypatch.setenv(var, "")         # and gone again after the test, whatever swax puts there
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    return tmp_path


@pytest.fixture
def server(monkeypatch):
    """`server.say[path] = (status, body, headers)`; `server.asked` is what came in."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            n = int(self.headers.get("Content-Length") or 0)
            srv.asked.append((self.command, self.path, dict(self.headers), json.loads(self.rfile.read(n)) if n else None))
            status, body, headers = (*srv.say.get(self.path, (404, {})), {})[:3]
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for k, v in {"Content-Length": str(len(raw)), **headers}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)
        do_POST = do_GET

        def log_message(self, *_):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    srv.asked, srv.say, srv.url = [], {}, f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(adapters, "fetch", real_fetch)
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def groq(home, server, monkeypatch):
    monkeypatch.setattr(ADAPTERS["groq"], "default", server.url)
    adapters.connect("groq", api_key=KEY)
    return server


@pytest.fixture
def openrouter_list(home):
    path = catalog._cache_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fetched_at": time.time(), "data": OPENROUTER}), encoding="utf-8")


@pytest.fixture
def said(monkeypatch):
    out = []
    for level in ("info", "ok", "warn", "error"):
        monkeypatch.setattr(cli_app.ui, level, lambda text, level=level: out.append(f"{level}: {text}"))
    monkeypatch.setattr(cli_app.ui.console, "print", lambda *a, **k: out.append(" ".join(map(str, a))))
    return out


# ------------------------------------------------------------------ status ---

def test_connected_only_after_a_real_test(groq):
    assert adapters.status("groq").state == adapters.UNTESTED
    groq.say["/models"] = (200, {"data": [{"id": "llama-x", "context_window": 131072}]})
    assert ADAPTERS["groq"].test().state == adapters.CONNECTED == adapters.status("groq").state
    assert groq.asked[-1][2]["Authorization"] == f"Bearer {KEY}"
    adapters.connect("groq", api_key="sk-another-one")          # a new key is not proven by the old test
    assert adapters.status("groq").state == adapters.UNTESTED


@pytest.mark.parametrize("answer, state, detail", [
    ((401, {"error": "bad"}), adapters.REFUSED, "HTTP 401"),
    ((403, {}), adapters.REFUSED, "HTTP 403"),
    ((400, {"error": {"message": "API key not valid"}}), adapters.REFUSED, "HTTP 400"),
    ((402, {}), adapters.EXHAUSTED, ""),
    ((429, {"error": {"code": "insufficient_quota"}}), adapters.EXHAUSTED, ""),
    ((429, {}, {"Retry-After": "7"}), adapters.LIMITED, "try again in 7 s"),
    ((500, {}), adapters.FAILED, "HTTP 500"),
    ((200, b"<html>"), adapters.FAILED, "the answer is not JSON, so this may be a wrong address"),
    ((200, {"data": "no list"}), adapters.FAILED, "the answer is not a list of models"),
])
def test_what_an_answer_means(groq, answer, state, detail):
    groq.say["/models"] = answer
    got = ADAPTERS["groq"].test()
    assert (got.state, got.detail) == (state, detail)
    assert KEY not in adapters._status_file().read_text(encoding="utf-8")


def test_nobody_answers(groq, monkeypatch):
    monkeypatch.setattr(ADAPTERS["groq"], "default", "http://127.0.0.1:9")
    got = ADAPTERS["groq"].test()
    assert got.state == adapters.FAILED and KEY not in got.detail


def test_the_key_does_not_follow_a_redirect(groq):
    groq.say["/models"] = (302, {}, {"Location": groq.url + "/elsewhere"})
    assert ADAPTERS["groq"].test().state == adapters.FAILED
    assert [a[1] for a in groq.asked] == ["/models"]


def test_cloud_metadata_addresses_are_refused(home):
    with pytest.raises(ValueError):
        adapters.connect("compat", api_key=KEY, base_url="http://169.254.169.254/v1")
    with pytest.raises(Refusal):
        real_fetch("http://169.254.169.254/latest")


def test_disable_keeps_the_key_and_connect_turns_it_on(groq):
    from swarm.providers import make_model
    adapters.set_enabled("groq", False)
    assert adapters.status("groq").state == adapters.DISABLED and not adapters.ready("groq") and ADAPTERS["groq"].test().state == adapters.DISABLED
    with pytest.raises(ValueError, match="switched off"):
        make_model("groq:llama-x")
    assert ADAPTERS["groq"].key() == KEY and groq.asked == []
    adapters.connect("groq", api_key=KEY)
    assert adapters.ready("groq")


def test_not_configured(home):
    assert {adapters.status(p).state for p in ("openai", "compat", "lmstudio", "vllm", "opencode")} == {adapters.MISSING}
    adapters.connect("lmstudio", base_url="http://localhost:4321/v1")
    assert adapters.ready("lmstudio") and ADAPTERS["lmstudio"].address() == "http://localhost:4321/v1"


def test_a_provider_is_registered_once():
    with pytest.raises(ValueError, match="twice"):
        adapters.register(Adapter("groq"))
    assert set(ADAPTERS) == set(auth.PROVIDER_BY_ID) and len(auth.PROVIDERS) == len(auth.PROVIDER_BY_ID)


def test_openrouter_is_tested_with_the_account_not_the_public_list(home, server, monkeypatch):
    monkeypatch.setattr(ADAPTERS["openrouter"], "default", server.url)
    adapters.connect("openrouter", api_key=KEY)
    server.say["/key"] = (401, {})
    assert ADAPTERS["openrouter"].test().state == adapters.REFUSED
    server.say["/key"] = (200, {"data": {"usage": 1.5, "limit": 10, "limit_remaining": 8.5}})
    assert ADAPTERS["openrouter"].test().state == adapters.CONNECTED
    assert ADAPTERS["openrouter"].usage() == [("Used", "$1.5000"), ("Limit of this key", "$10.0000"), ("Left", "$8.5000")]


def test_an_open_list_does_not_prove_the_key(home, server, monkeypatch):
    monkeypatch.setattr(ADAPTERS["nvidia"], "default", server.url)
    adapters.connect("nvidia", api_key=KEY)
    server.say["/models"] = (200, {"data": [{"id": "meta/llama-x"}]})
    assert ADAPTERS["nvidia"].test().state == adapters.UNTESTED
    server.say["/chat/completions"] = (200, {"choices": []})
    assert ADAPTERS["nvidia"].test("meta/llama-x").state == adapters.CONNECTED
    assert server.asked[-1][3] == {"model": "meta/llama-x", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 1}


# ------------------------------------------------------------- their lists ---

def test_openrouter_prices_names_and_classes():
    gpt, ultra, auto = (ADAPTERS["openrouter"].model(m) for m in OPENROUTER["data"])
    assert (gpt.name, gpt.tier, round(gpt.input, 6), round(gpt.output, 6), gpt.tools, gpt.vision, gpt.reasoning) == ("GPT-4.1", "paid", 2, 8, True, True, False)
    assert (ultra.name, ultra.tier) == ("Nemotron 3 Ultra", "free")
    assert (auto.tier, auto.input, auto.note) == ("paid", None, "price varies")


def zen(api="messages", **more):
    return {"id": "m1", "name": "Model One", "type": "chat", "recommended_api": api, "api": {api: {"base_url": "https://opencode.ai/inference/anthropic/v1"}},
            "cost": {"text": {"input": {"price": 3}, "output": {"price": 15}}}, "limit": {"context": 200000}, **more}


def test_opencode_models():
    a = OpenCode("opencode")
    assert (a.model(zen()).tier, a.model(zen()).input, a.model(zen()).api) == ("paid", 3, "messages")
    assert a.model(zen(type="image")) is None and a.model(zen("interactions")) is None
    assert a.model(zen(api="x")) is None
    assert a.model({**zen(), "api": {"messages": {"base_url": "https://evil.example/v1"}}}) is None      # it would get the key
    assert OpenCode("opencode-go", tier="plan").model(zen()).tier == "plan"                              # a plan is not free
    assert a.model({**zen(), "cost": {}}).tier == "unknown"


def test_google_and_anthropic_lists():
    g = ADAPTERS["google"].model({"name": "models/gemini-x", "displayName": "Gemini X", "supportedGenerationMethods": ["generateContent"], "inputTokenLimit": 10})
    assert (g.id, g.name, g.context, g.tier) == ("gemini-x", "Gemini X", 10, "unknown")
    assert ADAPTERS["google"].model({"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]}) is None
    assert ADAPTERS["anthropic"].model({"id": "claude-x", "display_name": "Claude X"}).name == "Claude X"


def test_a_list_is_kept_and_an_old_one_is_better_than_none(groq):
    groq.say["/models"] = (200, {"data": [{"id": "llama-x"}, {"id": "whisper", "type": "audio"}]})
    assert [m.id for m in catalog.provider_models("groq")[0]] == ["llama-x"]
    assert adapters.status("groq").state == adapters.CONNECTED      # this list needs the key
    catalog.provider_models("groq")
    assert len(groq.asked) == 1
    groq.say["/models"] = (500, {})
    models, problem = catalog.provider_models("groq", refresh=True)
    assert [m.id for m in models] == ["llama-x"] and "Groq: connection failed" in problem and "hours ago" in problem
    groq.say["/models"] = (401, {})
    catalog.provider_models("groq", refresh=True)
    assert adapters.status("groq").state == adapters.REFUSED
    assert KEY not in catalog._list_file("groq").read_text(encoding="utf-8")


def test_list_has_the_models_of_connected_providers(groq, openrouter_list):
    groq.say["/models"] = (200, {"data": [{"id": "llama-x", "context_window": 131072}]})
    found = {e.spec: e for e in catalog.all_models()[0]}
    assert found["groq:llama-x"].tier == "unknown" and "131k ctx" in found["groq:llama-x"].note
    assert "groq:llama-3.3-70b-versatile" not in found              # hand-picked, but Groq doesn't list it
    assert "ultra" in found and found["ultra"].label == "Nemotron 3 Ultra"
    assert not any(e.provider == "ollama" for e in found.values())  # it is not running here


# ----------------------------------------------- names, and what was typed ---

def test_full_names(home, openrouter_list):
    assert catalog.full_name("ultra") == ("Nemotron 3 Ultra", "OpenRouter")
    assert catalog.full_name("openai:gpt-4.1") == ("GPT-4.1", "OpenAI")         # the same model in OpenRouter's list
    assert catalog.full_name("openrouter:openai/gpt-4.1:nitro") == ("GPT-4.1", "OpenRouter")
    assert catalog.full_name("groq:something-9b") == ("Name not published (id: something-9b)", "Groq")
    assert catalog.full_name("ollama:qwen3:8b") == ("qwen3:8b", "Ollama (Local)")
    assert catalog.describe("openai/gpt-4.1 via @sam") == ("GPT-4.1", "OpenRouter, borrowed from @sam")


@pytest.mark.parametrize("typed, spec", [
    ("ultra", "ultra"), ("openai:gpt-4.1", "openai:gpt-4.1"), ("openrouter/openai/gpt-4.1", "openrouter:openai/gpt-4.1"),
    ("openai/gpt-4.1", "openrouter:openai/gpt-4.1"), ("openrouter/auto", "openrouter:openrouter/auto"), ("groq/llama-x", "groq:llama-x"),
    ("nvidia/something:free", "openrouter:nvidia/something:free"), ("nvidia/meta/llama-x", "nvidia:meta/llama-x"),
    ("someone/new-model", "someone/new-model"), ("openai/gpt-9", "openai:gpt-9"),
])
def test_what_can_be_typed(home, openrouter_list, typed, spec):
    assert catalog.parse_choice(typed) == spec


def test_what_can_not_be_typed(home, openrouter_list, monkeypatch):
    for text, says in (("gpt-4.0", "Did you mean openrouter:openai/gpt-4.1?"), ("two words", "no spaces"), ("nobody:x", "no provider 'nobody'"),
                       ("default", "No default model"), ("local/x", "No local model")):
        with pytest.raises(catalog.Unknown, match=says.replace("?", r"\?")):
            catalog.parse_choice(text)
    monkeypatch.setattr(catalog, "_local_specs", lambda: ["ollama:qwen3:8b", "ollama:gemma:latest", "ollama:qwen2:7b"])
    assert catalog.parse_choice("local/gemma") == "ollama:gemma:latest" and catalog.parse_choice("local/qwen3") == "ollama:qwen3:8b"
    with pytest.raises(catalog.Unknown, match="Several"):
        catalog.parse_choice("local/qwen")
    auth.save_default_model("ultra")
    assert catalog.parse_choice("default") == "ultra"


# ---------------------------------------------------------------- commands ---

@pytest.fixture
def running(home, monkeypatch, openrouter_list):
    """A runner that switches models like the real one: a missing key is an error."""
    from types import SimpleNamespace

    from swarm.providers import display_name, make_model
    r = SimpleNamespace(harness=SimpleNamespace(model_name="openai/gpt-4.1"), running=False)

    def send(kind, spec):
        make_model(spec)
        r.harness.model_name = display_name(spec)
        return r.harness.model_name
    r.send = send
    monkeypatch.setattr(cli_app, "runner", r)
    monkeypatch.setattr(cli_app, "busy", lambda: False)
    monkeypatch.setattr(cli_app.ui, "INTERACTIVE", False)
    return r


def test_model_says_only_name_and_provider(running, said, monkeypatch):
    import io
    from rich.console import Console
    buf = io.StringIO()
    monkeypatch.setattr(cli_app.ui, "console", Console(file=buf, width=120, color_system=None, highlight=False))
    cli_app.handle_command("/model")
    out = buf.getvalue()
    assert "Current Model" in out and "GPT-4.1" in out and "Provider" in out and "OpenRouter" in out
    running.harness.model_name = ""
    said.clear()
    cli_app.handle_command("/model")
    assert said == ["info: No model selected"]


def test_switching(running, said, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    cli_app.handle_command("/model openrouter/nvidia/nemotron-3-ultra-550b-a55b:free")
    assert said == ["ok: Model changed to Nemotron 3 Ultra (OpenRouter)."] and running.harness.model_name.startswith("nvidia/")
    said.clear()
    cli_app.handle_command("/model openrouter/openai/gpt-4.2")
    assert "does not list a model" in said[0] and "openrouter:openai/gpt-4.1" in said[0]
    cli_app.handle_command("/model openai/gpt-9")                       # OpenAI has no key: nothing changes
    assert "OPENAI_API_KEY" in said[-1] and running.harness.model_name.startswith("nvidia/")
    said.clear()
    cli_app.handle_command("/model default")
    assert said == ["ok: Model changed to Nemotron 3 Ultra (OpenRouter)."]


def test_list_command(running, said, monkeypatch):
    shown = []
    monkeypatch.setattr(cli_app, "_print_models", lambda tab, provider, find="": shown.append((tab, provider)))
    for typed in ("/list", "/models free", "/model paid", "/model list", "/list openrouter", "/list Groq"):
        cli_app.handle_command(typed)
    assert shown == [("all", None), ("free", None), ("paid", None), ("all", None), ("all", "openrouter"), ("all", "groq")]
    cli_app.handle_command("/list cheap")
    assert said[-1].startswith("warn: /list cheap: use all, free")


def test_list_prints_facts(running, monkeypatch):
    from rich.console import Console
    c = Console(width=220, record=True, file=open("nul" if __import__("os").name == "nt" else "/dev/null", "w", encoding="utf-8"))
    monkeypatch.setattr(cli_app.ui, "console", c)
    cli_app.handle_command("/list openrouter")
    text = c.export_text()
    assert "$2 in, $8 out per 1M" in text and "tools, vision" in text and "1M" in text
    cli_app.handle_command("/list free")
    text = c.export_text()
    assert "Nemotron 3 Ultra" in text and "GPT-4.1" not in text


def test_provider_commands(running, groq, said, monkeypatch):
    groq.say["/models"] = (200, {"data": [{"id": "llama-x"}]})
    for typed, says in (("/provider status groq", "Groq: not tested"), ("/provider test groq", "✓ Groq: connected"), ("/provider status groq", "✓ Groq: connected"),
                        ("/provider refresh groq", "Groq: 1 models"), ("/provider usage groq", "does not tell"), ("/provider disable groq", "is off"),
                        ("/provider test groq", "disabled"), ("/provider enable groq", "is on"), ("/provider nonsense", "use connect, list"),
                        ("/provider test nobody", "no provider 'nobody'"), ("/provider disconnect", "Which one?"), ("/provider disconnect groq", "Add --yes"),
                        ("/provider connect groq sk-typed-in-the-open", "Don't type a key"), ("/connect groq", "interactive terminal")):
        said.clear()
        cli_app.handle_command(typed)
        assert says in "\n".join(said), typed
        assert KEY not in "\n".join(said)
    assert ADAPTERS["groq"].key() == KEY
    cli_app.handle_command("/provider disconnect groq --yes")
    assert ADAPTERS["groq"].key() == "" and not catalog._list_file("groq").exists() and adapters.status("groq").state == adapters.MISSING


def test_a_test_that_can_cost_something_asks_first(home, server, monkeypatch):
    monkeypatch.setattr(ADAPTERS["nvidia"], "default", server.url)
    adapters.connect("nvidia", api_key=KEY)
    server.say["/chat/completions"] = (200, {})
    asked, lines = [], []
    monkeypatch.setattr(models_ui, "ask_text", lambda q, **_: asked.append(q) or "n")
    assert models_ui.test_provider("nvidia", "meta/x", say=lines.append).state == adapters.UNTESTED
    assert "can cost" in asked[0] and server.asked == []
    monkeypatch.setattr(models_ui, "ask_text", lambda q, **_: "y")
    assert models_ui.test_provider("nvidia", "meta/x", say=lines.append).state == adapters.CONNECTED


def test_a_refused_key_does_not_lead_to_the_models(home, server, monkeypatch):
    monkeypatch.setattr(ADAPTERS["groq"], "default", server.url)
    server.say["/models"] = (401, {})
    monkeypatch.setattr(models_ui, "ask_secret", lambda *a, **k: KEY)
    monkeypatch.setattr(models_ui, "choose_model", lambda **_: pytest.fail("not connected"))
    assert models_ui.connect(provider="groq") is None


# --------------------------------------------------------------- the models ---

def test_new_providers_make_the_right_model(home, monkeypatch):
    from swarm.late_model import LateModel
    from swarm.providers import make_model
    built = lambda spec: (lambda m: m.wrapped if isinstance(m, LateModel) else m)(make_model(spec))
    monkeypatch.setenv("OPENCODE_API_KEY", KEY)
    monkeypatch.setenv("NVIDIA_API_KEY", KEY)
    base = "https://opencode.ai/inference/openai/v1"
    kinds = {"chat-completions": ("OpenAIChatModel", base), "responses": ("OpenAIResponsesModel", base),
             "messages": ("AnthropicModel", "https://opencode.ai/inference/anthropic/v1")}
    for api, (kind, address) in kinds.items():
        monkeypatch.setattr(catalog, "find", lambda p, m, **_: Model(m, p, api=api, base=address))
        model = built("opencode:m1")
        assert type(model).__name__ == kind
        assert str(model.base_url).rstrip("/") == (address.removesuffix("/v1") if api == "messages" else address)
    assert str(built("nvidia:meta/x").base_url).startswith("https://integrate.api.nvidia.com/v1")
    assert str(built("vllm:mine").base_url).startswith("http://localhost:8000/v1")
    monkeypatch.setattr(catalog, "find", lambda *a, **_: None)
    with pytest.raises(ValueError, match="no network"):                      # no list: that is the problem, not the name
        make_model("opencode:m1")
    monkeypatch.setattr(catalog, "provider_models", lambda *a, **_: ([Model("m2", "opencode")], ""))
    with pytest.raises(ValueError, match="has no model"):
        make_model("opencode:m1")


# --------------------------------------------------------------- completion ---

def words(text):
    return [w for w, _, _ in completion.suggestions(text, cli_app.COMMAND_NAMES)]


def test_completion(home, openrouter_list, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    everything = list(completion.suggestions("/", cli_app.COMMAND_NAMES))
    assert len(everything) == len(cli_app.COMMAND_NAMES) and all(what for _, _, what in everything)
    assert words("/li") == ["/list"] and "/provider" in words("/pro")
    assert set(words("/provider ")) == set(cli_app.PROVIDER_WORDS)
    assert words("/provider test gr") == ["groq"] == words("/connect gr") and words("/provider test groq x") == []
    assert "free" in words("/list ") and "openrouter" in words("/list op")
    assert words("/model openrouter/open") == ["openrouter/openai/gpt-4.1", "openrouter/openrouter/auto"]
    assert "openrouter/openai/gpt-4.1" in words("/model gpt")           # by its name too
    assert "docker" in words("/sandbox ") and words("/diff --st") == ["--staged", "--stat"]
    assert words("hello /li") == [] and words("/unknown x") == []


def test_no_command_is_registered_twice():
    tree = ast.parse(Path(cli_app.__file__).read_text(encoding="utf-8"))
    keys = [k.value for node in tree.body if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
            and node.targets[0].id in ("COMMANDS", "ALIASES", "ARG_ALIASES") for k in node.value.keys]
    assert len(keys) == len(set(keys)) > 60
    assert set(cli_app.COMMANDS) == set(COMMAND_DOCS)
    assert set(cli_app.ALIASES.values()) | {c for c, _ in cli_app.ARG_ALIASES.values()} <= set(cli_app.COMMANDS)


def test_an_unknown_command_gets_a_hint(said):
    cli_app.handle_command("/provder list")
    assert "Did you mean /provider" in said[0]


def test_a_price_for_every_request_is_not_free():
    """google/lyria takes nothing for tokens and $0.08 for every request: it was listed among the free models."""
    from swarm import adapters
    make = adapters.OpenRouter.model
    one = next(a for a in vars(adapters).values() if isinstance(a, dict) and isinstance(a.get("openrouter"), adapters.OpenRouter))["openrouter"]
    song = make(one, {"id": "google/lyria-3", "pricing": {"prompt": "0", "completion": "0", "request": "0.08"}})
    assert song.tier == "paid" and "0.08" in song.note
    assert make(one, {"id": "a/b:free", "pricing": {"prompt": "0", "completion": "0"}}).tier == "free"
    assert make(one, {"id": "a/b:free", "pricing": {"prompt": "0.000001", "completion": "0"}}).tier == "paid"       # not by its name
    assert make(one, {"id": "a/b:free"}).tier == "free"
