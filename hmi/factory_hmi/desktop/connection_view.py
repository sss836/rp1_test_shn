"""Presentation of the existing configuration and connection controls."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy


class ConnectionSteps(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("contentCard")
        row = QHBoxLayout(self)
        row.setContentsMargins(20, 12, 20, 12)
        self._steps = []
        self._active = None
        for i, text in enumerate(
            ("模块参数与 CAN 绑定", "应用配置", "连接 CAN", "扫描电机", "确认使能")
        ):
            if i:
                line = QFrame()
                line.setObjectName("setupLine")
                line.setFixedHeight(1)
                row.addWidget(line, 1)
            number = QLabel(str(i + 1))
            number.setObjectName("setupNumber")
            number.setAlignment(Qt.AlignmentFlag.AlignCenter)
            number.setFixedSize(24, 24)
            title = QLabel(text)
            title.setObjectName("setupStep")
            self._steps.append((number, title))
            row.addWidget(number)
            row.addWidget(title)
        self.refresh(0)

    def refresh(self, active):
        if self._active == active:
            return
        self._active = active
        for i, pair in enumerate(self._steps):
            for widget in pair:
                widget.setProperty("current", i == active)
                widget.style().unpolish(widget)
                widget.style().polish(widget)
                widget.update()


def setup_card_title(layout, title):
    label = QLabel(title)
    label.setObjectName("sectionTitle")
    label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    layout.addWidget(label, 0, 0, 1, 2)


def arrange_connection_fields(window, grid):
    for i, (caption, field) in enumerate(
        (
            ("总成", window.limb),
            ("电机型号", window.motor_family),
            ("样机编号", window.robot_id),
            ("后端", window.backend),
        )
    ):
        title = QLabel(caption)
        title.setObjectName("setupField")
        title.setBuddy(field)
        grid.addWidget(title, 1 + 2 * (i // 2), i % 2)
        grid.addWidget(field, 2 + 2 * (i // 2), i % 2)
    source = QHBoxLayout()
    label = QLabel("配置文件")
    label.setObjectName("setupField")
    label.setBuddy(window.config_path)
    source.addWidget(label)
    source.addWidget(window.config_path, 1)
    grid.addLayout(source, 5, 0, 1, 2)
    grid.addWidget(window.active_config_label, 6, 0, 1, 2)
    grid.addWidget(window.config_summary_label, 7, 0, 1, 2)
    row = QHBoxLayout()
    row.setSpacing(8)
    row.addWidget(window.module_config_button)
    row.addStretch()
    row.addWidget(window.clear_config_button)
    row.addWidget(window.configure_button)
    grid.addLayout(row, 9, 0, 1, 2)
    for index in (1, 3):
        grid.setRowStretch(index, 1)
        for column in range(2):
            grid.setAlignment(
                grid.itemAtPosition(index, column).widget(),
                Qt.AlignmentFlag.AlignBottom,
            )
    grid.setRowStretch(8, 1)
    for panel in (window.active_config_label, window.config_summary_label):
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)


def arrange_connection_actions(window, grid):
    info = QLabel("应用模块后按顺序连接，等待每一步的实际反馈。")
    info.setObjectName("summaryPanel")
    info.setWordWrap(True)
    info.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
    grid.addWidget(info, 1, 0, 1, 2)
    for index, (title, button) in enumerate(
        (
            ("检查模块配置与接口绑定", window.can_connect_button),
            ("连接后核对电机数量与 ID", window.discover_button),
            ("确认安全条件与电机反馈", window.enable_motors_button),
            ("退出当前模块的设备连接", window.disconnect_button),
        )
    ):
        line = QFrame()
        line.setObjectName("setupLine")
        line.setFixedHeight(1)
        row = 2 * index + 2
        grid.addWidget(line, row, 0, 1, 2)
        note = QLabel(title)
        note.setObjectName("muted")
        note.setWordWrap(True)
        note.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        grid.addWidget(note, row + 1, 0)
        grid.addWidget(button, row + 1, 1)
        grid.setRowStretch(row + 1, 1)
