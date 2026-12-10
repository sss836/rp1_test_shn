"""Service-to-service APIs on the internal network only (nginx answers 404 for /api/v1/internal/).

Requests are signed with the T5 HMAC secret (MFG_INTERNAL_IDENTITY_SECRET_FILE) over time,
method, path and body; see app.services.internal_identity.request_signature.
"""
import json

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.routes.auth import FACTORY_ROLE_MAP
from app.core.config import get_settings
from app.core.db import PublicDbSession
from app.core.errors import ApiError
from app.repositories.security import SecurityRepository
from app.schemas.common import DataEnvelope
from app.services.internal_identity import REQUEST_HEADER, secret_from, verify_request

router = APIRouter(prefix="/api/v1/internal", tags=["internal"], include_in_schema=False)
MAX_BODY = 64 * 1024
# Manufacturing roles allowed to decide reviews and releases. Matches the manufacturing
# service's current rule (MFG_QA or MFG_ADMIN); the T15 permission matrix is still open.
APPROVER_ROLES = {"MFG_QA", "MFG_ADMIN"}


class FeishuLookup(BaseModel):
    feishu_user_ids: list[str] = Field(min_length=1, max_length=200)


def identity(row: dict) -> dict:
    active = bool(row["enabled"]) and row["principal_kind"] == "HUMAN"
    mfg_roles = [FACTORY_ROLE_MAP[row["role"]]] if active and row["role"] in FACTORY_ROLE_MAP else []
    approver = bool(APPROVER_ROLES.intersection(mfg_roles))
    return {
        "feishu_user_id": row["feishu_user_id"],
        "user_id": str(row["public_id"]),
        "username": row["username"],
        "display_name": row["display_name"],
        "role": row["role"],
        "enabled": active,
        "must_change_password": bool(row["must_change_password"]),
        "mfg_roles": mfg_roles,
        "permissions": {"review": approver, "release": approver},
    }


@router.post("/feishu-identities")
async def feishu_identities(request: Request, session: PublicDbSession):
    """Current platform account, state and permissions for each bound Feishu user_id.

    Unknown user_ids are left out. The caller decides at the moment of use and must not
    rely on an older copy.
    """
    path = get_settings().mfg_internal_identity_secret_file
    if not path:
        raise ApiError(404, "not_found", "接口不存在。")
    body = await request.body()
    if len(body) > MAX_BODY or not verify_request(
        request.headers.get(REQUEST_HEADER), secret_from(path), request.method, request.url.path, body
    ):
        raise ApiError(401, "internal_signature_invalid", "内部请求签名无效。")
    try:
        lookup = FeishuLookup.model_validate(json.loads(body))
    except (ValueError, ValidationError) as exc:
        raise ApiError(422, "validation_error", "请求参数无效。") from exc
    ids = sorted(set(lookup.feishu_user_ids))
    rows = await run_in_threadpool(SecurityRepository(session).lookup_feishu_users, ids)
    return DataEnvelope(data={"items": [identity(row) for row in rows]})
