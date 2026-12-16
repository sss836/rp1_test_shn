#!/usr/bin/env python3
"""Shared helpers for RP1 single-limb motor and simulation tests."""

from __future__ import annotations

import glob
import math
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import yaml

try:
    from scripts.rp1_close_chain import ankle_motor_to_joint, leg_joint_to_motor
except ModuleNotFoundError:
    # Keep direct ``python scripts/<tool>.py`` execution compatible.
    from rp1_close_chain import ankle_motor_to_joint, leg_joint_to_motor


SCRIPT_ROOT = Path(__file__).resolve().parent
PACKAGE_ROOT = SCRIPT_ROOT.parent
MOTORS_ROOT = PACKAGE_ROOT / "motors"
DESCRIPTION_ROOT = PACKAGE_ROOT / "rp1_description"
CONFIG_ROOT = SCRIPT_ROOT / "config"
DEFAULT_CONFIG = CONFIG_ROOT / "limb_motors.yaml"
DEFAULT_ZERO_CONFIG = CONFIG_ROOT / "set_zero.yaml"
DEFAULT_SCENE_XML = DESCRIPTION_ROOT / "mjcf" / "rp1_flat.xml"
BATCH_MIT_INTERFACE_TYPES = {"canfd", "ethercanfd"}
BATCH_MIT_MOTOR_TYPES = {"EVO", "LRO", "XYN", "RP"}
_FLOAT32_MAX = float(np.finfo(np.float32).max)

# roboparty_motors a5c930a, src/drivers/rp. Model indices are not LRO indices.
RP_MODELS = ("RP_6562", "RP_8462", "RP_10062")
RP_MAX_SPEED = (20.94395, 16.23156, 13.6135679)
RP_MAX_TORQUE = (34., 42., 140.)
RP_SLOTS = 7


def rp_model_index(value: Any) -> int:
    if isinstance(value, str):
        name = value.strip().upper()
        if name in RP_MODELS:
            return RP_MODELS.index(name)
        if name in ("0", "1", "2"):
            return int(name)
    if type(value) is int and 0 <= value < len(RP_MODELS):
        return value
    raise ValueError(f"RP 型号 {value!r} 无效，请选 0 / RP_6562、1 / RP_8462 或 2 / RP_10062")


def validate_rp_buses(entries) -> None:
    """RP broadcasts all slots at once. Never mix encoders on a physical bus."""
    rp_buses = {e.interface for e in entries if e.motor_type.upper() == "RP"}
    if not rp_buses:
        return
    slots = set()
    buses = {}
    for entry in entries:
        if entry.interface not in rp_buses:
            continue
        key = (entry.backend, entry.interface_type, entry.motor_type)
        if entry.motor_type != "RP" or buses.setdefault(entry.interface, key) != key:
            raise ValueError(f"{entry.interface} 上 RP 必须独占同一 CAN-FD 总线，不能混用协议")
        slot = (entry.interface, entry.motor_id)
        if slot in slots:
            raise ValueError(f"{entry.interface} 上 RP 电机 ID {entry.motor_id} 重复")
        slots.add(slot)


def validate_rp_command(entry, position, velocity, kp, kd, torque):
    # Reject commands before the first bus write; silent SDK clipping changes the trajectory.
    model = entry.motor_model
    if (abs(position - entry.zero_offset) > 6.283185 or
            abs(velocity) > RP_MAX_SPEED[model] or abs(torque) > RP_MAX_TORQUE[model] or
            not 0 <= kp <= 500 or not 0 <= kd <= 100):
        raise ValueError(f"{entry.interface}#{entry.motor_id} {RP_MODELS[model]} 指令超出协议范围")


LIMB_JOINT_NAMES = {
    "right_leg": [
        "right_hip_pitch_joint",
        "right_hip_roll_joint",
        "right_hip_yaw_joint",
        "right_knee_joint",
        "right_ankle_pitch_joint",
        "right_ankle_roll_joint",
    ],
    "left_leg": [
        "left_hip_pitch_joint",
        "left_hip_roll_joint",
        "left_hip_yaw_joint",
        "left_knee_joint",
        "left_ankle_pitch_joint",
        "left_ankle_roll_joint",
    ],
    # 5-DoF legs without hip_pitch (motor id 2 is reserved for waist_hip).
    "right_short_leg": [
        "right_hip_roll_joint",
        "right_hip_yaw_joint",
        "right_knee_joint",
        "right_ankle_pitch_joint",
        "right_ankle_roll_joint",
    ],
    "left_short_leg": [
        "left_hip_roll_joint",
        "left_hip_yaw_joint",
        "left_knee_joint",
        "left_ankle_pitch_joint",
        "left_ankle_roll_joint",
    ],
    # Waist (id 1 x2) + left/right hip_pitch (id 2 x2).
    "waist_hip": [
        "waist_roll_joint",
        "waist_yaw_joint",
        "right_hip_pitch_joint",
        "left_hip_pitch_joint",
    ],
    "left_arm": [
        "left_shoulder_pitch_joint",
        "left_shoulder_roll_joint",
        "left_shoulder_yaw_joint",
        "left_elbow_joint",
        "left_wrist_roll_joint",
        "left_wrist_yaw_joint",
        "left_wrist_pitch_joint",
    ],
    "right_arm": [
        "right_shoulder_pitch_joint",
        "right_shoulder_roll_joint",
        "right_shoulder_yaw_joint",
        "right_elbow_joint",
        "right_wrist_roll_joint",
        "right_wrist_yaw_joint",
        "right_wrist_pitch_joint",
    ],
    "right_short_arm": [
        "right_shoulder_pitch_joint",
        "right_shoulder_roll_joint",
        "right_shoulder_yaw_joint",
        "right_elbow_joint",
        "right_wrist_roll_joint",
    ],
    "left_short_arm": [
        "left_shoulder_pitch_joint",
        "left_shoulder_roll_joint",
        "left_shoulder_yaw_joint",
        "left_elbow_joint",
        "left_wrist_roll_joint",
    ],
    "upper_body": [
        "waist_roll_joint",
        "waist_yaw_joint",
        "left_shoulder_pitch_joint",
        "left_shoulder_roll_joint",
        "left_shoulder_yaw_joint",
        "left_elbow_joint",
        "left_wrist_roll_joint",
        "right_shoulder_pitch_joint",
        "right_shoulder_roll_joint",
        "right_shoulder_yaw_joint",
        "right_elbow_joint",
        "right_wrist_roll_joint",
    ],
    # right_leg(6) + left_leg(6) + waist_roll + waist_yaw
    "biped_waist": [
        "right_hip_pitch_joint",
        "right_hip_roll_joint",
        "right_hip_yaw_joint",
        "right_knee_joint",
        "right_ankle_pitch_joint",
        "right_ankle_roll_joint",
        "left_hip_pitch_joint",
        "left_hip_roll_joint",
        "left_hip_yaw_joint",
        "left_knee_joint",
        "left_ankle_pitch_joint",
        "left_ankle_roll_joint",
        "waist_roll_joint",
        "waist_yaw_joint",
    ],
}


@dataclass(frozen=True)
class LroProtocolExpectation:
    """Station-approved identity read back from the configured node."""

    profile: str
    raw_firmware: str
    numeric_software: str
    hardware: str
    protocol: str
    verification_evidence: str

    def __post_init__(self) -> None:
        v103_labels = {"109", "5.0.0.109", "V5.0.0.109"}
        if self.profile not in {"legacy", "v1.03"}:
            raise ValueError("LRO profile must be legacy or v1.03")
        if not isinstance(self.raw_firmware, str) or not 1 <= len(self.raw_firmware) <= 18 or not (
            self.raw_firmware.isascii() and self.raw_firmware.isprintable() and self.raw_firmware == self.raw_firmware.strip()
        ):
            raise ValueError("LRO profile requires an exact firmware response string")
        if self.profile == "v1.03" and self.raw_firmware not in v103_labels:
            raise ValueError("LRO V1.03 requires the exact verified 109 firmware label")
        if self.profile == "legacy" and self.raw_firmware in v103_labels:
            raise ValueError("LRO legacy profile cannot use a 109 firmware label")
        for name, count in (("numeric_software", 3), ("hardware", 3), ("protocol", 4)):
            version = getattr(self, name)
            parts = version.split(".") if isinstance(version, str) else []
            if len(parts) != count or not all(
                p.isascii() and p.isdecimal() and len(p) <= 3
                and int(p) <= 255 and str(int(p)) == p for p in parts
            ):
                raise ValueError(f"LRO profile requires exact numeric {name} bytes as a version string")
        if not isinstance(self.verification_evidence, str) or not self.verification_evidence.strip():
            raise ValueError("LRO profile requires station verification evidence")


@dataclass(frozen=True)
class MotorEntry:
    index: int
    motor_id: int
    interface_type: str
    interface: str
    motor_type: str
    motor_model: int
    master_id_offset: int
    zero_offset: float
    kp: float
    kd: float
    sign: float
    joint_name: str
    backend: str = "socketcan"
    lro_protocol: LroProtocolExpectation | None = None

    def __post_init__(self) -> None:
        if self.motor_type.upper() == "RP":
            if self.motor_type != "RP" or self.interface_type not in BATCH_MIT_INTERFACE_TYPES or self.backend != "socketcan":
                raise ValueError("RP 电机仅支持 SocketCAN 的 CAN-FD 接口")
            if type(self.motor_id) is not int or not 1 <= self.motor_id <= RP_SLOTS:
                raise ValueError("RP 电机 ID 必须为 1–7")
            if type(self.motor_model) is not int or not 0 <= self.motor_model < len(RP_MODELS):
                raise ValueError("RP 型号索引必须为 0、1 或 2")
            if not self.interface or self.interface != self.interface.strip() or "\x00" in self.interface:
                raise ValueError("RP 总线名称不能为空或含首尾空格、空字符")
            if type(self.master_id_offset) is not int or self.master_id_offset != 0 or self.lro_protocol is not None:
                raise ValueError("RP 不使用雷赛协议配置，master_id_offset 应为 0")
            if (not math.isfinite(self.zero_offset) or abs(self.zero_offset) > float(np.finfo(np.float32).max)
                    or self.sign not in (-1, 1)
                    or not 0 <= self.kp <= 500 or not 0 <= self.kd <= 100):
                raise ValueError("请检查 RP 零偏、方向和增益范围（Kp 0–500，Kd 0–100）")
        if self.lro_protocol is not None and (
            not isinstance(self.lro_protocol, LroProtocolExpectation)
            or self.motor_type.upper() != "LRO"
            or self.interface_type not in {"canfd", "ethercanfd"}
            or self.motor_model not in {0, 1, 2, 3}
        ):
            raise ValueError("LRO protocol configuration requires a supported LRO CAN FD node")

    @property
    def lro_protocol_profile(self) -> str | None:
        if self.lro_protocol is not None:
            return self.lro_protocol.profile
        return "legacy" if self.motor_type.upper() == "LRO" else None


@dataclass(frozen=True, kw_only=True)
class ChainMotorEntry(MotorEntry):
    """Keep bench addressing rules even with entries alone or dataclasses.replace()."""

    scan_only: bool


def add_motors_python_paths(root: Path = MOTORS_ROOT) -> None:
    """Make the bundled motors_py module importable."""

    candidates = [
        str(root / "build"),
        *glob.glob(str(root / "install" / "*" / "lib" / "python*" / "site-packages")),
        *glob.glob(str(root / "install" / "lib" / "python*" / "site-packages")),
        *glob.glob(str(root / "lib" / "python*" / "site-packages")),
        *glob.glob(str(root / "build" / "*")),
    ]
    for path in reversed(candidates):
        if Path(path).is_dir() and path not in sys.path:
            sys.path.insert(0, path)


def canonical_limb(name: str) -> str:
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    # lower_body is the hardware-facing alias of biped_waist (14-DoF).
    if key == "lower_body":
        key = "biped_waist"
    if key not in LIMB_JOINT_NAMES:
        valid = ", ".join(sorted([*LIMB_JOINT_NAMES, "lower_body"]))
        raise ValueError(f"unknown limb {name!r}; valid limbs: {valid}")
    return key


def limb_joint_names(limb: str) -> list[str]:
    return list(LIMB_JOINT_NAMES[canonical_limb(limb)])


def load_yaml_config(path: Path | str) -> dict[str, Any]:
    path = Path(path)
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def _require_list(config: dict[str, Any], key: str) -> list[Any]:
    value = config.get(key)
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list")
    return value


def _exact_list(config: dict[str, Any], key: str, size: int, cast):
    values = _require_list(config, key)
    if len(values) != size:
        raise ValueError(f"{key} must contain {size} values, got {len(values)}")
    return [cast(value) for value in values]


def _bus_values(config: dict[str, Any], key: str, bus_count: int, cast) -> list[Any]:
    values = _require_list(config, key)
    if len(values) == 1:
        values = values * bus_count
    if len(values) != bus_count:
        raise ValueError(f"{key} must contain 1 or {bus_count} values, got {len(values)}")
    return [cast(value) for value in values]


def close_chain_motor_indices(config: dict[str, Any], limb: str, motor_count: int) -> tuple[int, int]:
    limb = canonical_limb(limb)
    if not limb.endswith("_leg"):
        raise ValueError(f"close-chain mapping only applies to legs, got {limb!r}")

    values = config.get("close_chain_motor_idx", [4, 5])
    if not isinstance(values, list):
        raise ValueError("close_chain_motor_idx must be a list")
    if len(values) != 2:
        raise ValueError(f"close_chain_motor_idx must contain 2 values, got {len(values)}")

    indices: list[int] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("close_chain_motor_idx must contain integer indices")
        indices.append(value)

    if indices[0] == indices[1]:
        raise ValueError("close_chain_motor_idx values must be different")
    for index in indices:
        if index < 0 or index >= motor_count:
            raise ValueError(f"close_chain_motor_idx value {index} out of range for {motor_count} motors")
    return indices[0], indices[1]


def _configured_names(config: dict[str, Any], limb: str) -> list[str]:
    # The isolated bench has no URDF and is never a valid fixed-limb alias.
    if limb != "motor_chain":
        return limb_joint_names(limb)
    ids = _require_list(config, "motor_id")
    if (type(config.get("chain_scan_only")) is not bool
            or not 1 <= len(ids) <= 7
            or any(type(i) is not int or not 1 <= i <= 7 for i in ids)
            or ids != sorted(set(ids)) or config.get("motor_num") != [len(ids)]
            or config.get("motor_interface_type") != ["canfd"]
            or config.get("motor_type") not in (["RP"], ["LRO"])):
        raise ValueError("独立电机链必须使用单一 CAN-FD 协议及 1～7 内不重复、升序的 ID")
    return [f"motor_{i}" for i in ids]


def limb_motor_entries(config: dict[str, Any], limb: str) -> list[MotorEntry]:
    joint_names = _configured_names(config, limb)
    entry_class = ChainMotorEntry if limb == "motor_chain" else MotorEntry
    chain_options = {"scan_only": config["chain_scan_only"]} if limb == "motor_chain" else {}
    motor_nums = _exact_list(config, "motor_num", len(_require_list(config, "motor_interface")), int)
    motor_count = sum(motor_nums)
    if motor_count != len(joint_names):
        raise ValueError(f"{limb} config must contain {len(joint_names)} motors, got {motor_count}")

    bus_count = len(motor_nums)
    motor_ids = _exact_list(config, "motor_id", motor_count, int)
    interfaces = _exact_list(config, "motor_interface", bus_count, str)
    if isinstance(config.get("motor_interface_type"), str):
        config = dict(config, motor_interface_type=[config["motor_interface_type"]])
    interface_types = _bus_values(config, "motor_interface_type", bus_count, lambda value: str(value).lower())
    if isinstance(config.get("motor_type"), str):
        config = dict(config, motor_type=[config["motor_type"]])
    motor_types = _bus_values(config, "motor_type", bus_count, lambda value: str(value).strip().upper())
    if "RP" in motor_types and any(type(n) is not int or n <= 0 for n in config["motor_num"]):
        raise ValueError("含 RP 的配置要求每组 motor_num 为正整数")
    if "motor_backend" in config:
        raw_backends = config["motor_backend"]
        if isinstance(raw_backends, str):
            backend_config = dict(config)
            backend_config["motor_backend"] = [raw_backends]
        else:
            backend_config = config
        backends = _bus_values(
            backend_config,
            "motor_backend",
            bus_count,
            lambda value: str(value).lower(),
        )
    else:
        backends = ["socketcan"] * bus_count
    motor_models = _exact_list(config, "motor_model", motor_count, lambda value: value)
    zero_offsets = _exact_list(config, "motor_zero_offset", motor_count, float)
    kp = _exact_list(config, "kp", motor_count, float)
    kd = _exact_list(config, "kd", motor_count, float)
    signs = _exact_list(config, "motor_sign", motor_count, float)
    master_id_offset = int(config.get("master_id_offset", 0))
    protocols = config.get("lro_protocol_profiles", [None] * motor_count)
    if not isinstance(protocols, list) or len(protocols) != motor_count:
        raise ValueError(f"lro_protocol_profiles must contain {motor_count} node entries")
    expectations = []
    for index, item in enumerate(protocols):
        if item is None or item == "legacy":
            expectations.append(None)
            continue
        if not isinstance(item, dict):
            raise ValueError(f"lro_protocol_profiles[{index}] requires a verified mapping")
        try:
            expectations.append(LroProtocolExpectation(**item))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"lro_protocol_profiles[{index}]: {exc}") from exc

    entries: list[MotorEntry] = []
    offset = 0
    for bus_index, count in enumerate(motor_nums):
        for local_index in range(count):
            motor_index = offset + local_index
            model = motor_models[motor_index]
            if motor_types[bus_index] == "RP":
                if type(config["motor_id"][motor_index]) is not int:
                    raise ValueError("RP 电机 ID 需要 1–7 的整数")
                if type(config.get("master_id_offset", 0)) is not int or master_id_offset != 0:
                    raise ValueError("RP 电机不使用 master_id_offset，必须设为 0")
                model = rp_model_index(model)
            entries.append(
                entry_class(
                    index=motor_index,
                    motor_id=motor_ids[motor_index],
                    interface_type=interface_types[bus_index],
                    interface=interfaces[bus_index],
                    motor_type=motor_types[bus_index],
                    motor_model=int(model),
                    master_id_offset=master_id_offset,
                    zero_offset=zero_offsets[motor_index],
                    kp=kp[motor_index],
                    kd=kd[motor_index],
                    sign=signs[motor_index],
                    joint_name=joint_names[motor_index],
                    backend=backends[bus_index],
                    lro_protocol=expectations[motor_index],
                    **chain_options,
                )
            )
        offset += count
    validate_rp_buses(entries)
    return entries


def limb_motor_slot_names(config: dict[str, Any], limb: str, motor_count: int | None = None) -> list[str]:
    entries = limb_motor_entries(config, limb)
    if motor_count is not None and motor_count != len(entries):
        raise ValueError(f"{limb} expected {len(entries)} motor slots, got {motor_count}")
    return [entry.joint_name for entry in entries]


def print_motor_table(entries: list[MotorEntry]) -> None:
    print("idx  joint                         id  iface type  backend   bus       model  kp       kd       sign    zero")
    for entry in entries:
        print(
            f"{entry.index:>3}  {entry.joint_name:<28} "
            f"{entry.motor_id:>2}  {entry.interface_type:<5} {entry.motor_type:<4} "
            f"{entry.backend:<9} "
            f"{entry.interface:<8} {entry.motor_model:>5} "
            f"{entry.kp:>7.3f} {entry.kd:>7.3f} {entry.sign:>7.3f} {entry.zero_offset:>7.3f}"
        )


def create_motor_driver(entry: MotorEntry, motors_py: Any) -> Any:
    kwargs = dict(
        motor_id=entry.motor_id,
        interface_type=entry.interface_type,
        interface=entry.interface,
        motor_type=entry.motor_type,
        motor_model=entry.motor_model,
        master_id_offset=entry.master_id_offset,
        motor_zero_offset=entry.zero_offset,
    )
    try:
        return motors_py.MotorDriver.create_motor(
            **kwargs,
            backend=entry.backend,
        )
    except TypeError as exc:
        if entry.backend != "socketcan":
            raise RuntimeError(
                "the installed motors_py does not support a selectable CAN "
                "backend; rebuild motors with the Windows/ZLG changes"
            ) from exc
        # Backward compatibility with an already-built Linux motors_py from
        # before the optional backend argument was introduced.
        return motors_py.MotorDriver.create_motor(**kwargs)


def supports_batch_mit(interface_type: str, motor_type: str) -> bool:
    return interface_type.lower() in BATCH_MIT_INTERFACE_TYPES and motor_type.upper() in BATCH_MIT_MOTOR_TYPES


def batch_mit_slot(motor_id: int, motor_type: str) -> int:
    motor_type = motor_type.upper()
    if motor_type == "RP":
        if type(motor_id) is not int or not 1 <= motor_id <= RP_SLOTS:
            raise ValueError(f"RP CAN-FD ID 必须为 1–7，收到 {motor_id!r}")
        return motor_id - 1
    if motor_type == "XYN":
        device_id = int(motor_id) & 0x7F
        if 1 <= device_id <= 7:
            return device_id - 1
        raise ValueError(f"XYN one-to-many MIT requires device id in [1, 7], got motor_id={motor_id}")

    if 1 <= int(motor_id) <= 8:
        return int(motor_id) - 1
    raise ValueError(f"{motor_type} one-to-many MIT requires motor_id in [1, 8], got {motor_id}")


def require_batch_mit_entry(entry: MotorEntry) -> int:
    if not supports_batch_mit(entry.interface_type, entry.motor_type):
        raise ValueError(
            f"{entry.interface_type}/{entry.motor_type} does not support one-to-many MIT commands"
        )
    return batch_mit_slot(entry.motor_id, entry.motor_type)


def coerce_2d(values: np.ndarray) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    if arr.ndim != 2:
        raise ValueError(f"trajectory must be 1D or 2D, got shape {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("trajectory contains NaN or inf")
    return arr


def load_motor_position_npz(path: Path | str) -> tuple[np.ndarray, float, str | None, np.ndarray]:
    path = Path(path)
    if path.suffix.lower() != ".npz":
        raise ValueError("trajectory must be a .npz file generated by record_sim_limb_traj.py")

    with np.load(path, allow_pickle=False) as data:
        if "motor_pos" not in data.files:
            raise ValueError(f"{path} missing required array 'motor_pos'")
        if "fps" not in data.files:
            raise ValueError(f"{path} missing required array 'fps'")

        motor_pos = coerce_2d(np.asarray(data["motor_pos"], dtype=np.float64))
        fps_arr = np.asarray(data["fps"], dtype=np.float64).reshape(-1)
        if fps_arr.size == 0 or fps_arr[0] <= 0 or not np.isfinite(fps_arr[0]):
            raise ValueError(f"{path} contains invalid fps")
        fps = float(fps_arr[0])

        if "time" in data.files:
            trajectory_time = np.asarray(data["time"], dtype=np.float64).reshape(-1)
            if trajectory_time.shape != (motor_pos.shape[0],):
                raise ValueError(
                    f"{path} time must contain {motor_pos.shape[0]} values, got {trajectory_time.size}"
                )
            if not np.all(np.isfinite(trajectory_time)):
                raise ValueError(f"{path} time contains NaN or inf")
            if trajectory_time.size > 1 and np.any(np.diff(trajectory_time) <= 0.0):
                raise ValueError(f"{path} time must be strictly increasing")
            trajectory_time = trajectory_time - float(trajectory_time[0])
        else:
            trajectory_time = np.arange(motor_pos.shape[0], dtype=np.float64) / fps

        limb = None
        if "limb" in data.files:
            limb_arr = np.asarray(data["limb"]).reshape(-1)
            if limb_arr.size:
                limb_value = limb_arr[0]
                if isinstance(limb_value, bytes):
                    limb = limb_value.decode("utf-8")
                else:
                    limb = str(limb_value)
        elif "limbs" in data.files:
            # Combined trajectories (e.g. right_leg + left_leg + waist).
            limbs_arr = [str(v) for v in np.asarray(data["limbs"]).reshape(-1)]
            if limbs_arr == ["right_leg", "left_leg", "waist"]:
                limb = "biped_waist"

    return motor_pos, fps, limb, trajectory_time


def trajectory_target_at(values: np.ndarray, timestamps: np.ndarray, timestamp: float) -> np.ndarray:
    values = coerce_2d(values)
    timestamps = np.asarray(timestamps, dtype=np.float64).reshape(-1)
    if timestamps.shape != (values.shape[0],):
        raise ValueError(f"timestamps must contain {values.shape[0]} values, got {timestamps.size}")

    if values.shape[0] == 1 or timestamp <= timestamps[0]:
        return values[0]
    if timestamp >= timestamps[-1]:
        return values[-1]

    right = int(np.searchsorted(timestamps, timestamp, side="right"))
    left = right - 1
    dt = float(timestamps[right] - timestamps[left])
    if dt <= 0.0:
        return values[left]
    alpha = (float(timestamp) - float(timestamps[left])) / dt
    return values[left] + (values[right] - values[left]) * alpha


def _leg_close_chain_idx_for_biped(config: dict[str, Any]) -> tuple[int, int]:
    """Per-leg close-chain indices inside each 6-motor leg block (default 4,5)."""

    values = config.get("close_chain_motor_idx", [4, 5])
    if not isinstance(values, list) or len(values) != 2:
        raise ValueError("close_chain_motor_idx must be a list of 2 indices for biped_waist")
    i0, i1 = int(values[0]), int(values[1])
    if i0 == i1 or min(i0, i1) < 0 or max(i0, i1) >= 6:
        raise ValueError("biped_waist close_chain_motor_idx must be distinct indices in [0, 5]")
    return i0, i1


def limb_joint_to_motor(joint_pos: np.ndarray, config: dict[str, Any], limb: str) -> np.ndarray:
    if limb != "motor_chain":
        limb = canonical_limb(limb)
    entries = limb_motor_entries(config, limb)
    joint_pos = coerce_2d(joint_pos)
    if joint_pos.shape[1] != len(entries):
        raise ValueError(f"{limb} joint trajectory must have {len(entries)} columns, got {joint_pos.shape[1]}")

    if limb == "biped_waist":
        close_chain_idx = _leg_close_chain_idx_for_biped(config)
        right = np.vstack([leg_joint_to_motor(row, "right_leg", close_chain_idx) for row in joint_pos[:, 0:6]])
        left = np.vstack([leg_joint_to_motor(row, "left_leg", close_chain_idx) for row in joint_pos[:, 6:12]])
        waist = joint_pos[:, 12:14].copy()
        motor = np.concatenate([right, left, waist], axis=1)
    elif limb.endswith("_leg"):
        close_chain_idx = close_chain_motor_indices(config, limb, len(entries))
        motor = np.vstack([leg_joint_to_motor(row, limb, close_chain_idx) for row in joint_pos])
    else:
        motor = joint_pos.copy()
    motor *= np.array([entry.sign for entry in entries], dtype=np.float64)
    return motor


def limb_motor_to_joint(motor_pos: np.ndarray, config: dict[str, Any], limb: str) -> np.ndarray:
    if limb != "motor_chain":
        limb = canonical_limb(limb)
    entries = limb_motor_entries(config, limb)
    motor_pos = coerce_2d(motor_pos)
    if motor_pos.shape[1] != len(entries):
        raise ValueError(f"{limb} motor trajectory must have {len(entries)} columns, got {motor_pos.shape[1]}")

    signs = np.array([entry.sign for entry in entries], dtype=np.float64)
    if np.any(np.abs(signs) <= 1e-12):
        raise ValueError("motor_sign values must be non-zero")
    joint = motor_pos / signs

    if limb == "biped_waist":
        close_chain_idx = _leg_close_chain_idx_for_biped(config)
        defaults = joint_default_positions(config, limb)
        right_initial = defaults[4:6].copy()
        left_initial = defaults[10:12].copy()
        for row in joint:
            row[4:6] = ankle_motor_to_joint(
                row[close_chain_idx[0]],
                row[close_chain_idx[1]],
                "right_leg",
                initial=right_initial,
            )
            right_initial = row[4:6].copy()
            left_block = row[6:12]
            left_block[4:6] = ankle_motor_to_joint(
                left_block[close_chain_idx[0]],
                left_block[close_chain_idx[1]],
                "left_leg",
                initial=left_initial,
            )
            left_initial = left_block[4:6].copy()
            row[6:12] = left_block
    elif limb.endswith("_leg"):
        close_chain_idx = close_chain_motor_indices(config, limb, len(entries))
        ankle_start = len(entries) - 2
        initial = joint_default_positions(config, limb)[ankle_start:].copy()
        for row in joint:
            row[ankle_start:] = ankle_motor_to_joint(
                row[close_chain_idx[0]],
                row[close_chain_idx[1]],
                limb,
                initial=initial,
            )
            initial = row[ankle_start:].copy()

    return joint


def joint_default_positions(config: dict[str, Any], limb: str) -> np.ndarray:
    if limb != "motor_chain":
        limb = canonical_limb(limb)
    joint_count = len(_configured_names(config, limb))
    values = config.get("joint_default_angle")
    if values is None:
        return np.zeros(joint_count, dtype=np.float64)
    if not isinstance(values, list):
        raise ValueError("joint_default_angle must be a list")

    default = np.asarray([float(value) for value in values], dtype=np.float64)
    if default.shape != (joint_count,):
        raise ValueError(f"joint_default_angle must contain {joint_count} values for {limb}, got {default.size}")
    if not np.all(np.isfinite(default)):
        raise ValueError("joint_default_angle contains NaN or inf")
    return default


def motor_default_positions(config: dict[str, Any], limb: str) -> np.ndarray:
    return limb_joint_to_motor(joint_default_positions(config, limb), config, limb).reshape(-1)


def refresh_motor_feedback(motors: list[Any], *, settle_s: float = 0.010) -> None:
    """Request MIT status frames and wait briefly for async CAN RX to update caches."""
    for motor in motors:
        motor.refresh_motor_status()
    if settle_s > 0.0:
        time.sleep(settle_s)


def sync_motor_feedback(
    motors: list[Any],
    entries: list[MotorEntry] | None = None,
    *,
    settle_s: float = 0.020,
) -> None:
    """Query each motor with single-motor MIT refresh, then wait for CAN RX.

    Batch MIT with kp=kd=0 does not reliably populate feedback on all LRO
    firmware versions.
    """
    _ = entries
    if not motors:
        return
    per_motor_s = max(0.004, float(settle_s) / len(motors))
    for motor in motors:
        motor.refresh_motor_status()
        time.sleep(per_motor_s)


def hip_roll_grav_comp_enabled(config: dict[str, Any]) -> bool:
    cfg = config.get("hip_roll_grav_comp")
    if not isinstance(cfg, dict):
        return False
    return bool(cfg.get("enable", False))


# biped_waist joint-space indices for feedforward table keys (no "_joint" suffix).
_BIPED_FF_JOINT_INDEX: dict[str, int] = {
    "right_hip_pitch": 0,
    "right_hip_roll": 1,
    "right_hip_yaw": 2,
    "right_knee": 3,
    "right_ankle_pitch": 4,
    "right_ankle_roll": 5,
    "left_hip_pitch": 6,
    "left_hip_roll": 7,
    "left_hip_yaw": 8,
    "left_knee": 9,
    "left_ankle_pitch": 10,
    "left_ankle_roll": 11,
    "waist_roll": 12,
    "waist_yaw": 13,
}


def _ff_term(cfg: dict[str, Any], key: str, default: float = 0.0) -> float:
    value = cfg.get(key, default)
    return float(value)


def _legacy_biped_ff_table(cfg: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Build joints table from older flat YAML keys if joints: is absent."""

    stance = _ff_term(cfg, "stance_bias_nm")
    swing_roll = _ff_term(cfg, "swing_bias_nm")
    waist_bias = _ff_term(cfg, "waist_roll_bias_nm")
    waist_off = _ff_term(cfg, "waist_roll_offset_nm")
    pitch = _ff_term(cfg, "hip_pitch_swing_bias_nm")
    return {
        "waist_roll": {"offset": waist_off, "swing_L": waist_bias, "swing_R": -waist_bias},
        "left_hip_roll": {"offset": 0.0, "swing_L": swing_roll, "swing_R": -stance},
        "right_hip_roll": {"offset": 0.0, "swing_L": stance, "swing_R": -swing_roll},
        "left_hip_pitch": {"offset": 0.0, "swing_L": pitch, "swing_R": 0.0},
        "right_hip_pitch": {"offset": 0.0, "swing_L": 0.0, "swing_R": -pitch},
    }


def biped_grav_ff_table(cfg: dict[str, Any]) -> dict[str, dict[str, float]]:
    raw = cfg.get("joints")
    if isinstance(raw, dict) and raw:
        table: dict[str, dict[str, float]] = {}
        for name, entry in raw.items():
            key = str(name).removesuffix("_joint")
            if key not in _BIPED_FF_JOINT_INDEX:
                raise ValueError(f"unknown hip_roll_grav_comp.joints key: {name}")
            if not isinstance(entry, dict):
                raise ValueError(f"hip_roll_grav_comp.joints.{name} must be a mapping")
            table[key] = {
                "offset": float(entry.get("offset", 0.0)),
                "swing_L": float(entry.get("swing_L", 0.0)),
                "swing_R": float(entry.get("swing_R", 0.0)),
            }
        return table
    return _legacy_biped_ff_table(cfg)


def compute_hip_roll_grav_torque(
    motor_target: np.ndarray,
    config: dict[str, Any],
    limb: str,
    entries: list[MotorEntry],
) -> np.ndarray:
    """Swing-gated gravity feedforward for biped_waist (motor-frame Nm).

    Per-joint model (joint space, before motor_sign):
      τ = offset + swing_L * swing_L_coef + swing_R * swing_R_coef
    swing_* from knee flexion vs joint_default_angle, clipped to [0,1].

    Coefficients are calibrated from datasave/RP1-LOWER-REL-001-170801-3.csv
    via least-squares on quasi-static samples (|spd|<0.25).
    """

    limb = canonical_limb(limb)
    n = len(entries)
    torque = np.zeros(n, dtype=np.float64)
    if limb != "biped_waist" or n != 14:
        return torque
    if not hip_roll_grav_comp_enabled(config):
        return torque

    cfg = config["hip_roll_grav_comp"]
    assert isinstance(cfg, dict)
    flex_ref = float(cfg.get("knee_flex_ref_rad", 1.0))
    if flex_ref <= 1e-6:
        raise ValueError("knee_flex_ref_rad must be > 0")

    joint = limb_motor_to_joint(np.asarray(motor_target, dtype=np.float64).reshape(1, -1), config, limb)[0]
    stand = joint_default_positions(config, limb)
    if stand.shape != (14,):
        raise ValueError("joint_default_angle must have 14 values for biped_waist grav-comp")

    swing_left = float(np.clip((float(stand[9]) - float(joint[9])) / flex_ref, 0.0, 1.0))
    swing_right = float(np.clip((float(joint[3]) - float(stand[3])) / flex_ref, 0.0, 1.0))

    tau_joint = np.zeros(14, dtype=np.float64)
    for name, coef in biped_grav_ff_table(cfg).items():
        idx = _BIPED_FF_JOINT_INDEX[name]
        tau_joint[idx] = (
            float(coef["offset"])
            + swing_left * float(coef["swing_L"])
            + swing_right * float(coef["swing_R"])
        )

    # Optional tiny sin(q) term on waist if requested (usually leave mass=0; table already fits data).
    waist_mass_kg = float(cfg.get("waist_roll_mass_kg", 0.0))
    waist_com_length_m = float(cfg.get("waist_roll_com_length_m", 0.15))
    if waist_mass_kg < 0.0 or waist_com_length_m < 0.0:
        raise ValueError("waist_roll_mass_kg / waist_roll_com_length_m must be >= 0")
    if waist_mass_kg > 0.0 and waist_com_length_m > 0.0:
        swing_any = max(swing_left, swing_right)
        tau_joint[12] += swing_any * (
            -waist_mass_kg * 9.81 * waist_com_length_m * math.sin(float(joint[12]))
        )

    for i, entry in enumerate(entries):
        torque[i] = float(tau_joint[i]) * float(entry.sign)
    if not np.all(np.isfinite(torque)):
        raise ValueError("biped gravity torque contains NaN or inf")
    return torque


def check_lro_chain_handles(motors, entries):
    """Require all selected LRO handles to support addressed MIT before any write."""
    if len(motors) != len(entries) or not entries:
        raise ValueError("电机链句柄与所选 ID 不符")
    seen = set()
    for motor, entry in zip(motors, entries, strict=True):
        if (not isinstance(entry, ChainMotorEntry) or entry.scan_only is not False
                or entry.motor_type != "LRO" or entry.interface_type != "canfd"
                or entry.interface != entries[0].interface or not 1 <= entry.motor_id <= 7
                or entry.motor_id in seen):
            raise ValueError("LRO 电机链只允许已接入的同总线、唯一 ID")
        seen.add(entry.motor_id)
        if (not callable(getattr(motor, "motor_mit_cmd", None))
                or motor.get_motor_id() != entry.motor_id or motor.get_can_name() != entry.interface
                or motor.get_motor_control_mode() != 1):  # MotorDriver::MIT, SDK returns uint8_t.
            raise RuntimeError(f"{entry.interface}#{entry.motor_id} 定址 MIT 不可用或句柄不符")


def command_mit(
    motors: list[Any],
    entries: list[MotorEntry],
    target: np.ndarray,
    *,
    velocity: np.ndarray | None = None,
    kp_scale: float = 1.0,
    kd_scale: float = 1.0,
    torque: np.ndarray | None = None,
    on_group: Callable[[tuple[str, str, str]], None] | None = None,
) -> None:
    if len(motors) != len(entries):
        raise ValueError(f"motors and entries length mismatch: {len(motors)} != {len(entries)}")

    target = np.asarray(target, dtype=np.float64).reshape(-1)
    if target.shape != (len(entries),):
        raise ValueError(f"MIT target must contain {len(entries)} values, got {target.size}")
    if not np.all(np.isfinite(target)):
        raise ValueError("MIT target contains NaN or inf")

    if velocity is None:
        velocity_vec = np.zeros(len(entries), dtype=np.float64)
    else:
        velocity_vec = np.asarray(velocity, dtype=np.float64).reshape(-1)
        if velocity_vec.shape != (len(entries),):
            raise ValueError(f"MIT velocity must contain {len(entries)} values, got {velocity_vec.size}")
        if not np.all(np.isfinite(velocity_vec)):
            raise ValueError("MIT velocity contains NaN or inf")

    if torque is None:
        torque_vec = np.zeros(len(entries), dtype=np.float64)
    else:
        torque_vec = np.asarray(torque, dtype=np.float64).reshape(-1)
        if torque_vec.shape != (len(entries),):
            raise ValueError(f"MIT torque must contain {len(entries)} values, got {torque_vec.size}")
        if not np.all(np.isfinite(torque_vec)):
            raise ValueError("MIT torque contains NaN or inf")

    kp_scale = float(kp_scale)
    kd_scale = float(kd_scale)
    if not math.isfinite(kp_scale) or not math.isfinite(kd_scale):
        raise ValueError("MIT gain scales must be finite")

    validate_rp_buses(entries)
    if any(isinstance(e, ChainMotorEntry) for e in entries):
        if not all(isinstance(e, ChainMotorEntry) and e.scan_only is False
                   and e.motor_type in {"LRO", "RP"} for e in entries):
            raise ValueError("只读扫描或混合配置禁止发送电机链控制指令")
        if any(e.motor_type == "LRO" for e in entries):
            # Never use 0x8080 on a bench: even zero-filled unused slots are
            # commands for the other drives. Validate the whole set first.
            check_lro_chain_handles(motors, entries)
            commands = [
                (float(pos), float(vel), e.kp * kp_scale, e.kd * kd_scale, float(tau))
                for e, pos, vel, tau in zip(entries, target, velocity_vec, torque_vec, strict=True)
            ]
            if not all(math.isfinite(v) and abs(v) <= _FLOAT32_MAX for cmd in commands for v in cmd):
                raise ValueError("LRO 定址指令超出单精度范围")
            for motor, entry, cmd in zip(motors, entries, commands, strict=True):
                if on_group is not None:
                    on_group((entry.interface_type, entry.interface, f"LRO#{entry.motor_id}"))
                if motor.motor_mit_cmd(*cmd) is False:
                    raise RuntimeError(f"{entry.interface}#{entry.motor_id} 定址 MIT 写入失败")
            return
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for motor, entry, pos, vel, tau in zip(motors, entries, target, velocity_vec, torque_vec):
        slot = require_batch_mit_entry(entry)
        key = (entry.interface_type.lower(), entry.interface, entry.motor_type.upper())
        if key[2] == "RP":
            validate_rp_command(entry, pos, vel, entry.kp * kp_scale, entry.kd * kd_scale, tau)
        if key not in groups:
            size = RP_SLOTS if key[2] == "RP" else 8
            groups[key] = dict(motor=motor, slots=set(), **{k: [0.0] * size for k in ("p", "v", "kp", "kd", "t")})
        group = groups[key]
        if slot in group["slots"]:
            raise ValueError(f"duplicate one-to-many MIT slot {slot} on {entry.interface}")
        group["slots"].add(slot)
        group["p"][slot] = float(pos)
        group["v"][slot] = float(vel)
        group["kp"][slot] = float(entry.kp) * kp_scale
        group["kd"][slot] = float(entry.kd) * kd_scale
        group["t"][slot] = float(tau)

    for key, group in groups.items():
        if on_group is not None:
            on_group(key)
        receipt = group["motor"].motors_mit_cmd(group["p"], group["v"], group["kp"], group["kd"], group["t"])
        if key[2] == "RP" and receipt is False:
            raise RuntimeError(f"{key[1]} RP 批量指令写入失败")


def positive_float(value: str) -> float:
    result = float(value)
    if result <= 0 or not math.isfinite(result):
        raise ValueError("value must be a positive finite number")
    return result
