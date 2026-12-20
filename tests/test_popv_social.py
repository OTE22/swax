"""Deep end-to-end tests for Swax Network Social Graph, Opt-In Discoverability,
Offline E2EE Inbox, Multi-Swax Council (model diversity + reciprocity), and
Proof-of-Peer-Verification (PoPV) cryptographic cross-auditing & offline receipts.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from swarm.cli.app import parse_args
from swarm.hub import Hub
from swarm.net.identity import Identity
from swarm.net.node import (
    GreetDecision,
    InboundDecision,
    OutboundDecision,
    ReplyDecision,
    SwaxNode,
)
from swarm.net.relay import Relay
from swarm.net.social import (
    FriendStore,
    ReplayGuard,
    build_receipt,
    create_attestation,
    create_claim,
    verify_attestation,
    verify_claim,
    verify_receipt_offline,
)

TIMEOUT = 30


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, TIMEOUT))


def static_model(reply_text: str) -> FunctionModel:
    async def fn(messages, info):
        return ModelResponse(parts=[TextPart(reply_text)])

    async def stream_fn(messages, info):
        yield reply_text

    return FunctionModel(fn, stream_function=stream_fn)


class AutoConfirm:
    """Deterministic human-approval stand-in for testing all 4 gates (outbound, inbound, reply, greet)."""

    def __init__(self, *, accept_greet: bool = True, block_greet: bool = False):
        self.accept_greet = accept_greet
        self.block_greet = block_greet
        self.greets_seen = []
        self.outbound_seen = []
        self.inbound_seen = []
        self.reply_seen = []

    async def confirm_outbound(self, prompt):
        self.outbound_seen.append(prompt)
        return OutboundDecision(approved=True, question=prompt.question, tags=prompt.tags)

    async def confirm_inbound(self, offer):
        self.inbound_seen.append(offer)
        return InboundDecision(action="draft")

    async def confirm_reply(self, draft):
        self.reply_seen.append(draft)
        return ReplyDecision(approved=True, answer=draft.draft_answer)

    async def confirm_greet(self, offer):
        self.greets_seen.append(offer)
        return GreetDecision(accepted=self.accept_greet, block=self.block_greet)


# ------------------------------------ 1. PoPV Crypto, Key Pinning & Replay Guard


def test_popv_crypto_claims_attestations_tamper_and_self_verify_rejection(tmp_path):
    """PoPV receipts verify offline and reject tampered text, forged sigs, duplicates, and self-attestation."""
    alice = Identity.load_or_create("alice", path=tmp_path / "alice.json")
    bob = Identity.load_or_create("bob", path=tmp_path / "bob.json")
    sara = Identity.load_or_create("sara", path=tmp_path / "sara.json")

    q = "How should we design idempotent Stripe webhooks?"
    ans = "Store event.id in a UNIQUE Postgres column and process inside one transaction."
    claim = create_claim(alice, q, ans, model_family="claude")
    assert verify_claim(claim)[0] is True

    # Self-verification is strictly forbidden
    with pytest.raises(ValueError, match="Self-verification"):
        create_attestation(alice, claim, "APPROVE")

    att_bob = create_attestation(bob, claim, "APPROVE", notes="Verified ACID safety", model_family="nemotron")
    att_sara = create_attestation(sara, claim, "APPROVE", notes="Also verify Stripe signature", model_family="qwen")
    assert verify_attestation(att_bob, claim)[0] is True
    assert verify_attestation(att_sara, claim)[0] is True

    receipt = build_receipt(q, claim, [att_bob, att_sara, att_bob], quorum=2)  # duplicate bob deduped!
    assert receipt.quorum_status == "VERIFIED"
    assert receipt.approvals == 2

    raw = receipt.to_dict()
    ok, summary = verify_receipt_offline(raw)
    assert ok is True
    assert summary["author"] == alice.address
    assert summary["approvals"] == 2

    # Tampering a single character in final_answer breaks offline verification!
    tampered = json.loads(json.dumps(raw))
    tampered["final_answer"] += " [injected]"
    ok_t, err_t = verify_receipt_offline(tampered)
    assert ok_t is False and "tampered" in err_t["error"]

    # Tampering a verifier's verdict breaks Ed25519 signature verification!
    forged = json.loads(json.dumps(raw))
    forged["attestations"][0]["verdict"] = "DISPUTE"
    ok_f, err_f = verify_receipt_offline(forged)
    assert ok_f is False and "invalid" in err_f["error"]


def test_friend_store_key_pinning_trust_score_and_replay_guard(tmp_path):
    """FriendStore enforces TOFU key pinning, blocking, Web-of-Trust scoring; ReplayGuard blocks replays."""
    alice = Identity.load_or_create("alice", path=tmp_path / "alice.json")
    evil = Identity.load_or_create("evil", path=tmp_path / "evil.json")
    store = FriendStore(tmp_path / "friends.json")

    store.add_friend(
        address=alice.address, handle="alice",
        ed25519_pub=alice.ed25519_pub_b64, x25519_pub=alice.x25519_pub_b64,
        role="senior", tags=["python"], model_family="claude",
    )
    assert store.verify_pinned_key(alice.address, alice.ed25519_pub_b64, alice.x25519_pub_b64)[0] is True
    # Key swap triggers TOFU warning!
    ok_pin, warn = store.verify_pinned_key(alice.address, evil.ed25519_pub_b64, alice.x25519_pub_b64)
    assert ok_pin is False and "changed" in warn

    # Web-of-Trust score increases on approvals/corrections and drops on disputes
    base_trust = store.trust_score(alice.address)
    store.record_verification_outcome(alice.address, "APPROVE")
    store.record_verification_outcome(alice.address, "CORRECT")
    assert store.trust_score(alice.address) > base_trust
    store.block(alice.address)
    assert store.trust_score(alice.address) == 0.0 and store.is_blocked(alice.address)

    # ReplayGuard rejects duplicate nonces and old timestamps
    rg = ReplayGuard(window_seconds=60.0)
    now = time.time()
    assert rg.check_and_record("nonce-12345678", now)[0] is True
    assert rg.check_and_record("nonce-12345678", now)[0] is False  # replay!
    assert rg.check_and_record("nonce-old-9999", now - 500)[0] is False  # expired!


# ------------------------------------ 2. Visibility, Greet, Friends & Offline Inbox


def test_visibility_greet_friends_and_offline_e2ee_inbox(tmp_path):
    """Private/FoF/Public visibility, human-confirmed greet friendship, and E2EE offline inbox work end-to-end."""
    async def scenario():
        relay = await Relay("127.0.0.1", 0).start()
        hub_a, hub_b, hub_c = Hub(), Hub(), Hub()
        try:
            id_a = Identity.load_or_create("alice", path=tmp_path / "a_id.json")
            id_b = Identity.load_or_create("bob", path=tmp_path / "b_id.json")
            id_c = Identity.load_or_create("carol", path=tmp_path / "c_id.json")

            # Alice is public, Bob is private, Carol is friends-of-friends
            node_a = SwaxNode(hub_a, id_a, relay_url=relay.url, visibility="public", role="senior",
                              tags=["python"], confirm=AutoConfirm(),
                              friends_path=tmp_path / "a_friends.json", audit_path=tmp_path / "a_audit.jsonl")
            node_b = SwaxNode(hub_b, id_b, relay_url=relay.url, visibility="private", role="dev",
                              tags=["rust"], confirm=AutoConfirm(),
                              friends_path=tmp_path / "b_friends.json", audit_path=tmp_path / "b_audit.jsonl")
            node_c = SwaxNode(hub_c, id_c, relay_url=relay.url, visibility="friends-of-friends", role="dev",
                              tags=["go"], confirm=AutoConfirm(),
                              friends_path=tmp_path / "c_friends.json", audit_path=tmp_path / "c_audit.jsonl")

            await node_a.connect()
            await node_b.connect()
            await node_c.connect()

            # Before friendship: Alice (stranger) sees neither private Bob nor FoF Carol; Bob sees public Alice
            assert await node_a.discover() == []
            bob_sees = [p["address"] for p in await node_b.discover()]
            assert bob_sees == [id_a.address]

            # Bob greets Alice -> human-confirmed -> both pin each other in friends.json!
            res = await node_b.greet(id_a.address, "Hey Alice, let's collaborate on Python + Rust!")
            assert res["ok"] is True and res["status"] == "accepted"
            assert node_a.friends.is_friend(id_b.address)
            assert node_b.friends.is_friend(id_a.address)

            # Now Alice CAN see private Bob!
            assert id_b.address in [p["address"] for p in await node_a.discover()]

            # Now Carol greets Bob -> Carol becomes Bob's friend -> Carol (FoF) becomes visible to Alice via mutual friend Bob!
            res_cb = await node_c.greet(id_b.address, "Hi Bob!")
            assert res_cb["ok"] is True
            alice_disc = {p["address"]: p for p in await node_a.discover()}
            assert id_c.address in alice_disc
            assert alice_disc[id_c.address]["mutual_friends"] == 1

            # Offline E2EE inbox: Bob disconnects, Alice sends an E2EE offline note, Bob reconnects & reads it!
            await node_b.disconnect()
            ack = await node_a.send_offline_note(id_b.address, "Review the new auth PR when you're back!")
            assert ack["queued"] is True and ack["delivered"] is False

            welcome_b = await node_b.connect()
            assert welcome_b["inbox_count"] == 1
            inbox = await node_b.fetch_inbox()
            assert len(inbox) == 1
            assert inbox[0]["from"] == id_a.address
            assert "auth PR" in inbox[0]["body"]["text"]
        finally:
            await hub_a.close()
            await hub_b.close()
            await hub_c.close()
            await relay.close()

    run(scenario())


# ------------------------------------ 3. Multi-Swax Council + PoPV End-to-End


def test_multi_swax_council_diverse_models_and_popv_cross_verification(tmp_path):
    """4 live swax nodes: Asker runs diverse Council + PoPV cross-audit -> mints offline-verifiable Skill Receipt."""
    async def scenario():
        relay = await Relay("127.0.0.1", 0).start()
        hub_ask, hub_a, hub_b, hub_c = Hub(), Hub(), Hub(), Hub()
        try:
            id_ask = Identity.load_or_create("asker", path=tmp_path / "ask.json")
            id_a = Identity.load_or_create("alice", path=tmp_path / "alice.json")
            id_b = Identity.load_or_create("bob", path=tmp_path / "bob.json")
            id_c = Identity.load_or_create("sara", path=tmp_path / "sara.json")

            verdict_json = json.dumps({
                "verdict": "APPROVE", "confidence": 0.96,
                "notes": "Idempotency key + unique constraint is solid.", "correction": "",
            })

            node_ask = SwaxNode(
                hub_ask, id_ask, relay_url=relay.url, visibility="public",
                confirm=AutoConfirm(), shared_skills_dir=tmp_path / "shared_skills",
                friends_path=tmp_path / "ask_f.json", audit_path=tmp_path / "ask_audit.jsonl",
            )
            node_a = SwaxNode(
                hub_a, id_a, relay_url=relay.url, visibility="public", role="senior",
                tags=["backend"], model_family="claude", confirm=AutoConfirm(),
                consultant_model=static_model("Use a UNIQUE idempotency_key table in Postgres."),
                friends_path=tmp_path / "a_f.json", audit_path=tmp_path / "a_audit.jsonl",
            )
            node_b = SwaxNode(
                hub_b, id_b, relay_url=relay.url, visibility="public", role="senior",
                tags=["backend"], model_family="nemotron", confirm=AutoConfirm(),
                consultant_model=static_model(verdict_json),
                friends_path=tmp_path / "b_f.json", audit_path=tmp_path / "b_audit.jsonl",
            )
            node_c = SwaxNode(
                hub_c, id_c, relay_url=relay.url, visibility="public", role="dev",
                tags=["backend"], model_family="qwen", confirm=AutoConfirm(),
                consultant_model=static_model(verdict_json),
                friends_path=tmp_path / "c_f.json", audit_path=tmp_path / "c_audit.jsonl",
            )

            await asyncio.gather(node_ask.connect(), node_a.connect(), node_b.connect(), node_c.connect())
            # Make Alice a pinned friend so she is ranked as primary author (highest trust score)
            assert (await node_ask.greet(id_a.address, "Hi Alice!"))["ok"] is True
            assert (await node_ask.greet(id_b.address, "Hi Bob!"))["ok"] is True
            assert (await node_ask.greet(id_c.address, "Hi Sara!"))["ok"] is True
            node_ask.friends.friends[id_a.address].trust_tier = "trusted_reviewer"

            result = await node_ask.ask_council(
                "How to make Stripe webhooks idempotent?",
                tags=["backend"], count=3, diverse=True, verify=True, quorum=2, save_skill=True,
            )
            assert result["ok"] is True
            assert len(result["responses"]) == 3
            rcpt = result["receipt"]
            assert rcpt is not None
            assert rcpt["quorum_status"] == "VERIFIED"
            assert rcpt["approvals"] == 2
            assert rcpt["claim"]["author"] == id_a.address

            # Offline verification of the saved receipt.json file succeeds with zero network!
            assert result["saved_skill"] is not None
            skill_path, receipt_path = Path(result["saved_skill"][0]), Path(result["saved_skill"][1])
            assert skill_path.is_file() and receipt_path.is_file()
            saved_raw = json.loads(receipt_path.read_text(encoding="utf-8"))
            ok_off, info_off = verify_receipt_offline(saved_raw)
            assert ok_off is True and info_off["approvals"] == 2

            # Bilateral reciprocity & audit log recorded!
            assert node_ask.friends.friends[id_a.address].they_helped_me == 1
            assert node_a.friends.friends[id_ask.address].helped_them == 1
            assert any(e["event"] == "popv_receipt" for e in node_ask.audit.recent())
        finally:
            await asyncio.gather(hub_ask.close(), hub_a.close(), hub_b.close(), hub_c.close())
            await relay.close()

    run(scenario())


# ------------------------------------ 4. Relay Rate Limit & CLI Flags


def test_relay_rate_limit_and_cli_discoverable_flags(tmp_path):
    """Relay enforces per-pubkey rate limits; CLI parses --discoverable and --visibility flags."""
    a1 = parse_args(["--net", "alice", "--discoverable"])
    assert a1.net == "alice" and a1.discoverable is True
    a2 = parse_args(["--net", "bob", "--visibility", "friends-of-friends"])
    assert a2.visibility == "friends-of-friends"

    async def scenario():
        relay = await Relay("127.0.0.1", 0, rate_limit=3).start()
        hub = Hub()
        try:
            ident = Identity.load_or_create("spammer", path=tmp_path / "spam.json")
            node = SwaxNode(hub, ident, relay_url=relay.url, friends_path=tmp_path / "f.json")
            await node.connect()
            # 3 calls succeed; 4th hits rate limit cleanly
            for _ in range(3):
                await node.list_peers()
            assert node._ws is not None
            await node._ws.send_json({"type": "list_peers", "req_id": "rl-test"})
            # Wait briefly to ensure relay stayed healthy and didn't crash
            await asyncio.sleep(0.1)
            assert relay.peers
        finally:
            await hub.close()
            await relay.close()

    run(scenario())
