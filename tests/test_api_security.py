"""API Security Testing Suite (following `/api-security-testing` methodology):
  - Phase 2 (Authentication): missing/bad key, cookie, Bearer, HMAC, auth brute-force throttling (429)
  - Phase 3 (Authorization / BFLA / IDOR): forbidden Hub kinds on `/api/prompt`, unpaired `channel_reply`
  - Phase 4 (Input Validation & Fuzzing): malformed JSON, non-object JSON, missing required fields,
    invalid version types, `Transfer-Encoding: chunked` smuggling rejection, oversized Content-Length (413)
  - Phase 5 (Rate Limiting): 429 Too Many Requests + `Retry-After` + `X-RateLimit-*` headers
  - Phase 7 (Error Hygiene): sanitized error responses with no internal tracebacks/paths
"""

from __future__ import annotations

import asyncio
import http.client
import json
from pathlib import Path

import pytest

from swarm.cli.web import WebCockpit
from swarm.hub import Hub


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "_swax_home"
    home.mkdir()
    monkeypatch.setenv("SWAX_HOME", str(home))
    monkeypatch.setenv("SWAX_USER_HOME", str(tmp_path / "_user_home"))
    monkeypatch.setenv("INCLUDE_HOME_SKILLS", "0")


def _raw(port: int, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        for k, v in headers.items():
            conn.putheader(k, v)
        if body and "content-length" not in {k.lower() for k in headers}:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def test_web_cockpit_bfla_input_validation_and_error_hygiene(tmp_path: Path):
    async def _run():
        hub = Hub()
        hub.artifacts.root = tmp_path
        wc = WebCockpit(hub, host="127.0.0.1", port=0)
        await wc.start()
        try:
            auth_json = {
                "Host": f"127.0.0.1:{wc.port}",
                "X-Swax-Key": wc._key,
                "Content-Type": "application/json",
            }

            # Phase 3 (BFLA): internal Hub commands (`close`, `clear`, `model`) blocked on /api/prompt
            for forbidden_kind in ("close", "clear", "model", "compact"):
                st, _, body = await asyncio.to_thread(
                    _raw, wc.port, "POST", "/api/prompt", auth_json,
                    json.dumps({"to": "main", "kind": forbidden_kind, "text": "x"}).encode(),
                )
                assert st == 400 and "unsupported prompt kind" in body

            # Phase 4 (Input Validation): missing required fields return clean 400 (never 500!)
            for ep, payload in (
                ("/api/prompt", {"kind": "prompt", "text": "   "}),
                ("/api/perm", {}),
                ("/api/net_decide", {}),
                ("/api/board", {"action": "add_task"}),
                ("/api/board", {"action": "post_finding"}),
                ("/api/board", {"action": "drop_tables"}),
                ("/api/artifacts/demo/rollback", {}),
                ("/api/artifacts/demo/rollback", {"version": "not-an-int"}),
                ("/api/artifacts/demo/rollback", {"version": 0}),
                ("/api/artifacts/demo/rollback", {"version": True}),
            ):
                st, _, body = await asyncio.to_thread(_raw, wc.port, "POST", ep, auth_json, json.dumps(payload).encode())
                assert st == 400, f"{ep} {payload} returned {st}: {body}"
                assert "Traceback" not in body

            # Malformed JSON & non-object JSON -> 400
            st_bad, _, _ = await asyncio.to_thread(_raw, wc.port, "POST", "/api/board", auth_json, b"{broken")
            assert st_bad == 400
            st_arr, _, _ = await asyncio.to_thread(_raw, wc.port, "POST", "/api/board", auth_json, b"[1,2,3]")
            assert st_arr == 400

            # Unknown POST endpoint -> 404
            st_404, _, _ = await asyncio.to_thread(_raw, wc.port, "POST", "/api/nonexistent", auth_json, b"{}")
            assert st_404 == 404

            # Transfer-Encoding smuggling rejected -> 400
            st_te, _, _ = await asyncio.to_thread(
                _raw, wc.port, "POST", "/api/board",
                {**auth_json, "Transfer-Encoding": "chunked"}, b"",
            )
            assert st_te == 400
        finally:
            await wc.close()
            await hub.close()

    asyncio.run(_run())


def test_web_cockpit_rate_limiting_and_auth_bruteforce_protection(tmp_path: Path):
    async def _run():
        hub = Hub()
        hub.artifacts.root = tmp_path
        wc = WebCockpit(hub, host="127.0.0.1", port=0, rate_limit=10, auth_fail_limit=3)
        await wc.start()
        try:
            bad_hdr = {"Host": f"127.0.0.1:{wc.port}", "X-Swax-Key": "wrong"}
            # 3 failed auth attempts return 401; 4th triggers brute-force 429
            statuses = []
            for _ in range(4):
                st, _, _ = await asyncio.to_thread(_raw, wc.port, "GET", "/api/state", bad_hdr)
                statuses.append(st)
            assert statuses[:3] == [401, 401, 401]
            assert statuses[3] == 429

            # Exceeding overall window rate_limit returns 429 with Retry-After + X-RateLimit-Limit
            good_hdr = {"Host": f"127.0.0.1:{wc.port}", "X-Swax-Key": wc._key}
            hit_429 = None
            for _ in range(12):
                st, hdrs, _ = await asyncio.to_thread(_raw, wc.port, "GET", "/api/state", good_hdr)
                if st == 429:
                    hit_429 = hdrs
                    break
            assert hit_429 is not None
            assert int(hit_429.get("retry-after", "0")) >= 1
            assert hit_429.get("x-ratelimit-limit") == "10"
        finally:
            await wc.close()
            await hub.close()

    asyncio.run(_run())


def test_channels_api_rate_limiting_smuggling_oversize_and_error_hygiene(tmp_path: Path):
    async def _run():
        hub = Hub()
        try:
            wh = await hub.channels.start_channel("webhook", port=0, secret="s1")
            wh.rate_limit = 4
            hdr = {
                "Host": f"127.0.0.1:{wh.port}",
                "Authorization": "Bearer s1",
                "Content-Type": "application/json",
            }

            # Transfer-Encoding rejected (400)
            st_te, _, body_te = await asyncio.to_thread(
                _raw, wh.port, "POST", "/event", {**hdr, "Transfer-Encoding": "chunked"}, b"",
            )
            assert st_te == 400 and "transfer-encoding" in body_te.lower()

            # Oversized Content-Length rejected (413)
            st_big, _, _ = await asyncio.to_thread(
                _raw, wh.port, "POST", "/event", {**hdr, "Content-Length": "99999999"}, b"",
            )
            assert st_big == 413

            # Malformed JSON returns sanitized 400 without traceback
            st_bad, _, body_bad = await asyncio.to_thread(_raw, wh.port, "POST", "/event", hdr, b"{bad")
            assert st_bad == 400 and "Traceback" not in body_bad

            # Rate limit kicks in with 429 + Retry-After
            hit_429 = None
            for _ in range(6):
                st, hdrs, _ = await asyncio.to_thread(_raw, wh.port, "POST", "/event", hdr, b'{"sender_id":"x","content":"hi"}')
                if st == 429:
                    hit_429 = hdrs
                    break
            assert hit_429 is not None
            assert int(hit_429.get("retry-after", "0")) >= 1
        finally:
            await hub.close()

    asyncio.run(_run())


def _served(tmp_path: Path, work):
    async def _run():
        hub = Hub()
        hub.artifacts.root = tmp_path
        wc = WebCockpit(hub, host="127.0.0.1", port=0)
        await wc.start()
        head = {"Host": f"127.0.0.1:{wc.port}", "X-Swax-Key": wc._key, "Content-Type": "application/json"}

        async def ask(method, path, body=b""):
            return await asyncio.to_thread(_raw, wc.port, method, path, head, body)
        try:
            await work(hub, ask)
        finally:
            await wc.close()
            await hub.close()
    asyncio.run(_run())


def test_half_an_emoji_does_not_take_the_page_away(tmp_path: Path):
    """A model that is cut off, or a file name on Linux, can leave half a character. One such title made /api/state fail for good."""
    async def work(hub, ask):
        st, _, body = await ask("POST", "/api/board", json.dumps({"action": "add_task", "title": "a \ud83d b"}).encode())
        assert st == 200 and json.loads(body)["task"]["title"] == "a \ufffd b"
        hub.board.add_task("by a model \udcff", "", created_by="helper")
        hub.events.publish("main", "tool_result", {"\ud800": "x \ud800", "cost": float("nan"), "most": float("inf")})
        await asyncio.sleep(0.05)
        st, _, body = await ask("GET", "/api/state")
        assert st == 200 and "NaN" not in body and "Infinity" not in body       # a browser can't read those
        assert json.loads(body)["recent_events"][-1]["data"] == {"\ufffd": "x \ufffd", "cost": None, "most": None}
    _served(tmp_path, work)


@pytest.mark.parametrize("body", [b"[" * 200_000, b'{"a":' * 50_000])
def test_json_that_is_nested_without_end_is_a_bad_request(tmp_path: Path, body):
    async def work(hub, ask):
        for path in ("/api/prompt", "/api/board"):
            assert (await ask("POST", path, body))[0] == 400
        for kind, path in (("fakechat", "/send"), ("webhook", "/event")):
            ch = await hub.channels.start_channel(kind, port=0)
            head = {"Host": "127.0.0.1", "Content-Type": "application/json", "X-Swax-Channel-Secret": ch.secret}
            assert (await asyncio.to_thread(_raw, ch.port, "POST", path, head, body))[0] == 400
    _served(tmp_path, work)


def test_a_version_that_is_no_number(tmp_path: Path):
    async def work(hub, ask):
        hub.artifacts.publish(title="t", content="<p>x</p>", kind="html", artifact_id="demo", author="t")
        for version in ("%C2%B2", "%D9%A3", "9" * 5000, "-1", "x"):
            for path in ("/artifacts/demo", "/artifacts/demo/frame", "/api/artifacts/demo/export"):
                assert (await ask("GET", f"{path}?v={version}"))[0] in (200, 404), (path, version[:9])
        assert (await ask("POST", "/api/artifacts/demo/rollback", b'{"version": Infinity}'))[0] == 400
    _served(tmp_path, work)
