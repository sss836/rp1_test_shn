"""Layout for direct joint commands; mirrors existing connection indicators only."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .station_dashboard import card, label, style
from .theme import set_tone


class StatusLabel(QLabel):
    """The connection page owns the status, including expiry and busy messages."""

    def __init__(self, text):
        super().__init__(text)
        self.caption = label("", "detailName")
        self.value = label("", "detailNumber")
        self.value.setWordWrap(True)
        self._copy(text)

    def _copy(self, text):
        caption, _, value = text.partition("\n")
        self.caption.setText(caption)
        self.value.setText(value or "—")

    def setText(self, text):
        if text == self.text():
            return
        super().setText(text)
        self._copy(text)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ToolTipChange and hasattr(self, "value"):
            self.value.setToolTip(self.toolTip())

    def event(self, event):
        if (
            event.type() == QEvent.Type.DynamicPropertyChange
            and event.propertyName() == b"tone"
            and hasattr(self, "value")
        ):
            set_tone(self.value, self.property("tone"))
        return super().event(event)


def arrange(page, w, heading, warning):
    style(page)
    layout = page.layout()
    header = QHBoxLayout()
    header.addWidget(heading)
    header.addStretch()
    monitor = QPushButton("电机监控")
    monitor.setObjectName("outlineButton")
    monitor.clicked.connect(w._show_motor_dialog)
    header.addWidget(monitor)
    layout.addLayout(header)

    strip = card()
    line = QHBoxLayout()
    for number, source in enumerate(
        (
            w.can_status_label,
            w.motor_discovery_label,
            w.motor_enable_label,
            w.position_hold_label,
            w.feedback_read_label,
        )
    ):
        if number:
            rule = QFrame()
            rule.setObjectName("statRule")
            rule.setFixedWidth(1)
            line.addWidget(rule)
            line.addSpacing(12)
        axis = QVBoxLayout()
        axis.setSpacing(5)
        axis.addWidget(source.caption)
        axis.addWidget(source.value)
        line.addLayout(axis, 1)
    strip.layout().addLayout(line)
    layout.addWidget(strip)

    targets = card()
    table = w.manual_joint_table
    table.setShowGrid(False)
    table.setEditTriggers(table.EditTrigger.NoEditTriggers)
    table.verticalHeader().setDefaultSectionSize(49)
    table.setMinimumHeight(180)
    row = QHBoxLayout()
    row.addWidget(label("关节目标", "cardTitle"))
    row.addStretch()
    row.addWidget(w.manual_current_button)
    targets.layout().addLayout(row)
    targets.layout().addWidget(table, 1)
    targets.layout().addWidget(label("当前角度缺失或反馈过期时显示 —。"))

    prepare = card()
    ready = prepare.layout()
    ready.addWidget(label("控制准备", "cardTitle"))
    ready.addWidget(warning)
    w.manual_status_label.setWordWrap(True)
    w.manual_status_label.setTextFormat(Qt.TextFormat.PlainText)
    ready.addWidget(w.manual_status_label)
    ready.addStretch()
    ready.addWidget(label("移动速度", "detailName"))
    ready.addWidget(w.manual_speed_spin)
    ready.addWidget(w.manual_speed_slider)
    instructions = label(
        "可输入目标角度，或长按角度右侧的上下按钮。拖动滑块调整移动速度。"
    )
    instructions.setWordWrap(True)
    ready.addWidget(instructions)

    columns = QHBoxLayout()
    columns.setSpacing(12)
    columns.addWidget(targets, 7)
    columns.addWidget(prepare, 5)
    layout.addLayout(columns, 1)
    footer = card()
    actions = QHBoxLayout()
    caution = label("发送前确认运动范围内无人、目标角度无干涉。", "detailName")
    caution.setWordWrap(True)
    actions.addWidget(caution, 1)
    for button in (w.manual_move_button, w.manual_stop_button, w.manual_disable_button):
        actions.addWidget(button)
    footer.layout().addLayout(actions)
    layout.addWidget(footer)
