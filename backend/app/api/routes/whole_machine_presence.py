from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy.exc import DBAPIError

from app.api.routes.hmi_presence import HmiOperator
from app.core.auth import RequestActorDep
from app.core.db import DbSession
from app.core.errors import ApiError
from app.repositories.whole_machine_presence import WholeMachinePresenceRepository
from app.schemas.common import DataEnvelope
from app.schemas.whole_machine_presence import (
    WholeMachineHeartbeat,
    WholeMachinePresenceReceipt,
    WholeMachineRobotList,
    WholeMachineRobotOverviewList,
)


router = APIRouter(prefix="/api/v1/whole-machine", tags=["whole-machine-research-monitoring"])


@router.put("/presence/{installation_id}")
def heartbeat(installation_id: UUID, payload: WholeMachineHeartbeat, actor: HmiOperator,
              session: DbSession) -> DataEnvelope[WholeMachinePresenceReceipt]:
    try:
        result = WholeMachinePresenceRepository(session).heartbeat(installation_id, actor.session_public_id, payload)
    except DBAPIError as error:
        state = getattr(error.orig, "sqlstate", "") or ""
        if state == "42501":
            raise ApiError(403, "whole_machine_presence_forbidden", "需要有效执行员会话。") from error
        if state == "P0651":
            raise ApiError(403, "whole_machine_asset_unavailable", "所关联整机样品不可访问，请核对显式绑定。") from error
        if state.startswith("22"):
            raise ApiError(422, "invalid_whole_machine_presence", "请核对机器人标识、开始时间和已发布的整机用例编号。") from error
        raise
    return DataEnvelope(data=result)


@router.get("/robots")
def robots(actor: RequestActorDep, session: DbSession,
           limit: Annotated[int, Query(ge=1, le=200)] = 100,
           include_registered: bool = False) -> DataEnvelope[WholeMachineRobotList] | DataEnvelope[WholeMachineRobotOverviewList]:
    if actor.principal_kind != "HUMAN" or actor.session_public_id is None or actor.role not in {"SYSTEM_ADMIN", "TEST_EXECUTOR", "VIEWER"}:
        raise ApiError(403, "forbidden", "整机研发监控需要有效登录会话。")
    repository = WholeMachinePresenceRepository(session)
    if include_registered:
        return DataEnvelope[WholeMachineRobotOverviewList](data=repository.list_overview(limit))
    return DataEnvelope[WholeMachineRobotList](data=repository.list_robots(limit))
