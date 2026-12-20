"""swax --headless as a real subprocess: JSON lines in, JSON lines out, offline test models."""
import json
import os
import subprocess
import sys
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
