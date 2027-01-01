"""How hard a model thinks: which levels it has, that each one really changes the request, /effort, and the editor's side."""

from __future__ import annotations

import asyncio
import json
from importlib import import_module
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from pydantic_ai import Agent
from pydantic_ai.models.function import FunctionModel

from swarm import adapters, auth, catalog, effort
from swarm.cli import app as cli_app
from swarm.harness import Harness
from swarm.resilience import PatientModel
from swarm.workspace import Workspace

ULTRA = "nvidia/nemotron-3-ultra-550b-a55b:free"
LIST = {"data": [
    {"id": ULTRA, "name": "NVIDIA: Nemotron 3 Ultra (free)", "pricing": {"prompt": "0", "completion": "0"},
     "reasoning": {"mandatory": False, "default_enabled": True, "default_effort": "high", "supported_efforts": ["high", "medium", "none"]}},
    {"id": "openai/gpt-6-sol", "top_provider": {"max_completion_tokens": 20000}, "reasoning": {
        "mandatory": False, "default_enabled": False, "default_effort": "medium", "supported_efforts": ["max", "xhigh", "high", "medium", "low", "none"]}},
    {"id": "openai/gpt-5.5", "reasoning": {"mandatory": False, "default_enabled": True, "default_effort": "medium", "supported_efforts": ["xhigh", "high", "medium", "low", "none"]}},
    {"id": "anthropic/claude-sonnet-5.5", "reasoning": {"mandatory": True, "default_effort": "high", "supported_efforts": ["max", "xhigh", "high", "medium", "low"]}},
    {"id": "a/always", "reasoning": {"mandatory": True, "default_effort": "low", "supported_efforts": ["high", "low", "none", "new-one"]}},
    {"id": "a/switch", "reasoning": {"mandatory": False, "default_enabled": True}},
    {"id": "a/fixed", "reasoning": {"mandatory": True}},
    {"id": "a/plain", "reasoning": None},
]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-invented")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-invented")
    monkeypatch.setattr(catalog, "_get_json", lambda *a, **k: LIST)
    monkeypatch.setattr(catalog, "_lists", {})
    catalog.openrouter_models()
    return tmp_path


def test_openrouters_list_says_what_a_model_has(home):
    has = lambda id: (lambda c: (c.levels, c.default))(effort.choices(None, f"openrouter:{id}"))
    assert has(ULTRA) == (("off", "medium", "high"), "high")
    assert has("openai/gpt-6-sol") == (("off", "low", "medium", "high", "xhigh", "max"), "off")
    assert has("openai/gpt-6-sol:nitro")[0] == has("openai/gpt-6-sol")[0]           # the same model, routed differently
    assert has("a/always") == (("low", "high"), "low")                              # can't be switched off; a level we don't know is not offered
    assert has("a/switch") == (("off", "on"), "on")
    assert has("a/fixed") == has("a/plain") == has("a/unknown") == ((), "")
    assert effort.choices(SimpleNamespace(loan=object()), "ultra").levels == ()     # borrowed: its owner decides


def look() -> str:
    """A tool: swax always has some."""
    return "x"


def bodies(model, spec, levels, monkeypatch, seen):
    """What the provider would get for each level."""
    out = {}
    for level in levels:
        seen.clear()
        monkeypatch.setattr(effort, "chosen", lambda spec: level)
        agent = Agent(PatientModel(model, lambda *a: None, own_settings=effort.settings(model, spec)), tools=[look])
        with pytest.raises(Exception, match="stop"):
            agent.run_sync("hi", model_settings={"max_tokens": 16384})
        body = json.loads(seen[0])
        out[level] = json.dumps({k: v for k, v in body.items() if k not in ("messages", "input", "contents")}, sort_keys=True)
    return out


CASES = [
    ("openai", "OpenAIResponsesModel", "openai", "OpenAIProvider", "gpt-6-sol", "off low medium high xhigh max"),
    ("openai", "OpenAIResponsesModel", "openai", "OpenAIProvider", "gpt-5.4", "off low medium high xhigh"),
    ("openai", "OpenAIChatModel", "openai", "OpenAIProvider", "gpt-5", "minimal low medium high"),
    ("openai", "OpenAIChatModel", "openai", "OpenAIProvider", "gpt-5.4", ""),           # there it may not think and use tools
    ("openai", "OpenAIChatModel", "openai", "OpenAIProvider", "gpt-4.1", ""),
    ("openai", "OpenAIChatModel", "deepseek", "DeepSeekProvider", "deepseek-v4-pro", "off low high max"),
    ("anthropic", "AnthropicModel", "anthropic", "AnthropicProvider", "claude-opus-5-6", "low medium high xhigh max"),        # refuses to be switched off
    ("anthropic", "AnthropicModel", "anthropic", "AnthropicProvider", "claude-haiku-5-5", "off low medium high xhigh max"),
    ("anthropic", "AnthropicModel", "anthropic", "AnthropicProvider", "claude-sonnet-5-5", "off low medium high xhigh max"),
    ("anthropic", "AnthropicModel", "anthropic", "AnthropicProvider", "claude-3-haiku-20240307", ""),
    ("openai", "OpenAIChatModel", "openai", "OpenAIProvider", "gpt-5.5", "off low medium high xhigh"),
    ("anthropic", "AnthropicModel", "anthropic", "AnthropicProvider", "claude-fable-5-2", "low medium high xhigh max"),
    ("anthropic", "AnthropicModel", "anthropic", "AnthropicProvider", "claude-haiku-4-5", "off low medium high"),
    ("google", "GoogleModel", "google", "GoogleProvider", "gemini-3-pro-preview", "low high"),
    ("google", "GoogleModel", "google", "GoogleProvider", "gemini-3-flash-preview", "minimal low medium high"),
    ("google", "GoogleModel", "google", "GoogleProvider", "gemini-2.0-flash", ""),
    ("groq", "GroqModel", "groq", "GroqProvider", "openai/gpt-oss-120b", "low medium high"),
    ("groq", "GroqModel", "groq", "GroqProvider", "qwen/qwen3-32b", "off on"),
    ("mistral", "MistralModel", "mistral", "MistralProvider", "mistral-medium-latest", "off on"),
    ("zai", "ZaiModel", "zai", "ZaiProvider", "glm-5.3", "low high max"),
    ("zai", "ZaiModel", "zai", "ZaiProvider", "glm-5", "off on"),
    ("cerebras", "CerebrasModel", "cerebras", "CerebrasProvider", "gpt-oss-120b", "low medium high"),
    ("cerebras", "CerebrasModel", "cerebras", "CerebrasProvider", "zai-glm-4.7", "off on"),
]


@pytest.mark.parametrize("module,kind,where,provider,id,levels", CASES, ids=[f"{c[2]}-{c[4]}-{c[1]}" for c in CASES])
def test_each_offered_level_changes_the_request(module, kind, where, provider, id, levels, home, monkeypatch):
    seen = []
    if where in ("groq", "mistral"):                        # their libraries only take a client of the older kind
        lib = pytest.importorskip("httpx")
        pytest.importorskip({"mistral": "mistralai"}.get(where, where))
    else:
        lib = httpx

    def answer(request):
        seen.append(request.content)
        return lib.Response(400, json={"error": {"message": "stop"}, "message": "stop"})
    client = lib.AsyncClient(transport=lib.MockTransport(answer))
    made = getattr(import_module(f"pydantic_ai.providers.{where}"), provider)(api_key="x", http_client=client)
    model, spec = getattr(import_module(f"pydantic_ai.models.{module}"), kind)(id, provider=made), f"{where}:{id}"
    offered = effort.choices(model, spec).levels
    assert offered == tuple(levels.split())
    sent = bodies(model, spec, offered, monkeypatch, seen)
    assert len(set(sent.values())) == len(offered), sent


def openrouter(id, seen):
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openrouter import OpenRouterProvider

    def answer(request):
        seen.append(request.content)
        return httpx.Response(400, json={"error": {"message": "stop"}})
    return OpenAIChatModel(id, provider=OpenRouterProvider(api_key="x", http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer))))


def test_openrouter_gets_exactly_the_chosen_word(home, monkeypatch):
    seen, id = [], "openai/gpt-6-sol"
    levels = effort.choices(None, id).levels
    sent = {k: json.loads(v)["reasoning"] for k, v in bodies(openrouter(id, seen), id, levels, monkeypatch, seen).items()}
    assert sent == {"off": {"effort": "none"}, **{x: {"effort": x} for x in levels if x != "off"}}
    sent = bodies(openrouter("a/switch", seen), "a/switch", ("off", "on"), monkeypatch, seen)
    assert [json.loads(v)["reasoning"] for v in sent.values()] == [{"effort": "none"}, {"enabled": True}]


def test_it_is_remembered_per_model(home):
    assert effort.settings(None, "ultra") == {}                                     # nothing chosen, nothing asked for
    auth.save_default_model("ultra")
    effort.choose("ultra", "medium")
    assert effort.chosen(ULTRA) == effort.chosen(f"openrouter:{ULTRA}") == "medium" and effort.chosen("openai/gpt-6-sol") == ""
    assert effort.settings(None, "ultra") == {"extra_body": {"reasoning": {"effort": "medium"}}}
    effort.choose("ultra", "")
    assert effort.settings(None, "ultra") == {} and auth.load_config()["default_model"] == "ultra"      # the other settings stay
    effort.choose("ultra", "max")                                                   # a level it no longer has is not sent
    assert effort.settings(None, "ultra") == {} and effort.view(None, "ultra")["now"] == ""


def test_the_highest_levels_get_more_room_to_think(home):
    effort.choose("openai/gpt-6-sol", "max")
    assert effort.settings(None, "openai/gpt-6-sol", 16384)["max_tokens"] == 20000  # as much as the model allows
    assert "max_tokens" not in effort.settings(None, "openai/gpt-6-sol")            # the user has set a limit of their own
    effort.choose("openai/gpt-6-sol", "high")
    assert "max_tokens" not in effort.settings(None, "openai/gpt-6-sol", 16384)


def test_words(home):
    can = effort.Choices(("off", "high", "xhigh"))
    for word, level in {"HIGH": "high", "none": "off", "extra high": "xhigh", "Extra-High": "xhigh", "default": "", "auto": ""}.items():
        assert effort.understood(word, can) == level
    with pytest.raises(ValueError, match="It has: off, high, xhigh, or default"):
        effort.understood("low", can)
    with pytest.raises(ValueError, match="no effort to choose"):
        effort.understood("low", effort.Choices())


def test_a_turn_uses_it_and_a_stand_in_does_not(home, monkeypatch):
    got, wrong = [], []

    async def say(messages, info):
        got.append(dict(info.model_settings or {}))
        yield "ok"
    effort.choose("ultra", "medium")
    model = FunctionModel(stream_function=say, model_name=ULTRA)

    async def run():
        h = Harness(model, workspace=Workspace(home), stand_ins=False, listener=lambda kind, data: wrong.append(data) if kind == "error" else None)
        await h.turn("hi")
        return h
    asyncio.run(run())
    assert not wrong
    assert got[0]["extra_body"] == {"reasoning": {"effort": "medium"}} and got[0]["max_tokens"] == 16384

    patient = PatientModel(model, lambda *a: None, stand_ins=lambda: [FunctionModel(stream_function=say, model_name="other:free")], own_settings={"thinking": "high"})
    assert patient._with_own({"max_tokens": 5}) == {"max_tokens": 5, "thinking": "high"}
    assert patient._switch("is down") and patient._with_own({"max_tokens": 5}) == {"max_tokens": 5}


def test_new_openai_models_use_the_api_where_they_can_think_with_tools(home, monkeypatch):
    from swarm.providers import make_model
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    kind = lambda spec: type(getattr(make_model(spec), "wrapped")).__name__ if hasattr(make_model(spec), "wrapped") else type(make_model(spec)).__name__
    assert kind("openai:gpt-6-sol") == kind("openai:gpt-5.4") == "OpenAIResponsesModel"
    assert kind("openai:gpt-4.1-mini") == kind("openai:gpt-5") == "OpenAIChatModel"
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:9999/v1")               # another server may only know the older one
    assert kind("openai:gpt-6-sol") == "OpenAIChatModel"


def test_the_command(home, monkeypatch):
    import io
    from rich.console import Console
    said = []
    for how in ("info", "ok", "warn"):
        monkeypatch.setattr(cli_app.ui, how, lambda text, how=how: said.append((how, text)))
    buf = io.StringIO()
    monkeypatch.setattr(cli_app.ui, "console", Console(file=buf, width=120, color_system=None, highlight=False))
    monkeypatch.setattr(cli_app.ui, "INTERACTIVE", False)
    harness = SimpleNamespace(model=None, model_name=ULTRA)
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(harness=harness, busy=False))
    cli_app.cmd_effort("")
    out = buf.getvalue()
    assert "Thinking Effort" in out and "Nemotron 3 Ultra" in out and "The model's own choice (High)" in out and "Choose with /effort <off | medium | high | default>" in out
    said.clear(); cli_app.cmd_effort("Medium"); cli_app.cmd_effort("low"); cli_app.cmd_effort("default")
    assert [h for h, _ in said] == ["ok", "warn", "ok"] and "It has: off, medium, high" in said[1][1] and effort.chosen("ultra") == ""

    monkeypatch.setattr(cli_app.ui, "INTERACTIVE", True)
    shown = []
    monkeypatch.setattr("swarm.cli.picker.pick", lambda title, choices, **k: shown.extend(choices) or "off")
    cli_app.cmd_effort("")
    assert [c.value for c in shown] == ["default", "off", "medium", "high"] and shown[0].status and effort.chosen("ultra") == "off"
    monkeypatch.setattr("swarm.cli.picker.pick", lambda *a, **k: None)              # Esc
    cli_app.cmd_effort("")
    assert effort.chosen("ultra") == "off"
    said.clear(); harness.model_name = "a/plain"; cli_app.cmd_effort("high")
    assert "no effort to choose" in said[0][1] and effort.chosen("a/plain") == ""


def test_the_editor_asks_and_chooses(home):
    from swarm.cli.acp import INVALID_PARAMS, ProtocolError, ACPServer
    server = ACPServer.__new__(ACPServer)
    chat = SimpleNamespace(session=SimpleNamespace(harness=SimpleNamespace(model=None, model_name=ULTRA)))
    server._chat = lambda params: chat
    now = asyncio.run(server.effort({"sessionId": "s"}))
    assert [x["id"] for x in now["levels"]] == ["off", "medium", "high"] and now["default"] == "High" and now["now"] == ""
    assert asyncio.run(server.effort({"sessionId": "s", "level": "medium"}))["now"] == "medium" == effort.chosen("ultra")
    assert asyncio.run(server.effort({"sessionId": "s", "level": ""}))["now"] == "" == effort.chosen("ultra")
    with pytest.raises(ProtocolError) as wrong:
        asyncio.run(server.effort({"sessionId": "s", "level": "max"}))
    assert wrong.value.code == INVALID_PARAMS
    chat.session.harness.model_name = "a/plain"
    assert asyncio.run(server.effort({"sessionId": "s"}))["levels"] == []
