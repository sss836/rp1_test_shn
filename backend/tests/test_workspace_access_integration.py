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
        response = admin.post("/api/v1/admin/users", json=dict(username=username,display_name="分区测试",role="FACTORY_VIEWER",password="001234",must_change_password=True))
        assert response.status_code == 201, response.text
        uid = response.json()["data"]["id"]
        assert factory.post("/api/v1/auth/login",json=dict(username=username,password="001234")).status_code == 200
        factory.headers["X-CSRF-Token"] = factory.cookies["rp1_csrf"]
        assert factory.post("/api/v1/auth/change-password",json=dict(current_password="001234",new_password="002345")).status_code == 200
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
        assert factory.post("/api/v1/auth/login",json=dict(username=username,password="002345")).status_code == 200
        assert factory.get("/api/v1/auth/me").json()["data"]["user"]["role"] == "TEST_EXECUTOR"
        assert factory.get("/api/v1/factory/outgoing/units").status_code == 403
