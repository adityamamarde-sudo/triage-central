"""Stateless HMAC-SHA256 dispatcher session token helpers (Phase 7)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode(val: str) -> bytes:
    padding = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode((val + padding).encode("ascii"))


def create_session_token(
    *,
    username: str,
    display_name: str,
    role: str,
    secret: str,
    ttl_seconds: int = 86400,
) -> str:
    """Issue a signed HMAC-SHA256 bearer token for a logged-in dispatcher."""
    payload = {
        "sub": username,
        "name": display_name,
        "role": role,
        "exp": int(time.time()) + ttl_seconds,
    }
    body_b64 = _b64_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64_encode(sig)}"


def verify_session_token(token: str, secret: str) -> dict[str, Any] | None:
    """Verify signature and expiry of a dispatcher session token."""
    if not token or "." not in token:
        return None
    try:
        body_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            secret.encode("utf-8"), body_b64.encode("ascii"), hashlib.sha256
        ).digest()
        provided_sig = _b64_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64_decode(body_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None
