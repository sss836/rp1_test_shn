"""Workstation navigation and status. Widgets here never issue gateway requests."""

from pathlib import Path

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

# Stable button IDs are shared with the existing command and page bindings.
_NAV_PATHS = {
    0: "M12 2 3 7v10l9 5 9-5V7z M3 7l9 5 9-5M12 12v10",
    1: "M9 2h6M12 6a8 8 0 1 1 0 16 8 8 0 1 1 0-16M12 14l3-3M18 8l2-2",
    2: "M3 6h4m4 0h10M3 18h10m4 0h4M7 3v6m10 6v6M3 12h18m-9-3v6",
    3: "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3m-6 14v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
    4: "M2 12h5l3-9 4 18 3-9h5",
    5: "M4 12a8 8 0 1 1 16 0 8 8 0 1 1-16 0M2 12h5m10 0h5M12 2v5m0 10v5",
    6: "M4 8h4m4 0h8M4 16h8m4 0h4M8 5v6m8 2v6",
    7: "M14 2 3 14h8l-1 8 11-12h-8z",
    8: "M4 4v6a5 5 0 0 0 10 0V4M4 4h2m6 0h2M9 15v1a5 5 0 0 0 10 0v-3M17 11a2 2 0 1 1 4 0 2 2 0 1 1-4 0",
    9: "M4 3v17h17M6 16l5-7 5 3 5-6",
    10: "M3 12a9 9 0 1 1 18 0 9 9 0 1 1-18 0M16 8l-3 6-5 2 3-6z",
    12: "M3 8h6v8H3zM15 8h6v8h-6zM9 12h6M6 4v4m12 8v4",
    11: "M6 12V5a1.5 1.5 0 0 1 3 0v5-7a1.5 1.5 0 0 1 3 0v7-6a1.5 1.5 0 0 1 3 0v6-3a1.5 1.5 0 0 1 3 0v9a6 6 0 0 1-6 6H9l-7-9a1.6 1.6 0 0 1 2.5-2z",
}
_DOWNLOAD = "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5"
_USER = "M8 8a4 4 0 1 1 8 0 4 4 0 1 1-8 0M4 21a8 8 0 0 1 16 0"
_STATION = "M3 4h18v13H3zM12 17v4m-4 0h8"
_PANEL = "M3 3h18v18H3zM10 3v18M16 9l-3 3 3 3"
_ADD = "M5 12h14M12 5v14"


def line_icon(path, normal="#5e7496", active="#315ee6"):
    icon = QIcon()
    for state, color in ((QIcon.State.Off, normal), (QIcon.State.On, active)):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            f'<path d="{path}" fill="none" stroke="{color}" stroke-width="1.8" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        )
        pixmap = QPixmap(48, 48)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        QSvgRenderer(QByteArray(svg.encode())).render(painter)
        painter.end()
        icon.addPixmap(pixmap, QIcon.Mode.Normal, state)
    return icon


def style_header_icons(station, firmware, updates, account):
    station.setIcon(line_icon(_STATION, "#273853"))
    firmware.setIcon(line_icon(_DOWNLOAD, "#315ee6"))
    updates.setIcon(line_icon(_DOWNLOAD))
    account.setIcon(line_icon(_USER))


class ContextLabel(QLabel):
    """Compact sample/module fields. Long identifiers remain available in a tooltip."""

    def __init__(self, text):
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(56)
        self.setObjectName("headerContext")
        self.setText(text)

    def setText(self, text):
        if self.toolTip() != text:
            self.setToolTip(text)
            self.setAccessibleName(text)
            self._fit()

    def _display_name(self):
        original = self.toolTip()
        if original in {"当前样机：未填写", "当前模块：未配置"}:
            return original[2:]
        return original.partition("：")[2] or original

    def _fit(self):
        value = self._display_name()
        super().setText(
            self.fontMetrics().elidedText(
                value, Qt.TextElideMode.ElideMiddle, max(self.width(), 1)
            )
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def sizeHint(self):
        size = super().sizeHint()
        value = self._display_name()
        size.setWidth(self.fontMetrics().horizontalAdvance(value) + 4)
        return size


class SafetyStrip(QFrame):
    """Keep physical-stop guidance visible. Active faults use the entire next row."""

    def __init__(self, warning, fault):
        super().__init__()
        self.setObjectName("safetyStrip")
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(18, 0, 18, 0)
        self._layout.setSpacing(0)
        self._layout.setColumnStretch(0, 1)
        self._fault = fault
        self._warning = warning
        fault.objectNameChanged.connect(self._place)
        self._place(fault.objectName())

    def _place(self, name):
        self._layout.removeWidget(self._fault)
        self._layout.removeWidget(self._warning)
        error = name == "faultBarError"
        self._layout.addWidget(self._warning, 0, 0, 1, 2 if error else 1)
        if error:
            self._layout.addWidget(self._fault, 1, 0, 1, 2)
        else:
            self._layout.addWidget(self._fault, 0, 1)


class NavigationRail(QFrame):
    """Collapsing never changes selection, button identities or keyboard access."""

    def __init__(self, group, new_window_button):
        super().__init__()
        self.setObjectName("sideNavigation")
        self._compact = False
        self._short = None
        self._collapsed = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 8)
        outer.setSpacing(3)
        self._brand = QFrame()
        self._brand.setObjectName("brand")
        brand = QHBoxLayout(self._brand)
        brand.setContentsMargins(10, 0, 10, 0)
        brand.setSpacing(10)
        self._logo = QLabel()
        self._logo.setObjectName("brandLogo")
        pixmap = QPixmap(str(Path(__file__).parent / "assets" / "robo_party_logo.png"))
        if not pixmap.isNull():
            self._logo.setPixmap(
                pixmap.scaled(
                    94,
                    34,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            self._logo.setText("ROBO PARTY")
        brand.addStretch()
        brand.addWidget(self._logo)
        self._divider = QFrame()
        self._divider.setObjectName("headerDivider")
        self._divider.setFixedSize(1, 19)
        brand.addWidget(self._divider)
        title = QLabel("PLC")
        title.setObjectName("brandTitle")
        title.setToolTip("可靠性测试上位机")
        brand.addWidget(title)
        brand.addStretch()
        outer.addWidget(self._brand)

        scroll = QScrollArea()
        scroll.setObjectName("railScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        outer.addWidget(scroll, 1)
        pane = QWidget()
        pane.setObjectName("railItems")
        scroll.setWidget(pane)
        items = QVBoxLayout(pane)
        items.setContentsMargins(9, 0, 9, 0)
        items.setSpacing(2)
        self._sections = []
        self._actions = []
        for name, ids in (
            ("台架测试", (0, 1, 2, 3)),
            ("电机与参数", (12, 4, 5, 6)),
            ("验证与诊断", (7, 9, 8, 10, 11)),
        ):
            section = QLabel(name)
            section.setObjectName("navSectionLabel")
            self._sections.append(section)
            items.addWidget(section)
            for index in ids:
                button = group.button(index)
                self._prepare(button, _NAV_PATHS[index])
                items.addWidget(button)
        items.addStretch(1)

        foot = QVBoxLayout()
        foot.setContentsMargins(9, 4, 9, 0)
        foot.setSpacing(6)
        outer.addLayout(foot)
        new_window_button.setObjectName("newStationWindow")
        new_window_button.setText("新开窗口")
        self._prepare(new_window_button, _ADD)
        foot.addWidget(new_window_button)
        self.toggle = QPushButton("收起导航")
        self.toggle.setObjectName("railToggle")
        self.toggle.setCheckable(True)
        self._prepare(self.toggle, _PANEL)
        self.toggle.toggled.connect(self._update_width)
        foot.addWidget(self.toggle)
        self._update_width()
        self._set_short(False)

    def _prepare(self, button, path):
        button.setIcon(line_icon(path, "#b6c7e1", "white"))
        button.setIconSize(QSize(18, 18))
        button.setToolTip(button.text())
        button.setAccessibleName(button.text())
        self._actions.append(button)

    def set_compact(self, compact):
        self._compact = compact
        self._update_width()

    def _update_width(self):
        collapsed = self._compact or self.toggle.isChecked()
        self.toggle.setVisible(not self._compact)
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self.setFixedWidth(62 if collapsed else 188)
        for widget in [*self._sections, self._logo, self._divider]:
            widget.setVisible(not collapsed)
        for button in self._actions:
            button.setText(
                ""
                if collapsed
                else "收起导航"
                if button == self.toggle
                else button.accessibleName()
            )
            button.setProperty("iconOnly", collapsed)
            if button.isVisible():
                button.style().unpolish(button)
                button.style().polish(button)
        self.toggle.setToolTip("展开导航" if collapsed else "收起导航")
        self.toggle.setAccessibleName(self.toggle.toolTip())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._set_short(event.size().height() < 800)

    def _set_short(self, short):
        if self._short == short:
            return
        self._short = short
        self._brand.setFixedHeight(52 if short else 62)
        for section in self._sections:
            section.setFixedHeight(26 if short else 36)
        for button in self._actions:
            height = 32 if short else 39
            button.setStyleSheet(f"min-height: {height}px; max-height: {height}px;")
