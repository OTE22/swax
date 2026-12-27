"""Tests for:
1. Claude-style foreground timeout -> auto-promote to live BackgroundTask (without killing).
2. Session-wide execution control (`approved` | `always-ask` | `deny` | `reset`),
   `ask_rules` / `session_ask`, and `deny_session` / `always_ask` interactive decisions.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time

from swarm import workspace
from swarm.security.permissions import PermissionDecision, PermissionPolicy
from swarm.tools import local as _local


def test_foreground_bash_timeout_promotes_to_background_and_completes(tmp_path):
    """A foreground shell command exceeding `timeout` moves into ws.bg_tasks instead of being killed."""
    ws = workspace.Workspace(root=tmp_path, name="bg-promote")
    script = (
        f'"{sys.executable}" -u -c '
        '"import time; print(\'STEP1\'); time.sleep(1.8); print(\'STEP2_DONE\')"'
    )
    with workspace.use(ws):
        out = _local.bash(script, timeout=1)
        assert "moved to background:" in out
        m = re.search(r"moved to background:\s*(bg-\d+-[a-z0-9_-]+)", out)
        assert m is not None, f"Expected task_id in output: {out}"
        tid = m.group(1)
        assert tid in ws.bg_tasks

        # Wait for promoted background task to finish printing STEP2_DONE
        deadline = time.time() + 8
        status = ""
        while time.time() < deadline:
            status = _local.bash_status(tid)
            if "STEP2_DONE" in status and "exited" in status:
                break
            time.sleep(0.15)
        assert "STEP2_DONE" in status, f"Promoted task did not complete: {status}"
        _local.kill_all_background(ws)


def test_slow_tests_are_waited_for_and_nobody_is_asked(tmp_path, monkeypatch):
    """Seen in the clinic app: slow tests, four quick looks in a row, and the user was asked "I seem to be stuck, what should I do?"."""
    import asyncio

    from swarm.security.guardrails import GuardrailEngine
    from swarm.tools import toolbox

    ws = workspace.Workspace(root=tmp_path, name="bg-wait")
    monkeypatch.setattr(_local, "QUIET_WAIT", 0.6)
    look = lambda tid, **kw: asyncio.run(toolbox.bash_status(tid, **kw))      # noqa: E731
    with workspace.use(ws):
        _local.bash_background(f'"{sys.executable}" -u -c "import time; time.sleep(3); print(77)"', "tests")
        tid = next(iter(ws.bg_tasks))
        began = time.monotonic()
        assert "running" in look(tid) and time.monotonic() - began < 0.5            # the first look is quick
        assert "running" in look(tid) and time.monotonic() - began >= 0.6           # nothing new: it waits by itself
        out = look(tid, wait=60)
        assert "exited (code 0)" in out and "77" in out and time.monotonic() - began < 30
        assert "77" in _local.bash_kill(tid)                                        # it had ended before: its result is shown
        assert "Error" in look("nothing", wait=60)
        assert _local._whose_code("uv run pytest 2>&1 | tail -5") and not _local._whose_code("uv run pytest") and not _local._whose_code("a | b && c")
        _local.kill_all_background(ws)
    guard = GuardrailEngine(root=tmp_path)
    assert all(guard.check_pre_tool("bash_status", {"task_id": "bg-1"}).allowed for _ in range(7))


def test_session_policy_approved_always_ask_deny_and_reset(tmp_path):
    pm = PermissionPolicy(mode="default", root=tmp_path)

    # 1. session approved -> auto-allows workspace writes & shell (still escalates dangerous cmds)
    pm.set_session_policy("approved")
    v_write, _, _ = pm.evaluate("write_file", {"file_path": "a.py", "content": "x"}, tmp_path)
    v_bash, _, _ = pm.evaluate("bash", {"command": "pytest -q"}, tmp_path)
    v_danger, _, _ = pm.evaluate("bash", {"command": "rm -rf /"}, tmp_path)
    assert v_write == "allow"
    assert v_bash == "allow"
    assert v_danger == "ask"

    # 2. per-rule always-ask overrides session approved AND yolo!
    pm.add_ask("bash:git push*", persist=False)
    v_push, _, _ = pm.evaluate("bash", {"command": "git push origin main"}, tmp_path)
    assert v_push == "ask"
    pm.set_mode("yolo")
    v_push_yolo, _, _ = pm.evaluate("bash", {"command": "git push origin main"}, tmp_path)
    assert v_push_yolo == "ask"

    # 3. session always-ask -> forces ask for non-read tools even in auto-edit mode
    pm.set_mode("auto-edit")
    pm.set_session_policy("always-ask")
    v_read, _, _ = pm.evaluate("read_file", {"file_path": "a.py"}, tmp_path)
    v_edit, _, _ = pm.evaluate("write_file", {"file_path": "a.py", "content": "y"}, tmp_path)
    assert v_read == "allow"
    assert v_edit == "ask"

    # 4. session deny -> blocks all mutating/shell tools, keeps reads allowed
    pm.set_session_policy("deny")
    v_read2, _, _ = pm.evaluate("read_file", {"file_path": "a.py"}, tmp_path)
    v_edit2, _, _ = pm.evaluate("write_file", {"file_path": "a.py", "content": "z"}, tmp_path)
    assert v_read2 == "allow"
    assert v_edit2 == "deny"

    # 5. reset clears session policy + session rules
    pm.set_session_policy("reset")
    assert pm.session_policy == "default"
    assert pm.session_ask == [] and pm.session_allow == [] and pm.session_deny == []


def test_authorize_deny_session_and_always_ask_decisions(tmp_path):
    prompts_seen: list[str] = []

    class FakePrompter:
        def __init__(self, actions: list[str]):
            self.actions = list(actions)

        async def ask_permission(self, req):
            prompts_seen.append(req.tool)
            act = self.actions.pop(0)
            return PermissionDecision(action=act, rule=req.assessment.suggested_rule)  # type: ignore[arg-type]

    pm = PermissionPolicy(mode="default", root=tmp_path, prompter=FakePrompter(["deny_session"]))
    ok1, reason1, _ = asyncio.run(pm.authorize("bash", {"command": "curl example.com"}, tmp_path))
    assert ok1 is False and "denied for session" in reason1
    # Second call auto-denies without prompting again
    ok2, reason2, _ = asyncio.run(pm.authorize("bash", {"command": "curl example.com"}, tmp_path))
    assert ok2 is False and "deny rule" in reason2
    assert len(prompts_seen) == 1

    # always_ask approves once and marks rule as session_ask so next call prompts again
    prompts_seen.clear()
    pm2 = PermissionPolicy(mode="default", root=tmp_path, prompter=FakePrompter(["always_ask", "allow_once"]))
    ok3, reason3, _ = asyncio.run(pm2.authorize("bash", {"command": "pytest"}, tmp_path))
    assert ok3 is True and "always-ask" in reason3
    ok4, _, _ = asyncio.run(pm2.authorize("bash", {"command": "pytest"}, tmp_path))
    assert ok4 is True
    assert len(prompts_seen) == 2
