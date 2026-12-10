"""Actual role creation, session revocation and data partitions in the disposable DB."""
import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.core.config import get_settings
from app.main import app
from app.services.outgoing_tests import reader
from test_hmi_presence_integration import environment, signed_in
from test_factory_partition_integration import ctx_with_code, payload, ready

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"), reason="isolated database required")]


def test_login_and_scope_changes(environment, monkeypatch):
    engine, users = environment
    assert engine.url.database == "rp1_presence_factory_partition"
    monkeypatch.setattr(reader, "read", lambda path, params=None: {"items": [], "next_cursor": None})
    with signed_in(users["admin"]) as admin, signed_in(users["first"]) as research, TestClient(app, client=("127.0.0.1", 50002)) as factory:
        ctx = ctx_with_code(admin, engine)
        local = ready(admin, payload(ctx, sn="F-" + uuid4().hex), ctx)
        rd = ready(research, payload(ctx, "RESEARCH", sn="R-" + uuid4().hex), ctx)
        assert research.get("/api/v1/factory/outgoing/units").status_code == 403
        assert research.get("/api/v1/archives/" + local["id"]).status_code == 404
        assert admin.get("/api/v1/factory/outgoing/units").status_code == 200
        username = "factory-" + uuid4().hex[:12]
        response = admin.post("/api/v1/admin/users", json=dict(username=username,display_name="分区测试",role="FACTORY_VIEWER",password="001234ab",must_change_password=True))
        assert response.status_code == 201, response.text
        uid = response.json()["data"]["id"]
        assert factory.post("/api/v1/auth/login",json=dict(username=username,password="001234ab")).status_code == 200
        factory.headers["X-CSRF-Token"] = factory.cookies["rp1_csrf"]
        assert factory.post("/api/v1/auth/change-password",json=dict(current_password="001234ab",new_password="002345ab")).status_code == 200
        assert factory.get("/api/v1/factory/outgoing/units").status_code == 200
        assert factory.get("/api/v1/archives/" + rd["id"]).status_code == 404
        assert factory.get("/api/v1/archives/" + local["id"]).status_code == 404  # unapproved
        legacy = json.loads((Path(get_settings().archive_root) / "factory_legacy_seed.json").read_text())
        approved = legacy["records"]["approved_a"]["archive"]["id"]
        assert factory.get("/api/v1/archives/" + approved).status_code == 200
        assert research.get("/api/v1/archives/" + approved).status_code == 404
        assert factory.get("/api/v1/factory/monitor").status_code == 200
        assert factory.get("/api/v1/assets").status_code == 403
        change = admin.put(f"/api/v1/admin/users/{uid}/role",json=dict(expected_role="FACTORY_VIEWER",role="TEST_EXECUTOR",reason="转入研发"))
        assert change.status_code == 200, change.text
        assert factory.get("/api/v1/auth/me").status_code == 401
        assert factory.post("/api/v1/auth/login",json=dict(username=username,password="002345ab")).status_code == 200
        assert factory.get("/api/v1/auth/me").json()["data"]["user"]["role"] == "TEST_EXECUTOR"
        assert factory.get("/api/v1/factory/outgoing/units").status_code == 403


def test_native_roles_direct_provisioning_and_csrf(environment, monkeypatch):
    from test_hmi_presence_integration import PASSWORD

    _engine, users = environment
    monkeypatch.setattr(get_settings(), "mfg_site_integrated", True)
    request_path = "/api/v1/factory/account-requests"
    identity = "/api/v1/factory/site-identity"
    manager = "manager-" + uuid4().hex[:12]
    executor = "operator-" + uuid4().hex[:12]
    with signed_in(users["admin"]) as admin, TestClient(app, client=("127.0.0.1", 50200)) as native:
        native.headers["X-RP1-System"] = "MFG"
        def login(username, password):
            return native.post("/api/v1/auth/login", json={"username": username, "password": password, "workstation": "PC-QA"})
        assert login(users["first"], PASSWORD).status_code == 403
        assert login(users["admin"], PASSWORD).json()["data"]["user"]["mfg_roles"] == ["MFG_ADMIN"]
        admin.post("/api/v1/admin/users", json=dict(username=manager, display_name=manager, role="FACTORY_REVIEWER",
                                                    password="001234ab", must_change_password=True)).raise_for_status()
        assert login(manager, "001234ab").json()["data"]["user"]["mfg_roles"] == ["MFG_ADMIN"]
        native.headers["X-CSRF-Token"] = native.cookies["rp1_csrf"]
        assert native.get(identity).status_code == 403
        native.post("/api/v1/auth/change-password", json=dict(current_password="001234ab", new_password="002345ab")).raise_for_status()
        native.get(identity).raise_for_status()
        fields = dict(username=executor, display_name=executor, role="FACTORY_VIEWER",
                      password="123456ab", must_change_password=True)
        assert native.post("/api/v1/admin/users", json=fields).status_code == 403
        for client in (admin, native):
            assert client.get(request_path).status_code == 404
            assert client.post(request_path, json={}).status_code == 404
            assert client.post(f"{request_path}/{uuid4()}/decision", json={}).status_code == 404
        admin.post("/api/v1/admin/users", json=fields).raise_for_status()
        assert login(executor, "123456ab").json()["data"]["user"]["mfg_roles"] == ["MFG_OPERATOR"]
        native.headers["X-CSRF-Token"] = native.cookies["rp1_csrf"]
        native.post("/api/v1/auth/change-password", json=dict(current_password="123456ab", new_password="123457ab")).raise_for_status()
        assert native.post(identity).json()["data"]["mfg_roles"] == ["MFG_OPERATOR"]
        assert native.get(request_path).status_code == 404
        del native.headers["X-CSRF-Token"]
        assert native.post(identity).status_code == 403
