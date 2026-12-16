"""Offline RP1 deploy fixtures, with deliberately different values at every motor."""

from copy import deepcopy

import pytest
import yaml

from factory_hmi.core.config import (
    build_station_config,
    load_station_config,
    preview_station_config,
)
from factory_hmi.core.deploy_config import (
    MissingDeployGains,
    extract_deploy_module,
    load_deploy_module,
)


def deploy(size=24):
    arm = (size - 14) // 2
    return {
        "motors": {
            "motor_id": [2, 3, 4, 5, 6, 7, 1] * 2 + list(range(1, arm + 1)) * 2,
            "motor_num": [7, 7, arm, arm],
            "motor_interface": ["can1", "can2", "can0", "can3"],
            "motor_interface_type": ["canfd"] * 4,
            "motor_type": "RP",
            "master_id_offset": 16,
            "motor_model": [i % 3 for i in range(size)],
            "motor_zero_offset": [i / 100 for i in range(size)],
        },
        "robot": {
            "type": "rp1.3",
            "kp": [50 + i for i in range(size)],
            "kd": [1 + i for i in range(size)],
            "motor_sign": [(-1) ** i for i in range(size)],
            "urdf2motor": [
                0,
                1,
                2,
                3,
                4,
                5,
                7,
                8,
                9,
                10,
                11,
                12,
                13,
                6,
                *range(14, size),
            ],
            "close_chain_motor_idx": [4, 5, 11, 12],
        },
    }


@pytest.mark.parametrize(
    "size,limb,indices",
    [
        (24, "left_leg", range(6)),
        (28, "right_leg", range(7, 13)),
        (28, "right_short_leg", range(8, 13)),
        (24, "left_short_leg", range(1, 6)),
        (24, "waist_hip", [13, 6, 7, 0]),
        (28, "biped_waist", [*range(7, 13), *range(6), 13, 6]),
        (24, "upper_body", [13, 6, *range(14, 24)]),
        (24, "left_short_arm", range(14, 19)),
        (24, "right_short_arm", range(19, 24)),
        (28, "left_arm", range(14, 21)),
        (28, "right_arm", range(21, 28)),
    ],
)
def test_bench_order_and_gain_identity(size, limb, indices):
    source = deploy(size)
    saved = deepcopy(source)
    station = build_station_config(source, limb)
    assert source == saved
    assert len(station.entries) == len(indices)
    for entry, i in zip(station.entries, indices):
        assert entry.motor_type == "RP"
        assert entry.motor_id == source["motors"]["motor_id"][i]
        assert entry.motor_model == i % 3
        assert entry.master_id_offset == 0
        assert entry.sign == (-1) ** i
        assert entry.zero_offset == i / 100
        assert entry.kp == 50 + i and entry.kd == 1 + i
    if limb in ("waist_hip", "biped_waist"):
        assert station.raw["motor_interface"] == ["can0", "can1", "can0", "can1"]
    if limb.endswith("_leg"):
        assert station.raw["close_chain_motor_idx"] == (
            [3, 4] if "short" in limb else [4, 5]
        )


def test_right_arm_mixed_fleet_preview_and_application(tmp_path):
    source = deploy(28)
    source["motors"]["motor_type"] = ["LRO", "LRO", "LRO", "RP"]
    source["motors"]["motor_model"][0] = 3
    source["motors"]["motor_model"][21] = "RP_10062"
    path = tmp_path / "robot.yaml"
    path.write_text(yaml.safe_dump(source))
    with pytest.raises(ValueError, match="非 RP"):
        preview_station_config("left_arm", path)
    result = preview_station_config("right_arm", path)
    assert result["motors"][0]["motor_model"] == 2
    assert result["bus_groups"][0]["default_interface"] == "can0"
    station = load_station_config(
        "right_arm", path, bus_bindings=[{"interface": "can5", "mode": "canfd"}]
    )
    assert {e.interface for e in station.entries} == {"can5"}


def test_policy_is_explicit_and_uses_urdf_order(tmp_path):
    doc = deploy()
    robot = doc["robot"]
    robot["type"] = "rp1"
    params = {"joint_num": 24, "kp": robot.pop("kp"), "kd": robot.pop("kd")}
    policy = {"inference_node": {"ros__parameters": params}}
    path = tmp_path / "robot.yaml"
    cfg = tmp_path / "default.yaml"
    path.write_text(yaml.safe_dump(doc))
    cfg.write_text(yaml.safe_dump(policy))
    with pytest.raises(MissingDeployGains):
        load_station_config("waist_hip", path)
    result = load_deploy_module("waist_hip", path, cfg)
    assert result["kp"] == [62, 63, 56, 50]
    assert result["kd"] == [13, 14, 7, 1]
    params["joint_num"] = 28
    with pytest.raises(ValueError, match="joint_num"):
        extract_deploy_module(doc, "waist_hip", policy)


@pytest.mark.parametrize(
    "field,value",
    [
        ("kp", [False] * 24),
        ("kd", [float("inf")] * 24),
        ("motor_sign", [1] * 23 + [0]),
        ("urdf2motor", list(range(24))),
        ("close_chain_motor_idx", [4, 5, 12, 11]),
        ("motor_num", [6, 8, 5, 5]),
        ("motor_type", ["RP", "RP"]),
        ("motor_model", [3] * 24),
        ("motor_id", [1] * 24),
        ("motor_interface_type", ["can"] * 4),
        ("motor_interface", ["can1", "can2", "can3", "can0"]),
    ],
)
def test_ambiguous_or_unusable_layout_rejected(field, value):
    doc = deploy()
    doc["robot" if field in doc["robot"] else "motors"][field] = value
    with pytest.raises(ValueError):
        build_station_config(doc, "waist_hip")


def test_no_partial_arms_or_gain_mix():
    doc = deploy(28)
    for limb in ("upper_body", "right_short_arm"):
        with pytest.raises(ValueError, match="不匹配"):
            extract_deploy_module(doc, limb)
    del doc["robot"]["kd"]
    with pytest.raises(ValueError, match="同时提供"):
        extract_deploy_module(doc, "left_arm")
