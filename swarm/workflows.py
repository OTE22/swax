"""Custom Slash Commands, Built-In Workflow Recipes, and Parallel Fan-Out Workflows.

Discovery & Precedence (first wins):
  1. Trusted project `.agent/commands/*.md` and `.claude/commands/*.md` (gated by `trust.trusted(root)`)
  2. User `~/.swax/commands/*.md` (and `~/.agent/commands`, `~/.claude/commands` when `INCLUDE_HOME_SKILLS != "0"`)
  3. Built-in common workflow recipes (`explore`, `fix`, `refactor`, `test-gen`, `pr`, `doc`)

Template placeholders (Claude Code compatible):
  - `$ARGUMENTS` -> entire argument string passed after `/<command>`
  - `$1`, `$2`, ... -> its words, "quoted words" together
"""

from __future__ import annotations

import asyncio
import os
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from swarm import paths as _paths
from swarm import workspace
from swarm.context.skills import parse_frontmatter

if TYPE_CHECKING:
    from swarm.harness import Harness

WorkflowSource = Literal["builtin", "user", "project"]

MAX_FANOUT_ITEMS = 20
DEFAULT_FANOUT_CONCURRENCY = 4
_NAME_RE = re.compile(r"[^a-z0-9_-]+")
_POS_ARG_RE = re.compile(r"\$([1-9]\d*)")
_TEMPLATE_VAR_RE = re.compile(r"\$ARGUMENTS|\$([1-9]\d*)")


def typed_words(text: str) -> list[str]:
    """$1, $2, ...: "quoted words" stay together. A backslash is a letter (src\\app.py), and so is the ' in "don't"."""
    words = re.findall(r"""(?:"[^"]*"|(?<!\S)'[^']*'(?!\S)|[^\s"]|")+""", text)
    return [w[1:-1] if len(w) > 1 and w[0] == w[-1] == "'" else re.sub(r'"([^"]*)"', r"\1", w) for w in words]


@dataclass(frozen=True)
class WorkflowDef:
    name: str
    description: str
    template: str
    argument_hint: str = ""
    source: WorkflowSource = "builtin"
    path: Path | None = None

    def render(self, args: str = "") -> str:
        raw_args = (args or "").strip()
        pos = typed_words(raw_args)

        text = self.template
        has_placeholder = bool(_TEMPLATE_VAR_RE.search(text))

        def _repl(match: re.Match[str]) -> str:
            if match.group(0) == "$ARGUMENTS":
                return raw_args
            idx = int(match.group(1)) - 1
            return pos[idx] if 0 <= idx < len(pos) else ""

        text = _TEMPLATE_VAR_RE.sub(_repl, text).strip()
        if raw_args and not has_placeholder:
            text = f"{text}\n\nTarget / Arguments: {raw_args}"
        return text


def normalize_command_name(raw: str) -> str:
    clean = _NAME_RE.sub("-", (raw or "").strip().lower()).strip("-")
    if not clean or len(clean) > 40:
        raise ValueError(f"Command name {raw!r} must use 1-40 lowercase letters, digits, '-' or '_'.")
    return clean


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    clean = text.lstrip("\ufeff")
    lines = clean.splitlines()
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                meta = parse_frontmatter(clean) or {}
                body = "\n".join(lines[idx + 1:]).strip()
                return meta, body
    return {}, clean.strip()


def parse_command_markdown(
    text: str,
    *,
    fallback_name: str,
    source: WorkflowSource = "user",
    path: Path | None = None,
) -> WorkflowDef | None:
    meta, body = _split_frontmatter(text)
    if not body:
        return None
    try:
        name = normalize_command_name(str(meta.get("name") or fallback_name))
    except ValueError:
        return None
    desc = str(meta.get("description") or "").strip()
    if not desc:
        first_line = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
        desc = first_line[:140] or f"Custom command /{name}"
    hint = str(meta.get("argument-hint") or meta.get("argument_hint") or "").strip()
    return WorkflowDef(name=name, description=desc, template=body, argument_hint=hint, source=source, path=path)


def builtin_workflows() -> dict[str, WorkflowDef]:
    """Built-in developer workflow recipes inspired by Claude Code Common Workflows."""
    recipes = [
        WorkflowDef(
            name="explore",
            description="Map architecture, entry points, data models, and key flows for this codebase or topic.",
            argument_hint="[area or question]",
            template=(
                "Explore this codebase systematically to build a concise, file-backed architecture guide.\n"
                "Focus area: $ARGUMENTS\n\n"
                "Steps:\n"
                "1. Start with `repo_map` and `list_dir` to map top-level modules.\n"
                "2. Trace entry points, core data models, configuration, and the main execution loop.\n"
                "3. Cite exact `path:line` references for every claim. Keep the summary clear and structured."
            ),
        ),
        WorkflowDef(
            name="fix",
            description="Reproduce a bug, isolate its root cause, apply a minimal fix, and add a regression test.",
            argument_hint="<bug description or error>",
            template=(
                "Diagnose and fix this bug end-to-end: $ARGUMENTS\n\n"
                "Workflow:\n"
                "1. Reproduce the failure first (run the failing test or minimal reproduction command).\n"
                "2. Read the exact failing code paths and identify the root cause.\n"
                "3. Apply the smallest clean fix without unrelated refactors.\n"
                "4. Add or update a regression test that fails without the fix and passes with it.\n"
                "5. Re-run the relevant test suite and report exact verification results."
            ),
        ),
        WorkflowDef(
            name="refactor",
            description="Perform an incremental, behavior-preserving refactor backed by tests.",
            argument_hint="<target file/module and goal>",
            template=(
                "Refactor cleanly while preserving all existing behavior: $ARGUMENTS\n\n"
                "Workflow:\n"
                "1. Run existing tests first to establish a green baseline.\n"
                "2. Inspect callers and public interfaces so nothing breaks unexpectedly.\n"
                "3. Make focused, incremental edits matching the repository's existing conventions.\n"
                "4. Re-run tests and linters to verify zero regressions, and summarize what changed."
            ),
        ),
        WorkflowDef(
            name="test-gen",
            description="Audit test coverage gaps and add edge-case tests matching repository style.",
            argument_hint="<file or feature>",
            template=(
                "Write high-value tests for: $ARGUMENTS\n\n"
                "Workflow:\n"
                "1. Inspect existing tests in this repository to match fixtures, naming, and assertion style.\n"
                "2. Identify untested edge cases, error paths, boundary inputs, and security invariants.\n"
                "3. Add clean, deterministic tests (no flaky sleeps or live network dependencies).\n"
                "4. Run the test suite to confirm all new and existing tests pass."
            ),
        ),
        WorkflowDef(
            name="pr",
            description="Inspect git diff vs base branch, verify tests, and draft (or open) a structured Pull Request.",
            argument_hint="[base-branch]",
            template=(
                "Prepare a production-ready Pull Request summary for the current branch (base: $1).\n\n"
                "Workflow:\n"
                "1. Run `git_status`, `git_log`, and `git_diff` against the base branch (default `main` if not specified).\n"
                "2. Verify there are no stray debug files, secrets, or failing tests.\n"
                "3. Output a crisp PR title, `## Summary` (2-4 bullets), `## Key Changes` (grouped by file), "
                "and `## Test Plan` (exact commands run and observed results)."
            ),
        ),
        WorkflowDef(
            name="doc",
            description="Update README, docstrings, or technical docs to accurately reflect the current code.",
            argument_hint="<module or doc topic>",
            template=(
                "Update documentation accurately for: $ARGUMENTS\n\n"
                "Workflow:\n"
                "1. Read the actual implementation and existing docs so every flag, signature, and example is verified.\n"
                "2. Match the tone, structure, and formatting conventions of existing docs in this repo.\n"
                "3. Keep examples runnable and concise; remove outdated descriptions."
            ),
        ),
    ]
    return {w.name: w for w in recipes}


skipped: dict[str, str] = {}                # file -> why it is not used: /workflows says it


def _scan_dir(folder: Path, source: WorkflowSource) -> dict[str, WorkflowDef]:
    out: dict[str, WorkflowDef] = {}
    if not folder.is_dir():
        return out
    try:
        files = sorted(folder.glob("*.md"))
    except OSError:
        return out
    for fp in files:
        if not fp.is_file():
            continue
        try:                                # one file with a mistake must not take the others away
            wf = parse_command_markdown(fp.read_text(encoding="utf-8"), fallback_name=fp.stem, source=source, path=fp.resolve())
            why = "" if wf else "it is empty, or its name can not be used"
        except Exception as exc:
            mark = getattr(exc, "problem_mark", None)           # of the YAML parser; its own words help nobody
            wf, why = None, ("it is not UTF-8" if isinstance(exc, UnicodeDecodeError) else
                             f"there is a mistake between the two --- at its start, near line {mark.line + 2}" if mark else
                             " ".join(str(exc).split())[:160] or type(exc).__name__)
        if wf is not None:
            out.setdefault(wf.name, wf)
            skipped.pop(str(fp), None)
        else:
            skipped[str(fp)] = why
    return out


def discover_workflows(root: str | Path | None = None) -> dict[str, WorkflowDef]:
    """Discover all custom slash commands and built-in workflows for `root`."""
    from swarm.security import trust

    r = Path(root).resolve() if root is not None else workspace.current().root.resolve()
    merged: dict[str, WorkflowDef] = {}

    if trust.trusted(r):
        for folder in _paths.project_command_dirs(r):
            for name, wf in _scan_dir(folder, "project").items():
                merged.setdefault(name, wf)

    inc_home = os.environ.get("INCLUDE_HOME_SKILLS", "1") != "0"
    own = _paths.own_commands_dir().resolve()
    user_dirs = _paths.global_command_dirs() if inc_home else [own]
    for folder in user_dirs:
        for name, wf in _scan_dir(folder, "user").items():
            merged.setdefault(name, wf)

    for name, wf in builtin_workflows().items():
        merged.setdefault(name, wf)
    return merged


def discover_custom_commands(root: str | Path | None = None) -> dict[str, WorkflowDef]:
    """Only user and trusted project custom slash commands (excludes built-in workflow recipes)."""
    return {k: v for k, v in discover_workflows(root).items() if v.source != "builtin"}


def get_workflow(name: str, root: str | Path | None = None) -> WorkflowDef | None:
    try:
        key = normalize_command_name(name)
    except ValueError:
        return None
    return discover_workflows(root).get(key)


def render_custom_command(name: str, args: str = "", root: str | Path | None = None) -> str | None:
    """If `name` matches a user or trusted project custom command, render and return its prompt."""
    try:
        key = normalize_command_name(name)
    except ValueError:
        return None
    wf = discover_custom_commands(root).get(key)
    return wf.render(args) if wf is not None else None


def create_command_file(
    name: str,
    description: str,
    template: str = "",
    *,
    project: bool = False,
    root: str | Path | None = None,
    argument_hint: str = "",
) -> Path:
    """Scaffold a new reusable slash command `.md` file in `~/.swax/commands/` or `<root>/.agent/commands/`."""
    norm = normalize_command_name(name)
    r = Path(root).resolve() if root is not None else workspace.current().root.resolve()
    base = (r / ".agent" / "commands") if project else _paths.own_commands_dir()
    target = base / f"{norm}.md"
    if target.exists():
        raise FileExistsError(f"Command /{norm} already exists at {target}")
    base.mkdir(parents=True, exist_ok=True)
    about = " ".join(description.split()) or f"Custom workflow /{norm}"
    front = ["---", f"description: {about}", "---"]
    try:
        plain = (parse_frontmatter("\n".join(front)) or {}).get("description") == about
    except Exception:
        plain = False
    front = ["---", f"description: {about if plain and not set(about) & set(':#') else json.dumps(about, ensure_ascii=False)}"]
    if argument_hint:
        front.append(f"argument-hint: {argument_hint.strip()}")
    front.append("---")
    what = description.strip() or f"Run the workflow `{norm}`."
    body = (template or f"{what}\n\nWhat the user typed after /{norm} (it can be empty): $ARGUMENTS\n\nBe concise and verify all findings.").strip()
    target.write_text("\n".join(front) + "\n\n" + body + "\n", encoding="utf-8")
    return target


def fanout_files(root: str | Path, pattern: str) -> tuple[list[str], int]:
    """(the files of this project that match, how many lie outside of it). Folders of tools and packages only when they are named."""
    from swarm.checkpoints import SKIP_DIRS

    base = Path(root).resolve()
    named = set(pattern.replace("\\", "/").split("/"))
    inside, outside = set(), 0
    for p in Path(root).glob(pattern):
        if not p.is_file():
            continue
        real = p.resolve()                          # also through ".." and links
        if not real.is_relative_to(base):
            outside += 1
        elif not (set(real.relative_to(base).parts[:-1]) & SKIP_DIRS) - named:
            inside.add(real.relative_to(base).as_posix())
    return sorted(inside), outside


async def run_fanout(
    parent: "Harness",
    items: list[str],
    instruction: str,
    *,
    mode: Literal["explore", "verify", "plan"] = "explore",
    agent: str | None = None,
    concurrency: int = DEFAULT_FANOUT_CONCURRENCY,
    model: Any = None,
    max_turns: int | None = None,
) -> dict[str, Any]:
    """Run a bounded parallel fan-out of isolated subagents over `items` and aggregate their concise reports."""
    from swarm.tools.subagent import run_subagent

    clean_items = [str(it).strip() for it in items if str(it).strip()][:MAX_FANOUT_ITEMS]
    if not clean_items:
        raise ValueError("Provide at least one target item for fan-out workflow.")
    clean_instr = (instruction or "").strip()
    if not clean_instr:
        raise ValueError("Provide an instruction for fan-out workflow.")

    sem = asyncio.Semaphore(max(1, min(int(concurrency), 8)))
    stops = parent.stops

    async def _one(target: str) -> dict[str, Any]:
        prompt = (
            f"Target: {target}\n\n"
            f"Instruction: {clean_instr}\n\n"
            "Focus strictly on this target and return concise findings with exact file paths and line numbers."
        )
        async with sem:
            try:
                if parent.stops != stops:           # /stop ends the helpers that work: no new one may start after it
                    raise RuntimeError("stopped")
                res = await run_subagent(
                    parent, prompt, mode=mode, agent=agent, model=model, max_turns=max_turns,
                )
            except Exception as exc:                # what the others found is kept
                return {"target": target, "sub_id": "", "steps": 0, "seconds": 0.0, "partial": True, "error": str(exc) or type(exc).__name__, "report": ""}
        return {
            "target": target,
            "sub_id": res.sub_id,
            "steps": res.steps,
            "seconds": round(res.seconds, 2),
            "partial": res.partial,
            "error": res.error,
            "report": res.report,
        }

    results = list(await asyncio.gather(*(_one(it) for it in clean_items)))
    lines = [f"# Fan-Out Workflow Report ({len(results)} target(s))"]
    for r in results:
        status = f"error: {r['error']}" if r["error"] else ("partial" if r["partial"] else "done")
        lines.append(f"\n## {r['target']} ({status} · {r['steps']} steps · {r['seconds']}s)\n{r['report']}")
    return {
        "count": len(results),
        "results": results,
        "summary": "\n".join(lines),
    }
