"""Relentless adversarial, concurrency, cross-platform, CLI, and ACP edge-case suite for Authorized Apps (/apps)."""

from __future__ import annotations

import asyncio
import io
import json
import plistlib
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm.security import apps as apps_mod
from swarm.security.apps import AppAuthError, MAX_BATCH_SIZE
from swarm.security.permissions import PermissionPolicy
from swarm.tools import computer
from swarm.tools.computer import App, Window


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
    yield reg
    reg._loaded_path = None
    reg._loaded_mtime = None
    reg.apps = {}
    reg.mode = "balanced"
    reg.explicit_mode = False
    reg.onboarded = False
    reg.load_error = ""


# ------------------------------------------------------------ 1. Unicode, SSRF, URL Differential & Homoglyphs ---

@pytest.mark.parametrize("bad_desktop", [
    "cmd\u200b.exe",
    "cmd\u202e.exe",
    "olk\ufeff.exe",
    "excel\u200f.exe",
    "excel\u2066.exe",
    "mail\r\n.exe",
    "app\t.exe",
    "a" * 161,
    "com.jetbrains.goland",
    "com.jetbrains.webstorm",
    "COM.APPLE.TERMINAL",
    "POWERSHELL.EXE",
    "TaskMgr.exe",
    "RegEdit.exe",
])
def test_unicode_invisible_and_cross_platform_off_limits_rejected(isolated_apps, bad_desktop):
    with pytest.raises(AppAuthError):
        isolated_apps.add("tool", bad_desktop, kind="desktop")


@pytest.mark.parametrize("bad_web", [
    "http://169.254.169.254/latest/meta-data/",
    "http://169.254.170.2/v2/credentials",
    "http://169.254.1.1/",
    "http://100.100.100.200/latest/meta-data/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "https://metadata.goog/",
    "https://mail.google.com\\@evil.com",
    "https://evil.com\\@mail.google.com",
    "https://mail.google.com:99999/inbox",
    "https://mail.google.com:abc/inbox",
    "https://mail.g\u043e\u043egle.com/inbox",      # Cyrillic 'о' homoglyph
    "https://\uff4d\uff41\uff49\uff4c.google.com", # Fullwidth homoglyph
    "*.*.office.com",
    ".office.com",
    "https://.office.com",
    "https://mail..google.com",
    "https://mail.google.com\u200b",
    "https://mail.google.com/\r\nX-Inject: 1",
])
def test_ssrf_metadata_backslash_homoglyph_and_malformed_urls_blocked(isolated_apps, bad_web):
    with pytest.raises(AppAuthError):
        isolated_apps.add("mail", bad_web, kind="web")
    diag = isolated_apps.check_diagnostic(bad_web)
    assert diag["read"]["verdict"] == "deny" and diag["write"]["verdict"] == "deny"


def test_default_ports_fqdn_trailing_dot_and_query_spoofing(isolated_apps):
    # Authorize with explicit default port :443 and trailing dot -> normalizes cleanly to mail.google.com
    entry = isolated_apps.add("mail", "HTTPS://MAIL.GOOGLE.COM.:443/mail/u/0/#inbox", kind="web", label="Gmail")
    assert entry.target == "mail.google.com"

    # Matches with or without :443 and trailing dot
    assert isolated_apps.match_web("https://mail.google.com/inbox")
    assert isolated_apps.match_web("https://mail.google.com:443/inbox")
    assert isolated_apps.match_web("https://mail.google.com./inbox")

    # Query / fragment / path spoofing NEVER matches
    assert not isolated_apps.match_web("https://evil.com/?next=https://mail.google.com")
    assert not isolated_apps.match_web("https://evil.com/#mail.google.com")
    assert not isolated_apps.match_web("https://evil.com/mail.google.com")

    # Localhost default port :80 vs explicit :3000
    loc = isolated_apps.add("localweb", "http://localhost:80/app", kind="web")
    assert loc.target == "localhost"
    assert isolated_apps.match_web("http://localhost/dashboard")


def test_browser_empty_and_new_tab_titles_never_match_web_apps(isolated_apps):
    isolated_apps.add("mail", "mail.google.com", kind="web", label="Gmail")
    for title in ("", "   ", "New Tab - Google Chrome", "Google Chrome", "Settings - Microsoft Edge", "about:blank - Mozilla Firefox"):
        assert not isolated_apps.window_visible("chrome.exe", title)
        assert not isolated_apps.window_visible("msedge.exe", title)


# ------------------------------------------------------------ 2. Disk Tampering & Fail-Closed Resilience ---

def test_tampered_string_false_enabled_and_malicious_aliases_fail_closed(isolated_apps):
    p = isolated_apps.path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "version": 1,
        "mode": "strict",
        "apps": {
            "mail": {
                "kind": "desktop",
                "target": "olk.exe",
                "label": "Outlook",
                "enabled": "false",          # string "false" MUST NOT fail open via bool("false")!
                "policy": None,              # null policy -> safe defaults
                "aliases": ["outlook.exe", "cmd.exe", "1password.exe", "../bad.exe"],
            },
            "broken_entry": "not-a-dict",
        },
    }), encoding="utf-8")
    isolated_apps._loaded_mtime = None
    mail = isolated_apps.get("mail")
    assert mail is not None
    assert mail.enabled is False
    assert "outlook.exe" in mail.aliases
    assert "cmd.exe" not in mail.aliases and "1password.exe" not in mail.aliases
    # Paused mail is denied
    v, why = isolated_apps.evaluate_computer(app_target="olk.exe", app_name="Outlook", acts=False, risky=False)
    assert v == "deny" and "paused" in why


def test_apps_json_as_directory_fails_closed_without_crash(isolated_apps):
    isolated_apps.path.mkdir(parents=True, exist_ok=True)
    isolated_apps._loaded_mtime = None
    assert isolated_apps.is_strict() is True
    assert isolated_apps.list_apps() == []
    v, why = isolated_apps.evaluate_computer(app_target="excel.exe", app_name="Excel", acts=False, risky=False)
    assert v == "deny" and "could not be loaded" in why


def test_update_cannot_rename_label_to_off_limits_or_inject_string_false(isolated_apps):
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook")
    with pytest.raises(AppAuthError, match="off-limits"):
        isolated_apps.update("mail", label="1Password")
    with pytest.raises(AppAuthError, match="off-limits"):
        isolated_apps.update("mail", label="Windows Security")
    # String "false" to update(enabled="false") disables cleanly
    upd = isolated_apps.update("mail", enabled="false")  # type: ignore[arg-type]
    assert upd.enabled is False


# ------------------------------------------------------------ 3. Thread-Safety Concurrency Stress ---

def test_concurrent_registry_reads_and_writes_stay_consistent(isolated_apps):
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            role = f"app{idx}"
            isolated_apps.add(role, f"custom{idx}.exe", kind="desktop", label=f"Custom {idx}")
            isolated_apps.update(role, write="block" if idx % 2 else "allow", risky="block")
            isolated_apps.evaluate_computer(app_target=f"custom{idx}.exe", app_name=f"Custom {idx}", acts=True, risky=False)
            isolated_apps.check_diagnostic(f"custom{idx}.exe")
            isolated_apps.prompt_manifest()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"Concurrency errors: {errors}"
    assert len(isolated_apps.list_apps()) == 10
    parsed = json.loads(isolated_apps.path.read_text(encoding="utf-8"))
    assert len(parsed["apps"]) == 10


# ------------------------------------------------------------ 4. check_diagnostic Bare Domains & MCP Tools ---

def test_check_diagnostic_bare_domains_empty_targets_and_mcp_tools(isolated_apps):
    isolated_apps.add("mail", "mail.google.com", kind="web", label="Gmail", read="allow", write="allow", risky="ask")
    isolated_apps.add("crm", "gmail", kind="mcp", label="Gmail MCP", read="allow", write="allow", risky="block")

    # Bare domain without https://
    d_ok = isolated_apps.check_diagnostic("mail.google.com")
    assert d_ok["kind"] == "web" and d_ok["read"]["verdict"] == "allow"

    d_evil = isolated_apps.check_diagnostic("evil-mail.google.com")
    assert d_evil["kind"] == "web" and d_evil["read"]["verdict"] == "deny"

    # Empty / whitespace target
    d_empty = isolated_apps.check_diagnostic("   ")
    assert d_empty["read"]["verdict"] == "deny" and "cannot be empty" in d_empty["read"]["reason"].lower()

    # Specific MCP tool names
    d_send = isolated_apps.check_diagnostic("gmail_send_message")
    assert d_send["kind"] == "mcp" and d_send["risky"]["verdict"] == "deny"
    d_list = isolated_apps.check_diagnostic("gmail_list_messages")
    assert d_list["kind"] == "mcp" and d_list["read"]["verdict"] == "allow"

    # Paused MCP server -> bare server & tool both deny
    isolated_apps.update("crm", enabled=False)
    assert isolated_apps.check_diagnostic("gmail")["read"]["verdict"] == "deny"
    assert isolated_apps.check_diagnostic("gmail_list_messages")["read"]["verdict"] == "deny"


# ------------------------------------------------------------ 5. Cross-Platform macOS & Linux Discovery Edges ---

def test_macos_launchservices_plist_parsing_and_malformed_handling(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    plist_dir = tmp_path / "Library" / "Preferences" / "com.apple.LaunchServices"
    plist_dir.mkdir(parents=True)
    plist_file = plist_dir / "com.apple.launchservices.secure.plist"

    # 1. Valid plist
    plist_file.write_bytes(plistlib.dumps({
        "LSHandlers": [
            {"LSHandlerURLScheme": "mailto", "LSHandlerRoleAll": "com.apple.mail"},
            {"LSHandlerContentType": "org.openxmlformats.spreadsheetml.sheet", "LSHandlerRoleAll": "com.microsoft.excel"},
            {"LSHandlerContentType": "com.adobe.pdf", "LSHandlerRoleViewer": "com.apple.preview"},
            "garbage-non-dict-entry",
        ],
    }))
    res = apps_mod._mac_launchservices_defaults()
    assert "com.apple.mail" in res["mail"]
    assert "com.microsoft.excel" in res["spreadsheet"]
    assert "com.apple.preview" in res["pdf"]

    # 2. Malformed plist -> returns empty dict cleanly without raising
    plist_file.write_bytes(b"not a plist at all")
    assert apps_mod._mac_launchservices_defaults() == {}


def test_linux_xdg_mime_missing_timeout_error_and_success(monkeypatch):
    # 1. xdg-mime missing
    monkeypatch.setattr(apps_mod.shutil, "which", lambda _name: None)
    assert apps_mod._linux_xdg_default("x-scheme-handler/mailto") == ""

    # 2. xdg-mime timeout
    monkeypatch.setattr(apps_mod.shutil, "which", lambda _name: "/usr/bin/xdg-mime")
    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="xdg-mime", timeout=1.5)
    monkeypatch.setattr(apps_mod.subprocess, "run", raise_timeout)
    assert apps_mod._linux_xdg_default("x-scheme-handler/mailto") == ""

    # 3. xdg-mime non-zero exit
    monkeypatch.setattr(apps_mod.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=2, stdout=""))
    assert apps_mod._linux_xdg_default("x-scheme-handler/mailto") == ""

    # 4. xdg-mime success
    monkeypatch.setattr(apps_mod.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="org.mozilla.Thunderbird.desktop\n"))
    assert apps_mod._linux_xdg_default("x-scheme-handler/mailto") == "org.mozilla.Thunderbird.desktop"


def test_detect_running_exes_never_returns_off_limits(monkeypatch):
    wins = [
        Window(1, 10, "cmd.exe", "Command Prompt", "cmd"),
        Window(2, 20, "1password.exe", "1Password", "Vault"),
        Window(3, 30, "code.exe", "VS Code", "swax"),
        Window(4, 40, "excel.exe", "Excel", "Book1"),
    ]
    monkeypatch.setattr(computer, "supported", lambda: True)
    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=lambda op: wins if op == "windows" else []))
    running = apps_mod.detect_running_exes()
    assert running == {"excel.exe"}


# ------------------------------------------------------------ 6. Unseen CLI /apps Inputs & Busy Agent ---

def test_cli_apps_unseen_inputs_aliases_wizard_errors_and_busy_execution(isolated_apps, monkeypatch):
    from rich.console import Console
    from swarm.cli import app as cli_app, gui as ui

    buf = io.StringIO()
    monkeypatch.setattr(ui, "console", Console(file=buf, force_terminal=False, width=120))
    fake_runner = SimpleNamespace(
        harness=SimpleNamespace(toolbox=SimpleNamespace(mcp=SimpleNamespace(describe=lambda: []))),
    )
    monkeypatch.setattr(cli_app, "runner", fake_runner)
    monkeypatch.setattr(cli_app, "busy", lambda: True)       # MUST work even while agent is busy!
    monkeypatch.setattr(computer, "supported", lambda: False)

    def run_cmd(line: str) -> str:
        buf.seek(0)
        buf.truncate(0)
        cli_app.handle_command(line)
        return buf.getvalue()

    # Works while agent is busy!
    assert "Authorized Apps" in run_cmd("/apps")
    assert "Authorized Apps" in run_cmd("/apps status")
    assert "Authorized Apps" in run_cmd("/apps show")

    # Unseen malformed CLI inputs
    assert "Usage:" in run_cmd("/apps add")
    assert "Usage:" in run_cmd("/apps add mail")
    assert "Invalid role" in run_cmd('/apps add "" ""')
    assert "Missing value" in run_cmd("/apps add mail olk.exe --label")
    assert "Usage:" in run_cmd("/apps list extra-arg")
    assert "takes no extra arguments" in run_cmd("/apps suggest extra")
    assert "takes no extra arguments" in run_cmd("/apps wizard extra")
    assert "Usage:" in run_cmd("/apps mode strict extra")
    assert "Usage:" in run_cmd("/apps remove mail extra")
    assert "Refused" in run_cmd("/apps clear --force")
    assert "Refused" in run_cmd("/apps clear --yes extra")
    assert "Usage:" in run_cmd("/apps check")
    assert "Usage:" in run_cmd("/apps policy mail write")
    assert "Unknown policy field" in run_cmd("/apps policy mail bogus allow")

    # Case-insensitive commands, duplicate flags (last wins), quoted names & unclosed quote refusal
    out = run_cmd("/APPS ADD MAIL OLK.EXE --read ask --read allow --write block --risky block")
    assert "Authorized mail" in out and "read=allow" in out and "write=block" in out
    assert "Invalid desktop app identifier" in run_cmd('/apps add docs "Microsoft Word')   # stray quote rejected cleanly without crash
    assert "Authorized docs" in run_cmd('/apps add docs "winword.exe" --label "Microsoft Word"')

    # Subcommand aliases: pause, resume, rm, delete
    assert "Paused authorized app mail" in run_cmd("/apps pause mail")
    assert "Enabled authorized app mail" in run_cmd("/apps resume mail")
    assert "Removed authorized app docs" in run_cmd("/apps rm docs")
    assert "No authorized app for role" in run_cmd("/apps delete nonexistent")

    # Wizard interactive edge inputs (0, -1, 99, abc, duplicate 1,1, EOFError, KeyboardInterrupt, skip)
    monkeypatch.setattr(apps_mod, "suggest_apps", lambda **_: {
        "suggestions": [
            {"role": "spreadsheet", "kind": "desktop", "target": "excel.exe", "label": "Excel", "is_default": True, "is_running": False, "already_authorized": False, "recommended": True, "reason": "Default", "default_policy": {"read": "allow", "write": "allow", "risky": "ask"}},
        ],
        "total_scanned": 5,
        "platform": "win32",
    })
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))

    for bad_pick, expected in (("0", "out of range"), ("99", "out of range"), ("-1", "Invalid selection"), ("abc", "Invalid selection")):
        monkeypatch.setattr("builtins.input", lambda _p="", v=bad_pick: v)
        assert expected in run_cmd("/apps wizard")

    monkeypatch.setattr("builtins.input", lambda _p="": (_ for _ in ()).throw(EOFError()))
    assert "Skipped" in run_cmd("/apps wizard")

    monkeypatch.setattr("builtins.input", lambda _p="": (_ for _ in ()).throw(KeyboardInterrupt()))
    assert "Skipped" in run_cmd("/apps wizard")

    monkeypatch.setattr("builtins.input", lambda _p="": "1, 1, 1")
    assert "Authorized 1 app(s)" in run_cmd("/apps wizard")


# ------------------------------------------------------------ 7. ACP _swax/apps Malformed & DoS Payloads ---

def test_acp_apps_rejects_malformed_dos_and_adversarial_payloads(isolated_apps, monkeypatch):
    from swarm.cli.acp import ACPServer, ProtocolError

    server = ACPServer(io.StringIO(), io.StringIO())
    monkeypatch.setattr(computer, "supported", lambda: False)

    async def call(params):
        return await server.apps(params)

    # Unknown action / non-string do
    with pytest.raises(ProtocolError):
        asyncio.run(call({"do": "drop_table"}))
    with pytest.raises(ProtocolError):
        asyncio.run(call({"do": 123}))

    # Bad limit in suggest
    with pytest.raises(ProtocolError, match="integer"):
        asyncio.run(call({"do": "suggest", "limit": "not-an-int"}))

    # add_batch non-list & > MAX_BATCH_SIZE DoS cap
    with pytest.raises(ProtocolError, match="items list"):
        asyncio.run(call({"do": "add_batch", "items": "not-a-list"}))
    with pytest.raises(ProtocolError, match="Too many items"):
        asyncio.run(call({"do": "add_batch", "items": [{"role": f"r{i}", "target": f"a{i}.exe", "exact": True} for i in range(MAX_BATCH_SIZE + 1)]}))

    # add_batch with garbage elements doesn't crash
    res = asyncio.run(call({"do": "add_batch", "items": [None, 123, {}, {"role": "mail", "target": "olk.exe", "exact": True}]}))
    assert len(res["batch"]["added"]) == 1 and len(res["batch"]["errors"]) == 3

    # update with string "false" disables cleanly, and off-limits label rejected
    upd = asyncio.run(call({"do": "update", "role": "mail", "enabled": "false"}))
    assert upd["saved"]["enabled"] is False
    with pytest.raises(ProtocolError):
        asyncio.run(call({"do": "update", "role": "mail", "label": "Command Prompt"}))
