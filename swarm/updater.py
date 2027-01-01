"""Self-updater for `swax` (`/update` and `swax --update`).

Supports all installation methods cleanly:
  - git  : editable/local git clone (`git pull --ff-only origin main` + `uv sync` if available)
  - uv   : `uv tool install --force --upgrade git+https://github.com/OTE22/swax.git`
  - pipx : `pipx install --force git+https://github.com/OTE22/swax.git`
  - npm  : `npm install -g @ote22/swax@latest`
  - pip  : `python -m pip install --upgrade git+https://github.com/OTE22/swax.git`
"""

from __future__ import annotations

import functools
import json
import os
import platform
import shutil
import subprocess
import sys
import tomllib
import importlib.util
import re
import urllib.request
from importlib import metadata as _metadata
from pathlib import Path
from typing import Any

REPO_SLUG = "OTE22/swax"
REPO_HTTPS = f"https://github.com/{REPO_SLUG}.git"
NPM_PACKAGE = "@ote22/swax"
VALID_METHODS = ("auto", "git", "uv", "pipx", "npm", "pip")


def _package_root() -> Path:
    return Path(__file__).resolve().parents[1]


def package_version() -> str:
    # Run from its own folder (`uv tool install -e`), the installed metadata still has the version of the day it was installed.
    try:
        with open(_package_root() / "pyproject.toml", "rb") as f:
            project = tomllib.load(f).get("project") or {}
        if project.get("name") == "swax" and project.get("version"):
            return str(project["version"])
    except (OSError, tomllib.TOMLDecodeError):
        pass
    for name in ("swax", "swarm-of-agent"):          # the distribution was renamed to swax
        try:
            return _metadata.version(name)
        except Exception:
            continue
    return "0.1.0"


@functools.cache
def build_version() -> str:
    """The version, and the commit when swax runs from its own git folder: between two versions there are many. "0.3.0+10e5041"."""
    version = package_version()
    git = _package_root() / ".git"
    try:
        if not (Path(__file__).is_relative_to(_package_root()) and git.is_dir()):
            return version
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            name = head[5:]
            own = git / name
            head = own.read_text(encoding="utf-8").strip() if own.is_file() else next(
                (line.split()[0] for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines() if line.endswith(f" {name}")), "")
    except (OSError, ValueError):
        return version
    return f"{version}+{head[:7]}" if len(head) >= 40 else version


def missing_packages() -> list[str]:
    """Packages that this version needs and that are not installed: swax was installed from its folder, and its code is newer than that.
    Then saved keys can't be read, or whole providers don't work, and nothing else says why."""
    try:
        with open(_package_root() / "pyproject.toml", "rb") as f:
            project = tomllib.load(f).get("project") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return []                                               # a normal installation: the installer has seen to it
    if project.get("name") != "swax":
        return []
    needed = [*project.get("dependencies", ())]
    extras = {"anthropic": "anthropic", "google": "google.genai", "groq": "groq", "mistral": "mistralai", "openai": "openai"}
    out = []
    for line in needed:
        name, _, marker = line.partition(";")
        found = re.match(r"([\w.-]+)(?:\[([^\]]*)\])?", name.strip())
        if marker and (m := re.search(r"sys_platform == '(\w+)'", marker)) and m[1] != sys.platform:
            continue
        if "platform_machine" in marker and platform.machine() not in marker:
            continue
        try:
            _metadata.version(found[1])
        except _metadata.PackageNotFoundError:
            out.append(found[1])
        for extra in filter(None, (found[2] or "").split(",")):
            try:
                there = extra not in extras or importlib.util.find_spec(extras[extra]) is not None
            except ImportError:                                 # not even its first part
                there = False
            if not there:
                out.append(extras[extra].partition(".")[0] if extra != "google" else "google-genai")
    return out


def repair_command() -> list[str]:
    """Installs what this version needs into the environment that it runs in."""
    return ["uv", "pip", "install", "--python", sys.executable, "-e", str(_package_root())]


def repair_hint() -> str:
    """One sentence for the user when packages are missing, or ""."""
    if not (missing := missing_packages()):
        return ""
    return f"This installation of swax is older than its code: {', '.join(missing)} {'is' if len(missing) == 1 else 'are'} missing. Run `swax --update`, or: {subprocess.list2cmdline(repair_command())}"


def detect_install_method(repo_root: Path | None = None, *, which_fn=shutil.which) -> str:
    """Detect how swax was installed so `/update` uses the matching upgrade path."""
    root = (repo_root or _package_root()).resolve()
    if (root / ".git").exists():
        return "git"
    exe_lower = str(Path(sys.executable).resolve()).lower()
    if "node_modules" in str(root).lower() or "node_modules" in exe_lower:
        return "npm"                               # the npm wrapper's own .venv
    if "uv" in exe_lower and "tools" in exe_lower and which_fn("uv"):
        return "uv"
    if "pipx" in exe_lower and which_fn("pipx"):
        return "pipx"
    if which_fn("uv"):
        return "uv"
    if which_fn("pipx"):
        return "pipx"
    if which_fn("npm"):
        return "npm"
    return "pip"


def _run_cmd(cmd: list[str], *, cwd: Path | None = None, timeout: int = 120,
             run_fn=subprocess.run) -> tuple[int, str]:
    resolved_cmd = list(cmd)
    if resolved_cmd and run_fn is subprocess.run and not Path(resolved_cmd[0]).is_file():
        found = shutil.which(resolved_cmd[0])
        if found:
            resolved_cmd[0] = found
    try:
        proc = run_fn(
            resolved_cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},        # nobody is there to answer it
        )
        out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        return proc.returncode, re.sub(r"(\w+://)[^/\s@'\"]+@", r"\1", out)     # the address of a clone may hold a password
    except FileNotFoundError:
        return 127, f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"command timed out after {timeout}s: {' '.join(cmd)}"
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def local_version_info(repo_root: Path | None = None, *, which_fn=shutil.which,
                       run_fn=subprocess.run) -> dict[str, Any]:
    root = (repo_root or _package_root()).resolve()
    method = detect_install_method(root, which_fn=which_fn)
    sha, branch = "", ""
    if (root / ".git").exists():
        rc, out = _run_cmd(["git", "rev-parse", "--short", "HEAD"], cwd=root, timeout=10, run_fn=run_fn)
        if rc == 0:
            sha = (out.splitlines() or [""])[0].strip()
        rc2, out2 = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, timeout=10, run_fn=run_fn)
        if rc2 == 0:
            branch = (out2.splitlines() or [""])[0].strip()
    return {
        "version": package_version(),
        "method": method,
        "root": str(root),
        "branch": branch,
        "sha": sha,
    }


def check_for_updates(
    repo_root: Path | None = None,
    *,
    repo: str = REPO_SLUG,
    which_fn=shutil.which,
    run_fn=subprocess.run,
) -> dict[str, Any]:
    """Check whether newer commits exist on GitHub without modifying the local install."""
    info = local_version_info(repo_root, which_fn=which_fn, run_fn=run_fn)
    root = Path(info["root"])
    method = info["method"]

    if method == "git" and (root / ".git").exists():
        rc, err = _run_cmd(["git", "fetch", "--quiet", "origin", "main"], cwd=root, timeout=20, run_fn=run_fn)
        if rc != 0:
            return {**info, "ok": False, "up_to_date": None, "behind": 0, "commits": [],
                    "message": f"Failed to reach origin: {err}"}
        _, latest_out = _run_cmd(["git", "rev-parse", "--short", "origin/main"], cwd=root, timeout=10, run_fn=run_fn)
        latest_sha = (latest_out.splitlines() or [""])[0].strip()
        rc, cnt_out = _run_cmd(["git", "rev-list", "--count", "HEAD..origin/main"], cwd=root, timeout=10, run_fn=run_fn)
        if rc != 0:
            return {**info, "ok": False, "latest_sha": latest_sha, "up_to_date": None, "behind": 0, "commits": [],
                    "message": f"git can't compare this copy with origin/main: {cnt_out}"}
        behind = int(cnt_out.strip()) if cnt_out.strip().isdigit() else 0
        commits: list[str] = []
        if behind > 0:
            _, log_out = _run_cmd(
                ["git", "log", "--oneline", "-n", "8", "HEAD..origin/main"],
                cwd=root, timeout=10, run_fn=run_fn,
            )
            commits = [line.strip() for line in log_out.splitlines() if line.strip()]
        return {
            **info,
            "ok": True,
            "latest_sha": latest_sha,
            "behind": behind,
            "up_to_date": behind == 0,
            "commits": commits,
            "message": "Already up to date." if behind == 0 else f"{behind} new commit(s) available on origin/main.",
        }

    # Non-git install: query GitHub REST API for latest main commit
    url = f"https://api.github.com/repos/{repo}/commits/main"
    req = urllib.request.Request(url, headers={"User-Agent": "swax-updater/1.0", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        latest_sha = str(data.get("sha", ""))[:7]
        commit_msg = (str((data.get("commit") or {}).get("message", "")).splitlines() or [""])[0][:80]
        return {
            **info,
            "ok": True,
            "latest_sha": latest_sha,
            "behind": None,
            "up_to_date": bool(info["sha"] and info["sha"] == latest_sha),
            "commits": [f"{latest_sha} {commit_msg}"] if latest_sha else [],
            "message": f"Latest on {repo}@main: {latest_sha} — {commit_msg}",
        }
    except Exception as exc:
        return {
            **info,
            "ok": False,
            "latest_sha": "",
            "behind": None,
            "up_to_date": None,
            "commits": [],
            "message": f"Could not check GitHub ({type(exc).__name__}: {exc})",
        }


def build_update_commands(method: str, *, which_fn=shutil.which) -> list[list[str]]:
    """Return the ordered shell commands to upgrade swax for a given install method."""
    if method == "git":
        cmds = [["git", "pull", "--ff-only", "origin", "main"]]
        if which_fn("uv"):
            cmds.append(["uv", "sync"])
        return cmds
    if method == "uv":
        return [["uv", "tool", "install", "--force", "--upgrade", f"git+{REPO_HTTPS}"]]
    if method == "pipx":
        return [["pipx", "install", "--force", f"git+{REPO_HTTPS}"]]
    if method == "npm":
        return [["npm", "install", "-g", f"{NPM_PACKAGE}@latest"]]
    if method == "pip":
        return [[sys.executable, "-m", "pip", "install", "--upgrade", f"git+{REPO_HTTPS}"]]
    raise ValueError(f"Unknown update method {method!r}; choose from {', '.join(VALID_METHODS)}")


def run_update(
    *,
    method: str = "auto",
    check_only: bool = False,
    repo_root: Path | None = None,
    which_fn=shutil.which,
    run_fn=subprocess.run,
) -> dict[str, Any]:
    """Check for updates or self-update swax in place."""
    norm = (method or "auto").strip().lower()
    if norm not in VALID_METHODS:
        return {"ok": False, "method": norm, "message": f"Invalid method {norm!r}. Use: {', '.join(VALID_METHODS)}"}

    if check_only:
        return check_for_updates(repo_root, which_fn=which_fn, run_fn=run_fn)

    root = (repo_root or _package_root()).resolve()
    installed_with = detect_install_method(root, which_fn=which_fn)
    chosen = installed_with if norm == "auto" else norm
    before = local_version_info(root, which_fn=which_fn, run_fn=run_fn)["sha"] if chosen == "git" else ""
    cmds = build_update_commands(chosen, which_fn=which_fn)
    cwd = root if chosen == "git" else None
    if chosen == "git" and repo_root is None and Path(sys.prefix).resolve() != (root / ".venv").resolve() and which_fn("uv"):
        cmds.append(repair_command())                           # installed as a tool: it has an environment of its own

    outputs: list[str] = []
    for cmd in cmds:
        rc, out = _run_cmd(cmd, cwd=cwd, timeout=180, run_fn=run_fn)
        outputs.append(f"$ {' '.join(cmd)}\n{out}".strip())
        if rc != 0:
            return {
                "ok": False,
                "method": chosen,
                "commands": [" ".join(c) for c in cmds],
                "output": "\n\n".join(outputs),
                "message": f"Update failed at `{' '.join(cmd)}` (exit {rc}).",
                "restart_required": False,
            }

    after = local_version_info(root, which_fn=which_fn, run_fn=run_fn)
    return {
        "ok": True,
        "method": chosen,
        "version": after["version"],
        "sha": after["sha"],
        "commands": [" ".join(c) for c in cmds],
        "output": "\n\n".join(outputs),
        "message": (f"Installed with {chosen}. This is another copy: the swax that runs now came with {installed_with}, and it was not changed. /update updates it."
                    if chosen != installed_with else
                    f"swax was already at the newest version ({before}). Its packages were checked." if before and before == after["sha"] else
                    f"swax updated cleanly via {chosen}" + (f" ({after['sha']})" if after["sha"] else "") + ". Restart swax to load the new code."),
        "restart_required": True,
    }


def print_update_result(res: dict[str, Any], console=None) -> None:
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel

    c = console or Console()
    ok = bool(res.get("ok"))
    lines = [escape(str(res.get("message", "")))]
    if res.get("commits"):
        lines.append("\nNew commits:")
        lines.extend(f"  • {escape(str(line))}" for line in res["commits"])
    if res.get("output"):
        tail = escape("\n".join(res["output"].splitlines()[-14:]))
        lines.append(f"\n[dim]{tail}[/]")
    title = f"⬆ swax update · {res.get('method', 'auto')}"
    c.print(Panel("\n".join(lines).strip(), title=title, border_style="green" if ok else "red"))
