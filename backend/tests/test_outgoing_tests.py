from contextlib import contextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import outgoing_tests
from app.core.auth import get_request_actor
from test_security_http import _principal


def test_factory_report_and_evidence_contract(monkeypatch):
    app = FastAPI()
    app.include_router(outgoing_tests.router)
    app.dependency_overrides[get_request_actor] = lambda: _principal_for("FACTORY_VIEWER")
    calls = []

    def read(path, params=None, *, pdf=False):
        calls.append((path, params))
        return b"%PDF-1.7\n" if pdf else {"items": []}

    @contextmanager
    def stream(path):
        calls.append((path, None))
        yield httpx.Response(200, content=b"evidence")

    monkeypatch.setattr(outgoing_tests.reader, "read", read)
    monkeypatch.setattr(outgoing_tests.reader, "stream", stream)
    root = "/api/v1/factory/outgoing"
    uid = str(uuid4())
    with TestClient(app) as client:
        assert client.get(root + "/overview").json()["data"] == {"items": []}
        assert calls[-1][0] == "/api/v1/dashboard"
        assert client.get(root + "/units", params={"work_order": "W01", "q": "001"}).status_code == 200
        assert calls[-1][1]["q"] == "001" and calls[-1][1]["work_order"] == "W01"
        assert client.get(root + "/archives", params={"source_id": "PC01", "status": "APPROVED"}).status_code == 200
        assert calls[-1][1]["source_id"] == "PC01"
        response = client.get(f"{root}/archives/{uid}/latest-report.pdf")
        assert response.content.startswith(b"%PDF-") and response.headers["content-type"] == "application/pdf"
        assert client.get(f"{root}/evidence/{uid}/manifest").status_code == 200
        file = client.get(f"{root}/evidence/{uid}/file", params={"name": "records/固件.json"})
        assert file.content == b"evidence"
        assert file.headers["content-disposition"].startswith("attachment;")


def _principal_for(role):
    return _principal().model_copy(update={"role": role})
