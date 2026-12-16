"""Import the selected RP module from a complete RP1 deploy configuration, offline."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from scripts.rp1_limb_common import (
    canonical_limb,
    limb_joint_names,
    load_yaml_config,
    rp_model_index,
)


class MissingDeployGains(ValueError):
    """A deploy generation that keeps both gain arrays in the selected policy."""


def _vector(source, key, size, *, integer=False):
    values = source.get(key)
    if not isinstance(values, list) or len(values) != size:
        raise ValueError(f"{key} 必须有 {size} 项")
    if integer and any(type(v) is not int for v in values):
        raise ValueError(f"{key} 必须是整数数组")
    return values


def _numbers(source, key, size):
    values = _vector(source, key, size)
    for value in values:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"{key} 必须是有限数值")
    return values


def _motor_gains(robot, order, policy):
    size = len(order)
    # Legacy robot_interface.cpp reads robot.kp/kd by motor index. Current
    # roboparty_inference reads joint_kp/kd from the policy in URDF order.
    if "kp" in robot or "kd" in robot:
        if policy is not None:
            raise ValueError("robot.yaml 已包含增益字段，请勿同时使用策略增益")
        if not {"kp", "kd"}.issubset(robot):
            raise ValueError("请同时提供 robot.kp 与 robot.kd，不允许拼接两个来源")
        kp = _numbers(robot, "kp", size)
        kd = _numbers(robot, "kd", size)
    else:
        if policy is None:
            raise MissingDeployGains(
                "robot.yaml 未提供 robot.kp/kd，请选择同版本、同机型并含 Kp/Kd 的策略 YAML"
            )
        node = policy.get("inference_node") if isinstance(policy, dict) else None
        params = node.get("ros__parameters") if isinstance(node, dict) else None
        if not isinstance(params, dict):
            raise ValueError("策略 YAML 缺少 inference_node.ros__parameters")
        if type(params.get("joint_num")) is not int or params["joint_num"] != size:
            raise ValueError(f"策略 joint_num 与 {size} 轴整机不匹配")
        indices = [order.index(i) for i in range(size)]
        kp, kd = (
            [values[i] for i in indices]
            for values in (_numbers(params, "kp", size), _numbers(params, "kd", size))
        )
    if any(not 0 < v <= 500 for v in kp) or any(not 0 <= v <= 100 for v in kd):
        raise ValueError("增益超出范围，需 0 < Kp ≤ 500 且 0 ≤ Kd ≤ 100")
    return kp, kd


def _bus_types(motors):
    raw = motors.get("motor_type")
    if isinstance(raw, str):
        raw = [raw] * 4
    if (
        not isinstance(raw, list)
        or len(raw) != 4
        or not all(isinstance(t, str) for t in raw)
    ):
        raise ValueError("整机 motor_type 必须是 RP 或四个总线类型")
    return [name.strip().upper() for name in raw]


def _layout(motors, robot):
    counts = _vector(motors, "motor_num", 4, integer=True)
    if counts not in ([7, 7, 5, 5], [7, 7, 7, 7]) or robot.get("type") not in (
        "rp1",
        "rp1.3",
    ):
        raise ValueError("仅支持已核实的 RP1 24 轴或 28 轴整机布局")
    total = sum(counts)
    order = _vector(robot, "urdf2motor", total, integer=True)
    if order != [0, 1, 2, 3, 4, 5, 7, 8, 9, 10, 11, 12, 13, 6, *range(14, total)]:
        raise ValueError("robot.urdf2motor 与已核实的 RP1 电机顺序不一致")
    if _vector(robot, "close_chain_motor_idx", 4, integer=True) != [4, 5, 11, 12]:
        raise ValueError("robot.close_chain_motor_idx 与 RP1 脚踝布局不一致")
    if motors.get("motor_interface") != ["can1", "can2", "can0", "can3"]:
        raise ValueError("未识别的整机总线顺序，请核对左右腿、左右臂映射")
    types = _bus_types(motors)
    modes = _vector(motors, "motor_interface_type", 4)
    ids = _vector(motors, "motor_id", total, integer=True)
    models = _vector(motors, "motor_model", total)
    bus_by_motor = []
    for bus, count in enumerate(counts):
        start = len(bus_by_motor)
        bus_by_motor.extend([bus] * count)
        if types[bus] != "RP":
            continue  # Other protocols' model numbers are never RP model numbers.
        if modes[bus] != "canfd":
            raise ValueError("RP 电机必须使用 CAN-FD")
        group = ids[start : start + count]
        if len(set(group)) != count or not all(1 <= i <= 7 for i in group):
            raise ValueError("每路 RP 电机 ID 必须在 1–7 内且不能重复")
        for value in models[start : start + count]:
            rp_model_index(value)
    return order, bus_by_motor, types


def extract_deploy_module(
    robot_dict: dict[str, Any],
    limb: str,
    policy_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a normal HMI module mapping. Never carry deploy interface names to the bench."""
    limb = canonical_limb(limb)
    motors, robot = robot_dict.get("motors"), robot_dict.get("robot")
    if not all(isinstance(section, dict) for section in (motors, robot)):
        raise ValueError("请提供完整的 robot.yaml，包含 motors 和 robot")
    if any(key in robot_dict for key in (*motors, "kp", "kd", "motor_sign")):
        raise ValueError("整机文件混入了顶层电机参数，请核对")
    if "lro_protocol_profiles" in motors or "motor_backend" in motors:
        raise ValueError("整机导入不接受附加协议或后端覆盖")
    order, buses, types = _layout(motors, robot)
    size = len(order)
    arm = "short_arm" if size == 24 else "arm"
    if (limb.endswith("_arm") and limb not in (f"left_{arm}", f"right_{arm}")) or (
        size == 28 and limb == "upper_body"
    ):
        raise ValueError(
            f"{size} 轴整机与所选模块不匹配，单臂请选择 {(size - 14) // 2} 自由度"
        )
    # rp1*.urdf / scripts/pace/data_collection.py: L leg, R leg, waist,
    # L arm, R arm. The 24-axis wrist_joint is wrist_roll on the HMI.
    names = (
        limb_joint_names("left_leg")
        + limb_joint_names("right_leg")
        + ["waist_roll_joint", "waist_yaw_joint"]
        + limb_joint_names(f"left_{arm}")
        + limb_joint_names(f"right_{arm}")
    )
    selected = [order[names.index(joint)] for joint in limb_joint_names(limb)]
    if any(types[buses[i]] != "RP" for i in selected):
        raise ValueError("所选模块包含非 RP 总线，不能将其他品牌型号索引当作 RP 型号")
    offsets = _numbers(motors, "motor_zero_offset", size)
    signs = _numbers(robot, "motor_sign", size)
    if any(v not in (-1, 1) for v in signs):
        raise ValueError("robot.motor_sign 必须是 ±1")
    kp, kd = _motor_gains(robot, order, policy_dict)

    # Keep station groups, including separate waist groups on shared leg buses.
    counts = {
        "waist_hip": [1, 1, 1, 1],
        "biped_waist": [6, 6, 1, 1],
        "upper_body": [1, 1, 5, 5],
    }.get(limb, [len(selected)])
    channels: dict[int, str] = {}
    interfaces = []
    start = 0
    for count in counts:
        bus = buses[selected[start]]
        if any(buses[i] != bus for i in selected[start : start + count]):
            raise ValueError("所选模块与台架总线分组不一致")
        interfaces.append(channels.setdefault(bus, f"can{len(channels)}"))
        start += count
    result = {
        "motor_interface": interfaces,
        "motor_interface_type": ["canfd"] * len(counts),
        "motor_num": counts,
        "motor_type": ["RP"] * len(counts),
        "motor_id": [motors["motor_id"][i] for i in selected],
        "motor_model": [rp_model_index(motors["motor_model"][i]) for i in selected],
        "master_id_offset": 0,  # Shared deploy DM offset is not used by the RP driver.
        "motor_zero_offset": [offsets[i] for i in selected],
        "motor_sign": [signs[i] for i in selected],
        "kp": [kp[i] for i in selected],
        "kd": [kd[i] for i in selected],
    }
    if limb.endswith("_leg") or limb == "biped_waist":
        result["close_chain_motor_idx"] = (
            [3, 4] if limb.endswith("_short_leg") else [4, 5]
        )
    return result


def load_deploy_module(
    limb: str, robot_path: str | Path, policy_path: str | Path | None = None
):
    """Read only the files explicitly chosen by the operator; never guess a sibling policy."""
    return extract_deploy_module(
        load_yaml_config(robot_path),
        limb,
        load_yaml_config(policy_path) if policy_path is not None else None,
    )
