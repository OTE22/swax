"""The rules in permissions.json: read so that a mistake never takes a guard away, and understood the way other agents write them."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

KINDS = ("allow", "deny", "ask")
_ENDS = {"allow": "nothing more is allowed by it", "deny": "it forbids nothing", "ask": "swax does not ask because of it"}

_TEXT = r'"(?:[^"\\]|\\.)*"'
_STYLE = re.compile(r"\s*([A-Za-z]\w*)\s*(?:\((.*)\))?\s*", re.S)
_EVERY_SHELL = ("bash", "bash_background", "powershell")
# What Claude Code calls them: (ours when a rule forbids or asks, ours when it allows). Forbidden is every way to do it, allowed only the one that is named.
_NAMES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Bash": (_EVERY_SHELL, ("bash",)),
    "PowerShell": (_EVERY_SHELL, ("powershell",)),
    "Read": (("read_file", "grep"), ("read_file",)),
    "Edit": (("str_replace", "multi_edit", "write_file", "delete_path", "move_path"), ("str_replace", "multi_edit")),
    "MultiEdit": (("str_replace", "multi_edit", "write_file", "delete_path", "move_path"), ("str_replace", "multi_edit")),
    "Write": (("write_file", "str_replace", "multi_edit", "delete_path", "move_path"), ("write_file",)),
    "WebFetch": (("web_fetch", "open_page", "http_request"), ("web_fetch",)),
    "WebSearch": (("web_search",), ("web_search",)),
    "Glob": (("glob",), ("glob",)),
    "Grep": (("grep",), ("grep",)),
    "Task": (("task",), ("task",)),
}
_ON_FILES = {"Read", "Edit", "MultiEdit", "Write", "Glob", "Grep"}


def understood(rule: str, kind: str) -> list[str]:
    """The rule in our own words. One that is ours already stays as it is."""
    if server := re.fullmatch(r"mcp__(.+?)(?:__(.+))?", rule):
        return [f"{server[1]}_{server[2] or '*'}"]
    m = _STYLE.fullmatch(rule)
    if m is None or m[1] not in _NAMES:
        return [rule]
    tools = _NAMES[m[1]][kind == "allow"]
    inside = (m[2] or "").strip()
    if inside in ("", "*", "**"):
        return list(tools)
    if m[1] in _ON_FILES:
        targets = _files(inside)
    elif m[1] == "WebFetch":
        targets = _sites(inside, kind)
    else:
        start = re.fullmatch(r"(.*?)(?::\*| \*)", inside, re.S)      # "git push *" is git push too, and never git pushx
        targets = [start[1], f"{start[1]} *"] if start else [inside]
    return [f"{t}:{x}" for t in tools for x in targets]


def _files(pattern: str) -> list[str]:
    p = pattern.replace("\\", "/")
    if p.startswith("~/"):
        p = Path(os.path.expanduser(p)).as_posix()
    elif p.startswith("//"):
        p = p[1:]
    else:
        p = p.removeprefix("./").removeprefix("/")              # "/src" is the one of the project there
    p = re.sub(r"\*\*+", "*", p)
    return [p, p[2:]] if p.startswith("*/") and p[2:] else [p]


def _sites(inside: str, kind: str) -> list[str]:
    host = inside.partition("domain:")[2].strip()
    if not host:
        return [inside]
    if kind == "allow":                                         # not https://evil.com/?example.com
        return [f"{scheme}{host}{end}" for scheme in ("https://", "http://") for end in ("", "/*")]
    return [f"*{host}*"]


def without_comments(text: str) -> str:
    """JSON as people write it: // and # and /* */, and a comma after the last one."""
    text = re.sub(rf"({_TEXT})|//[^\n]*|#[^\n]*|/\*.*?\*/", lambda m: m[1] or "", text, flags=re.S)
    return re.sub(rf"({_TEXT})|,(?=\s*[\]}}])", lambda m: m[1] or "", text)


def read(path: Path) -> tuple[dict[str, Any], str]:
    """(what is in the file, what is wrong with it). What forbids or asks is found as far as possible also in a broken file."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}, ""
    except (OSError, UnicodeDecodeError) as exc:
        return {}, f"{path} can't be read ({type(exc).__name__}), so its rules do not count."
    if not text.strip():
        return {}, ""
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError) as exc:
        where = f"line {exc.lineno}" if isinstance(exc, json.JSONDecodeError) else "it can't be read"
        try:
            raw = json.loads(without_comments(text))
            if isinstance(raw, dict):
                return raw, ""                                  # only a comment or a comma: it is clear what is meant
        except (ValueError, RecursionError):
            pass
        raw = {}
        for kind in ("deny", "ask"):
            for part in re.finditer(rf'"{kind}"\s*:\s*(\[(?:{_TEXT}|[^"\]])*\]?|{_TEXT})', text):
                raw.setdefault(kind, []).extend(json.loads(t) for t in re.findall(_TEXT, part[1]) if _is_json(t))
        n = sum(len(v) for v in raw.values())
        return raw, (f"There is a mistake in {path} ({where}). " + (f"The {n} deny and ask rules that could be read count. " if n else "None of its deny rules count. ")
                     + "Its allow rules and its mode do not. Please repair it.")
    return (raw, "") if isinstance(raw, dict) else ({}, f"{path} is not an object like {{\"deny\": []}}, so its rules do not count.")


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except ValueError:
        return False


def listed(raw: dict[str, Any], kind: str, path: Path, problems: list[str]) -> list[str]:
    """The rules of this kind, as they are written. One text in place of a list is one rule, never its letters."""
    value = raw.get(kind)
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    if value is not None and not isinstance(value, (str, list)):
        problems.append(f"{kind!r} in {path} is not a list of rules: {_ENDS[kind]}.")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            problems.append(f"{kind!r} in {path} has something that is no rule ({json.dumps(item)[:40]}): {_ENDS[kind]}.")
        elif (rule := item.strip()) and rule not in out:
            out.append(rule)
    return out


def dead(rules: Iterable[tuple[str, str]], problem: Callable[[str], str]) -> list[str]:
    """What to tell about rules (kind, rule) that never apply."""
    return [f"The {kind} rule {rule!r} does nothing: {why}" for kind, rule in rules if (why := problem(rule))]
