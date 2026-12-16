"""Motor family changes on a shared pair of CAN buses. No device access."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from factory_hmi.core.config import build_station_config, preview_station_config

LIMB = "waist_hip"
TEMPLATE = Path(__file__).resolve().parents[1] / "scripts/config/waist_hip_motors.yaml"


@pytest.fixture
def layout():
    # Two independent physical interfaces, each split into two logical groups.
    return yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))


def row(index, vendor="RP"):
    return {
        "index": index,
        "motor_type": vendor,
        "motor_id": 1 + index // 2,
        "motor_model": "RP_8462" if vendor == "RP" else 3,
        "zero_offset": 0.125,
        "kp": 18.0,
        "kd": 0.5,
        "sign": -1.0,
    }


def apply(layout, *rows):
    return build_station_config(layout, LIMB, motor_overrides=rows)


def preview(layout, tmp_path):
    path = tmp_path / "station.yaml"
    path.write_text(yaml.safe_dump(layout), encoding="utf-8")
    return preview_station_config(LIMB, path)


def test_switch_one_physical_bus_leaves_second_and_source_untouched(layout, tmp_path):
    original = deepcopy(layout)
    assert "rp_incompatibilities" not in preview(layout, tmp_path)
    with pytest.raises(ValueError, match="独占"):
        apply(layout, row(0))
    station = apply(layout, row(2), row(0))
    assert [e.motor_type for e in station.entries] == ["RP", "LRO", "RP", "LRO"]
    assert [e.motor_model for e in station.entries] == [1, 3, 1, 3]
    first = station.entries[0]
    assert (first.kp, first.kd, first.zero_offset, first.sign) == (18, 0.5, 0.125, -1)
    assert station.raw == layout == original


@pytest.mark.parametrize("field", ["motor_model", "zero_offset", "kp", "kd", "sign"])
@pytest.mark.parametrize("target", ["RP", "LRO"])
def test_switch_requires_new_parameters_in_both_directions(layout, field, target):
    if target == "LRO":
        layout.update(motor_type="RP", motor_model=[2] * 4)
    first = row(0, target)
    del first[field]
    with pytest.raises(ValueError, match=field):
        apply(layout, first, row(2, target))
    first[field] = None
    with pytest.raises(ValueError, match=field):
        apply(layout, first, row(2, target))


@pytest.mark.parametrize(
    "bad",
    [
        {"zero_offset": float("nan")},
        {"kp": float("inf")},
        {"kd": -1},
        {"sign": 0},
        {"sign": 2},
        {"sign": True},
        {"motor_model": 4},
        {"motor_model": 1.5},
    ],
)
def test_rp_to_lro_does_not_relax_numeric_checks(layout, bad):
    layout.update(motor_type=["RP"], motor_model=[2] * 4)
    with pytest.raises(ValueError):
        apply(layout, {**row(0, "LRO"), **bad}, row(2, "LRO"))
    assert apply(layout, row(0, "LRO"), row(2, "LRO")).entries[0].motor_model == 3


@pytest.mark.parametrize(
    ("attrs", "affected", "reason"),
    [
        (
            {"motor_backend": ["socketcan", "socketcan", "zlg", "socketcan"]},
            {2},
            "SocketCAN",
        ),
        ({"master_id_offset": 16}, {0, 1, 2, 3}, "master_id_offset"),
        ({"master_id_offset": 0.5}, {0, 1, 2, 3}, "master_id_offset"),
        ({"lro_protocol_profiles": [None, None, "legacy", None]}, {2}, "雷赛协议"),
        (
            {
                "lro_protocol_profiles": [
                    None,
                    None,
                    {
                        "profile": "v1.03",
                        "raw_firmware": "109",
                        "numeric_software": "0.1.9",
                        "hardware": "1.0.0",
                        "protocol": "1.0.3.0",
                        "verification_evidence": "fixture",
                    },
                    None,
                ]
            },
            {2},
            "雷赛协议",
        ),
    ],
)
def test_preview_identifies_only_conflicting_rows_and_apply_also_rejects(
    layout, tmp_path, attrs, affected, reason
):
    layout.update(attrs)
    data = preview(layout, tmp_path)
    problems = data["rp_incompatibilities"]
    assert set(problems) == {str(index) for index in affected}
    assert all(reason in message for message in problems.values())
    with pytest.raises(ValueError, match=problems["2"]):
        apply(layout, row(2), row(0))
    assert apply(layout, {"index": 2, "kp": 22.0}).entries[2].kp == 22.0


def test_partial_edits_keep_existing_non_rp_and_same_family_behavior(layout):
    lro = apply(layout, {"index": 0, "motor_id": 77})
    assert lro.entries[0].motor_id == 77 and lro.entries[0].motor_model == 3
    layout.update(motor_type="RP", motor_model=[2] * 4)
    rp = apply(layout, {"index": 0, "motor_model": "RP_6562"})
    assert rp.entries[0].motor_model == 0 and rp.entries[0].kp == layout["kp"][0]
