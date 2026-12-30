"""`swax -p` in a script: the answer arrives as it was written, and what went wrong can be read by a program."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from test_acp_editor import call, model_of

from swarm.cli import app, oneshot

CODE = [
    "print(2**8, dict(**{'a': 1}))",
    "def f(*args, **kwargs):\n    return g(*args, **kwargs)",
    "x = {**a, **b}\ny = f(**a,**b)\nz = a ** b ** c",
    "```python\n# **not bold**\nn = 2**10\n```",
    "Use `2**8` or `f(**kw)` and `**this**`.",
    "ls **/*.py **/*.js",
    "/** a comment **/",
    '{"title": "**kept**", "n": 1}',
]
WORDS = [("**Done**", "Done"), ("**Done.** It is 3 * 4", "Done. It is 3 * 4"), ("- **Name:** Rana\n- **Phone:** none", "- Name: Rana\n- Phone: none"), ("a **very bold** word, **twice**", "a very bold word, twice"),
         ("**`app.py`** is new", "`app.py` is new"), ("**مهم:** نص", "مهم: نص"), ("**open and never closed", "**open and never closed"), ("", "")]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))


@pytest.mark.parametrize("text", CODE)
def test_code_is_not_changed(text):
    assert oneshot.strip_markdown_bold(text) == text


@pytest.mark.parametrize("text, plain", WORDS)
def test_bold_words_are_plain(text, plain):
    assert oneshot.strip_markdown_bold(text) == plain


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
def test_the_same_when_it_comes_in_pieces(size):
    for text in [t for t in CODE if not t.startswith("{")] + [t for t, _ in WORDS]:
        f = oneshot._PlainStreamFilter()
        assert "".join(f.feed(text[i:i + size]) for i in range(0, len(text), size)) + f.flush() == oneshot.strip_markdown_bold(text)


def run(tmp_path, capsys, text, model, **more):
    code = oneshot.main(text, model=model, root=str(tmp_path), **more)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_the_program_prints_code_as_it_is(tmp_path, capsys):
    assert run(tmp_path, capsys, "go", model_of(ModelResponse(parts=[TextPart(CODE[0])])))[:2] == (0, CODE[0] + "\n")


def test_a_failure_is_json_when_json_was_asked_for(tmp_path, capsys):
    code, out, err = run(tmp_path, capsys, "go", model_of(), as_json=True, resume="nosuch")
    said = json.loads(out)
    assert code == 1 and said["status"] == "error" and "nosuch" in said["problem"] and said["answer"] == "" and "nosuch" in err


def test_what_was_not_allowed_is_said_on_stderr(tmp_path, capsys):
    steps = lambda: model_of(call("write_file", {"file_path": "n.txt", "content": "hi"}), ModelResponse(parts=[TextPart("I could not.")]))      # noqa: E731
    code, out, err = run(tmp_path, capsys, "write it", steps())
    assert out == "I could not.\n" and "write_file" in err and "--permissions" in err and not (tmp_path / "n.txt").exists()
    code, out, err = run(tmp_path, capsys, "write it", steps(), permission_mode="yolo")
    assert "--permissions" not in err and (tmp_path / "n.txt").exists()


def test_the_model_knows_that_nobody_can_answer(tmp_path):
    seen = []

    async def stream(messages, info):
        seen.append(str(messages) + str(info.instructions))
        yield "ok"
    asyncio.run(oneshot.run_oneshot("hi", model=FunctionModel(stream_function=stream), root=tmp_path))
    assert "Nobody can answer" in seen[0]


@pytest.mark.parametrize("more", [["-p", "hi"], ["--headless"]])
def test_a_folder_that_is_not_there_is_said(tmp_path, capsys, monkeypatch, more):
    monkeypatch.setattr(oneshot, "main", lambda *a, **k: 0)                 # never a real model from here
    with pytest.raises(SystemExit) as end:
        app.main([*more, "--root", str(tmp_path / "nosuch")])
    assert end.value.code == 2 and "nosuch" in capsys.readouterr().err and not (tmp_path / "nosuch").exists()
