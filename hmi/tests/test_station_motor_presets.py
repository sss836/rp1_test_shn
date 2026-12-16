"""Station motor preset persistence, with no gateway, PLC or CAN access."""

import fcntl
import json
import math
from dataclasses import asdict, replace

import pytest

from factory_hmi.core import config, motor_presets
from factory_hmi.core.motor_presets import (
    Preset,
    PresetBook,
    model_number,
    save_presets,
)
from scripts.rp1_limb_common import CONFIG_ROOT, limb_joint_names

TEMPLATES = {
    "left_arm": 7,
    "right_arm": 7,
    "left_short_arm": 5,
    "right_short_arm": 5,
    "left_leg": 6,
    "right_leg": 6,
    "left_short_leg": 5,
    "right_short_leg": 5,
    "waist_hip": 4,
    "biped_waist": 14,
    "upper_body": 12,
}


@pytest.fixture(autouse=True)
def offline_station(monkeypatch, tmp_path):
    monkeypatch.setenv("RP1_HMI_STATION_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("RP1_FACTORY_CAN_DISABLED", "1")
    monkeypatch.setattr(config, "DEFAULT_HMI_CONFIG_PATH", tmp_path / "defaults.yaml")


def preview(limb):
    template = CONFIG_ROOT / config.CONFIG_FILENAMES[limb]
    return config.preview_station_config(limb, template)["motors"]


def rp_rows(limb="left_short_arm"):
    return [
        replace(Preset.from_row(row), motor_type="RP", motor_model=0, kp=20 + i)
        for i, row in enumerate(preview(limb))
    ]


@pytest.mark.parametrize("limb,count", TEMPLATES.items())
def test_builtin_template_is_complete_and_does_not_invent_rp(limb, count, tmp_path):
    rows = preview(limb)
    assert len(rows) == count
    assert [row["joint_name"] for row in rows] == limb_joint_names(limb)
    book = PresetBook(limb, rows)
    for row in rows:
        preset = Preset.from_row(row)
        assert preset.motor_type == "LRO"
        assert book.find(*preset.key)[0] == preset
        assert book.find(preset.joint_name, preset.motor_id, "RP") is None
    assert not (tmp_path / "motor-presets").exists()
    path = save_presets(limb, rp_rows(limb))
    assert path == tmp_path / "motor-presets" / f"{limb}.json"
    restarted = PresetBook(limb, preview(limb))
    for p in rp_rows(limb):
        assert restarted.find(*p.key) == (p, "本机预设")


@pytest.mark.parametrize(
    "vendor,labels",
    [
        ("LRO", ("LRO_5550", "LRO_6562", "LRO_8462", "LRO_10062")),
        ("RP", ("RP_6562", "RP_8462", "RP_10062")),
    ],
)
def test_numeric_models_are_vendor_specific(vendor, labels):
    for number, name in enumerate(labels):
        assert model_number(vendor, name) == model_number(vendor, str(number)) == number
        p = Preset("left_elbow_joint", 4, vendor, number, -0.25, 19.5, 0.75, -1)
        assert p.cells() == (vendor, name, "-0.25", "19.5", "0.75", "-1")
    other = "LRO_6562" if vendor == "RP" else "RP_6562"
    for invalid in (other, len(labels), -1, True, None):
        with pytest.raises(ValueError):
            model_number(vendor, invalid)


def test_repeated_bus_ids_are_matched_by_joint_and_id_never_by_id_alone():
    limb = "upper_body"
    rp = rp_rows(limb)
    save_presets(limb, rp)
    book = PresetBook(limb, preview(limb))
    same_id = [row for row in rp if row.motor_id == 1]
    assert len(same_id) == 4
    for row in same_id:
        assert book.find(row.joint_name, 1, "RP")[0] == row
        assert book.find(row.joint_name, 2, "RP") is None
        assert book.find(row.joint_name, 1, "LRO")[0].motor_type == "LRO"
    other = PresetBook("left_short_arm", preview("left_short_arm"))
    assert other.find("left_shoulder_pitch_joint", 1, "RP") is None


def test_restart_keeps_all_models_and_ids_and_replaces_only_the_exact_variant():
    limb = "left_short_arm"
    rows = rp_rows(limb)
    origin = rows[0]
    another_model = replace(origin, motor_model=2, zero_offset=-0.125, sign=-1)
    another_id = replace(origin, motor_id=7, kd=0.5)
    updated = replace(origin, kp=51, kd=1.25)
    for p in (origin, another_model, another_id, updated):
        path = save_presets(limb, [p, *rows[1:]])
        reopened = PresetBook(limb, preview(limb))
        assert reopened.find(*p.key[:3]) == (p, "本机预设")
    assert reopened.find(*origin.key)[0] == updated
    assert reopened.find(*another_model.key)[0] == another_model
    assert reopened.find(*another_id.key)[0] == another_id
    assert reopened.find(*origin.key[:3], 1) is None
    assert len(json.loads(path.read_text())["rows"]) == len(rows) + 2
    yaml_rows = [asdict(p) for p in rows]
    yaml_rows[0]["kp"] = 75
    current = PresetBook(limb, yaml_rows)
    assert current.find(*origin.key) == (updated, "本机预设")
    assert current.find(*another_model.key)[0] == another_model
    assert current.find(origin.joint_name, 1, "LRO")[1] == "内置台架"
    assert PresetBook(limb, preview(limb)).find(*origin.key)[0] == updated


@pytest.mark.parametrize(
    "changes",
    [
        {"motor_type": "DM"},
        {"motor_model": 3},
        {"motor_model": True},
        {"motor_model": -1},
        {"motor_type": "LRO", "motor_model": 4},
        {"motor_id": 0},
        {"motor_id": 8},
        {"motor_id": True},
        {"motor_id": 1.0},
        {"sign": 0},
        {"sign": True},
        {"sign": 1.1},
        {"kp": -1},
        {"kp": 500.01},
        {"kp": "10"},
        {"kd": -0.01},
        {"kd": 100.01},
        {"kd": False},
        {"zero_offset": None},
        *[
            {field: v}
            for field in ("kp", "kd", "zero_offset", "sign")
            for v in (math.nan, math.inf, -math.inf)
        ],
    ],
)
def test_bad_preset_rejected_before_persistence(changes, tmp_path):
    row = Preset("left_elbow_joint", 4, "RP", 1, -0.12, 500, 100, -1)
    with pytest.raises(ValueError):
        replace(row, **changes)
    assert not (tmp_path / "motor-presets").exists()


@pytest.mark.parametrize(
    "damage",
    [
        b'{"version":',
        b"\xff",
        b"[]",
        b'{"version":true,"limb":"left_short_arm","rows":[]}',
        b'{"version":1.0,"limb":"left_short_arm","rows":[]}',
        b'{"version":2,"limb":"left_short_arm","rows":[]}',
        b'{"version":1,"limb":"right_short_arm","rows":[]}',
        b'{"version":1,"limb":"left_short_arm","rows":{}}',
        b'{"version":1,"limb":"left_short_arm","rows":[{}]}',
        {"joint_name": "right_shoulder_pitch_joint"},
        {"motor_id": 8},
        {"kp": math.nan},
        {"motor_model": 3},
        "duplicate",
    ],
)
def test_bad_existing_file_is_never_replaced_or_silently_ignored(damage):
    limb = "left_short_arm"
    rows = rp_rows(limb)
    path = save_presets(limb, rows)
    if damage == "duplicate":
        old = json.loads(path.read_text())
        old["rows"].append({**old["rows"][0], "kp": 31})
        damage = json.dumps(old).encode()
    elif isinstance(damage, dict):
        old = json.loads(path.read_text())
        old["rows"][0].update(damage)
        damage = json.dumps(old).encode()
    path.write_bytes(damage)
    with pytest.raises(ValueError):
        PresetBook(limb, preview(limb))
    with pytest.raises(ValueError):
        save_presets(limb, rows)
    assert path.read_bytes() == damage


def test_same_lro_model_persisted_value_wins_against_yaml_after_restart():
    limb = "left_short_arm"
    rows = [Preset.from_row(row) for row in preview(limb)]
    rows[0] = replace(rows[0], kp=39, sign=-1, zero_offset=0.375)
    save_presets(limb, rows)
    reopened = PresetBook(limb, preview(limb))
    assert reopened.find(*rows[0].key) == (rows[0], "本机预设")


def test_partial_or_reordered_update_cannot_replace_a_complete_file():
    limb = "left_short_arm"
    rows = rp_rows(limb)
    path = save_presets(limb, rows)
    before = path.read_bytes()
    for invalid in (rows[1:], rows[::-1], rp_rows("right_short_arm")):
        with pytest.raises(ValueError):
            save_presets(limb, invalid)
        with pytest.raises(ValueError):
            PresetBook(limb, [asdict(p) for p in invalid])
        assert path.read_bytes() == before


def test_busy_writer_and_failed_atomic_replace_leave_original_file_intact(monkeypatch):
    limb = "left_short_arm"
    rows = rp_rows(limb)
    path = save_presets(limb, rows)
    before = path.read_bytes()
    files = set(path.parent.iterdir())
    rows[0] = replace(rows[0], kp=30)
    with path.with_suffix(".lock").open("a") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            save_presets(limb, rows)
    assert path.read_bytes() == before

    def failed_replace(_source, _target):
        raise OSError("mock filesystem error")

    with monkeypatch.context() as patch:
        patch.setattr(motor_presets.os, "replace", failed_replace)
        with pytest.raises(OSError, match="mock filesystem error"):
            save_presets(limb, rows)
    assert path.read_bytes() == before
    assert set(path.parent.iterdir()) == files
    save_presets(limb, rows)
    assert PresetBook(limb, preview(limb)).find(*rows[0].key)[0] == rows[0]
