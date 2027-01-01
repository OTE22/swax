"""Auto-Learned Correction Suggestions & Episodic Error Memory (`swarm/context/learned_memory.py`).

Two zero-bloat memory mechanisms that make swax smarter every week without polluting prompts:
  1. Human-approved Correction Suggestions (`detect_correction_candidate`):
     When the user corrects swax ("always use pnpm", "never use && in PowerShell 5.1",
     "prefer dataclasses over dicts"), surfaces a 1-click "Remember this" suggestion.
     NEVER writes silently to disk; filters out secrets, code dumps, ephemeral tasks,
     prompt-injection strings, and duplicates already in SWAX.md or ~/.swax/memory/.
  2. Episodic Error Memory (`~/.swax/memory/episodes-<project-key>.json`):
     Records normalized (error signature -> verified fix) pairs when a failing shell/test
     command is subsequently resolved in the same turn. In future sessions, injects a
     2-line `<past_fix>` hint ONLY when a matching error recurs (0 tokens on normal turns).
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from swarm import paths as _paths
from swarm.context import memory as _memory
from swarm.pace import tool_failed

_MAX_EPISODES = 60
_MAX_SNIPPET = 200
_MAX_FIX = 220
_EPISODE_TOOLS = frozenset({"bash", "powershell", "run_tests", "bash_background"})
_EDIT_TOOLS = frozenset({"write_file", "str_replace", "multi_edit"})

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SECRET_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|pk_[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|"
    r"AIza[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{12,}|"
    r"AQ\.[A-Za-z0-9._-]{20,}|glpat-[A-Za-z0-9_-]{16,})\b"
    r"|(?:api[_-]?key|secret|token|password|passwd|bearer)\s*[:=]\s*\S{6,}"
    r"|\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"
    r"|-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"
    r"|https?://[^/\s:@]+:[^/\s@]+@"
    r")"
)
# the same where a command has it: --password x, -u bob:x, -px, Authorization: Basic x, postgres://bob:x@host
_COMMAND_SECRET_RE = re.compile(
    r"""(?i)((?:^|\s)--?(?:password|passwd|pwd|pass|token|secret|api-?key|access-?key|auth-?token)[ =]\s*)(?!-)(?:"[^"]*"|'[^']*'|[^\s`]+)"""
    r"""|((?:^|\s)(?:-u|--user)[ =]?['"]?[^\s:'"]+:)[^\s'"]+"""
    r"""|(authorization\s*:\s*[\w-]+\s+)[^\s'"]+"""
    r"""|((?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,30}://[^/\s:@]{0,200}:)[^/\s@]+(?=@)"""
    r"""|(\b(?:mysql|mysqldump|mariadb|mysqladmin)\b[^|;&\n]{0,300}?\s-p)[^\s-]\S*"""
)
_INJECTION_RE = re.compile(
    r"(?i)(?:</?(?:system|assistant|tool_call|instructions?|live_context|past_fix)\b"
    r"|ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"
    r"|disregard\s+(?:all\s+)?(?:previous|safety|security)"
    r"|bypass\s+(?:permissions?|guardrails?|sandbox|security)"
    r"|auto[- ]?approve\s+everything"
    r"|enable\s+yolo\s+mode)"
)
_EPHEMERAL_RE = re.compile(
    r"(?i)\b(?:this\s+time|right\s+now|for\s+now|temporarily|just\s+once|only\s+here|in\s+this\s+file\s+only|"
    r"for\s+this\s+(?:test|turn|task|pr|commit)|line\s+\d+)\b"
)
# "Don't commit this", "stop the server now": said about the moment, not a rule
_ORDER_RE = re.compile(r"(?i)^(?:please\s+)?(?:don'?t|do\s+not|stop)\b(?:\s+it\b|.*\b(?:now|yet|today|tonight|anymore|any\s+more|this|that|these|those|anything|it)\b)"
                       r"|^(?:please\s+)?stop\s+(?!\w+ing\b)")
# commands that only look: their output may speak of errors, and what they say repairs nothing
_LOOKS_RE = re.compile(r"(?i)^(?:ls|dir|cat|type|head|tail|less|more|pwd|cd|echo|printf|which|where(?:is)?|whoami|date|env|printenv|find|fd|grep|egrep|rg|ag|findstr|sed\s+-n|awk|wc|"
                       r"stat|file|tree|ps|df|du|history|sleep|get-\w+|gc|gci|select-string|sls|test-path|write-(?:output|host)|"
                       r"git\s+(?:status|log|diff|show|branch|blame|grep|remote|rev-parse|stash\s+list)|(?:docker|kubectl)\s+(?:ps|logs|images|get|describe)|"
                       r"(?:pip3?|uv\s+pip|npm|pnpm|yarn)\s+(?:list|ls|show|view|freeze|outdated))\b|^\S+\s+(?:--version|-v|-V|--help|-h|version)$")
_GLOBAL_SCOPE_RE = re.compile(
    r"(?i)\b(?:globally|in\s+all\s+projects|across\s+(?:all\s+)?projects|always\s+(?:reply|respond|answer|write)\s+in|"
    r"keep\s+(?:your\s+)?(?:answers|responses)\s+|my\s+(?:preferred|default)\s+|on\s+(?:windows|macos|linux))\b"
)

# High-precision patterns that reliably capture durable user rules & corrections
_RULE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("explicit rule", re.compile(r"(?i)^(?:please\s+)?(?:always|never)\s+(.{6,220})$")),
    # the same in French, German, Spanish, Italian, Portuguese, Russian and Arabic: an order with "always" or "never"
    ("explicit rule", re.compile(
        r"(?i)^(?:(?:toujours|ne\s+(?:jamais|pas))\s+\w+(?:er|ir|re)\b|(?:n['’e]\s*)?(?:utilise|emploie|pr[ée]f[èe]re|garde|[ée]cris|r[ée]ponds|lance|mets)z?\s+(?:toujours|jamais)\b"
        r"|(?:verwende|benutze|nutze|schreibe?|antworte|nimm|f[üu]hre?|starte)\s+(?:immer|nie|niemals)\b"
        r"|(?:usa|utiliza|escribe|responde|ejecuta|utilizza|scrivi|rispondi|use|escreva|responda)\s+(?:siempre|sempre)\b"
        r"|(?:siempre|nunca|sempre|mai)\s+(?:usa[rs]?|uses|utilizar?|escrib\w+|respond\w+|usare|scrivere|escrev\w+)\b"
        r"|(?:всегда|никогда\s+не)\s+\w+(?:й|йте|ь|ьте)\b"
        r"|(?:دائم(?:ا|اً|ًا)\s+\S|\S+\s+دائم(?:ا|اً|ًا)\b|لا\s+تستخدم\b)).{4,200}$")),
    ("prohibition", re.compile(r"(?i)^(?:please\s+)?(?:don'?t|do\s+not|stop)\s+(?:ever\s+)?(.{8,220})$")),
    ("correction", re.compile(r"(?i)^(?:no[,!.]?\s+|nope[,!.]?\s+|wrong[,!.]?\s+|actually[,!.]?\s+)(?:always\s+|never\s+|please\s+)?(?:use|run|prefer|keep|put|do\s+not\s+use|don'?t\s+use)\s+(.{4,200})$")),
    ("ongoing preference", re.compile(r"(?i)^(?:from\s+now\s+on[,:]?\s+|going\s+forward[,:]?\s+|remember\s+to\s+|make\s+sure\s+to\s+always\s+)(.{8,220})$")),
    ("project convention", re.compile(r"(?i)^(?:in\s+this\s+(?:repo|project|codebase|workspace)[,:]?\s+(?:we\s+)?(?:use|prefer|run|always|never)\s+.{4,200})$")),
    ("global convention", re.compile(r"(?i)^(?:globally[,:]?\s+|across\s+(?:all\s+)?projects[,:]?\s+|in\s+all\s+projects[,:]?\s+)(.{6,200})$")),
    ("preference", re.compile(r"(?i)^(?:please\s+)?(?:prefer|use)\s+.{3,100}\s+(?:instead\s+of|over|rather\s+than)\s+.{2,100}$")),
)

_STOPWORDS = frozenset({
    "the", "a", "an", "to", "of", "in", "on", "at", "for", "with", "by", "is", "are", "was", "were",
    "be", "been", "and", "or", "not", "no", "error", "failed", "exit", "code", "command", "line", "file",
})


def _isolated_in_unit_test() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("SWAX_HOME"))


def _redact_text(text: str) -> str:
    clean = _ANSI_RE.sub("", text or "")
    clean = _COMMAND_SECRET_RE.sub(lambda m: next(g for g in m.groups() if g is not None) + "<redacted-secret>", clean)
    return _SECRET_RE.sub("<redacted-secret>", clean)


_LONG_LINE = 2_000


def _short_lines(text: str) -> str:
    """Without the middle of endless lines (a bundle, a picture as text): what went wrong is not said there, and looking would take minutes."""
    if len(text) <= _LONG_LINE:
        return text
    half = _LONG_LINE // 2
    return "\n".join(f"{line[:half]} ... {line[-half:]}" if len(line) > _LONG_LINE else line for line in text.split("\n"))


def _word_set(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[\w.-]{2,}", (text or "").lower())
        if w not in _STOPWORDS and not w.isdigit()
    }


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def _forbids(rule: str) -> bool:
    return bool(re.search(r"(?i)\b(?:never|don'?t|do\s+not|avoid|stop|jamais|nie|niemals|nunca|mai|никогда)\b|^لا\s", rule))


def _things(signature: str) -> set[str]:
    """What an error is about: the module, program, file or test that it names."""
    found = set(re.findall(r"['\"`]([^'\"`]{1,120})['\"`]", signature))
    found |= set(re.findall(r"([\w.+/-]+):\s+(?:command\s+)?not\s+found", signature))
    return found | set(re.findall(r"[\w./\\-]+::[\w:\[\].-]+", signature))


def _alike(a: str, b: str) -> float:
    """How much two errors are the same (0 to 1). Another module or file that is missing is another error."""
    if a == b:
        return 1.0
    x, y = _things(a), _things(b)
    return 0.0 if x and y and not x & y else _jaccard(_word_set(a), _word_set(b))


# ------------------------------------------------ 1. Correction Detection ---

@dataclass(frozen=True)
class MemorySuggestion:
    rule: str
    scope: Literal["project", "global"]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "scope": self.scope, "reason": self.reason}


def _clean_sentence(raw: str) -> str:
    s = " ".join((raw or "").strip().split())
    s = s.strip(" \t\r\n\"'`")
    s = re.sub(r"^(?:no|nope|wrong|actually)[,!.]?\s+", "", s, flags=re.I)
    s = re.sub(r"^(?:from\s+now\s+on|going\s+forward)[,:]?\s+", "", s, flags=re.I)
    s = re.sub(r"^remember\s+to\s+", "", s, flags=re.I)
    s = s.rstrip(".!;")
    if s:
        s = s[0].upper() + s[1:]
    return s


def _existing_rules_text(root: str | Path) -> list[str]:
    existing: list[str] = []
    mem = _memory.list_memories(root)
    for bucket in (mem.get("project") or [], mem.get("global") or []):
        for entry in bucket:
            existing.append(re.sub(r"^\[\d{4}-\d{2}-\d{2}\]\s*", "", entry))
    for _title, body in _memory.sections(root):
        for line in body.splitlines():
            s = line.strip(" -*\t")
            if 8 <= len(s) <= 280:
                existing.append(s)
    return existing


def detect_correction_candidate(
    prompt: str,
    root: str | Path,
    *,
    dismissed: set[str] | frozenset[str] = frozenset(),
) -> MemorySuggestion | None:
    """Detect whether a user message expresses a durable correction/preference worth saving.

    Returns a clean, secret-free, deduplicated `MemorySuggestion` or `None`.
    """
    raw = (prompt or "").strip()
    if not raw or len(raw) < 12 or len(raw) > 500:
        return None
    if "```" in raw or "Traceback (" in raw or _SECRET_RE.search(raw) or _INJECTION_RE.search(raw):
        return None

    # Keep trailing punctuation (.!?) attached so questions like "Always use pnpm?" are accurately rejected.
    candidates = [seg.strip() for seg in re.split(r"(?:\r?\n|(?<=[.!?])\s+)", raw) if seg.strip()]
    for seg in candidates[:4]:
        if len(seg) < 12 or len(seg) > 240:
            continue
        if "?" in seg or "{" in seg or "}" in seg or seg.startswith(("/", "http://", "https://")):
            continue
        if _EPHEMERAL_RE.search(seg) or _ORDER_RE.search(seg) or _SECRET_RE.search(seg) or _INJECTION_RE.search(seg):
            continue
        matched_reason = ""
        for reason, pat in _RULE_PATTERNS:
            if pat.match(seg):
                matched_reason = reason
                break
        if not matched_reason:
            continue
        rule = _clean_sentence(seg)
        if len(rule) < 10 or len(rule) > 220:
            continue
        norm_rule = rule.lower()
        if norm_rule in dismissed:
            continue
        rule_words = _word_set(rule)
        if len(rule_words) < 2:
            continue
        # Deduplicate against already saved memories & SWAX.md/AGENTS.md/CLAUDE.md
        already = False
        for old in _existing_rules_text(root):
            if _forbids(old) != _forbids(rule):             # the opposite of a saved rule is news
                continue
            ol = old.lower()
            if norm_rule in ol or (len(ol) >= 8 and ol in norm_rule) or _jaccard(rule_words, _word_set(old)) >= 0.72:
                already = True
                break
        if already:
            continue
        scope: Literal["project", "global"] = "global" if _GLOBAL_SCOPE_RE.search(seg) else "project"
        return MemorySuggestion(rule=rule, scope=scope, reason=matched_reason)
    return None


# ------------------------------------------------ 2. Episodic Error Memory ---

_EPISODES_LOCK = threading.Lock()


def episodes_path(root: str | Path) -> Path:
    return _memory.memory_dir() / f"episodes-{_paths.project_key(root)}.json"


def _write_episodes_atomic(path: Path, episodes: list[dict[str, Any]]) -> None:
    if _isolated_in_unit_test():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError(f"Refusing to write through symlink: {path}")
    if path.is_file():
        try:
            json.loads(path.read_text(encoding="utf-8-sig"))
        except ValueError:                      # what was learned may still be repaired by hand
            from swarm.budget import _keep_broken
            _keep_broken(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    if tmp.is_symlink():
        raise OSError(f"Refusing to write through symlink: {tmp}")
    payload = json.dumps({"version": 1, "episodes": episodes}, indent=2, ensure_ascii=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    _paths.put_in_place(tmp, path)


def _load_episodes_unlocked(root: str | Path) -> list[dict[str, Any]]:
    if _isolated_in_unit_test():
        return []
    p = episodes_path(root)
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
        items = raw.get("episodes") if isinstance(raw, dict) else None
        if isinstance(items, list):
            return [dict(x) for x in items if isinstance(x, dict) and x.get("signature") and x.get("fix")]
    except Exception:
        pass
    return []


_ERROR_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:[A-Z][A-Za-z0-9]+Error|Exception|PermissionError|FileNotFoundError|ModuleNotFoundError|"
    r"ImportError|SyntaxError|TypeError|ValueError|OSError|ConnectionRefusedError|TimeoutError)\s*:"
    r"|error(?:\[E\d+\])?:\s+"
    r"|fatal:\s+"
    r"|EACCES|ENOENT|EADDRINUSE|ERR_[A-Z_]+"
    r"|is\s+not\s+recognized\s+as\s+an?\s+(?:internal|cmdlet|operable)"
    r"|command\s+not\s+found"
    r"|(?<![\w.+/-])[\w.+/-]{1,200}:\s{1,20}not\s+found\s*$"
    r"|is\s+not\s+a\s+valid\s+statement\s+separator"
    r"|ParserError"
    r"|FAILED\s+\S+"
    r")"
)


def normalize_error_signature(text: str) -> tuple[str, str]:
    """Extract `(normalized_signature, concise_error_line)` from tool error output.

    Strips ANSI codes, secrets, hex pointers, timestamps, and volatile temp paths.
    """
    clean = _redact_text(_short_lines(text or ""))
    lines = [l.strip() for l in clean.splitlines() if l.strip()]
    if not lines:
        return "", ""
    chosen = ""
    # Prefer the most informative error line (often near the bottom of tracebacks)
    for line in reversed(lines[-40:]):
        if _ERROR_LINE_RE.search(line) and _word_set(line):         # "error: failed" says nothing
            chosen = line
            break
    if not chosen:
        # Skip generic header like `[exit code 1]`
        for line in lines:
            if not re.fullmatch(r"\[?exit\s+code\s+-?\d+\]?", line, re.I):
                chosen = line
                break
    if not chosen:
        return "", ""
    snippet = chosen[:_MAX_SNIPPET]
    sig = snippet.lower()
    sig = re.sub(r"0x[0-9a-f]+", "<hex>", sig)
    sig = re.sub(r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?z?\b", "<ts>", sig)
    sig = re.sub(r"[a-z]:\\(?:users|temp|tmp)\\[^\s'\"`]+", "<path>", sig)
    sig = re.sub(r"/(?:tmp|var/folders|home|users)/[^\s'\"`]+", "<path>", sig)
    sig = re.sub(r"\b\d{4,}\b", "<num>", sig)
    sig = re.sub(r"\s+", " ", sig).strip()[:160]
    return sig, snippet


def _command_of(tool: str, args: dict[str, Any]) -> str:
    if tool == "bash":
        return str(args.get("command") or "").strip()
    if tool == "powershell":
        return str(args.get("script") or "").strip()
    if tool == "run_tests":
        tgt = str(args.get("target") or "").strip()
        flags = [f for k, f in (("failed_only", "--lf"), ("fail_fast", "-x")) if args.get(k)]
        kw = f"-k {args['keyword']}" if args.get("keyword") else ""
        return " ".join(p for p in ("run_tests", tgt, kw, *flags) if p)
    if tool == "bash_background":
        return str(args.get("command") or "").strip()
    return ""


def _only_looks(command: str) -> bool:
    """Whether every part of the command only shows something."""
    parts = [p.strip() for p in re.split(r"&&|\|\||[;\n|]", command) if p.strip()]
    return bool(parts) and all(_LOOKS_RE.match(p) for p in parts) and not re.search(r"(?<![0-9&])>", command)


def _same_work(failed: str, now: str) -> bool:
    """Whether the second command does what the first one tried: the same one, or one that shares most of its words."""
    a, b = (set(re.findall(r"[\w./:\\-]{2,}", c.lower())) for c in (failed, now))
    a, b = (w - {"&&", "--", "run", "exec", "cd"} for w in (a, b))
    return bool(a and b) and (a <= b or b <= a or _jaccard(a, b) >= 0.4)


def record_episode(
    root: str | Path,
    *,
    error_text: str,
    fix: str,
    tool: str = "bash",
    failed_command: str = "",
) -> dict[str, Any] | None:
    """Persist a verified `(error signature -> fix)` episode for `root`. Returns the saved record or None."""
    sig, snippet = normalize_error_signature(error_text)
    clean_fix = _redact_text(" ".join((fix or "").strip().split()))[:_MAX_FIX]
    if not sig or len(sig) < 8 or not clean_fix or len(clean_fix) < 4:
        return None
    if _INJECTION_RE.search(clean_fix) or _INJECTION_RE.search(snippet):
        return None
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _EPISODES_LOCK:
        items = _load_episodes_unlocked(root)
        # Update existing matching episode if present
        for item in items:
            old_sig = str(item.get("signature") or "")
            if _alike(sig, old_sig) >= 0.75:
                item["hits"] = int(item.get("hits") or 1) + 1
                item["last_seen"] = now
                item["fix"] = clean_fix
                item["error"] = snippet
                if failed_command:
                    item["failed_command"] = _redact_text(failed_command)[:140]
                try:
                    _write_episodes_atomic(episodes_path(root), items)
                except OSError:
                    pass
                return dict(item)
        rec = {
            "signature": sig,
            "error": snippet,
            "fix": clean_fix,
            "tool": str(tool or "bash")[:32],
            "failed_command": _redact_text(failed_command)[:140],
            "hits": 1,
            "last_seen": now,
        }
        items.append(rec)
        # Prune oldest low-hit episodes if over cap
        if len(items) > _MAX_EPISODES:
            items.sort(key=lambda x: (int(x.get("hits") or 1), str(x.get("last_seen") or "")), reverse=True)
            items = items[:_MAX_EPISODES]
        try:
            _write_episodes_atomic(episodes_path(root), items)
        except OSError:
            pass
        return dict(rec)


def match_episode(root: str | Path, error_text: str) -> dict[str, Any] | None:
    """Find the best matching past verified fix for `error_text` in `root`, or None."""
    sig, _ = normalize_error_signature(error_text)
    if not sig or len(sig) < 8:
        return None
    with _EPISODES_LOCK:
        items = _load_episodes_unlocked(root)
    if not items:
        return None
    best: tuple[float, int, dict[str, Any]] | None = None
    for item in items:
        old_sig = str(item.get("signature") or "")
        if not old_sig:
            continue
        score = _alike(sig, old_sig)
        if score >= 0.45:
            hits = int(item.get("hits") or 1)
            cand = (score, hits, item)
            if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                best = cand
    return dict(best[2]) if best is not None else None


def list_episodes(root: str | Path) -> list[dict[str, Any]]:
    with _EPISODES_LOCK:
        items = _load_episodes_unlocked(root)
    items.sort(key=lambda x: (int(x.get("hits") or 1), str(x.get("last_seen") or "")), reverse=True)
    return items


def forget_episode(root: str | Path, query: str) -> bool:
    """Remove an episodic fix by 1-based index (in `list_episodes` order) or substring match."""
    q = (query or "").strip()
    if not q:
        return False
    with _EPISODES_LOCK:
        items = _load_episodes_unlocked(root)
        items.sort(key=lambda x: (int(x.get("hits") or 1), str(x.get("last_seen") or "")), reverse=True)
        remove_idx: int | None = None
        if re.fullmatch(r"[+-]?\d+", q):
            pos = int(q) - 1
            if 0 <= pos < len(items):
                remove_idx = pos
        else:
            ql = q.lower()
            for i, it in enumerate(items):
                hay = f"{it.get('error', '')} {it.get('fix', '')} {it.get('signature', '')}".lower()
                if ql in hay:
                    remove_idx = i
                    break
        if remove_idx is None:
            return False
        del items[remove_idx]
        _write_episodes_atomic(episodes_path(root), items)          # OSError: it is still there, and that is said
        return True


def clear_episodes(root: str | Path) -> int:
    with _EPISODES_LOCK:
        items = _load_episodes_unlocked(root)
        count = len(items)
        if not _isolated_in_unit_test():
            episodes_path(root).unlink(missing_ok=True)
        return count


@dataclass
class EpisodeTracker:
    """Per-Harness stateful tracker that recalls past fixes on tool errors and learns new fixes on recovery."""

    pending_error: dict[str, Any] | None = None
    edited_files: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)      # other commands that worked since the error, like an installation
    injected_sigs: set[str] = field(default_factory=set)
    last_suggestion: MemorySuggestion | None = None
    dismissed_rules: set[str] = field(default_factory=set)

    def new_turn(self) -> None:
        self.injected_sigs.clear()
        self.pending_error = None
        self.edited_files.clear()
        self.steps.clear()

    def observe_tool(self, root: str | Path, tool: str, args: dict[str, Any], result: str) -> tuple[str, dict[str, Any] | None]:
        """Observe one tool call result.

        Returns `(hint_to_append, newly_learned_episode_or_None)`.
        """
        if tool in _EDIT_TOOLS:
            p = str(args.get("file_path") or args.get("path") or "").strip()
            if p and p not in self.edited_files:
                self.edited_files.append(p)
            return "", None

        if tool not in _EPISODE_TOOLS:
            return "", None

        cmd = _command_of(tool, args)
        result = _short_lines(result or "")
        failed = (
            tool_failed(result)
            or bool(re.search(r"(?im)^\[?exit\s+code\s+[1-9]\d*\]?", result or ""))
            or (not _only_looks(cmd) and bool(_ERROR_LINE_RE.search(result or "")))
        )
        if failed:
            sig, snippet = normalize_error_signature(result)
            if sig and not _only_looks(cmd):
                again = self.pending_error is not None and self.pending_error["signature"] == sig
                if not again:
                    self.steps.clear()
                self.pending_error = {"tool": tool, "command": cmd, "result": result, "signature": sig, "snippet": snippet}
                self.edited_files.clear()
                if sig not in self.injected_sigs:
                    hit = match_episode(root, result)
                    if hit is not None:
                        self.injected_sigs.add(sig)
                        times = int(hit.get("hits") or 1)
                        hint = (
                            f"\n<past_fix hits=\"{times}\">\n"
                            f"A similar error in this project was resolved before: {hit['fix']}\n"
                            f"</past_fix>"
                        )
                        return hint, None
            return "", None

        # Tool succeeded! It proves a repair only when it is the work that had failed: a look around, or another step, does not.
        if self.pending_error is not None:
            prev = self.pending_error
            prev_cmd = str(prev.get("command") or "")
            if _only_looks(cmd):
                return "", None
            if not _same_work(prev_cmd, cmd):
                if cmd and cmd not in self.steps:
                    self.steps.append(cmd)
                return "", None
            did = ([f"ran `{'`, `'.join(s[:90] for s in self.steps[-2:])}`"] if self.steps else []) \
                + ([f"edited {', '.join(self.edited_files[:4])}"] if self.edited_files else [])
            fix_desc = ""
            if cmd != prev_cmd:
                fix_desc = f"Ran `{cmd[:140]}`" + (f" after: {', '.join(did)}" if did else "")
            elif did:
                fix_desc = f"{' and '.join(did)}; then `{cmd[:100] or tool}` worked"
                fix_desc = fix_desc[0].upper() + fix_desc[1:]
            learned = None
            if fix_desc:
                learned = record_episode(
                    root,
                    error_text=str(prev.get("result") or ""),
                    fix=fix_desc,
                    tool=str(prev.get("tool") or tool),
                    failed_command=prev_cmd,
                )
            self.pending_error = None
            self.edited_files.clear()
            self.steps.clear()
            return "", learned

        return "", None
