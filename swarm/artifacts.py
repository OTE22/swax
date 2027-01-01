"""Live Interactive Artifacts for swax (inspired by Claude Code Artifacts).

Publish rich, versioned, live-updating visual outputs directly from a coding session:
  - HTML/CSS/JS interactive pages & dashboards
  - Markdown reports with diff syntax highlighting, tables, and interactive checklists
  - SVG graphics with zoom/pan controls
  - Mermaid diagrams rendered offline as crisp inline SVGs + toggleable source
  - JSON/data dashboards with live search, sortable tables, and collapsible tree view

Every update to an existing `artifact_id` creates a new version (`v1`, `v2`, ...) at the
same URL, persists version history under `~/.swax/artifacts/<project_key>/<artifact_id>/`,
emits an `artifact_updated` event on `Hub.events` for live SSE reload in place, and
supports non-destructive rollback to any earlier version plus standalone HTML export.

Security model (WebCockpit):
  - The viewer shell (`/artifacts/<id>`) frames `/artifacts/<id>/frame?v=<N>` inside
    `<iframe sandbox="allow-scripts">` (NO `allow-same-origin`).
  - `/artifacts/<id>/frame` also sends `Content-Security-Policy: sandbox allow-scripts;
    default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:`.
  - Artifact scripts run in an opaque unique origin (`null`) and cannot read WebCockpit
    cookies, cannot call `/api/prompt` or `/api/perm`, and cannot make outbound requests.
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import re
import shutil
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Literal
from urllib.parse import quote

from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from swarm import paths as _paths

if TYPE_CHECKING:
    from swarm.hub import Hub

ArtifactKind = Literal["html", "markdown", "svg", "mermaid", "json"]
VALID_KINDS: tuple[str, ...] = ("html", "markdown", "svg", "mermaid", "json")
KIND_ALIASES: dict[str, str] = {
    "html": "html",
    "htm": "html",
    "markdown": "markdown",
    "md": "markdown",
    "svg": "svg",
    "mermaid": "mermaid",
    "mmd": "mermaid",
    "json": "json",
    "data": "json",
}
KIND_EXT: dict[str, str] = {
    "html": ".html",
    "markdown": ".md",
    "svg": ".svg",
    "mermaid": ".mmd",
    "json": ".json",
}
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024  # 2 MiB per version
_ID_RE = re.compile(r"[^a-z0-9_-]+")
_change_lock = threading.RLock()
ARTIFACT_TOOL_NAMES = ["publish_artifact", "list_artifacts", "rollback_artifact"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_kind(kind: str) -> str:
    k = KIND_ALIASES.get((kind or "html").strip().lower())
    if not k:
        raise ValueError(f"Unsupported artifact kind {kind!r}. Choose one of: {', '.join(VALID_KINDS)}")
    return k


def normalize_id(raw: str, fallback: str = "artifact") -> str:
    slug = _ID_RE.sub("-", (raw or "").strip().lower()).strip("-_")[:64]
    if not slug:
        slug = _ID_RE.sub("-", (fallback or "artifact").strip().lower()).strip("-_")[:64]
    return slug or "artifact"


@dataclass
class ArtifactVersion:
    version: int
    kind: str
    title: str
    filename: str
    summary: str = ""
    author: str = "main"
    created_at: str = field(default_factory=_utc_now)
    size_bytes: int = 0
    content_sha256: str = ""
    rollback_from: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "kind": self.kind,
            "title": self.title,
            "filename": self.filename,
            "summary": self.summary,
            "author": self.author,
            "created_at": self.created_at,
            "size_bytes": self.size_bytes,
            "content_sha256": self.content_sha256,
            "rollback_from": self.rollback_from,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtifactVersion:
        return cls(
            version=int(data["version"]),
            kind=str(data.get("kind") or "html"),
            title=str(data.get("title") or "Untitled"),
            filename=str(data.get("filename") or f"v{int(data['version'])}.html"),
            summary=str(data.get("summary") or ""),
            author=str(data.get("author") or "main"),
            created_at=str(data.get("created_at") or ""),
            size_bytes=int(data.get("size_bytes") or 0),
            content_sha256=str(data.get("content_sha256") or ""),
            rollback_from=int(data["rollback_from"]) if data.get("rollback_from") is not None else None,
        )


@dataclass
class ArtifactRecord:
    artifact_id: str
    title: str
    kind: str
    current_version: int
    versions: list[ArtifactVersion] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)
    author: str = "main"

    def version_info(self, version: int | None = None) -> ArtifactVersion:
        target = self.current_version if version is None else int(version)
        for v in self.versions:
            if v.version == target:
                return v
        raise KeyError(f"Artifact {self.artifact_id!r} has no version v{target}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "title": self.title,
            "kind": self.kind,
            "current_version": self.current_version,
            "versions": [v.to_dict() for v in self.versions],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "author": self.author,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtifactRecord:
        versions = [ArtifactVersion.from_dict(v) for v in (data.get("versions") or [])]
        versions.sort(key=lambda v: v.version)
        cur = int(data.get("current_version") or (versions[-1].version if versions else 1))
        return cls(
            artifact_id=str(data["artifact_id"]),
            title=str(data.get("title") or data["artifact_id"]),
            kind=str(data.get("kind") or (versions[-1].kind if versions else "html")),
            current_version=cur,
            versions=versions,
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            author=str(data.get("author") or "main"),
        )


class ArtifactStore:
    """Disk-backed versioned artifact store scoped to a project workspace."""

    def __init__(self, root: str | Path | None = None, hub: Hub | None = None):
        self.root = Path(root).resolve() if root is not None else Path.cwd().resolve()
        self.hub = hub

    @property
    def store_dir(self) -> Path:
        return _paths.project_artifacts_dir(self.root)

    def _artifact_dir(self, artifact_id: str) -> Path:
        clean = normalize_id(artifact_id)
        if clean != artifact_id:
            raise ValueError(f"Invalid artifact_id {artifact_id!r}")
        base = self.store_dir.resolve()
        target = (base / clean).resolve()
        target.relative_to(base)
        return target

    def _meta_path(self, artifact_id: str) -> Path:
        return self._artifact_dir(artifact_id) / "meta.json"

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        if self.hub is not None:
            try:
                self.hub.events.publish("artifacts", kind, data)
            except Exception:
                pass

    @contextmanager
    def _changing(self) -> Iterator[None]:
        """One after the other: agents, windows and the web page would overwrite each other's versions."""
        from swarm.budget import _file_lock
        with _change_lock, _file_lock(self.store_dir / "index"):
            yield

    def _load(self, folder: Path) -> ArtifactRecord | None:
        """The record of this artifact. If its index has a mistake, it is made again from the versions that are there."""
        from swarm.auth import _read_object
        raw = _read_object(folder / "meta.json")
        if raw == {} and not (folder / "meta.json").is_file():
            return None
        try:
            rec = ArtifactRecord.from_dict(raw or {})
            if rec.versions:
                return rec
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        kinds, versions = {ext: kind for kind, ext in KIND_EXT.items()}, []
        for f in folder.iterdir():
            if (m := re.fullmatch(r"v([0-9]{1,9})(\.[a-z]+)", f.name)) and m[2] in kinds:
                made = f.stat()
                versions.append(ArtifactVersion(
                    int(m[1]), kinds[m[2]], folder.name, f.name, size_bytes=made.st_size,
                    created_at=datetime.fromtimestamp(made.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        if not versions:
            return None
        versions.sort(key=lambda v: v.version)
        last = versions[-1]
        return ArtifactRecord(folder.name, folder.name, last.kind, last.version, versions, versions[0].created_at, last.created_at)

    def get(self, artifact_id: str) -> ArtifactRecord | None:
        clean = normalize_id(artifact_id)
        if clean != artifact_id:
            return None
        try:
            return self._load(self.store_dir / clean)
        except OSError:
            return None

    def list_all(self) -> list[ArtifactRecord]:
        base = self.store_dir
        if not base.is_dir():
            return []
        records: list[ArtifactRecord] = []
        for child in base.iterdir():
            try:
                if child.is_dir() and (rec := self._load(child)) is not None:
                    records.append(rec)
            except OSError:
                continue
        records.sort(key=lambda r: (r.updated_at, r.artifact_id), reverse=True)
        return records

    def publish(
        self,
        title: str,
        content: str,
        *,
        kind: str = "html",
        artifact_id: str = "",
        summary: str = "",
        author: str = "main",
        rollback_from: int | None = None,
    ) -> ArtifactRecord:
        norm_kind = normalize_kind(kind)
        # half a character (from a cut emoji) can't be saved: it becomes the sign for an unknown one
        title_clean, text, summary, author = (
            str(t or "").encode("utf-16", "surrogatepass").decode("utf-16", "replace") for t in (title, content, summary, author))
        title_clean = title_clean.strip() or "Untitled Artifact"
        if not text.strip() and rollback_from is None:
            raise ValueError("The content is empty.")
        raw_bytes = text.encode("utf-8")
        if len(raw_bytes) > MAX_ARTIFACT_BYTES:
            raise ValueError(
                f"Artifact content exceeds maximum size ({len(raw_bytes):,} > {MAX_ARTIFACT_BYTES:,} bytes)."
            )
        if norm_kind == "json":
            try:
                json.loads(text)
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"Invalid JSON artifact content: {exc}") from exc

        with self._changing():
            if artifact_id.strip():
                aid = normalize_id(artifact_id)
                existing = self.get(aid)
            else:
                base_slug = normalize_id(title_clean, fallback="artifact")
                aid = base_slug
                n = 2
                while self.get(aid) is not None:
                    aid = f"{base_slug}-{n}"
                    n += 1
                existing = None

            now = _utc_now()
            ver_num = max((v.version for v in existing.versions), default=0) + 1 if existing else 1
            filename = f"v{ver_num}{KIND_EXT[norm_kind]}"
            digest = hashlib.sha256(raw_bytes).hexdigest()

            ver = ArtifactVersion(
                version=ver_num,
                kind=norm_kind,
                title=title_clean,
                filename=filename,
                summary=(summary or "").strip(),
                author=(author or "main").strip(),
                created_at=now,
                size_bytes=len(raw_bytes),
                content_sha256=digest,
                rollback_from=rollback_from,
            )

            adir = self._artifact_dir(aid)
            _paths.write_private(adir / filename, raw_bytes)

            if existing is None:
                record = ArtifactRecord(
                    artifact_id=aid,
                    title=title_clean,
                    kind=norm_kind,
                    current_version=ver_num,
                    versions=[ver],
                    created_at=now,
                    updated_at=now,
                    author=ver.author,
                )
            else:
                existing.title = title_clean
                existing.kind = norm_kind
                existing.current_version = ver_num
                existing.updated_at = now
                existing.versions.append(ver)
                record = existing

            _paths.write_private(self._meta_path(aid), json.dumps(record.to_dict(), indent=2))
        self._emit(
            "artifact_updated",
            {
                "artifact_id": record.artifact_id,
                "title": record.title,
                "kind": record.kind,
                "version": record.current_version,
                "summary": ver.summary,
                "author": ver.author,
                "rollback_from": rollback_from,
            },
        )
        return record

    def read_content(self, artifact_id: str, version: int | None = None) -> tuple[ArtifactRecord, ArtifactVersion, str]:
        record = self.get(artifact_id)
        if record is None:
            raise LookupError(f"Unknown artifact {artifact_id!r}")
        ver = record.version_info(version)
        if not re.fullmatch(r"v[0-9]+\.[a-z]+", ver.filename):
            raise LookupError(f"Missing content file for {artifact_id!r} v{ver.version}")
        fpath = self._artifact_dir(record.artifact_id) / ver.filename
        if not fpath.is_file():
            raise LookupError(f"Missing content file for {artifact_id!r} v{ver.version}")
        return record, ver, fpath.read_text(encoding="utf-8")

    def rollback(self, artifact_id: str, version: int, *, author: str = "user") -> ArtifactRecord:
        record, ver, content = self.read_content(artifact_id, version=int(version))
        return self.publish(
            title=ver.title,
            content=content,
            kind=ver.kind,
            artifact_id=record.artifact_id,
            summary=f"Rolled back to v{ver.version}",
            author=author,
            rollback_from=ver.version,
        )

    def delete(self, artifact_id: str) -> bool:
        record = self.get(artifact_id)
        if record is None:
            return False
        with self._changing():
            shutil.rmtree(self._artifact_dir(record.artifact_id))
        self._emit("artifact_deleted", {"artifact_id": record.artifact_id})
        return True

    def export_html(
        self,
        artifact_id: str,
        dest: str | Path | None = None,
        *,
        version: int | None = None,
        force: bool = False,
    ) -> Path:
        """`force`: also over a file that is no earlier export of this artifact."""
        from swarm.security import commands as _commands

        record, ver, content = self.read_content(artifact_id, version=version)
        rendered = render_artifact_document(record, ver, content)
        if dest is not None:
            dest_s = str(dest)
            if "\0" in dest_s:
                raise ValueError("Invalid export path")
            out = Path(dest_s).expanduser()
            if not out.is_absolute():
                out = (self.root / out).resolve()
            else:
                out = out.resolve()
            if _commands.is_secret(out.name) or ".git" in out.parts:
                raise ValueError(f"Refusing to overwrite sensitive or git path: {out}")
            if out.is_dir():
                out = out / f"{record.artifact_id}-v{ver.version}.html"
            if out.exists() and not force and not self._is_export(out, record):
                raise FileExistsError(f"{out} is there already and is not an export of this artifact. Take another name, or add --force to replace it")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(rendered, encoding="utf-8")
        else:
            out = self._artifact_dir(record.artifact_id) / f"{record.artifact_id}-v{ver.version}.export.html"
            _paths.write_private(out, rendered)
        return out

    def _is_export(self, file: Path, record: ArtifactRecord) -> bool:
        try:
            there = "\n".join(file.read_text(encoding="utf-8").splitlines())
        except (OSError, ValueError):
            return False
        for v in reversed(record.versions):
            try:
                if "\n".join(render_artifact_document(record, *self.read_content(record.artifact_id, v.version)[1:]).splitlines()) == there:
                    return True
            except (LookupError, OSError, ValueError):
                continue
        return False


# ── Safe Self-Contained Renderers ─────────────────────────────────────────────────────────────

_BASE_DOC_CSS = """
  :root {
    --bg:#0b0f17; --surface:#121826; --surface2:#172033; --border:#243045;
    --fg:#e5e7eb; --muted:#94a3b8; --accent:#38bdf8; --green:#22c55e;
    --red:#ef4444; --yellow:#facc15; --purple:#c084fc;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; padding:24px 28px; background:var(--bg); color:var(--fg);
    font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
    line-height:1.6;
  }
  .wrap { max-width:1080px; margin:0 auto; }
  h1,h2,h3,h4 { color:#f8fafc; margin-top:1.4em; margin-bottom:.5em; line-height:1.25; }
  h1 { font-size:1.75rem; border-bottom:1px solid var(--border); padding-bottom:.4em; margin-top:0; }
  h2 { font-size:1.3rem; color:var(--accent); }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  code {
    background:#1a2235; border:1px solid var(--border); border-radius:5px;
    padding:1px 5px; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:.88em;
  }
  pre {
    background:#0d1320; border:1px solid var(--border); border-radius:10px;
    padding:14px 16px; overflow-x:auto; font-size:13px; line-height:1.5;
  }
  pre code { background:none; border:none; padding:0; }
  blockquote {
    margin:1em 0; padding:10px 16px; border-left:3px solid var(--accent);
    background:var(--surface); border-radius:0 8px 8px 0; color:var(--muted);
  }
  table { width:100%; border-collapse:collapse; margin:1em 0; font-size:14px; }
  th, td { border:1px solid var(--border); padding:8px 12px; text-align:left; }
  th { background:var(--surface2); color:#f1f5f9; font-weight:600; }
  tr:nth-child(even) td { background:rgba(255,255,255,0.02); }
  hr { border:none; border-top:1px solid var(--border); margin:1.6em 0; }
  .diff-add { display:block; background:rgba(34,197,94,0.16); color:#86efac; padding:0 6px; margin:0 -6px; }
  .diff-del { display:block; background:rgba(239,68,68,0.16); color:#fca5a5; padding:0 6px; margin:0 -6px; }
  .diff-hunk { display:block; background:rgba(56,189,248,0.14); color:#7dd3fc; padding:0 6px; margin:0 -6px; }
  .task-item { list-style:none; margin-left:-1.3em; display:flex; align-items:center; gap:8px; }
  .task-item input[type=checkbox] { accent-color:var(--green); width:15px; height:15px; cursor:pointer; }
  .task-item.done span { text-decoration:line-through; color:var(--muted); }
  .progress-bar {
    display:flex; align-items:center; gap:10px; margin:0 0 18px; padding:10px 14px;
    background:var(--surface); border:1px solid var(--border); border-radius:10px; font-size:13px;
  }
  .progress-track { flex:1; height:8px; background:#1e293b; border-radius:999px; overflow:hidden; }
  .progress-fill { height:100%; background:linear-gradient(90deg,var(--accent),var(--green)); transition:width .2s; }
"""


def _safe_href(url: str) -> str:
    u = url.strip()
    if u.startswith(("http://", "https://", "#", "mailto:")):
        return _html.escape(u, quote=True)
    return "#"


def _inline_md(text: str) -> str:
    # Escape HTML first, then apply inline markdown patterns safely
    s = _html.escape(text)
    codes: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        codes.append(f"<code>{m.group(1)}</code>")
        return f"\x00CODE{len(codes) - 1}\x00"

    s = re.sub(r"`([^`]+)`", _stash_code, s)
    s = re.sub(
        r"\[([^\]]+)\]\(([^)]+)\)",
        lambda m: f'<a href="{_safe_href(_html.unescape(m.group(2)))}" target="_blank" rel="noopener noreferrer">{m.group(1)}</a>',
        s,
    )
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", s)
    for i, c in enumerate(codes):
        s = s.replace(f"\x00CODE{i}\x00", c)
    return s


def _render_markdown_body(md: str) -> tuple[str, int, int]:
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    in_ul = False
    in_ol = False
    total_tasks = 0
    done_tasks = 0

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Fenced code block
        if stripped.startswith("```"):
            close_lists()
            lang = stripped[3:].strip().lower()
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1
            if lang == "diff" or (
                not lang
                and any(cl.startswith("@@ ") for cl in code_lines)
                and any(cl.startswith(("+", "-")) for cl in code_lines)
            ):
                rendered_lines = []
                for cl in code_lines:
                    esc = _html.escape(cl) or " "
                    if cl.startswith("+") and not cl.startswith("+++"):
                        rendered_lines.append(f'<span class="diff-add">{esc}</span>')
                    elif cl.startswith("-") and not cl.startswith("---"):
                        rendered_lines.append(f'<span class="diff-del">{esc}</span>')
                    elif cl.startswith("@@"):
                        rendered_lines.append(f'<span class="diff-hunk">{esc}</span>')
                    else:
                        rendered_lines.append(f"<span>{esc}</span>")
                out.append(f'<pre class="diff"><code>{"".join(rendered_lines)}</code></pre>')
            else:
                out.append(f'<pre><code class="lang-{_html.escape(lang)}">{_html.escape(chr(10).join(code_lines))}</code></pre>')
            continue

        if not stripped:
            close_lists()
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"([-*_])\1{2,}", stripped):
            close_lists()
            out.append("<hr />")
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if hm:
            close_lists()
            lvl = len(hm.group(1))
            out.append(f"<h{lvl}>{_inline_md(hm.group(2))}</h{lvl}>")
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            close_lists()
            q_lines = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append(f"<blockquote>{'<br/>'.join(_inline_md(ql) for ql in q_lines)}</blockquote>")
            continue

        # GFM Table
        if "|" in stripped and i + 1 < n and re.match(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$", lines[i + 1]):
            close_lists()
            headers = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i].strip():
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            th = "".join(f"<th>{_inline_md(h)}</th>" for h in headers)
            tb = "".join(
                "<tr>" + "".join(f"<td>{_inline_md(c)}</td>" for c in row) + "</tr>"
                for row in rows
            )
            out.append(f"<table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table>")
            continue

        # Task list item
        tm = re.match(r"^[-*]\s+\[([ xX])\]\s+(.*)$", stripped)
        if tm:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            checked = tm.group(1).lower() == "x"
            total_tasks += 1
            if checked:
                done_tasks += 1
            cls = "task-item done" if checked else "task-item"
            chk = " checked" if checked else ""
            out.append(
                f'<li class="{cls}"><input type="checkbox"{chk} /><span>{_inline_md(tm.group(2))}</span></li>'
            )
            i += 1
            continue

        # Bullet list
        bm = re.match(r"^[-*+]\s+(.*)$", stripped)
        if bm:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{_inline_md(bm.group(1))}</li>")
            i += 1
            continue

        # Numbered list
        om = re.match(r"^\d+\.\s+(.*)$", stripped)
        if om:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{_inline_md(om.group(1))}</li>")
            i += 1
            continue

        # Paragraph
        close_lists()
        p_lines = [stripped]
        i += 1
        while (
            i < n
            and lines[i].strip()
            and not lines[i].strip().startswith(("```", "#", ">", "- ", "* ", "+ "))
            and not re.match(r"^\d+\.\s+", lines[i].strip())
        ):
            p_lines.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_inline_md(' '.join(p_lines))}</p>")

    close_lists()
    return "\n".join(out), total_tasks, done_tasks


def _render_markdown_doc(title: str, md: str) -> str:
    body, total, done = _render_markdown_body(md)
    progress_html = ""
    if total > 0:
        pct = int(round((done / total) * 100))
        progress_html = (
            '<div class="progress-bar">'
            f'<strong id="progText">{done}/{total} tasks completed ({pct}%)</strong>'
            f'<div class="progress-track"><div class="progress-fill" id="progFill" style="width:{pct}%"></div></div>'
            "</div>"
        )
    script = ""
    if total > 0:
        script = """<script>
document.querySelectorAll('.task-item input[type=checkbox]').forEach(cb => {
  cb.addEventListener('change', () => {
    cb.closest('.task-item').classList.toggle('done', cb.checked);
    const all = document.querySelectorAll('.task-item input[type=checkbox]');
    const d = Array.from(all).filter(x => x.checked).length;
    const pct = all.length ? Math.round((d / all.length) * 100) : 0;
    const t = document.getElementById('progText');
    const f = document.getElementById('progFill');
    if (t) t.textContent = `${d}/${all.length} tasks completed (${pct}%)`;
    if (f) f.style.width = pct + '%';
  });
});
</script>"""
    return (
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'/>"
        f"<title>{_html.escape(title)}</title><style>{_BASE_DOC_CSS}</style></head>"
        f"<body><div class='wrap'>{progress_html}{body}</div>{script}</body></html>"
    )


_SVG_SCRIPT_RE = re.compile(r"<\s*script\b[^>]*>[\s\S]*?<\s*/\s*script\s*>", re.IGNORECASE)
_SVG_EVENT_RE = re.compile(r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
_SVG_JS_HREF_RE = re.compile(r"""(xlink:href|href)\s*=\s*(["'])\s*javascript:[^"']*\2""", re.IGNORECASE)


def _sanitize_svg(svg_text: str) -> str:
    clean = _SVG_SCRIPT_RE.sub("", svg_text)
    clean = _SVG_EVENT_RE.sub("", clean)
    clean = _SVG_JS_HREF_RE.sub(r'\1="#"', clean)
    return clean


def _render_svg_doc(title: str, svg_text: str) -> str:
    svg_text = _sanitize_svg(svg_text)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{_html.escape(title)}</title>
<style>
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:#0b0f17; color:#e5e7eb; font-family:Inter,system-ui,sans-serif; display:flex; flex-direction:column; height:100vh; }}
  .bar {{ display:flex; gap:8px; align-items:center; padding:8px 14px; background:#121826; border-bottom:1px solid #1f2937; font-size:12px; }}
  .bar button {{ background:#1e293b; color:#e5e7eb; border:1px solid #334155; border-radius:6px; padding:4px 10px; cursor:pointer; font:inherit; }}
  .bar button:hover {{ background:#334155; }}
  .stage {{ flex:1; overflow:auto; display:flex; align-items:center; justify-content:center; padding:24px;
            background-image:radial-gradient(#1f2937 1px, transparent 1px); background-size:20px 20px; }}
  #canvas {{ transform-origin:center center; transition:transform .12s ease; }}
  #canvas svg {{ max-width:none; height:auto; display:block; }}
</style>
</head>
<body>
<div class="bar">
  <strong>SVG Preview</strong>
  <button id="zOut">−</button>
  <button id="zReset">100%</button>
  <button id="zIn">+</button>
  <span id="zLbl" style="color:#94a3b8">100%</span>
</div>
<div class="stage"><div id="canvas">{svg_text}</div></div>
<script>
let zoom = 1;
const canvas = document.getElementById('canvas');
const lbl = document.getElementById('zLbl');
function apply(){{ canvas.style.transform = `scale(${{zoom}})`; lbl.textContent = Math.round(zoom*100) + '%'; }}
document.getElementById('zIn').onclick = () => {{ zoom = Math.min(4, zoom + 0.2); apply(); }};
document.getElementById('zOut').onclick = () => {{ zoom = Math.max(0.2, zoom - 0.2); apply(); }};
document.getElementById('zReset').onclick = () => {{ zoom = 1; apply(); }};
</script>
</body>
</html>"""


def _parse_mermaid_node(token: str) -> tuple[str, str, str]:
    t = token.strip()
    m = re.match(r"^([A-Za-z0-9_.-]+)\s*(?:\(\((.*?)\)\)|\{\{(.*?)\}\}|\{(.*?)\}|\(\[(.*?)\]\)|\((.*?)\)|\[(.*?)\])?$", t)
    if not m:
        return t, t, "rect"
    nid = m.group(1)
    if m.group(2) is not None:
        return nid, m.group(2).strip('"'), "circle"
    if m.group(3) is not None or m.group(4) is not None:
        return nid, (m.group(3) or m.group(4)).strip('"'), "diamond"
    if m.group(5) is not None or m.group(6) is not None:
        return nid, (m.group(5) or m.group(6)).strip('"'), "round"
    if m.group(7) is not None:
        return nid, m.group(7).strip('"'), "rect"
    return nid, nid, "rect"


def _mermaid_to_offline_svg(src: str) -> str:
    """Zero-dependency offline SVG renderer for Mermaid flowcharts & sequence diagrams."""
    lines = [ln.strip() for ln in src.replace("\r\n", "\n").splitlines() if ln.strip() and not ln.strip().startswith("%%")]
    if not lines:
        return ""
    header = lines[0].lower()

    # Sequence diagram support
    if header.startswith("sequencediagram"):
        actors: list[str] = []
        msgs: list[tuple[str, str, str, bool]] = []
        for ln in lines[1:]:
            pm = re.match(r"^(?:participant|actor)\s+([A-Za-z0-9_.-]+)", ln, re.I)
            if pm and pm.group(1) not in actors:
                actors.append(pm.group(1))
                continue
            mm = re.match(r"^([A-Za-z0-9_.-]+)\s*(->>|-->>|->|-->)\s*([A-Za-z0-9_.-]+)\s*:\s*(.*)$", ln)
            if mm:
                a, arrow, b, label = mm.group(1), mm.group(2), mm.group(3), mm.group(4).strip()
                if a not in actors:
                    actors.append(a)
                if b not in actors:
                    actors.append(b)
                msgs.append((a, b, label, arrow.startswith("--")))
        if not actors:
            return ""
        col_w = 180
        pad_x = 90
        width = max(460, pad_x * 2 + (len(actors) - 1) * col_w)
        height = max(220, 120 + len(msgs) * 52)
        xs = {a: pad_x + idx * col_w for idx, a in enumerate(actors)}
        parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">',
            '<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
            '<path d="M0,1 L9,5 L0,9 z" fill="#38bdf8"/></marker></defs>',
        ]
        for a, x in xs.items():
            parts.append(f'<line x1="{x}" y1="54" x2="{x}" y2="{height - 24}" stroke="#334155" stroke-dasharray="5,5" stroke-width="1.5"/>')
            parts.append(f'<rect x="{x - 62}" y="16" width="124" height="36" rx="8" fill="#172033" stroke="#38bdf8" stroke-width="1.5"/>')
            parts.append(f'<text x="{x}" y="39" text-anchor="middle" fill="#f8fafc" font-size="13" font-family="Inter,sans-serif" font-weight="600">{_html.escape(a)}</text>')
        for idx, (a, b, label, dashed) in enumerate(msgs):
            y = 92 + idx * 50
            x1, x2 = xs[a], xs[b]
            dash = ' stroke-dasharray="6,4"' if dashed else ""
            parts.append(f'<line x1="{x1}" y1="{y}" x2="{x2}" y2="{y}" stroke="#38bdf8" stroke-width="2"{dash} marker-end="url(#arr)"/>')
            mx = (x1 + x2) / 2
            parts.append(f'<text x="{mx}" y="{y - 8}" text-anchor="middle" fill="#cbd5e1" font-size="12" font-family="Inter,sans-serif">{_html.escape(label[:48])}</text>')
        parts.append("</svg>")
        return "\n".join(parts)

    # Flowchart / Graph support (TD / TB / LR / RL)
    horizontal = any(d in header for d in (" lr", " rl"))
    nodes: dict[str, tuple[str, str]] = {}
    edges: list[tuple[str, str, str]] = []
    edge_re = re.compile(r"^(.+?)\s*(?:-->|==>|-.->|---)\s*(?:\|([^|]+)\|\s*)?(.+)$")
    for ln in lines[1:]:
        if ln.lower().startswith(("subgraph", "end", "classdef", "style", "class ")):
            continue
        em = edge_re.match(ln)
        if em:
            a_id, a_lbl, a_sh = _parse_mermaid_node(em.group(1))
            b_id, b_lbl, b_sh = _parse_mermaid_node(em.group(3))
            lbl = (em.group(2) or "").strip()
            if a_id not in nodes or a_lbl != a_id:
                nodes[a_id] = (a_lbl, a_sh)
            if b_id not in nodes or b_lbl != b_id:
                nodes[b_id] = (b_lbl, b_sh)
            edges.append((a_id, b_id, lbl))
    if not nodes:
        return ""

    # Layered topological placement
    indeg = {k: 0 for k in nodes}
    adj: dict[str, list[str]] = {k: [] for k in nodes}
    for a, b, _ in edges:
        adj[a].append(b)
        indeg[b] = indeg.get(b, 0) + 1
    layer: dict[str, int] = {}
    queue = [k for k, d in indeg.items() if d == 0] or [next(iter(nodes))]
    for k in queue:
        layer[k] = 0
    idx = 0
    while idx < len(queue):
        cur = queue[idx]
        idx += 1
        for nxt in adj.get(cur, []):
            cand = layer[cur] + 1
            if nxt not in layer or cand > layer[nxt]:
                if cand < len(nodes):
                    layer[nxt] = cand
                    queue.append(nxt)
    for k in nodes:
        layer.setdefault(k, 0)
    by_layer: dict[int, list[str]] = {}
    for k, lv in layer.items():
        by_layer.setdefault(lv, []).append(k)

    box_w, box_h = 168, 48
    gap_x, gap_y = 64, 56
    coords: dict[str, tuple[float, float]] = {}
    max_x = max_y = 0.0
    for lv in sorted(by_layer):
        items = by_layer[lv]
        for pos, nid in enumerate(items):
            if horizontal:
                x = 40 + lv * (box_w + gap_x)
                y = 40 + pos * (box_h + gap_y)
            else:
                x = 40 + pos * (box_w + gap_x)
                y = 40 + lv * (box_h + gap_y)
            coords[nid] = (x, y)
            max_x = max(max_x, x + box_w + 40)
            max_y = max(max_y, y + box_h + 40)

    w = int(max(420, max_x))
    h = int(max(200, max_y))
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">',
        '<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M0,1 L9,5 L0,9 z" fill="#38bdf8"/></marker></defs>',
    ]
    for a, b, lbl in edges:
        x1, y1 = coords[a]
        x2, y2 = coords[b]
        if horizontal:
            sx, sy, ex, ey = x1 + box_w, y1 + box_h / 2, x2, y2 + box_h / 2
        else:
            sx, sy, ex, ey = x1 + box_w / 2, y1 + box_h, x2 + box_w / 2, y2
        cx1, cy1 = (sx + ex) / 2, sy if horizontal else (sy + ey) / 2
        cx2, cy2 = (sx + ex) / 2, ey if horizontal else (sy + ey) / 2
        parts.append(
            f'<path d="M{sx:.1f},{sy:.1f} C{cx1:.1f},{cy1:.1f} {cx2:.1f},{cy2:.1f} {ex:.1f},{ey:.1f}" '
            f'fill="none" stroke="#38bdf8" stroke-width="2" marker-end="url(#arr)"/>'
        )
        if lbl:
            mx, my = (sx + ex) / 2, (sy + ey) / 2 - 6
            parts.append(
                f'<text x="{mx:.1f}" y="{my:.1f}" text-anchor="middle" fill="#facc15" font-size="11" '
                f'font-family="Inter,sans-serif" font-weight="600">{_html.escape(lbl[:28])}</text>'
            )
    for nid, (lbl, shape) in nodes.items():
        x, y = coords[nid]
        cx, cy = x + box_w / 2, y + box_h / 2
        if shape == "diamond":
            pts = f"{cx:.1f},{y:.1f} {x + box_w:.1f},{cy:.1f} {cx:.1f},{y + box_h:.1f} {x:.1f},{cy:.1f}"
            parts.append(f'<polygon points="{pts}" fill="#1e1b4b" stroke="#c084fc" stroke-width="1.8"/>')
        elif shape == "circle":
            parts.append(f'<ellipse cx="{cx:.1f}" cy="{cy:.1f}" rx="{box_w/2:.1f}" ry="{box_h/2:.1f}" fill="#052e16" stroke="#22c55e" stroke-width="1.8"/>')
        else:
            rx = "22" if shape == "round" else "10"
            parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{box_w}" height="{box_h}" rx="{rx}" fill="#172033" stroke="#38bdf8" stroke-width="1.6"/>')
        parts.append(
            f'<text x="{cx:.1f}" y="{cy + 4:.1f}" text-anchor="middle" fill="#f8fafc" font-size="12.5" '
            f'font-family="Inter,sans-serif" font-weight="600">{_html.escape(lbl[:24])}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def _render_mermaid_doc(title: str, src: str) -> str:
    svg = _mermaid_to_offline_svg(src)
    diagram_block = (
        f'<div class="diagram">{svg}</div>'
        if svg
        else '<div class="muted" style="padding:16px">Diagram source preview (flowchart &amp; sequence diagrams render visually offline).</div>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{_html.escape(title)}</title>
<style>
  {_BASE_DOC_CSS}
  .toolbar {{ display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; }}
  .toolbar button {{ background:#1e293b; color:#e5e7eb; border:1px solid #334155; border-radius:8px; padding:6px 12px; cursor:pointer; font:inherit; font-size:13px; }}
  .diagram {{ background:#0d1320; border:1px solid #243045; border-radius:12px; padding:20px; overflow:auto; display:flex; justify-content:center; }}
  .hidden {{ display:none; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="toolbar">
    <h1 style="border:none;margin:0;padding:0">{_html.escape(title)}</h1>
    <div style="display:flex;gap:8px">
      <button id="toggleSrc">Toggle Mermaid Source</button>
    </div>
  </div>
  {diagram_block}
  <pre id="srcBox" class="{'hidden' if svg else ''}"><code>{_html.escape(src)}</code></pre>
</div>
<script>
document.getElementById('toggleSrc').onclick = () => {{
  document.getElementById('srcBox').classList.toggle('hidden');
}};
</script>
</body>
</html>"""


def _render_json_doc(title: str, raw_json: str) -> str:
    # Safely embed JSON in a <script type="application/json"> tag (escape `</` to prevent premature close)
    safe_json = raw_json.replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{_html.escape(title)}</title>
<style>
  {_BASE_DOC_CSS}
  .top {{ display:flex; gap:10px; align-items:center; margin-bottom:16px; flex-wrap:wrap; }}
  .top input {{ flex:1; min-width:220px; background:#0d1320; color:#e5e7eb; border:1px solid #243045; border-radius:8px; padding:8px 12px; font:inherit; }}
  .stat {{ background:#121826; border:1px solid #243045; border-radius:8px; padding:6px 12px; font-size:13px; color:#94a3b8; }}
  .stat strong {{ color:#38bdf8; }}
  .k {{ color:#7dd3fc; }} .s {{ color:#86efac; }} .num {{ color:#facc15; }} .b {{ color:#c084fc; }}
  details {{ margin-left:14px; }} summary {{ cursor:pointer; color:#94a3b8; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{_html.escape(title)}</h1>
  <div class="top">
    <input id="q" placeholder="Filter rows or keys..." autocomplete="off" />
    <span class="stat" id="meta"></span>
  </div>
  <div id="tableWrap"></div>
  <h2>Structured JSON</h2>
  <pre id="tree"></pre>
</div>
<script id="payload" type="application/json">{safe_json}</script>
<script>
const data = JSON.parse(document.getElementById('payload').textContent);
const qEl = document.getElementById('q');
const metaEl = document.getElementById('meta');
const tableWrap = document.getElementById('tableWrap');
const treeEl = document.getElementById('tree');
function esc(s){{ return String(s ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';'); }}
function render(filter){{
  const f = (filter || '').toLowerCase();
  if (Array.isArray(data) && data.length && typeof data[0] === 'object' && data[0] !== null) {{
    const cols = Array.from(new Set(data.flatMap(r => Object.keys(r || {{}}))));
    const rows = data.filter(r => !f || JSON.stringify(r).toLowerCase().includes(f));
    metaEl.innerHTML = `<strong>${{rows.length}}</strong> / ${{data.length}} rows · ${{cols.length}} columns`;
    tableWrap.innerHTML = '<table><thead><tr>' + cols.map(c => `<th>${{esc(c)}}</th>`).join('') + '</tr></thead><tbody>'
      + rows.map(r => '<tr>' + cols.map(c => `<td>${{esc(typeof r[c]==='object' && r[c]!==null ? JSON.stringify(r[c]) : r[c])}}</td>`).join('') + '</tr>').join('')
      + '</tbody></table>';
  }} else if (data && typeof data === 'object') {{
    const keys = Object.keys(data).filter(k => !f || k.toLowerCase().includes(f) || JSON.stringify(data[k]).toLowerCase().includes(f));
    metaEl.innerHTML = `<strong>${{keys.length}}</strong> keys`;
    tableWrap.innerHTML = '<table><thead><tr><th>Key</th><th>Value</th></tr></thead><tbody>'
      + keys.map(k => `<tr><td><code>${{esc(k)}}</code></td><td>${{esc(typeof data[k]==='object' && data[k]!==null ? JSON.stringify(data[k]) : data[k])}}</td></tr>`).join('')
      + '</tbody></table>';
  }} else {{
    metaEl.textContent = typeof data;
    tableWrap.innerHTML = '';
  }}
  const pretty = JSON.stringify(data, null, 2);
  treeEl.textContent = f ? pretty.split('\\n').filter(l => l.toLowerCase().includes(f)).join('\\n') : pretty;
}}
qEl.addEventListener('input', () => render(qEl.value));
render('');
</script>
</body>
</html>"""


def render_artifact_document(record: ArtifactRecord, ver: ArtifactVersion, content: str) -> str:
    """Render any artifact kind into a self-contained HTML5 document."""
    kind = ver.kind
    if kind == "html":
        stripped = content.lstrip().lower()
        if stripped.startswith(("<!doctype", "<html")):
            return content
        return (
            f"<!doctype html><html lang='en'><head><meta charset='utf-8'/>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'/>"
            f"<title>{_html.escape(ver.title)}</title><style>{_BASE_DOC_CSS}</style></head>"
            f"<body><div class='wrap'>{content}</div></body></html>"
        )
    if kind == "markdown":
        return _render_markdown_doc(ver.title, content)
    if kind == "svg":
        return _render_svg_doc(ver.title, content)
    if kind == "mermaid":
        return _render_mermaid_doc(ver.title, content)
    if kind == "json":
        return _render_json_doc(ver.title, content)
    return f"<!doctype html><html><body><pre>{_html.escape(content)}</pre></body></html>"


# ── WebCockpit Live Viewer Shell & Gallery (strict nonce CSP + sandboxed iframe) ─────────────

def render_gallery_html(records: list[ArtifactRecord], *, nonce: str) -> str:
    cards = []
    for r in records:
        href = f"/artifacts/{quote(r.artifact_id, safe='')}"
        cards.append(
            f'<a class="card" href="{href}">'
            f'<div class="row"><span class="badge">{_html.escape(r.kind.upper())}</span>'
            f'<span class="ver">v{r.current_version}</span></div>'
            f'<div class="title">{_html.escape(r.title)}</div>'
            f'<div class="meta"><code>{_html.escape(r.artifact_id)}</code> · {_html.escape(r.updated_at)}</div>'
            f"</a>"
        )
    body = "".join(cards) if cards else '<div class="empty">No artifacts published yet. Ask swax to publish a diagram, PR walkthrough, checklist, or dashboard, or run <code>/artifact</code>.</div>'
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>SWAX · Live Artifacts</title>
<style nonce="{nonce}">
  :root {{ --bg:#0b0f17; --card:#121826; --border:#1f2937; --fg:#e5e7eb; --muted:#94a3b8; --cyan:#38bdf8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:Inter,system-ui,sans-serif; background:var(--bg); color:var(--fg); }}
  header {{ display:flex; align-items:center; justify-content:space-between; padding:14px 22px; background:#0f1623; border-bottom:1px solid var(--border); }}
  header h1 {{ margin:0; font-size:16px; color:var(--cyan); letter-spacing:.04em; }}
  header a {{ color:var(--muted); text-decoration:none; font-size:13px; }}
  header a:hover {{ color:var(--fg); }}
  main {{ max-width:1280px; margin:0 auto; padding:22px; display:grid; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); gap:14px; }}
  .card {{ display:flex; flex-direction:column; gap:8px; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px; text-decoration:none; color:inherit; transition:border-color .15s; }}
  .card:hover {{ border-color:var(--cyan); }}
  .row {{ display:flex; justify-content:space-between; align-items:center; }}
  .badge {{ background:#0c4a6e; color:#7dd3fc; padding:2px 8px; border-radius:6px; font-size:11px; font-weight:700; }}
  .ver {{ color:#86efac; font-size:12px; font-weight:600; }}
  .title {{ font-size:15px; font-weight:600; color:#f8fafc; }}
  .meta {{ font-size:12px; color:var(--muted); }}
  .empty {{ grid-column:1/-1; padding:36px; text-align:center; background:var(--card); border:1px dashed var(--border); border-radius:12px; color:var(--muted); }}
</style>
</head>
<body>
<header>
  <h1>✦ SWAX LIVE ARTIFACTS</h1>
  <a href="/">← Mission Control</a>
</header>
<main>{body}</main>
</body>
</html>"""


def render_viewer_shell(record: ArtifactRecord, selected_version: int, *, nonce: str) -> str:
    aid_url = quote(record.artifact_id, safe="")
    ver_opts = "".join(
        f'<option value="{v.version}"{" selected" if v.version == selected_version else ""}>'
        f'v{v.version} · {_html.escape(v.kind)} ({_html.escape(v.created_at)})'
        f'{(" — " + _html.escape(v.summary[:42])) if v.summary else ""}</option>'
        for v in reversed(record.versions)
    )
    frame_src = f"/artifacts/{aid_url}/frame?v={selected_version}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{_html.escape(record.title)} · SWAX Artifact</title>
<style nonce="{nonce}">
  :root {{ --bg:#0b0f17; --bar:#0f1623; --border:#1f2937; --fg:#e5e7eb; --muted:#94a3b8; --cyan:#38bdf8; --green:#22c55e; }}
  * {{ box-sizing:border-box; }}
  html, body {{ margin:0; height:100%; background:var(--bg); color:var(--fg); font-family:Inter,system-ui,sans-serif; }}
  body {{ display:flex; flex-direction:column; }}
  header {{ display:flex; align-items:center; justify-content:space-between; gap:12px; padding:10px 16px;
            background:var(--bar); border-bottom:1px solid var(--border); flex-wrap:wrap; }}
  .left, .right {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; }}
  a.nav {{ color:var(--muted); text-decoration:none; font-size:13px; }}
  a.nav:hover {{ color:var(--fg); }}
  .title {{ font-weight:700; font-size:14px; color:#f8fafc; }}
  .badge {{ background:#0c4a6e; color:#7dd3fc; padding:2px 8px; border-radius:6px; font-size:11px; font-weight:700; }}
  .live {{ font-size:12px; color:#86efac; }}
  select, button, a.btn {{
    background:#1e293b; color:var(--fg); border:1px solid #334155; border-radius:7px;
    padding:5px 10px; font:inherit; font-size:12px; cursor:pointer; text-decoration:none;
  }}
  button.primary {{ background:#0284c7; border-color:#0284c7; color:#fff; font-weight:600; }}
  #toast {{ display:none; padding:4px 10px; border-radius:999px; background:#052e16; color:#86efac; font-size:12px; }}
  iframe {{ flex:1; width:100%; border:none; background:#0b0f17; }}
</style>
</head>
<body>
<header>
  <div class="left">
    <a class="nav" href="/artifacts">← Artifacts</a>
    <span class="title" id="artTitle">{_html.escape(record.title)}</span>
    <span class="badge" id="artKind">{_html.escape(record.kind.upper())}</span>
    <span class="live">● Live</span>
    <span id="toast"></span>
  </div>
  <div class="right">
    <select id="verSelect" aria-label="Artifact version">{ver_opts}</select>
    <button id="rollbackBtn" title="Restore selected version as latest">Rollback</button>
    <a class="btn primary" id="exportBtn" href="/api/artifacts/{aid_url}/export?v={selected_version}">Export HTML</a>
  </div>
</header>
<iframe id="artifactFrame" sandbox="allow-scripts" src="{frame_src}" title="Sandboxed artifact preview"></iframe>
<script nonce="{nonce}">
const ARTIFACT_ID = {json.dumps(record.artifact_id)};
const aidUrl = encodeURIComponent(ARTIFACT_ID);
const frame = document.getElementById('artifactFrame');
const sel = document.getElementById('verSelect');
const exportBtn = document.getElementById('exportBtn');
const toast = document.getElementById('toast');
function showToast(msg){{ toast.textContent = msg; toast.style.display = 'inline-block'; setTimeout(() => toast.style.display = 'none', 3200); }}
function loadVersion(v){{
  frame.src = `/artifacts/${{aidUrl}}/frame?v=${{v}}&t=${{Date.now()}}`;
  exportBtn.href = `/api/artifacts/${{aidUrl}}/export?v=${{v}}`;
}}
sel.addEventListener('change', () => loadVersion(sel.value));
document.getElementById('rollbackBtn').addEventListener('click', async () => {{
  const v = Number(sel.value);
  const r = await fetch(`/api/artifacts/${{aidUrl}}/rollback`, {{
    method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{version:v}})
  }});
  const data = await r.json();
  if (data.ok) {{ await refreshMeta(true); showToast(`Rolled back to v${{v}} (now v${{data.artifact.current_version}})`); }}
}});
async function refreshMeta(jumpLatest){{
  const r = await fetch(`/api/artifacts/${{aidUrl}}`);
  const data = await r.json();
  if (!data.ok) return;
  const art = data.artifact;
  document.getElementById('artTitle').textContent = art.title;
  document.getElementById('artKind').textContent = String(art.kind || '').toUpperCase();
  const prev = Number(sel.value);
  sel.innerHTML = '';
  for (const v of [...art.versions].reverse()) {{
    const opt = document.createElement('option');
    opt.value = String(v.version);
    opt.textContent = `v${{v.version}} · ${{v.kind}} (${{v.created_at}})${{v.summary ? ' — ' + v.summary.slice(0,42) : ''}}`;
    sel.appendChild(opt);
  }}
  const target = jumpLatest ? art.current_version : prev;
  sel.value = String(target);
  if (jumpLatest) loadVersion(target);
}}
const es = new EventSource('/api/events');
es.onmessage = ev => {{
  try {{
    const msg = JSON.parse(ev.data);
    if (msg.kind === 'artifact_updated' && msg.data && msg.data.artifact_id === ARTIFACT_ID) {{
      refreshMeta(true);
      showToast(`Live updated to v${{msg.data.version}}`);
    }}
  }} catch(_) {{}}
}};
</script>
</body>
</html>"""


# ── Agent Toolset ─────────────────────────────────────────────────────────────────────────────

def artifact_toolset(store: ArtifactStore, hub: Hub, author: str = "main") -> FunctionToolset:
    """Expose live artifact publishing, listing, and version rollback to the agent."""

    async def publish_artifact(
        title: str,
        content: str,
        kind: str = "html",
        artifact_id: str = "",
        summary: str = "",
    ) -> str:
        """Publish or update a live interactive visual artifact for the user.

        Use this for rich visual outputs that work far better as a live web page than
        plain terminal text: PR walkthroughs with annotated diffs, architecture diagrams
        (Mermaid/SVG), interactive HTML dashboards, incident reports, release checklists,
        or structured JSON data tables.

        Updating with the same `artifact_id` creates a new version (`v2`, `v3`, ...)
        in place and automatically live-refreshes open browser previews.

        Args:
            title: Human-readable title for the artifact.
            content: Full content in the chosen format (html, markdown, svg, mermaid, or json).
            kind: Format — one of 'html', 'markdown', 'svg', 'mermaid', 'json'.
            artifact_id: Optional stable slug (e.g. 'pr-walkthrough') to update in place.
            summary: Short changelog note describing what changed in this version.
        """
        if not content.strip():
            raise ModelRetry("The content is empty. Pass the whole document, also when you update an artifact.")
        try:
            record = store.publish(
                title=title,
                content=content,
                kind=kind,
                artifact_id=artifact_id,
                summary=summary,
                author=author,
            )
        except Exception as exc:
            return f"Error publishing artifact: {exc}"

        web = getattr(hub, "web_cockpit", None)
        lines = [
            f"Published artifact `{record.artifact_id}` (v{record.current_version}, {record.kind}): {record.title}",
        ]
        if web is not None:
            lines.append(f"Live URL: {web.artifact_link(record.artifact_id)}")
        else:
            lines.append(f"Open live preview with `/artifact open {record.artifact_id}` or export via `/artifact export {record.artifact_id}`.")
        return "\n".join(lines)

    async def list_artifacts() -> str:
        """List all live interactive artifacts published in this workspace."""
        records = store.list_all()
        if not records:
            return "No artifacts published yet in this workspace."
        web = getattr(hub, "web_cockpit", None)
        lines = [f"Artifacts ({len(records)}):"]
        for r in records:
            url_part = f" · {web.artifact_link(r.artifact_id)}" if web is not None else ""
            lines.append(f"- `{r.artifact_id}` (v{r.current_version}, {r.kind}): {r.title} [{r.updated_at}]{url_part}")
        return "\n".join(lines)

    async def rollback_artifact(artifact_id: str, version: int) -> str:
        """Roll back an artifact to a previous version number (non-destructive; creates a new latest version)."""
        try:
            record = store.rollback(artifact_id, int(version), author=author)
        except Exception as exc:
            return f"Error rolling back artifact: {exc}"
        return (
            f"Rolled back `{record.artifact_id}` to v{version} "
            f"(published as v{record.current_version}, {record.kind})."
        )

    return FunctionToolset([publish_artifact, list_artifacts, rollback_artifact], id="artifacts")
