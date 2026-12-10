"""T5: factory reads carry a signed identity to mfg-api instead of relying on its callback."""
import os

from fastapi.testclient import TestClient
import pytest

from app.core.config import get_settings
from app.main import app
from app.services import outgoing_tests
from test_hmi_presence_integration import environment, signed_in  # noqa: F401
from test_internal_identity import SECRET, decode
from test_site_session_workstation_integration import native_login

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not os.environ.get("HMI_TEST_ADMIN_URL"), reason="isolated database required")]


@pytest.fixture
def captured(monkeypatch):
    seen = []

    def read(path, params=None):
        seen.append(outgoing_tests.site_assertion.get())
        return {"items": []}

    monkeypatch.setattr(outgoing_tests.reader, "read", read)
    monkeypatch.setattr(get_settings(), "mfg_site_integrated", True)
    return seen


def test_reads_carry_signed_identity_with_session_workstation(environment, captured, monkeypatch, tmp_path):  # noqa: F811
    _, users = environment
    secret = tmp_path / "secret"
    secret.write_bytes(SECRET)
    monkeypatch.setattr(get_settings(), "mfg_internal_identity_secret_file", str(secret))
    with TestClient(app, client=("127.0.0.1", 50400)) as native:
        native_login(native, users["admin"], "PC-T5-01")
        assert native.get("/api/v1/factory/outgoing/stations").status_code == 200
    claims = decode(captured[0])
    assert claims["mfg_roles"] == ["MFG_ADMIN"] and claims["workstation"] == "PC-T5-01"
    assert claims["exp"] - claims["iat"] == 30
    # The context variable does not leak past the request.
    assert outgoing_tests.site_assertion.get() == ""


def test_without_secret_reads_fall_back_to_the_cookie(environment, captured, monkeypatch):  # noqa: F811
    _, users = environment
    monkeypatch.setattr(get_settings(), "mfg_internal_identity_secret_file", "")
    with signed_in(users["admin"]) as browser:
        assert browser.get("/api/v1/factory/outgoing/stations").status_code == 200
    assert captured == [""]
