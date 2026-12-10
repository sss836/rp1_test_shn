"""Engineering-unit editor for one model's station-local target values."""
from decimal import Decimal
import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)
from factory_hmi.core.production_parameters import validate_target_values
from factory_hmi.motor_parameter_contract import spec


def shown(raw, scale):
    return format(Decimal(raw) / scale, 'f')


def raw_value(text, scale):
    text = text.strip()
    if not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', text) or len(text) > 20:
        raise ValueError('请输入十进制数值')
    raw = Decimal(text) * scale
    if raw != raw.to_integral_value():
        raise ValueError('最小步长为 ' + shown(1, scale))
    return int(raw)


class MotorTargetEditor(QDialog):
    save_requested = Signal(dict)

    def __init__(self, profile, parent=None):
        super().__init__(parent)
        self.profile = profile
        self.fields = {}
        self.setWindowTitle('编辑目标参数')
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(720, 580)
        layout = QVBoxLayout(self)
        note = QLabel(f"{profile['model']} · 此型号的本机窗口共用目标。基础项适用于 108 和 109，Pn 项仅用于 109。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.table = QTableWidget(len(profile['defaults']), 5, self)
        self.table.setHorizontalHeaderLabels(['参数', '单位', '内置值', '目标值 / 下限', '上限'])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for row, (key, default) in enumerate(profile['defaults'].items()):
            s = spec(key)
            for col, label in enumerate((key, s['unit'], ' ～ '.join(shown(v, s['scale']) for v in default))):
                cell = QTableWidgetItem(label)
                cell.setToolTip(s['meaning'])
                self.table.setItem(row, col, cell)
            self.fields[key] = []
            for index, value in enumerate(profile['values'][key]):
                edit = QLineEdit(shown(value, s['scale']), self.table)
                edit.setMaxLength(20)
                label = '目标值' if len(default) == 1 else ('下限', '上限')[index]
                edit.setAccessibleName(f'{key} {label}')
                self.table.setCellWidget(row, 3 + index, edit)
                self.fields[key].append(edit)
        layout.addWidget(self.table)
        self.message = QLabel('保存后可重新读取并比较。写入电机需另行确认。')
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel = QPushButton('取消', self)
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.save_button = QPushButton('保存到本机', self)
        self.save_button.setObjectName('primaryButton')
        self.save_button.clicked.connect(self.submit)
        actions.addWidget(self.save_button)
        layout.addLayout(actions)

    def submit(self):
        values = {}
        for key, fields in self.fields.items():
            try:
                raw = [raw_value(field.text(), spec(key)['scale']) for field in fields]
                validate_target_values({key: self.profile['defaults'][key]}, {key: raw})
            except ValueError as exc:
                self.message.setText(f'{key} · {exc}')
                fields[0].setFocus()
                return
            values[key] = raw
        self.save_requested.emit(values)
