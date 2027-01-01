"""Tests for Live Interactive Artifacts: store, renderers, WebCockpit sandboxed preview, toolset & CLI."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from swarm.artifacts import ArtifactStore, render_artifact_document
from swarm.cli.web import WebCockpit
from swarm.hub import Hub


@pytest.fixture
def isolated_swax_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "swax_home"
    home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("SWAX_USER_HOME", str(tmp_path / "user_home"))
    return home


def _http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
    follow_redirects: bool = True,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener() if follow_redirects else urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read().decode("utf-8", errors="replace")


def test_store_publish_versioning_rollback_export_and_delete(tmp_path: Path, isolated_swax_home: Path):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = ArtifactStore(proj)

    r1 = store.publish("PR Walkthrough", "# v1\n- [x] tests", kind="md", artifact_id="pr-walkthrough", summary="initial")
    assert r1.artifact_id == "pr-walkthrough"
    assert r1.kind == "markdown"
    assert r1.current_version == 1

    r2 = store.publish("PR Walkthrough", "# v2\n- [x] tests\n- [ ] docs", kind="markdown", artifact_id="pr-walkthrough", summary="added docs")
    assert r2.current_version == 2
    assert len(r2.versions) == 2

    # Rollback to v1 creates non-destructive v3 with v1 content
    r3 = store.rollback("pr-walkthrough", 1, author="reviewer")
    assert r3.current_version == 3
    assert r3.versions[-1].rollback_from == 1
    _, ver3, content3 = store.read_content("pr-walkthrough")
    assert content3 == "# v1\n- [x] tests"
    assert ver3.version == 3

    # Export standalone HTML
    exported = store.export_html("pr-walkthrough", proj / "walkthrough.html")
    assert exported.is_file()
    html_text = exported.read_text(encoding="utf-8")
    assert "1/1 tasks completed (100%)" in html_text
    assert "<h1>v1</h1>" in html_text

    # Invalid JSON rejected cleanly
    with pytest.raises(ValueError, match="Invalid JSON"):
        store.publish("Bad Data", "{not json", kind="json")

    # Delete removes artifact
    assert store.delete("pr-walkthrough") is True
    assert store.get("pr-walkthrough") is None
    assert store.delete("pr-walkthrough") is False


def test_all_artifact_renderers_and_offline_mermaid(tmp_path: Path, isolated_swax_home: Path):
    store = ArtifactStore(tmp_path)

    # 1. Markdown with diff, table, checklist, and unsafe javascript: link neutralized
    md_rec = store.publish(
        "Review",
        "# Changes\n\n| File | Lines |\n| --- | --- |\n| app.py | +10 |\n\n```diff\n@@ -1,2 +1,2 @@\n-old\n+new\n```\n\n- [x] Pass\n- [ ] Ship\n[click](javascript:alert(1))",
        kind="markdown",
    )
    _, md_v, md_c = store.read_content(md_rec.artifact_id)
    md_html = render_artifact_document(md_rec, md_v, md_c)
    assert 'class="diff-add"' in md_html
    assert 'class="diff-del"' in md_html
    assert 'class="diff-hunk"' in md_html
    assert "<table>" in md_html
    assert "1/2 tasks completed (50%)" in md_html
    assert "javascript:" not in md_html

    # 2. SVG with interactive zoom toolbar
    svg_rec = store.publish("Logo", '<svg width="80" height="40"><circle cx="20" cy="20" r="15"/></svg>', kind="svg")
    _, svg_v, svg_c = store.read_content(svg_rec.artifact_id)
    svg_html = render_artifact_document(svg_rec, svg_v, svg_c)
    assert "<circle" in svg_html and "zIn" in svg_html

    # 3. Mermaid flowchart + sequenceDiagram offline SVG rendering
    mmd_rec = store.publish(
        "Arch",
        "flowchart LR\nA[Client] -->|HTTP| B{Gateway}\nB --> C((DB))",
        kind="mermaid",
    )
    _, mmd_v, mmd_c = store.read_content(mmd_rec.artifact_id)
    mmd_html = render_artifact_document(mmd_rec, mmd_v, mmd_c)
    assert "<svg" in mmd_html and "Gateway" in mmd_html and "<polygon" in mmd_html and "<ellipse" in mmd_html

    seq_rec = store.publish(
        "Auth Seq",
        "sequenceDiagram\nUser->>API: Login\nAPI-->>User: Token",
        kind="mermaid",
    )
    _, seq_v, seq_c = store.read_content(seq_rec.artifact_id)
    seq_html = render_artifact_document(seq_rec, seq_v, seq_c)
    assert "<svg" in seq_html and "Login" in seq_html and "Token" in seq_html

    # 4. JSON dashboard with safe closing-script escape
    json_rec = store.publish("Metrics", json.dumps([{"service": "api", "p99": 42, "note": "</script>"}]), kind="json")
    _, j_v, j_c = store.read_content(json_rec.artifact_id)
    j_html = render_artifact_document(json_rec, j_v, j_c)
    assert "<\\/script>" in j_html
    assert "Filter rows or keys" in j_html


def test_web_cockpit_artifact_routes_sandbox_csp_and_sse_events(tmp_path: Path, isolated_swax_home: Path):
    async def _run():
        hub = Hub()
        hub.artifacts.root = tmp_path
        events: list[tuple[str, str, dict]] = []
        hub.events.subscribe(lambda ev: events.append((ev.session, ev.kind, ev.data)))

        wc = WebCockpit(hub, host="127.0.0.1", port=0)
        await wc.start()
        try:
            assert hub.web_cockpit is wc
            hub.artifacts.publish(
                "Live Board",
                "<h1>Hello v1</h1><script>window.x=1</script>",
                kind="html",
                artifact_id="live-board",
            )
            assert any(s == "artifacts" and k == "artifact_updated" and d["version"] == 1 for s, k, d in events)

            auth_hdr = {"X-Swax-Key": wc._key}

            # Unauthenticated access is blocked (401)
            st_unauth, _, _ = await asyncio.to_thread(_http_req, f"{wc.url}/artifacts/live-board")
            assert st_unauth == 401
            st_frame_unauth, _, _ = await asyncio.to_thread(_http_req, f"{wc.url}/artifacts/live-board/frame")
            assert st_frame_unauth == 401

            # ?key= login link redirects cleanly to /artifacts/<id> with HttpOnly SameSite=Strict cookie
            st_redir, hdr_redir, _ = await asyncio.to_thread(
                _http_req, wc.artifact_link("live-board"), follow_redirects=False
            )
            assert st_redir == 303
            assert hdr_redir.get("location") == "/artifacts/live-board"
            assert "httponly" in hdr_redir.get("set-cookie", "").lower()
            assert "samesite=strict" in hdr_redir.get("set-cookie", "").lower()

            # Viewer shell renders sandboxed iframe WITHOUT allow-same-origin
            st_shell, hdr_shell, body_shell = await asyncio.to_thread(
                _http_req, f"{wc.url}/artifacts/live-board", headers=auth_hdr
            )
            assert st_shell == 200
            assert 'sandbox="allow-scripts"' in body_shell
            assert "allow-same-origin" not in body_shell
            assert "frame-src 'self'" in hdr_shell.get("content-security-policy", "")
            assert hdr_shell.get("x-frame-options") == "DENY"

            # Frame endpoint enforces opaque-origin sandbox CSP and SAMEORIGIN framing
            st_frame, hdr_frame, body_frame = await asyncio.to_thread(
                _http_req, f"{wc.url}/artifacts/live-board/frame?v=1", headers=auth_hdr
            )
            assert st_frame == 200
            frame_csp = hdr_frame.get("content-security-policy", "")
            assert "sandbox allow-scripts" in frame_csp
            assert "allow-same-origin" not in frame_csp
            assert "default-src 'none'" in frame_csp
            assert hdr_frame.get("x-frame-options") == "SAMEORIGIN"
            assert "Hello v1" in body_frame

            # Gallery & /api/state include artifacts
            st_gal, _, body_gal = await asyncio.to_thread(_http_req, f"{wc.url}/artifacts", headers=auth_hdr)
            assert st_gal == 200 and "Live Board" in body_gal

            st_state, _, body_state = await asyncio.to_thread(_http_req, f"{wc.url}/api/state", headers=auth_hdr)
            assert st_state == 200
            state = json.loads(body_state)
            assert any(a["artifact_id"] == "live-board" for a in state["artifacts"])

            # POST update -> v2, then POST rollback -> v3
            st_pub, _, body_pub = await asyncio.to_thread(
                _http_req,
                f"{wc.url}/api/artifacts",
                method="POST",
                headers=auth_hdr,
                body={"artifact_id": "live-board", "title": "Live Board", "kind": "html", "content": "<h1>Hello v2</h1>"},
            )
            assert st_pub == 200
            assert json.loads(body_pub)["artifact"]["current_version"] == 2

            st_rb, _, body_rb = await asyncio.to_thread(
                _http_req,
                f"{wc.url}/api/artifacts/live-board/rollback",
                method="POST",
                headers=auth_hdr,
                body={"version": 1},
            )
            assert st_rb == 200
            assert json.loads(body_rb)["artifact"]["current_version"] == 3

            # Export endpoint sends attachment header
            st_exp, hdr_exp, body_exp = await asyncio.to_thread(
                _http_req, f"{wc.url}/api/artifacts/live-board/export?v=3", headers=auth_hdr
            )
            assert st_exp == 200
            assert "attachment" in hdr_exp.get("content-disposition", "")
            assert "Hello v1" in body_exp
        finally:
            await wc.close()
            assert hub.web_cockpit is None
            await hub.close()

    asyncio.run(_run())


def _scripted_model(responses: list[ModelResponse]) -> FunctionModel:
    idx = 0

    def _next(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal idx
        resp = responses[min(idx, len(responses) - 1)]
        idx += 1
        return resp

    async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return _next(messages, info)

    async def stream_fn(messages: list[ModelMessage], info: AgentInfo):
        resp = _next(messages, info)
        for i, part in enumerate(resp.parts):
            if isinstance(part, TextPart) and part.content:
                yield part.content
            elif isinstance(part, ToolCallPart):
                args = part.args if isinstance(part.args, str) else json.dumps(part.args or {})
                yield {i: DeltaToolCall(name=part.tool_name, json_args=args, tool_call_id=part.tool_call_id)}

    return FunctionModel(fn, stream_function=stream_fn)


def test_agent_artifact_toolset_end_to_end(tmp_path: Path, isolated_swax_home: Path):
    model = _scripted_model([
        ModelResponse(
            parts=[
                ToolCallPart(
                    "publish_artifact",
                    {
                        "title": "System Map",
                        "kind": "mermaid",
                        "artifact_id": "sys-map",
                        "content": "flowchart TD\nUI --> Hub --> Tools",
                        "summary": "Initial system map",
                    },
                    tool_call_id="c1",
                )
            ]
        ),
        ModelResponse(
            parts=[
                ToolCallPart(
                    "publish_artifact",
                    {
                        "title": "System Map",
                        "kind": "mermaid",
                        "artifact_id": "sys-map",
                        "content": "flowchart LR\nUI --> Hub --> Tools --> Artifacts",
                        "summary": "Added artifacts node",
                    },
                    tool_call_id="c2",
                )
            ]
        ),
        ModelResponse(parts=[ToolCallPart("rollback_artifact", {"artifact_id": "sys-map", "version": 1}, tool_call_id="c3")]),
        ModelResponse(parts=[ToolCallPart("list_artifacts", {}, tool_call_id="c4")]),
        ModelResponse(parts=[TextPart("Published and verified live artifact `sys-map`.")]),
    ])

    async def _run():
        hub = Hub()
        try:
            await hub.spawn("main", model, root=tmp_path)
            out = await hub.ask("main", "Draw the system architecture as a live artifact.")
            assert out is not None and "sys-map" in out
            rec = hub.artifacts.get("sys-map")
            assert rec is not None
            assert rec.kind == "mermaid"
            assert rec.current_version == 3
            assert rec.versions[-1].rollback_from == 1
        finally:
            await hub.close()

    asyncio.run(_run())


def test_cli_artifact_command_lifecycle(tmp_path: Path, isolated_swax_home: Path, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace
    from swarm.cli import app

    store = ArtifactStore(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(app.ui, "ok", lambda msg: seen.append(f"OK:{msg}"))
    monkeypatch.setattr(app.ui, "info", lambda msg: seen.append(f"INFO:{msg}"))
    monkeypatch.setattr(app.ui, "warn", lambda msg: seen.append(f"WARN:{msg}"))
    monkeypatch.setattr(app.ui, "error", lambda msg: seen.append(f"ERR:{msg}"))

    fake_runner = SimpleNamespace(
        hub=SimpleNamespace(artifacts=store),
        web_cockpit=None,
        harness=SimpleNamespace(workspace=SimpleNamespace(root=tmp_path)),
    )
    monkeypatch.setattr(app, "runner", fake_runner)

    app.handle_command("/artifact create markdown Release Notes :: # v1.0\n- [x] Shipped")
    assert any("OK:Published artifact" in s for s in seen)

    import io
    from rich.console import Console
    buf = io.StringIO()
    monkeypatch.setattr(app.ui, "console", Console(file=buf, width=120, force_terminal=False, highlight=False))

    app.handle_command("/artifacts list")
    assert "release-notes" in buf.getvalue()

    buf.truncate(0); buf.seek(0)
    app.handle_command("/artifact history release-notes")
    assert "v1" in buf.getvalue()

    out_html = tmp_path / "rel.html"
    app.handle_command(f"/artifact export release-notes {out_html}")
    assert out_html.is_file() and "Shipped" in out_html.read_text(encoding="utf-8")

    app.handle_command("/artifact delete release-notes")
    assert store.get("release-notes") is None


def test_cli_updates_an_artifact_in_place(tmp_path, isolated_swax_home, monkeypatch):
    from types import SimpleNamespace

    from swarm.cli import app as cli_app

    said: list[tuple[str, str]] = []
    for kind in ("ok", "warn", "error", "info"):
        monkeypatch.setattr(cli_app.ui, kind, lambda text, kind=kind: said.append((kind, str(text))))
    store = ArtifactStore(root=tmp_path)
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(
        hub=SimpleNamespace(artifacts=store), web_cockpit=None,
        harness=SimpleNamespace(workspace=SimpleNamespace(root=tmp_path))))
    cli_app.cmd_artifact("create markdown Release Notes :: # one")
    cli_app.cmd_artifact("update release-notes :: # two :: with colons")
    rec = store.get("release-notes")
    assert (rec.current_version, rec.kind, rec.title) == (2, "markdown", "Release Notes")
    assert store.read_content("release-notes")[2] == "# two :: with colons"
    (tmp_path / "my notes.md").write_text("# three", encoding="utf-8")
    cli_app.cmd_artifact("update release-notes my notes.md")
    assert store.read_content("release-notes")[2] == "# three" and len(store.list_all()) == 1
    assert said[-1][0] == "ok" and "v3" in said[-1][1]
    cli_app.cmd_artifact("update nothing :: x")
    assert said[-1][0] == "warn" and "/artifact create" in said[-1][1]
    cli_app.cmd_artifact("update release-notes")
    assert "Usage: /artifact update" in said[-1][1]
    cli_app.cmd_artifact("update release-notes missing.md")
    assert "missing.md" in said[-1][1] and len(store.list_all()) == 1


def test_an_empty_artifact_is_not_published(tmp_path):
    from types import SimpleNamespace

    from pydantic_ai.exceptions import ModelRetry

    from swarm import artifacts
    store = artifacts.ArtifactStore(tmp_path)
    tool = artifacts.artifact_toolset(store, hub=SimpleNamespace(), author="main").tools["publish_artifact"].function
    for nothing in ("", "  \n"):
        with pytest.raises(ModelRetry, match="empty"):
            asyncio.run(tool("Report", nothing))
    assert not store.list_all()


def test_no_way_publishes_an_empty_artifact(tmp_path, isolated_swax_home, monkeypatch):
    """The tool of the model refused it, but `/artifact create html Empty ::` and the web page still made an empty version."""
    from types import SimpleNamespace

    from swarm.cli import app as cli_app

    said: list[tuple[str, str]] = []
    for kind in ("ok", "warn", "error", "info"):
        monkeypatch.setattr(cli_app.ui, kind, lambda text, kind=kind: said.append((kind, str(text))))
    store = ArtifactStore(root=tmp_path)
    monkeypatch.setattr(cli_app, "runner", SimpleNamespace(
        hub=SimpleNamespace(artifacts=store), web_cockpit=None,
        harness=SimpleNamespace(workspace=SimpleNamespace(root=tmp_path))))
    (tmp_path / "nothing.html").write_text(" \n\n", encoding="utf-8")
    for line in ("create html Empty ::   ", "create html Empty ::", "create html nothing.html", "create json Empty :: "):
        cli_app.cmd_artifact(line)
        assert said[-1][0] == "error" and "empty" in said[-1][1], line
    assert not store.list_all()
    cli_app.cmd_artifact("create markdown Notes :: # one")
    for line in ("update notes ::   ", "update notes nothing.html"):
        cli_app.cmd_artifact(line)
        assert said[-1][0] == "error" and "empty" in said[-1][1], line
    for kind in ("html", "markdown", "svg", "mermaid", "json"):
        with pytest.raises(ValueError, match="empty"):
            store.publish("Notes", "\t \n", kind=kind, artifact_id="notes")
    assert store.get("notes").current_version == 1 and store.read_content("notes")[2] == "# one"
    store.publish("Notes", "# two", kind="markdown", artifact_id="notes")
    assert store.rollback("notes", 1).current_version == 3 and store.read_content("notes")[2] == "# one"


def test_the_web_page_says_that_an_empty_artifact_is_refused(tmp_path, isolated_swax_home):
    async def _run():
        hub = Hub()
        hub.artifacts.root = tmp_path
        wc = WebCockpit(hub, host="127.0.0.1", port=0)
        await wc.start()
        try:
            status, _, body = await asyncio.to_thread(_http_req, f"{wc.url}/api/artifacts", method="POST", headers={"X-Swax-Key": wc._key}, body={"title": "Empty", "content": "  "})
            assert status == 400 and "empty" in str(body), (status, body)
            assert not hub.artifacts.list_all()
        finally:
            await wc.close()
            await hub.close()
    asyncio.run(_run())
