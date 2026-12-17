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
        history = root + "/ledger/16F-29/cycles/2/evidence"
        assert client.get(history).json()["data"] == {"items": []}
        expected = "/api/v1/factory/robot-ledgers/16F-29/cycles/2/backup/view"
        assert calls[-1][0] == expected
        suffix = "/" + "0" * 64 + "/3"
        assert client.get(history + suffix).status_code == 200
        assert calls[-1][0] == expected + suffix
        assert client.post(history).status_code == 405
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


ROOT = "/api/v1/factory/outgoing"


def _approval_app(monkeypatch, role, *, site=True):
    from app.core.config import Settings
    from app.services import outgoing_tests as service
    from test_security_http import _api_error_app

    settings = Settings(mfg_site_integrated=site)
    monkeypatch.setattr(outgoing_tests, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    app = _api_error_app()
    app.include_router(outgoing_tests.router)
    app.dependency_overrides[get_request_actor] = lambda: _principal_for(role)
    return app


def _mfg_api(monkeypatch, answer):
    """Route site_write's httpx client to ``answer`` and record each request."""
    from functools import partial
    from types import SimpleNamespace

    from app.services import outgoing_tests as service

    seen = []

    def handler(request):
        seen.append(request)
        return answer(request)

    fake = SimpleNamespace(Client=partial(httpx.Client, transport=httpx.MockTransport(handler)),
                           HTTPError=httpx.HTTPError)
    monkeypatch.setattr(service, "httpx", fake)
    return seen


def test_approval_task_list_is_site_only_admin_only_and_returns_task_rows(monkeypatch):
    calls = []
    status = {"inbox_pending": 3, "recent_errors": [{"id": 1, "last_error": "internal"}], "approval_tasks": [
        {"id": "t1", "kind": "review", "sn": "SN1", "archive_id": "a1", "state": "FAILED",
         "last_error": "approver_unbound", "updated_at": "2026-12-04T04:00:00+00:00", "instance_code": "hidden"}]}

    def read(path, params=None, *, pdf=False):
        calls.append(path)
        return status

    monkeypatch.setattr(outgoing_tests.reader, "read", read)
    for role in ("FACTORY_REVIEWER", "SYSTEM_ADMIN"):
        with TestClient(_approval_app(monkeypatch, role)) as client:
            body = client.get(ROOT + "/approval-tasks").json()
        assert body["data"] == {"items": [{"id": "t1", "kind": "review", "sn": "SN1", "archive_id": "a1", "state": "FAILED",
                                           "last_error": "approver_unbound", "updated_at": "2026-12-04T04:00:00+00:00"}]}
    assert calls == ["/api/v1/admin/integration/status"] * 2

    with TestClient(_approval_app(monkeypatch, "FACTORY_VIEWER")) as client:
        assert client.get(ROOT + "/approval-tasks").json()["error"]["code"] == "forbidden"
    with TestClient(_approval_app(monkeypatch, "FACTORY_REVIEWER", site=False)) as client:
        response = client.get(ROOT + "/approval-tasks")
        assert response.status_code == 404 and response.json()["error"]["code"] == "mfg_site_only"
    status["approval_tasks"] = "broken"
    with TestClient(_approval_app(monkeypatch, "FACTORY_REVIEWER")) as client:
        assert client.get(ROOT + "/approval-tasks").status_code == 502
    assert len(calls) == 3


def test_recreate_forwards_the_callers_site_session_without_an_assertion(monkeypatch):
    task = uuid4()
    created = str(uuid4())
    seen = _mfg_api(monkeypatch, lambda request: httpx.Response(200, json={"data": {"id": created, "state": "PENDING_CREATE"}}))
    url = f"{ROOT}/approval-tasks/{task}/recreate"
    with TestClient(_approval_app(monkeypatch, "FACTORY_REVIEWER")) as client:
        client.cookies.update({"rp1_session": "session-token", "rp1_csrf": "csrf-token"})
        response = client.post(url, headers={"X-CSRF-Token": "csrf-token", "Idempotency-Key": "recreate-1"})
        assert response.status_code == 200 and response.json()["data"] == {"id": created, "state": "PENDING_CREATE"}
        assert client.post(url, headers={"X-CSRF-Token": "csrf-token"}).status_code == 422
    [request] = seen
    assert request.method == "POST" and str(request.url) == f"http://mfg-api:8000/api/v1/admin/approval-tasks/{task}/recreate"
    assert request.headers["X-CSRF-Token"] == "csrf-token" and request.headers["Idempotency-Key"] == "recreate-1"
    assert sorted(request.headers["Cookie"].split("; ")) == ["rp1_csrf=csrf-token", "rp1_session=session-token"]
    # mfg-api accepts internal assertions on reads only; a write must be checked through site-identity.
    assert "X-RP1-Internal-Identity" not in request.headers and request.content == b""


def test_recreate_refusals_and_failures(monkeypatch):
    url = f"{ROOT}/approval-tasks/{uuid4()}/recreate"
    headers = {"X-CSRF-Token": "csrf", "Idempotency-Key": "k"}
    cases = [
        (httpx.Response(409, json={"error": {"code": "stale_task", "message": "归档已发生变化"}}), 409, "stale_task"),
        (httpx.Response(409, json={"error": {"code": "invalid_task_state", "message": "审批任务不能重新发起"}}), 409, "invalid_task_state"),
        (httpx.Response(404, json={"error": {"code": "not_found", "message": "记录不存在"}}), 404, "not_found"),
        (httpx.Response(403, json={"error": {"code": "forbidden", "message": "权限不足"}}), 403, "forbidden"),
        # The platform already accepted this session: an upstream 401 is a fault, not a logout.
        (httpx.Response(401, json={"error": {"code": "login_required", "message": "请先登录大屏"}}), 502, "mfg_write_failed"),
        (httpx.Response(503, json={"error": {"code": "schema_mismatch", "message": "版本不一致"}}), 502, "mfg_write_failed"),
        (httpx.Response(409, text="not json"), 502, "mfg_write_failed"),
    ]
    for upstream, status, code in cases:
        _mfg_api(monkeypatch, lambda request, upstream=upstream: upstream)
        with TestClient(_approval_app(monkeypatch, "SYSTEM_ADMIN")) as client:
            client.cookies.set("rp1_session", "session-token")
            response = client.post(url, headers=headers)
        assert (response.status_code, response.json()["error"]["code"]) == (status, code), upstream

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    _mfg_api(monkeypatch, down)
    with TestClient(_approval_app(monkeypatch, "SYSTEM_ADMIN")) as client:
        client.cookies.set("rp1_session", "session-token")
        assert client.post(url, headers=headers).json()["error"]["code"] == "mfg_unavailable"
    seen = _mfg_api(monkeypatch, lambda request: httpx.Response(200, json={"data": {}}))
    with TestClient(_approval_app(monkeypatch, "FACTORY_VIEWER")) as client:
        client.cookies.set("rp1_session", "session-token")
        assert client.post(url, headers=headers).json()["error"]["code"] == "forbidden"
    with TestClient(_approval_app(monkeypatch, "SYSTEM_ADMIN", site=False)) as client:
        client.cookies.set("rp1_session", "session-token")
        assert client.post(url, headers=headers).json()["error"]["code"] == "mfg_site_only"
    assert seen == []


def test_ledger_progress_projection_report_and_resend(monkeypatch):
    calls = []
    ledger = {"sn": "RP1SN01", "cycle": {"cycle_id": "RP1SN01#1", "n": 1}, "rows": [], "readiness": None,
              "submissions": [], "events": [{"summary": {"row": {"actual_result": "原始实测摘要"}}}]}

    def read(path, params=None, *, pdf=False):
        calls.append((path, params))
        if pdf:
            return b"%PDF-1.7\n"
        return ledger if path.endswith("/RP1SN01") else {"items": []}

    monkeypatch.setattr(outgoing_tests.reader, "read", read)
    report = uuid4()
    with TestClient(_approval_app(monkeypatch, "FACTORY_VIEWER")) as client:
        assert client.get(ROOT + "/ledger-progress").json()["data"] == {"items": []}
        assert calls[-1] == ("/api/v1/factory/robot-ledgers/progress", {"limit": 100})
        client.get(ROOT + "/ledger-progress", params={"sn": "RP1SN01"})
        assert calls[-1][1] == {"limit": 100, "sn": "RP1SN01"}
        body = client.get(ROOT + "/ledger/RP1SN01").json()["data"]
        # Desktops need raw events; the screen gets only the projection.
        assert "events" not in body and body["cycle"]["n"] == 1
        assert client.get(ROOT + "/ledger/..%2Fadmin").status_code in (404, 422)
        assert client.get(ROOT + "/ledger/bad sn").json()["error"]["code"] == "mfg_invalid_sn"
        pdf = client.get(f"{ROOT}/ledger/RP1SN01/reports/{report}.pdf")
        assert pdf.content.startswith(b"%PDF-") and calls[-1][0].endswith(f"/RP1SN01/reports/{report}.pdf")
        # Viewers cannot trigger a resend.
        denied = client.post(f"{ROOT}/ledger/reports/{report}/resend", json={"reason": "群里未收到"},
                             headers={"X-CSRF-Token": "c", "Idempotency-Key": "k"})
        assert denied.json()["error"]["code"] == "forbidden"
    seen = _mfg_api(monkeypatch, lambda request: httpx.Response(200, json={"data": {"queued": True}}))
    with TestClient(_approval_app(monkeypatch, "FACTORY_REVIEWER")) as client:
        client.cookies.update({"rp1_session": "session-token", "rp1_csrf": "csrf-token"})
        response = client.post(f"{ROOT}/ledger/reports/{report}/resend", json={"reason": "群里未收到"},
                               headers={"X-CSRF-Token": "csrf-token", "Idempotency-Key": "resend-1"})
        assert response.json()["data"] == {"queued": True}
    [request] = seen
    assert str(request.url) == f"http://mfg-api:8000/api/v1/factory/robot-ledgers/reports/{report}/resend"
    assert request.content and b"reason" in request.content
