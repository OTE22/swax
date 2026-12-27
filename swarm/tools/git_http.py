"""Structured git inspection and safe HTTP probing tools (pure stdlib).

Runs git inside the current session's Workspace root and probes local/remote HTTP
endpoints without Windows cmd.exe quoting issues.
"""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from urllib.parse import urlparse

from swarm import workspace
from swarm.security.guardrails import safe_urlopen

GIT_TIMEOUT = 15
MAX_HTTP_BYTES = 200_000


def _git(*args: str) -> tuple[int, str, str]:
    ws = workspace.current()
    try:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args], cwd=ws.root, capture_output=True, stdin=subprocess.DEVNULL,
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


def git_diff(path: str = "", staged: bool = False, base: str = "", max_lines: int = 300) -> str:
    """Unified git diff (working tree, staged, or against a base branch/ref such as 'main')."""
    args = ["diff"]
    if staged:
        args.append("--cached")
    if base.strip().startswith("-"):           # git would read it as an option, e.g. --output=<any file>
        return f"Error: {base.strip()!r} is not a branch or commit."
    if base.strip():
        args.append(base.strip())
    if path.strip():
        args.extend(["--", path.strip()])
    code, out, err = _git(*args)
    if code != 0:
        return f"Error: git diff failed: {(err or out).strip()}"
    if not out.strip():
        return "(no diff)"
    lines = out.splitlines()
    cap = max(20, min(int(max_lines), 1000))
    if len(lines) <= cap:
        return "\n".join(lines)
    return "\n".join(lines[:cap]) + f"\n… [{len(lines) - cap} more diff lines omitted; narrow with `path` or raise `max_lines`]"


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
