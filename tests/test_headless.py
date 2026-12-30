"""swax --headless as a real subprocess: JSON lines in, JSON lines out, offline test models."""
import json
import os
import subprocess
import sys

import pytest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]


def headless(tmp_path, *lines, args=()):
    """Run swax --headless with these input lines. Returns (every stdout line as JSON, stderr, exit code)."""
    env = {**os.environ, "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8"}
    stdin = "\n".join(json.dumps(l) if isinstance(l, dict) else l for l in lines) + "\n"
    proc = subprocess.run([sys.executable, "-m", "swarm", "--headless", *args], input=stdin, cwd=tmp_path,
                          env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    out = [json.loads(line) for line in proc.stdout.splitlines()]     # fails if anything isn't JSON
    return out, proc.stderr, proc.returncode


def replies(out):
    return {m["id"]: m for m in out if m["type"] == "reply"}


def test_prompts_replies_and_a_second_session(tmp_path):
    scout_root = tmp_path / "scout"
    scout_root.mkdir()
    out, err, code = headless(
        tmp_path,
        {"id": "p1", "kind": "prompt", "text": "hello"},
        {"id": "s1", "kind": "spawn", "name": "scout", "model": "test:from scout", "root": str(scout_root)},
        {"id": "p2", "to": "scout", "kind": "prompt", "text": "look around"},
        {"id": "ls", "kind": "sessions"},
        args=("test:from main",),
    )
    assert code == 0, err
    r = replies(out)
    assert r["p1"]["result"] == "from main" and r["p2"]["result"] == "from scout"
    assert r["s1"]["result"]["root"] == str(scout_root)
    assert {s["name"] for s in r["ls"]["result"]} == {"main", "scout"}
    events = [m for m in out if m["type"] == "event"]
    for name in ("main", "scout"):
        kinds = [e["kind"] for e in events if e["session"] == name]
        assert kinds[0] == "spawned" and "answer" in kinds and "done" in kinds and kinds[-1] == "closed"
    done = next(e for e in events if e["session"] == "main" and e["kind"] == "done")
    assert done["data"]["usage"]["requests"] == 1                   # dataclasses arrive as plain JSON


def test_plain_text_bad_lines_unknown_kinds_and_event_filter(tmp_path):
    out, err, code = headless(
        tmp_path,
        "just a prompt",
        "{not json",
        {"id": "x", "kind": "explode"},
        {"id": "nobody", "to": "ghost", "kind": "steer", "text": "hi"},
        args=("test", "--events", "answer,done"),
    )
    assert code == 0, err
    errors = [m["error"] for m in out if m["type"] == "reply" and not m["ok"]]
    assert any(e.startswith("bad input") for e in errors)
    assert any("unknown kind 'explode'" in e for e in errors)
    assert any("no session named 'ghost'" in e for e in errors)
    assert {m["kind"] for m in out if m["type"] == "event"} == {"answer", "done"}
    assert any(m["type"] == "reply" and m["ok"] and m["result"] == "ok" for m in out)


def test_shutdown_exits_at_once_and_a_bad_model_fails_on_stderr(tmp_path):
    out, _, code = headless(tmp_path, {"id": "bye", "kind": "shutdown"}, {"id": "late", "kind": "sessions"},
                            args=("test",))
    assert code == 0 and replies(out)["bye"]["ok"] and "late" not in replies(out)

    env_without_key = {"id": "1", "kind": "prompt", "text": "hi"}
    out, err, code = headless(tmp_path, env_without_key, args=("anthropic-nope:x",))
    assert code == 1 and out == [] and "swax --headless:" in err


def test_what_a_script_can_get_wrong_is_said_and_starts_no_turn(tmp_path):
    out, err, code = headless(
        tmp_path, "[]", "null", "42", '"hi"', {},
        {"id": "none", "kind": "prompt"}, {"id": "empty", "kind": "prompt", "text": "  "}, {"id": "number", "kind": "prompt", "text": 5},
        {"id": "name", "kind": "spawn"}, {"id": "folder", "kind": "spawn", "name": "a", "root": str(tmp_path / "nosuch")},
        {"id": "model", "kind": "spawn", "name": "b", "model": "nosuch-model"}, {"id": "switch", "kind": "model", "text": "???"},
        {"id": "ls", "kind": "sessions"}, args=("test:hello",))
    assert code == 0, err
    r = replies(out)
    assert [m for m in out if m["type"] == "event" and m["kind"] == "turn_start"] == []
    assert len([m for m in out if m["type"] == "reply" and m["id"] is None and not m["ok"]]) == 5
    assert all(not r[x]["ok"] for x in ("none", "empty", "number", "name", "folder", "model", "switch"))
    assert "'name'" in r["name"]["error"] and "nosuch" in r["folder"]["error"] and "nosuch-model" in r["model"]["error"]
    assert [s["name"] for s in r["ls"]["result"]] == ["main"] and not (tmp_path / "nosuch").exists()


def test_a_turn_that_failed_is_not_ok(tmp_path):
    """The model can't be reached: the reply said ok, with nothing in it."""
    out, err, code = headless(tmp_path, {"id": "p", "kind": "prompt", "text": "hi"}, args=("test:hello", "--events", "done"))
    assert replies(out)["p"]["ok"] and replies(out)["p"]["outcome"] == "done"
    from concurrent.futures import Future
    import io
    from swarm.bus import Event
    from swarm.cli.headless import Headless
    sent = io.StringIO()
    h, turn = Headless(io.StringIO(), sent, events={"done"}), Future()
    h.on_event(Event(session="main", kind="error", data={"exc": ValueError("no such model")}))
    h.reply_when_done("p", turn, "main")
    turn.set_result(None)
    [said] = [json.loads(x) for x in sent.getvalue().splitlines()]
    assert not said["ok"] and said["error"] == "ValueError: no such model"


def test_shutdown_ends_the_program_while_its_input_stays_open(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(PROJECT), "PYTHONIOENCODING": "utf-8"}
    p = subprocess.Popen([sys.executable, "-m", "swarm", "--headless", "test:hello"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=tmp_path, env=env, text=True)
    try:
        p.stdin.write('{"id": "s", "kind": "shutdown"}\n')
        p.stdin.flush()
        assert p.wait(25) == 0
        assert '"id": "s"' in p.stdout.read()
    finally:
        p.kill()


def test_closing_does_not_wait_for_a_download_nobody_needs():
    """`swax -p` and `shutdown` stayed up to half a minute for the list of models on a slow line."""
    code = ("import asyncio, time\nfrom swarm.within import aside, within\n"
            "async def main():\n"
            "    assert await aside(lambda a: a + 1, 2) == 3\n"
            "    try:\n        await aside(int, 'x')\n        raise SystemExit(3)\n    except ValueError:\n        pass\n"
            "    try:\n        await within(aside(time.sleep, 60), 0.2)\n        raise SystemExit(4)\n    except TimeoutError:\n        pass\n"
            "asyncio.run(main())\nprint('over')")
    p = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    assert p.returncode == 0 and "over" in p.stdout, p.stderr


@pytest.mark.parametrize(("action", "becomes"), [("allow", "allow_once"), ("yes", None), ("", None), ("allow_session", "allow_session"), ("deny", "deny")])
def test_an_answer_to_a_permission_question_is_understood_or_refused(action, becomes):
    """"allow" was taken for "deny", and the reply said ok. What is not understood keeps the question open."""
    import asyncio
    import io
    from types import SimpleNamespace
    from swarm.cli.headless import Headless

    async def go():
        out = io.StringIO()
        h, fut = Headless(io.StringIO(), out), asyncio.get_running_loop().create_future()
        h.perm_prompter.pending["r1"] = (SimpleNamespace(), fut)
        await h.handle(json.dumps({"id": "d", "kind": "perm_decide", "req_id": "r1", "action": action}))
        said = json.loads(out.getvalue())
        if becomes:
            assert said["ok"] and fut.result().action == becomes
        else:
            assert not said["ok"] and "allow_once" in said["error"] and not fut.done() and "r1" in h.perm_prompter.pending
    asyncio.run(go())
