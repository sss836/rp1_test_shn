"""A single isolated CAN-FD bench, deliberately outside the limb catalogue."""

from __future__ import annotations

import math
import re
from typing import Any

from factory_hmi.models import SafetyLimits, StationConfig
from scripts.rp1_limb_common import limb_motor_entries

CHAIN_LIMB = "motor_chain"
CHAIN_IDS = tuple(range(1, 8))
CHAIN_MAX_ANGLE_DEG = 180.0
CHAIN_MIN_SPEED_DEG_S = 0.1
CHAIN_MAX_SPEED_DEG_S = 30.0
CHAIN_GAIN_LIMITS = {"kp": (1.0, 100.0), "kd": (0.1, 10.0)}
CHAIN_MAX_OFFSET_RAD = 3.14
_MODEL_COUNTS = {"LRO": 4, "RP": 3}


def _validate_binding(binding):
    if (
        not isinstance(binding, dict)
        or type(binding.get("index")) is not int
        or binding["index"] != 0
    ):
        raise ValueError("独立电机只允许一条 CAN-FD 总线，索引必须为 0")
    name = binding.get("interface")
    if not isinstance(name, str) or not re.fullmatch(r"can[0-9]{1,12}", name):
        raise ValueError("独立电机的 CAN 接口名无效")
    if binding.get("mode") != "canfd":
        raise ValueError("独立电机仅支持 CAN-FD")
    for key, rates in (
        ("bitrate", (125_000, 250_000, 500_000, 1_000_000)),
        ("dbitrate", (1_000_000, 2_000_000, 4_000_000, 5_000_000)),
    ):
        if type(binding.get(key)) is not int or binding[key] not in rates:
            raise ValueError(f"独立电机 CAN-FD {key} 无效")


def _read_number(row, field, minimum, maximum):
    value = row.get(field)
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(
            f"ID {row['motor_id']} 的 {field} 必须在 {minimum:g} 至 {maximum:g} 之间"
        )
    return float(value)


def _check_ids(ids):
    if any(type(i) is not int or i not in CHAIN_IDS for i in ids) or len(
        set(ids)
    ) != len(ids):
        raise ValueError("电机 ID 必须是 1～7 内不重复的整数")


def build_chain_config(
    binding: dict,
    motor_type: str,
    rows: list[dict],
    *,
    scan_only: bool = False,
    simulated_ids=None,
) -> StationConfig:
    """Create probes or a validated active group; never infer a model from a CAN ID."""
    _validate_binding(binding)
    if not isinstance(motor_type, str) or motor_type not in _MODEL_COUNTS:
        raise ValueError("请为该电机链明确选择 LRO 或 RP 协议")
    if type(scan_only) is not bool:
        raise ValueError("scan_only 必须为布尔值")
    if (
        not isinstance(rows, list)
        or len(rows) > 7
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise ValueError("独立电机配置必须为最多 7 行的列表")
    if not scan_only and not rows:
        raise ValueError("至少选择 1 台电机")
    selected_ids = [row.get("motor_id") for row in rows]
    _check_ids(selected_ids)
    if selected_ids != sorted(selected_ids):
        raise ValueError("请按电机 ID 升序提交，避免目标与反馈顺序错位")
    by_id = {row["motor_id"]: row for row in rows}
    ids = list(CHAIN_IDS) if scan_only else selected_ids
    if simulated_ids is None:
        simulated_ids = list(ids)
    if not isinstance(simulated_ids, (list, tuple)) or len(simulated_ids) > 7:
        raise ValueError("模拟电机 ID 必须为最多 7 项的列表")
    _check_ids(simulated_ids)

    models, offsets, signs, kp, kd = [], [], [], [], []
    for motor_id in ids:
        row = by_id.get(motor_id, {})
        if row.get("motor_type", motor_type) != motor_type:
            raise ValueError("同一电机链不允许混用协议")
        if (
            row.get("master_id_offset", 0) != 0
            or row.get("motor_backend", "socketcan") != "socketcan"
        ):
            raise ValueError("独立电机链不支持后端或主机 ID 偏移覆盖")
        # The SDK needs a model to construct a read-only receiver. Model zero
        # is a probe placeholder, not an observation or a control default.
        model = row.get("motor_model", 0 if scan_only else None)
        if type(model) is not int or not 0 <= model < _MODEL_COUNTS[motor_type]:
            raise ValueError(f"ID {motor_id} 的 {motor_type} 电机型号索引无效")
        models.append(model)
        if scan_only:
            offsets.append(0.0)
            signs.append(1.0)
            kp.append(0.0)
            kd.append(0.0)
            continue
        sign = _read_number(row, "sign", -1, 1)
        if sign not in (-1, 1):
            raise ValueError(f"ID {motor_id} 的方向必须是 +1 或 -1")
        offsets.append(
            _read_number(
                row, "zero_offset", -CHAIN_MAX_OFFSET_RAD, CHAIN_MAX_OFFSET_RAD
            )
        )
        signs.append(sign)
        kp.append(_read_number(row, "kp", *CHAIN_GAIN_LIMITS["kp"]))
        kd.append(_read_number(row, "kd", *CHAIN_GAIN_LIMITS["kd"]))

    angle = math.radians(CHAIN_MAX_ANGLE_DEG)
    safety = {
        "joint_min_rad": -angle,
        "joint_max_rad": angle,
        "motor_min_rad": -angle,
        "motor_max_rad": angle,
        "max_velocity_rad_s": math.radians(CHAIN_MAX_SPEED_DEG_S),
    }
    raw: dict[str, Any] = {
        "chain_scan_only": scan_only,
        "chain_simulated_ids": sorted(simulated_ids),
        "motor_interface": [binding["interface"]],
        "motor_interface_type": ["canfd"],
        "motor_type": [motor_type],
        "motor_num": [len(ids)],
        "motor_id": ids,
        "motor_model": models,
        "master_id_offset": 0,
        "motor_zero_offset": offsets,
        "kp": kp,
        "kd": kd,
        "motor_sign": signs,
        "factory_hmi": {
            "can": {
                "fd": True,
                "brs": True,
                "bitrate": binding["bitrate"],
                "dbitrate": binding["dbitrate"],
            },
            "safety": safety,
        },
    }
    return StationConfig(
        limb=CHAIN_LIMB,
        entries=tuple(limb_motor_entries(raw, CHAIN_LIMB)),
        raw=raw,
        safety_limits=SafetyLimits.from_config(raw),
    )
