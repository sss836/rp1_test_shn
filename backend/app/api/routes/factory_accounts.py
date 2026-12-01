from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.auth import RequestActor, require_roles
from app.core.config import get_settings
from app.core.db import DbSession
from app.core.errors import ApiError
from app.repositories.security import SecurityRepository
from app.schemas.common import DataEnvelope
from app.services.auth import AuthService

router = APIRouter(prefix="/api/v1/factory/account-requests", tags=["factory-accounts"])
Manager = Annotated[RequestActor, Depends(require_roles("FACTORY_REVIEWER", "SYSTEM_ADMIN"))]
Admin = Annotated[RequestActor, Depends(require_roles("SYSTEM_ADMIN"))]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class Application(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    role: Literal["FACTORY_REVIEWER", "FACTORY_VIEWER"]
    reason: Reason


class Decision(BaseModel):
    status: Literal["APPROVED", "REJECTED"]
    reason: Reason
    password: str | None = Field(default=None, min_length=6, max_length=1024)


@router.get("")
def applications(actor: Manager, session: DbSession):
    rows = session.execute(text("""SELECT id,username,display_name,role,reason,status,created_at,decision_reason
        FROM iam.factory_account_request ORDER BY created_at DESC LIMIT 200""")).mappings()
    return DataEnvelope(data=[dict(row) for row in rows])


@router.post("", status_code=201)
def apply(payload: Application, actor: Manager, session: DbSession):
    try:
        uid = session.scalar(text("""INSERT INTO iam.factory_account_request(username,display_name,role,reason)
            VALUES(:username,:display_name,:role,:reason) RETURNING id"""), payload.model_dump())
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise ApiError(409, "application_pending", "此用户名已有待处理申请。") from exc
        raise
    return DataEnvelope(data={"id": uid})


@router.post("/{uid}/decision")
def decide(uid: UUID, payload: Decision, actor: Admin, session: DbSession):
    row = session.execute(text("""SELECT * FROM iam.factory_account_request
        WHERE id=:id AND status='PENDING' FOR UPDATE"""), {"id": uid}).mappings().first()
    if not row:
        raise ApiError(409, "application_closed", "申请不存在或已处理。")
    if payload.status == "APPROVED":
        if payload.password is None:
            raise ApiError(422, "password_required", "请设置至少 6 位的初始密码。")
        repo = SecurityRepository(session)
        try:
            repo.create_user(username=row["username"], display_name=row["display_name"], role=row["role"],
                             password_hash=AuthService(get_settings(), repo).hash_new_password(payload.password),
                             must_change_password=True, request_id=actor.request_id, source_ip=actor.source_ip)
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise ApiError(409, "account_exists", "用户名已存在，请核对后处理。") from exc
            raise
    session.execute(text("""UPDATE iam.factory_account_request SET status=:status, decided_by=iam.current_user_id(),
        decided_at=now(), decision_reason=:reason WHERE id=:id"""), {"id": uid, "reason": payload.reason, "status": payload.status})
    return DataEnvelope(data={"id": uid, "status": payload.status})
