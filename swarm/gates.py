"""Mandatory Project Verification Gates (`.agent/gates.json` & `/gates`).

Guarantees that before swax declares a code-editing turn "Done", every required project
quality check (`lint`, `typecheck`, `tests`, `build`, or custom command) actually passes.

Security invariants:
  - Project `.agent/gates.json` NEVER runs in an untrusted workspace (`swarm.security.trust`).
  - `.agent/gates.json` and `~/.swax/gates.json` are protected from agent self-modification
    (even in `yolo` mode), so the model cannot disable or weaken gates.
  - Gate commands run through the active `Sandbox` (scrubbed secret env, process-tree kill)
    and captured output redacts secrets before entering model context.
  - Hard retry ceiling (`max_retries <= 5`) prevents infinite self-fix loops.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from fnmatch import fnmatch
from functools import lru_cache
from pathlib import Path
from typing import Callable, Any

from swarm import paths as _paths
from swarm.security import trust as _trust

MAX_RETRIES_HARD_CAP = 5
MAX_OUTPUT_CHARS = 3_000
DEFAULT_GATE_TIMEOUT = 120

_SECRET_OUT_RE = re.compile(
    r"(?i)(?:\b(?:sk-[A-Za-z0-9_-]{12,}|pk_[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,}|"
    r"ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|"
    r"xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[0-9A-Z]{16})\b"
    r"|(?:api[_-]?key|secret|token|password|passwd|bearer)\s*[:=]\s*\S{6,}"
    r"|\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"
    r"|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"
    r"|https?://[^/\s:@]+:[^/\s@]+@)"
)


_GATES_LOCK = threading.RLock()

# colours, cursor moves and window titles of a terminal, and the other characters nobody can see
_TERMINAL_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(text: str) -> str:
    """The output of a gate goes to the model: no keys and no passwords in it."""
    from swarm.context.learned_memory import _redact_text
    from swarm.security.guardrails import DLPScanner
    return DLPScanner.redact(_redact_text(_SECRET_OUT_RE.sub("<redacted>", _TERMINAL_RE.sub("", text))))[0]


def _yes(value: Any) -> bool:
    """"false", "no" and "0", written as words by hand, mean no."""
    return value.strip().lower() not in ("", "0", "false", "no", "off") if isinstance(value, str) else bool(value)


def _isolated_in_unit_test() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"))


def project_gates_path(root: str | Path) -> Path:
    return Path(root).resolve() / ".agent" / "gates.json"


def global_gates_path() -> Path:
    return _paths.swax_home() / "gates.json"


def _split_globs(text: str) -> list[str]:
    """"*.py, *.{js,ts}" -> both of them: a comma inside { } belongs to the glob."""
    return [p.strip() for p in re.split(r",(?![^{}]*\})", text) if p.strip()]


def _without_braces(glob: str) -> list[str]:
    """`*.{js,ts}` -> `*.js` and `*.ts`, at most 100 of them."""
    todo, done = [glob], []
    while todo and len(todo) + len(done) < 100:
        one = todo.pop()
        m = re.search(r"\{([^{}]*,[^{}]*)\}", one)
        if m is None:
            done.append(one)
        else:
            todo += [one[:m.start()] + part + one[m.end():] for part in m.group(1).split(",")]
    return done + todo


@lru_cache(maxsize=256)
def _glob_parts(glob: str) -> tuple[tuple[str, ...], ...]:
    """What people mean by a glob, folder by folder: `*` stays in its folder, `**` is any number of folders, a folder means all
    in it. Without a `/` it is the name of a file (or of a folder) anywhere."""
    found = []
    for one in _without_braces(glob.strip().replace("\\", "/")):
        while one.startswith("./"):
            one = one[2:]
        folder, one = one.endswith("/"), one.strip("/")
        if not one:
            continue
        parts = ["**"] if "/" not in one else []
        for part in one.split("/"):
            parts += ["**", "*" + part.lstrip("*")] if part.startswith("**") and part.strip("*") else ["**"] if part == "**" else [part]
        plain = not any(c in one for c in "*?[")
        if not folder:
            found.append(tuple(parts))
        if folder or plain or parts[-1] == "**":
            found.append((*parts, "**", "*"))
    return tuple(found)


def _fits(parts: tuple[str, ...], names: list[str]) -> bool:
    """Every part of the glob on every folder of the path, each pair looked at once: no glob can make it slow."""
    here = {0}                                  # how many parts are used up so far
    for name in [*names, None]:
        for i in range(len(parts)):             # "**" may also be no folder at all
            if i in here and parts[i] == "**":
                here.add(i + 1)
        if name is None:
            break
        here = {i if parts[i] == "**" else i + 1 for i in here if i < len(parts) and (parts[i] == "**" or fnmatch(name, parts[i]))}
    return len(parts) in here


@dataclass(frozen=True)
class GateSpec:
    name: str
    command: str
    globs: tuple[str, ...] = ()         # empty -> runs on any file edit
    timeout: int = DEFAULT_GATE_TIMEOUT
    required: bool = True
    enabled: bool = True
    source: str = "project"             # "project" | "global"

    def matches_files(self, edited_files: list[str]) -> bool:
        if not self.enabled:
            return False
        if not self.globs:
            return True
        files = [[n for n in raw.replace("\\", "/").split("/") if n not in ("", ".")] for raw in edited_files]
        return any(_fits(parts, names) for pat in self.globs for parts in _glob_parts(pat) for names in files)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "globs": list(self.globs),
            "timeout": self.timeout,
            "required": self.required,
            "enabled": self.enabled,
        }


@dataclass
class GateConfig:
    enabled: bool = True
    max_retries: int = 2
    gates: list[GateSpec] = field(default_factory=list)
    untrusted_skipped: bool = False
    load_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "max_retries": self.max_retries,
            "gates": [g.to_dict() for g in self.gates],
        }


@dataclass(frozen=True)
class GateResult:
    name: str
    command: str
    ok: bool
    exit_code: int
    seconds: float
    output: str
    required: bool = True
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "seconds": round(self.seconds, 2),
            "output": self.output,
            "required": self.required,
            "timed_out": self.timed_out,
        }


def _parse_gate_list(raw: Any, *, source: str) -> tuple[list[GateSpec], list[str]]:
    """The gates that can run, and what is wrong with the others."""
    if not isinstance(raw, list):
        return [], ['"gates" must be a list']
    wrong: list[str] = []
    out: list[GateSpec] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        nr = f"gate {idx + 1}"
        if not isinstance(item, dict):
            wrong.append(f'{nr} is not written as {{"name": …, "command": …}}')
            continue
        name = _gate_name(str(item.get("name") or f"gate-{idx + 1}"))
        cmd = item.get("command")
        cmd = cmd.strip() if isinstance(cmd, str) else ""
        problem = ("has a name without letters or digits" if not name else "has no command" if not cmd
                   else f"has the same name as another one ({name})" if name.lower() in seen else "")
        if problem:
            wrong.append(f"{nr} {problem}")
            continue
        seen.add(name.lower())
        raw_globs = item.get("globs") or []
        if isinstance(raw_globs, str) and any(c in raw_globs for c in "*?[./"):
            raw_globs = _split_globs(raw_globs)
        if not isinstance(raw_globs, list):         # better once too often than never
            wrong.append(f'{nr} has "globs" that are no list, so it runs after every edit')
            raw_globs = []
        globs = tuple(str(g).strip() for g in raw_globs if str(g).strip())
        try:
            timeout = max(5, min(600, int(item.get("timeout", DEFAULT_GATE_TIMEOUT))))
        except (TypeError, ValueError):
            timeout = DEFAULT_GATE_TIMEOUT
        out.append(GateSpec(
            name=name,
            command=cmd,
            globs=globs,
            timeout=timeout,
            required=_yes(item.get("required", True)),
            enabled=_yes(item.get("enabled", True)),
            source=source,
        ))
    return out, wrong


def _read_config_file(path: Path, *, source: str) -> tuple[bool | None, int | None, list[GateSpec], str]:
    if not path.is_file():
        return None, None, [], ""
    label = "~/.swax/gates.json" if source == "global" else ".agent/gates.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return None, None, [], f"{label}: expected a JSON object"
        enabled = None if data.get("enabled") is None else _yes(data["enabled"])
        max_r = None
        if "max_retries" in data:
            try:
                max_r = max(0, min(MAX_RETRIES_HARD_CAP, int(data["max_retries"])))
            except (TypeError, ValueError):
                max_r = None
        gates, wrong = _parse_gate_list(data["gates"], source=source) if "gates" in data else ([], [])
        return enabled, max_r, gates, f"{label}: {', '.join(wrong)}" if wrong else ""
    except Exception as exc:
        return None, None, [], f"{label}: {exc}"


def _to_change(path: Path, *, source: str) -> tuple[bool | None, int | None, list[GateSpec]]:
    """What the file says now, to change one thing in it. A file nobody can read is left alone: the gates in it would be lost."""
    enabled, retries, found, problem = _read_config_file(path, source=source)
    if problem:
        raise ValueError(f"{path} has a mistake in it, so it was not changed ({problem}). Repair it, or start again with /gates init --force.")
    return enabled, retries, found


def load_gates(root: str | Path, *, require_trust: bool = True) -> GateConfig:
    """Load merged global (`~/.swax/gates.json`) + project (`.agent/gates.json`) verification gates."""
    r = Path(root).resolve()
    cfg = GateConfig()

    # 1. Global gates (user-owned, always trusted)
    if not _isolated_in_unit_test():
        g_en, g_max, g_list, g_err = _read_config_file(global_gates_path(), source="global")
        if g_err:
            cfg.load_error = g_err
        if g_en is not None:
            cfg.enabled = g_en
        if g_max is not None:
            cfg.max_retries = g_max
        cfg.gates.extend(g_list)

    # 2. Project gates (only active when folder is trusted, unless caller is inspecting read-only)
    proj_file = project_gates_path(r)
    if proj_file.is_file():
        if require_trust and not _trust.trusted(r):
            cfg.untrusted_skipped = True
        else:
            p_en, p_max, p_list, p_err = _read_config_file(proj_file, source="project")
            if p_err:
                cfg.load_error = "; ".join(filter(None, [cfg.load_error, p_err]))
            if p_en is not None:
                cfg.enabled = p_en
            if p_max is not None:
                cfg.max_retries = p_max
            # Project gates override global gates with the same name
            by_name = {g.name.lower(): g for g in cfg.gates}
            for g in p_list:
                by_name[g.name.lower()] = g
            cfg.gates = list(by_name.values())
    return cfg


def _write_gates_file(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to write through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    if tmp.is_symlink():
        raise OSError(f"Refusing to write through symlink: {tmp}")
    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(data)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise
    _paths.put_in_place(tmp, path)


def save_gates(root: str | Path, config: GateConfig, *, global_scope: bool = False) -> Path:
    target = global_gates_path() if global_scope else project_gates_path(root)
    if global_scope and _isolated_in_unit_test():
        return target
    with _GATES_LOCK:
        _write_gates_file(target, config.to_dict())
    return target


def _gate_name(name: str) -> str:
    """Letters and digits of every language, with their accents; the rest becomes `-`."""
    plain = unicodedata.normalize("NFC", name or "")
    kept = "".join(c if c.isalnum() or c in "._-" or unicodedata.category(c)[0] == "M" else " " for c in plain)
    short = "-".join(kept.split())[:48].strip("-")
    return short if any(c.isalnum() for c in short) else ""


def _time_limit(seconds: int) -> int:
    return max(5, min(600, int(seconds)))


def add_gate(
    root: str | Path,
    name: str,
    command: str,
    *,
    globs: list[str] | None = None,
    timeout: int = DEFAULT_GATE_TIMEOUT,
    required: bool = True,
    global_scope: bool = False,
) -> Path:
    clean_name = _gate_name(name)
    clean_cmd = (command or "").strip()
    if not clean_name:
        raise ValueError("A gate needs a name with letters or digits.")
    if not clean_cmd:
        raise ValueError("Gate command cannot be empty.")
    target = global_gates_path() if global_scope else project_gates_path(root)
    with _GATES_LOCK:
        en, max_r, existing = _to_change(target, source="global" if global_scope else "project")
        spec = GateSpec(
            name=clean_name,
            command=clean_cmd,
            globs=tuple(g.strip() for g in (globs or []) if g.strip()),
            timeout=_time_limit(timeout),
            required=bool(required),
            enabled=True,
            source="global" if global_scope else "project",
        )
        updated = [g for g in existing if g.name.lower() != clean_name.lower()]
        updated.append(spec)
        cfg = GateConfig(enabled=True if en is None else en, max_retries=2 if max_r is None else max_r, gates=updated)
        return save_gates(root, cfg, global_scope=global_scope)


def remove_gate(root: str | Path, name_or_idx: str, *, global_scope: bool = False) -> bool:
    target = global_gates_path() if global_scope else project_gates_path(root)
    with _GATES_LOCK:
        en, max_r, existing = _to_change(target, source="global" if global_scope else "project")
        if not existing:
            return False
        q = (name_or_idx or "").strip()
        idx: int | None = None
        if re.fullmatch(r"\d+", q):
            pos = int(q) - 1
            if 0 <= pos < len(existing):
                idx = pos
        else:
            for i, g in enumerate(existing):
                if g.name.lower() == (_gate_name(q) or q).lower():
                    idx = i
                    break
        if idx is None:
            return False
        del existing[idx]
        cfg = GateConfig(enabled=True if en is None else en, max_retries=2 if max_r is None else max_r, gates=existing)
        save_gates(root, cfg, global_scope=global_scope)
        return True


def set_gates_enabled(root: str | Path, enabled: bool, *, global_scope: bool = False) -> Path:
    target = global_gates_path() if global_scope else project_gates_path(root)
    with _GATES_LOCK:
        _, max_r, existing = _to_change(target, source="global" if global_scope else "project")
        cfg = GateConfig(enabled=bool(enabled), max_retries=2 if max_r is None else max_r, gates=existing)
        return save_gates(root, cfg, global_scope=global_scope)


def detect_suggested_gates(root: str | Path) -> list[GateSpec]:
    """Inspect project manifests and suggest sensible verification gates for `/gates init`."""
    r = Path(root).resolve()
    suggested: list[GateSpec] = []

    # Python project
    if (r / "pyproject.toml").is_file() or (r / "pytest.ini").is_file() or (r / "setup.py").is_file():
        if shutil.which("ruff"):
            suggested.append(GateSpec("lint", "ruff check .", globs=("*.py",), timeout=60))
        py_venv = r / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("pytest.exe" if os.name == "nt" else "pytest")
        test_cmd = f'"{py_venv}" -q' if py_venv.is_file() else "pytest -q"
        suggested.append(GateSpec("tests", test_cmd, globs=("*.py",), timeout=180))

    # Node / TypeScript project
    pkg = r / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8-sig"))
            scripts = data.get("scripts") if isinstance(data, dict) else {}
            scripts = scripts if isinstance(scripts, dict) else {}
        except Exception:
            scripts = {}
        pm = "pnpm" if (r / "pnpm-lock.yaml").is_file() else ("yarn" if (r / "yarn.lock").is_file() else "npm")
        if scripts.get("lint"):
            suggested.append(GateSpec("js-lint", f"{pm} run lint", globs=("*.js", "*.jsx", "*.ts", "*.tsx"), timeout=90))
        if scripts.get("typecheck"):
            suggested.append(GateSpec("typecheck", f"{pm} run typecheck", globs=("*.ts", "*.tsx"), timeout=120))
        elif (r / "tsconfig.json").is_file():
            suggested.append(GateSpec("typecheck", "npx tsc --noEmit", globs=("*.ts", "*.tsx"), timeout=120))
        if scripts.get("test"):
            suggested.append(GateSpec("js-tests", f"{pm} test", globs=("*.js", "*.jsx", "*.ts", "*.tsx"), timeout=180))

    # Rust / Go
    if (r / "Cargo.toml").is_file():
        suggested.append(GateSpec("cargo-test", "cargo test", globs=("*.rs", "Cargo.toml"), timeout=240))
    if (r / "go.mod").is_file():
        suggested.append(GateSpec("go-test", "go test ./...", globs=("*.go", "go.mod"), timeout=180))

    return suggested


def init_gates_file(root: str | Path, *, overwrite: bool = False) -> tuple[Path, list[GateSpec]]:
    target = project_gates_path(root)
    if target.is_file() and not overwrite:
        raise FileExistsError(f"{target} already exists (pass --force to overwrite).")
    found = detect_suggested_gates(root)
    cfg = GateConfig(enabled=True, max_retries=2, gates=found)
    save_gates(root, cfg, global_scope=False)
    return target, found


def _output_of(proc: Any, timeout: float, stopped: Callable[[], bool] | None) -> tuple[str, str]:
    """What it printed, when it is done. TimeoutExpired after `timeout`, and as soon as the user has stopped the work."""
    end = time.monotonic() + timeout
    while True:
        left = end - time.monotonic()
        try:
            return proc.communicate(timeout=max(0.01, min(left, 0.3) if stopped is not None else left))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= end or stopped is not None and stopped():
                raise


def _run_one_gate_sync(gate: GateSpec, root: Path, sandbox: Any = None, stopped: Callable[[], bool] | None = None) -> GateResult:
    from swarm.security.sandbox import scrub_env

    t0 = time.perf_counter()
    env = scrub_env()
    args: Any = gate.command
    shell = True
    cwd = root
    if sandbox is not None:
        try:
            prep = sandbox.prepare(gate.command, root, kind="bash")
        except Exception as exc:        # a chosen sandbox that is not available: fail closed, never run outside it
            return GateResult(
                name=gate.name, command=gate.command, ok=False, exit_code=1, seconds=time.perf_counter() - t0,
                output=f"Gate `{gate.name}` was not run: the sandbox is not available ({type(exc).__name__}: {exc}).",
                required=gate.required,
            )
        args, shell, cwd = prep.args, prep.shell, prep.cwd
        env = prep.env if prep.env is not None else env
    try:
        from swarm.tools import processes as _processes

        proc, job = _processes.start(
            args, shell=shell, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
        )
        try:
            stdout, stderr = _output_of(proc, gate.timeout, stopped)
        except subprocess.TimeoutExpired:
            _processes.end(proc, job)           # the whole tree: a shell that ends leaves its children with the pipes
            job = None                          # end has closed it
            try:
                proc.communicate(timeout=5)
            except Exception:
                pass
            raise
        finally:
            if job is not None and proc.poll() is not None:
                _processes.release(proc, job)
        raw_out = ((stdout or "") + ("\n" + stderr if stderr else "")).strip()
        safe_out = _clean(raw_out)
        if len(safe_out) > MAX_OUTPUT_CHARS:
            safe_out = safe_out[:1200] + "\n… [truncated] …\n" + safe_out[-1600:]
        # pytest ends with 5 when a project has no tests yet: nothing is wrong then, and nothing can be repaired
        no_tests = proc.returncode == 5 and "pytest" in gate.command and re.search(r"no tests (?:ran|collected)", raw_out) is not None
        return GateResult(
            name=gate.name,
            command=gate.command,
            ok=proc.returncode == 0 or no_tests,
            exit_code=int(proc.returncode),
            seconds=time.perf_counter() - t0,
            output=safe_out,
            required=gate.required,
            timed_out=False,
        )
    except subprocess.TimeoutExpired:
        return GateResult(
            name=gate.name,
            command=gate.command,
            ok=False,
            exit_code=124,
            seconds=time.perf_counter() - t0,
            output=f"Gate `{gate.name}` timed out after {gate.timeout}s.",
            required=gate.required,
            timed_out=True,
        )
    except Exception as exc:
        return GateResult(
            name=gate.name,
            command=gate.command,
            ok=False,
            exit_code=1,
            seconds=time.perf_counter() - t0,
            output=f"{type(exc).__name__}: {exc}",
            required=gate.required,
            timed_out=False,
        )


async def run_gates(
    root: str | Path,
    *,
    edited_files: list[str] | None = None,
    sandbox: Any = None,
    require_trust: bool = True,
    on_result: Any = None,
    on_start: Any = None,
    stopped: Callable[[], bool] | None = None,
) -> tuple[GateConfig, list[GateResult]]:
    """Run every matching enabled verification gate asynchronously in worker threads."""
    r = Path(root).resolve()
    cfg = load_gates(r, require_trust=require_trust)
    if not cfg.enabled or not cfg.gates:
        return cfg, []
    selected = [
        g for g in cfg.gates
        if g.enabled and (edited_files is None or g.matches_files(edited_files))
    ]
    results: list[GateResult] = []
    if not selected:
        return cfg, results
    if on_start is not None:
        on_start([g.name for g in selected])
    for gate in selected:
        res = await asyncio.to_thread(_run_one_gate_sync, gate, r, sandbox, stopped)
        if stopped is not None and stopped():
            break                       # the user stopped the work: no result to speak of
        results.append(res)
        if on_result is not None:
            on_result(res)
    return cfg, results


def format_gate_failures(results: list[GateResult]) -> str:
    """Build a concise, actionable continuation prompt for failed required verification gates."""
    failed = [r for r in results if not r.ok and r.required]
    if not failed:
        return ""
    lines = ["[Verification gates failed — fix every failing gate before finishing:]"]
    for r in failed:
        lines.append(f"\n### Gate `{r.name}` (`{r.command}`) — exit {r.exit_code} ({r.seconds:.1f}s)")
        lines.append(r.output or "(no output)")
    lines.append("\nRepair the root cause cleanly without weakening tests or disabling gates.")
    return "\n".join(lines)


# ------------------------------------------------------- shared by /gates, ACP and the extension ---

def describe(root: str | Path) -> dict[str, Any]:
    """The gates of this project as plain data (what /gates shows), with a note when they do not run."""
    r = Path(root).resolve()
    cfg = load_gates(r, require_trust=False)
    data = cfg.to_dict()
    notes = []
    if project_gates_path(r).is_file() and not _trust.trusted(r):
        data["active"] = False
        notes.append("This folder is not trusted yet, so .agent/gates.json does not run. Trust the folder, or run /gates add yourself.")
    else:
        data["active"] = bool(cfg.enabled and cfg.gates)
    if cfg.load_error:
        notes.append(f"Could not read everything in a gates file: {cfg.load_error}.")
    data["note"] = " ".join(notes)
    data["path"] = str(project_gates_path(r))
    return data


def apply(root: str | Path, verb: str, *, name: str = "", command: str = "", globs: list[str] | None = None,
          timeout: int = DEFAULT_GATE_TIMEOUT, required: bool = True, global_scope: bool = False, force: bool = False) -> str:
    """One change of the gates file: init | add | remove | on | off. Returns what happened; raises ValueError / OSError."""
    r = Path(root).resolve()
    with _trust.kept(r) if not global_scope else _nothing():
        if verb == "init":
            try:
                path, found = init_gates_file(r, overwrite=force)
            except FileExistsError as exc:
                raise ValueError(str(exc)) from None
            names = ", ".join(g.name for g in found) or "none found for this kind of project"
            return f"Wrote {path.name} with {len(found)} gate(s): {names}."
        if verb == "add":
            add_gate(r, name, command, globs=globs, timeout=timeout, required=required, global_scope=global_scope)
            limit = _time_limit(timeout)
            return (f"Added gate `{_gate_name(name)}`" + (" (global)" if global_scope else "") + "."
                    + (f" Its time limit is {limit} s (5 to 600 can be set)." if limit != int(timeout) else ""))
        if verb == "remove":
            if not remove_gate(r, name, global_scope=global_scope):
                raise ValueError(f"No gate called `{name}`.")
            return f"Removed gate `{name}`."
        if verb in ("on", "off"):
            set_gates_enabled(r, verb == "on", global_scope=global_scope)
            return f"Verification gates are {verb}."
    raise ValueError(f"Unknown action `{verb}`.")


class _nothing:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: Any) -> None:
        return None

def run_now(root: str | Path, *, sandbox: Any = None, edited_files: list[str] | None = None) -> tuple[dict[str, Any], list[GateResult]]:
    """Blocking run of every matching gate (for /gates run). Returns (description, results)."""
    r = Path(root).resolve()
    cfg = load_gates(r, require_trust=True)
    results = [_run_one_gate_sync(g, r, sandbox) for g in cfg.gates
               if g.enabled and (edited_files is None or g.matches_files(edited_files))] if cfg.enabled else []
    return describe(r), results