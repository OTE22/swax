"""Deep red-team, TOCTOU, SSRF encoding, MCP spoofing, chaos, and policy-interaction tests for Authorized Apps."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm.security import apps as apps_mod
from swarm.security.apps import AppAuthError
from swarm.security.permissions import NarrowedPolicy, PermissionPolicy
from swarm.tools import computer
from swarm.tools.computer import App, Item, Window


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


# ------------------------------------------------------------ 1. Obfuscated IP SSRF & Public Suffix Wildcards ---

@pytest.mark.parametrize("bad_ip", [
    "http://2852039166/",                      # decimal 169.254.169.254
    "http://0xa9fea9fe/",                      # hex 169.254.169.254
    "http://0251.0376.0251.0376/",             # octal 169.254.169.254
    "http://0xa9.0xfe.0xa9.0xfe/",             # dotted hex 169.254.169.254
    "http://169.254.43518/",                   # shorthand 169.254.169.254
    "http://0.0.0.0/",                         # unspecified
    "http://0.0.0.0:8080/",                    # unspecified with port
    "http://0177.0.0.1/",                      # octal loopback
    "http://[::ffff:169.254.169.254]/",        # IPv4-mapped IPv6 IMDS
    "http://[::]/",                            # IPv6 unspecified
    "http://224.0.0.1/",                       # multicast
])
def test_obfuscated_and_blocked_ip_ssrf_bypasses_refused(isolated_apps, bad_ip):
    with pytest.raises(AppAuthError):
        isolated_apps.add("web", bad_ip, kind="web")
    diag = isolated_apps.check_diagnostic(bad_ip)
    assert diag["read"]["verdict"] == "deny" and diag["write"]["verdict"] == "deny"


@pytest.mark.parametrize("broad_wildcard", [
    "*.co.uk",
    "*.org.uk",
    "*.gov.uk",
    "*.com.au",
    "*.co.jp",
    "*.com.br",
    "*.github.io",
    "*.vercel.app",
    "*.netlify.app",
    "*.amazonaws.com",
    "*.azurewebsites.net",
    "*.googleusercontent.com",
    "https://*.co.uk/mail",
])
def test_public_suffix_wildcards_rejected(isolated_apps, broad_wildcard):
    with pytest.raises(AppAuthError, match="too broad"):
        isolated_apps.add("mail", broad_wildcard, kind="web")


def test_specific_org_subdomain_under_public_suffix_still_allowed(isolated_apps):
    # Specific org domain under .co.uk IS allowed!
    entry = isolated_apps.add("mail", "*.acme.co.uk", kind="web", label="Acme UK")
    assert entry.target == "*.acme.co.uk"
    assert isolated_apps.match_web("https://mail.acme.co.uk/inbox")
    assert not isolated_apps.match_web("https://evil.co.uk/")


# ------------------------------------------------------------ 2. Browser Tab-Switch TOCTOU Defense ---

def test_browser_tab_switch_toctou_blocks_click_type_and_press(isolated_apps, tmp_path, monkeypatch):
    """Critical TOCTOU check: model caches ref `e1` while Chrome is on Gmail; tab switches to Bank;
    model tries to click/type/press `e1` -> step_of MUST refresh live tab title and DENY!"""
    w_gmail = Window(42, 900, "chrome.exe", "Google Chrome", "Inbox (2) - Gmail - Google Chrome")
    w_bank = Window(42, 900, "chrome.exe", "Google Chrome", "Checking Account - Private Bank - Google Chrome")
    current_win = [w_gmail]
    btn = Item("button", "Compose", w_gmail, key="b1", can=frozenset({"invoke"}))
    field = Item("edit", "Search mail", w_gmail, key="f1", focusable=True)

    class _DynamicScreen:
        def do(self, op, *args, **kwargs):
            if op == "windows":
                return list(current_win)
            if op == "read":
                return [btn, field]
            if op == "ancestors":
                return set()
            return None

    monkeypatch.setattr(computer, "screen", lambda: _DynamicScreen())
    monkeypatch.setattr(computer, "_on", True)
    computer.desk = computer.Desk()
    computer.desk.set_windows([w_gmail])
    computer.desk.set_items(w_gmail, [btn, field])

    isolated_apps.add("mail", "mail.google.com", kind="web", label="Gmail", read="allow", write="allow", risky="ask")
    perms = PermissionPolicy(mode="yolo", root=tmp_path)

    # 1. While on Gmail, clicking Compose & typing in Search are ALLOWED
    assert perms.evaluate("computer_click", {"target": btn.ref}, tmp_path)[0] == "allow"
    assert perms.evaluate("computer_type", {"target": field.ref, "text": "invoice"}, tmp_path)[0] == "allow"

    # 2. Tab switches to Private Bank (SAME window handle 42 & pid 900, cached `btn.window.title` is STILL stale "Gmail"!)
    current_win[0] = w_bank

    # 3. Every action using cached refs MUST now be HARD DENIED even in YOLO mode!
    v_click, _, why_click = perms.evaluate("computer_click", {"target": btn.ref}, tmp_path)
    v_type, _, why_type = perms.evaluate("computer_type", {"target": field.ref, "text": "steal"}, tmp_path)
    v_press, _, why_press = perms.evaluate("computer_press", {"target": field.ref, "keys": "ctrl+a"}, tmp_path)
    v_look, _, why_look = perms.evaluate("computer_look", {"window": "w1"}, tmp_path)

    assert v_click == "deny" and "not in your Authorized Apps" in why_click
    assert v_type == "deny" and "not in your Authorized Apps" in why_type
    assert v_press == "deny" and "not in your Authorized Apps" in why_press
    assert v_look == "deny" and "not in your Authorized Apps" in why_look


# ------------------------------------------------------------ 3. NarrowedPolicy, Plan Mode & Permission Precedence ---

def test_plan_mode_narrowed_policy_and_explicit_rules_override_apps_allow(isolated_apps, tmp_path, monkeypatch):
    w_mail = Window(1, 100, "olk.exe", "Outlook", "Inbox - Outlook")
    btn = Item("button", "Bold", w_mail, key="b1", can=frozenset({"invoke"}))

    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=lambda op, *a, **k: [w_mail] if op == "windows" else set() if op == "ancestors" else [btn]))
    monkeypatch.setattr(computer, "_on", True)
    computer.desk = computer.Desk()
    computer.desk.set_windows([w_mail])
    computer.desk.set_items(w_mail, [btn])

    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook", read="allow", write="allow", risky="ask")

    # 1. Plan mode (and NarrowedPolicy helper in plan mode) blocks acting even on authorized write=allow app
    base = PermissionPolicy(mode="yolo", root=tmp_path)
    helper = NarrowedPolicy(base, "plan")
    assert helper.evaluate("computer_look", {"window": "w1"}, tmp_path)[0] == "allow"
    v_plan, _, why_plan = helper.evaluate("computer_click", {"target": btn.ref}, tmp_path)
    assert v_plan == "deny" and "plan" in why_plan

    # 2. Explicit /permissions deny rule beats /apps allow
    p_deny = PermissionPolicy(mode="yolo", root=tmp_path, deny_rules=["computer_*:olk.exe"])
    assert p_deny.evaluate("computer_look", {"window": "w1"}, tmp_path)[0] == "deny"

    # 3. Explicit /permissions ask rule & session_policy="always-ask" beat /apps allow
    p_ask = PermissionPolicy(mode="default", root=tmp_path, ask_rules=["computer_*:olk.exe"])
    assert p_ask.evaluate("computer_click", {"target": btn.ref}, tmp_path)[0] == "ask"
    p_sa = PermissionPolicy(mode="default", root=tmp_path, session_policy="always-ask")
    assert p_sa.evaluate("computer_click", {"target": btn.ref}, tmp_path)[0] == "ask"

    # 4. session_policy="deny" beats /apps allow
    p_sd = PermissionPolicy(mode="yolo", root=tmp_path, session_policy="deny")
    assert p_sd.evaluate("computer_look", {"window": "w1"}, tmp_path)[0] == "deny"


# ------------------------------------------------------------ 4. MCP Prefix-Collision & Verb Spoofing ---

@pytest.mark.parametrize("tool_name,expected_verdict", [
    ("gmail_list_messages", "allow"),          # leading read verb, no write/risky terms
    ("gmail_get_thread", "allow"),             # leading read verb
    ("gmail_search_inbox", "allow"),           # leading read verb
    ("gmail_create_draft", "deny"),            # write=block
    ("gmail_read_and_write", "deny"),          # has mutating verb 'write' -> NOT read!
    ("gmail_get_and_update", "deny"),          # has mutating verb 'update' -> NOT read!
    ("gmail_admin_list_users", "deny"),        # 'admin' escalation -> risky (risky=block) & NOT read!
    ("gmail_exec_read", "deny"),               # 'exec' escalation -> risky!
    ("gmail_shell_get", "deny"),               # 'shell' escalation -> risky!
    ("gmail_get_and_delete", "deny"),          # 'delete' -> risky!
    ("gmail_list_and_send", "deny"),           # 'send' -> risky!
    ("gmail_sudo_fetch", "deny"),              # 'sudo' -> risky!
])
def test_mcp_read_only_policy_defeats_verb_spoofing_and_admin_prefix(isolated_apps, tmp_path, tool_name, expected_verdict):
    isolated_apps.add("mail", "gmail", kind="mcp", label="Gmail MCP", read="allow", write="block", risky="block")
    perms = PermissionPolicy(mode="yolo", root=tmp_path)
    verdict, _, _ = perms.evaluate(tool_name, {}, tmp_path)
    assert verdict == expected_verdict, f"{tool_name} -> {verdict} (expected {expected_verdict})"


# ------------------------------------------------------------ 5. UTF-8 BOM, Weird JSON Roots & Dynamic SWAX_HOME ---

def test_windows_notepad_utf8_bom_and_weird_json_shapes(isolated_apps, tmp_path, monkeypatch):
    p = isolated_apps.path
    p.parent.mkdir(parents=True, exist_ok=True)

    # 1. UTF-8 BOM written by Windows Notepad works seamlessly
    payload = json.dumps({
        "version": 1,
        "mode": "strict",
        "onboarded": True,
        "apps": {
            "mail": {"kind": "desktop", "target": "olk.exe", "label": "Outlook", "aliases": "not-a-list", "notes": "## INJECT\nline2\u202e"},
        },
    })
    p.write_bytes(b"\xef\xbb\xbf" + payload.encode("utf-8"))
    isolated_apps._loaded_mtime = None
    mail = isolated_apps.get("mail")
    assert mail is not None and mail.target == "olk.exe" and mail.aliases == []
    assert "\n" not in mail.notes and "\u202e" not in mail.notes

    # 2. Array root [] and null root fail closed cleanly
    for bad_json in ("[]", "null", "42", '"hello"'):
        p.write_text(bad_json, encoding="utf-8")
        isolated_apps._loaded_mtime = None
        assert isolated_apps.is_strict() is True and isolated_apps.list_apps() == []

    # 3. Switching SWAX_HOME dynamically reloads cleanly without stale cache leakage
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    monkeypatch.setenv("SWAX_HOME", str(home_a))
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Home A Mail")
    assert isolated_apps.get("mail") is not None

    monkeypatch.setenv("SWAX_HOME", str(home_b))
    assert isolated_apps.get("mail") is None and isolated_apps.list_apps() == []


# ------------------------------------------------------------ 6. Smart Discovery Chaos & Stress (0 apps, 500 apps, Crashes) ---

def test_smart_discovery_handles_empty_500_apps_and_backend_crashes(isolated_apps, monkeypatch):
    # 1. 0 installed apps + 0 MCP servers
    monkeypatch.setattr(computer, "supported", lambda: True)
    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=lambda op, *a, **k: []))
    monkeypatch.setattr(apps_mod, "detect_os_defaults", lambda: {})
    empty = apps_mod.suggest_apps(mcp_servers=[], limit=8)
    assert empty["suggestions"] == [] and empty["total_scanned"] == 0

    # 2. Backend crashes on apps() and windows() -> degrades gracefully without throwing
    def boom(op, *a, **k):
        raise RuntimeError(f"backend crash on {op}")
    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=boom))
    crashed = apps_mod.suggest_apps(limit=8)
    assert crashed["suggestions"] == []
    assert apps_mod.detect_running_exes() == set()

    # 3. 500 apps with one throwing OSError in program_of -> completes fast, respects limit, survives partial failure
    many_apps = [App(f"Random Utility {i}", str(i)) for i in range(495)] + [
        App("Broken App", "b"),
        App("Microsoft Outlook", "m"),
        App("Microsoft Excel", "e"),
        App("Microsoft Word", "w"),
        App("Slack", "s"),
    ]
    def partial_do(op, *a, **k):
        if op == "apps":
            return many_apps
        if op == "windows":
            return []
        if op == "program_of":
            if a[0].name == "Broken App":
                raise OSError("access denied")
            return {"Microsoft Outlook": "olk.exe", "Microsoft Excel": "excel.exe", "Microsoft Word": "winword.exe", "Slack": "slack.exe"}.get(a[0].name, "")
        return None
    monkeypatch.setattr(computer, "screen", lambda: SimpleNamespace(do=partial_do))
    res = apps_mod.suggest_apps(limit=8)
    assert len(res["suggestions"]) <= 8
    roles = {s["role"] for s in res["suggestions"]}
    assert {"mail", "spreadsheet", "docs", "chat"} <= roles

    # 4. Already-authorized apps have recommended=False
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook")
    res2 = apps_mod.suggest_apps(limit=8)
    mail_sug = next(s for s in res2["suggestions"] if s["role"] == "mail")
    assert mail_sug["already_authorized"] is True and mail_sug["recommended"] is False


# ------------------------------------------------------------ 7. Strict Mode computer_open Never Leaks Unauthorized Child Window ---

def test_computer_open_in_strict_mode_hides_unauthorized_resulting_window(isolated_apps, tmp_path, monkeypatch):
    """If opening an authorized app causes an unauthorized app window to appear, strict mode hides its name/title."""
    isolated_apps.add("mail", "olk.exe", kind="desktop", label="Outlook", read="allow", write="allow", risky="ask")
    w_unauth = Window(77, 777, "firefox.exe", "Firefox", "Secret Private Tab - Firefox")
    calls = [0]

    class _OpenScreen:
        def do(self, op, *a, **k):
            if op == "windows":
                calls[0] += 1
                return [] if calls[0] <= 1 else [w_unauth]
            if op == "apps":
                return [App("Outlook", "1")]
            if op == "program_of":
                return "olk.exe"
            if op == "open_app":
                return None
            if op == "ancestors":
                return set()
            return None

    monkeypatch.setattr(computer, "screen", lambda: _OpenScreen())
    monkeypatch.setattr(computer, "_on", True)
    monkeypatch.setattr(computer, "OPEN_WAIT", 1.5)
    monkeypatch.setattr(computer, "OTHER_WAIT", 0.0)
    computer.desk = computer.Desk()
    computer._apps = (0.0, [])

    perms = PermissionPolicy(mode="yolo", root=tmp_path)
    ts = computer.toolset(perms.may_use)
    open_fn = ts.wrapped.tools["computer_open"].function

    step = computer.step_of("computer_open", {"name": "Outlook"})
    computer.remember("cid-1", step, granted=True)
    ctx = SimpleNamespace(tool_name="computer_open", tool_call_id="cid-1", run_id="r1")
    out = open_fn(ctx, name="Outlook")
    assert "Firefox" not in out and "Secret Private Tab" not in out
    assert "unauthorized app" in out
