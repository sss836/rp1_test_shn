from datetime import datetime
from typing import Annotated
from unicodedata import category
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator

from app.schemas.setup import Code


def reject_control_characters(value: str) -> str:
    if any(category(character) == "Cc" for character in value):
        raise ValueError("监控显示字段不能包含控制字符")
    return value


Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
                  AfterValidator(reject_control_characters)]
IdentityLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
                          AfterValidator(reject_control_characters)]
RunName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
                    AfterValidator(reject_control_characters)]


class PresenceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WholeMachineRun(PresenceInput):
    name: RunName
    case_code: Code | None = None
    started_at: AwareDatetime

    @field_validator("started_at", mode="before")
    @classmethod
    def iso_timestamp(cls, value: object) -> datetime:
        if not isinstance(value, str) or len(value) > 64 or "T" not in value:
            raise ValueError("开始时间需要带时区的 ISO 时间")
        return datetime.fromisoformat(value)


class WholeMachineRobotPresence(PresenceInput):
    robot_id: Label
    online: StrictBool
    serial_number: IdentityLabel | None = None
    model: IdentityLabel | None = None
    asset_id: UUID | None = None
    run: WholeMachineRun | None = None


class WholeMachineHeartbeat(PresenceInput):
    station_name: Label
    robots: list[WholeMachineRobotPresence] = Field(max_length=32)

    @field_validator("robots")
    @classmethod
    def distinct_robot_ids(cls, robots: list[WholeMachineRobotPresence]) -> list[WholeMachineRobotPresence]:
        if len({robot.robot_id for robot in robots}) != len(robots):
            raise ValueError("同一心跳中的机器人标识不能重复")
        return robots


class WholeMachinePresenceReceipt(BaseModel):
    source_id: UUID
    last_seen_at: AwareDatetime
    offline_after_seconds: int = 45


class WholeMachineApprovedCase(BaseModel):
    case_code: str
    test_name: str
    execution_id: UUID


class WholeMachineRobotDetails(BaseModel):
    serial_number: str | None
    model: str | None
    online: bool
    asset_id: UUID | None
    run: WholeMachineRun | None
    cases: list[WholeMachineApprovedCase]


class WholeMachineRobotView(WholeMachineRobotDetails):
    source_id: UUID
    robot_id: str
    station_name: str
    last_seen_at: AwareDatetime


class WholeMachineRobotOverviewView(WholeMachineRobotDetails):
    source_id: UUID | None
    robot_id: str | None
    station_name: str | None
    last_seen_at: AwareDatetime | None
    asset_code: str | None
    asset_name: str | None


class WholeMachineRobotListMeta(BaseModel):
    as_of_at: AwareDatetime
    offline_after_seconds: int
    truncated: bool


class WholeMachineRobotList(WholeMachineRobotListMeta):
    items: list[WholeMachineRobotView]


class WholeMachineRobotOverviewList(WholeMachineRobotListMeta):
    items: list[WholeMachineRobotOverviewView]
