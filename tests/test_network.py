"""Deep tests for Phase 1 (local send_message), Phase 2 (identity, E2EE, WebSocket, Relay, SwaxNode),
and Phase 3 (3-Gate Total Confirm, sandboxed consultant isolation, shared skills, headless net ops).

All tests run offline on 127.0.0.1:0 with FunctionModel — zero external network or LLM calls.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from swarm.cli.headless import Headless
from swarm.hub import Hub
from swarm.net.identity import (
    Identity,
    hello_bytes,
    list_shared_skills,
    sanitize_outbound,
    verify_signature,
)
from swarm.net.node import (
    InboundDecision,
    InboundOffer,
    OutboundDecision,
    OutboundPrompt,
    QueueConfirmHandler,
    ReplyDecision,
    ReplyDraft,
    SwaxNode,
)
from swarm.net.relay import Relay
from swarm.net.ws import ws_connect, ws_serve
from swarm.tools.toolbox import Toolbox, ToolSource

TIMEOUT = 25


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, TIMEOUT))


def model(*steps):
    seen, infos = [], []

    async def answer(messages, info):
        seen.append(list(messages))
        infos.append(info)
        step = steps[min(len(seen), len(steps)) - 1]
        return await step(messages) if callable(step) else step

    async def stream(messages, info):
        response = await answer(messages, info)
        for p in response.parts:
            if isinstance(p, TextPart):
                yield p.content
        tool_calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        if tool_calls:
            yield {i: DeltaToolCall(name=p.tool_name, json_args=p.args_as_json_str(), tool_call_id=p.tool_call_id)
                   for i, p in enumerate(tool_calls)}

    fm = FunctionModel(answer, stream_function=stream)
    fm.seen, fm.infos = seen, infos
    return fm


def calls(*items):
    return ModelResponse(parts=[ToolCallPart(name, args) for name, args in items])


def text(t):
    return ModelResponse(parts=[TextPart(t)])


def returns(messages, tool):
    return [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart) and p.tool_name == tool]


def prompts(messages):
    return "\n".join(str(p.content) for m in messages for p in m.parts if isinstance(p, UserPromptPart))


class ScriptedConfirm:
    """Deterministic async confirmation handler recording every gate call."""

    def __init__(self, *, outbound=None, inbound=None, reply=None):
        self._outbound = outbound
        self._inbound = inbound
        self._reply = reply
        self.outbound_seen: list[OutboundPrompt] = []
        self.inbound_seen: list[InboundOffer] = []
        self.reply_seen: list[ReplyDraft] = []
        self.withdrawn: list[tuple[str, str]] = []

    def cancel(self, req_id: str, reason: str = "withdrawn") -> None:
        self.withdrawn.append((req_id, reason))

    async def confirm_outbound(self, prompt: OutboundPrompt) -> OutboundDecision:
        self.outbound_seen.append(prompt)
        if callable(self._outbound):
            res = self._outbound(prompt)
            return await res if asyncio.iscoroutine(res) else res
        return self._outbound or OutboundDecision(approved=True, question=prompt.question, tags=prompt.tags)

    async def confirm_inbound(self, offer: InboundOffer) -> InboundDecision:
        self.inbound_seen.append(offer)
        if callable(self._inbound):
            res = self._inbound(offer)
            return await res if asyncio.iscoroutine(res) else res
        return self._inbound or InboundDecision(action="draft")

    async def confirm_reply(self, draft: ReplyDraft) -> ReplyDecision:
        self.reply_seen.append(draft)
        if callable(self._reply):
            res = self._reply(draft)
            return await res if asyncio.iscoroutine(res) else res
        return self._reply or ReplyDecision(approved=True, answer=draft.draft_answer)


# ---------------------------------------------- identity, E2EE, redaction ---

def test_identity_save_load_signing_and_e2ee_roundtrip(tmp_path):
    p_alice = tmp_path / "alice.json"
    alice = Identity.load_or_create("Alice_Dev", path=p_alice)
    bob = Identity.load_or_create("bob", path=tmp_path / "bob.json")
    eve = Identity.load_or_create("eve", path=tmp_path / "eve.json")

    assert alice.handle == "alice_dev"
    assert alice.address.startswith("@alice_dev#") and len(alice.fingerprint) == 16

    # Reload from disk keeps identical keys & fingerprint
    reloaded = Identity.load_or_create(path=p_alice)
    assert reloaded.address == alice.address
    assert reloaded.ed25519_pub_b64 == alice.ed25519_pub_b64
    assert reloaded.x25519_pub_b64 == alice.x25519_pub_b64

    # Ed25519 signing & tamper detection
    sig = alice.sign_bytes(b"hello swax")
    assert verify_signature(alice.ed25519_pub_b64, b"hello swax", sig)
    assert not verify_signature(alice.ed25519_pub_b64, b"tampered", sig)
    assert not verify_signature(bob.ed25519_pub_b64, b"hello swax", sig)

    # X25519 + ChaCha20Poly1305 E2EE roundtrip & wrong-key / wrong-AAD rejection
    env = alice.seal_for(bob.x25519_pub_b64, {"question": "use event sourcing?"}, aad="ask:1:a:b")
    assert "event sourcing" not in json.dumps(env)
    assert bob.open_envelope(env, expected_aad="ask:1:a:b") == {"question": "use event sourcing?"}
    with pytest.raises(Exception):
        eve.open_envelope(env, expected_aad="ask:1:a:b")
    with pytest.raises(ValueError, match="AAD mismatch"):
        bob.open_envelope(env, expected_aad="ask:2:a:b")


def test_sanitize_outbound_strips_secrets_and_home_paths():
    raw = (
        "My project in C:\\Users\\Raven\\work\\app.py fails.\n"
        "API_KEY=supersecretvalue123\n"
        "Using sk-or-v1-abcdef1234567890abcdef and ghp_1234567890abcdefghijklmno\n"
        "Header: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg==\n-----END PRIVATE KEY-----"
    )
    clean, hits = sanitize_outbound(raw)
    assert "supersecretvalue123" not in clean
    assert "sk-or-v1-abcdef" not in clean
    assert "ghp_1234567890" not in clean
    assert "eyJhbGciOiJIUzI1Ni" not in clean
    assert "MIIEvQIBADANBg" not in clean
    assert "C:\\Users\\Raven\\" not in clean and "~/work\\app.py" in clean
    assert len(hits) >= 5


# -------------------------------------------- stdlib RFC 6455 WebSocket ---

def test_ws_handles_small_medium_large_payloads_and_ping_pong():
    async def main():
        async def echo(ws):
            while True:
                msg = await ws.recv_json()
                if msg.get("done"):
                    await ws.close()
                    return
                await ws.send_json({"len": len(msg["data"]), "head": msg["data"][:8]})

        server = await ws_serve(echo, "127.0.0.1", 0)
        try:
            ws = await ws_connect(server.url)
            await ws.ping(b"hi")
            # 7-bit (<126B), 16-bit (~2KB), 64-bit (~80KB) frames
            for size in (20, 2048, 80_000):
                payload = "A" * size
                await ws.send_json({"data": payload})
                resp = await ws.recv_json()
                assert resp == {"len": size, "head": "AAAAAAAA"}
            await ws.send_json({"done": True})
            await ws.close()
        finally:
            await server.close()

    run(main())


# ----------------------------------------- Phase 1: local send_message ---

def test_local_send_message_helper_to_peer_request_reply(tmp_path):
    scout_m = model(
        calls(("send_message", {"to": "reviewer", "text": "Is token rotation needed?", "wait": True})),
        text("reviewer confirmed rotation"),
    )
    reviewer_m = model(text("Yes, rotate refresh tokens on every use."))

    async def main():
        hub = Hub()
        events = []
        hub.events.subscribe(events.append, kinds={"peer_message"})
        scout = await hub.spawn("scout", scout_m, root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None))
        await hub.spawn("reviewer", reviewer_m, root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None))
        out = await hub.ask("scout", "check auth design")
        hist = scout.harness.history
        await hub.close()
        return out, hist, events

    out, hist, events = run(main())
    assert out == "reviewer confirmed rotation"
    assert "## Reply from reviewer\nYes, rotate refresh tokens on every use." in returns(hist, "send_message")[0].content
    assert len(events) == 1 and events[0].data["from"] == "scout" and events[0].data["to"] == "reviewer"


def test_local_send_message_to_busy_session_delivers_btw_note(tmp_path):
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def slow_step() -> str:
        """Wait for a peer message."""
        started.set()
        await proceed.wait()
        return "step done"

    coder_m = model(calls(("slow_step", {})), text("coder finished"))
    scout_m = model(
        calls(("send_message", {"to": "coder", "text": "Keep the v1 API compatible", "wait": False})),
        text("notified coder"),
    )

    async def main():
        hub = Hub()
        tb = Toolbox(local=False, mcp_config=None)
        tb.sources["t"] = ToolSource("t", "local", "test", FunctionToolset([slow_step]), ["slow_step"])
        await hub.spawn("coder", coder_m, root=tmp_path, toolbox=tb)
        await hub.spawn("scout", scout_m, root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None))
        coder_task = asyncio.create_task(hub.ask("coder", "refactor"))
        await started.wait()
        scout_out = await hub.ask("scout", "warn coder")
        proceed.set()
        coder_out = await coder_task
        await hub.close()
        return scout_out, coder_out

    scout_out, coder_out = run(main())
    assert scout_out == "notified coder" and coder_out == "coder finished"
    assert "Keep the v1 API compatible" in prompts(coder_m.seen[-1])


def test_local_send_message_refuses_self_and_unknown(tmp_path):
    m = model(
        calls(("send_message", {"to": "main", "text": "self"})),
        calls(("send_message", {"to": "ghost", "text": "hi"})),
        text("handled"),
    )

    async def main():
        hub = Hub()
        sess = await hub.spawn("main", m, root=tmp_path, toolbox=Toolbox(local=False, mcp_config=None))
        await hub.ask("main", "go")
        hist = sess.harness.history
        await hub.close()
        return hist

    hist = run(main())
    retried = [p.content for p in returns(hist, "send_message") if p.outcome == "retried"]
    assert "That is you" in retried[0] and "No agent named 'ghost'" in retried[1]


# ---------------------- Phase 2 & 3: Relay + 3-Gate Total Confirm + Sandbox ---

def test_relay_rejects_forged_ed25519_signature(tmp_path):
    async def main():
        relay = Relay("127.0.0.1", 0)
        await relay.start()
        try:
            alice = Identity.generate("alice")
            imposter = Identity.generate("alice")
            ws = await ws_connect(relay.url)
            challenge = await ws.recv_json()
            assert challenge["type"] == "challenge"
            # Claim alice's public key, but sign nonce with imposter's private key
            await ws.send_json({
                "type": "hello",
                "handle": "alice",
                "ed25519_pub": alice.ed25519_pub_b64,
                "x25519_pub": alice.x25519_pub_b64,
                "x25519_sig": alice.x25519_sig_b64,
                "sig": imposter.sign_bytes(hello_bytes(challenge["nonce"])),
            })
            resp = await ws.recv_json()
            assert resp["type"] == "error" and "invalid Ed25519 signature" in resp["error"]
            await ws.close()
            assert relay.peers == {}
        finally:
            await relay.close()

    run(main())


def test_direct_e2ee_ask_3_gate_total_confirm_sandbox_and_shared_skill(tmp_path):
    """End-to-end: Junior asks Senior directly over E2EE -> Gate 1 sanitizes & confirms ->
    Gate 2 Senior accepts -> Sandboxed Consultant drafts with ZERO repo/bash tools ->
    Gate 3 Senior edits draft & saves reusable shared skill -> Junior receives verified reply ->
    Second question sees the saved shared skill inside the sandbox!
    """
    shared_dir = tmp_path / "senior_shared_skills"
    senior_private_repo = tmp_path / "senior_secret_repo"
    senior_private_repo.mkdir()
    (senior_private_repo / "top_secret.txt").write_text("COMPANY_SECRET=999")

    junior_id = Identity.load_or_create("junior", path=tmp_path / "junior_id.json")
    senior_id = Identity.load_or_create("senior", path=tmp_path / "senior_id.json")

    consultant_m1 = model(text("Draft: use an outbox table with idempotency keys."))
    consultant_m2 = model(
        calls(("search_shared_skills", {"query": "webhook"})),
        text("Based on saved playbook: use transactional outbox + idempotency keys."),
    )
    junior_m = model(
        calls(("send_message", {
            "to": senior_id.address,
            "text": "How should we design webhook retries? API_KEY=sk-or-v1-leak0000000000000000",
            "tags": "system-design,python",
        })),
        text("Got senior architecture guidance!"),
    )

    junior_confirm = ScriptedConfirm()
    senior_confirm = ScriptedConfirm(
        inbound=InboundDecision(action="draft"),
        reply=lambda draft: ReplyDecision(
            approved=True,
            answer=draft.draft_answer + "\nSenior note: also cap retry jitter at 60s.",
            save_skill=True,
        ),
    )

    async def main():
        relay = Relay("127.0.0.1", 0)
        await relay.start()
        j_hub, s_hub = Hub(), Hub()
        try:
            j_sess = await j_hub.spawn("main", junior_m, root=tmp_path,
                                       toolbox=Toolbox(local=False, mcp_config=None))
            await s_hub.spawn("main", model(text("idle")), root=senior_private_repo,
                              toolbox=Toolbox(local=True, mcp_config=None))

            j_node = SwaxNode(j_hub, junior_id, relay_url=relay.url, confirm=junior_confirm)
            s_node = SwaxNode(s_hub, senior_id, relay_url=relay.url, tags=["system-design", "python"],
                              role="senior", bio="12y backend", confirm=senior_confirm,
                              consultant_model=consultant_m1, shared_skills_dir=shared_dir)
            await j_node.connect()
            await s_node.connect()

            # 1) Full 3-Gate turn initiated by Junior's agent via send_message tool
            out = await j_hub.ask("main", "ask senior about webhook retries")
            tool_ret = returns(j_sess.harness.history, "send_message")[0].content

            # Verify approved_count incremented on relay
            peers = await j_node.list_peers()
            senior_peer = next(p for p in peers if p["address"] == senior_id.address)

            # 2) Ask a second question to verify the saved shared skill is accessible in the sandbox
            s_node.consultant_model = consultant_m2
            senior_confirm._reply = lambda d: ReplyDecision(approved=True, answer=d.draft_answer, save_skill=False)
            reply2 = await j_node.ask(from_session="main", to=senior_id.address,
                                      question="Remind me about webhook outbox pattern", tags=["system-design"])

            return out, tool_ret, senior_peer, reply2
        finally:
            await j_hub.close()
            await s_hub.close()
            await relay.close()

    out, tool_ret, senior_peer, reply2 = run(main())
    assert out == "Got senior architecture guidance!"
    # Gate 1 stripped the API key BEFORE leaving Junior's machine (2 asks total)
    assert len(junior_confirm.outbound_seen) == 2
    assert junior_confirm.outbound_seen[0].redactions
    assert "sk-or-v1-leak" not in junior_confirm.outbound_seen[0].question

    # Gate 2 received E2EE decrypted question without the secret
    assert len(senior_confirm.inbound_seen) == 2
    assert senior_confirm.inbound_seen[0].encrypted is True
    assert senior_confirm.inbound_seen[0].direct is True
    assert "sk-or-v1-leak" not in senior_confirm.inbound_seen[0].question

    # Consultant Sandbox had ZERO local/file/bash/messaging/coordinator tools!
    consultant_tools_1 = {t.name for t in consultant_m1.infos[0].function_tools}
    forbidden = {"bash", "read_file", "write_file", "str_replace", "grep", "glob",
                 "send_message", "spawn_agent", "message_agent", "search_skills", "read_skill",
                 "computer_look", "computer_click", "computer_type", "computer_press", "computer_scroll", "computer_open", "computer_wait", "ask_user", "search_meaning"}
    assert not (forbidden & consultant_tools_1)
    # Prompt injection framing was applied and NO private repo details leaked into consultant instructions
    assert "<untrusted_network_question>" in prompts(consultant_m1.seen[0])
    assert "top_secret" not in (consultant_m1.infos[0].instructions or "")
    assert "COMPANY_SECRET" not in (consultant_m1.infos[0].instructions or "")

    # Gate 3 Senior's edited note reached Junior inside the verified reply
    assert f"Confirmed Reply from {senior_id.address}" in tool_ret
    assert "Senior note: also cap retry jitter at 60s." in tool_ret
    assert senior_peer["approved_count"] == 1

    # Reusable shared skill was saved and exposed ONLY as read-only shared_skills in the 2nd ask
    saved = list_shared_skills(shared_dir)
    assert len(saved) == 1
    consultant_tools_2 = {t.name for t in consultant_m2.infos[0].function_tools}
    assert {"search_shared_skills", "read_shared_skill"} <= consultant_tools_2
    assert not (forbidden & consultant_tools_2)
    assert "transactional outbox" in reply2


def test_topic_routing_prefers_senior_and_withdraws_from_other_mentors(tmp_path):
    junior_id = Identity.load_or_create("junior", path=tmp_path / "j.json")
    dev_id = Identity.load_or_create("middev", path=tmp_path / "m.json")
    senior_id = Identity.load_or_create("architect", path=tmp_path / "s.json")

    senior_claimed = asyncio.Event()

    async def slow_dev_inbound(offer):
        # Mid-level dev takes longer to click -> Senior claims first and Relay withdraws offer!
        await asyncio.sleep(5)
        return InboundDecision(action="decline")

    async def fast_senior_inbound(offer):
        senior_claimed.set()
        return InboundDecision(action="draft")

    dev_confirm = ScriptedConfirm(inbound=slow_dev_inbound)
    senior_confirm = ScriptedConfirm(
        inbound=fast_senior_inbound,
        reply=lambda d: ReplyDecision(approved=True, answer="Use CQRS only when read/write scaling diverges."),
    )

    async def main():
        relay = Relay("127.0.0.1", 0)
        await relay.start()
        j_hub, d_hub, s_hub = Hub(), Hub(), Hub()
        try:
            j_node = SwaxNode(j_hub, junior_id, relay_url=relay.url, confirm=ScriptedConfirm())
            d_node = SwaxNode(d_hub, dev_id, relay_url=relay.url, tags=["python", "system-design"],
                              role="dev", confirm=dev_confirm)
            s_node = SwaxNode(s_hub, senior_id, relay_url=relay.url, tags=["python", "system-design"],
                              role="senior", confirm=senior_confirm,
                              consultant_model=model(text("Draft CQRS advice")))
            await asyncio.gather(j_node.connect(), d_node.connect(), s_node.connect())

            reply = await j_node.ask(from_session="main", to="?system-design,python",
                                     question="When should we introduce CQRS?")
            await asyncio.sleep(0.1)
            return reply
        finally:
            await asyncio.gather(j_hub.close(), d_hub.close(), s_hub.close())
            await relay.close()

    reply = run(main())
    assert f"Confirmed Reply from {senior_id.address}" in reply
    assert "CQRS" in reply
    # Other offered mentor got an automatic withdraw so their popup closes
    assert len(dev_confirm.withdrawn) == 1 and dev_confirm.withdrawn[0][1] == "claimed_by_other"


def test_gate1_cancel_gate2_decline_and_gate3_cancel_all_protect_users(tmp_path):
    j_id = Identity.load_or_create("junior", path=tmp_path / "j.json")
    s_id = Identity.load_or_create("senior", path=tmp_path / "s.json")

    async def main():
        relay = Relay("127.0.0.1", 0)
        await relay.start()
        j_hub, s_hub = Hub(), Hub()
        try:
            j_confirm = ScriptedConfirm(outbound=OutboundDecision(approved=False))
            s_confirm = ScriptedConfirm(inbound=InboundDecision(action="decline"))
            j_node = SwaxNode(j_hub, j_id, relay_url=relay.url, confirm=j_confirm)
            s_node = SwaxNode(s_hub, s_id, relay_url=relay.url, tags=["python"], role="senior",
                              confirm=s_confirm, consultant_model=model(text("SECRET DRAFT NEVER SENT")))
            await j_node.connect()
            await s_node.connect()

            # 1) Gate 1 cancel: Senior never even sees a popup
            r1 = await j_node.ask(from_session="main", to=s_id.address, question="q1")
            assert "Cancelled by user" in r1 and len(s_confirm.inbound_seen) == 0

            # 2) Gate 2 decline: Senior declines without drafting
            j_confirm._outbound = OutboundDecision(approved=True)
            r2 = await j_node.ask(from_session="main", to=s_id.address, question="q2")
            assert "declined" in r2.lower() and len(s_confirm.reply_seen) == 0

            # 3) Gate 3 cancel: Consultant drafts, Senior reviews and clicks Cancel -> draft NEVER leaves!
            s_confirm._inbound = InboundDecision(action="draft")
            s_confirm._reply = ReplyDecision(approved=False)
            r3 = await j_node.ask(from_session="main", to=s_id.address, question="q3")
            assert "SECRET DRAFT NEVER SENT" not in r3
            assert "cancelled" in r3.lower() or "declined" in r3.lower()
            assert len(s_confirm.reply_seen) == 1
        finally:
            await j_hub.close()
            await s_hub.close()
            await relay.close()

    run(main())


def test_senior_manual_reply_and_focus_modes_dnd_and_idle_only(tmp_path):
    j_id = Identity.load_or_create("junior", path=tmp_path / "j.json")
    s_id = Identity.load_or_create("senior", path=tmp_path / "s.json")
    gate = asyncio.Event()
    started = asyncio.Event()

    async def busy_step(messages):
        started.set()
        await gate.wait()
        return text("senior done")

    async def main():
        relay = Relay("127.0.0.1", 0)
        await relay.start()
        j_hub, s_hub = Hub(), Hub()
        try:
            await s_hub.spawn("main", model(busy_step), root=tmp_path,
                              toolbox=Toolbox(local=False, mcp_config=None))
            s_confirm = ScriptedConfirm(
                inbound=InboundDecision(action="manual", manual_answer="Use Postgres advisory locks here."))
            j_node = SwaxNode(j_hub, j_id, relay_url=relay.url, confirm=ScriptedConfirm())
            s_node = SwaxNode(s_hub, s_id, relay_url=relay.url, tags=["db"], role="senior", confirm=s_confirm)
            await j_node.connect()
            await s_node.connect()

            # 1) Manual reply bypasses consultant drafting & arrives E2EE
            r_manual = await j_node.ask(from_session="main", to=s_id.address, question="lock strategy?")
            assert "Use Postgres advisory locks here." in r_manual and len(s_confirm.reply_seen) == 0

            # 2) DND blocks requests without popping up
            await s_node.set_status("dnd")
            r_dnd = await j_node.ask(from_session="main", to=s_id.address, question="hey?")
            assert "DND" in r_dnd and len(s_confirm.inbound_seen) == 1

            # 3) idle-only auto-declines while Senior's own main session is busy!
            await s_node.set_status("idle-only")
            busy_turn = asyncio.create_task(s_hub.ask("main", "work on my own task"))
            await started.wait()
            r_busy = await j_node.ask(from_session="main", to=s_id.address, question="interrupt?")
            assert "declined" in r_busy.lower() and len(s_confirm.inbound_seen) == 1
            gate.set()
            await busy_turn
        finally:
            await j_hub.close()
            await s_hub.close()
            await relay.close()

    run(main())


def test_queue_confirm_handler_and_headless_net_ops(tmp_path):
    """Verify QueueConfirmHandler (EventBus + decide) and Headless JSONL net_connect/net_peers/net_decide."""
    async def main():
        relay = Relay("127.0.0.1", 0)
        await relay.start()
        j_hub, s_hub = Hub(), Hub()
        try:
            j_q = QueueConfirmHandler(j_hub)
            s_q = QueueConfirmHandler(s_hub)
            j_id = Identity.load_or_create("j_cli", path=tmp_path / "jc.json")
            s_id = Identity.load_or_create("s_cli", path=tmp_path / "sc.json")

            # Auto-drive the queue events just like a headless UI or /net CLI commands would
            j_hub.events.subscribe(
                lambda e: j_q.decide(e.data["req_id"], {"approved": True}) if e.kind == "net_confirm_outbound" else None)
            s_hub.events.subscribe(
                lambda e: s_q.decide(e.data["req_id"], {"action": "draft"}) if e.kind == "net_confirm_inbound" else None)
            s_hub.events.subscribe(
                lambda e: s_q.decide(e.data["req_id"], {"approved": True, "answer": e.data["draft"] + " [OK]"})
                if e.kind == "net_confirm_reply" else None)

            j_node = SwaxNode(j_hub, j_id, relay_url=relay.url, confirm=j_q)
            s_node = SwaxNode(s_hub, s_id, relay_url=relay.url, tags=["arch"], role="senior",
                              confirm=s_q, consultant_model=model(text("Event-driven works best.")))
            await j_node.connect()
            await s_node.connect()

            reply = await j_node.ask(from_session="main", to="?arch", question="monolith vs event-driven?")
            assert "Event-driven works best. [OK]" in reply

            # Also verify Headless JSONL net_connect, net_peers, net_disconnect directly
            import io
            out_buf = io.StringIO()
            hl = Headless(io.StringIO(""), out_buf)
            await hl.hub.spawn("main", model(text("ok")), root=tmp_path,
                               toolbox=Toolbox(local=False, mcp_config=None))
            await hl.handle(json.dumps({
                "id": "c1", "kind": "net_connect", "handle": "headless_dev",
                "relay": relay.url, "tags": ["rust"], "identity_path": str(tmp_path / "hl.json"),
            }))
            await hl.handle(json.dumps({"id": "p1", "kind": "net_peers"}))
            await hl.handle(json.dumps({"id": "d1", "kind": "net_disconnect"}))
            await hl.hub.close()

            msgs = [json.loads(line) for line in out_buf.getvalue().splitlines()]
            replies_by_id = {m["id"]: m for m in msgs if m.get("type") == "reply"}
            assert replies_by_id["c1"]["ok"] and replies_by_id["c1"]["result"]["address"].startswith("@headless_dev#")
            assert replies_by_id["p1"]["ok"] and len(replies_by_id["p1"]["result"]) >= 3
            assert replies_by_id["d1"]["ok"] is True
        finally:
            await j_hub.close()
            await s_hub.close()
            await relay.close()

    run(main())
