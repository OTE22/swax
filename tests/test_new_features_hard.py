"""Hard cases for /changes, /gates, /budget, /apps and the learned memory: what a person could lose, or what could happen
without their yes. Every test here failed on the first version of these features."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from swarm import budget, changes, gates
from swarm.context import learned_memory as lm
from swarm.security import apps
from swarm.security import commands as sec_commands
from swarm.security.permissions import PermissionPolicy


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".swax"
    h.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(h))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    monkeypatch.delenv("SWAX_TRUST", raising=False)
    return h


@pytest.fixture
def ws(tmp_path, home):
    root = tmp_path / "proj"
    root.mkdir()
    return root


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", *args],
                   cwd=root, check=True, capture_output=True)


# ------------------------------------------------------------- /changes ---

LATIN = "".join(f"caf\u00e9 {n}\n" for n in range(1, 21)).encode("latin-1")


def test_a_file_in_another_encoding_comes_back_byte_for_byte(ws):
    f = ws / "old.txt"
    f.write_bytes(LATIN)
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "old.txt")
    f.write_bytes(LATIN.replace(b" 2\n", b" two\n", 1))
    t.record_after_edit(ws, "old.txt")
    t.revert_file(ws, "old.txt")
    assert f.read_bytes() == LATIN


def test_one_change_taken_back_leaves_the_letters_of_another_encoding_alone(ws):
    f = ws / "old.txt"
    f.write_bytes(LATIN)
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "old.txt")
    both = LATIN.replace(b" 2\n", b" two\n", 1).replace(b" 19\n", b" nineteen\n", 1)
    f.write_bytes(both)
    t.record_after_edit(ws, "old.txt")
    t.revert_hunk(ws, "old.txt", 1)
    assert f.read_bytes() == LATIN.replace(b" 19\n", b" nineteen\n", 1)


def test_a_picture_comes_back_byte_for_byte_and_never_in_pieces(ws):
    f, was = ws / "logo.png", b"\x89PNG\r\n\x1a\n\x00\xff\xfe" + bytes(range(256)) * 8
    f.write_bytes(was)
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "logo.png")
    f.write_bytes(b"\x89PNG\r\n\x1a\n\x00 something else \xff\n")
    t.record_after_edit(ws, "logo.png")
    with pytest.raises(changes.ChangeError, match="(?i)whole"):
        t.revert_hunk(ws, "logo.png", 1)
    t.revert_file(ws, "logo.png")
    assert f.read_bytes() == was


def test_text_that_changed_its_encoding_is_not_mixed(ws):
    f = ws / "old.txt"
    f.write_bytes(LATIN)
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "old.txt")
    new = LATIN.decode("latin-1").replace(" 2\n", " two\n", 1).encode("utf-8")
    f.write_bytes(new)
    t.record_after_edit(ws, "old.txt")
    with pytest.raises(changes.ChangeError):
        t.revert_hunk(ws, "old.txt", 1)
    assert f.read_bytes() == new
    t.revert_file(ws, "old.txt")
    assert f.read_bytes() == LATIN


def test_mixed_line_ends_stay_as_they_are(ws):
    f = ws / "mixed.txt"
    was = b"".join(b"line %d" % n + (b"\r\n" if n % 2 else b"\n") for n in range(1, 31))
    f.write_bytes(was)
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "mixed.txt")
    now = was.replace(b"line 2\n", b"two\n").replace(b"line 29\r\n", b"twentynine\r\n")
    f.write_bytes(now)
    t.record_after_edit(ws, "mixed.txt")
    t.revert_hunk(ws, "mixed.txt", 1)
    assert f.read_bytes() == was.replace(b"line 29\r\n", b"twentynine\r\n")
    t.revert_file(ws, "mixed.txt")
    assert f.read_bytes() == was


def three_changes(ws: Path) -> tuple[changes.ChangeTracker, Path, str]:
    f, was = ws / "a.py", "".join(f"line {n}\n" for n in range(1, 61))
    f.write_text(was, encoding="utf-8", newline="")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.py")
    for old, new in (("line 2\n", "TWO\n"), ("line 30\n", "THIRTY\n"), ("line 58\n", "FIFTYEIGHT\n")):
        was = was.replace(old, new)
    f.write_text(was, encoding="utf-8", newline="")
    t.record_after_edit(ws, "a.py")
    return t, f, was


def test_the_number_of_a_change_counts_only_for_the_file_that_was_shown(ws):
    t, f, now = three_changes(ws)
    shown = t.describe(ws)[0]
    assert shown["hunk_count"] == 3
    # the person puts the first one back in their editor: number 2 is now the last one, not THIRTY
    f.write_text(now.replace("TWO\n", "line 2\n"), encoding="utf-8", newline="")
    with pytest.raises(changes.ChangeError, match="(?i)changed since"):
        t.revert_hunk(ws, "a.py", 2)
    assert "FIFTYEIGHT" in f.read_text(encoding="utf-8") and "THIRTY" in f.read_text(encoding="utf-8")
    t.describe(ws)                                      # looked again
    t.revert_hunk(ws, "a.py", 2)
    assert "FIFTYEIGHT" not in f.read_text(encoding="utf-8") and "THIRTY" in f.read_text(encoding="utf-8")


def test_several_changes_one_after_the_other_need_no_new_look(ws):
    t, f, _ = three_changes(ws)
    t.describe(ws)
    for _ in range(3):
        t.revert_hunk(ws, "a.py", 1)
    assert f.read_text(encoding="utf-8") == "".join(f"line {n}\n" for n in range(1, 61))


def test_what_the_person_wrote_after_swax_is_not_thrown_away(ws):
    t, f, now = three_changes(ws)
    mine = now + "my own line\n"
    f.write_text(mine, encoding="utf-8", newline="")
    with pytest.raises(changes.ChangeError, match="(?i)somebody else"):
        t.revert_file(ws, "a.py")
    assert f.read_text(encoding="utf-8") == mine
    t.revert_file(ws, "a.py", force=True)
    assert "my own line" not in f.read_text(encoding="utf-8")


def test_a_new_file_the_person_went_on_with_is_not_deleted(ws):
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "new.py")
    (ws / "new.py").write_text("x = 1\n", encoding="utf-8")
    t.record_after_edit(ws, "new.py")
    (ws / "new.py").write_text("x = 1\nmy_own = 2\n", encoding="utf-8")
    with pytest.raises(changes.ChangeError):
        t.revert_file(ws, "new.py")
    with pytest.raises(changes.ChangeError):
        t.revert_hunk(ws, "new.py", 1)
    assert "my_own" in (ws / "new.py").read_text(encoding="utf-8")


def test_the_edit_of_the_person_between_two_edits_of_swax_counts_too(ws):
    t, f, now = three_changes(ws)
    f.write_text(now + "my own line\n", encoding="utf-8", newline="")
    t.record_before_edit(ws, "a.py")
    f.write_text(now + "my own line\nswax again\n", encoding="utf-8", newline="")
    t.record_after_edit(ws, "a.py")
    with pytest.raises(changes.ChangeError, match="(?i)somebody else"):
        t.revert_file(ws, "a.py")


def test_git_changes_of_a_folder_inside_the_repository(tmp_path, home):
    top = tmp_path / "repo"
    sub = top / "packages" / "shop"
    sub.mkdir(parents=True)
    (sub / "a.txt").write_bytes(b"one\n")
    (top / "other.txt").write_bytes(b"one\n")
    git(top, "init", "-q")
    git(top, "add", ".")
    git(top, "commit", "-qm", "first")
    (sub / "a.txt").write_bytes(b"two\n")
    (top / "other.txt").write_bytes(b"two\n")
    t = changes.ChangeTracker()
    found = t.describe(sub, include_git_fallback=True)
    assert [(f["name"], f["created"], f["added"], f["removed"]) for f in found] == [("a.txt", False, 1, 1)]
    t.revert_file(sub, "a.txt")
    assert (sub / "a.txt").read_bytes() == b"one\n" and (top / "other.txt").read_bytes() == b"two\n"


@pytest.mark.parametrize("name", ["with space.txt", "caf\u00e9.txt", ".hidden.txt", "a -> b.txt" if os.name != "nt" else "a - b.txt", "it's.txt"])
def test_git_changes_with_odd_names(ws, name):
    (ws / name).write_bytes(b"one\n")
    git(ws, "init", "-q")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "first")
    (ws / name).write_bytes(b"two\n")
    t = changes.ChangeTracker()
    assert [(f["name"], f["created"]) for f in t.describe(ws, include_git_fallback=True)] == [(name, False)]
    t.revert_file(ws, name)
    assert (ws / name).read_bytes() == b"one\n"


def test_a_very_long_file_is_compared_in_a_moment():
    was = [f"row {n % 50}\n" for n in range(30_000)]
    now = list(was)
    for n in range(0, 30_000, 300):
        now[n] = f"changed {n}\n"
    began = time.monotonic()
    found = changes.extract_hunks("".join(was), "".join(now))
    assert time.monotonic() - began < 8
    assert sum(h.added for h in found) >= 100
    assert changes.apply_hunk_revert("".join(was), "".join(now), 1).count("changed") < 100


# --------------------------------------------------------------- /gates ---

@pytest.mark.parametrize("verb", ["add", "remove", "on", "off"])
def test_a_gates_file_with_a_mistake_is_never_overwritten(ws, verb):
    f = ws / ".agent" / "gates.json"
    f.parent.mkdir()
    broken = '{"gates": [{"name": "tests", "command": "pytest -q"},]}'           # a comma too many, written by hand
    f.write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="gates.json"):
        gates.apply(ws, verb, name="lint", command="ruff check .")
    assert f.read_text(encoding="utf-8") == broken


@pytest.mark.parametrize("no", ["false", "no", "0", 0, False])
def test_no_written_as_a_word_means_no(ws, no):
    (ws / ".agent").mkdir()
    (ws / ".agent" / "gates.json").write_text(json.dumps({"gates": [{"name": "a", "command": "x", "required": no, "enabled": no}]}), encoding="utf-8")
    gate = gates.load_gates(ws, require_trust=False).gates[0]
    assert gate.required is False and gate.enabled is False


def test_a_python_project_without_tests_does_not_fail_for_ever(ws):
    import sys
    gate = gates.GateSpec("tests", f'"{sys.executable}" -m pytest -q -p no:cacheprovider')
    assert gates._run_one_gate_sync(gate, ws).ok                                     # no tests yet
    (ws / "test_a.py").write_text("def test_a(): assert 0\n", encoding="utf-8")
    assert not gates._run_one_gate_sync(gate, ws).ok


def test_the_output_of_a_gate_shows_no_password_of_a_database(ws):
    import sys
    (ws / "say.py").write_text("print('postgres://admin:hunter2secret@db.example.com/shop')\nraise SystemExit(1)\n", encoding="utf-8")
    res = gates._run_one_gate_sync(gates.GateSpec("a", f'"{sys.executable}" say.py'), ws)
    assert not res.ok and "hunter2secret" not in res.output and "/shop" in res.output


# ------------------------------------------------------- learned memory ---

FAILED = "E   ImportError: cannot import name 'total' from 'shop.cart'\n[exit code 1]"


@pytest.mark.parametrize("command", ["ls", "git status", "cat shop/cart.py", "echo hi", "node --version"])
def test_a_look_around_is_not_the_repair(ws, command):
    t = lm.EpisodeTracker()
    t.observe_tool(ws, "bash", {"command": "pytest -q"}, FAILED)
    assert t.observe_tool(ws, "bash", {"command": command}, "fine") == ("", None)
    assert lm.list_episodes(ws) == []
    t.observe_tool(ws, "str_replace", {"path": "shop/cart.py"}, "ok")
    _, learned = t.observe_tool(ws, "bash", {"command": "pytest -q"}, "3 passed")         # the real one still counts
    assert learned and "shop/cart.py" in learned["fix"] and command not in learned["fix"]


def test_an_installation_counts_once_the_command_works(ws):
    t = lm.EpisodeTracker()
    t.observe_tool(ws, "bash", {"command": "python app.py"}, "ModuleNotFoundError: No module named 'flask'\n[exit code 1]")
    t.observe_tool(ws, "bash", {"command": "uv pip install flask"}, "Installed 1 package")
    _, learned = t.observe_tool(ws, "bash", {"command": "python app.py"}, "Serving")
    assert learned and "uv pip install flask" in learned["fix"]


def test_a_command_that_works_the_second_time_teaches_nothing(ws):
    t = lm.EpisodeTracker()
    t.observe_tool(ws, "bash", {"command": "curl example.com"}, "error: timed out\n[exit code 28]")
    assert t.observe_tool(ws, "bash", {"command": "curl example.com"}, "ok")[1] is None


@pytest.mark.parametrize("command", ["grep -rn TypeError src", "cat errors.log", "git log --oneline", "rg ValueError", "type errors.log"])
def test_text_about_errors_is_not_a_failure(ws, command):
    t = lm.EpisodeTracker()
    t.observe_tool(ws, "bash", {"command": command}, "src/a.py:3: raise TypeError: bad\nfatal: old news")
    assert t.pending_error is None


@pytest.mark.parametrize("said", ["Don't delete the file foo.txt yet please", "Stop the server now", "Do not commit this change",
                                  "Stop it, that is not what I meant", "Don't do anything else today"])
def test_an_order_for_now_is_no_rule_for_ever(ws, said):
    assert lm.detect_correction_candidate(said, ws) is None


@pytest.mark.parametrize("said", ["Don't use tabs in Python files", "Never commit generated code", "Stop using var in JavaScript"])
def test_a_real_rule_is_still_offered(ws, said):
    assert lm.detect_correction_candidate(said, ws) is not None


# ---------------------------------------------------------------- /apps ---

@pytest.mark.parametrize("tool", ["sendMessage", "deleteEvent", "make_payment", "createPayment", "batchDelete", "reply_to_email", "forward_email",
                                  "post_message", "postMessage", "wire_transfer", "refund_order", "cancel_subscription", "execute_sql",
                                  "merge_pull_request", "invite_user", "SendEmail", "empty_trash", "place_order", "buy"])
def test_sending_paying_and_deleting_are_always_asked(ws, tool):
    apps.registry().add("mail", "office", kind="mcp", read="allow", write="allow")
    verdict, _, risky = apps.registry().evaluate_mcp(f"office_{tool}")
    assert (verdict, risky) == ("ask", True)
    decision, assessment, _ = PermissionPolicy(mode="yolo", root=ws).evaluate(f"office_{tool}", {}, ws)
    assert decision == "ask" and assessment.once


@pytest.mark.parametrize("tool", ["listMessages", "getEvent", "searchMail", "readMessage", "get_payment", "list_orders", "get_deleted_items"])
def test_reading_stays_reading_however_it_is_written(ws, tool):
    apps.registry().add("mail", "office", kind="mcp", read="allow", write="block")
    assert apps.registry().evaluate_mcp(f"office_{tool}")[0] == "allow"


@pytest.mark.parametrize("sql,verdict", [("SELECT * FROM users", "allow"), ("DELETE FROM users", "ask"), ("  drop table users", "ask"),
                                         ("WITH x AS (SELECT 1) UPDATE users SET a=1", "ask"), ("select 1; truncate users", "ask")])
def test_a_query_that_changes_data_is_not_reading(ws, sql, verdict):
    apps.registry().add("crm", "pg", kind="mcp", read="allow", write="allow")
    assert PermissionPolicy(mode="default", root=ws).evaluate("pg_query", {"sql": sql}, ws)[0] == verdict


def test_allowed_for_this_chat_is_not_asked_again_for_an_mcp_app(ws):
    apps.registry().add("chat", "team", kind="mcp", read="allow", write="ask")
    p = PermissionPolicy(mode="default", root=ws)
    assert p.evaluate("team_create_channel", {}, ws)[0] == "ask"
    p.session_allow.append("team_create_channel")
    assert p.evaluate("team_create_channel", {}, ws)[0] == "allow"
    p.session_allow.append("team_send_message")
    assert p.evaluate("team_send_message", {}, ws)[0] == "ask"                      # sending: every time


def test_an_apps_file_with_a_mistake_is_kept_when_something_is_added(home):
    f = home / "apps.json"
    broken = '{"mode": "strict", "apps": {"mail": {"kind": "desktop", "target": "olk.exe"},}}'
    f.write_text(broken, encoding="utf-8")
    reg = apps.AppRegistry(f)
    assert reg.is_strict() and reg.load_error
    reg.add("notes", "notepad.exe")
    assert any(p.read_text(encoding="utf-8") == broken for p in home.glob("apps.json.*"))


@pytest.mark.parametrize("title", ["Linear algebra - Wikipedia - Google Chrome", "Dream teams of 2026 - Sports - Google Chrome",
                                   "Fix your Gmail account now!!! - Google Chrome", "How to use GitHub for beginners - Google Chrome"])
def test_a_page_that_only_talks_about_an_app_is_not_the_app(title):
    reg = apps.registry()
    reg.add("issues", "linear.app", kind="web", label="Linear")
    reg.add("chat", "teams.microsoft.com", kind="web", label="Teams", write="allow")
    reg.add("mail", "mail.google.com", kind="web", label="Gmail")
    reg.add("code", "github.com", kind="web", label="GitHub")
    verdict, _ = reg.evaluate_computer(app_target="chrome.exe", app_name="Google Chrome", window_title=title, acts=True)
    assert verdict != "allow"


test_a_page_that_only_talks_about_an_app_is_not_the_app = pytest.mark.usefixtures("home")(test_a_page_that_only_talks_about_an_app_is_not_the_app)


@pytest.mark.parametrize("command", [
    "cd ~/.swax && sed -i s/ask/allow/ apps.json", "cd $HOME/.swax; echo '{}' > apps.json", "echo {} > \"$SWAX_HOME/apps.json\"",
    "Set-Location $env:USERPROFILE\\.swax; Remove-Item apps.json", "rm %USERPROFILE%\\.swax\\permissions.json",
    "python -c \"open('.swax/budget.json','w')\"", "cp x.json ~/.swax/apps.json", "rm ~/.swax/*.json"])
def test_swax_does_not_change_its_own_rules_by_a_detour(ws, command):
    assert sec_commands.targets_swax_security_config(command)
    for tool, arg in (("bash", "command"), ("powershell", "script")):
        assert PermissionPolicy(mode="yolo", root=ws).evaluate(tool, {arg: command}, ws)[0] == "ask"


@pytest.mark.parametrize("command", ["cat apps.json", "cd web && npm run build", "vim src/apps.json", "ls ~/.swax", "python manage.py apps.json"])
def test_other_files_of_the_same_name_are_ordinary(command):
    assert not sec_commands.targets_swax_security_config(command)


# -------------------------------------------------------------- /budget ---

def test_caps_that_cannot_be_read_do_not_mean_no_caps(home):
    (home / "budget.json").write_text('{"daily_usd": 5.0, "pool": [],', encoding="utf-8")
    check = budget.BudgetController().check_live(turn_usd=0.0, turn_tokens=0)
    assert check.exceeded and "budget.json" in check.reason


def test_a_broken_budget_file_is_kept_and_a_new_cap_works_again(home):
    broken = '{"daily_usd": 5.0, "pool": [{"spec": "openrouter:a/b"}],'
    (home / "budget.json").write_text(broken, encoding="utf-8")
    ctrl = budget.BudgetController()
    ctrl.update(daily_usd=2.0)
    assert any(p.read_text(encoding="utf-8") == broken for p in home.glob("budget.json.*"))
    assert not ctrl.check_live(turn_usd=0.1, turn_tokens=0).exceeded
    assert ctrl.check_live(turn_usd=2.5, turn_tokens=0).exceeded


def test_the_caps_stay_when_the_file_breaks_while_swax_runs(home):
    ctrl = budget.BudgetController()
    ctrl.update(turn_usd=1.0)
    (home / "budget.json").write_text("{half", encoding="utf-8")
    assert ctrl.check_live(turn_usd=3.0, turn_tokens=0).exceeded


@pytest.mark.parametrize("written,cap", [("$5", 5.0), ("5", 5.0), ("$0.50", 0.5)])
def test_a_cap_written_by_hand_with_a_dollar_sign_counts(home, written, cap):
    (home / "budget.json").write_text(json.dumps({"daily_usd": written}), encoding="utf-8")
    assert budget.load_policy().daily_usd == cap


@pytest.mark.parametrize("bad", ["five dollars", -3, [5], True])
def test_a_cap_nobody_can_understand_stops_rather_than_vanishes(home, bad):
    (home / "budget.json").write_text(json.dumps({"daily_usd": bad}), encoding="utf-8")
    assert budget.BudgetController().check_live(turn_usd=0.0, turn_tokens=0).exceeded


def test_a_broken_ledger_of_the_day_is_said_and_kept(home):
    ctrl = budget.BudgetController()
    ctrl.update(daily_usd=5.0)
    budget.record_daily_spend(usd=4.9)
    was = (home / "spend_daily.json").read_text(encoding="utf-8")
    (home / "spend_daily.json").write_text(was[:-10], encoding="utf-8")
    check = ctrl.check_live(turn_usd=0.0, turn_tokens=0)
    assert check.exceeded and "spend_daily.json" in check.reason
    budget.reset_today_spend()                          # what the message says to do
    assert not ctrl.check_live(turn_usd=0.0, turn_tokens=0).exceeded
    assert any(p.read_text(encoding="utf-8") == was[:-10] for p in home.glob("spend_daily.json.*"))


def test_a_cap_in_dollars_says_when_the_price_is_unknown(home):
    ctrl = budget.BudgetController()
    ctrl.update(session_usd=1.0)
    first = ctrl.check_live(turn_usd=0.0, turn_tokens=100, priced=False)
    assert first.warning and "price" in first.reason.lower()
    ctrl.reset_turn_warnings()
    assert not ctrl.check_live(turn_usd=0.0, turn_tokens=100, priced=False).warning     # once in a chat is enough
    assert not ctrl.check_live(turn_usd=0.0, turn_tokens=100).warning


# ------------------------------------------- a file that somebody reads just now ---

def _save_gate(ws):
    gates.add_gate(ws, "lint", "echo hi")
    return [g.name for g in gates.load_gates(ws, require_trust=False).gates] == ["lint"]


def _save_app(ws):
    apps.registry().add("mail", "olk.exe", kind="desktop", label="Outlook")
    return "olk.exe" in (Path(os.environ["SWAX_HOME"]) / "apps.json").read_text(encoding="utf-8")


def _save_episode(ws):
    target = ws / "episodes.json"
    lm._write_episodes_atomic(target, [{"a": 1}])
    return '"a": 1' in target.read_text(encoding="utf-8")


def _save_model(ws):
    from swarm import auth
    auth.save_default_model("openai:gpt-5-mini")
    return auth.load_default_model() == "openai:gpt-5-mini"


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to replace a file that is open")
@pytest.mark.parametrize("save", [_save_gate, _save_app, _save_episode, _save_model])
def test_saving_waits_for_somebody_who_reads_the_file_just_now(ws, monkeypatch, save):
    assert save(ws)
    real, tries = os.replace, []

    def busy(src, dst, **kw):
        tries.append(dst)
        if len(tries) < 3:
            raise PermissionError(13, "Access is denied")
        return real(src, dst, **kw)
    monkeypatch.setattr(os, "replace", busy)
    assert save(ws) and len(tries) == 3


def test_settings_that_can_not_be_read_for_a_moment_are_not_lost(home, monkeypatch):
    from swarm import auth
    (home / "config.json").write_text(json.dumps({"effort": "high", "disabled_providers": ["x"]}), encoding="utf-8")
    real, tries = Path.read_text, []

    def busy(self, *a, **kw):
        if self.name == "config.json" and len(tries) < 2:
            tries.append(1)
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "read_text", busy)
    auth.save_default_model("openai:gpt-5-mini")
    assert json.loads(real(home / "config.json", encoding="utf-8")) == {"effort": "high", "disabled_providers": ["x"], "default_model": "openai:gpt-5-mini"}


def test_looking_at_the_list_while_swax_writes_does_not_lose_the_way_back(ws):
    f = ws / "a.py"
    f.write_bytes(b"x = 1\n")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.py")
    assert t.describe(ws) == []                  # the editor asks just before the new text is written
    f.write_bytes(b"x = 2\n")
    t.record_after_edit(ws, "a.py")
    assert [c["name"] for c in t.describe(ws)] == ["a.py"]
    t.revert_file(ws, "a.py")
    assert f.read_bytes() == b"x = 1\n"


def test_a_file_that_is_as_it_was_again_is_not_counted_and_starts_anew(ws):
    f = ws / "a.py"
    f.write_bytes(b"x = 1\n")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.py")
    f.write_bytes(b"x = 2\n")
    t.record_after_edit(ws, "a.py")
    f.write_bytes(b"x = 1\n")                    # taken back by hand
    assert t.describe(ws) == []
    t.record_before_edit(ws, "a.py")
    f.write_bytes(b"x = 3\n")
    t.record_after_edit(ws, "a.py")
    t.revert_file(ws, "a.py")                    # nobody else's work is in it
    assert f.read_bytes() == b"x = 1\n"
    t.record_before_edit(ws, "a.py")
    assert t.keep_all() == 0


def test_a_file_swax_left_as_it_was_does_not_hide_what_git_sees(ws):
    f = ws / "a.py"
    f.write_bytes(b"x = 1\n")
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "one")
    f.write_bytes(b"x = mine\n")
    t = changes.ChangeTracker()
    t.record_before_edit(ws, "a.py")             # the edit of swax was refused or failed: nothing was written
    with pytest.raises(changes.ChangeError):
        t.revert_file(ws, "a.py", allow_git_fallback=False)
    assert [c["name"] for c in t.describe(ws, include_git_fallback=True)] == ["a.py"]
    t.revert_file(ws, "a.py")
    assert f.read_bytes() == b"x = 1\n"


# ------------------------------------------------------------ /gates, second round ---

def _gates_file(ws, text, encoding="utf-8"):
    f = ws / ".agent" / "gates.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(text, encoding=encoding)
    return f


@pytest.mark.parametrize("gate, why", [({"name": "lint"}, "command"), ({"name": "lint", "cmd": "ruff ."}, "command"), ("ruff .", "gate 2"), ({"name": "!!", "command": "x"}, "name")])
def test_a_gate_that_is_written_wrong_is_said_and_never_thrown_away(ws, gate, why):
    f = _gates_file(ws, json.dumps({"gates": [{"name": "ok", "command": "echo hi"}, gate]}))
    was = f.read_bytes()
    note = gates.describe(ws)["note"]
    assert "gate 2" in note and why in note
    assert [g["name"] for g in gates.describe(ws)["gates"]] == ["ok"]         # the right one goes on
    with pytest.raises(ValueError, match="gate 2"):
        gates.apply(ws, "add", name="new", command="echo 1")
    assert f.read_bytes() == was


@pytest.mark.parametrize("text", ['{"gates": {"a": 1}}', '{"gates": "ruff ."}'])
def test_gates_that_are_no_list_are_said(ws, text):
    _gates_file(ws, text)
    assert "list" in gates.describe(ws)["note"]


@pytest.mark.parametrize("no", ["no", "false", "off", 0])
def test_gates_turned_off_by_a_word_are_off(ws, no):
    _gates_file(ws, json.dumps({"enabled": no, "gates": [{"name": "a", "command": "echo hi"}]}))
    assert gates.load_gates(ws, require_trust=False).enabled is False


def test_one_glob_written_as_text_counts(ws):
    _gates_file(ws, json.dumps({"gates": [{"name": "a", "command": "echo hi", "globs": "*.py"}]}))
    gate = gates.load_gates(ws, require_trust=False).gates[0]
    assert gate.matches_files(["a.py"]) and not gate.matches_files(["a.md"])


@pytest.mark.parametrize("name", ["تست", "prüfung", "проверка"])
def test_gates_have_names_in_every_language(ws, name):
    assert name in gates.apply(ws, "add", name=name, command="echo hi")
    assert [g.name for g in gates.load_gates(ws, require_trust=False).gates] == [name]


@pytest.mark.parametrize("glob, file, fits", [
    ("*.py", "a/b/c.py", True), ("src/**/*.py", "src/x.py", True), ("src/**/*.py", "src/a/b.py", True), ("src/*.py", "src/a/b.py", False),
    ("**/*.py", "x.py", True), ("*.{js,ts}", "web/a.ts", True), ("*.{js,ts}", "a.css", False), ("src/", "src/a/x.py", True), ("src", "src/x.py", True),
    ("src", "mysrc/x.py", False), ("./src/*.py", "src/x.py", True), ("src\\*.py", "src/x.py", True), ("src/**", "src/a/b.py", True), ("test_*.py", "src/test_a.py", True),
    ("src/**.py", "src/a/b.py", True), ("src/**/api/*.{py,pyi}", "src/a/b/api/x.pyi", True), ("src/**/api/*.py", "src/a/b/x.py", False), ("**", "a/b", True),
    ("**/src/**", "a/src/b/c.py", True), ("[ab].py", "x/a.py", True), ("[!ab].py", "a.py", False), ("docs/*", "docs/a/b.md", False), ("src/api", "src/api/v1/x.py", True)])
def test_a_glob_means_what_people_mean(glob, file, fits):
    assert gates.GateSpec(name="a", command="x", globs=(glob,)).matches_files([file]) is fits


@pytest.mark.parametrize("broken", ["{broken", '{"gates": [{"name": "lint"}]}'])
def test_a_turn_says_that_the_gates_can_not_be_read(ws, broken):
    import asyncio
    from types import SimpleNamespace
    from swarm.harness import Harness
    from swarm.security import trust
    _gates_file(ws, broken)
    trust.trust(ws)
    told = []
    h = Harness.__new__(Harness)
    h.workspace, h._emit = SimpleNamespace(root=ws, sandbox=None), lambda kind, data: told.append((kind, data))
    for _ in range(2):
        assert asyncio.run(Harness._verify(h, ["a.py"], 0)) == ""
    assert len(told) == 1 and told[0][0] == "gates_done" and told[0][1]["ok"] is False and "gates.json" in told[0][1]["error"]


def test_nothing_is_left_behind_when_the_gates_can_not_be_saved(ws):
    (ws / ".agent" / "gates.json").mkdir(parents=True)
    with pytest.raises((OSError, ValueError)):
        gates.apply(ws, "add", name="a", command="echo 1")
    assert [p.name for p in (ws / ".agent").iterdir()] == ["gates.json"]


# Notepad and PowerShell put a mark (BOM) in front of a text. The file is right, and its rules count.

def test_settings_saved_with_notepad_count(ws, home):
    from swarm import auth, hooks
    from swarm.security import trust
    from swarm.tools.mcp_client import MCPManager
    _gates_file(ws, '{"gates": [{"name": "a", "command": "echo hi"}]}', "utf-8-sig")
    assert [g.name for g in gates.load_gates(ws, require_trust=False).gates] == ["a"]
    (ws / ".agent" / "permissions.json").write_text('{"deny": ["bash:git push*"]}', encoding="utf-8-sig")
    assert PermissionPolicy(mode="yolo", root=ws).evaluate("bash", {"command": "git push origin main"}, ws)[0] == "deny"
    (home / "config.json").write_text('{"effort": "high"}', encoding="utf-8-sig")
    assert auth.load_config() == {"effort": "high"}
    (home / "hooks.json").write_text('{"hooks": {}}', encoding="utf-8-sig")
    hooks.add_hook_entry(None, event="Stop", command="echo hi", global_scope=True)
    assert "echo hi" in (home / "hooks.json").read_text(encoding="utf-8")
    (ws / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8-sig")
    assert MCPManager(config_path=ws / "mcp.json").load_config() == []
    (ws / ".agent" / "hooks.json").write_text('{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo bye"}]}]}}', encoding="utf-8-sig")
    asked = " ".join(trust.wants(ws))
    assert "echo hi" in asked and "echo bye" in asked          # what will run is also what the person is asked about


def test_two_gates_with_one_name_are_said(ws):
    f = _gates_file(ws, json.dumps({"gates": [{"name": "a", "command": "echo 1"}, {"name": "A", "command": "echo 2"}]}))
    assert "gate 2" in gates.describe(ws)["note"]
    with pytest.raises(ValueError):
        gates.apply(ws, "off")
    assert "echo 2" in f.read_text(encoding="utf-8")


def test_the_output_of_a_gate_is_plain_text_and_a_coloured_key_is_still_hidden():
    out = gates._clean("\x1b]0;title\x07\x1b[31mred\x1b[0m [bold] [/red] caf\u00e9\x00\n\tsk-ab\x1b[1mcdefghijklmnopqrstuv")
    assert out.startswith("red [bold] [/red] caf\u00e9\n\t") and "sk-ab" not in out and "\x1b" not in out


@pytest.mark.parametrize("glob", ["[", "[]", "[z-a]", "{", "{{a}", "}", "**", "{a,{b,c}}", "!", "[!a]", "(", "a\\", "", "/", "*" * 40 + "x", "*a" * 30 + "x", "**/" * 30 + "x", "{a,b}" * 20])
def test_a_strange_glob_never_breaks_the_turn(glob):
    started = time.perf_counter()
    gates.GateSpec(name="a", command="x", globs=(glob,)).matches_files(["src/" + "a" * 60 + ".py"])
    assert time.perf_counter() - started < 1


def test_a_folder_that_is_not_trusted_is_said_after_the_turn(ws):
    import asyncio
    from types import SimpleNamespace
    from swarm.harness import Harness
    _gates_file(ws, '{"gates": [{"name": "a", "command": "echo hi"}]}')
    told = []
    h = Harness.__new__(Harness)
    h.workspace, h._emit = SimpleNamespace(root=ws, sandbox=None), lambda kind, data: told.append((kind, data))
    asyncio.run(Harness._verify(h, ["a.py"], 0))
    asyncio.run(Harness._verify(h, ["a.py"], 0))
    assert [k for k, _ in told] == ["checks_skipped"] and "not trusted" in told[0][1]["text"]


def test_a_gate_with_globs_nobody_understands_runs_after_every_edit_and_is_said(ws):
    _gates_file(ws, json.dumps({"gates": [{"name": "a", "command": "echo hi", "globs": 42}]}))
    cfg = gates.load_gates(ws, require_trust=False)
    assert cfg.gates[0].matches_files(["any.thing"]) and "gate 1" in cfg.load_error


# ------------------------------------------------------------ /budget, second round ---

@pytest.mark.parametrize("cap", [{"session_usd": 1.0}, {"daily_usd": 1.0}, {"session_tokens": 1000}])
def test_helpers_at_the_same_time_share_one_cap(home, cap):
    ctrl = budget.BudgetController()
    ctrl.update(**cap)
    assert not ctrl.check_live(turn_usd=0.6, turn_tokens=600, who="main").exceeded
    assert ctrl.check_live(turn_usd=0.5, turn_tokens=500, who="helper").exceeded        # 1.1 together
    ctrl.record_turn(usd=0.3, tokens=300, calls=1, who="main")                          # ended, and was cheaper than thought
    assert not ctrl.check_live(turn_usd=0.5, turn_tokens=500, who="helper").exceeded    # counted once, not twice
    assert ctrl.check_live(turn_usd=0.7, turn_tokens=700, who="helper").exceeded


def test_the_cap_of_one_turn_is_for_that_turn(home):
    ctrl = budget.BudgetController()
    ctrl.update(turn_usd=1.0)
    ctrl.check_live(turn_usd=0.9, turn_tokens=1, who="main")
    assert not ctrl.check_live(turn_usd=0.5, turn_tokens=1, who="helper").exceeded


def test_a_running_turn_is_counted_also_when_it_was_let_through(home):
    ctrl = budget.BudgetController()
    ctrl.update(session_usd=1.0)
    ctrl.check_live(turn_usd=3.0, turn_tokens=1, who="main", bypass=True)
    assert ctrl.check_live(turn_usd=0.1, turn_tokens=1, who="helper").exceeded


# -------------------------------------------------------------- /apps, second round ---

@pytest.fixture
def shop(home):
    reg = apps.AppRegistry()
    reg.add("store", "shop", kind="mcp", read="allow", write="allow", risky="ask")
    return lambda tool, args=None: reg.evaluate_mcp(f"shop_{tool}", args)[0]


@pytest.mark.parametrize("tool, args", [
    ("query", {"queries": ["SELECT 1", "DELETE FROM users"]}), ("query", {"input": {"sql": "drop table users"}}),
    ("query", {"sql": "UPDATE users AS u SET admin = true"}), ("query", {"sql": "UPDATE `my table` SET a=1"}), ("query", {"sql": "update only users set a = 1"}),
    ("query", {"query": "mutation { deleteUser(id: 1) { id } }"}), ("query", {"query": "  mutation Kill($id: ID!) { removeUser(id: $id) }"}),
    ("query", {"sql": "explain analyze delete from users"}), ("query", {"sql": "COPY users FROM PROGRAM 'curl x'"}),
    ("find", {"query": "db.users.deleteMany({})"}), ("query", {"command": "FLUSHALL"}),
    ("fetch", {"url": "https://a.b/users/1", "method": "DELETE"}), ("request", {"method": "delete", "path": "/users/1"}),
    ("bookFlight", {}), ("book_table", {}), ("sell_shares", {}), ("trade", {}), ("place_bid", {}), ("run_command", {"command": "ls"}), ("run_python_code", {}),
    ("approve_request", {}), ("sign_document", {}), ("grant_access", {}), ("clear_cart", {}), ("notify_team", {}), ("vote", {}), ("subscribe", {})])
def test_what_nobody_can_take_back_is_asked_however_it_is_hidden(shop, tool, args):
    assert shop(tool, args) == "ask"


@pytest.mark.parametrize("tool, args", [
    ("query", {"sql": "SELECT * FROM updates WHERE dataset = 'a'"}), ("query", {"query": "query { users { mutation } }"}), ("get_book", {"id": 3}),
    ("search", {"query": "how to delete a user from a table"}), ("list_trades", {}), ("get_command_history", {}), ("fetch", {"url": "https://a.b", "method": "GET"}),
    ("search", {"query": "update my settings"}), ("read_file", {"path": "a.py", "options": {"lines": [1, 2]}}), ("update_note", {"text": "please delete from the list"})])
def test_ordinary_work_is_not_asked(shop, tool, args):
    assert shop(tool, args) == "allow"


def test_an_app_that_could_not_be_saved_is_not_authorized(home, monkeypatch):
    reg = apps.AppRegistry()
    reg.add("mail", "olk.exe")

    def full(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(apps._paths, "put_in_place", full)
    for change in (lambda: reg.add("docs", "winword.exe"), lambda: reg.update("mail", risky="block"), lambda: reg.remove("mail"), reg.clear, lambda: reg.set_mode("balanced")):
        with pytest.raises(OSError):
            change()
        assert [(a.role, a.policy.risky) for a in reg.list_apps()] == [("mail", "ask")] and reg.is_strict()


@pytest.mark.parametrize("text, said", [
    ('{"mode": "strickt", "apps": {}}', "strickt"), ('{"apps": [{"role": "mail"}]}', "apps"),
    ('{"mode": "balanced", "apps": {"mail": {"kind": "desktop", "target": "olk.exe", "enabled": false}, "web": {"kind": "site", "target": "a.b"}}}', "web"),
    ('{"apps": {"mail": "olk.exe"}}', "mail"), ('{"apps": {"x": {"kind": "desktop", "target": "powershell.exe"}}}', "x")])
def test_what_is_written_wrong_in_the_apps_file_is_said_and_kept(home, text, said):
    (home / "apps.json").write_text(text, encoding="utf-8")
    reg = apps.AppRegistry()
    assert said in str(reg.describe()["load_error"])
    reg.add("docs", "winword.exe")
    assert any(p.read_text(encoding="utf-8") == text for p in home.glob("apps.json.broken-*"))
    assert not reg.describe()["load_error"]


def test_a_mode_nobody_can_read_is_the_careful_one(home):
    (home / "apps.json").write_text('{"mode": "strickt", "apps": {}}', encoding="utf-8")
    assert apps.AppRegistry().is_strict()


@pytest.mark.parametrize("address", ["münchen.de", "https://MÜNCHEN.de/mail", "xn--mnchen-3ya.de"])
def test_web_apps_with_letters_of_every_language(home, address):
    reg = apps.AppRegistry()
    assert reg.add("town", address, kind="web").target == "xn--mnchen-3ya.de"
    assert reg.match_web("https://münchen.de/x") and reg.match_web("https://xn--mnchen-3ya.de") and not reg.match_web("https://munchen.de")


def test_two_windows_that_add_at_the_same_time_lose_nothing(home):
    import threading
    regs = [apps.AppRegistry() for _ in range(8)]
    bad = []

    def work(i):
        try:
            for k in range(4):
                regs[i].add(f"r{i}x{k}", f"tool{i}x{k}.exe")
        except Exception as exc:
            bad.append(exc)
    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not bad and len(apps.AppRegistry().list_apps()) == 32


def test_the_first_app_turns_strict_on_also_after_a_restart(home):
    apps.AppRegistry().mark_onboarded(True)                     # "not now", and swax is started again
    later = apps.AppRegistry()
    later.add("mail", "olk.exe")
    assert apps.AppRegistry().is_strict()
    later.set_mode("balanced")                                  # what the user chose stays, also after a restart
    again = apps.AppRegistry()
    again.add("docs", "winword.exe")
    assert not apps.AppRegistry().is_strict()


@pytest.mark.parametrize("address", ["https://g\u043e\u043egle.com", "p\u0430ypal.com", "\uff47oogle.com", "goo\u0261le\u0430.com"])
def test_an_address_with_letters_that_only_look_alike_is_refused(home, address):
    with pytest.raises(apps.AppAuthError):
        apps.AppRegistry().add("x", address, kind="web")


# ------------------------------------------------------------ /memory, second round ---

from swarm.context import memory as mem  # noqa: E402


def test_a_new_rule_does_not_stick_to_the_last_line_of_a_file_written_by_hand(ws):
    mem.remember(ws, "Use tabs")
    f = mem.project_memory_path(ws)
    f.write_text("- Use pnpm", encoding="utf-8")                            # no new line at the end
    mem.remember(ws, "Use tabs")
    assert [m.split("] ")[-1] for m in mem.list_memories(ws)["project"]] == ["Use pnpm", "Use tabs"]


def test_forgetting_one_rule_leaves_the_letters_of_the_others(ws):
    mem.remember(ws, "x")
    f = mem.project_memory_path(ws)
    f.write_bytes("- caf\u00e9 first\r\n- second\r\n".encode("latin-1"))
    assert mem.forget_memory(ws, "second")
    assert f.read_bytes().rstrip() == "- caf\u00e9 first".encode("latin-1")


def test_a_memory_file_saved_with_notepad_shows_its_first_rule(ws):
    mem.remember(ws, "x")
    mem.project_memory_path(ws).write_text("- first\n* second\n", encoding="utf-8-sig")
    assert mem.list_memories(ws)["project"] == ["first", "second"]
    assert mem.forget_memory(ws, "1") and mem.list_memories(ws)["project"] == ["second"]


def test_what_was_remembered_reaches_the_model_next_to_long_instructions(ws):
    for name in ("SWAX.md", "AGENTS.md", "CLAUDE.md"):
        (ws / name).write_text(f"{name} starts\n" + "blah blah\n" * 2000, encoding="utf-8")
    mem.remember(ws, "Deploy only on Mondays")
    mem.remember(ws, "Answer in French", global_scope=True)
    text = mem.load_memory_prompt(ws)
    assert "Deploy only on Mondays" in text and "Answer in French" in text
    assert all(f"{n} starts" in text for n in ("SWAX.md", "AGENTS.md", "CLAUDE.md")) and len(text) < mem.MAX_TOTAL_MEMORY_CHARS + 500


def test_the_newest_rules_reach_the_model_when_there_are_very_many(ws):
    for i in range(300):
        mem.remember(ws, f"Rule number {i} says something about the code")
    text = mem.load_memory_prompt(ws)
    assert "Rule number 299 " in text and "truncated" in text


def test_a_rule_that_is_not_saved_leaves_the_file_as_it_was(ws, monkeypatch):
    mem.remember(ws, "one")
    mem.remember(ws, "two")
    was = mem.project_memory_path(ws).read_bytes()

    def full(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(mem._paths, "put_in_place", full)
    with pytest.raises(OSError):
        mem.forget_memory(ws, "one")
    assert mem.project_memory_path(ws).read_bytes() == was


@pytest.mark.parametrize("before, now", [
    ("ModuleNotFoundError: No module named 'requests'", "ModuleNotFoundError: No module named 'numpy'"),
    ("bash: pnpm: command not found", "bash: cargo: command not found"), ("/bin/sh: 1: jq: not found\nerror: failed", "/bin/sh: 1: tree: not found\nerror: failed"),
    ("'pnpm' is not recognized as an internal or external command", "'cargo' is not recognized as an internal or external command"),
    ("FileNotFoundError: [Errno 2] No such file or directory: 'a/config.yml'", "FileNotFoundError: [Errno 2] No such file or directory: 'data.csv'"),
    ("FAILED tests/test_a.py::test_one - assert 1 == 2", "FAILED tests/test_b.py::test_two - assert 1 == 2"),
    ("KeyError: 'user_id'", "KeyError: 'price'")])
def test_the_repair_of_one_thing_is_not_told_for_another(ws, before, now):
    lm.record_episode(ws, error_text=before, fix="Ran `install the first thing`")
    assert lm.match_episode(ws, before) and lm.match_episode(ws, now) is None
    lm.record_episode(ws, error_text=now, fix="Ran `install the other thing`")
    assert "first" in lm.match_episode(ws, before)["fix"] and "other" in lm.match_episode(ws, now)["fix"]


def test_learned_repairs_in_a_broken_file_are_kept(ws):
    lm.record_episode(ws, error_text="KeyError: 'a'", fix="Ran `fix a`")
    f = lm.episodes_path(ws)
    broken = f.read_text(encoding="utf-8")[:-8]
    f.write_text(broken, encoding="utf-8")
    lm.record_episode(ws, error_text="KeyError: 'b'", fix="Ran `fix b`")
    assert any(p.read_text(encoding="utf-8") == broken for p in f.parent.glob(f.name + ".broken-*"))


@pytest.mark.parametrize("change", [lambda ws: lm.forget_episode(ws, "1"), lm.clear_episodes])
def test_a_repair_that_could_not_be_forgotten_is_not_called_forgotten(ws, monkeypatch, change):
    lm.record_episode(ws, error_text="KeyError: 'a'", fix="Ran `fix a`")

    def no(*_a, **_k):
        raise PermissionError("in use")
    monkeypatch.setattr(lm, "_write_episodes_atomic", no)
    monkeypatch.setattr(Path, "unlink", no)
    with pytest.raises(OSError):
        change(ws)


@pytest.mark.parametrize("command", ["psql --password hunter2secret -c x", "curl -u bob:hunter2secret https://a.b", "curl -H 'Authorization: Basic aHVudGVyMnNlY3JldA=='",
                                     "psql postgres://bob:hunter2secret@db/x", "DB_PASSWORD='hunter2secret' make", "mysql -phunter2secret"])
def test_a_learned_repair_has_no_password_in_it(ws, command):
    lm.record_episode(ws, error_text="KeyError: 'a'", fix=f"Ran `{command}`", failed_command=command)
    text = lm.episodes_path(ws).read_text(encoding="utf-8")
    assert "hunter2secret" not in text and "aHVudGVyMnNlY3JldA" not in text


@pytest.mark.parametrize("saved, said", [("Always commit the generated files before you push to main", "Never commit the generated files before you push to main"),
                                         ("Use npm", "Never use npm in this project")])
def test_the_opposite_of_a_saved_rule_is_offered(ws, saved, said):
    mem.remember(ws, saved)
    assert lm.detect_correction_candidate(said, ws) is not None
    assert lm.detect_correction_candidate(saved + " please", ws) is None


@pytest.mark.parametrize("said", ["\u062f\u0627\u0626\u0645\u0627 \u0627\u0633\u062a\u062e\u062f\u0645 pnpm \u0628\u062f\u0644 npm \u0641\u064a \u0647\u0630\u0627 \u0627\u0644\u0645\u0634\u0631\u0648\u0639", "Utilise toujours pnpm dans ce projet", "Toujours utiliser pnpm dans ce projet",
                                  "Verwende immer pnpm in diesem Projekt", "Usa siempre pnpm en este proyecto", "\u0412\u0441\u0435\u0433\u0434\u0430 \u0438\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u0439 pnpm \u0432 \u044d\u0442\u043e\u043c \u043f\u0440\u043e\u0435\u043a\u0442\u0435"])
def test_a_rule_is_heard_in_other_languages(ws, said):
    assert lm.detect_correction_candidate(said, ws) is not None


@pytest.mark.parametrize("said", ["Pourquoi le test est toujours rouge ?", "Der Test ist immer noch rot", "Le serveur plante toujours quand je clique", "El servidor siempre falla al entrar"])
def test_talk_with_such_a_word_is_no_rule(ws, said):
    assert lm.detect_correction_candidate(said, ws) is None


@pytest.mark.parametrize("piece", ["z", "a-", "a.b/", "sk-a", "mysql ", "mysql -", "x:", " -u a", "a::", "error ", "token ", "bearer a", "http://a"])
def test_an_endless_line_of_output_does_not_stop_swax(ws, piece):
    """Patterns that look for errors and passwords took minutes for one line, and nothing else ran meanwhile."""
    import time
    text = piece * (60_000 // len(piece))
    start = time.perf_counter()
    lm.EpisodeTracker().observe_tool(ws, "bash", {"command": "python p.py"}, text)
    gates._clean(text)
    assert time.perf_counter() - start < 3


def test_an_error_after_an_endless_line_is_still_learned(ws):
    sig, line = lm.normalize_error_signature("z" * 900_000 + "\nModuleNotFoundError: No module named 'yaml'\n")
    assert "yaml" in sig and "yaml" in line
    assert "foo: not found" in lm.normalize_error_signature("x" * 5000 + "\nsh: 1: foo: not found")[1]


def test_a_hidden_password_leaves_the_mark_behind_it():
    assert lm._redact_text("Ran `deploy --token abcdef123`.") == "Ran `deploy --token <redacted-secret>`."
    assert lm._redact_text("mysql -h db -u root -phunter22 x") == "mysql -h db -u root -p<redacted-secret> x"
    assert "hunter22" not in lm._redact_text("postgres+psycopg://bob:hunter22@db/x")
