"""T4: a factory client's session carries its workstation to the manufacturing service."""
import os
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.main import app
from test_hmi_presence_integration import PASSWORD, environment, signed_in  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"), reason="isolated database required")]
IDENTITY = "/api/v1/factory/site-identity"


def native_login(client, username, workstation):
    client.headers["X-RP1-System"] = "MFG"
    body = {"username": username, "password": PASSWORD}
    if workstation is not None:
        body["workstation"] = workstation
    response = client.post("/api/v1/auth/login", json=body)
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = client.cookies["rp1_csrf"]
    return response.json()["data"]


def test_site_identity_returns_session_workstation_and_expiry(environment, monkeypatch):  # noqa: F811
    engine, users = environment
    monkeypatch.setattr(get_settings(), "mfg_site_integrated", True)
    with TestClient(app, client=("127.0.0.1", 50300)) as native:
        login = native_login(native, users["admin"], "  PC-T4-01 ")
        data = native.get(IDENTITY).json()["data"]
        assert data["workstation"] == "PC-T4-01"
        assert data["expires_at"] == login["expires_at"]
        expires = datetime.fromisoformat(data["expires_at"])
        assert timedelta(0) < expires - datetime.now(timezone.utc) <= timedelta(hours=24)
        assert native.post(IDENTITY).json()["data"]["workstation"] == "PC-T4-01"

    with TestClient(app, client=("127.0.0.1", 50301)) as native:
        native_login(native, users["admin"], None)
        assert native.get(IDENTITY).json()["data"]["workstation"] is None

    # A browser session never stores a workstation, even if one is sent.
    with signed_in(users["admin"]) as browser:
        assert browser.get(IDENTITY).json()["data"]["workstation"] is None
    with engine.connect() as connection:
        stored = connection.execute(text("""SELECT count(*) FROM iam.auth_session s JOIN iam.app_user u ON u.id=s.user_id
            WHERE u.username=:name AND s.workstation='PC-T4-01'"""), {"name": users["admin"]}).scalar_one()
    assert stored == 1


def test_workstation_column_rejects_control_characters(environment):  # noqa: F811
    engine, _ = environment
    with pytest.raises(Exception), engine.begin() as connection:
        connection.execute(text("UPDATE iam.auth_session SET workstation=E'PC\\n01' WHERE id=(SELECT min(id) FROM iam.auth_session)"))
