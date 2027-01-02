"""The OpenCode-style pickers: /model, /connect, the model catalog, key helpers and merged commands."""

from __future__ import annotations

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from swarm import auth, catalog
from swarm.cli import app as cli_app
from swarm.cli import models_ui
from swarm.cli.picker import Choice, Typed, ask_secret, filter_choices, pick

DOWN, TAB, ENTER, ESC = "\x1b[B", "\t", "\r", "\x1b"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "swax_home"))
    for var in ("OPENROUTER_API_KEY", "API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)      # ignore the real .env
    # never touch the network: no live OpenRouter list, no local Ollama
    monkeypatch.setattr(catalog, "openrouter_models", lambda **_: ([], "offline (test)"))
    monkeypatch.setattr(catalog, "ollama_models", lambda **_: [])
    monkeypatch.setattr("swarm.local_ai.state", lambda *a: "absent")          # whether this computer has an Ollama must not matter
    return tmp_path


def run_pick(keys: str, *args, **kwargs):
    with create_pipe_input() as inp:
        inp.send_text(keys)
        return pick(*args, input=inp, output=DummyOutput(), **kwargs)


CHOICES = [
    Choice("a", "Alpha model", "openrouter:alpha", "OpenRouter", "FREE"),
    Choice("b", "Beta model", "openai:beta", "OpenAI", "PAID", status="✓ key"),
    Choice("c", "Gamma", "openai:gamma", "OpenAI", "PAID", keywords="fast"),
]


# ------------------------------------------------------------------ picker ---

def test_filter_needs_every_word_and_keeps_group_order():
    assert [c.value for c in filter_choices(CHOICES, "")] == ["a", "b", "c"]
    assert [c.value for c in filter_choices(CHOICES, "openai model")] == ["b"]
    assert [c.value for c in filter_choices(CHOICES, "FAST")] == ["c"]          # keywords, any case
    assert [c.value for c in filter_choices(CHOICES, "paid", keep=lambda c: c.status)] == ["b"]
    assert filter_choices(CHOICES, "nothing-like-this") == []


def test_pick_enter_down_and_cancel():
    assert run_pick(ENTER, "t", CHOICES) == "a"
    assert run_pick(DOWN + DOWN + ENTER, "t", CHOICES) == "c"
    assert run_pick(DOWN * 9 + ENTER, "t", CHOICES) == "c"                      # stops at the end
    assert run_pick(ESC, "t", CHOICES) is None


def test_pick_typing_filters_and_tabs_switch():
    assert run_pick("gam" + ENTER, "t", CHOICES) == "c"
    tabs = [("All", None), ("Free", lambda c: c.badge == "FREE"), ("Paid", lambda c: c.badge == "PAID")]
    assert run_pick(TAB + TAB + ENTER, "t", CHOICES, tabs=tabs) == "b"          # Paid tab
    assert run_pick(ENTER, "t", CHOICES, tabs=tabs, tab=1) == "a"               # opened on Free


def test_pick_allow_typed_returns_the_search_text():
    got = run_pick("my/custom-model" + ENTER, "t", CHOICES, allow_typed=True)
    assert isinstance(got, Typed) and got == "my/custom-model"
    # without allow_typed, Enter on no match does nothing; Esc then cancels
    assert run_pick("zzz" + ENTER + ESC, "t", CHOICES) is None


def test_ask_secret_reads_a_masked_line():
    with create_pipe_input() as inp:
        inp.send_text("sk-secret-123\r")
        assert ask_secret("key", input=inp, output=DummyOutput()) == "sk-secret-123"


# ----------------------------------------------------------------- catalog ---

def test_parse_openrouter_tiers_and_context():
    data = {"data": [
        {"id": "x/free-one:free", "name": "Free One", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "x/zero", "name": "Zero", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 131072},
        {"id": "x/paid", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
        {"name": "no id"},
    ]}
    got = {e.spec: e for e in catalog.parse_openrouter(data)}
    assert set(got) == {"openrouter:x/free-one:free", "openrouter:x/zero", "openrouter:x/paid"}
    assert got["openrouter:x/free-one:free"].tier == "free"
    assert got["openrouter:x/zero"].tier == "free" and got["openrouter:x/zero"].note == "131k ctx"
    assert got["openrouter:x/paid"].tier == "paid" and got["openrouter:x/paid"].label == "x/paid"
    assert all(e.source == "live" for e in got.values())


def test_all_models_skips_live_duplicates_of_curated(home, monkeypatch):
    first = catalog.curated()[0]
    dup = catalog.Entry(first.spec, "dup", first.provider, first.tier, "", "live")
    new = catalog.Entry("openrouter:x/brand-new", "Brand new", "openrouter", "paid", "", "live")
    monkeypatch.setattr(catalog, "openrouter_models", lambda **_: ([dup, new], "ok"))
    entries, status = catalog.all_models()
    specs = [e.spec for e in entries]
    assert status == "ok" and specs.count(first.spec) == 1 and specs[-1] == "openrouter:x/brand-new"


def test_recent_models_dedupe_by_resolved_model(home):
    catalog.add_recent("ultra")
    catalog.add_recent("openai:gpt-4.1-mini")
    catalog.add_recent("ultra")
    assert catalog.recent_models() == ["ultra", "openai:gpt-4.1-mini"]
    for i in range(10):
        catalog.add_recent(f"ollama:m{i}")
    assert len(catalog.recent_models()) == catalog.MAX_RECENT


# -------------------------------------------------------------- key helpers ---

def test_key_source_and_remove_saved_key(home, monkeypatch):
    assert auth.key_source("openrouter") == ""
    assert auth.key_source("ollama") == "none needed"
    auth.save_provider_credentials("openrouter", api_key="sk-or-test-1")
    assert auth.key_source("openrouter") == "saved"
    assert auth.remove_provider_credentials("openrouter") is True
    assert auth.key_source("openrouter") == "" and "openrouter" not in auth.load_auth()
    assert auth.remove_provider_credentials("openrouter") is False
    # a key from the environment is left alone and still counts
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    assert auth.key_source("openai") == "env"


# --------------------------------------------------------------- the flows ---

class Script:
    """Stands in for pick / ask_secret / ask_text, answering in order."""

    def __init__(self, monkeypatch, picks=(), secrets=(), texts=()):
        self.picks, self.secrets, self.texts = list(picks), list(secrets), list(texts)
        self.titles: list[str] = []
        self.offered: list[list[Choice]] = []
        monkeypatch.setattr(models_ui, "pick", self._pick)
        monkeypatch.setattr(models_ui, "ask_secret", lambda *a, **k: self.secrets.pop(0))
        monkeypatch.setattr(models_ui, "ask_text", lambda label, default="", **k: self.texts.pop(0) if self.texts else default)

    def _pick(self, title, choices, **kw):
        self.titles.append(title)
        self.offered.append(list(choices))
        answer = self.picks.pop(0)
        return answer(choices) if callable(answer) else answer


def test_choose_model_asks_for_a_missing_key_then_returns_spec(home, monkeypatch):
    s = Script(monkeypatch, picks=["ultra"], secrets=["sk-or-new"])
    assert models_ui.choose_model(live=False) == "ultra"
    assert auth.load_auth()["openrouter"]["api_key"] == "sk-or-new"


def test_choose_model_cancelled_when_no_key_entered(home, monkeypatch):
    Script(monkeypatch, picks=["ultra"], secrets=[""])
    assert models_ui.choose_model(live=False) is None
    assert "openrouter" not in auth.load_auth()


def test_typed_bare_id_gets_the_provider_prefix(home, monkeypatch):
    auth.save_provider_credentials("openai", api_key="sk-openai-x")
    Script(monkeypatch, picks=[Typed("gpt-9-preview")])
    assert models_ui.choose_model(provider="openai", live=False) == "openai:gpt-9-preview"


def test_recent_models_listed_first(home, monkeypatch):
    catalog.add_recent("openai:gpt-4.1-mini")
    auth.save_provider_credentials("openai", api_key="sk-openai-x")
    s = Script(monkeypatch, picks=[lambda cs: cs[0].value])
    assert models_ui.choose_model(live=False) == "openai:gpt-4.1-mini"
    assert s.offered[0][0].group == "Recent"


def test_connect_new_provider_then_pick_its_model(home, monkeypatch):
    s = Script(monkeypatch, picks=["openai", "openai:gpt-4.1-mini"], secrets=["sk-openai-new"], texts=[""])
    assert models_ui.connect() == "openai:gpt-4.1-mini"
    assert auth.load_auth()["openai"]["api_key"] == "sk-openai-new"
    assert all(c.value.startswith("openai:") for c in s.offered[1])             # only that provider's models


def test_connect_remove_saved_key(home, monkeypatch):
    auth.save_provider_credentials("openrouter", api_key="sk-or-old")
    s = Script(monkeypatch, picks=["openrouter", "remove"])
    assert models_ui.connect() is None
    assert auth.key_source("openrouter") == ""
    assert [c.value for c in s.offered[1]] == ["models", "replace", "remove"]


def test_connect_replace_key_keeps_current_on_enter(home, monkeypatch):
    auth.save_provider_credentials("openrouter", api_key="sk-or-old")
    Script(monkeypatch, picks=["openrouter", "replace", "ultra"], secrets=[""])
    assert models_ui.connect() == "ultra"
    assert auth.load_auth()["openrouter"]["api_key"] == "sk-or-old"


def test_connected_providers_listed_first(home):
    auth.save_provider_credentials("groq", api_key="gsk-x")
    groups = [(c.value, c.group) for c in models_ui.provider_choices()]
    connected = [v for v, g in groups if g == "Connected"]
    assert "groq" in connected and "ollama" in connected
    assert groups.index(("groq", "Connected")) < groups.index(("openrouter", "Add a provider"))


# --------------------------------------------------------- merged commands ---

def test_merged_commands_are_aliases(monkeypatch):
    for gone in ("/usage", "/nodes", "/remember"):
        assert gone not in cli_app.COMMANDS
    calls = []
    for name in ("/cost", "/agents", "/memory", "/list", "/provider"):
        func, summary, when = cli_app.COMMANDS[name]
        monkeypatch.setitem(cli_app.COMMANDS, name, (lambda arg, n=name: calls.append((n, arg)), summary, cli_app.ANY))
    cli_app.handle_command("/usage")
    cli_app.handle_command("/nodes")
    cli_app.handle_command("/graph")
    cli_app.handle_command("/remember --global use pathlib")
    cli_app.handle_command("/models free")
    cli_app.handle_command("/login groq")
    assert calls == [("/cost", ""), ("/agents", ""), ("/agents", ""),
                     ("/memory", "add --global use pathlib"), ("/list", "free"), ("/provider", "connect groq")]


def test_remember_describe_shows_memory_doc(monkeypatch):
    shown = []
    monkeypatch.setattr(cli_app.ui, "show_command_describe", lambda d: shown.append(d))
    cli_app.handle_command("/remember --describe")
    assert shown and shown[0]["name"] == "/memory"
    assert "add" in shown[0]["usage"]


def test_cost_summary_handles_three_part_pricing():
    """Regression: pricing_for returns (in, out, cache) rates; /status, /cost and /usage crashed on it."""
    from types import SimpleNamespace
    from swarm.cli import power_cmds

    runner = SimpleNamespace(
        totals={"calls": 2, "prompt": 100, "completion": 20},
        harness=SimpleNamespace(model_name="openai:gpt-4.1-mini", history=[], run_now=None, so_far=list),
        ce=SimpleNamespace(tokens=lambda h: 0, budget=1000),
    )
    c = power_cmds.cost_summary(runner)
    assert c["calls"] == 2 and c["input_rate_per_m"] >= 0 and c["output_rate_per_m"] >= 0


def test_guardrail_engine_exposes_profile():
    """Regression: /status and /doctor read `runner.guardrails.profile`."""
    from swarm.security.guardrails import GuardrailEngine
    assert GuardrailEngine(profile="strict").profile == "strict"


def test_failing_command_reports_instead_of_exiting(monkeypatch):
    errors = []
    monkeypatch.setattr(cli_app.ui, "error", lambda m: errors.append(m))
    func, summary, _ = cli_app.COMMANDS["/cost"]
    monkeypatch.setitem(cli_app.COMMANDS, "/cost", (lambda arg: 1 / 0, summary, cli_app.ANY))
    cli_app.handle_command("/cost")
    assert errors and "ZeroDivisionError" in errors[0]
