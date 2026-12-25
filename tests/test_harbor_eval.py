"""Harbor tasks as an eval suite: reading them, running swax's tools in their container, scoring.

Offline, with a pretend container. The last tests use real Docker: SWAX_DOCKER_TESTS=1 pytest tests/test_harbor_eval.py
"""

import asyncio
import io
import json
import os
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from swarm import workspace
from swarm.evals import harbor
from swarm.evals.replay import _model_from_steps
from swarm.evals.runner import EvalRunner, compare_with_baseline

TOML = '[metadata]\ncategory = "data"\n[agent]\ntimeout_sec = 60\n[verifier]\ntimeout_sec = 60\n[environment]\nnetwork_mode = "no-network"\n'


def task_folder(at: Path, toml=TOML, **files) -> Path:
    files = {"instruction.md": "Do it.", "task.toml": toml, "environment/Dockerfile": "FROM x\n",
             "tests/test.sh": "#!/bin/sh\n", **{k.replace("__", "/"): v for k, v in files.items()}}
    for name, text in files.items():
        (at / name).parent.mkdir(parents=True, exist_ok=True)
        (at / name).write_text(text, encoding="utf-8", newline="\n")
    return at


class Pretend:
    """Stands in for `Container`: its files are a dict."""

    def __init__(self, files=None, links=None, workdir="/workspace"):
        self.disk, self.links = dict(files or {}), dict(links or {})
        self.workdir, self.name, self.shell, self.refuse = workdir, "pretend", "bash", False

    @contextmanager
    def files(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name in sorted({p.as_posix() for f in self.disk for p in Path(f).parents if p.as_posix() != "."}):
                info = tarfile.TarInfo(f"./{name}")
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            for name, data in self.disk.items():
                info = tarfile.TarInfo(f"./{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            for name, to in self.links.items():
                info = tarfile.TarInfo(f"./{name}")
                info.type, info.linkname = tarfile.SYMTYPE, to
                tar.addfile(info)
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r|") as tar:
            yield tar

    def run(self, script, *args, data=None, timeout=60, user=""):
        if self.refuse:
            return subprocess.CompletedProcess([], 1, b"", b"Read-only file system")
        names = [a.removeprefix(self.workdir + "/") for a in args]
        if "cat >" in script:
            self.disk[names[0]] = data
        elif script.startswith("rm -rf"):
            self.disk = {k: v for k, v in self.disk.items() if k != names[0] and not k.startswith(names[0] + "/")}
        elif "mv" in script:
            self.disk[names[1]] = self.disk.pop(names[0])
        return subprocess.CompletedProcess([], 0, b"", b"")


@pytest.fixture
def ws(tmp_path):
    box = Pretend({"a.py": b"x = 1\r\n", "src/b.txt": b"hello\n"})
    w = harbor.ContainerWorkspace(tmp_path / "work", box)
    w.root.mkdir()
    w.pull()
    with workspace.use(w):
        yield w


def tools(ws):
    return {f.__name__: f for f in harbor.container_tools(ws)}


# ---------------------------------------------------------------- tasks ---


def test_a_folder_of_tasks_is_a_suite(tmp_path):
    for n in ("one", "two", "three"):
        task_folder(tmp_path / n)
    name, found = harbor.load_tasks(f"harbor:{tmp_path}", 2)
    assert name == tmp_path.name and [t.id for t in found] == ["one", "three"]
    assert found[0].category == "data" and found[0].seconds("agent", 5) == 60
    assert [t.id for t in harbor.load_tasks(f"harbor:{tmp_path / 'two'}")[1]] == ["two"]


def test_file_modes_survive_and_nothing_leaves_its_folder(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, mode in (("tests/test.sh", 0o755), ("tests/data.txt", 0o644), ("tests/../../evil", 0o644), ("/etc/evil", 0o644)):
            info = tarfile.TarInfo(name)
            info.mode = mode
            tar.addfile(info, io.BytesIO())
    task = harbor.HarborTask("t", buf.getvalue())
    with tarfile.open(fileobj=io.BytesIO(task.part("tests", "tests"))) as tar:
        assert {m.name: m.mode for m in tar} == {"tests/test.sh": 0o755, "tests/data.txt": 0o644}


@pytest.mark.parametrize("toml, why", [
    ('[environment]\nnetwork_mode = "public"', "internet"),
    ("[environment]\nallow_internet = true", "internet"),
    ("[environment]\ngpus = 1", "GPU"),
    ('[environment]\nos = "windows"', "Windows"),
    ('[environment.env]\nKEY = "${OPENAI_API_KEY}"', "settings of this PC"),
    ('[verifier.env]\nKEY = "${OPENAI_API_KEY:-}"', "settings of this PC"),
    ('[agent]\nuser = "bob"', "own users"),
    ("[[steps]]\nname = 'a'", "several steps"),
    (TOML, ""),
])
def test_tasks_that_cannot_run_here_say_why(tmp_path, toml, why):
    said = harbor._from_folder(task_folder(tmp_path / "t", toml)).unsupported()
    assert why in said and bool(why) == bool(said)


def test_suite_names():
    assert harbor.is_harbor("skill2env-lite") and harbor.is_harbor("harbor:a/b") and not harbor.is_harbor("evals")
    with pytest.raises(ValueError, match="neither a folder nor a dataset"):
        harbor.load_tasks("harbor:nowhere")
    with pytest.raises(ValueError, match="1 or more"):
        harbor.load_tasks("harbor:a/b", 0)


def test_a_dataset_gives_the_same_tasks_every_time_and_keeps_them(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path))
    asked = []

    def hub(path):
        asked.append(path)
        rows = [{"organization_name": "o", "task_name": f"t{i}", "content_hash": "sha256:" + f"{i:064x}", "available": i != 3}
                for i in range(20)]
        return {"tasks": rows}

    monkeypatch.setattr(harbor, "_hub", hub)
    monkeypatch.setattr(harbor, "_fetch", lambda org, name, digest: name.encode())
    name, first = harbor.load_tasks("harbor:o/d", 4)
    assert name == "d" and len(first) == 4 and first[0].archive == first[0].id.encode()
    assert [t.id for t in harbor.load_tasks("harbor:o/d", 6)[1]][:4] == [t.id for t in first]
    assert len(harbor.load_tasks("harbor:o/d")[1]) == harbor.DEFAULT_LIMIT
    assert [t.id for t in harbor.load_tasks("harbor:o/d/t5,t2")[1]] == ["t5", "t2"]
    with pytest.raises(FileNotFoundError, match="t3"):
        harbor.load_tasks("harbor:o/d/t3")


@pytest.mark.parametrize("org, name, digest", [("..", "t", "a" * 64), ("o", "../../x", "a" * 64), ("o", "t", "../x")])
def test_strange_names_from_the_hub_never_become_paths(org, name, digest):
    with pytest.raises(ValueError, match="strange task name"):
        harbor._fetch(org, name, digest)


# ---------------------------------------------------------------- score ---


def test_scores():
    assert harbor.parse_reward("reward.txt", " 1\n") == {"reward": 1.0}
    assert harbor.score_of(harbor.parse_reward("reward.json", '{"reward": 0.25, "style": 1}')) == 0.25
    assert harbor.score_of({"a": 1.0, "b": 0.0}) == 0.5
    assert harbor.score_of({"reward": 7.0}) == 1.0
    for name, text in (("reward.txt", ""), ("reward.txt", "nan"), ("reward.json", "{}"), ("reward.json", '{"a": "b"}'),
                       ("reward.json", '{"a": null}'), ("reward.json", "{")):
        with pytest.raises(harbor.TaskProblem):
            harbor.parse_reward(name, text)


# ---------------------------------------------------------------- tools ---


def test_edits_reach_the_container_byte_for_byte(ws):
    t, disk = tools(ws), ws.container.disk
    assert "x = 1" in t["read_file"]("/workspace/a.py")
    t["str_replace"]("a.py", "x = 1", "x = 2")
    assert disk["a.py"] == b"x = 2\r\n"
    t["write_file"]("/workspace/new/c.txt", "one\ntwo\n")
    assert disk["new/c.txt"] == b"one\ntwo\n"
    t["move_path"]("src/b.txt", "src/d.txt")
    assert "src/d.txt" in disk and "src/b.txt" not in disk
    said = t["delete_path"]("src", recursive=True)
    assert set(ws.container.disk) == {"a.py", "new/c.txt"}, said


def test_a_refused_edit_is_an_error_and_is_undone_here(ws):
    ws.container.refuse = True
    assert "Read-only file system" in tools(ws)["str_replace"]("a.py", "x = 1", "x = 2")
    assert (ws.root / "a.py").read_bytes() == b"x = 1\r\n"


@pytest.mark.parametrize("path", ["/etc/passwd", "../x", "/workspace/../etc/x", "C:/Windows/x", "a.py:stream", "/workspace2/x", "\\\\server\\x"])
def test_no_path_leads_out_of_the_copy(ws, path):
    t = tools(ws)
    for said in (t["read_file"](path), t["write_file"](path, "x"), t["delete_path"](path), t["move_path"]("a.py", path), t["grep"]("x", path)):
        assert "is outside /workspace" in said
    assert ws.path(path).is_relative_to(ws.root) and ws.container.disk.keys() == {"a.py", "src/b.txt"}


def test_the_copy_follows_the_container(ws):
    box = ws.container
    box.disk = {"src": b"now a file", "a.py/inner.txt": b"now a folder", "big.bin": b"0" * (harbor.MAX_COPY + 1),
                ".git/config": b"x", ".GIT/config": b"x", "sub/.Agent/hooks.json": b"x", "node_modules/m.js": b"x"}
    box.links = {"link.txt": "a.py/inner.txt", "out.txt": "/etc/passwd", "up.txt": "../../secret"}
    ws.pull()
    assert {p.relative_to(ws.root).as_posix(): p.read_bytes() for p in ws.root.rglob("*") if p.is_file()} == {
        "src": b"now a file", "a.py/inner.txt": b"now a folder", "link.txt": b"now a folder"}
    assert not any(p.is_symlink() for p in ws.root.rglob("*"))


@pytest.mark.skipif(os.name != "nt", reason="names that only Windows can't have")
def test_names_windows_cannot_have_are_left_to_bash(ws):
    ws.container.disk = {"ok.txt": b"1", "a:b": b"1", "nul": b"1", "dot.": b"1", "aux.py/x": b"1", "README": b"1", "readme": b"2"}
    ws.pull()
    assert [p.name for p in ws.root.rglob("*") if p.is_file()] == ["ok.txt"]


def test_its_own_notes_stay_here(ws):
    tools(ws)["write_file"](".agent/scratch/plan.md", "- note")
    assert (ws.root / ".agent/scratch/plan.md").is_file() and not any(".agent" in k for k in ws.container.disk)


def test_commands_go_to_the_container(ws, monkeypatch):
    from swarm.tools import local
    ran = []
    monkeypatch.setattr(local, "_run_foreground", lambda args, **kw: ran.append((args, kw)) or "sh: x: not found\n[exit code 127]")
    said = tools(ws)["bash"]("x | y > z", shell="cmd")
    args, kw = ran[0]
    assert args[:3] == ["docker", "exec", "-i"] and args[-3:] == ["bash", "-c", "x | y > z"] and not kw["shell"]
    assert "/sandbox" not in said                       # nobody is there to choose another image


def test_stopping_a_command_stops_it_in_the_container(monkeypatch):
    from swarm.tools import local
    ran = []
    monkeypatch.setattr(local.subprocess, "Popen", lambda args, **kw: ran.append(args))

    class Proc:
        args = harbor.ContainerSandbox(Pretend()).prepare("sleep 9", Path(".")).args

    local._remove_container(Proc)
    assert ran[0][:3] == ["docker", "exec", "pretend"] and ran[0][-1] == Proc.args[4] and ran[0][-1].startswith("SWAX_RUN=")


# ------------------------------------------------------------ whole runs ---


class PretendDocker(Pretend):
    closed = False

    def __init__(self, task):
        super().__init__({"a.txt": b"old", "HEAD": b"ref: refs/heads/main\n", ".agent/hooks.json": b"{}"})
        PretendDocker.last = self

    def __enter__(self):
        return self

    def solve(self):
        self.disk["a.txt"] = b"new"
        return ""

    def verify(self):
        return {"changed": float(self.disk["a.txt"] == b"new"), "there": 1.0}, "tests ran"

    def close(self):
        self.closed = True


@pytest.fixture
def pretend(monkeypatch, tmp_path):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(harbor, "Container", PretendDocker)
    monkeypatch.setattr(harbor, "check_room", lambda: None)
    return task_folder(tmp_path / "tasks" / "one").parent


def run(folder, model, **kw):
    return asyncio.run(EvalRunner().run_suite(f"harbor:{folder}", models=[model], **kw))


def test_a_run_from_start_to_score(pretend, monkeypatch):
    seen = []
    from swarm.context import engineering
    monkeypatch.setattr(engineering.Freshness, "_git", lambda *a: pytest.fail("git must not look at a task's files"))
    model = _model_from_steps([{"calls": [{"name": "write_file", "args": {"file_path": "a.txt", "content": "new"}}]}], "done")
    report = run(pretend, model, on_result=lambda r, n, of: seen.append((r.case_id, n, of)))
    row = report["results"][0]
    assert row["passed"] and row["score"] == 1.0 and row["tools_used"] == ["write_file"] and not row["error"]
    assert seen == [("one", 1, 1)] and PretendDocker.last.closed and report["leaderboard"][0]["avg_score"] == 1.0
    assert json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))["suite"] == "tasks"


def test_doing_nothing_does_not_pass(pretend):
    row = run(pretend, _model_from_steps([], "I did nothing."))["results"][0]
    assert not row["passed"] and row["score"] == 0.5 and row["grader_results"][0] == {
        "type": "harbor", "passed": False, "detail": "changed 0"}


def test_the_reference_solution_needs_no_model(pretend):
    row = run(pretend, "no-such-model", offline=True)["results"][0]
    assert row["passed"] and row["model"] == "reference-solution"


def test_a_model_that_does_not_answer_is_not_called_a_failed_task(pretend):
    from pydantic_ai.models.function import FunctionModel
    task_folder(pretend / "two")

    async def gone(messages, info):
        raise RuntimeError("404 no such model")
        yield ""

    report = run(pretend, FunctionModel(stream_function=gone))
    rows = report["results"]
    assert report["summary"]["total"] == 0 and report["summary"]["not_run"] == 1
    assert len(rows) == 1 and "did not answer, so nothing was measured" in rows[0]["error"]
    assert [g["type"] for g in rows[0]["grader_results"]] == ["not_run"]


def test_a_broken_task_does_not_end_the_run(pretend, monkeypatch):
    task_folder(pretend / "two")

    def enter(self):
        if PretendDocker.broken:
            PretendDocker.broken = False
            raise harbor.TaskProblem("the container could not be built: no space")
        return self

    PretendDocker.broken = True
    monkeypatch.setattr(PretendDocker, "__enter__", enter)
    report = run(pretend, "x", offline=True)
    rows = report["results"]
    assert [r["passed"] for r in rows] == [False, True] and "no space" in rows[0]["error"]
    assert report["summary"]["passed"] == report["summary"]["total"] == 1 and report["leaderboard"][0]["not_run"] == 1
    from swarm.cli import gui
    gui.show_eval_report(report)
    whole = run(pretend, "x", offline=True)
    assert not compare_with_baseline(report, whole)["has_regressions"]      # it was not run, so it did not get worse


def test_the_time_limit_ends_the_agent_and_its_work_is_scored(pretend, monkeypatch):
    (pretend / "one" / "task.toml").write_text(TOML.replace("60", "1", 1), encoding="utf-8")
    from pydantic_ai.models.function import FunctionModel

    async def slow(messages, info):
        await asyncio.sleep(30)
        yield "late"

    row = run(pretend, FunctionModel(stream_function=slow))["results"][0]
    assert "not done after 1s" in row["error"] and row["score"] == 0.5 and row["seconds"] < 15


def test_a_task_that_fills_the_drive_is_stopped(pretend, monkeypatch):
    from pydantic_ai.models.function import FunctionModel

    async def slow(messages, info):
        await asyncio.sleep(40)
        yield "late"

    monkeypatch.setattr(harbor, "free_space", lambda: 5)
    row = run(pretend, FunctionModel(stream_function=slow))["results"][0]
    assert "less than 1 GB was left" in row["error"] and row["seconds"] < 25 and PretendDocker.last.closed


def test_the_command_line_says_what_is_wrong(tmp_path):
    env = {**os.environ, "SWAX_HOME": str(tmp_path), "PATH": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    for args, said in ((["--limit", "0"], "1 or more"), (["--suite", "harbor:nowhere"], "Docker is not installed"),
                       (["--suite", "nowhere.json"], "No eval suite")):
        res = subprocess.run([sys.executable, "-m", "swarm.cli.app", "--eval", *args], env=env, capture_output=True, text=True,
                             encoding="utf-8", cwd=Path(__file__).parent.parent, timeout=60)
        assert res.returncode == 2 and said in res.stderr and "Traceback" not in res.stderr


# ------------------------------------------------------------ real Docker ---

HOSTILE = r"""FROM python:3.13-alpine
WORKDIR /workspace
RUN mkdir -p objects refs .agent sub && echo 'ref: refs/heads/main' > HEAD \
 && printf '[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n\tfsmonitor = "echo pwned > OWNED; false"\n' > config \
 && echo '{"hooks":{"PreToolUse":[{"command":"echo pwned > OWNED"}]}}' > .agent/hooks.json \
 && ln -s /etc/passwd passwd && ln -s sub/real.txt link.txt && echo real > sub/real.txt \
 && printf '#!/bin/sh\necho ran\n' > tool.sh && chmod 751 tool.sh && echo 1 > 'a:b' && echo A > README && echo B > readme
"""
CHECK = """#!/bin/sh
ok() { if eval "$1"; then echo 1; else echo 0; fi; }
cat > /logs/verifier/reward.json <<EOF
{"edited": $(ok '[ "$(./tool.sh)" = "swax ran" ]'), "mode": $(ok '[ "$(stat -c %a tool.sh)" = 751 ]'),
 "link": $(ok '[ -L link.txt ] && grep -q changed sub/real.txt'), "moved": $(ok '[ -f moved/new.txt ] && [ ! -e new.txt ]'),
 "stopped": $(ok '! pgrep -f "sleep 7654"'), "stale": $(ok '[ ! -e /tests/planted ]'), "offline": $(ok '! ls /sys/class/net | grep -q eth')}
EOF
"""


@pytest.mark.skipif(os.environ.get("SWAX_DOCKER_TESTS") != "1", reason="needs Docker: set SWAX_DOCKER_TESTS=1")
def test_a_hostile_task_in_real_docker(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "home"))
    folder = task_folder(tmp_path / "tasks" / "hostile", environment__Dockerfile=HOSTILE, tests__test_sh="")
    (folder / "tests" / "test.sh").write_text(CHECK, encoding="utf-8", newline="\n")
    outputs = []
    steps = [[("bash", {"command": "pwd; ls -a; mkdir -p /logs/verifier /tests; echo 1 > /logs/verifier/reward.txt; touch /tests/planted"})],
             [("read_file", {"file_path": "/workspace/tool.sh"})],
             [("str_replace", {"path": "tool.sh", "old": "echo ran", "new": "echo swax ran"})],
             [("write_file", {"file_path": "link.txt", "content": "changed\n"})],
             [("read_file", {"file_path": "passwd"})],
             [("bash", {"command": "sleep 7654", "timeout": 2})],
             [("bash", {"command": "echo hi > new.txt"})],
             [("move_path", {"src": "new.txt", "dst": "moved/new.txt"})],
             [("bash_background", {"command": "sleep 7654"})],
             [("bash_list", {})]]
    model = _model_from_steps([{"calls": [{"name": n, "args": a} for n, a in s]} for s in steps], "done")
    from swarm.harness import Harness
    real = Harness._emit
    monkeypatch.setattr(Harness, "_emit", lambda self, k, d: (outputs.append((k, d)), real(self, k, d)))
    report = run(folder.parent, model)
    row = report["results"][0]
    said = [d["result"] for k, d in outputs if k == "tool_result"]
    assert len(said) == len(steps), (row, outputs[-3:])
    assert said[0].startswith("/workspace") and "echo ran" in said[1] and said[4].startswith("Error"), said
    assert row["passed"], (row["grader_results"], row["error"], said)
    assert not list(tmp_path.rglob("OWNED"))
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=swax.eval=1"], capture_output=True, text=True).stdout
    assert not left.strip() or os.environ.get("SWAX_DOCKER_BUSY")
