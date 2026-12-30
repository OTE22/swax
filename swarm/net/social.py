"""Swax Network Social Graph, Security Hardening, and Proof-of-Peer-Verification (PoPV) Crypto.

Provides:
  1. FriendStore (`~/.swax/friends.json`) — human-approved friends with Ed25519/X25519 key pinning (TOFU),
     blocking, bilateral reciprocity counters, and local Web-of-Trust scoring.
  2. ReplayGuard — nonce + ±120s timestamp window preventing replay of captured signed envelopes.
  3. AuditLog (`~/.swax/net_audit.jsonl`) — append-only local audit trail of approved network events.
  4. PoPV Crypto Engine — SignedClaim, SignedAttestation (APPROVE | CORRECT | DISPUTE),
     VerificationReceipt, offline cryptographic verification (`verify_receipt_offline`),
     and saving peer-verified skills to `~/.swax/shared_skills/`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from swarm import paths as _paths
from swarm.net.identity import (
    Identity,
    canonical_bytes,
    fingerprint_from_pub,
    is_key,
    verify_signature,
)

VisibilityMode = Literal["private", "friends-of-friends", "public"]
VALID_VISIBILITIES = ("private", "friends-of-friends", "public")
TrustTier = Literal["friend", "trusted_reviewer"]
Verdict = Literal["APPROVE", "CORRECT", "DISPUTE"]
VALID_VERDICTS = ("APPROVE", "CORRECT", "DISPUTE")

REPLAY_WINDOW_SECONDS = 120.0
SENT_GREET_TTL_SECONDS = 3 * 86_400.0
_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_hex(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# ----------------------------------------------------------- Replay Guard ---


class ReplayGuard:
    """Rejects replayed nonces and timestamps outside ±REPLAY_WINDOW_SECONDS."""

    def __init__(self, window_seconds: float = REPLAY_WINDOW_SECONDS):
        self.window = float(window_seconds)
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def check_and_record(self, nonce: str, timestamp: float) -> tuple[bool, str]:
        if not 8 <= len(nonce or "") <= 128:
            return False, "missing, short or long nonce"
        now = time.time()
        if not abs(now - float(timestamp)) <= self.window:         # NaN is neither more nor less
            return False, f"timestamp outside ±{int(self.window)}s replay window"
        with self._lock:
            # Prune expired entries
            cutoff = now - self.window * 2
            expired = [k for k, ts in self._seen.items() if ts < cutoff]
            for k in expired:
                self._seen.pop(k, None)
            if nonce in self._seen:
                return False, "replayed nonce detected"
            self._seen[nonce] = now
        return True, ""


# ------------------------------------------------------------- Audit Log ---


MAX_LOG_BYTES = 10 * 1024 * 1024


class AuditLog:
    """Append-only local JSONL audit log (`~/.swax/net_audit.jsonl`). Strangers can cause entries, so it has a limit: a full
    log becomes `net_audit.old.jsonl`, in place of the one before."""

    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else (_paths.swax_home() / "net_audit.jsonl")

    def record(self, event_type: str, data: dict[str, Any]) -> None:
        entry = {"ts": _now_iso(), "event": event_type, **data}
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with self._lock:
            try:
                if self.path.is_file() and self.path.stat().st_size > MAX_LOG_BYTES:
                    os.replace(self.path, self._old)
                _paths.add_private(self.path, line)
            except OSError:
                pass

    @property
    def _old(self) -> Path:
        return self.path.with_suffix(".old.jsonl")

    def recent(self, limit: int = 25) -> list[dict[str, Any]]:
        lines: list[str] = []
        for path in (self.path, self._old):
            if len(lines) < limit:
                try:
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() + lines
                except OSError:
                    continue
        out: list[dict[str, Any]] = []
        for raw in lines[-max(1, limit):]:
            try:
                out.append(json.loads(raw))
            except ValueError:
                continue
        return out


# ------------------------------------------------- Friends & Web of Trust ---


@dataclass
class FriendRecord:
    address: str
    handle: str
    ed25519_pub: str
    x25519_pub: str
    role: str = "dev"
    tags: list[str] = field(default_factory=list)
    model_family: str = ""
    trust_tier: TrustTier = "friend"
    added_at: str = field(default_factory=_now_iso)
    helped_them: int = 0
    they_helped_me: int = 0
    verified_approvals: int = 0
    verified_corrections: int = 0
    verified_disputes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FriendRecord:
        tier = raw.get("trust_tier", "friend")
        if tier not in ("friend", "trusted_reviewer"):
            tier = "friend"
        return cls(
            address=str(raw["address"]),
            handle=str(raw.get("handle", "")),
            ed25519_pub=str(raw["ed25519_pub"]),
            x25519_pub=str(raw["x25519_pub"]),
            role=str(raw.get("role", "dev")),
            tags=[str(t) for t in (raw.get("tags") or [])],
            model_family=str(raw.get("model_family", "")),
            trust_tier=tier,  # type: ignore[arg-type]
            added_at=str(raw.get("added_at") or _now_iso()),
            helped_them=int(raw.get("helped_them", 0)),
            they_helped_me=int(raw.get("they_helped_me", 0)),
            verified_approvals=int(raw.get("verified_approvals", 0)),
            verified_corrections=int(raw.get("verified_corrections", 0)),
            verified_disputes=int(raw.get("verified_disputes", 0)),
        )


class FriendStore:
    """Persistent human-approved friend graph with TOFU key pinning, blocking, reciprocity & Web-of-Trust."""

    def __init__(self, path: Path | None = None):
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self.friends: dict[str, FriendRecord] = {}
        self.blocked: set[str] = set()
        self.sent_greets: dict[str, dict[str, Any]] = {}     # req_id -> {"to", "ts"}: requests we made
        self.load()

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else (_paths.swax_home() / "friends.json")

    def load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                self.friends = {}
                self.blocked = set()
                return
            try:                    # never taken for "no friends, nobody blocked": the next change would write that down
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not all(isinstance(raw.get(k, kind()), kind) for k, kind in (("friends", dict), ("blocked", list), ("sent_greets", dict))):
                    raise ValueError("it holds something else")
            except (OSError, ValueError, AttributeError) as exc:
                raise ValueError(f"Your friends list can't be read: {self.path} ({exc}). Repair that file or restore it from a backup. "
                                 "Without one, rename it: swax then starts a new list, and nobody is blocked any more.") from None
            self.friends = {}
            for addr, entry in raw.get("friends", {}).items():
                try:
                    self.friends[addr] = FriendRecord.from_dict(entry)
                except (KeyError, TypeError, ValueError):
                    continue
            self.blocked = {str(x) for x in raw.get("blocked", []) if str(x).strip()}
            self.sent_greets = {str(k): v for k, v in raw.get("sent_greets", {}).items()
                                if isinstance(v, dict)}

    def save(self) -> None:
        with self._lock:
            try:
                data = {
                    "version": 1,
                    "friends": {k: v.to_dict() for k, v in self.friends.items()},
                    "blocked": sorted(self.blocked),
                    "sent_greets": self.sent_greets,
                }
                _paths.write_private(self.path, json.dumps(data, indent=2))
            except OSError:
                pass

    # A friendship needs both sides, so an acceptance only counts if we sent that request.
    def remember_greet(self, req_id: str, to: str) -> None:
        cutoff = time.time() - SENT_GREET_TTL_SECONDS
        self.sent_greets = {k: v for k, v in self.sent_greets.items() if float(v.get("ts", 0)) > cutoff}
        self.sent_greets[req_id] = {"to": to, "ts": time.time()}
        self.save()

    def greet_was_sent_to(self, req_id: str, address: str) -> bool:
        to = str((self.sent_greets.get(req_id) or {}).get("to", ""))
        return bool(to) and (to == address or ("#" not in to and address.startswith(f"{to}#")))

    def forget_greet(self, req_id: str) -> None:
        if self.sent_greets.pop(req_id, None) is not None:
            self.save()

    def resolve(self, name: str) -> str:
        """Turn 'alice', '@Alice' or '@alice#fp' into an address. A bare handle that belongs to one
        friend becomes that friend's full address, so a stranger with the same handle can't answer."""
        clean = "@" + name.strip().lower().lstrip("@")
        if "#" in clean:
            return clean
        known = [a for a in self.friends if a.startswith(f"{clean}#")]
        if len(known) > 1:
            raise ValueError(f"You have {len(known)} friends called {clean}. Use the full address: {', '.join(known)}")
        return known[0] if known else clean

    def is_friend(self, address: str) -> bool:
        return address in self.friends

    def _blocks_of(self, address: str) -> set[str]:
        """The key counts, not the name: a new name takes a second."""
        key = address.rpartition("#")[2]
        return {b for b in self.blocked if b == address or "#" in address and b.rpartition("#")[2] == key}

    def is_blocked(self, address: str) -> bool:
        return bool(self._blocks_of(address))

    def friend_addresses(self) -> list[str]:
        return sorted(self.friends.keys())

    def add_friend(
        self,
        *,
        address: str,
        handle: str,
        ed25519_pub: str,
        x25519_pub: str,
        role: str = "dev",
        tags: list[str] | None = None,
        model_family: str = "",
        trust_tier: TrustTier = "friend",
    ) -> FriendRecord:
        """Add or update a human-approved friend (verifies fingerprint matches Ed25519 pubkey)."""
        fp = fingerprint_from_pub(ed25519_pub)
        if not address.endswith(f"#{fp}"):
            raise ValueError(f"Address {address!r} does not match Ed25519 key fingerprint #{fp}")
        self.blocked -= self._blocks_of(address)
        existing = self.friends.get(address)
        if existing is not None:
            if existing.ed25519_pub != ed25519_pub or existing.x25519_pub != x25519_pub:
                raise ValueError(f"Key mismatch for pinned friend {address} — possible MITM or key rotation!")
            existing.role = role or existing.role
            if tags is not None:
                existing.tags = list(tags)
            if model_family:
                existing.model_family = model_family
            existing.trust_tier = trust_tier
            rec = existing
        else:
            rec = FriendRecord(
                address=address,
                handle=handle,
                ed25519_pub=ed25519_pub,
                x25519_pub=x25519_pub,
                role=role,
                tags=list(tags or []),
                model_family=model_family,
                trust_tier=trust_tier,
            )
            self.friends[address] = rec
        self.save()
        return rec

    def verify_pinned_key(self, address: str, ed25519_pub: str, x25519_pub: str = "") -> tuple[bool, str]:
        """TOFU key pinning check for known friends."""
        rec = self.friends.get(address)
        if rec is None:
            return True, ""
        if rec.ed25519_pub != ed25519_pub:
            return False, f"WARNING: Ed25519 key for pinned friend {address} changed!"
        if x25519_pub and rec.x25519_pub != x25519_pub:
            return False, f"WARNING: X25519 encryption key for pinned friend {address} changed!"
        return True, ""

    def remove_friend(self, address: str) -> bool:
        removed = self.friends.pop(address, None) is not None
        if removed:
            self.save()
        return removed

    def block(self, address: str) -> None:
        self.friends.pop(address, None)
        self.blocked.add(address)
        self.save()

    def unblock(self, address: str) -> bool:
        if theirs := self._blocks_of(address):
            self.blocked -= theirs
            self.save()
        return bool(theirs)

    def record_helped_them(self, address: str) -> None:
        if rec := self.friends.get(address):
            rec.helped_them += 1
            self.save()

    def record_they_helped_me(self, address: str) -> None:
        if rec := self.friends.get(address):
            rec.they_helped_me += 1
            self.save()

    def record_verification_outcome(self, address: str, verdict: Verdict) -> None:
        rec = self.friends.get(address)
        if rec is None:
            return
        if verdict == "APPROVE":
            rec.verified_approvals += 1
        elif verdict == "CORRECT":
            rec.verified_corrections += 1
        elif verdict == "DISPUTE":
            rec.verified_disputes += 1
        self.save()

    def trust_score(self, address: str) -> float:
        """Local Web-of-Trust score in [0.1, 5.0] (0.0 if blocked)."""
        if self.is_blocked(address):
            return 0.0
        rec = self.friends.get(address)
        if rec is None:
            return 0.35
        base = 1.5 if rec.trust_tier == "trusted_reviewer" else 1.0
        score = (
            base
            + 0.15 * rec.verified_approvals
            + 0.20 * rec.verified_corrections
            - 0.25 * rec.verified_disputes
            + 0.05 * min(rec.they_helped_me, 10)
        )
        return round(max(0.1, min(5.0, score)), 2)

    def reciprocity_balance(self, address: str) -> int:
        """Positive = I helped them more; negative = they helped me more."""
        rec = self.friends.get(address)
        if rec is None:
            return 0
        return rec.helped_them - rec.they_helped_me

    def describe(self) -> list[dict[str, Any]]:
        rows = []
        for rec in self.friends.values():
            rows.append({
                **rec.to_dict(),
                "trust_score": self.trust_score(rec.address),
                "reciprocity": self.reciprocity_balance(rec.address),
            })
        rows.sort(key=lambda r: (-r["trust_score"], r["address"]))
        return rows


# ------------------------------------ Proof of Peer Verification (PoPV) ---


@dataclass
class SignedClaim:
    claim_id: str
    question_hash: str
    answer_hash: str
    answer: str
    author: str
    author_ed_pub: str
    model_family: str
    timestamp: float
    nonce: str
    signature: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SignedClaim:
        return cls(
            claim_id=str(raw["claim_id"]),
            question_hash=str(raw["question_hash"]),
            answer_hash=str(raw["answer_hash"]),
            answer=str(raw["answer"]),
            author=str(raw["author"]),
            author_ed_pub=str(raw["author_ed_pub"]),
            model_family=str(raw.get("model_family", "")),
            timestamp=float(raw["timestamp"]),
            nonce=str(raw["nonce"]),
            signature=str(raw["signature"]),
        )


@dataclass
class SignedAttestation:
    claim_id: str
    question_hash: str
    answer_hash: str
    verdict: Verdict
    notes: str
    correction: str
    confidence: float
    verifier: str
    verifier_ed_pub: str
    model_family: str
    timestamp: float
    nonce: str
    signature: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SignedAttestation:
        v = str(raw["verdict"]).upper()
        if v not in VALID_VERDICTS:
            raise ValueError(f"Invalid verdict {v!r}")
        return cls(
            claim_id=str(raw["claim_id"]),
            question_hash=str(raw["question_hash"]),
            answer_hash=str(raw["answer_hash"]),
            verdict=v,  # type: ignore[arg-type]
            notes=str(raw.get("notes", "")),
            correction=str(raw.get("correction", "")),
            confidence=float(raw.get("confidence", 0.8)),
            verifier=str(raw["verifier"]),
            verifier_ed_pub=str(raw["verifier_ed_pub"]),
            model_family=str(raw.get("model_family", "")),
            timestamp=float(raw["timestamp"]),
            nonce=str(raw["nonce"]),
            signature=str(raw["signature"]),
        )


@dataclass
class VerificationReceipt:
    receipt_id: str
    question: str
    question_hash: str
    final_answer: str
    final_answer_hash: str
    claim: SignedClaim
    attestations: list[SignedAttestation]
    quorum_status: Literal["VERIFIED", "CORRECTED", "PARTIAL", "DISPUTED"]
    approvals: int
    corrections: int
    disputes: int
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "receipt_id": self.receipt_id,
            "question": self.question,
            "question_hash": self.question_hash,
            "final_answer": self.final_answer,
            "final_answer_hash": self.final_answer_hash,
            "claim": self.claim.to_dict(),
            "attestations": [a.to_dict() for a in self.attestations],
            "quorum_status": self.quorum_status,
            "approvals": self.approvals,
            "corrections": self.corrections,
            "disputes": self.disputes,
            "created_at": self.created_at,
        }


def _claim_signing_payload(
    claim_id: str, question_hash: str, answer_hash: str, author: str,
    model_family: str, timestamp: float, nonce: str,
) -> bytes:
    return canonical_bytes({
        "kind": "popv_claim_v1",
        "claim_id": claim_id,
        "question_hash": question_hash,
        "answer_hash": answer_hash,
        "author": author,
        "model_family": model_family,
        "timestamp": timestamp,
        "nonce": nonce,
    })


def _attestation_signing_payload(
    claim_id: str, question_hash: str, answer_hash: str, verdict: str,
    notes: str, correction: str, confidence: float, verifier: str,
    model_family: str, timestamp: float, nonce: str,
) -> bytes:
    return canonical_bytes({
        "kind": "popv_attestation_v1",
        "claim_id": claim_id,
        "question_hash": question_hash,
        "answer_hash": answer_hash,
        "verdict": verdict,
        "notes": notes,
        "correction": correction,
        "confidence": round(float(confidence), 3),
        "verifier": verifier,
        "model_family": model_family,
        "timestamp": timestamp,
        "nonce": nonce,
    })


def create_claim(identity: Identity, question: str, answer: str, *, model_family: str = "") -> SignedClaim:
    q_hash = sha256_hex(question)
    a_hash = sha256_hex(answer)
    ts = round(time.time(), 3)
    nonce = os.urandom(12).hex()
    claim_id = f"clm-{sha256_hex(f'{q_hash}:{a_hash}:{identity.address}:{nonce}')[:12]}"
    sig = identity.sign_bytes(_claim_signing_payload(
        claim_id, q_hash, a_hash, identity.address, model_family, ts, nonce,
    ))
    return SignedClaim(
        claim_id=claim_id,
        question_hash=q_hash,
        answer_hash=a_hash,
        answer=answer,
        author=identity.address,
        author_ed_pub=identity.ed25519_pub_b64,
        model_family=model_family,
        timestamp=ts,
        nonce=nonce,
        signature=sig,
    )


def verify_claim(claim: SignedClaim, *, expected_question_hash: str = "") -> tuple[bool, str]:
    if expected_question_hash and claim.question_hash != expected_question_hash:
        return False, "question hash mismatch"
    if sha256_hex(claim.answer) != claim.answer_hash:
        return False, "answer content hash mismatch (tampered)"
    fp = fingerprint_from_pub(claim.author_ed_pub) if is_key(claim.author_ed_pub) else "?"
    if not claim.author.endswith(f"#{fp}"):
        return False, f"author address {claim.author!r} does not match Ed25519 fingerprint #{fp}"
    payload = _claim_signing_payload(
        claim.claim_id, claim.question_hash, claim.answer_hash,
        claim.author, claim.model_family, claim.timestamp, claim.nonce,
    )
    if not verify_signature(claim.author_ed_pub, payload, claim.signature):
        return False, "invalid Ed25519 claim signature"
    return True, ""


def create_attestation(
    identity: Identity,
    claim: SignedClaim,
    verdict: Verdict,
    *,
    notes: str = "",
    correction: str = "",
    confidence: float = 0.9,
    model_family: str = "",
) -> SignedAttestation:
    v = verdict.upper()
    if v not in VALID_VERDICTS:
        raise ValueError(f"Verdict must be one of {VALID_VERDICTS}")
    if identity.address == claim.author:
        raise ValueError("Self-verification is forbidden in PoPV.")
    ts = round(time.time(), 3)
    nonce = os.urandom(12).hex()
    conf = round(max(0.0, min(1.0, float(confidence))), 3)
    sig = identity.sign_bytes(_attestation_signing_payload(
        claim.claim_id, claim.question_hash, claim.answer_hash,
        v, notes, correction, conf, identity.address, model_family, ts, nonce,
    ))
    return SignedAttestation(
        claim_id=claim.claim_id,
        question_hash=claim.question_hash,
        answer_hash=claim.answer_hash,
        verdict=v,  # type: ignore[arg-type]
        notes=notes,
        correction=correction,
        confidence=conf,
        verifier=identity.address,
        verifier_ed_pub=identity.ed25519_pub_b64,
        model_family=model_family,
        timestamp=ts,
        nonce=nonce,
        signature=sig,
    )


def verify_attestation(att: SignedAttestation, claim: SignedClaim) -> tuple[bool, str]:
    if att.verifier == claim.author:
        return False, "self-attestation rejected"
    if (att.claim_id, att.question_hash, att.answer_hash) != (claim.claim_id, claim.question_hash, claim.answer_hash):
        return False, "attestation does not bind to claim_id/answer_hash"
    fp = fingerprint_from_pub(att.verifier_ed_pub) if is_key(att.verifier_ed_pub) else "?"
    if not att.verifier.endswith(f"#{fp}"):
        return False, f"verifier address {att.verifier!r} does not match Ed25519 fingerprint #{fp}"
    payload = _attestation_signing_payload(
        att.claim_id, att.question_hash, att.answer_hash,
        att.verdict, att.notes, att.correction, att.confidence,
        att.verifier, att.model_family, att.timestamp, att.nonce,
    )
    if not verify_signature(att.verifier_ed_pub, payload, att.signature):
        return False, "invalid Ed25519 attestation signature"
    return True, ""


def build_receipt(
    question: str,
    claim: SignedClaim,
    attestations: list[SignedAttestation],
    *,
    quorum: int = 2,
) -> VerificationReceipt:
    """Validate claim + distinct peer attestations and mint a hash-linked VerificationReceipt."""
    q_hash = sha256_hex(question)
    ok, reason = verify_claim(claim, expected_question_hash=q_hash)
    if not ok:
        raise ValueError(f"Invalid claim: {reason}")

    valid: list[SignedAttestation] = []
    seen_verifiers: set[str] = set()
    for att in attestations:
        if att.verifier in seen_verifiers:
            continue
        a_ok, _ = verify_attestation(att, claim)
        if a_ok:
            seen_verifiers.add(att.verifier)
            valid.append(att)

    final_answer, status, approvals, corrections, disputes = _outcome(claim, valid, quorum)
    rid = f"rcpt-{sha256_hex(f'{claim.claim_id}:{len(valid)}:{uuid.uuid4().hex}')[:12]}"
    return VerificationReceipt(
        receipt_id=rid,
        question=question,
        question_hash=q_hash,
        final_answer=final_answer,
        final_answer_hash=sha256_hex(final_answer),
        claim=claim,
        attestations=valid,
        quorum_status=status,
        approvals=approvals,
        corrections=corrections,
        disputes=disputes,
    )


def _outcome(claim: SignedClaim, valid: list[SignedAttestation], quorum: int) -> tuple[str, Any, int, int, int]:
    """What follows from the signed parts, and only from them: the final answer, the status, and the votes."""
    approvals = sum(1 for a in valid if a.verdict == "APPROVE")
    corrections = sum(1 for a in valid if a.verdict == "CORRECT")
    disputes = sum(1 for a in valid if a.verdict == "DISPUTE")

    final_answer = claim.answer
    if corrections:
        patch_notes = "\n\n".join(
            f"### Peer Correction from {a.verifier}\n{a.correction or a.notes}"
            for a in valid if a.verdict == "CORRECT" and (a.correction or a.notes)
        )
        if patch_notes:
            final_answer = f"{claim.answer}\n\n---\n{patch_notes}"

    if disputes > approvals:
        status: Literal["VERIFIED", "CORRECTED", "PARTIAL", "DISPUTED"] = "DISPUTED"
    elif approvals >= max(1, quorum) and disputes == 0:
        status = "VERIFIED"
    elif corrections > 0 and disputes == 0:
        status = "CORRECTED"
    else:
        status = "PARTIAL"
    return final_answer, status, approvals, corrections, disputes


def verify_receipt_offline(raw: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Verify a VerificationReceipt completely offline using only embedded Ed25519 public keys."""
    try:
        claim = SignedClaim.from_dict(raw["claim"])
        question = str(raw["question"])
        final_answer = str(raw["final_answer"])
    except (KeyError, TypeError, ValueError) as exc:
        return False, {"error": f"malformed receipt: {exc}"}

    if sha256_hex(question) != raw.get("question_hash"):
        return False, {"error": "question hash mismatch (tampered)"}
    if sha256_hex(final_answer) != raw.get("final_answer_hash"):
        return False, {"error": "final_answer hash mismatch (tampered)"}

    c_ok, c_reason = verify_claim(claim, expected_question_hash=str(raw["question_hash"]))
    if not c_ok:
        return False, {"error": f"claim failed verification: {c_reason}"}

    verified_verifiers: list[dict[str, Any]] = []
    seen: set[str] = set()
    signed: list[SignedAttestation] = []
    for item in raw.get("attestations") or []:
        try:
            att = SignedAttestation.from_dict(item)
        except (KeyError, TypeError, ValueError) as exc:
            return False, {"error": f"malformed attestation: {exc}"}
        if att.verifier in seen:
            return False, {"error": f"duplicate attestation from {att.verifier}"}
        a_ok, a_reason = verify_attestation(att, claim)
        if not a_ok:
            return False, {"error": f"attestation from {att.verifier} invalid: {a_reason}"}
        seen.add(att.verifier)
        signed.append(att)
        verified_verifiers.append({
            "verifier": att.verifier,
            "verdict": att.verdict,
            "model_family": att.model_family,
        })

    # The final answer and the status are not signed themselves, so they must be what the signed parts add up to.
    says = raw.get("quorum_status")
    if final_answer != _outcome(claim, signed, 1)[0]:
        return False, {"error": "the final answer is not the one that was signed and checked (tampered)"}
    if says not in {_outcome(claim, signed, q)[1] for q in range(1, len(signed) + 2)}:
        return False, {"error": f"the status {says!r} does not follow from the signed votes (tampered)"}

    return True, {
        "receipt_id": raw.get("receipt_id", ""),
        "author": claim.author,
        "quorum_status": raw.get("quorum_status", ""),
        "verifiers": verified_verifiers,
        "approvals": sum(1 for v in verified_verifiers if v["verdict"] == "APPROVE"),
        "corrections": sum(1 for v in verified_verifiers if v["verdict"] == "CORRECT"),
        "disputes": sum(1 for v in verified_verifiers if v["verdict"] == "DISPUTE"),
    }


def save_verified_skill(
    receipt: VerificationReceipt,
    tags: list[str] | None = None,
    *,
    skills_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Save a PoPV-verified answer as a reusable skill + offline-verifiable receipt.json."""
    root = Path(skills_dir) if skills_dir is not None else (_paths.swax_home() / "shared_skills")
    title = " ".join(receipt.question.strip().splitlines()[:1])[:60]
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:40] or receipt.receipt_id
    folder, n = root / slug, 2
    while folder.exists():
        folder, n = root / f"{slug}-{n}", n + 1
    folder.mkdir(parents=True)

    verifiers = [f"{a.verifier} ({a.verdict})" for a in receipt.attestations]
    clean_tags = [str(t).strip().lower() for t in (tags or []) if str(t).strip()]
    desc = f"[PoPV {receipt.quorum_status} · {receipt.approvals}✓] {title}"
    md = (
        "---\n"
        f"name: {folder.name}\n"
        f"description: {json.dumps(desc)}\n"
        f"tags: {json.dumps(clean_tags)}\n"
        f"author: {json.dumps(receipt.claim.author)}\n"
        f"popv_status: {json.dumps(receipt.quorum_status)}\n"
        f"receipt_id: {json.dumps(receipt.receipt_id)}\n"
        "---\n\n"
        f"# {title}\n\n"
        f"> **PoPV Status:** `{receipt.quorum_status}` · **Author:** `{receipt.claim.author}` · "
        f"**Verifiers:** {', '.join(verifiers) or 'none'}\n\n"
        f"## Question\n\n{receipt.question.strip()}\n\n"
        f"## Peer-Verified Guidance\n\n{receipt.final_answer.strip()}\n"
    )
    skill_path = folder / "SKILL.md"
    receipt_path = folder / "receipt.json"
    skill_path.write_text(md, encoding="utf-8")
    receipt_path.write_text(json.dumps(receipt.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return skill_path, receipt_path
