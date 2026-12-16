"""Offline, joint-specific station presets. No gateway, bus or drive operations."""

from __future__ import annotations

import fcntl
import json
import math
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from factory_hmi.core.config import (
    RP_ARM_ALIASES,
    preview_station_config,
    require_supported_limb,
    station_filename,
)
from factory_hmi.motor_ota_policy import MODEL_NAMES
from scripts.rp1_limb_common import (
    CONFIG_ROOT,
    RP_MODELS,
    limb_joint_names,
    rp_model_index,
)

MODELS = {"LRO": tuple(MODEL_NAMES.values()), "RP": RP_MODELS}


def model_number(vendor, value):
    if vendor == "RP":
        return rp_model_index(value)
    if vendor != "LRO":
        return int(value)
    label = str(value).strip().upper()
    if label in MODELS["LRO"]:
        return MODELS["LRO"].index(label)
    if label in {"0", "1", "2", "3"}:
        return int(label)
    raise ValueError(f"无效的雷赛型号 {value!r}")


@dataclass(frozen=True)
class Preset:
    joint_name: str
    motor_id: int
    motor_type: str
    motor_model: int
    zero_offset: float
    kp: float
    kd: float
    sign: float

    @classmethod
    def from_row(cls, row):
        return cls(**{field: row[field] for field in cls.__annotations__})

    def __post_init__(self):
        if (
            type(self.motor_type) is not str
            or self.motor_type not in MODELS
            or type(self.motor_model) is not int
            or self.motor_model not in range(len(MODELS[self.motor_type]))
        ):
            raise ValueError("预设仅支持已知的 LRO 和 RP 型号")
        if (
            type(self.motor_id) is not int
            or self.motor_id < 1
            or (self.motor_type == "RP" and self.motor_id > 7)
        ):
            raise ValueError("预设的电机 ID 无效")
        if (
            any(
                type(v) not in (int, float) or not math.isfinite(v)
                for v in (self.zero_offset, self.kp, self.kd, self.sign)
            )
            or self.sign not in (-1, 1)
            or self.kp < 0
            or self.kd < 0
            or (self.motor_type == "RP" and (self.kp > 500 or self.kd > 100))
        ):
            raise ValueError(f"{self.joint_name} 的零偏、增益或方向无效")

    @property
    def key(self):
        return self.joint_name, self.motor_id, self.motor_type, self.motor_model

    def cells(self):
        return (
            self.motor_type,
            MODELS[self.motor_type][self.motor_model],
            str(self.zero_offset),
            str(self.kp),
            str(self.kd),
            str(int(self.sign)),
        )


def validate_gateway_profile(data, limb, family, path):
    """A managed preview must match the selection in full, including axis order."""
    if (
        not isinstance(data, dict)
        or data.get("config_path") != path
        or data.get("limb") != require_supported_limb(limb)
    ):
        raise ValueError("网关返回的配置文件或总成与选择不一致")
    rows, groups = data.get("motors"), data.get("bus_groups")
    if not isinstance(rows, list) or not isinstance(groups, list) or not groups:
        raise ValueError("缺少电机或总线配置")
    try:
        if any(
            not isinstance(g, dict)
            or g.get("index") != i
            or type(g.get("motor_count")) is not int
            or g["motor_count"] < 1
            for i, g in enumerate(groups)
        ):
            raise ValueError("总线分组无效")
        if sum(g["motor_count"] for g in groups) != len(rows):
            raise ValueError("电机数量与总线分组不一致")
        for i, (row, name) in enumerate(zip(rows, limb_joint_names(limb), strict=True)):
            if not isinstance(row, dict) or row.get("index") != i:
                raise ValueError("关节顺序无效")
            preset = Preset.from_row(row)
            if preset.motor_type != family or preset.joint_name != name:
                raise ValueError(f"第 {i + 1} 行与所选 {family} 总成不匹配")
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError("网关返回的电机参数不完整") from exc


def _station_dir():
    return Path(
        os.environ.get(
            "RP1_HMI_STATION_CONFIG_DIR", "~/.local/state/rp1-test-hmi/config/stations"
        )
    ).expanduser()


def _path(limb):
    return _station_dir() / "motor-presets" / f"{require_supported_limb(limb)}.json"


def _read(limb):
    path = _path(limb)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    try:
        if (
            type(data["version"]) is not int
            or data["version"] != 1
            or data["limb"] != limb
            or not isinstance(data["rows"], list)
        ):
            raise ValueError("预设版本或总成不匹配")
        rows = [Preset(**row) for row in data["rows"]]
        if any(p.joint_name not in limb_joint_names(limb) for p in rows):
            raise ValueError("预设含其他总成的关节")
        if len({p.key for p in rows}) != len(rows):
            raise ValueError("预设含重复的关节型号")
        return rows
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError(f"工位预设格式无效，请核对 {path.name}") from exc


def save_presets(limb, rows):
    """Merge exact model variants atomically. Last saved variant is the family default."""
    if [p.joint_name for p in rows] != limb_joint_names(limb):
        raise ValueError("关节与当前总成不一致，未保存")
    path = _path(limb)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        replaced = {p.key for p in rows}
        merged = [p for p in _read(limb) if p.key not in replaced] + list(rows)
        data = {"version": 1, "limb": limb, "rows": [asdict(p) for p in merged]}
        with NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete=False
        ) as tmp:
            try:
                json.dump(data, tmp, ensure_ascii=False, indent=2, allow_nan=False)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return path


class PresetBook:
    """Never merge unrelated brands, modules, axes or IDs to fill gaps."""

    def __init__(self, limb, preview):
        self.limb = require_supported_limb(limb)
        self.variants = {}
        template = preview_station_config(
            limb, CONFIG_ROOT / station_filename(limb, "LRO")
        )
        self._add(template["motors"], "内置台架")
        # Explicit row/group edits may use the paired local file, never guesses from the other family.
        self.unavailable = {}
        for family in MODELS:
            if family == "RP" and limb in RP_ARM_ALIASES:
                continue
            if all(row["motor_type"] == family for row in preview):
                continue
            path = _station_dir() / station_filename(limb, family)
            if not path.is_file():
                continue
            try:
                paired = preview_station_config(limb, path)
                validate_gateway_profile(
                    dict(paired, config_path=path.name), limb, family, path.name
                )
                self._add(paired["motors"], path.name)
            except (
                OSError,
                KeyError,
                TypeError,
                ValueError,
                OverflowError,
                yaml.YAMLError,
            ) as exc:
                self.unavailable[family] = f"{path.name} 无效，请核对工位配置。{exc}"
        self._add(preview, "当前 YAML")
        for p in _read(limb):
            self.remember(p, "本机预设")

    def _add(self, rows, source):
        if [row.get("joint_name") for row in rows] != limb_joint_names(self.limb):
            raise ValueError("总成与关节排列不匹配")
        for row in rows:
            if row["motor_type"] in MODELS:
                self.remember(Preset.from_row(row), source)

    def remember(self, preset, source):
        self.variants.pop(preset.key, None)
        self.variants[preset.key] = (preset, source)

    def find(self, joint, motor_id, vendor, model=None):
        if vendor in self.unavailable:
            raise ValueError(self.unavailable[vendor])
        if model is not None:
            return self.variants.get((joint, motor_id, vendor, model))
        return next(
            (
                item
                for key, item in reversed(self.variants.items())
                if key[:3] == (joint, motor_id, vendor)
            ),
            None,
        )
