"""Regressions found by running every slash command with edge-case arguments."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from rich.console import Console

from swarm.cli import app as cli_app
from swarm.cli import gui as ui


@pytest.fixture
def screen(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(ui, "console", Console(file=buf, width=200, color_system=None, highlight=False))
    return buf


# ------------------------------------------------------------- rich markup ---

def test_usage_text_in_brackets_is_shown_not_swallowed(screen):
    ui.warn("Usage: /guardrails [status | relaxed|standard|strict|off | audit | test <text> | clear-taint]")
    ui.info("Usage: /spawn <name> [model] [--worktree]")
    ui.info("[dim]real style[/] and [bold red]two styles[/]")
    out = screen.getvalue()
    assert "[status | relaxed|standard|strict|off | audit | test <text> | clear-taint]" in out
    assert "[model] [--worktree]" in out
    assert "real style and two styles" in out and "[dim]" not in out


def test_stray_closing_tag_in_echoed_input_does_not_crash(screen):
    ui.error("No memory matching '[/]'")
    ui.warn("[/bold] oops")
    assert "No memory matching '[/]'" in screen.getvalue()


# ------------------------------------------------------------------ memory ---

def test_forget_by_position_never_matches_the_date(tmp_path, monkeypatch):
    from swarm.context import memory

    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    for rule in ("first rule", "second rule", "third rule"):
        memory.remember(tmp_path, rule)
    assert memory.forget_memory(tmp_path, "-1") is False          # used to match "-12-21" in the date
    assert memory.forget_memory(tmp_path, "0") is False
    assert memory.forget_memory(tmp_path, "2026") is False        # the date is not part of the rule
    assert memory.forget_memory(tmp_path, "99") is False
    assert memory.forget_memory(tmp_path, "2") is True
    assert memory.forget_memory(tmp_path, "THIRD") is True
    left = memory.project_memory_path(tmp_path).read_text(encoding="utf-8")
    assert "first rule" in left and "second rule" not in left and "third rule" not in left


# --------------------------------------------------------------- arguments ---

def test_split_keeps_quoted_words_and_windows_paths():
    assert cli_app._split('"with space.md" --json') == ["with space.md", "--json"]
    assert cli_app._split(r"C:\Users\me\out.md") == [r"C:\Users\me\out.md"]
    assert cli_app._split('unbalanced "quote') == ["unbalanced", '"quote']


def test_model_spec_check():
    assert cli_app._check_model_spec("ultra") is None
    assert cli_app._check_model_spec("test") is None
    assert cli_app._check_model_spec("openai:gpt-4.1-mini") is None
    assert cli_app._check_model_spec("nvidia/nemotron-3-super-120b-a12b:free") is None
    assert "Unknown model" in cli_app._check_model_spec("not-a-real-alias")


def test_key_error_text_has_no_python_quotes():
    assert cli_app._exc_text(KeyError("no session named 'x'")) == "no session named 'x'"


# --------------------------------------------------------------- commands ---

class FakeRunner:
    def __init__(self):
        self.web_cockpit = None
        self.started = []
        self.sandbox = SimpleNamespace(allow_network=False, docker_image="python:3.12-slim", network="blocked")

    def start_web(self, port):
        self.started.append(port)
        self.web_cockpit = SimpleNamespace(link=f"http://127.0.0.1:{port}")
        return self.web_cockpit.link


def test_web_validates_subcommand_and_port(monkeypatch, screen):
    r = FakeRunner()
    monkeypatch.setattr(cli_app, "runner", r)
    cli_app.cmd_web("bogus")
    cli_app.cmd_web("start notaport")
    cli_app.cmd_web("start 99999")
    assert r.started == []
    cli_app.cmd_web("start 8799")
    cli_app.cmd_web("start 8800")                                  # already running: says so
    assert r.started == [8799]
    out = screen.getvalue()
    assert "Usage: /web [start [port] | status | stop]" in out and "already running at http://127.0.0.1:8799" in out


def test_sandbox_net_and_image_without_value_show_current(monkeypatch, screen):
    monkeypatch.setattr(cli_app, "runner", FakeRunner())
    cli_app.cmd_sandbox("net")
    cli_app.cmd_sandbox("image")
    out = screen.getvalue()
    assert "network access: blocked" in out and "python:3.12-slim" in out


def test_update_refuses_unknown_words_instead_of_updating(monkeypatch, screen):
    from swarm import updater

    calls = []
    monkeypatch.setattr(updater, "run_update", lambda **kw: calls.append(kw) or {"ok": True})
    cli_app.cmd_update("--chek")
    cli_app.cmd_update("--check --method bogus")
    cli_app.cmd_update("--method")
    assert calls == []
    assert "Unknown /update option" in screen.getvalue()


def test_model_unknown_name_is_explained(monkeypatch, screen):
    switched = []
    monkeypatch.setattr(cli_app, "_switch_model", switched.append)
    monkeypatch.setattr(cli_app.ui, "INTERACTIVE", False)
    cli_app.cmd_model("not-a-real-alias")
    assert switched == [] and "Unknown model `not-a-real-alias`" in screen.getvalue()


# ------------------------------------------------------------------- evals ---

def test_builtin_eval_suites_work_from_any_folder(tmp_path, monkeypatch):
    from swarm.evals.runner import BUNDLED_SUITES, load_suite

    monkeypatch.chdir(tmp_path)                                    # no evals/ folder here
    name, cases = load_suite("evals")
    assert name == "evals" and len(cases) >= 8
    assert load_suite("evals/guardrail_redteam.json")[1]
    with pytest.raises(FileNotFoundError, match="Built-in suites"):
        load_suite("no-such-suite")
    own = tmp_path / "evals"                                       # a project's own suites win
    own.mkdir()
    (own / "mine.json").write_text('[{"id": "x", "prompt": "hi"}]', encoding="utf-8")
    name, cases = load_suite("evals")
    assert [c.id for c in cases] == ["x"]
    assert (BUNDLED_SUITES / "core_regression.json").is_file()


# --------------------------------------------------------------- steering ---

def test_queued_messages_count_as_delivered_once_sent():
    """/pending and /stop listed /steer and /btw texts the model had already received, because
    Pydantic AI's EnqueuedMessagesEvent reached the capability several steps late."""
    from swarm.context.engineering import ContextEngineering

    ce = ContextEngineering()
    delivered = []
    ce._emit = lambda kind, data: delivered.append((kind, data["kind"]))
    ce.inbox.queued.update({"a": ("btw", "short answers"), "b": ("steer", "say hi"), "c": ("followup", "bye")})
    ce.inbox.wrapped.update({"a": "[Extra information] short answers", "b": "[The user sent this] say hi",
                             "c": "[Follow-up] bye"})
    sent = [SimpleNamespace(parts=[SimpleNamespace(content="tool output"),
                                   SimpleNamespace(content="[Extra information] short answers"),
                                   SimpleNamespace(content="[The user sent this] say hi")])]
    ce._mark_delivered(sent)
    assert ce.pending() == [("followup", "bye")]
    assert delivered == [("delivered", "btw"), ("delivered", "steer")]
    ce._mark_delivered(sent)                                       # idempotent
    assert len(delivered) == 2


def test_worktree_can_be_recreated_after_its_folder_was_deleted(tmp_path):
    import shutil
    import subprocess

    from swarm.hub import make_worktree

    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")

    first = make_worktree(tmp_path, "worker")
    shutil.rmtree(first)                                   # deleted by hand; git still has it registered
    again = make_worktree(tmp_path, "worker")
    said = subprocess.run(["git", "status", "--porcelain"], cwd=tmp_path, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    assert "worktrees" not in said, "git add . must not take the helpers along"
    assert (again / ".git").exists() and (again / "a.txt").is_file()


def test_merge_commits_use_the_users_identity_and_fall_back_only_without_one(tmp_path, monkeypatch):
    import subprocess

    from swarm.hub import _identity_args

    empty = tmp_path / "empty.gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))        # a machine with no git identity (fresh PC, CI)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    assert _identity_args(repo) == ["-c", "user.name=swax", "-c", "user.email=swax@local"]
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    assert _identity_args(repo) == []                          # the user's own name is kept


def test_output_is_utf8_even_on_a_cp1252_pipe(monkeypatch):
    """Windows CI / `swax ... > file`: emoji in reports crashed with UnicodeEncodeError."""
    import io
    import sys

    raw = io.BytesIO()
    pipe = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", pipe)
    monkeypatch.setattr(sys, "stderr", pipe)
    cli_app._utf8_output()
    print("📊 report ✓", file=pipe)
    pipe.flush()
    assert raw.getvalue().decode("utf-8").startswith("📊 report ✓")


@pytest.mark.parametrize("bad", ["../out.md", "a/../../out.md", "con", "NUL.md", "notes/com1.txt", "chat.md:hidden", "sub"])
def test_export_refuses_paths_outside_the_workspace_and_reserved_names(tmp_path, bad):
    from swarm.cli import power_cmds as pc

    root = (tmp_path / "ws").resolve()
    (root / "sub").mkdir(parents=True)
    with pytest.raises(ValueError):
        pc._export_target(root, bad)


def test_export_allows_paths_inside_the_workspace(tmp_path):
    from swarm.cli import power_cmds as pc

    root = (tmp_path / "ws").resolve()
    root.mkdir()
    assert pc._export_target(root, "notes/chat.md") == root / "notes" / "chat.md"
    assert pc._export_target(root, root / "chat.md") == root / "chat.md"
    assert pc._export_target(root, "console.md") == root / "console.md"
    with pytest.raises(ValueError):
        pc._export_target(root, tmp_path / "out.md")


def test_export_command_explains_a_refused_path(tmp_path, monkeypatch, screen):
    harness = SimpleNamespace(history=["x"], workspace=SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(harness=harness))
    cli_app.cmd_export("../out.md")
    assert "only writes inside the workspace" in " ".join(screen.getvalue().split())
    assert not (tmp_path.parent / "out.md").exists()


# ------------------------------------------------- terminal commands in chat ---

@pytest.mark.parametrize("line", ["swax --relay", " SWAX --relay ", "swax --relay --host 0.0.0.0 --port 9000",
                                  "swax.exe --relay --port=9000"])
def test_relay_command_typed_in_the_chat_is_explained_not_sent_to_the_model(screen, line):
    assert cli_app.is_command(line)
    cli_app.handle_command(line)
    out = screen.getvalue()
    assert "second terminal" in out and line.strip() in out and "/net on <name>" in out


@pytest.mark.parametrize("line", ["swax --relay fails, why?", "what does swax --relay do", "swax", "swax --relays"])
def test_questions_about_the_relay_still_reach_the_model(line):
    assert not cli_app.is_command(line)
