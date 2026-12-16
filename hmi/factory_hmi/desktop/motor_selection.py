"""Select drive types explicitly. RP and LRO model numbers are not interchangeable."""

from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QFileDialog, QMessageBox, QStyledItemDelegate

from factory_hmi.core.deploy_config import MissingDeployGains, load_deploy_module
from factory_hmi.core.motor_presets import MODELS
from scripts.rp1_limb_common import RP_MODELS, MotorEntry, validate_rp_buses


class DriveDelegate(QStyledItemDelegate):
    """Use full model names, retaining text editors for other protocols."""

    def __init__(self, parent, switch=None):
        super().__init__(parent)
        self.switch = switch

    def createEditor(self, parent, option, index):
        vendor = index.siblingAtColumn(3).data()
        if index.column() == 3:
            values = ("LRO", "RP", "DM", "XYN", "EVO")
        elif vendor in MODELS:
            values = MODELS[vendor]
        else:
            return super().createEditor(parent, option, index)
        combo = QComboBox(parent)
        combo.addItems(values)
        combo.activated.connect(self._commit)
        if index.column() == 3:
            combo.setEditable(True)
        return combo

    def _commit(self, _index):
        editor = self.sender()
        self.commitData.emit(editor)
        self.closeEditor.emit(editor)

    def setEditorData(self, editor, index):
        if not isinstance(editor, QComboBox):
            return super().setEditorData(editor, index)
        if editor.isEditable():
            editor.setCurrentText(index.data())
        else:
            editor.setCurrentIndex(editor.findText(index.data()))
            editor.setPlaceholderText("请选择型号")

    def setModelData(self, editor, model, index):
        if not isinstance(editor, QComboBox):
            return super().setModelData(editor, model, index)
        value = editor.currentText().strip().upper()
        if not value or value == index.data():
            return
        if self.switch and self.switch(index.row(), index.column(), value):
            return
        if index.column() == 3 and (value == "RP") != (index.data() == "RP"):
            # Require fresh model and calibration values when changing families.
            for column in (4, 5, 6, 7, 8):
                model.setData(
                    index.siblingAtColumn(column), "", Qt.ItemDataRole.EditRole
                )
        model.setData(index, value, Qt.ItemDataRole.EditRole)


def validate_selection(rows, groups, bindings, rp_incompatibilities=None):
    """Check RP slot collisions and incompatible settings before disconnecting the old module."""
    if not rows and not groups and not bindings:
        return []
    if len(groups) != len(bindings) or sum(g["motor_count"] for g in groups) != len(
        rows
    ):
        raise ValueError("电机与总线组数量不匹配，请重新导入配置。")
    entries = []
    summary = []
    rates = {}
    used_ids = set()
    for group, binding in zip(groups, bindings, strict=True):
        interface = binding["interface"]
        rate = tuple(binding.get(k) for k in ("mode", "bitrate", "dbitrate"))
        if not interface or rates.setdefault(interface, rate) != rate:
            raise ValueError(f"请检查 {interface} 的接口、模式和波特率是否一致。")
        for _ in range(group["motor_count"]):
            row = rows[len(entries)]
            if row["motor_type"] == "RP":
                reason = (rp_incompatibilities or {}).get(str(row["index"]))
                if reason:
                    raise ValueError(f"第 {row['index'] + 1} 行：{reason}")
            if min(row["motor_id"], row["motor_model"], row["kp"], row["kd"]) < 0:
                raise ValueError(
                    f"第 {row['index'] + 1} 行电机 ID、型号编号和增益不能为负。"
                )
            key = (interface, row["motor_id"])
            if key in used_ids:
                raise ValueError(f"{interface} 上电机 ID {key[1]} 重复。")
            used_ids.add(key)
            entry = MotorEntry(
                **row,
                interface=binding["interface"],
                interface_type=binding["mode"],
                master_id_offset=0,
                joint_name=str(row["index"]),
            )
            entries.append(entry)
            if entry.motor_type == "RP":
                summary.append(
                    f"{entry.interface}  ·  ID {entry.motor_id}  ·  {RP_MODELS[entry.motor_model]}"
                    f"  ·  零偏 {entry.zero_offset:g}  ·  方向 {entry.sign:+g}"
                )
    validate_rp_buses(entries)
    return summary


def choose_deploy_module(parent, limb):
    path, _ = QFileDialog.getOpenFileName(
        parent, "选择正在使用的 RP 整机 robot.yaml", "", "YAML (*.yaml *.yml)"
    )
    if not path:
        return None
    try:
        try:
            return load_deploy_module(limb, path)
        except MissingDeployGains:
            policy, _ = QFileDialog.getOpenFileName(
                parent,
                "缺少增益，请选择与 robot.yaml 同版且实际启用的策略配置",
                str(Path(path).parent),
                "YAML (*.yaml *.yml)",
            )
            if policy:
                return load_deploy_module(limb, path, policy)
    except (OSError, TypeError, ValueError, OverflowError, yaml.YAMLError) as exc:
        QMessageBox.warning(parent, "无法导入 RP 部署配置", str(exc))
    return None


def upload_deploy_module(client, limb, module):
    # Only the selected bench configuration is sent; never send the policy or the whole robot file.
    with TemporaryDirectory(prefix="rp1-module-") as tmp:
        path = Path(tmp) / f"rp_{limb}.yaml"
        path.write_text(yaml.safe_dump(module, sort_keys=False), encoding="utf-8")
        return client.config_upload(path, limb)
