"""Human-reported research observations. No ingestion, equipment control or MTBF writes."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from app.core.auth import RequestActor, require_roles
from app.core.db import DbSession
from app.core.errors import ApiError
from app.schemas.common import DataEnvelope

router = APIRouter(prefix="/api/v1/assets/{asset_id}", tags=["research-fault-reports"])
Reader = Annotated[RequestActor, Depends(require_roles("VIEWER", "TEST_EXECUTOR", "SYSTEM_ADMIN"))]
Writer = Annotated[RequestActor, Depends(require_roles("TEST_EXECUTOR", "SYSTEM_ADMIN"))]


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    occurred_at: AwareDatetime
    kind: Literal["FALL", "UNSTABLE", "PROTECTION", "OTHER"]
    station: str = Field(min_length=1, max_length=100)
    action: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=1000)
    test_stopped: Literal["YES", "NO", "UNKNOWN"]
    evidence_note: str = Field(default="", max_length=500)
    execution_id: UUID | None = None

    @field_validator("station", "action", "description", "evidence_note")
    @classmethod
    def valid_postgres_text(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("不能包含空字符")
        return value


class Report(Observation):
    id: UUID
    reported_at: datetime
    reporter_name: str


class ReportPage(BaseModel):
    items: list[Report]
    next_cursor: int | None
    can_report: bool


def _asset(session, asset_id):
    asset = session.execute(text("""
        SELECT id,iam.can_access_asset(id,true) AS editable FROM test.asset
        WHERE public_id=:asset AND NOT voided AND asset_kind='WHOLE_MACHINE'
          AND creation_scenario='RND_TEST' AND nullif(btrim(serial_number),'') IS NOT NULL
          AND iam.can_access_asset(id,false)
    """), {"asset": asset_id}).mappings().first()
    if not asset:
        raise ApiError(404, "research_robot_not_found", "未找到已绑定 SN 且可访问的研发整机。")
    return asset


_FIELDS = """SELECT r.id AS cursor,r.public_id AS id,r.reported_at,r.reporter_name,r.occurred_at,
    r.kind,r.station,r.action,r.description,r.test_stopped,r.evidence_note,e.public_id AS execution_id
    FROM test.robot_fault_report r LEFT JOIN test.research_execution e ON e.id=r.execution_id"""


def _public(row):
    return Report.model_validate({k: v for k, v in row.items() if k != "cursor"})


@router.get("/fault-reports", response_model=DataEnvelope[ReportPage])
def list_reports(asset_id: UUID, actor: Reader, session: DbSession,
                 before: Annotated[int | None, Query(gt=0, le=2**63-1)] = None,
                 limit: Annotated[int, Query(ge=1, le=100)] = 30):
    asset = _asset(session, asset_id)
    rows = session.execute(text(_FIELDS + """
        WHERE r.asset_id=:asset AND (CAST(:before AS bigint) IS NULL OR r.id<:before)
        ORDER BY r.id DESC LIMIT :n"""),
        {"asset": asset["id"], "before": before, "n": limit + 1}).mappings().all()
    return DataEnvelope(data=ReportPage(
        items=[_public(row) for row in rows[:limit]],
        next_cursor=rows[limit-1]["cursor"] if len(rows) > limit else None,
        can_report=asset["editable"] and actor.role in {"SYSTEM_ADMIN", "TEST_EXECUTOR"},
    ))


@router.post("/fault-reports", response_model=DataEnvelope[Report], status_code=201)
def create_report(asset_id: UUID, body: Observation, actor: Writer, session: DbSession,
                  key: Annotated[UUID, Header(alias="Idempotency-Key")]):
    asset = _asset(session, asset_id)
    if not asset["editable"]:
        raise ApiError(403, "asset_edit_required", "没有该整机的故障上报权限。")
    execution = None
    if body.execution_id is not None:
        execution = session.execute(text("""SELECT id FROM test.research_execution
          WHERE public_id=:execution AND asset_id=:asset AND iam.can_access_campaign(campaign_id,true)"""),
          {"execution": body.execution_id, "asset": asset["id"]}).scalar_one_or_none()
        if execution is None:
            raise ApiError(422, "invalid_execution", "请选择该机器且有权限的研发测试记录。")
    session.execute(text("""INSERT INTO test.robot_fault_report
        (asset_id,execution_id,request_key,reporter_name,occurred_at,kind,station,action,description,test_stopped,evidence_note)
        VALUES (:asset,:execution_id,:key,:reporter,:occurred_at,:kind,:station,:action,:description,:test_stopped,:evidence_note)
        ON CONFLICT (reported_by,request_key) DO NOTHING"""),
        {**body.model_dump(), "execution_id": execution, "asset": asset["id"], "key": key,
         "reporter": actor.display_name or actor.username})
    row = session.execute(text(_FIELDS + """ WHERE r.asset_id=:asset AND r.reported_by=iam.current_user_id()
        AND r.request_key=:key"""), {"asset":asset["id"], "key":key}).mappings().one_or_none()
    if row is None or any(row[k] != v for k,v in body.model_dump().items()):
        raise ApiError(409, "report_key_reused", "此提交编号已用于不同的故障记录，请核对原记录。")
    return DataEnvelope(data=_public(row))


class TestRecord(BaseModel):
    id: UUID
    code: str
    test_name: str
    station: str
    tester: str | None
    started_at: str | None
    declared_seconds: float | None
    verdict: str | None
    submission_status: str | None


class TestRecordPage(BaseModel):
    items: list[TestRecord]
    next_cursor: int | None


@router.get("/test-records", response_model=DataEnvelope[TestRecordPage])
def test_records(asset_id: UUID, _: Reader, session: DbSession,
                 before: Annotated[int | None, Query(gt=0, le=2**63-1)] = None,
                 limit: Annotated[int, Query(ge=1, le=100)] = 30):
    _asset(session, asset_id)
    # The verified classification links the sample. Text labels and a coincidentally
    # identical SN on another product never assign an archive to this robot.
    rows = session.execute(text("""
        SELECT a.id AS cursor,a.public_id AS id,a.archive_code AS code,a.test_name,
               a.station_label AS station,v.payload->>'tester' AS tester,
               v.payload->>'declared_started_at' AS started_at,
               v.payload->>'declared_active_seconds' AS declared_seconds,
               v.payload->>'verdict' AS verdict,i.submission_status
        FROM integration.archive_classification c
        JOIN integration.execution_archive a ON a.id=c.archive_id AND a.classification_revision=c.revision
        CROSS JOIN LATERAL integration.archive_domain_info(a.id) d
        CROSS JOIN LATERAL integration.archive_public_info(a.id) i
        LEFT JOIN integration.archive_verification v ON v.archive_id=a.id AND v.revision=a.verification_revision
        WHERE c.payload->>'asset_id'=:asset AND d.data_domain='RESEARCH'
          AND integration.can_read_archive(a.id) AND i.submission_public_id IS NOT NULL
          AND EXISTS (SELECT 1 FROM test.test_campaign plan
              WHERE plan.public_id::text=c.payload->>'campaign_id' AND iam.can_access_campaign(plan.id,false))
          AND (CAST(:before AS bigint) IS NULL OR a.id<:before)
        ORDER BY a.id DESC LIMIT :n"""),
        {"asset": str(asset_id), "before": before, "n": limit + 1}).mappings().all()
    return DataEnvelope(data=TestRecordPage(
        items=[TestRecord.model_validate(row) for row in rows[:limit]],
        next_cursor=rows[limit - 1]["cursor"] if len(rows) > limit else None,
    ))
