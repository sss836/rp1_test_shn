"""Offscreen bench and deploy selection. No bus, gateway or robot connections."""

import pytest
import yaml
from PySide6.QtWidgets import QComboBox, QFileDialog, QMessageBox, QStyleOptionViewItem
from test_deploy_config import deploy
from test_motor_feedback_display import window  # noqa: F401

from factory_hmi.core.config import build_station_config, preview_station_config
from factory_hmi.desktop.motor_selection import validate_selection
from scripts.rp1_limb_common import RP_MODELS


def test_deploy_ui_selects_only_requested_module(window, tmp_path, monkeypatch):  # noqa: F811
    source = deploy(28)
    path = tmp_path / "robot.yaml"
    path.write_text(yaml.safe_dump(source))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    received = {}

    def preview(selected, limb):
        assert selected != path and limb == "left_arm"
        data = yaml.safe_load(selected.read_text())
        assert "robot" not in data and data["motor_num"] == [7]
        received.update(data)
        return preview_station_config(limb, selected)

    def request(label, operation, callback, **kwargs):
        if label == "导入 RP 整机配置":
            callback(operation())
            kwargs["on_finished"]()

    monkeypatch.setattr(window.client, "config_upload", preview)
    monkeypatch.setattr(window, "_run_rest", request)
    window._choose_deploy_config()
    assert window.deploy_config_button.isEnabled()
    assert window.config_motor_table.rowCount() == 7
    assert window.config_motor_table.item(0, 4).text() == "RP_10062"
    rows = window._motor_overrides_from_table()
    groups = window._config_preview["bus_groups"]
    bindings = window._bus_bindings_from_table()
    assert len(validate_selection(rows, groups, bindings)) == 7
    station = build_station_config(
        received, "left_arm", bus_bindings=bindings, motor_overrides=rows
    )
    assert [e.motor_model for e in station.entries] == source["motors"]["motor_model"][
        14:21
    ]
    rows[1]["motor_type"] = "LRO"
    with pytest.raises(ValueError, match="独占"):
        validate_selection(rows, groups, bindings)
    rows[1]["motor_type"] = "RP"
    rows[1]["motor_id"] = rows[0]["motor_id"]
    with pytest.raises(ValueError, match="重复"):
        validate_selection(rows, groups, bindings)
    window.module_config_dialog.hide()


def test_changing_family_never_reuses_lro_values(window):  # noqa: F811
    window._populate_motor_config(
        [
            {
                "index": 0,
                "motor_type": "LRO",
                "motor_model": 1,
                "motor_id": 1,
                "joint_name": "test",
                "zero_offset": 0.1,
                "kp": 1,
                "kd": 1,
                "sign": 1,
            }
        ]
    )
    table = window.config_motor_table
    for col, value in ((3, "RP"), (4, "RP_6562")):
        index = table.model().index(0, col)
        delegate = table.itemDelegateForColumn(col)
        editor = delegate.createEditor(table, QStyleOptionViewItem(), index)
        assert isinstance(editor, QComboBox)
        delegate.setEditorData(editor, index)
        if col == 4:
            assert editor.currentIndex() == -1
            assert tuple(editor.itemText(n) for n in range(editor.count())) == RP_MODELS
        editor.setCurrentText(value)
        delegate.setModelData(editor, table.model(), index)
        if col == 3:
            assert all(not table.item(0, i).text() for i in range(4, 9))
    with pytest.raises(ValueError, match="零偏"):
        window._motor_overrides_from_table()
    for c in range(5, 9):
        table.item(0, c).setText("1")
    assert window._motor_overrides_from_table()[0]["motor_model"] == 0


def test_rejected_or_cancelled_import_keeps_previous(window, tmp_path, monkeypatch):  # noqa: F811
    old = {"limb": "left_arm"}
    window._config_preview = old
    source = deploy(28)
    source["robot"].pop("kp")
    source["robot"].pop("kd")
    path = tmp_path / "robot.yaml"
    path.write_text(yaml.safe_dump(source))
    files = iter([str(path), "", str(path)])
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (next(files), ""))
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args[-1]))
    window._choose_deploy_config()
    assert not errors
    source["motors"]["motor_type"] = "LRO"
    path.write_text(yaml.safe_dump(source))
    window._choose_deploy_config()
    assert len(errors) == 1 and "非 RP" in errors[0]
    assert window._config_preview is old


def test_rp_does_not_claim_hardware_enable(window):  # noqa: F811
    window._sync_state(
        {
            "configured": True,
            "configured_motors": [{"motor_type": "RP"}],
            "station": {
                "state": "running",
                "motors_discovered": True,
                "motors_enabled": True,
            },
        }
    )
    assert "无使能位" in window.motor_enable_label.text()


def test_rp_zeroing_without_revision_is_blocked_and_unconfirmed(window, monkeypatch):  # noqa: F811
    window._last_snapshot = {
        "configured_motors": [
            {"index": 0, "motor_type": "LRO"},
            {"index": 1, "motor_type": "RP"},
        ],
        "motor_disable": {
            "motors": [{"bus": "can0", "motor_id": 1, "state": "confirmed"}]
        },
    }
    assert not window._motor_disable_view(window._last_snapshot)["confirmed"]
    alerts = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: alerts.append(args[-1]))
    monkeypatch.setattr(
        window,
        "_run_rest",
        lambda *a, **kw: pytest.fail("unexpected hardware operation"),
    )
    window._motors_discovered = True
    window._start_zero_for_motor(1, "RP")
    window._zero_all_motors()
    assert len(alerts) == 2 and all("RP" in message for message in alerts)
