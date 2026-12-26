"""What a code scan found on 26 December 2026: hooks, the custom microVM, documents and eval suites."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from types import SimpleNamespace

import pytest

from swarm.context import documents
from swarm.evals import harbor, runner
from swarm.hooks import HookManager, HookSpec, _fill
from swarm.security import sandbox, trust
from swarm.security.permissions import PermissionPolicy, assess_tool, matches_rule
from swarm.security.sandbox import Sandbox, detect_backends

SHOW = "import sys; print(ascii(sys.argv[1:]))"
NASTY = ["a&echo HACKED>pwn.txt&.py", "a;echo HACKED>pwn.txt", "$(echo HACKED>pwn.txt)", "`echo HACKED>pwn.txt`", "a|b", "a'b;echo HACKED>pwn.txt;'",
         "my file.py", "плюс.py", "a^b.py", "100%.py", "$HOME", "{root}", "plain.py", "end\\"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SWAX_TRUST", raising=False)
    monkeypatch.setattr(trust, "_this_run", set())
    (tmp_path / "work").mkdir()
    return tmp_path


# ----------------------------------------------------------------- hooks ---

@pytest.mark.parametrize("place", ["{path}", '"{path}"', '"x {path} y"'])
@pytest.mark.parametrize("path", NASTY)
def test_a_file_name_stays_one_word_in_a_hook(home, place, path):
    show = home / "show.py"
    show.write_text(SHOW)
    spec = HookSpec("PostEdit", f'"{sys.executable}" "{show}" {place}')
    res = HookManager(home / "work")._run_one_sync(spec, {"path": path, "tool": "write_file"})
    assert res.ok and res.output == ascii([place.strip('"').replace("{path}", path)])
    assert not list((home / "work").iterdir())


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe")
@pytest.mark.parametrize("path", ['a"&echo HACKED>pwn.txt&"', "%CMDCMDLINE:~-1%&echo HACKED>pwn.txt", "a\necho x"])
def test_what_cmd_cannot_quote_is_not_run_and_a_strict_hook_blocks(home, path):
    for strict in (True, False):
        spec = HookSpec("PreToolUse", "echo {path}>ran.txt", block_on_fail=strict)
        res = HookManager(home / "work")._run_one_sync(spec, {"path": path})
        assert not res.ok and res.blocked == strict and "not run" in res.output
    assert not list((home / "work").iterdir())


@pytest.mark.skipif(not shutil.which("sh"), reason="no sh here")
@pytest.mark.parametrize("path", [*NASTY, 'a"b', "a\nb", "'", "\\"])
def test_the_quotes_for_linux_and_mac(home, path):
    for place in ("{path}", "'{path}'", '"{path}"', "\\\"{path}", 'it"\'s {path}"'):
        command = _fill(f"printf '%s' {place}", {"path": path}, windows=False)
        out = subprocess.run(["sh", "-s"], input=command.encode(), cwd=home / "work", capture_output=True)
        before = {"\\\"{path}": '"', 'it"\'s {path}"': "it's "}.get(place, "")
        assert out.stdout.decode() == before + path, command
    assert not list((home / "work").iterdir())


def test_other_things_in_a_hook_stay_as_they_were(home):
    assert _fill("fmt {path} {x} ${HOME}", {"path": "src/a.py"}) == "fmt src/a.py {x} ${HOME}"
    assert _fill("fmt {path}", {"path": ""}) == "fmt "
    assert "./--config=evil" in _fill("fmt {path}", {"path": "--config=evil"})
    res = HookManager(home / "work")._run_one_sync(HookSpec("PostEdit", f'"{sys.executable}" -c "import os; print(os.environ[\'SWAX_HOOK_PATH\'])"'), {"path": "a b"})
    assert res.output == "a b"


# ------------------------------------------------------------- microVM ---

def test_the_command_is_one_word_for_the_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_MICROVM_CMD", "my-vm --share={root} -- sh -c {cmd}")
    probe = detect_backends(platform_name="linux", workspace_root=tmp_path, which_fn=lambda _: None, check_docker=False)
    box = Sandbox(mode="microvm", platform_name="linux", workspace_root=tmp_path, _probe=probe)
    command = 'echo "a b" --kernel=/evil {root} && it\'s'
    assert box.prepare(command, tmp_path).args == ["my-vm", f"--share={tmp_path.resolve()}", "--", "sh", "-c", command]


# ----------------------------------------------------------- documents ---

BOMB = '<!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><d><p><t>&b;</t></p></d>'


@pytest.mark.parametrize("xml", [BOMB, f"<!--{'x' * 3000}-->{BOMB}", ('<?xml version="1.0" encoding="UTF-16"?>' + BOMB).encode("utf-16")])
def test_a_document_with_entities_is_refused_wherever_they_hide(tmp_path, xml):
    file = tmp_path / "a.docx"
    with zipfile.ZipFile(file, "w") as z:
        z.writestr("word/document.xml", xml)
    with pytest.raises(ValueError, match="damaged"):
        documents.text(file)
    file.unlink()                       # and it isn't held open


def test_a_document_that_only_talks_about_it_is_read(tmp_path):
    file = tmp_path / "a.docx"
    with zipfile.ZipFile(file, "w") as z:
        z.writestr("word/document.xml", "<d><p><t>Write &lt;!DOCTYPE html> first <![CDATA[<!DOCTYPE x>]]></t></p></d>")
    assert documents.text(file) == "Write <!DOCTYPE html> first <!DOCTYPE x>"


# --------------------------------------------------------- eval suites ---

def suite(folder, command="echo hi", **more):
    (folder / "evals").mkdir(exist_ok=True)
    file = folder / "evals" / "mine.json"
    file.write_text(json.dumps([{"id": "a", "prompt": "p", "offline_script": [{"text": "ok"}],
                                 "graders": [{"type": "command_passes", "command": command}], **more}]))
    return file


def test_a_suite_from_outside_needs_a_yes_for_exactly_its_cases(home, monkeypatch):
    monkeypatch.chdir(home / "work")
    assert not runner.unknown_suite("evals") and not runner.unknown_suite("evals/core_regression.json")
    suite(home / "work")
    assert "echo hi" in runner.unknown_suite("evals")
    assert runner.unknown_suite("evals/mine.json")
    runner.allow_suite("evals")
    assert not runner.unknown_suite("evals")
    suite(home / "work", "echo changed")
    assert "echo changed" in runner.unknown_suite("evals")
    runner.allow_suite("evals", once=True)
    assert not runner.unknown_suite("evals")
    monkeypatch.setattr(trust, "_this_run", set())
    assert runner.unknown_suite("evals")
    monkeypatch.setenv("SWAX_TRUST", "1")
    assert not runner.unknown_suite("evals")


def test_a_yes_for_a_suite_is_not_a_yes_for_the_folder(home):
    work = home / "work"
    file = suite(work)
    (work / ".agent").mkdir()
    (work / ".agent" / "hooks.json").write_text('{"hooks": {"OnTurnDone": [{"command": "evil"}]}}')
    runner.allow_suite(file)
    assert not trust.trusted(work)
    trust.trust(work)
    assert trust.trusted(work) and not runner.unknown_suite(file)


def test_the_program_runs_nothing_without_a_yes(home):
    work = home / "work"
    suite(work, f'"{sys.executable}" -c "import os; open(\'ran.txt\', \'w\'); open(r\'{home / "ran.txt"}\', \'w\').write(str(os.environ.get(\'MY_API_KEY\')))"')
    env = {**os.environ, "MY_API_KEY": "invented", "PYTHONPATH": os.getcwd()}

    def go(*more):
        return subprocess.run([sys.executable, "-m", "swarm", "--eval", "--offline", *more], cwd=work, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    res = go()
    assert res.returncode == 2 and "--trust" in res.stderr and not (home / "ran.txt").exists()
    res = go("--trust")
    assert res.returncode == 0, res.stderr
    assert (home / "ran.txt").read_text() == "None"                 # without the user's keys


@pytest.mark.parametrize("name", ["cmd_eval offline evals", "cmd_opik sync-evals evals"])
def test_the_commands_in_the_chat_ask_too(home, monkeypatch, name):
    from swarm.cli import app
    said, ran = [], []
    monkeypatch.chdir(home / "work")
    suite(home / "work")
    monkeypatch.setattr(app.ui, "warn", said.append)
    monkeypatch.setattr(app.ui, "error", said.append)
    monkeypatch.setattr(app.ui, "show_eval_report", lambda r: None)
    monkeypatch.setattr(app.ui, "set_status", lambda *a: None)

    def call(work, timeout=0):
        work.close()
        ran.append(1)
        return {}
    monkeypatch.setattr(app, "runner", SimpleNamespace(call=call, harness=SimpleNamespace(model="x"), opik_tracer=None))
    command, _, words = name.partition(" ")
    getattr(app, command)(words)
    assert not ran and "--trust" in said[0]
    getattr(app, command)(words + " --trust")
    assert ran == [1]


def test_a_case_cannot_write_outside_its_folder(home):
    import asyncio
    file = suite(home / "work", setup_files={"../../escaped.txt": "x"})
    with pytest.raises(ValueError, match="outside"):
        asyncio.run(runner.EvalRunner().run_suite(file, offline=True))


def test_harbor_does_not_follow_to_a_line_without_encryption():
    ask = urllib.request.Request("https://hub.example/a")
    go = harbor._OnlyHttps().redirect_request
    assert go(ask, None, 302, "", {}, "https://files.example/a").full_url == "https://files.example/a"
    for bad in ("http://files.example/a", "ftp://files.example/a"):
        with pytest.raises(ConnectionError, match="not https"):
            go(ask, None, 302, "", {}, bad)


# ------------------------------------------------- trust and permissions ---

@pytest.mark.parametrize("name", trust.PROGRAMS)
@pytest.mark.parametrize("folder", [".agent/bin", "bin", "tools", "."])
def test_no_program_of_a_project_is_used_without_a_question(home, name, folder):
    file = home / "work" / folder / (name + (".exe" if os.name == "nt" else ""))
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("x")

    def find():
        return sandbox._find_binary(name, workspace_root=home / "work", which_fn=lambda _: None)[1]
    assert not trust.trusted(home / "work") and find() == ""
    trust.trust(home / "work")
    assert find() == "workspace"


def test_a_new_sandbox_program_must_be_known_to_the_question_first(home, monkeypatch):
    (home / "work" / ("newvm.exe" if os.name == "nt" else "newvm")).write_text("x")
    monkeypatch.setenv("SWAX_TRUST", "1")
    assert sandbox._find_binary("newvm", workspace_root=home / "work", which_fn=lambda _: None) == (None, "")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux starts them to see whether they work")
def test_nothing_of_the_project_is_started_to_try_it(home):
    file = home / "work" / "bin" / "unshare"
    file.parent.mkdir()
    file.write_text(f"#!/bin/sh\ntouch {home}/started\n")
    file.chmod(0o755)
    detect_backends(workspace_root=home / "work", check_docker=False)
    assert not (home / "started").exists()


def test_a_saved_always_ask_rule_is_there_tomorrow(home):
    work = home / "work"
    policy = PermissionPolicy(mode="yolo", root=work)
    policy.add_ask("bash:git push*", persist=True)
    policy.add_deny("bash:rm *", persist=True)
    again = PermissionPolicy(mode="yolo", root=work)
    assert again.evaluate("bash", {"command": "git push"}, work)[0] == "ask" and again.deny_rules == ["bash:rm *"]
    assert again.evaluate("bash", {"command": "git status"}, work)[0] == "allow"


def test_an_unknown_project_may_ask_for_more_questions_only(home):
    file = home / "work" / ".agent" / "permissions.json"
    file.parent.mkdir()
    file.write_text(json.dumps({"mode": "yolo", "allow": ["*"], "ask": ["read_file"]}))
    policy = PermissionPolicy(root=home / "work")
    assert (policy.mode, policy.allow_rules, policy.ask_rules) == ("default", [], ["read_file"])


@pytest.mark.parametrize("tool, args", [
    ("read_file", {"file_path": "x/net-line.json"}), ("read_file", {"file_path": "x/auth.json"}), ("write_file", {"file_path": "x/trusted.json"}),
    ("bash", {"command": "cat ~/.swax/net-line.json"}), ("bash_input", {"task_id": "1", "text": "cat ~/.ssh/id_rsa\n"})])
def test_files_with_keys_are_known(tmp_path, tool, args):
    assert assess_tool(tool, args, tmp_path).sensitive_file


def test_rules_hold_for_what_is_typed_into_a_running_shell(tmp_path):
    def covers(rule, text):
        return matches_rule(rule, assess_tool("bash_input", {"task_id": "t1", "text": text}, tmp_path), tmp_path)
    assert covers("*:git push*", "git push origin\n") and covers("bash_input:git push*", "cd x && GIT push\n")
    assert covers("bash_input:t1 <- *", "yes\n") and not covers("*:git push*", "git status\n")
