"""OS-aware execution sandbox for shell commands:
gVisor, microVM, Docker, Bubblewrap, Apple Seatbelt, Firejail, Unshare, and Windows Job Object.

Selectable modes (`--sandbox` or `/sandbox`):
    auto        gVisor (Docker+runsc) or microVM (Kata/SWAX_MICROVM_CMD) when you set one up
                -> Docker when you chose an image (SWAX_DOCKER_IMAGE or /sandbox image) -> OS native -> workspace.
                Docker merely running is not enough: the default image has no git, node or project tools.
    gvisor      gVisor user-space kernel (`docker --runtime=runsc` / `runsc`)
    microvm     Hardware-virtualized microVM (Kata Containers, Firecracker, Cloud Hypervisor, Lima, Multipass, WSL2)
    docker      Hardened ephemeral Docker container (--read-only, --cap-drop ALL, --network none)
    bubblewrap  Linux Bubblewrap (`bwrap`) user/mount/network namespace sandbox (alias: `bwrap`)
    mxc         Windows 11 process container from Microsoft: only the project, no Docker (downloaded after a yes, see mxc.py)
    seatbelt    macOS Apple Seatbelt (`sandbox-exec`) SBPL profile (alias: `sandbox-exec`)
    os          Host OS default native sandbox (Seatbelt on macOS, Bubblewrap/Firejail/Unshare on Linux, Win32 Job on Windows)
    workspace   Workspace cwd + scrubbed secret env + process-tree termination
    off         No sandbox wrapping

Binary discovery checks BOTH the user's workspace (`<root>/.agent/bin`, `<root>/bin`, `<root>/tools`, `<root>`)
AND global PC dirs (`~/.swax/bin`, `~/.agent/bin`) AND system `PATH`, reporting exactly where each engine lives.
"""

from __future__ import annotations

import contextvars
import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from swarm import paths as _paths

SandboxMode = Literal["auto", "gvisor", "microvm", "docker", "bubblewrap", "seatbelt", "mxc", "os", "workspace", "off"]
VALID_SANDBOX_MODES = ("auto", "gvisor", "microvm", "docker", "bubblewrap", "seatbelt", "mxc", "os", "workspace", "off")
BY_NAME = {"docker": "docker", "gvisor": "gvisor", "microvm": "microvm", "bubblewrap": "bwrap", "seatbelt": "sandbox-exec", "mxc": "mxc"}   # mode -> its backend
_MODE_ALIASES = {"bwrap": "bubblewrap", "sandbox-exec": "seatbelt", "runsc": "gvisor", "vm": "microvm"}

DEFAULT_DOCKER_IMAGE = os.environ.get("SWAX_DOCKER_IMAGE", "").strip() or "python:3.12-slim"

# Environment variables scrubbed from sandboxed child processes so shells can't exfiltrate keys
_SECRET_ENV_RE = re.compile(
    r"(?i)(?:^|_)(?:API_KEY|ACCESS_KEY|SECRETS?|TOKEN|PASSWD|PASSPHRASE|PASSCODE|PRIVATE_KEY|CREDENTIAL|AUTH|CONNECTION_STRING)(?:$|_)"
    r"|APIKEY|PASSWORD|_(?:KEY|PAT|PASS|PWD)$"                  # OPENAI_KEY, PGPASSWORD, GITHUB_PAT, MYSQL_PWD; not PWD or MAX_TOKENS
)


def os_kind(platform_name: str | None = None) -> Literal["windows", "macos", "linux", "other"]:
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        return "windows"
    if plat == "darwin":
        return "macos"
    if plat.startswith("linux"):
        return "linux"
    return "other"


def _workspace_bin_dirs(workspace_root: Path | None) -> list[Path]:
    if workspace_root is None:
        return []
    r = Path(workspace_root).resolve()
    from swarm.security import trust
    if not trust.trusted(r):
        return []
    return [r / ".agent" / "bin", r / "bin", r / "tools", r]


def _find_binary(
    name: str,
    *,
    workspace_root: Path | None = None,
    which_fn=shutil.which,
    extra_system_paths: tuple[str, ...] = (),
) -> tuple[str | None, str]:
    """Locate a sandbox binary in (1) workspace, (2) ~/.swax/bin, (3) system PATH.

    Returns (resolved_path_or_None, source) where source is 'workspace' | 'home' | 'system' | ''.
    """
    exts = ("", ".exe", ".cmd", ".bat") if os.name == "nt" else ("",)
    from swarm.security.trust import PROGRAMS
    for folder in _workspace_bin_dirs(workspace_root) if name in PROGRAMS else ():      # only what the user was asked about
        if not folder.is_dir():
            continue
        for ext in exts:
            cand = folder / f"{name}{ext}"
            if cand.is_file():
                return str(cand), "workspace"

    for folder in _paths.global_bin_dirs():
        if not folder.is_dir():
            continue
        for ext in exts:
            cand = folder / f"{name}{ext}"
            if cand.is_file():
                return str(cand), "home"

    found = which_fn(name)
    if found:
        return str(found), "system"
    for p in extra_system_paths:
        if Path(p).is_file():
            return p, "system"
    return None, ""


_ORIG_WHICH = shutil.which
_ORIG_SUBPROCESS_RUN = subprocess.run
_DOCKER_CACHE_LOCK = threading.Lock()
_DOCKER_CACHE_TTL = 30.0
_DOCKER_INFO_CACHE: dict[str, tuple[float, tuple[bool, str, set[str], str | None]]] = {}
_BACKENDS_CACHE: dict[tuple[str, str, bool, str, str], tuple[float, dict[str, Any]]] = {}


def reset_docker_cache() -> None:
    """Clear the cached Docker daemon & backend probes (used in tests and after starting Docker)."""
    with _DOCKER_CACHE_LOCK:
        _DOCKER_INFO_CACHE.clear()
        _BACKENDS_CACHE.clear()


def _docker_daemon_info(which_fn=shutil.which, run_fn=subprocess.run,
                        workspace_root: Path | None = None,
                        timeout: float = 3,
                        *,
                        force: bool = False) -> tuple[bool, str, set[str], str | None]:
    """Return (ready, detail, runtimes, docker_exe) for Docker availability + registered OCI runtimes."""
    exe, _ = _find_binary("docker", workspace_root=workspace_root, which_fn=which_fn)
    if not exe:
        return False, "not installed", set(), None
    real_probe = (
        which_fn is _ORIG_WHICH
        and run_fn is _ORIG_SUBPROCESS_RUN
        and shutil.which is _ORIG_WHICH
        and subprocess.run is _ORIG_SUBPROCESS_RUN
    )
    if real_probe and not force:
        with _DOCKER_CACHE_LOCK:
            cached = _DOCKER_INFO_CACHE.get(exe)
        if cached is not None and (time.monotonic() - cached[0]) < _DOCKER_CACHE_TTL:
            ready, detail, rts, c_exe = cached[1]
            return ready, detail, set(rts), c_exe
    try:
        if real_probe:
            # Single `docker info` call gets both ServerVersion and Runtimes (halves Windows Docker Desktop latency)
            r = run_fn([exe, "info", "--format", "{{.ServerVersion}}\n{{json .Runtimes}}"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
            if r.returncode != 0 or not (r.stdout or "").strip():
                result = (False, "installed (daemon not running)", set(), exe)
            else:
                lines = (r.stdout or "").strip().splitlines()
                version = lines[0].strip()
                runtimes: set[str] = set()
                if len(lines) >= 2 and lines[1].strip().startswith("{"):
                    try:
                        parsed = json.loads(lines[1].strip())
                        if isinstance(parsed, dict):
                            runtimes = {str(k).lower() for k in parsed.keys()}
                    except Exception:
                        pass
                result = (True, f"running (v{version})", runtimes, exe)
            with _DOCKER_CACHE_LOCK:
                _DOCKER_INFO_CACHE[exe] = (time.monotonic(), (result[0], result[1], set(result[2]), result[3]))
            return result

        r = run_fn([exe, "info", "--format", "{{.ServerVersion}}"],
                   capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
        if r.returncode != 0 or not (r.stdout or "").strip():
            return False, "installed (daemon not running)", set(), exe
        version = r.stdout.strip()
        runtimes = set()
        try:
            rt = run_fn([exe, "info", "--format", "{{json .Runtimes}}"],
                        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
            if rt.returncode == 0 and (rt.stdout or "").strip().startswith("{"):
                parsed = json.loads(rt.stdout.strip())
                if isinstance(parsed, dict):
                    runtimes = {str(k).lower() for k in parsed.keys()}
        except Exception:
            pass
        return True, f"running (v{version})", runtimes, exe
    except Exception:
        result = (False, "installed (daemon unreachable)", set(), exe)
        if real_probe:
            with _DOCKER_CACHE_LOCK:
                _DOCKER_INFO_CACHE[exe] = (time.monotonic(), (result[0], result[1], set(), exe))
        return result


_ORIG_DOCKER_DAEMON_INFO = _docker_daemon_info


def _detect_microvm(
    kind: str,
    *,
    docker_ready: bool,
    docker_runtimes: set[str],
    workspace_root: Path | None,
    which_fn=shutil.which,
) -> dict[str, Any]:
    """Probe hardware-virtualized microVM engines across workspace, ~/.swax/bin, and system PATH."""
    custom_cmd = os.environ.get("SWAX_MICROVM_CMD", "").strip()
    if custom_cmd:
        return {
            "available": True, "executable": True, "engine": "custom",
            "kind": "microvm", "source": "env", "path": custom_cmd,
            "detail": f"custom template via SWAX_MICROVM_CMD ({custom_cmd[:48]})",
        }

    # 1. Kata Containers via Docker runtime (`--runtime=kata` or `kata-runtime`)
    kata_rt = next((rt for rt in ("kata", "kata-runtime", "kata-qemu", "kata-fc") if rt in docker_runtimes), None)
    if docker_ready and kata_rt:
        return {
            "available": True, "executable": True, "engine": "kata",
            "runtime": kata_rt, "kind": "microvm", "source": "system", "path": f"docker --runtime={kata_rt}",
            "detail": f"Kata Containers microVM via Docker (--runtime={kata_rt})",
        }

    # 2. Lima (`limactl`) microVM (macOS / Linux)
    lima_path, lima_src = _find_binary("limactl", workspace_root=workspace_root, which_fn=which_fn)
    if lima_path:
        inst = os.environ.get("SWAX_LIMA_INSTANCE", "default")
        return {
            "available": True, "executable": True, "engine": "lima",
            "kind": "microvm", "source": lima_src, "path": lima_path,
            "detail": f"Lima microVM ({lima_src}: {lima_path}, instance={inst})",
        }

    # 3. Multipass microVM (Windows / macOS / Linux)
    mp_path, mp_src = _find_binary("multipass", workspace_root=workspace_root, which_fn=which_fn)
    if mp_path:
        inst = os.environ.get("SWAX_MULTIPASS_INSTANCE", "primary")
        return {
            "available": True, "executable": True, "engine": "multipass",
            "kind": "microvm", "source": mp_src, "path": mp_path,
            "detail": f"Multipass microVM ({mp_src}: {mp_path}, instance={inst})",
        }

    # 4. Firecracker / Cloud Hypervisor / Kata binary (detected in workspace or system)
    for bin_name, label in (
        ("firecracker", "Firecracker"),
        ("cloud-hypervisor", "Cloud Hypervisor"),
        ("kata-runtime", "Kata Runtime"),
    ):
        bp, bsrc = _find_binary(bin_name, workspace_root=workspace_root, which_fn=which_fn)
        if bp:
            return {
                "available": True, "executable": False, "engine": bin_name,
                "kind": "microvm", "source": bsrc, "path": bp,
                "detail": f"{label} found ({bsrc}: {bp}) — set SWAX_MICROVM_CMD or Docker kata runtime to execute",
            }

    # 5. Windows WSL2 lightweight Hyper-V utility VM
    if kind == "windows":
        wsl_path, wsl_src = _find_binary("wsl", workspace_root=workspace_root, which_fn=which_fn)
        if wsl_path:
            return {
                "available": True, "executable": True, "engine": "wsl",
                "kind": "microvm", "source": wsl_src, "path": wsl_path,
                "detail": f"WSL2 Hyper-V utility microVM ({wsl_src}: {wsl_path})",
            }

    return {
        "available": False, "executable": False, "engine": "",
        "kind": "microvm", "source": "", "path": "",
        "detail": "not installed (install Kata/Firecracker/Lima/Multipass or set SWAX_MICROVM_CMD)",
    }


@functools.lru_cache(maxsize=8)
def _namespaces_work(*argv: str) -> bool:
    """Being installed is not enough: some systems (containers, hardened kernels, Ubuntu's AppArmor rules) forbid user
    namespaces, and then every command would fail."""
    try:
        return subprocess.run([*argv, "true"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_backends(
    *,
    platform_name: str | None = None,
    workspace_root: str | Path | None = None,
    which_fn=shutil.which,
    run_fn=subprocess.run,
    check_docker: bool = True,
    docker_timeout: float = 3,
    force_docker: bool = False,
) -> dict[str, Any]:
    """Probe workspace, ~/.swax/bin, and host OS for gVisor, microVM, Docker, Bubblewrap, Seatbelt, and native tools."""
    kind = os_kind(platform_name)
    ws_root = Path(workspace_root).resolve() if workspace_root is not None else None
    real_probe = (
        which_fn is _ORIG_WHICH
        and run_fn is _ORIG_SUBPROCESS_RUN
        and shutil.which is _ORIG_WHICH
        and subprocess.run is _ORIG_SUBPROCESS_RUN
        and _docker_daemon_info is _ORIG_DOCKER_DAEMON_INFO
    )
    cache_key = (
        kind,
        str(ws_root) if ws_root is not None else "",
        bool(check_docker),
        os.environ.get("PATH", ""),
        os.environ.get("SWAX_MICROVM_CMD", ""),
    )
    if real_probe and not force_docker:
        with _DOCKER_CACHE_LOCK:
            hit = _BACKENDS_CACHE.get(cache_key)
        if hit is not None and (time.monotonic() - hit[0]) < _DOCKER_CACHE_TTL:
            return {
                **hit[1],
                "backends": {k: dict(v) for k, v in hit[1]["backends"].items()},
            }
    backends: dict[str, dict[str, Any]] = {}

    if check_docker:
        d_kw: dict[str, Any] = {"which_fn": which_fn, "run_fn": run_fn, "workspace_root": ws_root, "timeout": docker_timeout}
        if force_docker and _docker_daemon_info is _ORIG_DOCKER_DAEMON_INFO:
            d_kw["force"] = True
        d_ok, d_detail, d_runtimes, d_exe = _docker_daemon_info(**d_kw)
    else:
        d_ok, d_detail, d_runtimes, d_exe = False, "skipped", set(), None
    backends["docker"] = {
        "available": d_ok, "kind": "container", "detail": d_detail,
        "source": "system" if d_exe else "", "path": d_exe or "",
    }

    # gVisor (`runsc` via Docker runtime OR standalone binary in workspace/system)
    runsc_path, runsc_src = _find_binary("runsc", workspace_root=workspace_root, which_fn=which_fn)
    gvisor_docker = d_ok and ("runsc" in d_runtimes or "gvisor" in d_runtimes)
    gvisor_rt = "runsc" if "runsc" in d_runtimes else ("gvisor" if "gvisor" in d_runtimes else "")
    if gvisor_docker:
        gv_detail = f"Docker --runtime={gvisor_rt}" + (f" ({runsc_src}: {runsc_path})" if runsc_path else "")
        backends["gvisor"] = {
            "available": True, "executable": True, "runtime": gvisor_rt,
            "kind": "user-kernel", "source": runsc_src or "system", "path": runsc_path or f"docker --runtime={gvisor_rt}",
            "detail": gv_detail,
        }
    elif runsc_path:
        backends["gvisor"] = {
            "available": True, "executable": False, "runtime": "",
            "kind": "user-kernel", "source": runsc_src, "path": runsc_path,
            "detail": f"runsc found ({runsc_src}: {runsc_path}); register with Docker (--runtime=runsc) to execute",
        }
    else:
        backends["gvisor"] = {
            "available": False, "executable": False, "runtime": "",
            "kind": "user-kernel", "source": "", "path": "",
            "detail": "not installed (install gVisor `runsc` + Docker runtime)" if d_ok or not d_exe or not check_docker
            else "it may be in Docker, which is off: /docker start",
        }

    # microVM (Kata / Firecracker / Cloud Hypervisor / Lima / Multipass / WSL2 / SWAX_MICROVM_CMD)
    backends["microvm"] = _detect_microvm(
        kind, docker_ready=d_ok, docker_runtimes=d_runtimes,
        workspace_root=ws_root, which_fn=which_fn,
    )

    # Apple Seatbelt (`sandbox-exec`) — always probed so users can inspect/select `seatbelt` explicitly
    sb_extra = ("/usr/bin/sandbox-exec",) if kind == "macos" else ()
    sb_path, sb_src = _find_binary("sandbox-exec", workspace_root=ws_root, which_fn=which_fn,
                                   extra_system_paths=sb_extra)
    backends["sandbox-exec"] = {
        "available": bool(sb_path), "kind": "os-native",
        "source": sb_src, "path": sb_path or "",
        "detail": f"{sb_src}: {sb_path}" if sb_path else ("not found" if kind == "macos" else "macOS only"),
    }

    # Linux Bubblewrap (`bwrap`) — always probed (including workspace `<root>/bin/bwrap`!)
    bw_path, bw_src = _find_binary("bwrap", workspace_root=ws_root, which_fn=which_fn)
    backends["bwrap"] = {
        "available": bool(bw_path), "kind": "os-native",
        "source": bw_src, "path": bw_path or "",
        "detail": f"{bw_src}: {bw_path}" if bw_path else ("not installed" if kind == "linux" else "Linux only"),
    }
    real_linux = sys.platform.startswith("linux") and kind == "linux" and which_fn is shutil.which
    if real_linux and bw_path and not _namespaces_work(bw_path, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net", "--"):
        backends["bwrap"].update(available=False, detail=f"{bw_path} is installed, but this system does not let it work")
        bw_path = None

    if kind == "macos":
        native_default = "sandbox-exec" if sb_path else "workspace"
    elif kind == "linux":
        fj_path, fj_src = _find_binary("firejail", workspace_root=ws_root, which_fn=which_fn)
        un_path, un_src = _find_binary("unshare", workspace_root=ws_root, which_fn=which_fn)
        backends["firejail"] = {
            "available": bool(fj_path), "kind": "os-native",
            "source": fj_src, "path": fj_path or "", "detail": fj_path or "not installed",
        }
        backends["unshare"] = {
            "available": bool(un_path), "kind": "os-native",
            "source": un_src, "path": un_path or "", "detail": un_path or "not installed",
        }
        if real_linux and un_path and not _namespaces_work(un_path, "--user", "--map-root-user", "--net", "--"):
            backends["unshare"].update(available=False, detail=f"{un_path} is installed, but this system does not let it work")
            un_path = None
        native_default = "bwrap" if bw_path else ("firejail" if fj_path else ("unshare" if un_path else "workspace"))
    elif kind == "windows":
        wsb_path, wsb_src = _find_binary("WindowsSandbox", workspace_root=ws_root, which_fn=which_fn)
        wsl_path, wsl_src = _find_binary("wsl", workspace_root=ws_root, which_fn=which_fn)
        backends["win-job"] = {
            "available": True, "kind": "os-native", "source": "system", "path": "kernel32.dll",
            "detail": "Win32 Job Object tree isolation + env scrubbing",
        }
        backends["windows-sandbox"] = {
            "available": bool(wsb_path), "kind": "os-vm",
            "source": wsb_src, "path": wsb_path or "", "detail": wsb_path or "not enabled",
        }
        backends["wsl"] = {
            "available": bool(wsl_path), "kind": "os-vm",
            "source": wsl_src, "path": wsl_path or "", "detail": wsl_path or "not installed",
        }
        from swarm.security import mxc
        ok, detail = mxc.state()
        backends["mxc"] = {"available": ok, "kind": "os-native", "source": "home" if ok else "", "path": detail if ok else "", "detail": detail}
        native_default = "win-job"
    else:
        native_default = "workspace"

    backends["workspace"] = {
        "available": True, "kind": "fallback", "source": "built-in", "path": "",
        "detail": "workspace cwd + scrubbed env + process tree kill",
    }
    result = {
        "os": kind,
        "workspace_root": str(ws_root) if ws_root is not None else "",
        "backends": backends,
        "native_default": native_default,
        "docker_ready": d_ok,
        "gvisor_ready": bool(backends["gvisor"].get("executable")),
        "microvm_auto_ready": bool(
            backends["microvm"].get("executable")
            and backends["microvm"].get("engine") in ("kata", "custom")
        ),
    }
    if real_probe:
        with _DOCKER_CACHE_LOCK:
            _BACKENDS_CACHE[cache_key] = (
                time.monotonic(),
                {**result, "backends": {k: dict(v) for k, v in backends.items()}},
            )
    return result


def scrub_env(env: dict[str, str] | None = None, *, extra_allow: set[str] | None = None) -> dict[str, str]:
    """Return a copy of env with secret/API-key variables removed from child shells."""
    src = dict(os.environ if env is None else env)
    allow = extra_allow or set()
    return {k: v for k, v in src.items() if k in allow or not _SECRET_ENV_RE.search(k)}


def _seatbelt_profile(root: Path, allow_network: bool) -> str:
    """macOS sandbox-exec SBPL profile: read system, read/write workspace + /tmp, control network."""
    def quoted(path) -> str:
        return str(Path(path).resolve()).replace("\\", "\\\\").replace('"', '\\"')
    esc, temp = quoted(root), quoted(tempfile.gettempdir())     # a Mac's temp folder is /var/folders/..., not /tmp
    net_rule = "(allow network*)" if allow_network else "(deny network*)"
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(allow process*)\n"
        "(allow sysctl-read)\n"
        "(allow file-read*)\n"
        f'(allow file-write* (subpath "{esc}") (subpath "/tmp") (subpath "/private/tmp") (subpath "{temp}") (subpath "/dev/null"))\n'
        f"{net_rule}\n"
    )


def no_nul_file(command: str) -> str:
    """`2>nul` is cmd.exe. In bash it makes a real file named nul, which Windows can't copy, open or delete normally."""
    if "<<" in command or "nul" not in command.lower():
        return command
    return re.sub(r"""("(?:\\.|[^"\\])*"|'[^']*')|(>>?\s*)nul\b(?![./\\:-])""",
                  lambda m: m[1] or m[2] + "/dev/null", command, flags=re.IGNORECASE)


# mxc: what the user allowed for the one command that runs now: "net", "outside" or ""
extra_reach: contextvars.ContextVar[str] = contextvars.ContextVar("extra_reach", default="")


class SandboxUnavailable(RuntimeError):
    """The isolation the user chose by name can't be used, so nothing may run."""


def _mount(root: Any) -> list[str]:
    """The project at /workspace. `-v` cuts at every colon, and a folder on Linux may have one in its name."""
    if ":" not in str(root)[2:]:
        return ["-v", f"{root}:/workspace:rw"]
    fields = ("type=bind", f"source={root}", "target=/workspace")
    return ["--mount", ",".join('"' + f.replace('"', '""') + '"' for f in fields)]


@dataclass
class PreparedCommand:
    """How subprocess.Popen should launch a sandboxed command."""
    args: Any
    shell: bool
    cwd: Path
    env: dict[str, str] | None
    backend: str
    holds: Any = None                           # mxc: keep it as long as the command runs


@dataclass
class Sandbox:
    """Active execution sandbox for one Workspace/session."""

    mode: SandboxMode = "auto"
    allow_network: bool = False
    docker_image: str = DEFAULT_DOCKER_IMAGE
    image_chosen: bool = field(default_factory=lambda: bool(os.environ.get("SWAX_DOCKER_IMAGE")))
    platform_name: str | None = None
    workspace_root: Path | None = None
    lazy: bool = False
    _probe: dict[str, Any] = field(default_factory=dict, repr=False)
    _docker_checked: bool = field(default=False, repr=False)
    docker_refused: bool = False                 # the user said no to starting Docker
    docker_lock: Any = field(default=None, repr=False)
    folders: dict[str, bool] = field(default_factory=dict)      # mxc: what the user allowed besides the project, {path: may it be changed?}
    may: set[str] = field(default_factory=set)   # mxc: "net" and "outside", when the user said yes for the whole chat

    def __post_init__(self) -> None:
        m = _MODE_ALIASES.get(str(self.mode).strip().lower(), str(self.mode).strip().lower())
        if m not in VALID_SANDBOX_MODES:
            raise ValueError(f"there is no sandbox {self.mode!r}. It is one of: {', '.join(VALID_SANDBOX_MODES)}")
        self.mode = m  # type: ignore[assignment]
        if not self._probe:
            if self.lazy and self.mode in ("auto", "os", "workspace", "off", "bubblewrap", "seatbelt"):
                kind = os_kind(self.platform_name)
                native_default = "win-job" if kind == "windows" else "workspace"
                self._probe = {
                    "os": kind,
                    "workspace_root": str(self.workspace_root) if self.workspace_root is not None else "",
                    "backends": {"docker": {"available": False, "kind": "container", "detail": "skipped"}},
                    "native_default": native_default,
                    "docker_ready": False,
                    "gvisor_ready": False,
                    "microvm_auto_ready": False,
                }
            else:
                self.refresh(check_docker=True)
        else:
            self._docker_checked = True

    def refresh(self, *, which_fn=shutil.which, run_fn=subprocess.run, check_docker: bool = True, force: bool = False) -> dict[str, Any]:
        self._probe = detect_backends(
            platform_name=self.platform_name, workspace_root=self.workspace_root,
            which_fn=which_fn, run_fn=run_fn, check_docker=check_docker,
            # a busy Docker answers slowly: wait for it when the user asked for a container
            docker_timeout=20 if self.image_chosen or self.mode in ("docker", "gvisor", "microvm") else 3,
            force_docker=force,
        )
        if check_docker:
            self._docker_checked = True
        return self._probe

    def _ensure_docker_probed(self) -> None:
        if not self._docker_checked and self.mode in ("auto", "os", "docker", "gvisor", "microvm"):
            self.refresh(check_docker=self.mode != "os")
        elif self.mode == "auto" and self.image_chosen and not self.docker_ready and self.docker_installed:
            self.refresh()                      # the commands run in the image whenever Docker runs: it may by now

    def _look_everywhere(self) -> None:
        """A person asks what there is: look at every backend, Docker too, whatever the mode."""
        if not self._docker_checked:
            self.refresh()

    @property
    def docker_ready(self) -> bool:
        return bool(self._probe.get("docker_ready"))

    @property
    def docker_installed(self) -> bool:
        return bool(self._probe.get("backends", {}).get("docker", {}).get("path"))

    @property
    def os(self) -> str:
        return self._probe["os"]

    @property
    def active_backend(self) -> str:
        """Resolve which concrete backend will wrap commands for the current mode."""
        b = self._probe.get("backends", {})
        if self.mode == "off":
            return "off"
        if self.mode == "workspace":
            return "workspace"
        if self.mode == "gvisor":
            return "gvisor" if b.get("gvisor", {}).get("executable") else self._probe["native_default"]
        if self.mode == "microvm":
            return "microvm" if b.get("microvm", {}).get("executable") else self._probe["native_default"]
        if self.mode == "docker":
            return "docker" if self._probe.get("docker_ready") else self._probe["native_default"]
        if self.mode == "bubblewrap":
            return "bwrap" if b.get("bwrap", {}).get("available") else self._probe["native_default"]
        if self.mode == "seatbelt":
            return "sandbox-exec" if b.get("sandbox-exec", {}).get("available") else self._probe["native_default"]
        if self.mode == "mxc":
            return "mxc" if b.get("mxc", {}).get("available") else self._probe["native_default"]
        if self.mode == "os":
            return self._probe["native_default"]
        # mode == "auto": a container only when the user set it up for their project
        if self._probe.get("gvisor_ready"):
            return "gvisor"
        if self._probe.get("microvm_auto_ready"):
            return "microvm"
        if self.image_chosen and self._probe.get("docker_ready"):
            return "docker"
        return self._probe["native_default"]

    @property
    def missing(self) -> str:
        """Why the sandbox that was chosen by name is not there, "" if it is. Commands are not run then."""
        wanted = BY_NAME.get(self.mode)
        if wanted is None or self.active_backend == wanted:
            return ""
        return str(self._probe["backends"].get(wanted, {}).get("detail") or "not available")

    def _require_chosen_backend(self) -> None:
        """A sandbox chosen by name is a promise: never run the command somewhere less isolated instead."""
        wanted = BY_NAME.get(self.mode)
        if wanted is None or self.active_backend == wanted:
            return
        self.refresh(force=True)                # it may have been started since
        if self.active_backend != wanted:
            why = self._probe["backends"].get(wanted, {}).get("detail", "not available")
            raise SandboxUnavailable(f"the {self.mode} sandbox is not available ({why}), so the command was not run. "
                                     + ("Ask the user to run /sandbox mxc, which downloads it, or /sandbox auto." if self.mode == "mxc" else
                                        "Ask the user to start it (for Docker: /docker start), or to choose another with /sandbox auto."))

    @property
    def in_container(self) -> bool:
        """Do commands see the programs of a container image instead of this PC's?"""
        active = self.active_backend
        return active in ("docker", "gvisor") or (
            active == "microvm" and self._probe["backends"].get("microvm", {}).get("engine") == "kata")

    @property
    def network(self) -> str:
        """"allowed" | "blocked" | "not blocked": the last when this backend has no way to block it."""
        if self.allow_network:
            return "allowed"
        if self.in_container or self.active_backend in ("bwrap", "sandbox-exec", "firejail", "unshare", "mxc"):
            return "blocked"
        return "not blocked"

    def set_mode(self, mode: str) -> str:
        raw = mode.strip().lower()
        m = _MODE_ALIASES.get(raw, raw)
        if m not in VALID_SANDBOX_MODES:
            raise ValueError(f"Sandbox mode must be one of: {', '.join(VALID_SANDBOX_MODES)}")
        b = self._probe.get("backends", {})
        if m == "gvisor" and not b.get("gvisor", {}).get("executable"):
            self.refresh(force=True)            # what was seen up to 30 seconds ago says nothing about now
            b = self._probe["backends"]
            if not b.get("gvisor", {}).get("executable"):
                detail = b.get("gvisor", {}).get("detail", "unavailable")
                raise RuntimeError(f"gVisor sandbox unavailable ({detail}).")
        elif m == "microvm" and not b.get("microvm", {}).get("executable"):
            self.refresh(force=True)
            b = self._probe["backends"]
            if not b.get("microvm", {}).get("executable"):
                detail = b.get("microvm", {}).get("detail", "unavailable")
                raise RuntimeError(f"microVM sandbox unavailable ({detail}).")
        elif m == "docker" and not self._probe.get("docker_ready"):
            self.refresh(force=True)
            if not self._probe.get("docker_ready"):
                detail = self._probe["backends"]["docker"]["detail"]
                raise RuntimeError(f"Docker sandbox unavailable ({detail}). Start it with /docker start, or use /sandbox os.")
        elif m == "bubblewrap" and not b.get("bwrap", {}).get("available"):
            self.refresh(force=True)
            b = self._probe["backends"]
            if not b.get("bwrap", {}).get("available"):
                detail = b.get("bwrap", {}).get("detail", "unavailable")
                raise RuntimeError(f"Bubblewrap (bwrap) unavailable ({detail}).")
        elif m == "seatbelt" and not b.get("sandbox-exec", {}).get("available"):
            self.refresh(force=True)
            b = self._probe["backends"]
            if not b.get("sandbox-exec", {}).get("available"):
                detail = b.get("sandbox-exec", {}).get("detail", "unavailable")
                raise RuntimeError(f"Apple Seatbelt (sandbox-exec) unavailable ({detail}).")
        elif m == "mxc" and not b.get("mxc", {}).get("available"):
            self.refresh(force=True)
            if not (info := self._probe["backends"].get("mxc", {})).get("available"):
                raise RuntimeError(f"The Windows sandbox (mxc) is unavailable ({info.get('detail', 'it is for Windows 11 only')}).")
        elif m == "os" and not self._docker_checked:
            self.refresh(check_docker=False)
        self.mode = m  # type: ignore[assignment]
        self.docker_refused = False
        return self.active_backend

    def describe(self) -> dict[str, Any]:
        self._look_everywhere()
        return {
            "os": self.os,
            "mode": self.mode,
            "active": self.active_backend,
            "allow_network": self.allow_network,
            "network": self.network,
            "docker_image": self.docker_image,
            "workspace_root": self._probe.get("workspace_root", ""),
            "backends": self._probe["backends"],
        }

    def view(self, root: Path | str, *, look: bool = False) -> dict[str, Any]:
        """Where commands run, for a person. `look`: ask Docker again now."""
        from swarm import machine
        from swarm.security import mxc

        self.refresh(force=True) if look else self._look_everywhere()
        docker = self._probe["backends"].get("docker", {})
        image, why = machine.suggest_image(root)
        possible = self.os == "windows" and not mxc.supported()
        return {
            "mode": self.mode, "active": self.active_backend, "container": self.in_container, "wants_docker": self.mode == "docker" or self.in_container,
            "network": self.network, "allow_network": self.allow_network, "image": self.docker_image, "suggested": image, "why": why,
            "docker": {"installed": self.docker_installed, "ready": self.docker_ready, "detail": str(docker.get("detail", ""))},
            "mxc": {"ready": possible and mxc.find() is not None, "possible": possible, "megabytes": mxc.SIZE // 1_000_000, **mxc.progress()},
        }

    def choose(self, where: str, root: Path | str) -> None:
        """"docker", "mxc" or "auto", chosen in a menu. Docker may be off: the first command then asks to start it, and never runs outside of it."""
        if where not in ("docker", "auto", "mxc"):
            raise ValueError("choose docker, mxc or auto")
        if where == "mxc":
            self.use_mxc()
            return
        if where == "docker":
            from swarm import machine
            self._look_everywhere()
            if not self.docker_installed:
                raise ValueError("Docker is not installed on this computer.")
            if not self.image_chosen and (image := machine.suggest_image(root)[0]):
                self.docker_image, self.image_chosen = image, True
            self.mode = "docker"
        else:
            self.mode, self.image_chosen = "auto", False
        self.docker_refused = False

    def use_mxc(self) -> bool:
        """Switch to the Windows sandbox. False: it is being downloaded now, and is switched on when it is there, unless the user
        chose something else meanwhile. Only after the user has read what is downloaded (`mxc.ABOUT`)."""
        from swarm.security import mxc
        if why := mxc.supported():
            raise ValueError(f"The Windows sandbox can't be used on this computer: {why}.")
        if mxc.find() is not None:
            self.set_mode("mxc")
            return True
        before = self.mode

        def ready() -> None:
            if self.mode == before:
                self.set_mode("mxc")
        mxc.start_install(ready)
        return False

    def _docker_container_args(
        self, command: str, resolved_root: Path, *, kind: Literal["bash", "powershell"],
        runtime: str | None = None, ports: tuple[int, ...] = (),
    ) -> list[str]:
        from swarm.machine import valid_image
        if not valid_image(self.docker_image):                  # it stands where Docker reads options too
            raise SandboxUnavailable(f"{self.docker_image!r} is not the name of a container image, so the command was not run. "
                                     "Ask the user to choose one, e.g. /sandbox image node:22.")
        # the name lets us stop the container itself: killing `docker run` leaves it going
        docker_info = self._probe.get("backends", {}).get("docker", {})
        docker_exe = docker_info.get("path") if docker_info.get("source") in ("workspace", "home") else "docker"
        docker_args = [docker_exe, "run", "--rm", "-i", "--name", f"swax-{uuid.uuid4().hex[:12]}"]
        if runtime:
            docker_args.extend(["--runtime", runtime])
        docker_args.extend([
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "128",
            "--memory", "1g",
            *_mount(resolved_root),
            "-w", "/workspace",
        ])
        if not self.allow_network:
            docker_args.extend(["--network", "none"])
        else:                                   # a server in the container, for this computer only
            for port in ports:
                docker_args.extend(["-p", f"127.0.0.1:{port}:{port}"])
        docker_args.append(self.docker_image)
        if kind == "powershell":
            docker_args.extend(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command])
        else:
            docker_args.extend(["sh", "-c", command])
        return docker_args

    def prepare(self, command: str, root: Path, *, kind: Literal["bash", "powershell"] = "bash",
                ps_exe: str | None = None, ports: tuple[int, ...] = (), server: bool = False,
                argv: list[str] | None = None, extra_env: dict[str, str] | None = None) -> PreparedCommand:
        """Wrap a shell command for the active sandbox backend. `ports`: of a server that this computer should reach.

        Only for mxc: `server`, it may be one and names no port; `argv`, a program and its arguments instead of `command`; `extra_env`."""
        self._ensure_docker_probed()
        self._require_chosen_backend()
        backend = self.active_backend
        resolved_root = Path(root).resolve()

        if backend == "off":
            if kind == "powershell":
                return PreparedCommand(args=self._ps_argv(command, ps_exe), shell=False,
                                       cwd=resolved_root, env=None, backend="off")
            return PreparedCommand(args=command, shell=True, cwd=resolved_root, env=None, backend="off")

        clean_env = scrub_env()
        backends = self._probe.get("backends", {})

        if backend == "mxc" and extra_reach.get() == "outside":      # the user said yes to this one command
            backend = "win-job"
        if backend == "mxc":
            return self._prepare_mxc(command, resolved_root, {**clean_env, **(extra_env or {})}, kind, ps_exe, bool(ports) or server, argv)

        if backend == "gvisor":
            rt = backends.get("gvisor", {}).get("runtime") or "runsc"
            args = self._docker_container_args(command, resolved_root, kind=kind, runtime=rt, ports=ports)
            return PreparedCommand(args=args, shell=False, cwd=resolved_root, env=clean_env, backend="gvisor")

        if backend == "microvm":
            mv = backends.get("microvm", {})
            engine = mv.get("engine", "")
            if engine == "kata":
                rt = mv.get("runtime") or "kata"
                args = self._docker_container_args(command, resolved_root, kind=kind, runtime=rt, ports=ports)
                return PreparedCommand(args=args, shell=False, cwd=resolved_root, env=clean_env, backend="microvm")
            if engine == "custom":
                tmpl = mv.get("path", "")
                fill = {"{root}": str(resolved_root), "{cmd}": command}         # after the split: the command stays one word
                args = [re.sub(r"\{root\}|\{cmd\}", lambda m: fill[m[0]], word) for word in shlex.split(tmpl)]
                return PreparedCommand(args=args, shell=False,
                                       cwd=resolved_root, env=clean_env, backend="microvm")
            if engine == "lima":
                exe = mv["path"] if mv.get("source") in ("workspace", "home") else "limactl"
                inst = os.environ.get("SWAX_LIMA_INSTANCE", "default")
                inner = ["pwsh", "-NoProfile", "-Command", command] if kind == "powershell" else ["sh", "-c", no_nul_file(command)]
                return PreparedCommand(
                    args=[exe, "shell", "--workdir", str(resolved_root), inst, "--", *inner],
                    shell=False, cwd=resolved_root, env=clean_env, backend="microvm",
                )
            if engine == "multipass":
                exe = mv["path"] if mv.get("source") in ("workspace", "home") else "multipass"
                inst = os.environ.get("SWAX_MULTIPASS_INSTANCE", "primary")
                inner = ["pwsh", "-NoProfile", "-Command", command] if kind == "powershell" else ["sh", "-c", no_nul_file(command)]
                return PreparedCommand(
                    args=[exe, "exec", inst, "--", *inner],
                    shell=False, cwd=resolved_root, env=clean_env, backend="microvm",
                )
            if engine == "wsl":
                exe = mv["path"] if mv.get("source") in ("workspace", "home") else "wsl"
                inner = ["pwsh", "-NoProfile", "-Command", command] if kind == "powershell" else ["sh", "-c", no_nul_file(command)]
                return PreparedCommand(
                    args=[exe, "--cd", str(resolved_root), "--", *inner],
                    shell=False, cwd=resolved_root, env=clean_env, backend="microvm",
                )

        if backend == "docker":
            args = self._docker_container_args(command, resolved_root, kind=kind, runtime=None, ports=ports)
            return PreparedCommand(args=args, shell=False, cwd=resolved_root, env=clean_env, backend="docker")

        if backend == "sandbox-exec":
            sb_info = backends.get("sandbox-exec", {})
            exe = sb_info["path"] if sb_info.get("source") in ("workspace", "home") else "sandbox-exec"
            profile = _seatbelt_profile(resolved_root, self.allow_network)
            inner = self._ps_argv(command, ps_exe) if kind == "powershell" else ["/bin/sh", "-c", command]
            return PreparedCommand(args=[exe, "-p", profile, *inner], shell=False,
                                   cwd=resolved_root, env=clean_env, backend="sandbox-exec")

        if backend == "bwrap":
            bw_info = backends.get("bwrap", {})
            exe = bw_info["path"] if bw_info.get("source") in ("workspace", "home") else "bwrap"
            bwrap_args = [
                exe,
                "--ro-bind", "/", "/",
                "--tmpfs", "/tmp",
                "--dev", "/dev",
                "--proc", "/proc",
                "--bind", str(resolved_root), str(resolved_root),       # after /tmp: the project may be in there
                "--chdir", str(resolved_root),
                "--die-with-parent",
                "--new-session",
            ]
            if not self.allow_network:
                bwrap_args.append("--unshare-net")
            inner = self._ps_argv(command, ps_exe) if kind == "powershell" else ["/bin/sh", "-c", command]
            return PreparedCommand(args=[*bwrap_args, "--", *inner], shell=False,
                                   cwd=resolved_root, env=clean_env, backend="bwrap")

        if backend == "firejail":
            fj_args = ["firejail", "--quiet", "--noprofile", f"--whitelist={resolved_root}"]
            if not self.allow_network:
                fj_args.append("--net=none")
            inner = self._ps_argv(command, ps_exe) if kind == "powershell" else ["/bin/sh", "-c", command]
            return PreparedCommand(args=[*fj_args, "--", *inner], shell=False,
                                   cwd=resolved_root, env=clean_env, backend="firejail")

        if backend == "unshare":
            u_args = ["unshare", "--user", "--map-root-user"]
            if not self.allow_network:
                u_args.append("--net")
            inner = self._ps_argv(command, ps_exe) if kind == "powershell" else ["/bin/sh", "-c", command]
            return PreparedCommand(args=[*u_args, "--", *inner], shell=False,
                                   cwd=resolved_root, env=clean_env, backend="unshare")

        # win-job or workspace fallback: run directly in workspace root with scrubbed env
        # (local.py attaches a Win32 Job Object on Windows for kernel-level tree termination)
        if kind == "powershell":
            return PreparedCommand(args=self._ps_argv(command, ps_exe), shell=False,
                                   cwd=resolved_root, env=clean_env, backend=backend)
        return PreparedCommand(args=command, shell=True, cwd=resolved_root, env=clean_env, backend=backend)

    def _prepare_mxc(self, command: str, root: Path, env: dict[str, str], kind: str, ps_exe: str | None, server: bool,
                     argv: list[str] | None) -> PreparedCommand:
        from swarm.security import mxc
        exe = mxc.find()
        if exe is None:
            raise SandboxUnavailable("the program of the Windows sandbox is gone or was changed, so the command was not run. Ask the user to run /sandbox mxc.")
        if argv is not None:
            argv = [shutil.which(argv[0]) or argv[0], *argv[1:]]
            line = subprocess.list2cmdline(argv)
            line = mxc.command_line(line) if argv[0].lower().endswith((".cmd", ".bat")) else line
        elif kind == "powershell":
            line = subprocess.list2cmdline(self._ps_argv(command, ps_exe))
        else:
            line = mxc.command_line(command)
        try:
            config = mxc.policy(line, root, env, network=self.allow_network or extra_reach.get() == "net", server=server, folders=self.folders)
            args, env = mxc.launch(exe, config, env)
        except mxc.MxcError as exc:
            raise SandboxUnavailable(f"{exc}, so the command was not run.") from None
        return PreparedCommand(args=args, shell=False, cwd=root, env=env, backend="mxc", holds=mxc.Hold([p for p in mxc.git_places(root) if p.name != "config"]))

    @staticmethod
    def _ps_argv(script: str, ps_exe: str | None) -> list[str]:
        exe = ps_exe or shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        wrapped = (
            "$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$ErrorActionPreference = 'Continue'; "
            + script
        )
        return [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", wrapped]
