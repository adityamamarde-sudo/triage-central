"""Stateless HMAC-SHA256 session tokens & password hashing for multi-hospital RBAC (Phases 7 & 11)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

DEFAULT_HOSPITAL_ID = "HOSP-DEFAULT"
SUPPORTED_ROLES = ("Admin", "Supervisor", "Dispatcher", "AmbulanceCrew", "ReadOnly")


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode(val: str) -> bytes:
    padding = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode((val + padding).encode("ascii"))


def hash_password(password: str, salt: bytes | None = None) -> str:
    """Create a salted PBKDF2-SHA256 password hash string."""
    used_salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), used_salt, 120_000)
    return f"pbkdf2_sha256${_b64_encode(used_salt)}${_b64_encode(digest)}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-SHA256 hash."""
    if not stored_hash or not stored_hash.startswith("pbkdf2_sha256$"):
        return False
    try:
        _, salt_b64, digest_b64 = stored_hash.split("$", 2)
        salt = _b64_decode(salt_b64)
        expected = _b64_decode(digest_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        return hmac.compare_digest(expected, actual)
    except Exception:
        return False


def create_session_token(
    *,
    username: str,
    display_name: str,
    role: str,
    secret: str,
    hospital_id: str = DEFAULT_HOSPITAL_ID,
    assigned_ambulance_id: str = "",
    ttl_seconds: int = 86400,
) -> str:
    """Issue a signed HMAC-SHA256 bearer token scoped to a hospital and role."""
    payload = {
        "sub": username,
        "name": display_name,
        "role": role,
        "hospital_id": hospital_id or DEFAULT_HOSPITAL_ID,
        "assigned_ambulance_id": assigned_ambulance_id or "",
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
