"""Offline checks for the module-parameter table. Generated RP values are test-only."""

from copy import deepcopy
from dataclasses import replace

import pytest
import yaml
from PySide6.QtWidgets import QComboBox, QMessageBox, QStyleOptionViewItem
from test_deploy_config import deploy
from test_motor_feedback_display import window  # noqa: F401

from factory_hmi.core.config import (
    CONFIG_FILENAMES,
    build_station_config,
    preview_station_config,
)
from factory_hmi.core.deploy_config import extract_deploy_module
from factory_hmi.core.motor_presets import Preset, save_presets
from scripts.rp1_limb_common import CONFIG_ROOT


@pytest.fixture
def editor(window, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("RP1_HMI_STATION_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(window, "_refresh_can_interfaces", lambda: None)
    monkeypatch.setattr(
        window, "_run_rest", lambda *a, **kw: pytest.fail("unexpected request")
    )
    window.module_config_dialog.resize(1180, 780)
    yield window
    window.module_config_dialog.hide()


def preview(limb="left_arm"):
    return preview_station_config(limb, CONFIG_ROOT / CONFIG_FILENAMES[limb])


def choose(win, r, col, text):
    table = win.config_motor_table
    idx = table.model().index(r, col)
    delegate = table.itemDelegateForColumn(col)
    combo = delegate.createEditor(table, QStyleOptionViewItem(), idx)
    assert isinstance(combo, QComboBox)
    delegate.setEditorData(combo, idx)
    assert combo.findText(text) >= 0
    combo.setCurrentText(text)
    delegate.setModelData(combo, table.model(), idx)
    combo.deleteLater()


def mock_rp(limb, tmp_path):
    source = extract_deploy_module(deploy(28), limb)
    path = tmp_path / "test-only.yaml"
    path.write_text(yaml.safe_dump(source))
    return preview_station_config(limb, path)


def test_first_import_save_restart_and_one_click_switch(editor, tmp_path, monkeypatch):
    template = mock_rp("left_arm", tmp_path)
    editor._config_preview_received(template)
    expected = editor._motor_overrides_from_table()
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    editor.motor_presets.buttons["save"].click()
    assert (tmp_path / "motor-presets/left_arm.json").is_file()
    original = preview()
    editor._config_preview_received(original)
    assert editor.config_motor_table.item(0, 4).text() == "LRO_8462"
    old = editor._motor_overrides_from_table()
    bindings = editor._bus_bindings_from_table()
    choose(editor, 2, 3, "RP")
    assert editor._motor_overrides_from_table() == expected
    assert editor._bus_bindings_from_table() == bindings
    assert editor.config_motor_table.item(0, 4).text() == "RP_10062"
    raw = yaml.safe_load((CONFIG_ROOT / CONFIG_FILENAMES["left_arm"]).read_text())
    station = build_station_config(
        raw,
        "left_arm",
        bus_bindings=bindings,
        motor_overrides=editor._motor_overrides_from_table(),
    )
    assert [
        (e.motor_model, e.zero_offset, e.kp, e.kd, e.sign) for e in station.entries
    ] == [
        (r["motor_model"], r["zero_offset"], r["kp"], r["kd"], r["sign"])
        for r in expected
    ]
    editor.motor_presets.buttons["LRO"].click()
    assert editor._motor_overrides_from_table() == old
    editor.motor_presets.buttons["RP"].click()
    assert editor._motor_overrides_from_table() == expected
    editor.motor_presets.buttons["reset"].click()
    assert editor._motor_overrides_from_table() == old
    assert original == preview()


def test_unavailable_rp_no_partial_clearing(editor, tmp_path):
    data = preview()
    # All but the last axis are known.
    rows = [Preset.from_row(m) for m in mock_rp("left_arm", tmp_path)["motors"]]
    rows[-1] = Preset.from_row(data["motors"][-1])
    save_presets("left_arm", rows)
    editor._config_preview_received(data)
    old = editor._motor_overrides_from_table()
    choose(editor, 0, 3, "RP")
    assert editor._motor_overrides_from_table() == old
    assert "第 7 行" in editor.config_validation_label.text()
    assert "保存预设" in editor.config_validation_label.text()


def test_one_model_and_restore_preserve_other_rows(editor, monkeypatch):
    data = preview()
    rows = [Preset.from_row(m) for m in data["motors"]]
    rows[0] = replace(
        rows[0], motor_model=1, kp=39.25, kd=1.75, sign=-1, zero_offset=0.048
    )
    save_presets("left_arm", rows)
    editor._config_preview_received(data)
    editor.config_motor_table.item(0, 6).setText("61.25")
    before = editor._motor_overrides_from_table()
    choose(editor, 0, 4, "LRO_6562")
    after = editor._motor_overrides_from_table()
    assert after[1:] == before[1:]
    assert after[0] == {
        **before[0],
        "motor_model": 1,
        "kp": 39.25,
        "kd": 1.75,
        "sign": -1,
        "zero_offset": 0.048,
    }
    choose(editor, 0, 4, "LRO_8462")
    assert editor._motor_overrides_from_table() == before
    choose(editor, 0, 4, "LRO_10062")
    assert editor.motor_presets.needs_review(editor._motor_overrides_from_table())
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel
    )
    editor.motor_presets.save()
    editor._config_preview_received(data)
    choose(editor, 0, 4, "LRO_10062")
    assert editor.motor_presets.needs_review(editor._motor_overrides_from_table())


def test_two_interleaved_bus_groups_follow_current_binding(editor, tmp_path):
    limb = "waist_hip"
    data = preview(limb)
    rows = [Preset.from_row(m) for m in mock_rp(limb, tmp_path)["motors"]]
    save_presets(limb, rows)
    editor._config_preview_received(data)
    # Rebind the two hip groups. The current physical bus wins over template order.
    for idx in (2, 3):
        editor.can_binding_table.cellWidget(idx, 2).setCurrentText(f"can{3 - idx}")
    choose(editor, 0, 3, "RP")
    result = editor._motor_overrides_from_table()
    assert [r["motor_type"] for r in result] == ["RP", "LRO", "LRO", "RP"]
    assert result[3]["kp"] == rows[3].kp
    assert [r["interface"] for r in editor._bus_bindings_from_table()] == [
        "can0",
        "can1",
        "can1",
        "can0",
    ]


@pytest.mark.parametrize("problem", ["classic", "legacy", "duplicate", "speed"])
def test_incompatible_binding_does_not_change_any_cells(editor, tmp_path, problem):
    limb = "waist_hip"
    data = deepcopy(preview(limb))
    if problem == "legacy":
        data["rp_incompatibilities"] = {"2": "保留的雷赛协议"}
    rows = [Preset.from_row(m) for m in mock_rp(limb, tmp_path)["motors"]]
    save_presets(limb, rows)
    editor._config_preview_received(data)
    if problem == "classic":
        for idx in (0, 2):
            editor.can_binding_table.cellWidget(idx, 3).setCurrentIndex(1)
    elif problem == "duplicate":
        editor.can_binding_table.cellWidget(1, 2).setCurrentText("can0")
    elif problem == "speed":
        editor.can_binding_table.cellWidget(2, 4).setCurrentIndex(1)
    old = editor._motor_overrides_from_table()
    editor.motor_presets.buttons["RP"].click()
    assert editor._motor_overrides_from_table() == old
    assert "未更改" in editor.config_validation_label.text()


def test_first_load_does_not_autosave_or_touch_another_limb(editor, tmp_path):
    editor._config_preview_received(mock_rp("left_arm", tmp_path))
    assert not (tmp_path / "motor-presets").exists()
    editor._config_preview_received(preview("right_arm"))
    old = editor._motor_overrides_from_table()
    editor.motor_presets.buttons["RP"].click()
    assert editor._motor_overrides_from_table() == old
    assert "暂无" in editor.config_validation_label.text()


def test_same_brand_bulk_keeps_unsaved_changes_and_id_requires_review(editor):
    editor._config_preview_received(preview())
    table = editor.config_motor_table
    table.item(1, 6).setText("42.25")
    editor.motor_presets.buttons["LRO"].click()
    assert table.item(1, 6).text() == "42.25"
    choose(editor, 0, 4, "LRO_10062")
    table.item(0, 2).setText("8")
    assert editor.motor_presets.needs_review(editor._motor_overrides_from_table())
    editor.motor_presets.buttons["reset"].click()
    assert not editor.motor_presets.needs_review(editor._motor_overrides_from_table())


def test_actual_combo_activation_commits_without_leaving_table(editor, tmp_path):
    from PySide6.QtWidgets import QApplication

    save_presets(
        "left_arm",
        [Preset.from_row(m) for m in mock_rp("left_arm", tmp_path)["motors"]],
    )
    editor._config_preview_received(preview())
    table = editor.config_motor_table
    table.editItem(table.item(3, 3))
    QApplication.processEvents()
    combo = next(c for c in table.findChildren(QComboBox) if c.isVisible())
    combo.setCurrentText("RP")
    combo.activated.emit(combo.findText("RP"))
    QApplication.processEvents()
    assert all(
        row["motor_type"] == "RP" for row in editor._motor_overrides_from_table()
    )
    assert not any(c.isVisible() for c in table.findChildren(QComboBox))


@pytest.mark.parametrize("column", [2, 6, 7])
def test_invalid_lro_value_cannot_clear_previous_module(editor, monkeypatch, column):
    editor._config_preview_received(preview())
    editor.robot_id.setText("fake-fixture")
    editor.config_path.setText("left_arm_motors.yaml")
    editor._can_connected = True
    editor.config_motor_table.item(1, column).setText("-2")
    warnings = []
    monkeypatch.setattr(editor, "_sample_selection_allowed", lambda **_: True)
    monkeypatch.setattr(
        QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
    )
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    editor._configure()
    assert len(warnings) == 1 and "负" in warnings[0]
