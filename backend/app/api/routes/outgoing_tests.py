from pathlib import PureWindowsPath
import re
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, Field

from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.core.errors import ApiError
from app.core.auth import RequestActorDep, require_roles
from app.core.config import get_settings
from app.core.db import PublicDbSession
from app.api.routes.auth import factory_identity, _user_from_actor
from app.repositories.security import SecurityRepository
from app.schemas.common import DataEnvelope
from app.services.internal_identity import secret_from, sign_identity
from app.services.outgoing_tests import reader, site_assertion, site_token, site_write

async def bind_site_session(request: Request):
    token = site_token.set(request.cookies.get(get_settings().auth_cookie_name, ""))
    try:
        yield
    finally:
        site_token.reset(token)


async def bind_site_identity(request: Request, actor: RequestActorDep, session: PublicDbSession):
    """Sign the caller's identity for reads from mfg-api, so it need not call back (T5).

    Async on purpose: a context variable set in a threadpool dependency would not reach the
    endpoint. The database lookup itself runs in the threadpool.
    """
    settings = get_settings()
    if (not settings.mfg_site_integrated or not settings.mfg_internal_identity_secret_file
            or actor.session_public_id is None or request.url.path.endswith("/site-identity")):
        yield
        return
    workstation = await run_in_threadpool(
        SecurityRepository(session).browser_session_workstation, actor.session_public_id)
    identity = factory_identity(_user_from_actor(actor)) | {"workstation": workstation}
    token = site_assertion.set(sign_identity(identity, secret_from(settings.mfg_internal_identity_secret_file)))
    try:
        yield
    finally:
        site_assertion.reset(token)


router = APIRouter(prefix="/api/v1/factory", tags=["manufacturing-results"],
                   dependencies=[Depends(bind_site_session), Depends(require_roles("FACTORY_REVIEWER", "FACTORY_VIEWER", "SYSTEM_ADMIN")),
                                 Depends(bind_site_identity)])


@router.api_route("/site-identity", methods=["GET", "POST"])
def site_identity(actor: RequestActorDep, session: PublicDbSession):
    if not get_settings().mfg_site_integrated or actor.session_type != "BROWSER" or actor.session_public_id is None:
        raise ApiError(403, "factory_scope_required", "需要有效的工厂登录会话。")
    # The manufacturing service trusts this workstation over request bodies (T4).
    workstation = SecurityRepository(session).browser_session_workstation(actor.session_public_id)
    return DataEnvelope(data=factory_identity(_user_from_actor(actor)) | {
        "workstation": workstation,
        "expires_at": actor.expires_at.isoformat() if actor.expires_at else None,
    })


@router.get("/outgoing/stations")
def stations():
    return DataEnvelope(data=reader.read("/api/v1/factory/stations"))


@router.get("/outgoing/overview")
def overview():
    return DataEnvelope(data=reader.read("/api/v1/dashboard"))


@router.get("/outgoing/units")
def units(q: Annotated[str, Query(max_length=96)] = "", cursor: Annotated[str, Query(max_length=96)] = "",
          work_order: Annotated[str, Query(max_length=96)] = "", model: Annotated[str, Query(max_length=48)] = "",
          summary_state: Literal["TESTING", "HAS_FAIL", "ALL_PASS", "PENDING_REVIEW"] | None = None):
    return DataEnvelope(data=reader.read("/api/v1/units", {"q": q, "cursor": cursor, "limit": 25,
                                                       "work_order": work_order, "model": model, "summary_state": summary_state or ""}))


@router.get("/outgoing/unit")
def unit(sn: Annotated[str, Query(min_length=1, max_length=96)]):
    if sn in {".", ".."} or "/" in sn or "\\" in sn:
        raise ApiError(422, "mfg_invalid_sn", "此 SN 无法通过量产整机详情路径查询，请按 SN 查询提交记录。")
    return DataEnvelope(data=reader.read("/api/v1/units/" + quote(sn, safe="")))


@router.get("/outgoing/archives")
def archives(serial_number: Annotated[str | None, Query(max_length=96)] = None,
             source_id: Annotated[str | None, Query(max_length=96)] = None,
             status: Literal["PENDING", "APPROVED", "REJECTED", "SUPERSEDED"] | None = None,
             cursor: UUID | None = None):
    filters = {"serial_number": serial_number, "status": status, "source_id": source_id, "cursor": cursor, "limit": 25}
    return DataEnvelope(data=reader.read("/api/v1/factory/robot-result-archives",
                                         {k: str(v) for k, v in filters.items() if v is not None}))


@router.get("/outgoing/archives/{archive_id}")
def archive(archive_id: UUID):
    return DataEnvelope(data=reader.read(f"/api/v1/factory/robot-result-archives/{archive_id}"))

@router.get("/outgoing/archives/{archive_id}/latest-report.pdf")
def report(archive_id: UUID):
    content = reader.read(f"/api/v1/factory/robot-result-archives/{archive_id}/latest-report.pdf", pdf=True)
    return Response(content, media_type="application/pdf", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'inline; filename="RP1-latest-{archive_id}.pdf"',
        "X-Content-Type-Options": "nosniff",
    })


# Approval tasks the manufacturing worker could not finish (T15): approvers refused by the
# platform binding check, withdrawn instances and failed creations. System administrators and
# factory reviewers map to MFG_ADMIN, which mfg-api requires for both calls; it decides again.
APPROVAL_TASK_FIELDS = ("id", "kind", "sn", "archive_id", "state", "last_error", "updated_at")
approval_admin = [Depends(require_roles("FACTORY_REVIEWER", "SYSTEM_ADMIN"))]


@router.get("/outgoing/approval-tasks", dependencies=approval_admin)
def approval_tasks():
    if not get_settings().mfg_site_integrated:
        raise ApiError(404, "mfg_site_only", "只有现场一体部署可以在平台处理量产审批任务。")
    status = reader.read("/api/v1/admin/integration/status")
    items = status.get("approval_tasks") if isinstance(status, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ApiError(502, "mfg_invalid_response", "量产服务返回的审批任务格式异常。")
    # Task rows only: outbox errors and connector state stay in the manufacturing service.
    return DataEnvelope(data={"items": [{key: item.get(key) for key in APPROVAL_TASK_FIELDS} for item in items]})


@router.post("/outgoing/approval-tasks/{task_id}/recreate", dependencies=approval_admin)
def recreate_approval_task(task_id: UUID, request: Request,
                           idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]):
    """mfg-api starts a new Feishu instance for a FAILED or CANCELED task; Feishu still decides."""
    settings = get_settings()
    return DataEnvelope(data=site_write(
        f"/api/v1/admin/approval-tasks/{task_id}/recreate",
        csrf_cookie=request.cookies.get(settings.auth_csrf_cookie_name, ""),
        csrf_header=request.headers.get("X-CSRF-Token", ""),
        idempotency_key=idempotency_key,
    ))


@router.get("/outgoing/evidence/{evidence_id}/manifest")
def evidence_manifest(evidence_id: UUID):
    return DataEnvelope(data=reader.read(f"/api/v1/factory/evidence/{evidence_id}/manifest"))

def evidence_file_stream(evidence_id: UUID, name: Annotated[str, Query(min_length=1, max_length=512)]):
    parts = name.split("/")
    if (any(part in {"", ".", ".."} for part in parts) or PureWindowsPath(name).drive
            or "\\" in name or not name.isprintable()):
        raise ApiError(422, "invalid_evidence_name", "证据文件路径无效。")
    path = f"/api/v1/factory/evidence/{evidence_id}/files/" + quote(name, safe="/")
    with reader.stream(path) as response:
        yield response


@router.get("/outgoing/evidence/{evidence_id}/file")
def evidence_file(name: str, upstream=Depends(evidence_file_stream)):
    # Upstream verifies archive membership and integrity before serving the file.
    filename = quote(name.rsplit("/", 1)[-1], safe="")
    return StreamingResponse(upstream.iter_bytes(64 * 1024), media_type="application/octet-stream", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
    })


# Robot test ledger (mfg-api ``/factory/robot-ledgers``): live per-SN progress shared by all
# desktops, final submissions, reports and their Feishu state. Live progress is unsubmitted
# data and never counts in formal statistics.
LEDGER_SN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
LEDGER_FIELDS = ("sn", "cycle", "model", "event_count", "basis_digest", "rows", "readiness", "submissions",
                 "overall_if_submitted")


def ledger_sn(sn: str) -> str:
    if not LEDGER_SN.fullmatch(sn):
        raise ApiError(422, "mfg_invalid_sn", "SN 格式无效。")
    return sn


@router.get("/outgoing/ledger-progress")
def ledger_progress(sn: Annotated[str | None, Query(max_length=64)] = None):
    params = {"limit": 100} | ({"sn": ledger_sn(sn)} if sn else {})
    return DataEnvelope(data=reader.read("/api/v1/factory/robot-ledgers/progress", params))


@router.get("/outgoing/ledger/{sn}")
def ledger(sn: str):
    data = reader.read("/api/v1/factory/robot-ledgers/" + ledger_sn(sn))
    if not isinstance(data, dict):
        raise ApiError(502, "mfg_invalid_response", "量产服务返回的测试台账格式异常。")
    # Raw events carry measured summaries for desktops; the screen needs only the projection.
    return DataEnvelope(data={key: data.get(key) for key in LEDGER_FIELDS})


@router.get("/outgoing/ledger/{sn}/reports/{report_id}.pdf")
def ledger_report(sn: str, report_id: UUID):
    content = reader.read(f"/api/v1/factory/robot-ledgers/{ledger_sn(sn)}/reports/{report_id}.pdf", pdf=True)
    return Response(content, media_type="application/pdf", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'inline; filename="RP1-{sn}-{report_id}.pdf"',
        "X-Content-Type-Options": "nosniff",
    })


class LedgerResend(BaseModel):
    reason: str = Field(min_length=2, max_length=500)


@router.post("/outgoing/ledger/reports/{report_id}/resend", dependencies=approval_admin)
def ledger_resend(report_id: UUID, body: LedgerResend, request: Request,
                  idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]):
    """A new Feishu message (new uuid) for a report whose earlier message failed; mfg-api decides."""
    settings = get_settings()
    return DataEnvelope(data=site_write(
        f"/api/v1/factory/robot-ledgers/reports/{report_id}/resend",
        csrf_cookie=request.cookies.get(settings.auth_csrf_cookie_name, ""),
        csrf_header=request.headers.get("X-CSRF-Token", ""),
        idempotency_key=idempotency_key,
        body=body.model_dump(),
    ))


@router.get("/outgoing/ledger/{sn}/cycles/{n}/evidence")
def ledger_evidence(sn: str, n: int):
    if not 1 <= n <= 9999:
        raise ApiError(422, "ledger_cycle", "无效的台账轮次。")
    return DataEnvelope(data=reader.read(f"/api/v1/factory/robot-ledgers/{ledger_sn(sn)}/cycles/{n}/backup/view"))


@router.get("/outgoing/ledger/{sn}/cycles/{n}/evidence/{sha}/{index}")
def ledger_preview(sn: str, n: int, sha: str, index: int):
    if not re.fullmatch("[0-9a-f]{64}", sha) or not 1 <= n <= 9999 or not 0 <= index < 16384:
        raise ApiError(422, "ledger_evidence", "无效的证据编号。")
    return DataEnvelope(data=reader.read(
        f"/api/v1/factory/robot-ledgers/{ledger_sn(sn)}/cycles/{n}/backup/view/{sha}/{index}"
    ))
