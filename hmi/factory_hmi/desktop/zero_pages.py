"""Select a zeroing page using actual station configuration, never guessed wiring."""

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from scripts.rp1_limb_common import limb_joint_names

from .case_filter import limb_label
from .rp_zero_dialog import open_rp_zero


class ZeroPreview(QDialog):
    """No control actions or hardware access before applying a station."""

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        outer = QVBoxLayout(self)
        heading = QLabel("电机标零")
        heading.setObjectName("pageHeading")
        outer.addWidget(heading)
        card = QFrame()
        card.setObjectName("contentCard")
        outer.addWidget(card, 1)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.notice = QLabel()
        self.notice.setObjectName("zeroWarning")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.title = QLabel()
        self.title.setObjectName("sectionTitle")
        toolbar = QHBoxLayout()
        toolbar.addWidget(self.title, 1)
        button = QPushButton("打开模块参数")
        button.clicked.connect(self.configure)
        toolbar.addWidget(button)
        self.all_button = QPushButton("一键标零全部关节")
        self.all_button.setObjectName("criticalOutlineButton")
        self.all_button.setEnabled(False)
        toolbar.addWidget(self.all_button)
        layout.addLayout(toolbar)
        self.table = QTableWidget(0, 7)
        self.table.setObjectName("zeroTable")
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(42)
        self.table.setHorizontalHeaderLabels(
            ["关节", "电机类型", "配置 ID", "型号", "当前角度(°)", "故障码", "操作"]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        self.finished.connect(host._restore_page_navigation)

    def configure(self):
        self.close()
        self.host._show_module_config_dialog()

    def refresh(self):
        host = self.host
        limb = host._selected_limb()
        family = host.motor_family.currentData()
        model = host.config_motor_table
        if host._config_preview and model.rowCount():
            rows = [
                [
                    model.item(i, j).text() if model.item(i, j) else "—"
                    for j in (1, 3, 2, 4)
                ]
                for i in range(model.rowCount())
            ]
            family = " / ".join(sorted({row[1] for row in rows}))
        else:
            rows = [[name, family, "—", "—"] for name in limb_joint_names(limb)]
        self.title.setText(
            f"{limb_label(limb)}   ·   {family}   ·   {len(rows)} 个关节"
        )
        self.setWindowTitle("电机标零  ·  配置预览")
        self.notice.setText(
            "仅预览，尚未应用。请核对模块参数、应用配置、连接 CAN 并扫描电机。\n"
            + (
                "自研电机标零后需要重新上电复核。"
                if "RP" in family
                else "雷赛电机支持单关节和全部关节标零。"
            )
        )
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, value in enumerate([*row, "—", "—"]):
                self.table.setItem(i, j, QTableWidgetItem(value))
            disabled = QPushButton("标零")
            disabled.setEnabled(False)
            self.table.setCellWidget(i, 6, disabled)
        self.resize(980, min(680, 270 + 42 * len(rows)))


def show_zero_page(host):
    snap = host._last_snapshot
    motors = snap.get("configured_motors") or []
    chain = snap.get("chain")
    if chain:
        host.zero_dialog.hide()
        # Never trigger a chain write from a navigation click.
        host.chain_nav_button.click()
        if chain.get("motor_type") == "RP" and not chain.get("scan_only"):
            selected = host.chain_page._selected()
            if selected and host.chain_page.zero.isEnabled():
                host.chain_page._zero()
                return
        host.chain_page.message.setText(
            "按实际接线接入并勾选电机 ID，再点击标零。串联测试不关联样机。"
        )
        return
    if not motors:
        host.zero_dialog.hide()
        if not hasattr(host, "zero_preview"):
            host.zero_preview = ZeroPreview(host)
        host.zero_preview.refresh()
        dialog = host.zero_preview
    elif all(m.get("motor_type") == "RP" for m in motors):
        host.zero_dialog.hide()
        open_rp_zero(host, snap, [m["index"] for m in motors])
        return
    else:
        dialog = host.zero_dialog
        limb = (snap.get("station") or {}).get("limb")
        family = "混合配置" if host._has_rp(snap) else "雷赛 LRO"
        dialog.setWindowTitle(f"电机标零  ·  {limb_label(limb)}  ·  {family}")
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    if not motors and not host._config_preview and not host._preview_pending:
        host._preview_config()
