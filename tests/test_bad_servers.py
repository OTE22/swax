"""The real program against a model server that misbehaves: testing-report/scripts/chaos.py plays it. And the parts of it alone."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic_ai.exceptions import ModelHTTPError

from swarm import resilience

CHAOS = Path(__file__).resolve().parents[1] / "testing-report" / "scripts" / "chaos.py"
KEY = "sk-THE-SECRET-KEY-123456"


@pytest.mark.parametrize("cases", [["good", "401", "length", "cut_text", "cut_tool"], ["empty", "html_200", "garbage_stream", "error_in_stream", "unknown_tool", "bad_args"]])
def test_the_real_program_says_what_is_wrong(tmp_path, cases):
    out = subprocess.run([sys.executable, str(CHAOS), str(tmp_path / "out.json"), *cases], capture_output=True, text=True, encoding="utf-8",
                         env={**os.environ, "SWAX_CMD": f"{sys.executable}|-m|swarm", "PYTHONPATH": str(CHAOS.parents[2])}, timeout=280)
    assert out.returncode == 0, out.stdout + out.stderr
    assert len(json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))) == len(cases)


def test_an_error_never_shows_a_key(monkeypatch):
    monkeypatch.setenv("API_KEY", KEY)
    exc = resilience.without_keys(ModelHTTPError(401, "m", {"message": f"bad key {KEY}", "deep": [{"x": f"Bearer {KEY}"}], "other": "Incorrect API key provided: sk-proj-abc***xyz."}))
    assert "SECRET" not in f"{exc} {exc!r} {exc.args} {vars(exc)}" and "sk-proj" not in str(exc) and "bad key [your key]" in str(exc)
    assert str(resilience.without_keys(ValueError("plain text stays"))) == "plain text stays"


def test_a_server_that_always_says_in_a_second_is_asked_less_and_less(monkeypatch):
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)
    monkeypatch.setattr(resilience.asyncio, "sleep", sleep)

    class Busy:
        model_name = "m"
        calls = 0

        async def request(self, *a):
            self.calls += 1
            raise ModelHTTPError(429, "m", {"metadata": {"headers": {"retry-after": "1"}}})
    busy = Busy()
    model = resilience.PatientModel.__new__(resilience.PatientModel)
    model.__dict__.update(wrapped=busy, _emit=lambda *a: None, _stand_ins=list, _resent=0, _for=busy, _own_settings={})
    with pytest.raises(ModelHTTPError):
        asyncio.run(model.request([], None, None))
    assert busy.calls <= 10 and sum(slept) <= resilience.MAX_TOTAL_WAIT and slept[-1] > 10 * slept[0]


def test_a_very_long_wrong_name_is_refused_at_once():
    import time

    from swarm import catalog
    t = time.process_time()
    assert catalog._near("x" * 5000, [f"openrouter:maker/model-{i}" for i in range(500)]) == ""
    assert time.process_time() - t < 1
