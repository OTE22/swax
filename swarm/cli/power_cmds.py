"""High-impact Claude Code & Codex CLI power commands for `swax`:
  /init    — auto-scan repo and generate SWAX.md project memory
  /doctor  — 11-point environment, key, sandbox, ripgrep, MCP & cache health check
  /diff    — instant git diff (--staged, --stat, <file>) with zero LLM tokens
  /review  — senior code-review prompt builder for working tree, staged, or branch diff
  /export  — export current conversation to Markdown (.md) or JSON (--json)
  /status  — unified session status snapshot
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic_ai.messages import TextPart, ToolCallPart, UserPromptPart

from swarm import costs as _costs
from swarm import paths as _paths
from swarm.tools import repo_map as _repo_map
from swarm.tools import search as _search


def _git(root: Path, *args: str, timeout: int = 15) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.returncode != 0 and proc.stderr else "")
        return proc.returncode, out.strip()
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------------------ /init ---

LANGUAGES = {
    ".py": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript", ".jsx": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
    ".go": "Go", ".rs": "Rust", ".java": "Java", ".kt": "Kotlin", ".cs": "C#", ".fs": "F#", ".c": "C", ".cpp": "C++", ".cc": "C++", ".swift": "Swift",
    ".rb": "Ruby", ".php": "PHP", ".ex": "Elixir", ".exs": "Elixir", ".dart": "Dart", ".scala": "Scala", ".lua": "Lua", ".sh": "Shell", ".ps1": "PowerShell",
    ".sql": "SQL", ".html": "HTML", ".css": "CSS", ".vue": "Vue", ".svelte": "Svelte", ".tf": "Terraform", ".r": "R", ".jl": "Julia", ".zig": "Zig",
}
# one file at the top says what the project is: (name or pattern, what it is, how it is tested)
MANIFESTS = (
    ("Cargo.toml", "Rust", "cargo test"), ("go.mod", "Go", "go test ./..."), ("pom.xml", "Java (Maven)", "mvn test"),
    ("build.gradle*", "Java / Kotlin (Gradle)", "gradle test"), ("*.sln", ".NET", "dotnet test"), ("*.csproj", ".NET", "dotnet test"),
    ("composer.json", "PHP", "composer test"), ("Gemfile", "Ruby", "bundle exec rake test"), ("mix.exs", "Elixir", "mix test"),
    ("pubspec.yaml", "Dart / Flutter", "dart test"), ("Package.swift", "Swift", "swift test"), ("deno.json", "Deno", "deno test"),
    ("CMakeLists.txt", "C / C++ (CMake)", "cmake --build build && ctest --test-dir build"),
)
MAX_INIT_FILES = 20_000


def _project_files(root: Path) -> list[str]:
    """The files that belong to the project, relative to `root`: what git ignores is not one of them."""
    rc, out = _git(root, "ls-files", "-co", "--exclude-standard", "-z")
    if rc == 0:
        return [f for f in out.split("\0") if f and not set(f.split("/")[:-1]) & _repo_map.SKIP_DIRS][:MAX_INIT_FILES]
    found: list[str] = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _repo_map.SKIP_DIRS and not d.startswith(".")]
        found.extend((Path(folder) / n).relative_to(root).as_posix() for n in names)
        if len(found) >= MAX_INIT_FILES:
            break
    return found[:MAX_INIT_FILES]


def _python_tests(root: Path, files: list[str]) -> str:
    """`python -m unittest ...`, `python -m pytest`, or "" when there are no tests."""
    tests = [f for f in files if f.endswith(".py") and (f.rsplit("/", 1)[-1].startswith("test_") or f.endswith("_test.py"))]
    if any(f in files for f in ("pytest.ini", "tox.ini")) or any(f.rsplit("/", 1)[-1] == "conftest.py" for f in files):
        return "python -m pytest"
    said = ""
    for f in tests[:20]:
        try:
            said += (root / f).read_text(encoding="utf-8", errors="replace")[:20_000]
        except OSError:
            pass
    if not tests:
        return ""
    if "pytest" in said or "unittest" not in said:
        return "python -m pytest"
    folders = {f.split("/")[0] if "/" in f else "" for f in tests}
    folder = folders.pop() if len(folders) == 1 else ""
    return "python -m unittest" if not folder or (root / folder / "__init__.py").is_file() else f"python -m unittest discover -s {folder}"


def generate_swax_md(root: Path, *, force: bool = False) -> dict[str, Any]:
    """Scan `root` and write a tailored `SWAX.md` project guide (unless it exists and force=False)."""
    root = Path(root).resolve()
    target = root / "SWAX.md"
    if target.exists() and not force:
        return {"ok": False, "exists": True, "path": str(target),
                "message": "SWAX.md already exists. Pass `/init --force` to regenerate it."}

    stack: list[str] = []
    commands: list[str] = []
    files = _project_files(root)
    top = [f for f in files if "/" not in f]

    if "pyproject.toml" in top or (root / "pyproject.toml").is_file():
        try:
            said = (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            said = ""
        stack.append("Python (`pyproject.toml`)")
        if (root / "poetry.lock").is_file() or "[tool.poetry" in said:
            commands += ["- Install deps: `poetry install`", "- Run tests: `poetry run pytest`"]
        else:
            test = _python_tests(root, files)
            commands += ["- Install deps: `uv sync`", f"- Run tests: `uv run {test if 'unittest' in test else 'pytest'}`"]
    elif (root / "requirements.txt").is_file():
        stack.append("Python (`requirements.txt`)")
        commands.append("- Install deps: `python -m pip install -r requirements.txt`")
        commands.append(f"- Run tests: `{_python_tests(root, files) or 'python -m pytest'}`")
    if (root / "package.json").is_file():
        stack.append("Node.js / TypeScript (`package.json`)")
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            for k in ("dev", "build", "test", "lint"):
                if k in scripts:
                    commands.append(f"- `{k}`: `npm run {k}`")
        except Exception:
            commands.append("- Run tests: `npm test`")
    for pattern, what, test in MANIFESTS:
        found = next((f for f in top if fnmatch.fnmatch(f, pattern)), "")
        if found and not any(s.startswith(f"{what} (") for s in stack):
            stack.append(f"{what} (`{found}`)")
            commands.append(f"- Run tests: `{test}`")
    if not stack:                                       # no such file: the code itself says it
        count = Counter(LANGUAGES[ext] for f in files if (ext := os.path.splitext(f)[1].lower()) in LANGUAGES)
        stack += [f"{name} ({n} file{'s' if n > 1 else ''})" for name, n in count.most_common(4)]
        if count["Python"] and (test := _python_tests(root, files)):
            commands.append(f"- Run tests: `{test}`")
    make = next((f for f in top if f.lower() == "makefile"), "")
    if make:
        try:
            goals = re.findall(r"^([A-Za-z][\w-]*):(?!=)", (root / make).read_text(encoding="utf-8", errors="replace"), re.M)
        except OSError:
            goals = []
        commands += [f"- `{g}`: `make {g}`" for g in dict.fromkeys(goals) if g in ("build", "test", "lint", "run", "dev")]
    if not stack:
        stack.append("General workspace")

    ours = {f.split("/")[0] for f in files if "/" in f}
    top_dirs = sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name not in _repo_map.SKIP_DIRS
        and (p.name in ours or not any(p.iterdir()))
    )[:15]
    top_files = sorted(f for f in top if not f.startswith(".") and (root / f).is_file())[:15]

    lines = [
        f"# {root.name} — Project Guide (`SWAX.md`)",
        "",
        "<!-- Auto-generated by `swax /init`. Edit freely; swax loads this file into every session & subagent. -->",
        "",
        "## Tech Stack",
        *[f"- {s}" for s in stack],
        "",
        "## Key Commands",
        *(commands or ["- Add your build, test, and lint commands here."]),
        "",
        "## Top-Level Layout",
    ]
    if top_dirs:
        lines.append("- Directories: " + ", ".join(f"`{d}/`" for d in top_dirs))
    if top_files:
        lines.append("- Key files: " + ", ".join(f"`{f}`" for f in top_files))
    lines.extend([
        "",
        "## Conventions & Rules",
        "- Keep changes minimal, well-tested, and focused on the requested task.",
        "- Run the test suite before finishing any code edit.",
        "- Never commit secrets, `.env`, or temporary scratch files.",
        "",
    ])
    target.write_text("\n".join(lines), encoding="utf-8")
    return {"ok": True, "exists": False, "path": str(target), "stack": stack,
            "message": f"Created {target.name} ({len(lines)} lines)."}


# ---------------------------------------------------------------- /doctor ---

def run_doctor(runner=None, *, root: Path | None = None) -> list[dict[str, str]]:
    """Run an 11-point diagnostic health check and return `[{check, status, detail, fix}]`."""
    ws_root = (root or (runner.harness.workspace.root if runner else Path.cwd())).resolve()
    checks: list[dict[str, str]] = []

    # 1. Python runtime
    py_v = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append({
        "check": "Python runtime",
        "status": "ok" if sys.version_info >= (3, 11) else "warn",
        "detail": f"Python {py_v} ({sys.executable})",
        "fix": "" if sys.version_info >= (3, 11) else "Upgrade to Python >= 3.11",
    })

    # 2. Provider API keys (never prints values)
    key_names = ("API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
                 "GROQ_API_KEY", "MISTRAL_API_KEY", "ZAI_API_KEY", "DEEPSEEK_API_KEY", "CEREBRAS_API_KEY", "TOGETHER_API_KEY", "FIREWORKS_API_KEY")
    from swarm import auth
    found_keys = [k for k in key_names if os.environ.get(k)] + [f"{p.name} (saved)" for p in auth.PROVIDERS if auth.key_source(p.id) == "saved"]
    checks.append({
        "check": "Model API keys",
        "status": "ok" if found_keys else "warn",
        "detail": f"Configured: {', '.join(found_keys)}" if found_keys else "No key in the environment or saved",
        "fix": "" if found_keys else "/setup saves one (or set it in .env, or use ollama: / test)",
    })

    # 3. Git repository
    rc, branch = _git(ws_root, "rev-parse", "--abbrev-ref", "HEAD", timeout=5)
    if rc:                                                      # a new repository has no commit yet
        rc, branch = _git(ws_root, "symbolic-ref", "--short", "HEAD", timeout=5)
    from swarm import updater as _updater
    missing = _updater.missing_packages()
    checks.append({
        "check": "Packages",
        "status": "fail" if missing else "ok",
        "detail": f"Missing: {', '.join(missing)}" if missing else "All that this version needs",
        "fix": "swax --update" if missing else "",
    })
    checks.append({
        "check": "Git workspace",
        "status": "ok" if rc == 0 else "info",
        "detail": f"Branch `{branch}`" if rc == 0 else "Not a git repository (checkpoints still work)",
        "fix": "",
    })

    # 4. Ripgrep (rg) acceleration
    has_rg = _search.rg_available()
    checks.append({
        "check": "Search engine (rg)",
        "status": "ok" if has_rg else "warn",
        "detail": f"ripgrep active ({shutil.which('rg')})" if has_rg else "Using Python os.scandir fallback",
        "fix": "" if has_rg else "Install ripgrep (`rg`) for 10x-50x faster grep",
    })

    from swarm import machine
    checks.append({
        "check": "Terminals",
        "status": "ok",
        "detail": ", ".join(machine.terminals()),
        "fix": "" if os.name != "nt" or "Git Bash" in machine.terminals() else "Install Git for Windows to get Git Bash",
    })

    # 5. Global ~/.swax home writability
    home = _paths.swax_home()
    try:
        _paths.ensure_home_dirs()
        writable = os.access(home, os.W_OK)
    except Exception:
        writable = False
    checks.append({
        "check": "Global swax home",
        "status": "ok" if writable else "fail",
        "detail": str(home),
        "fix": "" if writable else "Set SWAX_HOME to a writable directory",
    })

    # 6. Project memory (SWAX.md / AGENTS.md / CLAUDE.md)
    mem_files = [n for n in ("SWAX.md", "AGENTS.md", "CLAUDE.md") if (ws_root / n).is_file()]
    checks.append({
        "check": "Project memory",
        "status": "ok" if mem_files else "info",
        "detail": ", ".join(mem_files) if mem_files else "None yet",
        "fix": "" if mem_files else "Run `/init` to generate SWAX.md",
    })

    # 7. Disk caches (skills + repo_map)
    cache_dir = home / "cache"
    cached_items = [p.name for p in cache_dir.glob("*.json")] if cache_dir.is_dir() else []
    checks.append({
        "check": "Speed disk caches",
        "status": "ok" if cached_items else "info",
        "detail": ", ".join(cached_items) if cached_items else "Warm up automatically on first run",
        "fix": "",
    })

    # 8. Sandbox / Permissions / Guardrails (if runner active)
    if runner is not None:
        sb = runner.sandbox
        checks.append({
            "check": "Execution sandbox",
            "status": "ok" if sb.mode != "off" else "warn",
            "detail": f"mode={sb.mode}, backend={sb.active_backend}, net={sb.network}",
            "fix": "" if sb.mode != "off" else "Run `/sandbox auto` to re-enable sandboxing",
        })
        pm = runner.permissions
        checks.append({
            "check": "Permissions & Guardrails",
            "status": "ok" if runner.guardrails.profile != "off" else "warn",
            "detail": f"permissions={pm.mode} · guardrails={runner.guardrails.profile}",
            "fix": "" if runner.guardrails.profile != "off" else "Run `/guardrails standard`",
        })
        mcp_rows = runner.harness.toolbox.mcp.describe()
        offline = [r["name"] for r in mcp_rows if r.get("status") != "connected"]
        checks.append({
            "check": "MCP servers",
            "status": "warn" if offline else "ok",
            "detail": (f"{len(mcp_rows)} configured ({len(offline)} offline: {', '.join(offline)})"
                       if mcp_rows else "0 configured"),
            "fix": f"Run `/mcp reconnect {offline[0]}`" if offline else "",
        })
    return checks


# ------------------------------------------------------------------ /diff ---

def get_git_diff(root: Path, *, staged: bool = False, stat: bool = False,
                 target: str = "") -> dict[str, Any]:
    """Return git status + diff output for `/diff` without invoking the LLM."""
    root = Path(root).resolve()
    rc_check, _ = _git(root, "rev-parse", "--is-inside-work-tree", timeout=5)
    if rc_check != 0:
        return {"ok": False, "message": "Not inside a git repository.", "diff": "", "status": ""}

    _, status_out = _git(root, "status", "--short")
    cmd = ["diff"]
    if staged:
        cmd.append("--cached")
    if stat:
        cmd.append("--stat")
    if target:
        cmd.append(target)
    rc, diff_out = _git(root, *cmd)
    if rc != 0:
        return {"ok": False, "message": diff_out or "git diff failed", "diff": "", "status": status_out}
    return {"ok": True, "status": status_out, "diff": diff_out, "staged": staged, "stat": stat}


# ---------------------------------------------------------------- /review ---

MOST_NEW = 150                                          # names of new files in a review

def build_review_prompt(root: Path, *, staged: bool = False, base: str = "") -> tuple[str | None, str]:
    """Build a focused senior-engineer code review prompt from git diff. Returns `(prompt, error)`."""
    root = Path(root).resolve()
    cmd = ["diff"]
    label = "working tree changes"
    if staged:
        cmd.append("--cached")
        label = "staged changes"
    elif base:
        cmd.append(f"{base}...HEAD" if ".." not in base else base)
        label = f"diff against `{base}`"

    new: list[str] = []
    if not staged and not base:                         # everything since the last commit: staged or not, and new files
        if _git(root, "rev-parse", "--verify", "-q", "HEAD")[0] == 0:
            cmd.append("HEAD")
        rc, listed = _git(root, "-c", "core.quotepath=off", "ls-files", "--others", "--exclude-standard")
        new = listed.splitlines() if rc == 0 else []
    rc, diff_out = _git(root, *cmd)
    if rc != 0:
        return None, f"Could not compute git diff ({diff_out})."
    if not diff_out.strip() and not new:
        return None, f"No {label} to review (working tree and index are clean)."

    capped = diff_out[:40_000]
    if len(diff_out) > 40_000:
        capped += f"\n\n... [diff truncated at 40,000 chars; total {len(diff_out)} chars]"
    # By name only: what is in them comes through read_file, with its rules about secrets.
    unseen = "" if not new else (
        f"\n\nThese {len(new)} files are new and not in the diff. They are part of the changes: read the ones with code "
        "before you judge, and say which you did not read.\n" + "\n".join(f"- {name}" for name in new[:MOST_NEW])
        + (f"\n- ... and {len(new) - MOST_NEW} more" if len(new) > MOST_NEW else ""))

    prompt = (
        f"Perform a thorough senior-engineer code review of the {label} below.\n"
        "Focus on:\n"
        "1. Bugs, logic errors, race conditions, and edge cases\n"
        "2. Security vulnerabilities (injection, SSRF, secret leaks, auth/permission flaws)\n"
        "3. Performance regressions and resource leaks\n"
        "4. Missing tests or breaking API changes\n\n"
        "Format your review by severity (Critical / High / Medium / Low) with exact `file:line` references "
        "and concrete fix suggestions. Do NOT edit files unless asked.\n\n"
        + (f"```diff\n{capped}\n```" if capped.strip() else "(No file that Git already knows was changed.)") + unseen
    )
    return prompt, ""


# ---------------------------------------------------------------- /export ---

_RESERVED_NAMES = {"con", "prn", "aux", "nul", "conin$", "conout$"} | {
    f"{dev}{n}" for dev in ("com", "lpt") for n in "123456789¹²³"
}


def _export_target(ws_root: Path, out_path: str | Path) -> Path:
    """Resolve an /export path, or raise ValueError if it is unsafe or leaves the workspace.

    Names Windows can't store are refused on every OS, so a transcript stays portable.
    """
    raw = Path(out_path)
    for part in raw.parts:
        if part in (raw.anchor, ".", ".."):
            continue
        if part.split(".")[0].rstrip(" ").lower() in _RESERVED_NAMES:
            raise ValueError(f"'{part}' is a reserved device name on Windows. Pick another file name.")
        if ":" in part:
            raise ValueError(f"'{part}' contains ':', which is not allowed in a file name.")
    # resolve() also follows symlinks, so a link can't lead outside the workspace.
    target = (ws_root / raw).resolve()
    if not target.is_relative_to(ws_root):
        raise ValueError(f"/export only writes inside the workspace ({ws_root}).")
    if target.is_dir():
        raise ValueError(f"'{out_path}' is a folder. Add a file name.")
    return target


def export_conversation(
    harness,
    out_path: str | Path | None = None,
    *,
    as_json: bool = False,
) -> Path:
    """Export the active Harness conversation history + todos to Markdown or JSON."""
    ws_root = harness.workspace.root.resolve()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ext = ".json" if as_json else ".md"
    target = _export_target(ws_root, out_path or f"swax-chat-{stamp}{ext}")
    target.parent.mkdir(parents=True, exist_ok=True)

    if as_json:
        from swarm.sessions import as_json as plain
        payload = {
            "exported_at": stamp,
            "model": harness.model_name,
            "root": str(ws_root),
            "todos": harness.ce.todos.to_dicts(),
            "messages": plain(harness.history),
        }
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return target

    lines = [
        f"# swax Conversation Export ({stamp})",
        "",
        f"- **Model:** `{harness.model_name}`",
        f"- **Workspace:** `{ws_root}`",
        f"- **Messages:** {len(harness.history)}",
        "",
        "---",
        "",
    ]
    for msg in harness.history:
        for part in getattr(msg, "parts", ()):
            if isinstance(part, UserPromptPart):
                from swarm.sessions import for_people, user_text
                txt = for_people(user_text(part.content))
                lines.extend(["## User", "", txt.strip(), ""])
            elif isinstance(part, TextPart) and (part.content or "").strip():
                lines.extend(["## Assistant", "", part.content.strip(), ""])
            elif isinstance(part, ToolCallPart):
                lines.append(f"> Tool call: `{part.tool_name}({part.args_as_json_str()[:160]})`")
                lines.append("")
    todos = harness.ce.todos.to_dicts()
    if todos:
        lines.extend(["---", "", "## Todos", ""])
        for t in todos:
            mark = "x" if t.get("status") == "done" else " "
            lines.append(f"- [{mark}] {t.get('content', '')}")
        lines.append("")

    target.write_text("\n".join(lines), encoding="utf-8")
    return target


# ----------------------------------------------------------------- /cost ---

def cost_summary(runner) -> dict[str, Any]:
    """Return structured USD cost, cache savings, and active model rates."""
    t = dict(runner.totals)
    model_name = runner.harness.model_name
    rates = _costs.pricing_for(model_name)
    tokens = runner.ce.tokens(runner.harness.so_far())
    if runner.harness.run_now is not None:           # the turn that runs now is only added to the totals at its end
        u = runner.harness.run_now.usage
        for key, name in (("calls", "requests"), ("prompt", "input_tokens"), ("completion", "output_tokens"),
                          ("cached", "cache_read_tokens"), ("reasoning", "output_reasoning_tokens")):
            t[key] = t.get(key, 0) + (getattr(u, name, 0) or 0)
        cost, saved = _costs.estimate_cost(model_name, input_tokens=u.input_tokens or 0, output_tokens=u.output_tokens or 0,
                                           cached_tokens=u.cache_read_tokens or 0, cache_write_tokens=u.cache_write_tokens or 0)
        t["cost_usd"], t["cache_saved_usd"] = t.get("cost_usd", 0.0) + cost, t.get("cache_saved_usd", 0.0) + saved
        t["unpriced"] = t.get("unpriced", 0) + (0 if rates else u.requests)
    return {
        "model": model_name,
        "input_rate_per_m": rates and rates[0],          # None: not known
        "output_rate_per_m": rates and rates[1],
        "calls": int(t.get("calls", 0)),
        "prompt_tokens": int(t.get("prompt", 0)),
        "completion_tokens": int(t.get("completion", 0)),
        "cached_tokens": int(t.get("cached", 0)),
        "reasoning_tokens": int(t.get("reasoning", 0)),
        "cost_usd": float(t.get("cost_usd", 0.0)),
        "spend": _costs.spend(float(t.get("cost_usd", 0.0)), int(t.get("unpriced", 0))),
        "cache_saved_usd": float(t.get("cache_saved_usd", 0.0)),
        "context_tokens": tokens,
        "context_budget": runner.ce.budget,
    }
