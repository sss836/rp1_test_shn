from pathlib import PureWindowsPath
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from fastapi.responses import StreamingResponse

from app.core.errors import ApiError
from app.core.auth import RequestActorDep, require_roles
from app.core.config import get_settings
from app.api.routes.auth import factory_identity, _user_from_actor
from app.schemas.common import DataEnvelope
from app.services.outgoing_tests import reader, site_token

async def bind_site_session(request: Request):
    token = site_token.set(request.cookies.get(get_settings().auth_cookie_name, ""))
    try:
        yield
    finally:
        site_token.reset(token)


router = APIRouter(prefix="/api/v1/factory", tags=["manufacturing-results"],
                   dependencies=[Depends(bind_site_session), Depends(require_roles("FACTORY_REVIEWER", "FACTORY_VIEWER", "SYSTEM_ADMIN"))])


@router.api_route("/site-identity", methods=["GET", "POST"])
def site_identity(actor: RequestActorDep):
    if not get_settings().mfg_site_integrated or actor.session_type != "BROWSER" or actor.session_public_id is None:
        raise ApiError(403, "factory_scope_required", "需要有效的工厂登录会话。")
    return DataEnvelope(data=factory_identity(_user_from_actor(actor)))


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
