"""Short-lived identity assertions for the platform's own reads from mfg-api (T5).

Format: ``v1.<base64url JSON>.<base64url HMAC-SHA256 over "v1.<body>">``. The JSON holds
id, name, mfg_roles, workstation, iat and exp (iat + 30 s). mfg-api verifies it with the
same secret file (rp1-system-test-factory backend/app/site_gateway.py) and then does not
call /api/v1/factory/site-identity back, which removes the request cycle.
"""
from __future__ import annotations

import base64
from functools import lru_cache
import hashlib
import hmac
import json
from pathlib import Path
import time

from app.core.errors import ApiError

HEADER = "X-RP1-Internal-Identity"
LIFETIME_SECONDS = 30


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@lru_cache
def secret_from(path: str) -> bytes:
    try:
        secret = Path(path).read_bytes().strip()
    except OSError:
        raise ApiError(503, "mfg_identity_secret", "量产内部身份密钥不可读。") from None
    if len(secret) < 32:
        raise ApiError(503, "mfg_identity_secret", "量产内部身份密钥长度不足。")
    return secret


def sign_identity(identity: dict, secret: bytes, now: int | None = None) -> str:
    issued = int(time.time()) if now is None else now
    claims = {
        "id": str(identity["id"]),
        "name": str(identity["name"]),
        "mfg_roles": [str(role) for role in identity["mfg_roles"]],
        "workstation": identity.get("workstation"),
        "iat": issued,
        "exp": issued + LIFETIME_SECONDS,
    }
    body = _b64(json.dumps(claims, ensure_ascii=False, separators=(",", ":")).encode())
    mac = hmac.new(secret, f"v1.{body}".encode(), hashlib.sha256).digest()
    return f"v1.{body}.{_b64(mac)}"


REQUEST_HEADER = "X-RP1-Internal-Request"


def request_signature(secret: bytes, method: str, path: str, body: bytes, issued: int) -> str:
    """Signature for an internal service request: covers time, method, path and body digest."""
    digest = hashlib.sha256(body).hexdigest()
    message = f"v1\n{issued}\n{method.upper()}\n{path}\n{digest}".encode()
    return f"v1.{issued}.{_b64(hmac.new(secret, message, hashlib.sha256).digest())}"


def verify_request(header: str | None, secret: bytes, method: str, path: str, body: bytes,
                   now: int | None = None) -> bool:
    """True for a signature made with ``secret`` within LIFETIME_SECONDS of ``now``."""
    if not header:
        return False
    try:
        version, issued_text, _signature = header.split(".")
        issued = int(issued_text)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if version != "v1" or abs(current - issued) > LIFETIME_SECONDS:
        return False
    expected = request_signature(secret, method, path, body, issued)
    return hmac.compare_digest(expected.encode(), header.encode())
