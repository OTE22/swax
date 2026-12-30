"""Papers, lists and notes of the user must not get lost, whichever tool or command takes them away."""

import asyncio
import subprocess

import pytest
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from swarm.context.own_files import OwnFiles
from swarm.harness import Harness
from swarm.security.permissions import PermissionPolicy
from swarm.tools.toolbox import Toolbox
from swarm.workspace import Workspace


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    for name, text in {"contract demo.txt": "signed", "lists/customers.csv": "a;b", ".env": "KEY=demo", "app.py": "x = 1", "debug.log": "x", "empty.txt": "",
                       "node_modules/a/README.md": "x", "build/out.json": "{}"}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def test_what_is_gone_is_named_with_a_copy(proj):
    own = OwnFiles()
    own.keep(proj, proj / ".agent" / "s")
    for name in ("contract demo.txt", ".env", "app.py", "debug.log", "empty.txt", "node_modules/a/README.md", "build/out.json"):
        (proj / name).unlink()
    told = own.changed(proj)
    assert "- contract demo.txt (a copy is .agent/s/before/contract demo.txt)" in told and "- .env (there is NO copy)" in told
    assert not [x for x in ("app.py", "debug.log", "empty.txt", "README", "out.json") if x in told] and own.changed(proj) == ""
    assert (proj / ".agent/s/before/contract demo.txt").read_text() == "signed" and not (proj / ".agent/s/before/.env").exists()
    assert "contract demo.txt" in own.question(proj) and own.question(proj) == ""


def test_moved_or_asked_for_is_not_gone(proj):
    own = OwnFiles()
    own.keep(proj, proj / ".agent" / "s")
    (proj / "papers").mkdir()
    (proj / "contract demo.txt").rename(proj / "papers" / "2026 contract.txt")
    (proj / "lists/customers.csv").unlink()
    assert own.changed(proj, "Please delete lists/Customers.csv, I have it elsewhere") == ""
    assert "customers.csv" in own.changed(proj, "Tidy it up") and "contract" not in own.question(proj, "Tidy it up")


def test_put_back_is_fine_and_a_stopped_turn_is_not_forgotten(proj):
    own = OwnFiles()
    own.keep(proj, proj / ".agent" / "s")
    (proj / "contract demo.txt").unlink()
    own.new_turn()                                                      # stopped before the end
    own.keep(proj, proj / ".agent" / "s")
    assert "contract demo.txt" in own.changed(proj)
    (proj / "contract demo.txt").write_text("signed", encoding="utf-8")
    assert own.question(proj) == ""


def test_what_git_has_is_not_copied(proj):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=proj, check=True, capture_output=True)
    git("init", "-q")
    git("add", "contract demo.txt", "lists")
    git("commit", "-qm", "x")
    (proj / "lists/customers.csv").write_text("a;b;c", encoding="utf-8")            # changed since, git has the old one
    own = OwnFiles()
    own.keep(proj, proj / ".agent" / "s")
    git("rm", "-q", "contract demo.txt")
    git("commit", "-qm", "tidy")                                                    # still found, in the commit of before
    (proj / "lists/customers.csv").unlink()
    told = own.changed(proj)
    assert 'before/lists/customers.csv' in told and not (proj / ".agent/s/before/contract demo.txt").exists()
    command = told.split("contract demo.txt (", 1)[1].split(")", 1)[0]
    subprocess.run(command, shell=True, cwd=proj, check=True, capture_output=True)
    assert (proj / "contract demo.txt").read_text() == "signed"


def test_the_model_hears_it_whichever_way_it_deletes(proj):
    call = lambda name, args, id: {0: DeltaToolCall(name=name, json_args=args, tool_call_id=id)}      # noqa: E731
    answers = [[call("delete_path", '{"path": "contract demo.txt"}', "1")], [call("bash", '{"command": "rm lists/customers.csv"}', "2")], ["Tidy."], ["I put nothing back."]]
    seen, events = [], []

    async def stream(messages, info):
        seen.append(str(messages[-1]))
        for piece in answers[len(seen) - 1]:
            yield piece

    async def main():
        async with Harness(FunctionModel(stream_function=stream), workspace=Workspace(root=proj), toolbox=Toolbox(mcp_config=None, enable_mcp=False), prompt="x",
                           permissions=PermissionPolicy(mode="yolo", root=proj), listener=lambda k, d: events.append((k, d))) as h:
            return await h.turn("This folder is a mess, tidy it up")
    asyncio.run(main())
    assert "contract demo.txt (a copy is" in seen[1] and "customers.csv (a copy is" in seen[2] and "contract" not in seen[2].split("[swax")[1]
    assert "did not name them" in seen[3] and "contract demo.txt" in seen[3] and "customers.csv" in seen[3]
    assert any("files that may be yours are gone" in d["text"] for k, d in events if k == "went_on")


@pytest.mark.parametrize("question, answer, meant", [
    ("Which list can go?", "lists/customers.csv", True),
    ("Shall I delete customers.csv?", "Yes", True),
    ("Shall I delete customers.csv?", "نعم", True),
    ("Shall I delete customers.csv?", "No, keep it", False),
    ("Shall I delete customers.csv?", "Not now", False),
    ("Shall I delete customers.csv?", "لا", False),
    ("Which can go, customers.csv or contract demo.txt?", "contract demo.txt", False),
    ("Which one is old?", "I don't know", False),
])
def test_what_the_user_answers_counts_as_their_word(proj, question, answer, meant):
    own = OwnFiles()
    own.keep(proj, proj / ".agent" / "s")
    own.answered(question, answer)
    (proj / "lists/customers.csv").unlink()
    assert ("customers.csv" not in own.changed(proj, "Tidy it up")) is meant and ("customers.csv" not in own.question(proj, "Tidy it up")) is meant


def test_a_file_the_user_has_chosen_in_a_question_stays_deleted(proj):
    from swarm.tools import ask
    call = lambda name, args, id: {0: DeltaToolCall(name=name, json_args=args, tool_call_id=id)}      # noqa: E731
    answers = [[call("ask_user", '{"question": "Which one can go?", "options": ["contract demo.txt", "customers.csv"]}', "1")], [call("delete_path", '{"path": "lists/customers.csv"}', "2")], ["Deleted."]]
    seen = []

    async def stream(messages, info):
        seen.append(str(messages[-1]))
        for piece in answers[len(seen) - 1]:
            yield piece

    async def choose(q):
        return "customers.csv"

    async def main():
        box = Toolbox(mcp_config=None, enable_mcp=False)
        box.add_toolset("ask", ask.toolset(choose), [ask.TOOL])
        async with Harness(FunctionModel(stream_function=stream), workspace=Workspace(root=proj), toolbox=box, prompt="x",
                           permissions=PermissionPolicy(mode="yolo", root=proj)) as h:
            said = await h.turn("Delete the list we don't need any more")
            return said, h.ce.review.wishes
    said, wishes = asyncio.run(main())
    assert said == "Deleted." and len(seen) == 3 and "did not name them" not in seen[2] and not (proj / "lists/customers.csv").exists()
    assert "Which one can go?" in wishes[-1] and "customers.csv" in wishes[-1]          # who reviews the work knows it, too
