"""Shortcuts that skip slow work must give the same answer as doing all of it."""

from __future__ import annotations

import difflib
import json
from types import SimpleNamespace

import pytest

from swarm import sessions
from swarm.security import guardrails
from swarm.security.guardrails import DLPScanner
from swarm.tools import local

SECRETS = {
    "PEM_PRIVATE_KEY": "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
    "ANTHROPIC_KEY": "sk-ant-" + "a1" * 12, "OPENAI_KEY": "sk-proj-" + "a1" * 12, "OPENROUTER_KEY": "sk-or-v1-" + "a1" * 12,
    "AWS_ACCESS_KEY": "ASIA" + "Q7" * 8, "GITHUB_TOKEN": "ghs_" + "a1" * 14, "GITHUB_PAT": "github_pat_" + "a1" * 14,
    "STRIPE_SECRET": "rk_test_" + "a1" * 9, "SLACK_TOKEN": "xoxb-" + "a1" * 9, "GOOGLE_API_KEY": "AIza" + "a1b2c" * 7,
    "JWT_TOKEN": "eyJ" + "a1" * 6 + ".eyJ" + "a1" * 6 + "." + "a1" * 6, "DB_URL_PASSWORD": "mongodb+srv://bob:hunter22@db.example/x",
    "GITLAB_TOKEN": "glpat-" + "a1" * 11, "HUGGINGFACE_TOKEN": "hf_" + "a1" * 17, "GROQ_KEY": "gsk_" + "a1" * 26, "NPM_TOKEN": "npm_" + "a1" * 18,
    "SENDGRID_KEY": "SG." + "a1" * 11 + "." + "a1" * 21,
}


def test_every_kind_of_secret_is_known_here():
    assert set(SECRETS) == {label for label, _ in guardrails._SECRET_PATTERNS} == set(guardrails._SECRET_SIGNS)


@pytest.mark.parametrize("label", SECRETS)
def test_the_quick_look_misses_no_secret(label):
    text = f"some output\nvalue = {SECRETS[label]} end\n"
    cleaned, found = DLPScanner.redact(text)
    assert label in DLPScanner.find_secrets(text) and found and SECRETS[label] not in cleaned
    assert DLPScanner.redact("task-list of eyJ and postgres") == ("task-list of eyJ and postgres", [])


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "mysql", "mongodb", "mongodb+srv", "redis", "amqp"])
def test_the_quick_look_knows_every_database_address(scheme):
    assert DLPScanner.find_secrets(f"{scheme}://bob:hunter22@db/x") == ["DB_URL_PASSWORD"]


def test_the_closest_line_is_the_one_a_full_comparison_finds():
    lines = [f"    total_{i} = price_{i} * count  # row {i}" for i in range(80)] + ["", "x = 1", "    total_7 = price_7 * count  # row 7"]
    for wanted in ("total_41 = pric_41 * count # row 41", "total_7 = price_7 * count  # row 7", "return None", "x = l"):
        ratios = [difflib.SequenceMatcher(None, wanted, ln.strip()).ratio() if ln.strip() else 0.0 for ln in lines]
        hint, best = local._nearest_match_hint("\n".join(lines), wanted + "\nmore"), max(ratios)
        assert hint.startswith(f"\nClosest match around line {ratios.index(best) + 1} ({best:.0%})") if best >= 0.45 else hint == ""


def test_a_chat_is_listed_without_reading_its_messages(tmp_path, monkeypatch):
    chat = {"version": 1, "session_id": "s1", "title": 'say "messages": é', "root": "r", "model": "m", "created_at": "c", "updated_at": "u",
            "turns": 1, "message_count": 2, "todos": [{"content": '\n  "messages": '}], "messages": [{"text": "x" * 50_000}, {}]}
    whole = json.dumps(chat, indent=2, ensure_ascii=False)
    path = tmp_path / "s1.json"

    def read(raw):
        path.write_bytes(raw.encode("utf-8"))
        return sessions._read_meta(path)
    parsed, real = [], json.loads
    monkeypatch.setattr(sessions, "json", SimpleNamespace(loads=lambda t: parsed.append(len(t)) or real(t)))
    for raw in (whole, whole.replace("\n", "\r\n")):                # as written on Linux and on Windows
        rec = read(raw)
        assert (rec.session_id, rec.title, rec.message_count, rec.todo_count) == ("s1", chat["title"], 2, 1)
    assert max(parsed) < 1000
    later = {k: chat[k] for k in ("session_id", "messages", "title")}       # another order: everything is read
    assert read(json.dumps(later, indent=2)).title == chat["title"] and read(json.dumps(chat)).message_count == 2
    assert read(whole[:-30]) is None and read("") is None and read("[]") is None        # cut off, empty, not a chat
