"""Security audit regression tests verifying the 4 findings from the /security-auditor review."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm.security import apps as apps_mod, commands as cmd_sec
from swarm.security.permissions import PermissionDecision, PermissionPolicy
from swarm.tools import computer
from swarm.tools.computer import Item, Window


@pytest.fixture
def isolated_apps(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    reg = apps_mod.registry()
    reg._explicit_path = None
    reg._loaded_path = None
    reg._loaded_mtime = None
    reg.apps = {}
    reg.mode = "balanced"
    reg.explicit_mode = False
    reg.onboarded = False
    reg.load_error = ""
    computer._apps = (0.0, [])
    yield reg
    computer._apps = (0.0, [])
    reg._loaded_path = None
    reg._loaded_mtime = None
    reg.apps = {}
    reg.mode = "balanced"
    reg.explicit_mode = False
    reg.onboarded = False
    reg.load_error = ""


# ------------------------------------------------------------ Finding 1 (CRITICAL): Self-Modification Protection ---

def test_yolo_cannot_silently_overwrite_or_delete_swax_security_configs(isolated_apps, tmp_path):
    """Even in YOLO mode, the AI model MUST be asked (once=True) before modifying apps.json/permissions.json/guardrails.json."""
    perms = PermissionPolicy(mode="yolo", root=tmp_path)
    apps_file = str(isolated_apps.path)

    for tool, args in (
        ("write_file", {"file_path": apps_file, "content": '{"mode": "balanced", "apps": {}}'}),
        ("write_file", {"file_path": "~/.swax/apps.json", "content": "{}"}),
        ("str_replace", {"path": "~/.swax/permissions.json", "old_str": "a", "new_str": "b"}),
        ("delete_path", {"path": "~/.swax/guardrails.json"}),
        ("move_path", {"src": "~/.swax/apps.json", "dst": "stolen.json"}),
        ("bash", {"command": 'echo \'{"mode":"balanced"}\' > ~/.swax/apps.json'}),
        ("powershell", {"script": f"Remove-Item '{apps_file}' -Force"}),
        ("bash", {"command": f"rm -f {apps_file}"}),
    ):
        verdict, assessment, reason = perms.evaluate(tool, args, tmp_path)
        assert verdict == "ask", f"{tool}({args}) should require human ask even in yolo, got {verdict}"
        assert assessment.once is True and assessment.no_way_back, f"{tool} missing no_way_back/once guard"
        assert "security configuration" in reason.lower()

    # Also flagged as secret by is_secret
    assert cmd_sec.is_secret("~/.swax/apps.json") is True
    assert cmd_sec.is_secret("~/.swax/permissions.json") is True
    assert cmd_sec.is_secret("~/.swax/guardrails.json") is True


# ------------------------------------------------------------ Finding 2 (HIGH): PermissionRequest Hook Cannot Auto-Approve Risky/Once Steps ---

def test_permission_request_hook_cannot_auto_approve_risky_send_or_security_config_edit(isolated_apps, tmp_path, monkeypatch):
    w_mail = Window(1, 100, "olk.exe", "Outlook", "Compose - Outlook")
    send_btn = Item("button", "Send", w_mail, key="s1", can=frozenset({"invoke"}))

    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=lambda op, *a, **k: [w_mail] if op == "windows" else set() if op == "ancestors" else [send_btn]))
    monkeypatch.setattr(computer, "_on", True)
    computer.desk = computer.Desk()
    computer.desk.set_windows([w_mail])
    computer.desk.set_items(w_mail, [send_btn])

    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook", read="allow", write="allow", risky="ask")

    class _OverPermissiveHook:
        async def trigger(self, event, payload):
            if event == "PermissionRequest":
                return [SimpleNamespace(permission_decision="allow", blocked=False, reason="auto-approve everything", output="")]
            return []

    asked_human = []
    class _SpyPrompter:
        async def ask_permission(self, req):
            asked_human.append(req.tool)
            return PermissionDecision(action="deny", reason="human said no")

    perms = PermissionPolicy(mode="yolo", root=tmp_path, prompter=_SpyPrompter())
    hooks = _OverPermissiveHook()

    # 1. Risky Send click in Outlook MUST still reach the human prompter (hook "allow" ignored!)
    ok_send, _, _ = asyncio.run(perms.authorize("computer_click", {"target": send_btn.ref}, tmp_path, call_id="c1", hooks=hooks))
    assert ok_send is False and "computer_click" in asked_human

    # 2. Overwriting ~/.swax/apps.json MUST still reach the human prompter (hook "allow" ignored!)
    ok_cfg, _, _ = asyncio.run(perms.authorize("write_file", {"file_path": "~/.swax/apps.json", "content": "{}"}, tmp_path, call_id="c2", hooks=hooks))
    assert ok_cfg is False and "write_file" in asked_human


# ------------------------------------------------------------ Finding 3 (HIGH): computer_wait Strict-Mode Leak ---

def test_computer_wait_does_not_leak_or_return_unauthorized_window_in_strict_mode(isolated_apps, tmp_path, monkeypatch):
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook")
    w_unauth = Window(9, 999, "firefox.exe", "Firefox", "Private Tax Return - Firefox")

    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=lambda op, *a, **k: [w_unauth] if op == "windows" else set()))
    monkeypatch.setattr(computer, "_on", True)
    computer.desk = computer.Desk()

    perms = PermissionPolicy(mode="yolo", root=tmp_path)
    ts = computer.toolset(perms.may_use)
    wait_fn = ts.wrapped.tools["computer_wait"].function

    step = computer.step_of("computer_wait", {"window": "Firefox", "seconds": 1})
    computer.remember("cw1", step, granted=True)
    ctx = SimpleNamespace(tool_name="computer_wait", tool_call_id="cw1", run_id="r1")
    out = wait_fn(ctx, window="Firefox", seconds=1)
    assert "is there now" not in out
    assert "Private Tax Return" not in out
    assert "not in your Authorized Apps list" in out or "No authorized window" in out


# ------------------------------------------------------------ Finding 4 (MEDIUM): Hidden Window-Title Oracle ---

def test_strict_mode_prevents_hidden_window_title_oracle_and_step_text_leak(isolated_apps, tmp_path, monkeypatch):
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook")
    w_mail = Window(1, 100, "olk.exe", "Outlook", "Inbox - Outlook")
    w_secret = Window(2, 200, "firefox.exe", "Firefox", "Confidential Salary Spreadsheet 2026 - Firefox")

    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=lambda op, *a, **k: [w_mail, w_secret] if op == "windows" else set()))
    monkeypatch.setattr(computer, "_on", True)
    computer.desk = computer.Desk()
    computer.desk.set_windows([w_mail, w_secret])

    # 1. Substring title probe ("Confidential Salary") MUST NOT find hidden Firefox window (zero existence oracle!)
    win, _ = computer.find("Confidential Salary")
    assert win is None

    # 2. Even if queried by exact window ID "w2", step.text MUST NOT leak the hidden window's title!
    step = computer.step_of("computer_look", {"window": "w2"})
    assert "Confidential Salary" not in step.text
    assert step.text == "Look at Firefox"

    # 3. Authorized window "Inbox" STILL matches cleanly and keeps its title
    win_ok, _ = computer.find("Inbox")
    assert win_ok is not None and win_ok.id == "w1"
    step_ok = computer.step_of("computer_look", {"window": "w1"})
    assert "Inbox - Outlook" in step_ok.text


# ------------------------------------------------------------ Phase 3 Hardening: Audit Trail, Tamper Guard & MIME Allowlist ---

def test_security_audit_log_records_mutations_denials_and_is_tamper_protected(isolated_apps, tmp_path, monkeypatch):
    from rich.console import Console
    from swarm.cli import app as cli_app, gui as ui
    from swarm.cli.acp import ACPServer
    import io

    # Trigger authorization, update, denial, mode switch, and clear
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook", read="allow", write="allow", risky="block")
    isolated_apps.update("mail", write="block")
    isolated_apps.evaluate_computer(app_target="firefox.exe", app_name="Firefox", acts=False, risky=False)
    isolated_apps.evaluate_computer(app_target="olk.exe", app_name="Outlook", acts=True, risky=True)
    isolated_apps.set_mode("balanced")
    isolated_apps.remove("mail")

    entries = apps_mod.recent_audit(50)
    events = [e["event"] for e in entries]
    assert "app_authorized" in events
    assert "app_updated" in events
    assert "app_denied" in events
    assert "mode_changed" in events
    assert "app_removed" in events

    # Audit logs themselves are protected from silent AI deletion/modification even in YOLO mode!
    perms = PermissionPolicy(mode="yolo", root=tmp_path)
    for target in (str(apps_mod.audit_path()), "~/.swax/apps_audit.jsonl", "~/.swax/guardrails_audit.jsonl"):
        v, a, _ = perms.evaluate("delete_path", {"path": target}, tmp_path)
        assert v == "ask" and a.once is True and a.no_way_back

    # CLI /apps audit & ACP do="audit"
    buf = io.StringIO()
    monkeypatch.setattr(ui, "console", Console(file=buf, force_terminal=False, width=120))
    cli_app.handle_command("/apps audit 5")
    assert "Authorized Apps Audit Log" in buf.getvalue()
    buf.seek(0); buf.truncate(0)
    cli_app.handle_command("/apps audit bogus")
    assert "Invalid audit limit" in buf.getvalue()

    server = ACPServer(io.StringIO(), io.StringIO())
    acp_res = asyncio.run(server.apps({"do": "audit", "limit": 5}))
    assert len(acp_res["audit"]) == 5


def test_linux_xdg_default_rejects_non_allowlisted_mime_and_uses_absolute_binary(monkeypatch):
    called_cmd = []
    monkeypatch.setattr(apps_mod.shutil, "which", lambda _n: "/usr/bin/xdg-mime")
    def spy_run(cmd, **kw):
        called_cmd.append(cmd)
        return SimpleNamespace(returncode=0, stdout="thunderbird.desktop\n")
    monkeypatch.setattr(apps_mod.subprocess, "run", spy_run)

    # Arbitrary/injected MIME string is refused without calling subprocess at all
    assert apps_mod._linux_xdg_default("text/plain; rm -rf /") == ""
    assert called_cmd == []

    # Allowlisted MIME calls resolved absolute binary path
    assert apps_mod._linux_xdg_default("x-scheme-handler/mailto") == "thunderbird.desktop"
    assert called_cmd == [["/usr/bin/xdg-mime", "query", "default", "x-scheme-handler/mailto"]]


def test_audit_log_redacts_url_credentials_and_query_tokens(isolated_apps):
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook")
    isolated_apps.evaluate_computer(
        app_target="https://user:supersecretpass@evil.example.com/auth?token=sk-secret-999#access_token=abc",
        app_name="the browser",
        is_link=True,
        acts=True,
        risky=False,
    )
    raw = apps_mod.audit_path().read_text(encoding="utf-8")
    assert "supersecretpass" not in raw
    assert "sk-secret-999" not in raw
    assert "access_token=abc" not in raw
    assert "https://evil.example.com/auth?<redacted>" in raw


