"""Structured git inspection and safe HTTP probing tools (pure stdlib).

Runs git inside the current session's Workspace root and probes local/remote HTTP
endpoints without Windows cmd.exe quoting issues.
"""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlparse

from swarm import workspace
from swarm.security import own_git
from swarm.security.guardrails import safe_urlopen

GIT_TIMEOUT = 15
MAX_HTTP_BYTES = 200_000


def _git(*args: str) -> tuple[int, str, str]:
    ws = workspace.current()
    try:
        r = subprocess.run(
            own_git.argv(ws.root, "-c", "core.quotepath=false", *args), cwd=ws.root, capture_output=True, stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")


def git_status(path: str = "") -> str:
    """Branch, ahead/behind, and concise staged/unstaged/untracked summary, of everything or of one folder."""
    code, out, err = _git("status", "--short", "--branch", *(["--", path] if path else []))
    if code != 0:
        return f"Error: git status failed: {(err or out).strip()}"
    return out.strip() or "(clean working tree)"


_LEFT_OUT: ContextVar[Callable[[str], bool] | None] = ContextVar("swax_diff_left_out", default=None)


@contextmanager
def leaving_out(kept: Callable[[str], bool] | None) -> Iterator[None]:
    """git_diff shows nothing of the files for which `kept` is true: read_file would not show them either."""
    token = _LEFT_OUT.set(kept)
    try:
        yield
    finally:
        _LEFT_OUT.reset(token)


def _not_to_show(args: list[str], spec: list[str]) -> list[str] | str:
    """The changed files that are left out, from the top of the repository. A text: what went wrong."""
    kept = _LEFT_OUT.get()
    if kept is None:
        return []
    code, listed, err = _git(*args, "--name-status", "-z", *spec)
    top = _git("rev-parse", "--show-toplevel")[1].strip()
    if code != 0 or not top:
        return (err or listed or "git does not say where the repository begins").strip()
    words, out = listed.split("\0"), []
    while len(words) > 1:
        kind = words.pop(0)
        names = [words.pop(0) for _ in range(2 if kind[:1] in "RC" else 1) if words]       # old and new name of a file that was moved
        if any(kept(f"{top}/{n}") for n in names):
            out += names
    return out


def git_diff(path: str = "", staged: bool = False, base: str = "", max_lines: int = 300) -> str:
    """Unified git diff (working tree, staged, or against a base branch/ref such as 'main')."""
    args = ["diff"]
    if staged:
        args.append("--cached")
    if base.strip().startswith("-"):           # git would read it as an option, e.g. --output=<any file>
        return f"Error: {base.strip()!r} is not a branch or commit."
    if base.strip():
        args.append(base.strip())
    spec = ["--", path.strip()] if path.strip() else []
    hidden = _not_to_show(args, spec)
    if isinstance(hidden, str):
        return f"Error: git diff failed: {hidden}"
    if hidden:
        spec = ["--", path.strip() or ":/", *(f":(top,exclude,literal){n}" for n in hidden)]
    code, out, err = _git(*args, *spec)
    if code != 0:
        return f"Error: git diff failed: {(err or out).strip()}"
    note = f"\n[changed too, but not shown, because of a rule of the user or as they hold secrets: {', '.join(hidden[:20])}{' ...' if len(hidden) > 20 else ''}]" if hidden else ""
    if not out.strip():
        return "(no diff)" + note
    lines = out.splitlines()
    cap = max(20, min(int(max_lines), 1000))
    if len(lines) <= cap:
        return "\n".join(lines) + note
    return "\n".join(lines[:cap]) + f"\n… [{len(lines) - cap} more diff lines omitted; narrow with `path` or raise `max_lines`]" + note


def git_log(limit: int = 15, path: str = "") -> str:
    """Compact commit history (short hash, date, author, subject)."""
    n = max(1, min(int(limit), 100))
    args = ["log", f"-n{n}", "--date=short", "--pretty=format:%h  %ad  %an  %s"]
    if path.strip():
        args.extend(["--", path.strip()])
    code, out, err = _git(*args)
    if code != 0:
        return f"Error: git log failed: {(err or out).strip()}"
    return out.strip() or "(no commits)"


def http_request(url: str, method: str = "GET", headers: dict[str, str] | None = None,
                 body: str | None = None, timeout: int = 15) -> str:
    """Send an HTTP/HTTPS request (ideal for probing local dev servers or fetching JSON/text)."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return f"Error: unsupported URL scheme {parsed.scheme!r}; use http:// or https://."
    verb = (method or "GET").strip().upper()
    if verb not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
        return f"Error: unsupported HTTP method {verb!r}."

    req_headers = {"User-Agent": "swax-agent/0.1"}
    if headers:
        for k, v in headers.items():
            req_headers[str(k)] = str(v)
    data = None
    if body is not None:
        data = body.encode("utf-8")
        if not any(k.lower() == "content-type" for k in req_headers):
            stripped = body.lstrip()
            req_headers["Content-Type"] = "application/json" if stripped.startswith(("{", "[")) else "text/plain; charset=utf-8"

    req = urllib.request.Request(url.strip(), data=data, headers=req_headers, method=verb)
    wait = max(1, min(int(timeout), 60))
    try:
        with safe_urlopen(req, timeout=wait) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read(MAX_HTTP_BYTES + 1)
    except urllib.error.HTTPError as exc:
        status = exc.code
        ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        raw = exc.read(MAX_HTTP_BYTES + 1)
    except Exception as exc:
        return f"Error: HTTP request failed: {type(exc).__name__}: {exc}"

    truncated = len(raw) > MAX_HTTP_BYTES
    text = raw[:MAX_HTTP_BYTES].decode("utf-8", "replace")
    if "json" in ctype.lower():
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except Exception:
            pass
    head = f"HTTP {status} · {ctype or 'unknown'} · {len(raw[:MAX_HTTP_BYTES])} bytes"
    if truncated:
        head += " (truncated)"
    return head + ("\n\n" + text if text else "")
