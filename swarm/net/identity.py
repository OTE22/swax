"""Cryptographic identity, end-to-end encryption, secret redaction, and shared skills.

Every developer on the Swax Network has a local keypair in ~/.swax/identity.json:
    - Ed25519 keypair: authenticates to the relay and signs every ask/reply (unspoofable @handle#fp)
    - X25519 keypair:  end-to-end encrypts direct questions & all replies with ChaCha20Poly1305
                       using an ephemeral sender keypair per message (forward secrecy)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from swarm import paths as _paths

# 64 bits of the key's hash. Short enough to paste, long enough that nobody can search for
# another key with the same address (4 hex characters took about 3 seconds to match).
FINGERPRINT_HEX = 16
ADDRESS = re.compile(rf"@[a-z0-9_-]{{2,24}}#[0-9a-f]{{{FINGERPRINT_HEX}}}")
_HELLO_CONTEXT = b"swax-net-hello-v1:"


def default_identity_path() -> Path:
    return _paths.swax_home() / "identity.json"


def default_shared_skills_dir() -> Path:
    return _paths.swax_home() / "shared_skills"


_HANDLE_RE = re.compile(r"[^a-z0-9_-]+")


def normalize_handle(handle: str) -> str:
    clean = _HANDLE_RE.sub("", (handle or "").strip().lower().lstrip("@"))
    if len(clean) < 2 or len(clean) > 24:
        raise ValueError("Handle must be 2-24 lowercase letters, digits, '-' or '_'.")
    return clean


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    """Strict: other characters are an error, not skipped. A key of 32 bytes could be written with 2 MB of them."""
    return base64.b64decode(text.encode("ascii"), altchars=b"-_", validate=True)


def is_key(text: str) -> bool:
    """32 bytes, written the one right way."""
    try:
        return len(text) == 44 and len(raw := _b64d(text)) == 32 and _b64e(raw) == text
    except ValueError:
        return False


def fingerprint_from_pub(ed25519_pub_b64: str) -> str:
    """Fingerprint derived directly from the Ed25519 public key."""
    return hashlib.sha256(_b64d(ed25519_pub_b64)).hexdigest()[:FINGERPRINT_HEX]


def canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def verify_signature(ed25519_pub_b64: str, data: bytes, sig_b64: str) -> bool:
    if not is_key(ed25519_pub_b64):
        return False
    try:
        pub = ed25519.Ed25519PublicKey.from_public_bytes(_b64d(ed25519_pub_b64))
        pub.verify(_b64d(sig_b64), data)
        return True
    except Exception:
        return False


def hello_bytes(nonce: str) -> bytes:
    """What a node signs to log in. The prefix stops a relay from passing off other data as the nonce
    and collecting a signature on it."""
    return _HELLO_CONTEXT + nonce.encode("utf-8")


def _x25519_binding(x25519_pub_b64: str) -> bytes:
    return canonical_bytes({"kind": "x25519_key_v1", "x25519_pub": x25519_pub_b64})


def verify_encryption_key(ed25519_pub_b64: str, x25519_pub_b64: str, sig_b64: str) -> bool:
    """True if the owner of the Ed25519 key vouches for this encryption key. Without this check a
    relay could hand out its own key and read messages meant for someone else."""
    return is_key(x25519_pub_b64) and verify_signature(ed25519_pub_b64, _x25519_binding(x25519_pub_b64), sig_b64)


def _derive_key(shared_secret: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(shared_secret)


@dataclass
class Identity:
    handle: str
    ed25519_priv: ed25519.Ed25519PrivateKey
    x25519_priv: x25519.X25519PrivateKey
    path: Path | None = None

    @property
    def ed25519_pub_b64(self) -> str:
        raw = self.ed25519_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return _b64e(raw)

    @property
    def x25519_pub_b64(self) -> str:
        raw = self.x25519_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return _b64e(raw)

    @property
    def x25519_sig_b64(self) -> str:
        """Our signature over our own encryption key (checked by verify_encryption_key)."""
        return self.sign_bytes(_x25519_binding(self.x25519_pub_b64))

    @property
    def fingerprint(self) -> str:
        return fingerprint_from_pub(self.ed25519_pub_b64)

    @property
    def address(self) -> str:
        return f"@{self.handle}#{self.fingerprint}"

    # ------------------------------------------------------------ signing ---

    def sign_bytes(self, data: bytes) -> str:
        return _b64e(self.ed25519_priv.sign(data))

    def sign_obj(self, obj: Any) -> str:
        return self.sign_bytes(canonical_bytes(obj))

    # --------------------------------------------------------------- E2EE ---

    def seal_for(self, recipient_x25519_pub_b64: str, payload: dict, *, aad: str = "") -> dict:
        """End-to-end encrypt a JSON dict for recipient_x25519_pub_b64 (ephemeral X25519 + ChaCha20Poly1305)."""
        recipient_pub = x25519.X25519PublicKey.from_public_bytes(_b64d(recipient_x25519_pub_b64))
        eph_priv = x25519.X25519PrivateKey.generate()
        eph_pub_raw = eph_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        shared = eph_priv.exchange(recipient_pub)
        key = _derive_key(shared, b"swax-net-v1:" + aad.encode("utf-8"))
        nonce = os.urandom(12)
        plaintext = canonical_bytes(payload)
        ct = ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad.encode("utf-8"))
        envelope = {
            "alg": "x25519-chacha20poly1305",
            "epk": _b64e(eph_pub_raw),
            "nonce": _b64e(nonce),
            "ct": _b64e(ct),
            "aad": aad,
        }
        return envelope

    def open_envelope(self, envelope: dict, *, expected_aad: str | None = None) -> dict:
        """Decrypt an E2EE envelope sealed with our X25519 public key."""
        if envelope.get("alg") != "x25519-chacha20poly1305":
            raise ValueError(f"unsupported envelope algorithm: {envelope.get('alg')!r}")
        aad = envelope.get("aad", "")
        if expected_aad is not None and aad != expected_aad:
            raise ValueError("envelope AAD mismatch")
        eph_pub = x25519.X25519PublicKey.from_public_bytes(_b64d(envelope["epk"]))
        shared = self.x25519_priv.exchange(eph_pub)
        key = _derive_key(shared, b"swax-net-v1:" + aad.encode("utf-8"))
        plaintext = ChaCha20Poly1305(key).decrypt(
            _b64d(envelope["nonce"]), _b64d(envelope["ct"]), aad.encode("utf-8"))
        try:
            opened = json.loads(plaintext.decode("utf-8"))
        except RecursionError:
            opened = None
        if not isinstance(opened, dict):
            raise ValueError("the envelope holds no message")
        return opened

    # ------------------------------------------------------------ storage ---

    def save(self, path: Path | None = None) -> Path:
        target = Path(path or self.path or default_identity_path())
        data = {
            "handle": self.handle,
            "ed25519_priv": _b64e(self.ed25519_priv.private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())),
            "x25519_priv": _b64e(self.x25519_priv.private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())),
        }
        _paths.write_private(target, json.dumps(data, indent=2))
        self.path = target
        return target

    @classmethod
    def generate(cls, handle: str, path: Path | None = None) -> Identity:
        clean = normalize_handle(handle)
        return cls(
            handle=clean,
            ed25519_priv=ed25519.Ed25519PrivateKey.generate(),
            x25519_priv=x25519.X25519PrivateKey.generate(),
            path=path,
        )

    @classmethod
    def load_or_create(cls, handle: str | None = None, path: str | Path | None = None) -> Identity:
        target = Path(path) if path is not None else default_identity_path()
        if target.is_file():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
                keys = (ed25519.Ed25519PrivateKey.from_private_bytes(_b64d(raw["ed25519_priv"])),
                        x25519.X25519PrivateKey.from_private_bytes(_b64d(raw["x25519_priv"])))
                saved = str(raw["handle"])
            except (ValueError, LookupError, TypeError, AttributeError):    # never replaced: friends know this key
                raise ValueError(f"Your network identity is damaged: {target}. Restore that file from a backup. Without "
                                 "one, rename it: swax then makes a new identity, and friends must add you again.") from None
            ident = cls(normalize_handle(handle or saved), *keys, path=target)
            if handle and ident.handle != raw.get("handle"):
                ident.save(target)
            return ident
        if not handle:
            raise ValueError("First time joining Swax Network: provide a handle, e.g. /net on raven")
        ident = cls.generate(handle, path=target)
        ident.save(target)
        return ident


# ------------------------------------------------------- secret redaction ---

_SECRET_NAME = r"[\w.-]{0,40}(?:api[_-]?key|access[_-]?key|private[_-]?key|secret|password|passwd|token|credential)[\w.-]{0,40}"
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("private key block",
     re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
     "[REDACTED_PRIVATE_KEY]"),
    ("OpenRouter / OpenAI / Anthropic key",
     re.compile(r"\bsk-(?:or-v1-|ant-|proj-)?[A-Za-z0-9_-]{16,}\b"),
     "[REDACTED_API_KEY]"),
    ("GitHub token",
     re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
     "[REDACTED_GITHUB_TOKEN]"),
    ("Google / Slack / AWS token",
     re.compile(r"\b(?:AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[0-9A-Za-z-]{10,}|AKIA[0-9A-Z]{16})\b"),
     "[REDACTED_CLOUD_KEY]"),
    ("Stripe / GitLab / npm / Hugging Face key",
     re.compile(r"\b(?:[srp]k_(?:live|test)_[A-Za-z0-9]{10,}|whsec_[A-Za-z0-9+/=]{16,}|glpat-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{30,}|hf_[A-Za-z0-9]{20,})"),
     "[REDACTED_API_KEY]"),
    ("signed token (JWT)",
     re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
     "[REDACTED_TOKEN]"),
    ("password in an address",
     re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s:/@\"']{0,200}:)(?!\[REDACTED)[^\s@/\"']{1,200}(?=@)"),
     r"\1[REDACTED]"),
    ("Basic login",
     re.compile(r"(?i)(Authorization[\"']?\s*[:=]\s*[\"']?Basic\s+)[A-Za-z0-9+/=]{8,}"),
     r"\1[REDACTED]"),
    ("Bearer token",
     re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
     r"\1[REDACTED_TOKEN]"),
    ("env secret assignment",
     re.compile(r"(?im)^(\s*[A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|TOKEN|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*)(.+)$"),
     r"\1[REDACTED]"),
    ("quoted secret",
     re.compile(rf"(?i)({_SECRET_NAME}[\"']?\s{{0,20}}[:=]\s{{0,20}})([\"'])(?!\[REDACTED)[^\"'\n]{{4,}}\2"),
     r"\1\2[REDACTED]\2"),
    ("secret in a settings file",           # one word and nothing after it: "token: is it a JWT?" is a question
     re.compile(rf"(?im)^(\s{{0,40}}(?:-\s)?{_SECRET_NAME}\s{{0,20}}:\s{{0,20}})(?!\[REDACTED)[^\s\"'#,{{}}\[\]]{{8,}}(?=[ \t]*(?:#.*)?$)"),
     r"\1[REDACTED]"),
    ("local user path",
     re.compile(r"(?i)(?:[A-Z]:\\Users\\[^\\\s\"']+\\|/Users/[^/\s\"']+/|/home/[^/\s\"']+/)"),
     "~/"),
]


def whole_text(text: str) -> str:
    """Text that can be encoded: half of an emoji (a lone surrogate, from a cut string) becomes \ufffd."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def sanitize_outbound(text: str) -> tuple[str, list[str]]:
    """Redact accidental secrets and user paths before showing outbound confirmation.

    Returns (sanitized_text, list_of_redaction_labels).
    """
    redacted = whole_text(text)
    hits: list[str] = []
    for label, pattern, repl in _SECRET_PATTERNS:
        new_text, count = pattern.subn(repl, redacted)
        if count:
            hits.append(f"{label} ({count})")
            redacted = new_text
    return redacted, hits


_ONLY_OUTBOUND = {"env secret assignment", "local user path", "quoted secret", "secret in a settings file", "password in an address", "Basic login"}
_KEY_PATTERNS = [(p, r) for label, p, r in _SECRET_PATTERNS if label not in _ONLY_OUTBOUND]


def scrub_keys(obj: Any) -> Any:
    """Remove things that look like real keys from every string in a JSON value. Unlike sanitize_outbound,
    code and paths stay as they are: a model that edits files must see them exactly."""
    if isinstance(obj, str):
        for pattern, repl in _KEY_PATTERNS:
            obj = pattern.sub(repl, obj)
        return obj
    if isinstance(obj, list):
        return [scrub_keys(v) for v in obj]
    if isinstance(obj, dict):
        return {k: v if obj.get("kind") == "binary" and k == "data" else scrub_keys(v) for k, v in obj.items()}
    return obj


_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean_remote(text: Any) -> str:
    """Text from another person, made safe to print: no terminal escape codes or direction overrides."""
    return _CONTROL_RE.sub("", whole_text(str(text or "")).replace("\r\n", "\n"))


# ---------------------------------------------------------- shared skills ---

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def save_shared_skill(question: str, answer: str, tags: list[str] | None = None, *,
                      title: str = "", skills_dir: Path | None = None) -> Path:
    """Save an approved senior answer as a reusable SKILL.md in ~/.swax/shared_skills/."""
    root = Path(skills_dir) if skills_dir is not None else default_shared_skills_dir()
    raw_title = (title or question.splitlines()[0] or "network-advice").strip()
    slug = _SLUG_RE.sub("-", raw_title.lower()).strip("-")[:40] or "network-advice"
    folder = root / slug
    suffix = 2
    while folder.exists():
        folder = root / f"{slug}-{suffix}"
        suffix += 1
    folder.mkdir(parents=True, exist_ok=True)
    desc = " ".join(raw_title.split())[:180].replace('"', "'")
    body = (
        f"---\n"
        f"name: {folder.name}\n"
        f'description: "{desc}"\n'
        f"tags: {json.dumps([' '.join(str(t).split()) for t in tags or []], ensure_ascii=False)}\n"
        f"---\n\n"
        f"# {raw_title[:120]}\n\n"
        f"## Question\n{question.strip()}\n\n"
        f"## Approved Guidance\n{answer.strip()}\n"
    )
    skill_path = folder / "SKILL.md"
    skill_path.write_text(body, encoding="utf-8")
    return skill_path


def list_shared_skills(skills_dir: Path | None = None) -> list[dict]:
    """List senior-approved shared skills available to sandboxed consultant sessions."""
    from swarm.context.skills import parse_frontmatter

    root = Path(skills_dir) if skills_dir is not None else default_shared_skills_dir()
    if not root.is_dir():
        return []
    out = []
    for f in sorted(root.glob("*/SKILL.md")):
        try:
            text = f.read_text(encoding="utf-8")
            meta = parse_frontmatter(text) or {}
        except OSError:
            continue
        out.append({
            "name": f.parent.name,
            "description": str(meta.get("description", "")),
            "tags": meta.get("tags") or [],
            "path": f,
        })
    return out
