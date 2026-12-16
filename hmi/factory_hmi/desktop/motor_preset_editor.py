"""Module editor only. A selection never applies configuration or calls the gateway."""

from __future__ import annotations

import yaml
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMessageBox, QPushButton

from factory_hmi.core.motor_presets import (
    MODELS,
    Preset,
    PresetBook,
    model_number,
    save_presets,
)

from .motor_selection import validate_selection


class MotorPresetEditor:
    def __init__(self, window, layout):
        self.window = window
        self.table = window.config_motor_table
        self.book = None
        self.buttons = {}
        self.unmatched = set()
        self.modified = set()
        self.table.itemChanged.connect(self._edited_cell)
        bar = QHBoxLayout()
        hint = QLabel("双击选型。切换类型联动同一 CAN 接口，切换型号仅改本行。")
        hint.setObjectName("muted")
        hint.setWordWrap(True)
        bar.addWidget(hint, 1)
        for name, label, action in (
            ("LRO", "整组雷赛", lambda: self.switch_all("LRO")),
            ("RP", "整组自研 RP", lambda: self.switch_all("RP")),
            ("reset", "恢复导入值", self.restore),
            ("save", "保存预设", self.save),
        ):
            button = QPushButton(label)
            button.setObjectName("outlineButton")
            button.setEnabled(False)
            button.clicked.connect(action)
            self.buttons[name] = button
            bar.addWidget(button)
        self.buttons["save"].setToolTip(
            "把本总成的型号和对应关节参数保存在当前工位，供下次选型使用。不写电机。"
        )
        layout.addLayout(bar)

    def note(self, text):
        self.window.config_validation_label.setText(text)

    def _edited_cell(self, item):
        if not self.book or item.column() < 2:
            return
        self.modified.add(item.row())
        if item.column() == 2:
            self.unmatched.add(item.row())
            self.note("已更改电机 ID，请核对该行型号、零偏、增益和方向。")

    def load(self, preview):
        self.book = None
        self.modified.clear()
        self.unmatched.clear()
        for button in self.buttons.values():
            button.setEnabled(False)
        if not preview:
            return
        try:
            self.book = PresetBook(self.window._selected_limb(), preview["motors"])
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            yaml.YAMLError,
        ) as exc:
            self.note(f"预设未加载，已保留原配置。{exc}")
            return
        for button in self.buttons.values():
            button.setEnabled(True)

    def restore(self):
        if self.book and not self.window._configuration_pending:
            preview = self.window._config_preview
            self.window._populate_motor_config(preview["motors"])
            self.note("已恢复导入的电机参数，CAN 设置不变。")
            self.load(preview)
            self.window._update_module_summary()

    def _validated(self, rows):
        data = self.window._config_preview
        return validate_selection(
            rows,
            data["bus_groups"],
            self.window._bus_bindings_from_table(),
            data.get("rp_incompatibilities"),
        )

    def _preset(self, row, values):
        return Preset.from_row({**values, "joint_name": self.table.item(row, 1).text()})

    def save(self):
        if not self.book or self.window._configuration_pending:
            return
        try:
            rows = self.window._motor_overrides_from_table()
            self._validated(rows)
            presets = [self._preset(i, row) for i, row in enumerate(rows)]
            if (
                QMessageBox.question(
                    self.window.module_config_dialog,
                    "保存本机预设",
                    f"保存本总成的 {len(rows)} 个关节，供本工位后续选型使用？\n"
                    "同一关节、ID 和型号的旧值将被替换。请核对零偏、增益和方向适用于该工装。\n"
                    "不修改原 YAML，不写入电机，不启动测试。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            path = save_presets(self.book.limb, presets)
            for preset in presets:
                self.book.remember(preset, "本机预设")
            self.unmatched.clear()
            self.modified.clear()
            self.note(f"已保存 {len(rows)} 个关节的本机预设。未应用到设备。")
            self.window.config_validation_label.setToolTip(str(path))
        except (OSError, TypeError, ValueError, OverflowError) as exc:
            self.note(f"未保存预设。{exc}")

    def switch_all(self, vendor):
        self._switch(vendor)

    def edited(self, row, column, value):
        if not self.window._config_preview:
            return False
        current = self.table.item(row, 3).text()
        if column == 3 and value in MODELS:
            self._switch(value, row)
        elif column == 4 and current in MODELS:
            self._switch(current, row, model_number(current, value))
        else:
            return False
        return True

    def _affected(self, row, model):
        if row is None:
            return list(range(self.table.rowCount())), "全部接口"
        if model is not None:
            return [row], f"第 {row + 1} 行"
        bindings = self.window._bus_bindings_from_table()
        groups = self.window._config_preview["bus_groups"]
        interfaces = [
            b["interface"]
            for g, b in zip(groups, bindings, strict=True)
            for _ in range(g["motor_count"])
        ]
        if len(interfaces) != self.table.rowCount() or not interfaces[row]:
            raise ValueError("请先核对 CAN 接口与电机分组。")
        return [
            i for i, name in enumerate(interfaces) if name == interfaces[row]
        ], interfaces[row]

    def _switch(self, vendor, row=None, model=None):
        if not self.book or self.window._configuration_pending:
            self.note("请先载入与当前总成匹配的 YAML。")
            return
        try:
            affected, scope = self._affected(row, model)
            rows = self.window._motor_overrides_from_table()
            updates = {}
            previous = []
            for i in affected:
                current = rows[i]
                if (
                    model is None
                    and current["motor_type"] == vendor
                    and (i in self.modified or row is not None)
                ):
                    continue
                joint = self.table.item(i, 1).text()
                match = self.book.find(joint, current["motor_id"], vendor, model)
                if match is None:
                    if model is None:
                        action = (
                            "导入 RP 整机配置或台架 YAML"
                            if vendor == "RP"
                            else "导入雷赛台架 YAML"
                        )
                        raise ValueError(
                            f"第 {i + 1} 行暂无 {vendor} 预设。请先{action}，核对后点「保存预设」。"
                        )
                    # Same family only. Never substitute a similarly named drive of another brand.
                    match = (
                        self._preset(i, {**current, "motor_model": model}),
                        "同系列关节值",
                    )
                preset, source = match
                if current["motor_type"] in MODELS:
                    old = self._preset(i, current)
                    if (
                        old.key != preset.key
                        and i in self.modified
                        and i not in self.unmatched
                    ):
                        previous.append(old)
                updates[i] = (preset, source)
                rows[i] = {
                    **current,
                    "motor_type": vendor,
                    "motor_model": preset.motor_model,
                    "zero_offset": preset.zero_offset,
                    "kp": preset.kp,
                    "kd": preset.kd,
                    "sign": preset.sign,
                }
            if not updates:
                self.note(f"已是 {vendor}，保留本次编辑的参数。")
                return
            # Complete validation before touching a single cell, even for shared buses.
            self._validated(rows)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            self.note(f"未更改。{exc}")
            return
        for old in previous:
            self.book.remember(old, "本次编辑")
        with QSignalBlocker(self.table):
            for i, (preset, source) in updates.items():
                self.modified.discard(i)
                self.unmatched.discard(i)
                if source == "同系列关节值":
                    self.unmatched.add(i)
                    self.modified.add(i)
                for col, text in enumerate(preset.cells(), 3):
                    item = self.table.item(i, col)
                    item.setText(text)
                    item.setToolTip(
                        f"{source} · {preset.joint_name} · ID {preset.motor_id}"
                    )
        self.window._update_module_summary()
        if self.needs_review(rows):
            self.note(
                "型号或 ID 已变更，暂保留同品牌本关节的参数。请核对后保存，或导入对应 YAML。"
            )
        else:
            origins = "、".join(dict.fromkeys(source for _, source in updates.values()))
            self.note(
                f"{scope} · {vendor} · 已填入 {len(updates)} 个关节的参数（{origins}）。仅预览，未应用。"
            )

    def needs_review(self, rows):
        return any(row["index"] in self.unmatched for row in rows)
