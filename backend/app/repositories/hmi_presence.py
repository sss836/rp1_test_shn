import json
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.auth import RequestActor
from app.core.errors import ApiError
from app.schemas.hmi_presence import HmiHeartbeat, HmiStationList, HmiStationView


def station_view(row: dict, now: datetime) -> HmiStationView:
    fresh = row["online"] and (now - row["snapshot_at"]).total_seconds() < 20
    states = {item["state"] for item in row["runs"]}
    if not row["online"]:
        state = "offline"
    elif not fresh or "unknown" in states:
        state = "unknown"
    elif "fault" in states or row["plc"].get("phase") == "FAULT":
        state = "fault"
    elif states & {"running", "stopping"}:
        state = "running"
    elif "paused" in states:
        state = "paused"
    elif row["plc"].get("phase") == "RUNNING" and not row["plc"].get("stale", True):
        state = "powered"
    else:
        state = "idle"
    return HmiStationView(**row, snapshot_fresh=fresh, state=state)


class HmiPresenceRepository:
    def __init__(self, session: Session):
        self.session = session

    def sample_options(self) -> list[dict]:
        return [dict(row) for row in self.session.execute(
            text("SELECT * FROM integration.hmi_sample_options()")
        ).mappings()]

    def factory_samples(self, session_id: UUID) -> list[dict]:
        return [dict(row) for row in self.session.execute(
            text("SELECT * FROM integration.factory_aging_samples(:id)"),
            {"id": session_id},
        ).mappings()]

    def _runtime_conflicts(self, installations: list[UUID]) -> dict[str, list[dict]]:
        if not installations:
            return {}
        rows = self.session.execute(text("""
            SELECT DISTINCT ON (c.installation_id, c.execution_id)
                c.installation_id,c.public_id AS id,e.execution_code,a.asset_code,c.detected_at
            FROM integration.hmi_runtime_conflict c
            JOIN test.test_execution e ON e.id=c.execution_id
            JOIN test.asset a ON a.id=e.asset_id
            WHERE c.installation_id=ANY(CAST(:ids AS uuid[]))
              AND e.approved_submission_id IS NULL AND e.status IN ('RUNNING','PAUSED')
              AND NOT EXISTS (SELECT 1 FROM test.runtime_interval ri
                              WHERE ri.execution_id=e.id AND NOT ri.voided)
            ORDER BY c.installation_id,c.execution_id,c.detected_at DESC,c.id DESC
        """), {"ids": [str(value) for value in installations]}).mappings().all()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            value = dict(row)
            key = str(value.pop("installation_id"))
            grouped.setdefault(key, []).append(value)
        return grouped

    def heartbeat(self, connection_id: UUID, payload: HmiHeartbeat, actor: RequestActor) -> dict:
        values = payload.model_dump(mode="json")
        result = self.session.execute(
            text("SELECT integration.record_hmi_presence(:connection_id, :installation_id, :session_id, :station_name, :bench_id, :sequence, :snapshot_age_seconds, CAST(:runs AS jsonb), CAST(:plc AS jsonb))"),
            {**values, "connection_id": str(connection_id), "session_id": str(actor.session_public_id),
             "runs": json.dumps(values["runs"]), "plc": json.dumps(values["plc"])},
        ).scalar_one_or_none()
        if result is None:
            raise ApiError(409, "presence_session_conflict", "上位机连接已关闭或属于其他登录会话，请重新登录。")
        if actor.role == "FACTORY_VIEWER":
            return {"connection_id": str(result), "heartbeat_interval_seconds": 10,
                    "offline_after_seconds": 45, "executions": [], "runtime_conflicts": []}
        executions = self.session.execute(
            text("SELECT test.sync_live_runs(CAST(:connection_id AS uuid))"),
            {"connection_id": str(connection_id)},
        ).scalar_one()
        return {
            "connection_id": str(result),
            "heartbeat_interval_seconds": 10,
            "offline_after_seconds": 45,
            "executions": executions or [],
            "runtime_conflicts": self._runtime_conflicts([payload.installation_id]).get(str(payload.installation_id), []),
        }

    def disconnect(self, connection_id: UUID, actor: RequestActor) -> dict:
        closed = self.session.execute(
            text("SELECT integration.disconnect_hmi_presence(:connection_id, :session_id)"),
            {"connection_id": str(connection_id), "session_id": str(actor.session_public_id)},
        ).scalar_one()
        if not closed:
            raise ApiError(404, "presence_not_found", "当前登录会话没有这个上位机连接。")
        if actor.role != "FACTORY_VIEWER":
            self.session.execute(
                text("SELECT test.sync_live_runs(CAST(:connection_id AS uuid))"),
                {"connection_id": str(connection_id)},
            )
        return {"connection_id": str(connection_id), "online": False}

    def list_stations(self, *, cursor: UUID | None, limit: int) -> HmiStationList:
        rows = self.session.execute(
            text("SELECT * FROM integration.list_hmi_presence(CAST(:cursor AS uuid), :limit)"),
            {"cursor": str(cursor) if cursor else None, "limit": limit + 1},
        ).mappings().all()
        now = datetime.now(timezone.utc)
        conflicts = self._runtime_conflicts([row["installation_id"] for row in rows[:limit]])
        return HmiStationList(
            items=[station_view({**dict(row), "runtime_conflicts": conflicts.get(str(row["installation_id"]), [])}, now) for row in rows[:limit]],
            next_cursor=rows[limit - 1]["installation_id"] if len(rows) > limit else None,
            as_of_at=now,
        )
