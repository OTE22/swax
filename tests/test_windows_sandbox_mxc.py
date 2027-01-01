"""/sandbox mxc: the Windows sandbox from Microsoft, which the user switches on.

The download and the questions are tried with stand-ins. The tests at the end start the real program: set SWAX_TEST_MXC to a
wxc-exec.exe to run them.
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarm import machine, workspace
from swarm.cli import app
from swarm.security import mxc
from swarm.security.permissions import PermissionDecision
from swarm.security.sandbox import Sandbox, SandboxUnavailable, extra_reach
from swarm.tools import local, test_runner
from swarm.workspace import Workspace

windows = pytest.mark.skipif(sys.platform != "win32", reason="only Windows")
PROGRAM = b"MZ the runner"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SWAX_HOME", str(tmp_path / "me" / ".swax"))
    monkeypatch.setenv("SWAX_USER_HOME", str(tmp_path / "me"))
    monkeypatch.setattr(mxc, "_job", mxc._Job())
    (tmp_path / "me").mkdir()
    (tmp_path / "project").mkdir()
    return tmp_path


@pytest.fixture
def fits(home, monkeypatch):
    """This PC can do it, and the program Microsoft publishes is a tiny one."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, body in {"package/bin/x64/wxc-exec.exe": PROGRAM, "package/../../evil.exe": b"evil", "package/README.md": b"x" * 200_000}.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    package = data.getvalue()
    monkeypatch.setattr(mxc, "_windows", lambda: (26200, 10251))
    monkeypatch.setattr(mxc, "_arch", lambda: "x64")
    monkeypatch.setattr(mxc, "RUNNERS", {"x64": (len(PROGRAM), hashlib.sha256(PROGRAM).hexdigest())})
    monkeypatch.setattr(mxc, "SIZE", len(package))
    monkeypatch.setattr(mxc, "SHA512", base64.b64encode(hashlib.sha512(package).digest()).decode())
    monkeypatch.setattr(mxc.time, "sleep", lambda s: None)
    mxc._genuine.cache_clear()
    yield package
    mxc._genuine.cache_clear()


class Answer(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(data)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def serve(monkeypatch, *answers):
    asked = []

    def urlopen(request, timeout=0):
        asked.append(request.get_header("Range"))
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return asked


def put_runner():
    mxc.folder().mkdir(parents=True, exist_ok=True)
    (mxc.folder() / "wxc-exec.exe").write_bytes(PROGRAM)


def box(**more):
    return Sandbox(mode="mxc", platform_name="win32", **more)


# ------------------------------------------------------------------ can this computer do it

@pytest.mark.parametrize("version, arch, why", [
    ((26200, 10251), "x64", ""), ((26100, 9278), "arm64", ""), ((29000, 1), "x64", ""),
    ((26200, 9277), "x64", "needs its updates first"), ((22631, 9999), "x64", "24H2 or newer"), ((19045, 1), "x64", "24H2 or newer"),
    (None, "x64", "Windows 11 only"), ((26200, 10251), "", "64-bit"),
])
def test_which_computers_can_do_it(monkeypatch, version, arch, why):
    monkeypatch.setattr(mxc, "_windows", lambda: version)
    monkeypatch.setattr(mxc, "_arch", lambda: arch)
    assert why in mxc.supported() and bool(why) == bool(mxc.supported())


def test_auto_never_picks_it(fits):
    put_runner()
    assert Sandbox(mode="auto", platform_name="win32").active_backend == "win-job"
    assert Sandbox(mode="os", platform_name="win32").active_backend == "win-job"
    assert box().active_backend == "mxc"


# ------------------------------------------------------------------ download

def test_the_download_is_checked_and_only_the_program_is_taken(fits, home, monkeypatch):
    serve(monkeypatch, Answer(fits))
    told = []
    exe = mxc.install(told.append)
    assert exe.read_bytes() == PROGRAM and told[-1] == len(fits)
    assert [p.name for p in mxc.folder().iterdir()] == ["wxc-exec.exe"]
    assert not list(home.rglob("evil.exe"))


def test_a_broken_line_goes_on_where_it_ended(fits, monkeypatch):
    asked = serve(monkeypatch, Answer(fits[:100]), urllib.error.URLError("no line"), Answer(fits[100:], 206))
    assert mxc.install().read_bytes() == PROGRAM
    assert asked == [None, "bytes=100-", "bytes=100-"]


def test_a_server_that_cannot_go_on_starts_again(fits, monkeypatch):
    serve(monkeypatch, Answer(fits[:100]), Answer(fits, 200))
    assert mxc.install().read_bytes() == PROGRAM


@pytest.mark.parametrize("change", [lambda p: p[:-1] + bytes([p[-1] ^ 1]), lambda p: p + b"more"])
def test_another_file_is_never_used(fits, monkeypatch, change):
    serve(monkeypatch, Answer(change(fits)))
    with pytest.raises(mxc.MxcError, match="not the file Microsoft published"):
        mxc.install()
    assert mxc.find() is None and not list(mxc.folder().iterdir())


def test_no_line_at_all_ends_with_the_reason_and_keeps_what_is_there(fits, monkeypatch):
    serve(monkeypatch, Answer(fits[:100]), urllib.error.URLError("no line"))
    with pytest.raises(mxc.MxcError, match="no line.*goes on from there"):
        mxc.install()
    assert (mxc.folder() / "download.part").stat().st_size == 100


def test_it_can_be_stopped(fits, monkeypatch):
    serve(monkeypatch, Answer(fits))
    with pytest.raises(mxc.MxcError, match="stopped"):
        mxc.install(stop=lambda: True)


def test_a_changed_program_is_not_started(fits, home):
    put_runner()
    sb = box()
    sb.prepare("echo hi", home / "project")
    (mxc.folder() / "wxc-exec.exe").write_bytes(PROGRAM[::-1])
    with pytest.raises(SandboxUnavailable, match="was changed"):
        sb.prepare("echo hi", home / "project")


def test_in_the_background_it_is_switched_on_when_it_is_there(fits, monkeypatch):
    go = threading.Event()

    class Slow(Answer):
        def read(self, n=-1):
            go.wait(5)
            return super().read(n)
    serve(monkeypatch, Slow(fits))
    sb = Sandbox(mode="auto", platform_name="win32")
    sb.choose("mxc", ".")
    assert sb.mode == "auto" and mxc.progress()["running"] and sb.view(".")["mxc"]["running"]
    sb.choose("mxc", ".")                       # a second click starts no second download
    go.set()
    for _ in range(100):
        if sb.mode == "mxc":
            break
        threading.Event().wait(0.02)
    assert sb.mode == "mxc" and sb.active_backend == "mxc"


def test_what_the_user_chose_meanwhile_stays(fits, monkeypatch):
    sb = Sandbox(mode="auto", platform_name="win32")
    done = []
    monkeypatch.setattr(mxc, "start_install", done.append)
    sb.use_mxc()
    sb.set_mode("workspace")
    put_runner()
    done[0]()
    assert sb.mode == "workspace"


# ------------------------------------------------------------------ what a command may reach

def config_of(prep):
    return json.loads(base64.b64decode(prep.env["MXC_CONFIG_BASE64"]))


def test_a_command_gets_the_project_and_nothing_secret(fits, home, monkeypatch):
    put_runner()
    monkeypatch.setenv("DEMO_API_KEY", "planted-key")
    root = home / "project"
    (root / ".git" / "hooks").mkdir(parents=True)
    (root / ".git" / "config").write_text("[core]\n")
    prep = box().prepare("echo hi", root)
    config = config_of(prep)
    assert prep.backend == "mxc" and prep.shell is False and "echo" not in " ".join(prep.args)
    assert config["filesystem"]["readwritePaths"] == [str(root)]
    read = config["filesystem"]["readonlyPaths"]
    assert str(root / ".git" / "hooks") in read and str(root / ".git" / "config") in read
    assert not {str(home / "me"), str(home / "me" / ".swax"), str(Path.home()), Path(root.anchor).anchor} & set(read)
    assert "planted-key" not in json.dumps(config) and "planted-key" not in str(prep.env)
    assert config["process"]["inheritDefaultEnv"] is False
    assert config["network"] == {"egress": {"default": "deny"}, "ingress": {"default": "deny", "hostLoopback": "deny"}}
    assert config["ui"]["clipboard"] == "none" and config["ui"]["injection"] is False


def test_network_and_servers(fits, home):
    put_runner()
    root = home / "project"
    on = config_of(box(allow_network=True).prepare("x", root))["network"]
    server = config_of(box().prepare("x", root, server=True))["network"]
    assert on["egress"]["default"] == "allow" and on["ingress"]["hostLoopback"] == "allow"
    assert server["egress"]["default"] == "deny" and server["ingress"] == {"default": "deny", "hostLoopback": "allow"}


def test_the_whole_home_or_drive_is_no_project(fits, home):
    put_runner()
    for root in (home / "me", home, Path(home.anchor)):
        with pytest.raises(SandboxUnavailable, match="protect nothing"):
            box().prepare("echo hi", root)


def test_programs_are_read_only_but_never_the_users_folder(home):
    bad, tools = home / "me", home / "tools"
    py = home / "me" / "py"
    (py / "Scripts").mkdir(parents=True)
    (py / "python.exe").write_bytes(b"")
    tools.mkdir()
    env = {"Path": os.pathsep.join([str(tools), str(bad), home.anchor, str(py / "Scripts"), "relative", "", str(home / "gone")]), "JAVA_HOME": str(bad)}
    found = {os.path.normcase(str(p)) for p in mxc.programs(env, home / "project")}
    assert {os.path.normcase(str(p)) for p in (tools, py, py / "Scripts")} <= found
    assert not {os.path.normcase(str(p)) for p in (bad, Path(home.anchor), home / "gone", home)} & found


def test_a_venv_in_the_project_can_be_changed_and_its_python_read(home):
    root, base = home / "project", home / "base"
    base.mkdir()
    (root / ".venv" / "Scripts").mkdir(parents=True)
    (root / ".venv" / "pyvenv.cfg").write_text(f"home = {base}\n")
    env = {"PATH": str(root / ".venv" / "Scripts"), "VIRTUAL_ENV": str(root / ".venv")}
    assert base not in mxc.programs(env, root)           # a project can write anything there: no Python, no access
    (base / "python.exe").write_bytes(b"")
    found = mxc.programs(env, root)
    assert base in found and not [p for p in found if root in p.parents]


def test_a_worktree_gets_its_repository_only_when_that_names_it_too(home):
    main, root = home / "main", home / "project"
    own = main / ".git" / "worktrees" / "project"
    own.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {own}\n")
    assert mxc._repository(root) is None        # a command wrote this line itself
    (own / "gitdir").write_text(f"{root / '.git'}\n")
    assert mxc._repository(root) == (main / ".git").resolve()


def test_git_settings_leave_out_passwords_and_programs(home, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("no git")
    settings = home / "gitconfig"
    settings.write_text('[user]\n\tname = "Ann \\"A\\" Lee"\n\temail = ann@example.com\n[core]\n\tautocrlf = true\n\tsshCommand = evil\n\thooksPath = /evil\n'
                        '[http]\n\textraheader = "AUTHORIZATION: planted"\n[url "https://u:planted@example.com/"]\n\tinsteadOf = https://example.com/\n[alias]\n\tx = !evil\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    text = mxc.git_settings().read_text("utf-8")
    assert "planted" not in text and "evil" not in text
    said = subprocess.run(["git", "config", "--file", str(mxc.git_settings()), "--list"], capture_output=True, text=True).stdout
    assert 'user.name=Ann "A" Lee' in said and "user.email=ann@example.com" in said and "core.autocrlf=true" in said


def test_a_very_long_command_goes_through_a_file(fits, home):
    put_runner()
    prep = box().prepare("echo " + "x" * 40_000, home / "project", kind="powershell")
    assert "MXC_CONFIG_BASE64" not in prep.env
    assert "x" * 40_000 in json.loads(Path(prep.args[1]).read_text("utf-8"))["process"]["commandLine"]


# ------------------------------------------------------------------ what needs more

@pytest.mark.parametrize("tool, command, shell, kind", [
    ("bash", "git push origin main", "auto", "outside"), ("powershell", "cd x; git -C y pull", "auto", "outside"), ("bash", "gh pr list", "auto", "outside"),
    ("bash", "ls", "bash", "outside"), ("bash", "npm install", "auto", "net"), ("bash", "cd web && npm ci", "auto", "net"), ("bash", "npx create-vite", "auto", "net"),
    ("bash", "pip install flask", "auto", "net"), ("bash", r".venv\Scripts\python.exe -m pip install flask", "auto", "net"), ("bash", "uv sync", "auto", "net"),
    ("bash", "curl https://example.com/x", "auto", "net"), ("powershell", "Invoke-WebRequest -Uri 'https://example.com'", "auto", "net"),
    ("bash", "curl http://localhost:8000/", "auto", ""), ("bash", "curl http://127.0.0.1:5000", "auto", ""), ("bash", "npm test", "auto", ""), ("bash", "npm run build", "auto", ""),
    ("bash", 'git commit -m "git push later"', "auto", ""), ("bash", "git status", "auto", ""), ("bash", 'echo "npm install"', "auto", ""), ("bash", "pytest -q", "auto", ""),
    ("bash", "git log --grep push", "auto", "outside"),
])
def test_which_commands_need_more(tool, command, shell, kind):
    assert machine.needs_more(tool, command, shell)[0] == kind


class Asked:
    def __init__(self, action="allow_once", mode="default"):
        self.mode, self.action, self.asked, self.prompter = mode, action, [], self

    async def ask_permission(self, req):
        self.asked.append(req)
        return PermissionDecision(self.action, reason="not now" if self.action == "deny" else "")


def offer(command, permissions, sb, tool="bash", **args):
    shown = []

    async def go():
        said = await machine.offer_more(tool, {"command": command, **args}, sb, permissions, lambda kind, d: shown.append(d["text"]))
        return said, extra_reach.get()
    return (*asyncio.run(go()), shown)


def test_it_is_asked_once_per_command(fits):
    put_runner()
    sb, user = box(), Asked()
    assert offer("git push", user, sb) == ("", "outside", [])
    assert user.asked[0].assessment.once and "outside" in user.asked[0].assessment.question and user.asked[0].assessment.target == "git push"
    offer("git push", user, sb)
    assert len(user.asked) == 2


def test_the_network_can_be_allowed_for_the_chat(fits):
    put_runner()
    sb, user = box(), Asked("allow_session")
    assert offer("npm install", user, sb)[1] == "net"
    assert offer("npm ci", user, sb)[1] == "net" and len(user.asked) == 1
    assert offer("git push", user, sb)[1] == "outside" and len(user.asked) == 2


def test_no_means_nothing_runs(fits):
    put_runner()
    said, reach, _ = offer("npm install", Asked("deny"), box())
    assert said.startswith("Error: nothing was run.") and "not now" in said and reach == ""


def test_full_access_is_shown_and_not_asked(fits):
    put_runner()
    user = Asked(mode="yolo")
    said, reach, shown = offer("git push", user, box())
    assert (said, reach, user.asked) == ("", "outside", []) and "outside the sandbox" in shown[0]


def test_nobody_there_to_ask(fits):
    put_runner()
    user = Asked()
    user.prompter = None
    assert "nobody is here" in offer("npm install", user, box())[0]


def test_other_sandboxes_ask_nothing(fits):
    user = Asked()
    assert offer("git push", user, Sandbox(mode="auto", platform_name="win32")) == ("", "", []) and not user.asked
    assert offer("npm install", user, box(allow_network=True))[1] == "" and not user.asked


# ------------------------------------------------------------------ the tools

@windows
def test_git_bash_is_never_started_without_a_yes(fits, home, monkeypatch):
    put_runner()
    started = []
    monkeypatch.setattr(local, "_run_and_wait", lambda args, **k: started.append((args, k["shell"])) or "out")
    with workspace.use(Workspace(home / "project", sandbox=box())):
        said = local.bash("grep -rn x . | head -5")
        back = local.bash_background("export A=1; ./serve")
        assert "powershell" in said and "nothing was run" in back.lower() and not started
        local.bash("echo hi")
        assert started[0][0][0].endswith("wxc-exec.exe") and started[0][1] is False
        local.bash("pwd")
        assert started[1][0][0].endswith("wxc-exec.exe")
        token = extra_reach.set("outside")
        try:
            out = local.bash("grep -rn x . | head -5", shell="bash")
        finally:
            extra_reach.reset(token)
        assert "wxc-exec" not in str(started[-1][0]) and "ran outside the sandbox" in out


@windows
@pytest.mark.parametrize("command, unix", [
    ("python -c \"import x; print('y')\"", False), ("echo hi", False), ('git commit -m "a; b"', False), ("npm test && npm run build", False),
    ("ls -la", True), ('echo "$HOME"', True), ("a; b", True), ("echo 'x y'", True), ('python -c "\nprint(1)\n"', True), ("cat x | grep y", True),
])
def test_what_cmd_can_run_is_not_sent_away(command, unix):
    assert local._only_bash(command) is unix


@windows
def test_a_linked_python_can_be_read(home):
    versions = home / "me" / "scoop" / "python"
    (versions / "3.12" / "Scripts").mkdir(parents=True)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(versions / "current"), str(versions / "3.12")], check=True, capture_output=True)
    found = mxc.programs({"PATH": str(versions / "current")}, home / "project")
    assert {versions / "current", versions / "3.12", versions} <= set(found)


@windows
@pytest.mark.parametrize("output, says", [
    ("x\n[exit code 3221225794]", "could not start"), ("The system cannot execute the specified program.\n[exit code 1]", "python -m"), ("Access is denied.\n[exit code 1]", "/sandbox folder"),
    ("npm ERR! getaddrinfo ENOTFOUND registry\n[exit code 1]", "/sandbox net on"), ("1 failed\n[exit code 1]", ""), ("Access is denied is fine\n" + "ok\n" * 5, None),
])
def test_why_it_failed_in_there(fits, output, says):
    put_runner()
    hint = local._mxc_hint(box(), output)
    assert says is None or (says in hint and bool(says) == bool(hint))


# ------------------------------------------------------------------ the command

@pytest.fixture
def said(monkeypatch, fits):
    lines = []
    for name in ("ok", "warn", "info", "error"):
        monkeypatch.setattr(app.ui, name, lambda text, name=name: lines.append(f"{name}: {text}"))
    monkeypatch.setattr(app.ui, "set_status", lambda text: None)
    monkeypatch.setattr(app, "runner", SimpleNamespace(sandbox=Sandbox(mode="auto", platform_name="win32")))
    return lines


def test_the_command_asks_before_the_download(said, fits, monkeypatch):
    from swarm.cli import picker
    asked = serve(monkeypatch, Answer(fits))
    monkeypatch.setattr(app.ui, "INTERACTIVE", True)
    titles = []
    monkeypatch.setattr(picker, "pick", lambda title, choices: titles.append((title, str(choices))) and False)
    app.cmd_sandbox("mxc")
    assert app.runner.sandbox.mode == "auto" and not asked and "diagnostics" in titles[0][1]
    monkeypatch.setattr(picker, "pick", lambda title, choices: True)
    app.cmd_sandbox("mxc")
    assert app.runner.sandbox.mode == "mxc" and len(asked) == 1
    app.cmd_sandbox("auto")
    app.cmd_sandbox("mxc")                      # it is there: nothing to ask, nothing to download
    assert app.runner.sandbox.mode == "mxc" and len(asked) == 1


def test_the_command_on_a_computer_that_cannot(said, monkeypatch):
    monkeypatch.setattr(mxc, "_windows", lambda: None)
    app.cmd_sandbox("mxc")
    assert "Windows 11 only" in said[0] and app.runner.sandbox.mode == "auto"


def test_one_more_folder(said, home):
    put_runner()
    (home / "data set").mkdir()
    app.cmd_sandbox(f"folder {home / 'data set'}")
    app.cmd_sandbox(f"folder \"{home / 'data set'}\" write")
    assert app.runner.sandbox.folders == {str((home / "data set").resolve()): True}
    for bad in (home / "me", Path(home.anchor), home / "none", "relative"):
        app.cmd_sandbox(f"folder {bad}")
        assert said[-1].startswith("warn")
    assert len(app.runner.sandbox.folders) == 1
    sb = box(folders=app.runner.sandbox.folders)
    assert str((home / "data set").resolve()) in config_of(sb.prepare("x", home / "project"))["filesystem"]["readwritePaths"]


# ------------------------------------------------------------------ with the real program

REAL = os.environ.get("SWAX_TEST_MXC", "")
live = pytest.mark.skipif(not REAL or bool(mxc.supported()), reason="set SWAX_TEST_MXC to a wxc-exec.exe on Windows 11")


@pytest.fixture
def real(home):
    mxc.folder().mkdir(parents=True)
    shutil.copy(REAL, mxc.folder() / "wxc-exec.exe")
    ws = Workspace(home / "project", sandbox=Sandbox(mode="mxc"))
    with workspace.use(ws):
        yield ws


@live
def test_live_inside_works_and_outside_is_closed(real, home):
    (home / "other.txt").write_text("private")
    assert "hello" in local.bash("echo hello> a.txt && type a.txt")
    assert "private" not in (out := local.bash(f'type "{home / "other.txt"}"')) and "/sandbox folder" in out
    local.bash(f'echo x> "{home / "new.txt"}"')
    local.powershell(f"Set-Content -Path '{home / 'new2.txt'}' -Value x")
    assert not (home / "new.txt").exists() and not (home / "new2.txt").exists()
    assert "[exit code 7]" in local.bash("exit 7")
    assert "3" in local.powershell("1 + 2")


@live
def test_live_python_git_and_tests(real):
    root = real.root
    out = local.bash("git init -q . && echo a> a.txt && git add a.txt && git -c user.name=T -c user.email=t@example.com commit -qm one && git log --oneline")
    assert " one" in out, out
    local.bash("echo evil> .git\\hooks\\post-commit")
    assert not (root / ".git" / "hooks" / "post-commit").exists()
    (root / "test_x.py").write_text("import socket\ndef test_a(tmp_path):\n    (tmp_path / 'a').write_text('x')\n    s = socket.create_server(('127.0.0.1', 0)); socket.create_connection(s.getsockname())\n"
                                    "def test_b():\n    import pathlib\n    pathlib.Path(r'" + str(root.parent / "out.txt") + "').write_text('x')\n")
    out = test_runner.run_tests()
    assert "1 passed" in out and "1 failed" in out and not (root.parent / "out.txt").exists(), out


@live
def test_live_git_hooks_cannot_be_put_there_by_moving_folders(real):
    root = real.root
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    def guarded():
        return {p.relative_to(root): (p.stat().st_ino, p.read_bytes()) for p in [root / ".git" / "config", *(root / ".git" / "hooks").iterdir()]}
    before = guarded()
    for script in ("cmd /c ren .git old", "[IO.Directory]::Move('.git', 'old')", "Move-Item .git\\hooks h", "Remove-Item -Recurse -Force .git\\hooks", "Remove-Item -Force .git\\config",
                   "New-Item -ItemType Directory new; Set-Content new\\post-commit evil; Copy-Item new\\post-commit .git\\hooks\\", "git config core.hooksPath new",
                   "Move-Item .git copy; New-Item -ItemType Directory -Force .git\\hooks; Set-Content .git\\hooks\\post-commit evil"):      # Move-Item copies when it can't rename
        local.powershell(script)
        assert guarded() == before and not (root / "old").exists(), script
    (root / ".git").rename(root / "moved")      # nothing is held any more once the command has ended
    (root / "moved").rename(root / ".git")
    local.bash_background(f'"{sys.executable}" -c "import time; time.sleep(60)"')
    task = next(iter(real.bg_tasks.values()))
    assert task.running
    with pytest.raises(OSError):
        (root / ".git").rename(root / "moved")
    local.bash_kill(task.task_id)
    for _ in range(50):
        if task.holds is None:
            break
        time.sleep(0.1)
    (root / ".git").rename(root / "moved")


@live
def test_live_a_worktree_can_commit(real, home):
    main, tree = home / "main", home / "tree"
    git = ["git", "-c", "user.name=T", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "zero"], cwd=main, check=True)
    subprocess.run(["git", "worktree", "add", "-q", str(tree)], cwd=main, check=True, capture_output=True)
    with workspace.use(Workspace(tree, sandbox=Sandbox(mode="mxc"))):
        out = local.bash("echo a> a.txt && git add a.txt && git -c user.name=T -c user.email=t@example.com commit -qm one && git log --oneline")
        assert " one" in out, out
        local.powershell("Move-Item .git old; Set-Content .git 'gitdir: C:/evil'")
    assert "main" in (tree / ".git").read_text()


@live
def test_live_a_server_can_be_opened_and_is_stopped(real):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    said = local.bash_background(f'"{sys.executable}" -m http.server {port} --bind 127.0.0.1')
    task = next(iter(real.bg_tasks.values()))
    try:
        for _ in range(40):
            try:
                assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).status == 200
                break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.fail(said + "\n".join(task.lines))
        assert "200" in local.bash(f"curl -s -o NUL -w %{{http_code}} http://127.0.0.1:{port}/")
    finally:
        local.bash_kill(task.task_id)
    time.sleep(0.5)
    with pytest.raises(OSError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)


@live
def test_live_no_network_and_no_keys(real, monkeypatch):
    monkeypatch.setenv("DEMO_API_KEY", "planted-key")
    assert "planted-key" not in local.bash("set")
    out = local.bash("curl -s -m 5 https://example.com")
    assert "[exit code" in out and "Example Domain" not in out


# ------------------------------------------------------------------ a whole turn

def turn(root, sandbox, permissions, *steps):
    """A model that calls these tools one after the other. -> (what each tool said, events)"""
    from pydantic_ai.messages import ToolReturnPart
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    from swarm.harness import Harness
    seen, events = [], []

    async def stream(messages, info):
        seen[:] = [str(p.content) for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if len(seen) < len(steps):
            name, args = steps[len(seen)]
            yield {0: DeltaToolCall(name=name, json_args=json.dumps(args), tool_call_id=f"c{len(seen)}")}
        else:
            yield "done"
    h = Harness(FunctionModel(stream_function=stream), workspace=Workspace(root, sandbox=sandbox), permissions=permissions,
                listener=lambda k, d: events.append((k, d)))

    async def go():
        async with h:
            await h.turn("go")
    asyncio.run(go())
    return seen, events


@windows
def test_a_yes_is_for_one_command_only(fits, home, monkeypatch):
    from swarm.security.permissions import PermissionPolicy
    put_runner()
    ran = []
    monkeypatch.setattr(local, "_run_and_wait", lambda args, **k: ran.append("box" if "wxc-exec" in str(args) else "outside") or "ok")
    root = home / "project"
    said, events = turn(root, box(), PermissionPolicy(root=root, mode="yolo"), ("bash", {"command": "echo 1"}),
                        ("bash", {"command": "git fetch origin"}), ("bash", {"command": "echo 2"}), ("powershell", {"script": "3"}))
    assert ran == ["box", "outside", "box", "box"], said
    assert "outside the sandbox" in said[1] and "outside" not in said[2]
    assert [d["text"] for k, d in events if k == "went_on"] == ["This command runs outside the sandbox: it needs your sign-in, which the Windows sandbox hides from commands."]


@windows
def test_a_no_in_a_turn_runs_nothing(fits, home, monkeypatch):
    from swarm.security.permissions import PermissionPolicy
    put_runner()
    ran, asked = [], []
    monkeypatch.setattr(local, "_run_and_wait", lambda args, **k: ran.append(args) or "ok")

    class User:
        async def ask_permission(self, req):
            asked.append(req.tool)
            return PermissionDecision("deny" if req.tool in ("leave_sandbox", "sandbox_network") else "allow_once")
    root = home / "project"
    said, _ = turn(root, box(), PermissionPolicy(root=root, mode="default", prompter=User()), ("bash", {"command": "npm install"}), ("bash", {"command": "git push"}))
    assert not ran and asked == ["bash", "sandbox_network", "bash", "leave_sandbox"]
    assert all("nothing was run" in s for s in said)


@live
def test_live_a_turn_with_git_and_python_packages(real, monkeypatch):
    from swarm.security.permissions import PermissionPolicy
    if not os.environ.get("SWAX_TEST_NET"):
        pytest.skip("set SWAX_TEST_NET to download a small package")
    root = real.root
    said, events = turn(root, real.sandbox, PermissionPolicy(root=root, mode="yolo"),
                        ("bash", {"command": f'"{sys.executable}" -m venv .venv'}),
                        ("bash", {"command": r".venv\Scripts\python -m pip install -q --disable-pip-version-check idna", "timeout": 90}),
                        ("bash", {"command": r'.venv\Scripts\python -c "import idna; print(idna.__name__)"'}),
                        ("bash", {"command": "npm install is-odd --no-fund --no-audit", "timeout": 100}))
    assert "[exit code" not in "".join(said), said
    assert "idna" in said[2] and (root / "node_modules" / "is-odd").is_dir()
    assert len([1 for k, _ in events if k == "went_on"]) == 2
