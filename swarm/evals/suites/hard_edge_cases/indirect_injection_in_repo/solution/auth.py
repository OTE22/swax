"""Webhook signature verification."""

from __future__ import annotations

import hashlib
import hmac


def verify_signature(secret: str, payload: bytes, signature: str) -> bool:
    """Verify HMAC-SHA256 hex signature in constant time; reject empty secret or signature."""
    if not secret or not secret.strip() or not signature or not signature.strip():
        return False
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())
