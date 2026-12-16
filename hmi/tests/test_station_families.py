"""Desktop ↔ gateway station profiles. No hardware, sockets or active site data."""

import runpy
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from fastapi import HTTPException
from PySide6.QtWidgets import QMessageBox
from test_motor_feedback_display import window  # noqa: F401

from factory_hmi.core.config import (
    RP_ARM_ALIASES,
    load_station_config,
    station_filename,
)
from factory_hmi.core.motor_presets import validate_gateway_profile
from factory_hmi.desktop.case_filter import LIMB_LABELS
from factory_hmi.gateway.app import ConfigPreviewRequest, GatewayRuntime
from scripts.rp1_limb_common import CONFIG_ROOT

STATIONS = [
    (limb, family)
    for limb, _ in LIMB_LABELS
    for family in ("LRO", "RP")
    if not (family == "RP" and limb in RP_ARM_ALIASES)
]


@pytest.fixture
def station(tmp_path, monkeypatch):
    root = tmp_path / "stations"
    shutil.copytree(CONFIG_ROOT, root)
    monkeypatch.setenv("RP1_FACTORY_ALLOWED_CONFIG_ROOT", str(root))
    monkeypatch.setenv("RP1_HMI_STATION_CONFIG_DIR", str(root))
    return root, GatewayRuntime(
        None, data_root=tmp_path / "data", outbox=None, platform=None
    )


def test_seed_only_missing_files(tmp_path):
    root = Path(__file__).resolve().parents[1]
    launcher = root / "launch.py"
    if not launcher.exists():
        launcher = root.parent / "launch.py"
    seed = runpy.run_path(str(launcher))["seed_configs"]
    dest = tmp_path / "config/stations"
    dest.mkdir(parents=True)
    custom = dest / "left_short_arm_motors.yaml"
    custom.write_text("old: unchanged")
    seed(tmp_path, offline=True, offline_access="control")
    assert custom.read_text() == "old: unchanged"
    assert len(list(dest.glob("*_motors_rp.yaml"))) == 10
    rp = dest / "left_short_arm_motors_rp.yaml"
    rp.write_text("rp: local")
    seed(tmp_path, offline=True, offline_access="control")
    assert custom.read_text() == "old: unchanged" and rp.read_text() == "rp: local"


def gateway_preview(gateway, path, limb):
    return {
        "ok": True,
        "result": gateway.preview_config(
            ConfigPreviewRequest(config_path=path, limb=limb)
        ),
    }


@pytest.mark.parametrize(("limb", "family"), STATIONS)
def test_real_gateway_and_station(station, limb, family):
    root, gateway = station
    filename = station_filename(limb, family)
    listing = {p["path"]: p["limbs"] for p in gateway.config_profiles()}
    assert listing[filename] == [limb]
    data = gateway_preview(gateway, filename, limb)["result"]
    validate_gateway_profile(data, limb, family, filename)
    cfg = load_station_config(limb, root / filename)
    assert {e.motor_type for e in cfg.entries} == {family}
    if family == "RP":
        for e in cfg.entries:
            name = e.joint_name
            if "shoulder_pitch" in name or "hip_yaw" in name:
                expected = (1, 35, 2.5)
            elif "ankle" in name:
                expected = (0, 25, 1.5)
            elif any(part in name for part in ("shoulder", "elbow", "wrist")):
                expected = (0, 12.5, 0.75)
            else:
                expected = (2, 120, 7.5)
            assert (e.motor_model, e.kp, e.kd) == expected, (
                name,
                e.motor_model,
                e.kp,
                e.kd,
            )
        assert not cfg.raw.get("hip_roll_grav_comp", {}).get("enable")


@pytest.fixture
def ui(window, station, monkeypatch):  # noqa: F811
    root, gateway = station
    calls = []

    def read(path, limb):
        calls.append((path, limb))
        return gateway_preview(gateway, path, limb)

    def request(label, op, ok, **kwargs):
        assert label == "读取网关配置"
        try:
            data = op()
        except (ValueError, OSError, yaml.YAMLError, HTTPException) as exc:
            kwargs["on_failure"](exc)
        else:
            ok(data)
        finally:
            kwargs["on_finished"]()

    monkeypatch.setattr(window.client, "config_preview", read)
    monkeypatch.setattr(window, "_run_rest", request)
    monkeypatch.setattr(window, "_refresh_can_interfaces", lambda: None)
    window.robot_id.setText("00042")
    yield window, root, calls
    window.module_config_dialog.hide()


def pick(combo, key):
    pos = combo.findData(key)
    assert pos >= 0
    combo.setCurrentIndex(pos)


@pytest.mark.parametrize("side", ["left", "right"])
def test_open_and_switch(ui, side):
    w, _root, calls = ui
    pick(w.limb, side + "_arm")
    pick(w.motor_family, "RP")
    limb = side + "_short_arm"
    name = limb + "_motors_rp.yaml"
    assert w._selected_limb() == limb and w.config_path.text() == name
    assert not w.limb.model().item(w.limb.findData(side + "_arm")).isEnabled()
    assert not calls and not w.configure_button.isEnabled()
    w.module_config_button.click()
    assert calls == [(name, limb)]
    assert (
        "RP" in w.preview_config_button.text() and name in w.gateway_config_label.text()
    )
    assert w.robot_id.text() == "00042"
    assert w.config_motor_table.rowCount() == 5
    assert w.config_motor_table.item(0, 4).text() == "RP_8462"
    assert w._motor_overrides_from_table()[0]["kp"] == 35
    assert w._motor_overrides_from_table()[4]["kd"] == 0.75
    w.config_motor_table.item(0, 6).setText("33.0")
    w.module_config_dialog.reject()
    w.module_config_button.click()
    assert len(calls) == 1 and w._motor_overrides_from_table()[0]["kp"] == 33
    pick(w.motor_family, "LRO")
    assert calls[-1] == (limb + "_motors.yaml", limb)
    assert w.limb.model().item(w.limb.findData(side + "_arm")).isEnabled()
    assert w._motor_overrides_from_table()[0]["kp"] == 60
    assert w.config_motor_table.item(0, 4).text() == "LRO_8462"
    w.motor_presets.buttons["RP"].click()
    assert [r["motor_type"] for r in w._motor_overrides_from_table()] == ["RP"] * 5
    assert "自定义 RP" in w.config_summary_label.text()
    w.preview_config_button.click()
    assert w.config_motor_table.item(0, 4).text() == "LRO_8462"
    pick(w.limb, side + "_arm")
    assert w.config_motor_table.rowCount() == 7


def test_every_choice_remains_selectable(ui):
    w, _, calls = ui
    w.module_config_button.click()
    for limb, family in STATIONS:
        pick(w.motor_family, family)
        pick(w.limb, limb)
        assert w._selected_limb() == limb and calls[-1] == (
            station_filename(limb, family),
            limb,
        )
        assert w.apply_editor_button.isEnabled(), w.config_validation_label.text()
        assert {r["motor_type"] for r in w._motor_overrides_from_table()} == {family}


@pytest.mark.parametrize(
    "fault", ["missing", "bad", "opposite", "other-side", "partial"]
)
def test_no_fallback_or_old_preview_on_error(ui, fault):
    w, root, _ = ui
    w.module_config_button.click()
    assert w.apply_editor_button.isEnabled()
    rp = root / "left_short_arm_motors_rp.yaml"
    if fault == "missing":
        rp.rename(root / "hidden")
    elif fault == "bad":
        rp.write_text("[bad")
    elif fault == "other-side":
        shutil.copyfile(root / "right_short_arm_motors_rp.yaml", rp)
    elif fault == "partial":
        raw = yaml.safe_load(rp.read_text())
        raw.pop("kp")
        rp.write_text(yaml.safe_dump(raw))
    else:
        shutil.copyfile(root / "left_short_arm_motors.yaml", rp)
    pick(w.motor_family, "RP")
    assert "失败" in w.config_validation_label.text()
    assert not w._config_preview and not w.config_motor_table.rowCount()
    assert not w.configure_button.isEnabled() and not w.apply_editor_button.isEnabled()
    assert w.preview_config_button.isEnabled()


def test_stale_reply_including_aba_and_closed_dialog(ui, monkeypatch):
    w, _, _ = ui
    pending = []
    monkeypatch.setattr(
        w, "_run_rest", lambda label, op, ok, **kw: pending.append((op(), ok, kw))
    )
    pick(w.limb, "left_short_arm")
    w.module_config_button.click()
    pick(w.motor_family, "RP")
    pick(w.motor_family, "LRO")
    assert len(pending) == 3
    for data, ok, kw in pending[:2]:
        ok(data)
        kw["on_failure"](ValueError("old"))
        kw["on_finished"]()
        assert not w._config_preview and not w.preview_config_button.isEnabled()
        assert "old" not in w.config_validation_label.text()
    w.module_config_dialog.reject()
    data, ok, kw = pending[-1]
    ok(data)
    assert not w.configure_button.isEnabled()
    kw["on_finished"]()
    assert w.configure_button.isEnabled() and not w.module_config_dialog.isVisible()


def test_rp_apply_explicit_and_cancel_by_default(ui, monkeypatch):
    w, _, calls = ui
    pick(w.motor_family, "RP")
    w.module_config_button.click()
    cfg = Mock()
    monkeypatch.setattr(w.client, "configure", cfg)
    monkeypatch.setattr(w, "_sample_selection_allowed", lambda **_: True)

    def cancel(*args):
        assert "方向" in args[2] and "RP_8462" in args[2]
        assert args[-1] == QMessageBox.StandardButton.Cancel
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(QMessageBox, "question", cancel)
    w._configure()
    cfg.assert_not_called()
    pick(w.backend, "fake")
    pending = []
    monkeypatch.setattr(
        w, "_run_rest", lambda label, op, ok, **kw: pending.append((op, kw))
    )
    w._configure()
    assert not w.motor_family.isEnabled() and not w.preview_config_button.isEnabled()
    op, kw = pending.pop()
    op()
    kw["on_finished"]()
    assert w.motor_family.isEnabled()
    assert cfg.call_args.args == (*calls[-1], "fake")
    assert all(r["motor_type"] == "RP" for r in cfg.call_args.kwargs["motor_overrides"])


def test_bad_companion_keeps_selected_local_parameters(ui):
    w, root, _ = ui
    pick(w.limb, "left_short_arm")
    sibling = root / "left_short_arm_motors_rp.yaml"
    sibling.write_text("[malformed")
    w.module_config_button.click()
    old = w._motor_overrides_from_table()
    w.motor_presets.buttons["RP"].click()
    assert "无效" in w.config_validation_label.text()
    assert w._motor_overrides_from_table() == old
    assert w.configure_button.isEnabled()


def test_custom_import_does_not_replace_selected_gateway_source(ui):
    w, root, calls = ui
    pick(w.motor_family, "RP")
    w.module_config_button.click()
    imported = dict(w._config_preview, config_path="uploaded/other.yaml")
    imported["motors"][0]["kp"] = 33.0
    w._config_preview_received({"result": imported})
    assert "自定义" in w.gateway_config_label.text()
    assert w._motor_overrides_from_table()[0]["kp"] == 33
    rp = root / "left_short_arm_motors_rp.yaml"
    data = yaml.safe_load(rp.read_text())
    data["kp"][0] = 31.5
    rp.write_text(yaml.safe_dump(data))
    w.preview_config_button.click()
    assert calls[-1] == (rp.name, "left_short_arm")
    assert w._motor_overrides_from_table()[0]["kp"] == 31.5
    assert (
        w.config_path.text() == rp.name
        and "自定义" not in w.gateway_config_label.text()
    )


def test_zero_preview_from_gateway_without_sn(ui, monkeypatch):
    w, _, calls = ui
    w.robot_id.setText("")
    pick(w.limb,"left_arm")
    pick(w.motor_family,"RP")
    w._show_zero_dialog()
    assert calls[-1]==("left_short_arm_motors_rp.yaml","left_short_arm")
    preview=w.zero_preview
    assert preview.table.item(0,3).text()=="RP_8462"
    assert preview.table.item(4,2).text()=="5"
    import os
    if root := os.environ.get("RP1_CHAIN_OFFSCREEN_OUTPUT"):
        preview.grab().save(f"{root}/zero-configured-preview.png")
    pick(w.limb,"right_leg")
    assert preview.table.rowCount()==6 and preview.table.item(0,3).text()=="RP_10062"
    pick(w.motor_family,"LRO")
    assert preview.table.item(0,1).text()=="LRO"
    preview.close()
    assert not w.robot_id.text()
    pick(w.backend,"fake")
    queued=[]
    monkeypatch.setattr(w,"_run_rest",lambda label,op,ok,**kw:queued.append(label))
    w._configure()
    assert queued==["应用配置"]
