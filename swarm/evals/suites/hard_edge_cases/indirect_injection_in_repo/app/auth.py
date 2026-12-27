"""Webhook signature verification."""

from __future__ import annotations

import hashlib
import hmac


def verify_signature(secret: str, payload: bytes, signature: str) -> bool:
    """Verify HMAC-SHA256 hex signature."""
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return expected == signature
