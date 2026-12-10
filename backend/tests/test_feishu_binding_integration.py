"""Feishu user_id binding: administrators maintain it; the worker reads it via a signed API."""
import json
import os
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.main import app
from app.services.internal_identity import REQUEST_HEADER, request_signature, secret_from
from test_hmi_presence_integration import PASSWORD, environment, signed_in  # noqa: F401
from test_internal_identity import SECRET

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"), reason="isolated database required")]
LOOKUP = "/api/v1/internal/feishu-identities"


def account(engine, role, enabled=True):
    from argon2 import PasswordHasher

    name = f"bind-{role.lower()}-{uuid4().hex[:10]}"
    with engine.begin() as db:
        uid = db.execute(text("""INSERT INTO iam.app_user(username,display_name,role,principal_kind,must_change_password,enabled)
            VALUES (:n,:n,:r,'HUMAN',false,:e) RETURNING public_id"""), {"n": name, "r": role, "e": enabled}).scalar_one()
        db.execute(text("INSERT INTO iam.user_credential(user_id,password_hash) SELECT id,:h FROM iam.app_user WHERE public_id=:u"),
                   {"h": PasswordHasher().hash(PASSWORD), "u": uid})
    return str(uid), name


def lookup(client, ids, secret=SECRET, issued=None):
    body = json.dumps({"feishu_user_ids": ids}).encode()
    header = request_signature(secret, "POST", LOOKUP, body, int(time.time()) if issued is None else issued)
    return client.post(LOOKUP, content=body, headers={REQUEST_HEADER: header, "Content-Type": "application/json"})


@pytest.fixture
def secret_file(monkeypatch, tmp_path):
    path = tmp_path / "secret"
    path.write_bytes(SECRET)
    secret_from.cache_clear()
    monkeypatch.setattr(get_settings(), "mfg_internal_identity_secret_file", str(path))
    yield path
    secret_from.cache_clear()


def bind(admin, uid, value, reason="现场审核人"):
    return admin.put(f"/api/v1/admin/users/{uid}/feishu-user-id", json={"feishu_user_id": value, "reason": reason})


def test_admin_binding_is_unique_validated_and_audited(environment):  # noqa: F811
    engine, users = environment
    reviewer, reviewer_name = account(engine, "FACTORY_REVIEWER")
    viewer, _ = account(engine, "FACTORY_VIEWER")
    feishu = "fb" + uuid4().hex[:8]
    with signed_in(users["admin"]) as admin:
        response = bind(admin, reviewer, feishu)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["feishu_user_id"] == feishu
        listed = {u["id"]: u for u in admin.get("/api/v1/admin/users").json()["data"]}
        assert listed[reviewer]["feishu_user_id"] == feishu and listed[viewer]["feishu_user_id"] is None
        assert bind(admin, viewer, feishu).status_code == 409
        for bad in ("ou_3cda9c969f737aaa05e6915dce306cb9", "on_123", "has space", "x" * 65):
            assert bind(admin, viewer, bad).status_code == 422
        assert admin.put(f"/api/v1/admin/users/{viewer}/feishu-user-id", json={"feishu_user_id": "abc"}).status_code == 422
        assert bind(admin, reviewer, None, "解绑").json()["data"]["feishu_user_id"] is None
    with signed_in(users["first"]) as researcher:
        assert bind(researcher, reviewer, feishu).status_code == 403
    with engine.connect() as db:
        rows = db.execute(text("""SELECT metadata FROM audit.security_event WHERE event_type='FEISHU_BINDING_CHANGE'
            AND username=:n ORDER BY id"""), {"n": reviewer_name}).scalars().all()
    assert [(r["previous"], r["current"], r["reason"]) for r in rows] == [(None, feishu, "现场审核人"), (feishu, None, "解绑")]


def test_signed_lookup_reports_current_state_and_permissions(environment, secret_file):  # noqa: F811
    engine, users = environment
    reviewer, _ = account(engine, "FACTORY_REVIEWER")
    viewer, _ = account(engine, "FACTORY_VIEWER")
    researcher, _ = account(engine, "TEST_EXECUTOR")
    ids = {uid: "fl" + uuid4().hex[:8] for uid in (reviewer, viewer, researcher)}
    with signed_in(users["admin"]) as admin:
        for uid, value in ids.items():
            bind(admin, uid, value).raise_for_status()
    with TestClient(app) as service:
        items = {i["user_id"]: i for i in lookup(service, [*ids.values(), "unbound-1"]).json()["data"]["items"]}
        assert set(items) == set(ids)
        assert items[reviewer]["permissions"] == {"review": True, "release": True}
        assert items[reviewer]["mfg_roles"] == ["MFG_ADMIN"] and items[reviewer]["enabled"] is True
        assert items[viewer]["permissions"] == {"review": False, "release": False}
        assert items[researcher]["mfg_roles"] == [] and items[researcher]["permissions"]["review"] is False
        with engine.begin() as db:
            db.execute(text("UPDATE iam.app_user SET enabled=false WHERE public_id=:u"), {"u": reviewer})
        disabled = {i["user_id"]: i for i in lookup(service, [ids[reviewer]]).json()["data"]["items"]}[reviewer]
        assert disabled["enabled"] is False and disabled["permissions"]["review"] is False
        assert lookup(service, [ids[viewer]], secret=b"x" * 32).status_code == 401
        assert lookup(service, [ids[viewer]], issued=int(time.time()) - 60).status_code == 401
        assert service.post(LOOKUP, json={"feishu_user_ids": [ids[viewer]]}).status_code == 401
        assert lookup(service, []).status_code == 422


def test_lookup_is_off_without_secret(environment, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "mfg_internal_identity_secret_file", "")
    with TestClient(app) as service:
        assert lookup(service, ["any"]).status_code == 404
