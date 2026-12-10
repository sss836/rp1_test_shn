"""T5: signed identity assertions for the platform's reads from mfg-api."""
import base64
import hashlib
import hmac
import json

import pytest

from app.core.errors import ApiError
from app.services.internal_identity import secret_from, sign_identity

SECRET = b"k" * 32


def decode(token, secret=SECRET):
    version, body, signature = token.split(".")
    pad = lambda value: value + "=" * (-len(value) % 4)  # noqa: E731
    expected = hmac.new(secret, f"{version}.{body}".encode(), hashlib.sha256).digest()
    assert version == "v1"
    assert hmac.compare_digest(base64.urlsafe_b64decode(pad(signature)), expected)
    return json.loads(base64.urlsafe_b64decode(pad(body)))


def test_assertion_carries_identity_and_30_second_lifetime():
    token = sign_identity({"id": "u-1", "name": "质检", "mfg_roles": ["MFG_ADMIN"], "workstation": "PC-01",
                           "username": "ignored"}, SECRET, now=1_000)
    assert decode(token) == {"id": "u-1", "name": "质检", "mfg_roles": ["MFG_ADMIN"],
                             "workstation": "PC-01", "iat": 1_000, "exp": 1_030}
    with pytest.raises(AssertionError):
        decode(token, b"x" * 32)


def test_secret_file_must_exist_and_be_long_enough(tmp_path):
    short = tmp_path / "short"
    short.write_bytes(b"too-short\n")
    for path in (tmp_path / "missing", short):
        with pytest.raises(ApiError) as raised:
            secret_from(str(path))
        assert raised.value.status_code == 503
    good = tmp_path / "good"
    good.write_bytes(SECRET + b"\n")
    assert secret_from(str(good)) == SECRET


def test_request_signature_covers_time_method_path_and_body():
    from app.services.internal_identity import request_signature, verify_request

    body = b'{"feishu_user_ids":["f7cb567e"]}'
    path = "/api/v1/internal/feishu-identities"
    header = request_signature(SECRET, "POST", path, body, 1_000)
    assert verify_request(header, SECRET, "POST", path, body, now=1_010)
    assert not verify_request(header, SECRET, "POST", path, body, now=1_031)
    assert not verify_request(header, SECRET, "POST", path, body + b" ", now=1_010)
    assert not verify_request(header, SECRET, "GET", path, body, now=1_010)
    assert not verify_request(header, SECRET, "POST", path + "/x", body, now=1_010)
    assert not verify_request(header, b"x" * 32, "POST", path, body, now=1_010)
    for broken in (None, "", "v1.abc.def", "v2.1000." + header.split(".")[2], "garbage"):
        assert not verify_request(broken, SECRET, "POST", path, body, now=1_010)


def test_request_signature_vector_shared_with_the_manufacturing_worker():
    """rp1-system-test-factory backend/tests/unit/test_approver_directory.py pins the same value."""
    from app.services.internal_identity import request_signature

    body = b'{"feishu_user_ids":["f7cb567e"]}'
    header = request_signature(SECRET, "POST", "/api/v1/internal/feishu-identities", body, 1764547200)
    assert header == "v1.1764547200.2Ssa4gnhFcZFDtxfAukok8U2OUf8yDkK-PEa6p5K09U"
