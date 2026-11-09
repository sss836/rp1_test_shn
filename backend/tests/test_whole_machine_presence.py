from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.schemas.whole_machine_presence import WholeMachineHeartbeat


@pytest.mark.parametrize("robot", [
    {"robot_id": " "}, {"robot_id": "ro\x00bot"}, {"online": "true"},
    {"serial_number": "x" * 256}, {"model": "\x7f"}, {"execution_id": "invented"},
    {"run": {"name": "Manual", "started_at": 1720000000}},
    {"run": {"name": "Manual", "started_at": "2026-11-10T10:00:00"}},
    {"run": {"name": "Manual", "started_at": "2026-11-10T10:00:00Z", "case_code": "<fake>"}},
])
def test_heartbeat_accepts_only_bounded_typed_display_fields(robot):
    with pytest.raises(ValidationError):
        WholeMachineHeartbeat.model_validate({"station_name": "QA", "robots": [{"robot_id": "robot-a", "online": True, **robot}]})


def test_batch_rejects_duplicate_trimmed_ids_and_oversized_snapshot():
    for robots in ([{"robot_id": name, "online": True} for name in ("robot-a", " robot-a ")],
                   [{"robot_id": f"robot-{index}", "online": True} for index in range(33)]):
        with pytest.raises(ValidationError):
            WholeMachineHeartbeat.model_validate({"station_name": "QA", "robots": robots})


def test_reported_run_can_be_unplanned_and_keeps_its_offset():
    payload = WholeMachineHeartbeat.model_validate({"station_name": " QA ", "robots": [
        {"robot_id": "robot-a", "online": True, "run": {"name": "Stand test", "started_at": "2026-11-10T10:00:00+08:00"}}
    ]})
    assert payload.station_name == "QA" and payload.robots[0].asset_id is None
    assert payload.robots[0].run.case_code is None
    assert payload.robots[0].run.started_at.astimezone(timezone.utc) == datetime(2026, 11, 10, 2, tzinfo=timezone.utc)
