"""Harbor tasks (https://harborframework.com) as an eval suite, e.g. NVIDIA's Skill2Env.

    swax --eval --suite skill2env-lite --limit 10            the model you use, on 10 of the 1,508 tasks
    swax --eval --suite skill2env-lite --limit 10 --offline  the tasks' own solutions: is everything set up right?
    swax --eval --suite harbor:org/dataset/task_a,task_b     tasks by name
    swax --eval --suite harbor:./my-tasks                    a folder of tasks

Every task runs in its own Docker container, built from the task's Dockerfile, without a network. swax itself
stays on this PC, with its API key; only its tools act in the container:

    bash            `docker exec`
    file tools      swax's own, on a copy of the container's working folder. The copy is refreshed after every
                    command, and each edit is written back into the container.

The task's tests are copied in after the agent is done, and what they write to /logs/verifier is the score.
Tasks are other people's code: nothing of theirs runs outside the container, and nothing of this PC is mounted in it.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import io
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

from swarm import paths as _paths
from swarm.security.sandbox import PreparedCommand, Sandbox, scrub_env
from swarm.tools import toolbox as _tools
from swarm.workspace import Workspace
from swarm.within import within

HUB = "https://api.harborframework.com/functions/v1/api/v1"
HUB_VERSION = "2026-12-07.websocket-trial-summary-relay-url-leaderboards"     # the API version this code was written for
SHORT = {"skill2env": "skill2env/skill2env", "skill2env-lite": "skill2env/skill2env-lite"}
DEFAULT_LIMIT = 10
MAX_STEPS = 100                         # model calls per task, unless --max-steps says otherwise
LOW_SPACE = 1024**3                     # a running task is stopped here: Docker can't limit what a container writes
MIN_FREE = 2 * 1024**3                  # Docker's disk grows with every image; never fill the drive it is on
MAX_ARCHIVE = 100 * 1024**2
MAX_COPY = 5 * 1024**2                  # of one file in the agent's copy; bigger ones are left to bash
SKIP_DIRS = {".agent", ".git", "node_modules", ".venv", "__pycache__"}   # .agent: a task must not configure swax
_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")


class TaskProblem(RuntimeError):
    """The task could not be run or scored. That says nothing about the agent."""


class NoAnswer(TaskProblem):
    """The model failed before it did anything."""

    TEXT = "the model did not answer, so nothing was measured"


# ---------------------------------------------------------------- tasks ---


@dataclass
class HarborTask:
    id: str
    archive: bytes = field(repr=False)          # the task folder as a tar: Windows would lose the file modes

    @property
    def category(self) -> str:
        try:
            about = self.config.get("metadata") or {}
            return str(about.get("category") or about.get("archetype") or "harbor")
        except TaskProblem:
            return "harbor"

    @functools.cached_property
    def _tar(self) -> dict[str, tuple[tarfile.TarInfo, bytes]]:
        out = {}
        with tarfile.open(fileobj=io.BytesIO(self.archive)) as tar:
            for m in tar:
                name = PurePosixPath(m.name).as_posix().removeprefix("./")
                if name != "." and not name.startswith("/") and ".." not in name.split("/") and (m.isfile() or m.isdir() or m.issym()):
                    out[name] = (m, tar.extractfile(m).read() if m.isfile() else b"")    # type: ignore[union-attr]
        return out

    def text(self, name: str) -> str:
        if name not in self._tar:
            raise TaskProblem(f"the task has no {name}")
        return self._tar[name][1].decode("utf-8", "replace")

    def has(self, name: str) -> bool:
        return name in self._tar

    @functools.cached_property
    def config(self) -> dict[str, Any]:
        try:
            return tomllib.loads(self.text("task.toml"))
        except tomllib.TOMLDecodeError as exc:
            raise TaskProblem(f"task.toml can't be read: {exc}") from None

    def part(self, folder: str, to: str = "") -> bytes:
        """`folder` of the task as a tar whose files are under `to`, owned by root, with their own modes."""
        buf = io.BytesIO()                      # GNU format, whole seconds: `docker build` takes other tars for a Dockerfile
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
            for name, (m, data) in self._tar.items():
                rel = name.removeprefix(f"{folder}/")
                if rel == name:
                    continue
                info = tarfile.TarInfo(f"{to}/{rel}" if to else rel)
                info.type, info.mode, info.linkname, info.size, info.mtime = m.type, m.mode, m.linkname, len(data), int(m.mtime)
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def seconds(self, section: str, default: float) -> float:
        return float((self.config.get(section) or {}).get("timeout_sec") or default)

    def unsupported(self) -> str:
        env = self.config.get("environment") or {}
        if str(env.get("os") or "linux").lower() != "linux":
            return "it needs a Windows container"
        if env.get("gpus"):
            return "it needs a GPU"
        if env.get("mcp_servers"):
            return "it needs its own MCP servers"
        if self.config.get("steps"):
            return "it has several steps"
        if any("${" in str(v) for s in (env, self.config.get("verifier") or {}) for v in (s.get("env") or {}).values()):
            return "it asks for settings of this PC, such as API keys"
        if any((self.config.get(s) or {}).get("user") for s in ("agent", "verifier")):
            return "it needs its own users"
        if any(self.has(f"environment/docker-compose.{x}") for x in ("yaml", "yml")):
            return "it needs several containers"
        if any(self.networked(s) for s in ("environment", "agent", "verifier")):
            return "it needs the internet, which containers don't get here"
        return ""

    def networked(self, section: str) -> bool:
        """Tasks say so; only one that says nothing at all is taken as offline-able and simply gets no network."""
        conf = self.config.get(section) or {}
        return conf.get("network_mode") in ("public", "allowlist") or (conf.get("network_mode") is None and conf.get("allow_internet") is True)


def _hub(path: str) -> dict[str, Any]:
    req = urllib.request.Request(HUB + path, headers={
        "Harbor-API-Version": HUB_VERSION, "Accept": "application/json", "User-Agent": "swax"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.load(res)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(f"Harbor Hub has no {path.split('/packages/')[-1].split('/versions/')[0]}") from None
        raise ConnectionError(f"Harbor Hub answered {exc.code} for {path}") from None
    except (OSError, ValueError) as exc:
        raise ConnectionError(f"Harbor Hub can't be reached: {exc}") from None


class _OnlyHttps(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ConnectionError("Harbor Hub offered a download that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(org: str, name: str, content_hash: str) -> bytes:
    """The archive of one task: from ~/.swax/evals/harbor if it was fetched before."""
    digest = content_hash.removeprefix("sha256:")
    if not (_NAME.fullmatch(org) and _NAME.fullmatch(name) and re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError(f"Harbor Hub sent a strange task name: {org}/{name}")
    kept = _paths.swax_home() / "evals" / "harbor" / org / f"{name}-{digest[:16]}.tar.gz"
    if kept.is_file():
        return kept.read_bytes()
    version = _hub(f"/packages/{org}/{name}/versions/sha256:{digest}")
    grant = _hub(f"/packages/versions/{quote(str(version['id']))}/archive")
    if grant.get("method") != "GET" or urlsplit(str(grant.get("url"))).scheme != "https":
        raise ConnectionError("Harbor Hub offered a download that is not https")
    ask = urllib.request.Request(grant["url"], headers=dict(grant.get("headers") or {}))
    with urllib.request.build_opener(_OnlyHttps).open(ask, timeout=60) as res:
        data = res.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE or grant.get("size_bytes") not in (None, len(data)):
        raise ConnectionError(f"the download of {name} is not complete, or too big")
    kept.parent.mkdir(parents=True, exist_ok=True)
    part = kept.with_suffix(f".{uuid.uuid4().hex[:6]}")
    part.write_bytes(data)
    part.replace(kept)
    return data


def _from_folder(folder: Path) -> HarborTask:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        def keep(m: tarfile.TarInfo) -> tarfile.TarInfo:
            if m.name.endswith(".sh"):
                m.mode |= 0o111                 # Windows has no such bit
            return m
        tar.add(folder, arcname=".", filter=keep)
    return HarborTask(folder.name, buf.getvalue())


def is_harbor(suite: str | Path) -> bool:
    return str(suite) in SHORT or str(suite).startswith("harbor:")


def load_tasks(suite: str, limit: int | None = None) -> tuple[str, list[HarborTask]]:
    """The tasks of a suite. Without names, always the same `limit` tasks, spread over the whole dataset."""
    spec = SHORT.get(suite, suite.removeprefix("harbor:"))
    if limit is not None and limit < 1:
        raise ValueError("--limit needs a number of 1 or more.")
    folder = Path(spec)
    if folder.is_dir():
        found = [folder] if (folder / "task.toml").is_file() else sorted(p.parent for p in folder.glob("*/task.toml"))
        if not found:
            raise FileNotFoundError(f"No Harbor tasks (folders with a task.toml) in {folder}")
        return folder.resolve().name, [_from_folder(p) for p in found[:limit]]
    parts = spec.split("/", 2)
    if len(parts) < 2 or not all(_NAME.fullmatch(p) for p in parts[:2]):
        raise ValueError(f"{suite!r} is neither a folder nor a dataset. Examples: skill2env-lite, harbor:org/dataset, "
                         "harbor:org/dataset/task_a,task_b")
    org, name = parts[:2]
    wanted = [t.strip() for t in parts[2].split(",") if t.strip()] if len(parts) == 3 else []
    rows = [t for t in _hub(f"/packages/{org}/{name}/versions/latest/manifest").get("tasks") or [] if t.get("available")]
    if wanted:
        by_name = {t["task_name"]: t for t in rows}
        if missing := [w for w in wanted if w not in by_name]:
            raise FileNotFoundError(f"{org}/{name} has no task {', '.join(missing)}")
        rows = [by_name[w] for w in wanted]
    else:
        rows.sort(key=lambda t: hashlib.sha256(t["task_name"].encode()).hexdigest())
        rows = rows[:limit or DEFAULT_LIMIT]
    with ThreadPoolExecutor(6) as pool:
        data = list(pool.map(lambda t: _fetch(t["organization_name"], t["task_name"], t["content_hash"]), rows))
    return name, [HarborTask(t["task_name"], d) for t, d in zip(rows, data, strict=True)]


# ------------------------------------------------------------ container ---


def _docker(*args: str, data: bytes | None = None, timeout: float = 120) -> subprocess.CompletedProcess[bytes]:
    stdin: dict[str, Any] = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(["docker", *args], capture_output=True, timeout=timeout, env=scrub_env(), **stdin)
    except FileNotFoundError:
        raise TaskProblem("Docker is not installed") from None


def _tail(res: subprocess.CompletedProcess[bytes], n: int = 600) -> str:
    return (res.stderr + res.stdout).decode("utf-8", "replace").strip()[-n:]


_DOCKER_DRIVE = Path(os.environ.get("LOCALAPPDATA") or "/")


def free_space() -> int:
    return shutil.disk_usage(_DOCKER_DRIVE).free


def check_room() -> None:
    """Before each task: is Docker there, and is there room on the drive its images go to?"""
    try:
        res = _docker("version", "--format", "{{.Server.Os}}", timeout=30)
        ready = res.returncode == 0 and b"linux" in res.stdout
    except subprocess.TimeoutExpired:
        ready = False
    if not ready:
        raise TaskProblem("These tasks need Docker with Linux containers. Start Docker (/docker start) and try again.")
    free = free_space()
    if free < MIN_FREE:
        raise TaskProblem(f"Only {free / 1024**3:.1f} GB free on {_DOCKER_DRIVE.anchor}, where Docker keeps its images. "
                           f"These tasks need at least {MIN_FREE // 1024**3} GB.")


class Container:
    """One task's container. Use as a context manager: it is always removed, with the image built for it."""

    def __init__(self, task: HarborTask):
        self.task, self.name = task, f"swax-eval-{uuid.uuid4().hex[:12]}"
        self.image, self.workdir, self.shell, self.closed = "", "", "sh", False

    def __enter__(self) -> Container:
        try:
            self._start()
            if self.closed:                     # Ctrl+C while it was being built
                raise TaskProblem("stopped")
        except BaseException as exc:
            self.close()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise TaskProblem(f"building the container took more than {exc.timeout:.0f}s") from None
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _start(self) -> None:
        if why := self.task.unsupported():
            raise TaskProblem(f"not supported: {why}")
        env = self.task.config.get("environment") or {}
        wait = float(env.get("build_timeout_sec") or 600)
        if self.task.has("environment/Dockerfile"):
            self.image = self.name
            for _ in range(2):                  # most failures are a download that broke off; what worked is kept
                res = _docker("build", "-t", self.image, "--label", "swax.eval=1", "-", data=self.task.part("environment"), timeout=wait)
                if res.returncode == 0 or self.closed:
                    break
        else:
            if not env.get("docker_image"):
                raise TaskProblem("the task has no environment/Dockerfile and no docker_image")
            res = _docker("pull", "-q", "--", str(env["docker_image"]), timeout=wait)
        if res.returncode:
            raise TaskProblem(f"the container could not be built: {_tail(res)}")
        image = self.image or str(env["docker_image"])
        settings = [x for k, v in (env.get("env") or {}).items() for x in ("-e", f"{k}={v}")]
        res = _docker("run", "-d", "--init", "--name", self.name, "--label", "swax.eval=1", "--network", "none",
                      "--cpus", str(min(float(env.get("cpus") or 2), os.cpu_count() or 1)), "--memory", f"{int(env.get('memory_mb') or 4096)}m",
                      "--pids-limit", "1024", "--security-opt", "no-new-privileges",
                      *(["-w", str(env["workdir"])] if env.get("workdir") else []), *settings,
                      image, "sh", "-c", "sleep 86400")
        if res.returncode:
            raise TaskProblem(f"the container did not start: {_tail(res)}")
        res = self.run("pwd; command -v bash")
        lines = res.stdout.decode("utf-8", "replace").split("\n")
        self.workdir = lines[0].strip()
        if not self.workdir.startswith("/"):
            raise TaskProblem(f"the container stopped at once: {_tail(_docker('logs', self.name)) or _tail(res)}")
        if self.workdir == "/":
            raise TaskProblem("not supported: it has no working folder of its own")
        self.shell = "bash" if lines[1:] and lines[1].strip() else "sh"

    def run(self, script: str, *args: str, data: bytes | None = None, timeout: float = 60, user: str = "") -> subprocess.CompletedProcess[bytes]:
        return _docker("exec", *(["-i"] if data is not None else []), *(["-u", user] if user else []), self.name,
                       "sh", "-c", script, "sh", *args, data=data, timeout=timeout)

    def copy_in(self, folder: str) -> None:
        """A folder of the task, to /folder."""
        res = _docker("cp", "-", f"{self.name}:/", data=self.task.part(folder, folder))
        if res.returncode:
            raise TaskProblem(f"{folder} could not be copied into the container: {_tail(res)}")

    @contextmanager
    def files(self) -> Iterator[tarfile.TarFile]:
        """The working folder, read as it comes: it may be bigger than this PC's memory."""
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(["docker", "cp", f"{self.name}:{self.workdir}/.", "-"], env=scrub_env(),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                    yield tar
            except tarfile.TarError as exc:
                proc.wait(timeout=60)
                err.seek(0)
                raise OSError(f"the container's files can't be read: {err.read().decode('utf-8', 'replace').strip() or exc}") from None
            finally:
                proc.kill()
                proc.wait()
                proc.stdout.close()             # type: ignore[union-attr]

    def solve(self) -> str:
        """Run the task's own solution."""
        self.copy_in("solution")
        res = self.run("chmod +x /solution/solve.sh 2>/dev/null; /solution/solve.sh", timeout=self.task.seconds("agent", 1800))
        return "" if res.returncode == 0 else f"the solution ended with {res.returncode}: {_tail(res)}"

    def verify(self) -> tuple[dict[str, float], str]:
        """Run the task's tests: ({what they measured: number}, their output)."""
        # whatever the agent left where the tests and the score belong must not count
        self.run("rm -rf /tests /logs/verifier; mkdir -p /logs/verifier; chmod 777 /logs /logs/verifier", user="root")
        self.copy_in("tests")
        self.run("chmod +x /tests/test.sh", user="root")
        wait = self.task.seconds("verifier", 600)
        try:
            env = (self.task.config.get("verifier") or {}).get("env") or {}
            res = self.run('exec env "$@" /tests/test.sh', *[f"{k}={v}" for k, v in env.items()], timeout=wait)
        except subprocess.TimeoutExpired:
            raise TaskProblem(f"the tests took more than {wait:.0f}s") from None
        for name in ("reward.json", "reward.txt"):
            got = self.run("cat /logs/verifier/" + name, user="root")
            if got.returncode == 0:
                return parse_reward(name, got.stdout.decode("utf-8", "replace")), _tail(res)
        raise TaskProblem(f"the tests gave no score: {_tail(res)}")

    def close(self) -> None:
        self.closed = True
        for args in (("rm", "-f", "-v", self.name), *([("image", "rm", self.image)] if self.image else [])):
            try:
                _docker(*args, timeout=60)
            except (subprocess.TimeoutExpired, TaskProblem):
                pass


def parse_reward(name: str, text: str) -> dict[str, float]:
    try:
        raw = json.loads(text) if name.endswith(".json") else float(text)
        found = {str(k): float(v) for k, v in (raw if isinstance(raw, dict) else {"reward": raw}).items()}
    except (TypeError, ValueError):
        found = {}
    if not found or not all(math.isfinite(v) for v in found.values()):
        raise TaskProblem(f"the tests wrote a score that can't be read: {text[:200]!r}")
    return found


def score_of(rewards: dict[str, float]) -> float:
    """0 to 1: the task's own total if it gives one, else the average of what it measured."""
    value = rewards["reward"] if "reward" in rewards else sum(rewards.values()) / len(rewards)
    return min(1.0, max(0.0, value))


# ------------------------------------------- swax's tools, in a container ---


class ContainerSandbox(Sandbox):
    """Shell commands go to a container that is already running."""

    fixed = True                                # there is no user who could choose another image

    def __init__(self, container: Container):
        super().__init__(mode="docker", docker_image="of this task", image_chosen=True,
                         _probe={"os": "linux", "docker_ready": True, "backends": {"docker": {"available": True, "path": "docker"}},
                                 "native_default": "docker"})
        self.container = container

    def prepare(self, command: str, root: Path, *, kind="bash", ps_exe=None) -> PreparedCommand:
        c = self.container
        # SWAX_RUN marks the processes of this command, so that stopping it reaches them in the container
        args = ["docker", "exec", "-i", "-e", f"SWAX_RUN={uuid.uuid4().hex[:12]}", "-w", c.workdir, c.name, c.shell, "-c", command]
        return PreparedCommand(args=args, shell=False, cwd=root, env=scrub_env(), backend="docker")


class ContainerWorkspace(Workspace):
    """`root` is a copy of the container's working folder. No path the model gives leads outside of it."""

    def __init__(self, root: Path, container: Container):
        super().__init__(root=root, name="eval", sandbox=ContainerSandbox(container))
        self.container = container

    def inside(self, path: str | Path) -> Path | None:
        """The file in the copy, or None for a path outside the working folder."""
        text, work = str(path).replace("\\", "/"), self.container.workdir
        mine = self.root.as_posix()
        for top in (work, mine):
            if text == top or text.startswith(f"{top}/"):
                text = text[len(top):].lstrip("/") or "."
                break
        rel = PurePosixPath(text)
        if rel.is_absolute() or ".." in rel.parts or ":" in text:
            return None
        return self.root / rel

    def path(self, path: str | Path) -> Path:
        return self.inside(path) or self.root / ".agent" / "outside" / "nothing"

    def rel(self, path: str | Path) -> str:
        found = self.inside(path)
        return found.relative_to(self.root).as_posix() if found else str(path)

    # -- keeping both sides the same --

    def pull(self) -> None:
        """Bring the copy up to date with the container."""
        found: dict[str, bytes] = {}
        links: dict[str, str] = {}
        folders: set[str] = set()
        with self.container.files() as tar:
            for m in tar:
                rel = PurePosixPath(m.name)
                name = rel.as_posix()
                # lower(): .GIT is .git on this PC, and nothing here may take a task's folder for a repository
                if name == "." or rel.is_absolute() or ".." in rel.parts or SKIP_DIRS & {p.lower() for p in rel.parts} \
                        or not _can_name(name):
                    continue
                if m.isdir():
                    folders.add(name)
                elif m.isfile() and m.size <= MAX_COPY:
                    found[name] = tar.extractfile(m).read()             # type: ignore[union-attr]
                elif m.issym():
                    links[name] = posixpath.normpath(posixpath.join(str(rel.parent), m.linkname))
        found |= {name: found[to] for name, to in links.items() if to in found}   # a link reads as the file it leads to
        if os.name == "nt":                     # README and readme are one file here: leave both to bash
            same = Counter(n.lower() for n in found)
            found = {n: data for n, data in found.items() if same[n.lower()] == 1}
        for at in sorted(self.root.rglob("*"), reverse=True):
            name = at.relative_to(self.root).as_posix()
            if name.split("/")[0] == ".agent":
                continue
            if at.is_dir():
                if name not in folders and not any(at.iterdir()):
                    at.rmdir()
            elif name not in found:
                at.unlink()
        for name in folders:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        for name, data in found.items():
            at = self.root / name
            if not at.is_file() or at.read_bytes() != data:
                at.parent.mkdir(parents=True, exist_ok=True)
                at.write_bytes(data)

    def push(self, rel: str) -> None:
        """Write one file of the copy into the container. An existing one keeps its mode and owner."""
        res = self.container.run('mkdir -p "$(dirname "$1")" && cat > "$1"', f"{self.container.workdir}/{rel}",
                                 data=(self.root / rel).read_bytes())
        if res.returncode:
            raise OSError(f"the container refused it: {_tail(res)}")


def _can_name(name: str) -> bool:
    return os.name != "nt" or not (re.search(r'[<>:"|?*\\\x00-\x1f]|[ .](/|$)', name)
                                   or re.search(r"(^|/)(con|prn|aux|nul|com\d|lpt\d)(\.[^/]*)?(/|$)", name, re.IGNORECASE))


PATHS = {"file_path", "path", "src", "dst"}
SHELL = ("bash", "bash_background", "bash_status", "bash_input", "bash_kill", "bash_list")
READ = ("list_dir", "repo_map", "file_info", "read_file", "grep", "glob")
EDIT = ("write_file", "str_replace", "multi_edit", "move_path", "delete_path")


def container_tools(ws: ContainerWorkspace) -> list[Any]:
    """swax's own tools, with the copy kept in step around each call. Git, web and Windows tools are left out."""
    def wrap(name: str):
        fn = getattr(_tools, name)

        @functools.wraps(fn)
        def run(*args, **kwargs):
            given = inspect.signature(fn).bind(*args, **kwargs).arguments
            for key in PATHS & set(given):
                if name not in SHELL and ws.inside(given[key]) is None:
                    return f"Error: {given[key]!r} is outside {ws.container.workdir}. The file tools work only in there: use bash."
            try:
                if name not in SHELL and any(t.running for t in ws.bg_tasks.values()):
                    ws.pull()
                before = {k: ws.rel(given[k]) for k in PATHS & set(given)} if name in EDIT else {}
                if name == "bash":
                    given.pop("shell", None)            # there is only one here
                result = fn(**given)
                if name in SHELL and name != "bash_list":
                    ws.pull()
                elif name in EDIT and not result.startswith("Error"):
                    _same_in_container(ws, name, before)
                return result
            except Exception as exc:
                if name in EDIT:
                    try:
                        ws.pull()                       # the edit did not reach the container: forget it here too
                    except OSError:
                        pass
                return f"Error: {type(exc).__name__}: {exc}"
        return run
    return [wrap(n) for n in (*SHELL, *READ, *EDIT)]


def _same_in_container(ws: ContainerWorkspace, tool: str, at: dict[str, str]) -> None:
    work = ws.container.workdir
    if all(rel.startswith(".agent/") for rel in at.values()):
        return                                          # swax's own notes
    if tool == "delete_path":
        res = ws.container.run('rm -rf -- "$1"', f"{work}/{at['path']}")
    elif tool == "move_path":
        res = ws.container.run('mkdir -p "$(dirname "$2")" && mv -- "$1" "$2"', f"{work}/{at['src']}", f"{work}/{at['dst']}")
    else:
        ws.push(at.get("file_path") or at["path"])
        return
    if res.returncode:
        raise OSError(f"the container refused it: {_tail(res)}")


def container_prompt(ws: ContainerWorkspace) -> str:
    """swax's prompt, with the facts of the container instead of this PC's."""
    from swarm.harness import base_prompt
    head, _, rest = base_prompt(ws.root).partition("## Workspace & Environment\n")
    _, live, rest = rest.partition("- Read the `<live_context>` block")
    return (f"{head}## Workspace & Environment\n- Working directory: {ws.container.workdir} (all relative paths resolve against it).\n"
            f"- Host OS: linux, in a container without a network. `bash` runs {ws.container.shell} in it.\n"
            "- The tools for git, the web, `run_tests`, `env_check`, `powershell` and `task` are not here: use `bash`.\n"
            f"- Nobody can answer questions. Finish the whole task, and check your work before you stop.\n{live}{rest}")


# --------------------------------------------------------------- one run ---


async def run_task(task: HarborTask, *, model: Any, offline: bool = False):
    """Let `model` (or, `offline`, the task's own solution) do the task, and score it."""
    from swarm.context.vision import parse_prompt_with_images
    from swarm.evals.runner import CaseResult
    from swarm.harness import Harness
    from swarm.security.guardrails import GuardrailEngine
    from swarm.security.permissions import PermissionPolicy
    from swarm.tools.toolbox import Toolbox

    started, events, error, output = time.perf_counter(), [], "", ""
    h: Any = None
    rewards: dict[str, float] = {}
    said = ""
    spent = 0
    not_run = True                              # until the agent did something: then the result counts
    container = Container(task)
    try:
        await asyncio.to_thread(check_room)
        await asyncio.to_thread(container.__enter__)
        not_run = False
        with tempfile.TemporaryDirectory(prefix="swax-eval-", ignore_cleanup_errors=True) as tmp:
            if offline:
                error = await asyncio.to_thread(container.solve)
            else:
                root = Path(tmp).resolve() / "work"
                root.mkdir()
                ws = ContainerWorkspace(root, container)
                await asyncio.to_thread(ws.pull)
                prompt = task.text("instruction.md").strip()
                if any(ws.inside(p) is None for p in parse_prompt_with_images(prompt, root)[1]):
                    raise TaskProblem("the task asks for a picture that is not its own")
                box = Toolbox(local=False, mcp_config=None, enable_mcp=False)
                tools = container_tools(ws)
                from pydantic_ai.toolsets import FunctionToolset
                box.add_toolset("local", FunctionToolset(tools, id="local"), [t.__name__ for t in tools])
                h = Harness(model, workspace=ws, toolbox=box, prompt=container_prompt(ws),
                            listener=lambda k, d: events.append((k, d)),
                            permissions=PermissionPolicy(mode="yolo", root=root),
                            guardrails=GuardrailEngine(profile="relaxed", root=root, audit_path=Path(tmp) / "audit.jsonl"),
                            max_steps=int(os.environ.get("SWAX_MAX_STEPS") or MAX_STEPS),
                            include_skills_tool=False, stand_ins=False)
                h.hooks = h.ce.hooks = None         # they would run on this PC
                h.ce.freshness._git = lambda *args: None    # type: ignore[method-assign]  # so would a repository's settings
                limit = task.seconds("agent", 1800)
                full = False

                async def watch() -> None:              # h.stop() also stops a running command
                    nonlocal full
                    end = time.monotonic() + limit
                    while not full and time.monotonic() < end:
                        await asyncio.sleep(min(5.0, max(0.0, end - time.monotonic())))
                        full = free_space() < LOW_SPACE
                    h.stop()

                late = asyncio.create_task(watch())
                try:
                    async with h:
                        output = (await within(h.turn(prompt), limit + 60)) or h.last_partial_text
                except TimeoutError:
                    h.last_cancelled = True
                finally:
                    late.cancel()
                    Toolbox.kill_running(ws)
                    Toolbox.kill_all_background(ws)
                for kind, d in events:
                    if kind == "error":
                        error = f"{type(d['exc']).__name__}: {d['exc']}"
                        if not any(k == "tool_start" for k, _ in events):
                            raise NoAnswer(f"{NoAnswer.TEXT}: {error}")
                    elif kind == "step_limit":
                        error = f"stopped after {d['max_steps']} steps"
                if full:
                    raise TaskProblem(f"stopped: less than {LOW_SPACE // 1024**3} GB was left on {_DOCKER_DRIVE.anchor}")
                if h.last_cancelled:
                    error = f"swax was not done after {limit:.0f}s"
                spent = h.ce.tokens(h.history)
            rewards, said = await asyncio.to_thread(container.verify)
    except (TaskProblem, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        error = f"{error}; {exc}" if error and not isinstance(exc, NoAnswer) else str(exc)
        not_run = not_run or isinstance(exc, NoAnswer)
    finally:
        await asyncio.to_thread(container.close)

    score = score_of(rewards) if rewards else 0.0
    results = [{"type": "harbor", "passed": v >= 1 - 1e-9, "detail": f"{k} {v:g}"} for k, v in rewards.items()]
    if error:
        results.insert(0, {"type": "not_run" if not_run else "run", "passed": False, "detail": error})
    return CaseResult(
        case_id=task.id, category=task.category,
        model="reference-solution" if offline else (model if isinstance(model, str) else getattr(model, "model_name", "custom")),
        passed=bool(rewards) and score >= 1 - 1e-9, score=round(score, 3), steps=h.last_steps if h else 0, tokens=spent,
        seconds=round(time.perf_counter() - started, 2), tools_used=[str(d.get("tool", "")) for k, d in events if k == "tool_start"],
        guardrail_blocks=[d for k, d in events if k == "guardrail_blocked"], grader_results=results,
        output=(output or said)[:800], error=error,
    )
