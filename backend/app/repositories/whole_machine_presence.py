import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.whole_machine_presence import (
    WholeMachineHeartbeat,
    WholeMachinePresenceReceipt,
    WholeMachineRobotList,
    WholeMachineRobotOverviewList,
)


class WholeMachinePresenceRepository:
    def __init__(self, session: Session):
        self.session = session

    def heartbeat(self, installation_id: UUID, session_id: UUID, payload: WholeMachineHeartbeat) -> WholeMachinePresenceReceipt:
        robots = payload.model_dump(mode="json", exclude_none=True)["robots"]
        row = self.session.execute(text("""
            SELECT * FROM integration.record_whole_machine_presence(
                :installation, :session, :station, CAST(:robots AS jsonb))
        """), {"installation": installation_id, "session": session_id,
               "station": payload.station_name, "robots": json.dumps(robots, ensure_ascii=False)}).mappings().one()
        return WholeMachinePresenceReceipt(**row)

    def list_robots(self, limit: int) -> WholeMachineRobotList:
        result = self.session.execute(text("SELECT integration.list_whole_machine_robots(:limit)"),
            {"limit": limit}).scalar_one()
        return WholeMachineRobotList.model_validate(result)

    def list_overview(self, limit: int) -> WholeMachineRobotOverviewList:
        result = self.session.execute(text("SELECT integration.list_whole_machine_overview(:limit)"),
            {"limit": limit}).scalar_one()
        return WholeMachineRobotOverviewList.model_validate(result)
