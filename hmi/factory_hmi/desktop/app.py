"""PySide6 operator desktop for the factory ageing gateway."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
import time
import uuid
from datetime import datetime, time as day_time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from PySide6.QtCore import (
        QObject,
        QDate,
        QRunnable,
        QThreadPool,
        QTimer,
        Qt,
        QUrl,
        Signal,
        Slot,
    )
    from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPixmap
    from PySide6.QtNetwork import QNetworkProxy, QNetworkReply, QNetworkRequest
    from PySide6.QtWebSockets import QWebSocket
    from PySide6.QtWidgets import (
        QAbstractItemView,
        QAbstractSpinBox,
        QApplication,
        QButtonGroup,
        QCheckBox,
        QComboBox,
        QDialog,
        QDateEdit,
        QDialogButtonBox,
        QDoubleSpinBox,
        QFileDialog,
        QFormLayout,
        QFrame,
        QGridLayout,
        QGroupBox,
        QHBoxLayout,
        QInputDialog,
        QHeaderView,
        QLabel,
        QLayout,
        QLineEdit,
        QMainWindow,
        QMessageBox,
        QPushButton,
        QRadioButton,
        QScrollArea,
        QSizePolicy,
        QSlider,
        QSpinBox,
        QStackedWidget,
        QStatusBar,
        QTableView,
        QTableWidget,
        QTableWidgetItem,
        QTextEdit,
        QVBoxLayout,
        QWidget,
    )
except ModuleNotFoundError as exc:
    if exc.name and exc.name.startswith("PySide6"):
        raise ImportError(
            "PySide6 is required for the factory desktop client; "
            "install it with: python -m pip install PySide6",
            name=exc.name,
        ) from exc
    raise

from factory_hmi.core.fault_response import disable_result_text
from factory_hmi.client import GatewayClient, GatewayError, GatewayHTTPError, is_loopback_gateway
from factory_hmi.core.factory_quality import execution_check_values, format_quality_value, quality_status_label
from factory_hmi.desktop.device_tools_page import DeviceToolsPage
from factory_hmi.desktop.lease_heartbeat import LeaseHeartbeat
from factory_hmi.desktop.feedback_freshness import (
    DISPLAY_STALE_S, STATUS_SILENCE_S, feedback_age_s, finite_number, snapshot_key,
)
from factory_hmi.desktop.diagnostics_page import DiagnosticsPage
from factory_hmi.desktop.module_limit_panel import ModuleLimitPanel
from PySide6.QtWidgets import QTabWidget
from factory_hmi.desktop.case_filter import (
    LIMB_LABELS,
    OTHER_CASE,
    limb_label,
    profile_at_bench,
    profile_matches_limb,
    start_decision,
)
from factory_hmi.desktop.sample_selector import SampleSelector
from factory_hmi.desktop.site_exit import request_site_exit, site_exit_command
from factory_hmi.desktop.operator_review import analysis_text, measured_lines, review_package
from factory_hmi.desktop.table_models import (
    GridTableModel,
    ZeroButtonDelegate,
    ZeroTableModel,
)
from factory_hmi.desktop.quick_page import QuickVerificationPage
from factory_hmi.desktop.plc_page import PlcCabinetPage
from factory_hmi.desktop.theme import apply_theme, set_tone
from factory_hmi.desktop.update_commands import validated_package_path
from factory_hmi.plc.faults import cabinet_fault_messages
from factory_hmi.execution_history import SYNC_LABELS, display_code, instant


CAN_RECEIPT_TIMEOUT_S = 135
CAN_RECEIPT_APPEARANCE_S = 5
CAN_EVIDENCE_TTL_S = 2.5


class WorkerSignals(QObject):
    succeeded = Signal(object)
    failed = Signal(object)
    finished = Signal()


class RestWorker(QRunnable):
    """Execute one synchronous gateway operation away from the UI thread."""

    def __init__(self, operation: Callable[[], Any]) -> None:
        super().__init__()
        self.operation = operation
        self.signals = WorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.operation()
        except Exception as exc:  # The UI must display all transport failures.
            try:
                self.signals.failed.emit(exc)
            except RuntimeError:
                # The window may close while a network request completes.
                pass
        else:
            try:
                self.signals.succeeded.emit(result)
            except RuntimeError:
                pass
        finally:
            try:
                self.signals.finished.emit()
            except RuntimeError:
                pass


class PageStack(QStackedWidget):
    """Compatibility wrapper retaining page labels without a duplicate tab bar."""

    def addTab(self, widget: QWidget, _label: str) -> int:
        return self.addWidget(widget)


class FactoryMainWindow(QMainWindow):
    MOTOR_COLUMNS = (
        "关节",
        "ID",
        "CAN",
        "固件版本",
        "读取状态",
        "软件 / 硬件 / 协议（0x1E）",
        "协议确认",
        "目标(°)",
        "实际(°)",
        "误差(°)",
        "速度(°/s)",
        "力矩(N·m)",
        "温度(°C)",
        "母线电压(V)",
        "母线电流(A)",
        "error_id",
        "软件诊断",
        "反馈延迟(s)",
        "Iq 电流(A)",
        "驱动状态",
        "反馈头",
        "实测Kt(N·m/A)",
    )
    ZERO_COLUMNS = (
        "关节",
        "ID",
        "CAN",
        "当前角度(°)",
        "error_id",
        "操作",
    )
    CONFIG_MOTOR_COLUMNS = (
        "序号",
        "关节",
        "电机 ID",
        "电机类型",
        "型号",
        "零偏",
        "Kp",
        "Kd",
        "方向",
    )
    CAN_BINDING_COLUMNS = (
        "总线组",
        "电机数",
        "CAN 接口",
        "模式",
        "仲裁波特率",
        "数据波特率",
        "当前状态",
    )

    def __init__(self, gateway_url: str, *, operator_token: str | None = None,
                 new_window_fd: int | None = None) -> None:
        super().__init__()
        self.client = GatewayClient(
            gateway_url,
            operator_token=operator_token,
        )
        self.pool = QThreadPool.globalInstance()
        self._workers: set[RestWorker] = set()
        self._closing = False
        self._new_window_fd = new_window_fd
        self._close_reply: QNetworkReply | None = None
        self._close_verified = False
        self._station_release_blocked = False
        self._site_exit_pending = False
        self._close_timer = QTimer(self)
        self._close_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._close_timer.setSingleShot(True)
        self._close_timer.setInterval(10_000)
        self._close_timer.timeout.connect(self._station_close_timed_out)
        self._configured = False
        self._motor_fault_reset_pending = False
        self._motor_discovery_pending = False
        self._motor_enable_pending = False
        self._trajectory_imported = False
        self._preflight_ok = False
        self._preflight_pending = False
        self._default_return_pending = False
        self._can_connected = False
        self._can_command_id: str | None = None
        self._can_command_generation: int | None = None
        self._can_command_checking = False
        self._can_command_status = ""
        self._can_command_detail = ""
        self._can_command_started = 0.0
        self._can_evidence: Mapping[str, Any] | None = None
        self._can_evidence_revision: str | None = None
        self._can_status_expires_at: float | None = None
        self._can_command_timer = QTimer(self)
        self._can_command_timer.setInterval(700)
        self._can_command_timer.timeout.connect(self._poll_can_command)
        self._motors_discovered = False
        self._motors_enabled = False
        self._motor_disable_pending = False
        self._connected = False
        self._lease_enabled = False
        self._ws_connected = False
        self._last_ws_status_at: float | None = None
        self._ws_status_generation = 0
        self._telemetry_snapshot_key: tuple | None = None
        self._telemetry_received_at: float | None = None
        self._feedback_expired_locally = False
        self._snapshot_pending = False
        self._snapshot_retry_at = 0.0
        self._heartbeat_pending = False
        self._lease_heartbeat = LeaseHeartbeat(self.client, lambda: self._lease_enabled, self)
        self._lease_heartbeat.failed.connect(self._lease_heartbeat_failed)
        self._preflight_recheck_after_reset = False
        self._configuration_pending = False
        self._active_limb: str | None = None
        self._last_snapshot: dict[str, Any] = {}
        self._last_motor_fault_snapshot: dict[str, Any] = {}
        self._last_plc_fault_snapshot: dict[str, Any] = {}
        self._last_trajectory: dict[str, Any] = {}
        self._config_preview: dict[str, Any] = {}
        self._available_can: list[dict[str, Any]] = []
        self._compact_layout: bool | None = None
        self._manual_mode_active = False
        self._manual_starting = False
        self._manual_command_pending = False
        self._manual_command_queued = False
        self._manual_stop_requested = False
        self._zero_selected_index: int | None = None
        self._zero_selected_label = ""
        self._zero_operation_pending = False
        self._execution_history: list[dict[str, Any]] = []
        self._history_generation = 0
        self._history_offset = 0
        self._history_total = 0
        self._history_filters: dict[str, str] = {}
        self._history_export_pending = False
        self._execution_summary_loading = False
        self._submission_review_loading = False
        self._local_correction_pending = False
        self._local_correction_generation = 0
        self._platform_operator = ""
        self._platform_profiles: list[dict[str, Any]] = []
        self._platform_cases: list[dict[str, Any]] = []
        self._platform_catalog_loaded = False
        self._platform_stations: list[dict[str, Any]] = []
        self._platform_samples: list[dict[str, Any]] = []
        self._samples_online = False
        self._samples_checked_at = 0.0
        self._samples_pending = False
        self._update_pending = False
        self._update_download_pending = False
        self._update_generation = 0

        app_icon = Path(__file__).resolve().parent / "assets" / "rp1-factory-hmi.png"
        if app_icon.is_file():
            self.setWindowIcon(QIcon(str(app_icon)))
        self.setWindowTitle("可靠性测试上位机")
        self.resize(1480, 900)
        self.setMinimumSize(760, 620)
        self._build_ui()
        self._apply_style()
        self._apply_responsive_layout(False)
        self._setup_network()
        self.robot_id.textChanged.connect(lambda _text: self._platform_case_changed(self.platform_case_code.currentIndex()))
        self.sample_timer = QTimer(self)
        self.sample_timer.setInterval(5000)
        self.sample_timer.timeout.connect(self._refresh_platform_samples)
        self.sample_timer.start()

        self._run_rest("检查网关", self.client.health, self._health_received)
        self._refresh_can_interfaces()
        self._refresh_execution_history()
        self._refresh_platform_options()
        self._refresh_local_bench()

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("appRoot")
        root_layout = QVBoxLayout(root)
        root_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        header = QWidget()
        header.setObjectName("appHeader")
        header.setFixedHeight(116)
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(22, 8, 22, 8)
        header_layout.setSpacing(8)
        header_layout.addLayout(self._build_platform_login_row())

        logo = QLabel()
        logo.setObjectName("brandLogo")
        logo_path = Path(__file__).resolve().parent / "assets" / "robo_party_logo.png"
        logo_pixmap = QPixmap(str(logo_path))
        if not logo_pixmap.isNull():
            logo.setPixmap(
                logo_pixmap.scaled(
                    122,
                    40,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        logo.setFixedSize(122, 40)
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        divider = QFrame()
        divider.setObjectName("headerDivider")
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFixedHeight(34)
        title = QLabel("可靠性测试上位机")
        title.setObjectName("pageTitle")
        self.header_module_label = QLabel("当前模块：未配置")
        self.header_module_label.setObjectName("headerContext")
        self.header_robot_label = QLabel("当前样机：未填写")
        self.header_robot_label.setObjectName("headerContext")
        self.gateway_label = QLabel(f"服务：{self.client.base_url}")
        self.gateway_label.setObjectName("headerMuted")
        self.connection_badge = QLabel("● 网关连接中")
        self.connection_badge.setObjectName("statusWarning")
        brand_row = QHBoxLayout()
        brand_row.setSpacing(16)
        brand_row.addWidget(logo)
        brand_row.addWidget(divider)
        brand_row.addWidget(title)
        brand_row.addSpacing(10)
        brand_row.addWidget(self.header_module_label)
        brand_row.addWidget(self.header_robot_label)
        brand_row.addStretch(1)
        brand_row.addWidget(self.gateway_label)
        brand_row.addWidget(self.connection_badge)
        header_layout.addLayout(brand_row)
        root_layout.addWidget(header)

        body = QWidget()
        body.setObjectName("appBody")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(24, 14, 24, 12)
        body_layout.setSpacing(10)

        self.emergency_warning = QLabel(
            "⚠ 软件失能不能替代物理急停！出现人员或设备危险时，立即按下物理急停按钮。"
        )
        self.emergency_warning.setObjectName("emergencyWarning")
        self.emergency_warning.setMinimumHeight(36)
        self.emergency_warning.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body_layout.addWidget(self.emergency_warning)

        self.global_fault = QLabel("●  全局故障：无")
        self.global_fault.setObjectName("faultBarOk")
        self.global_fault.setMinimumHeight(32)
        self.global_fault.setWordWrap(True)
        body_layout.addWidget(self.global_fault)
        self.site_exit_button = QPushButton("现场隔离后退出上位机")
        self.site_exit_button.setObjectName("criticalOutlineButton")
        self.site_exit_button.clicked.connect(self._confirm_site_exit)
        self.site_exit_button.hide()
        body_layout.addWidget(self.site_exit_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self.tabs = PageStack()
        self.tabs.setObjectName("mainTabs")
        self.tabs.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Ignored,
        )
        self.tabs.setMinimumSize(0, 0)
        configuration_page = self._build_operation_page()
        aging_page = self._build_aging_page()
        manual_page = self._build_manual_control_page()
        self.plc_page = PlcCabinetPage(
            self.client,
            self._run_rest,
            lambda: self._platform_operator or "local-operator",
        )
        self.plc_page.snapshot_changed.connect(self._render_plc_fault)
        self._build_config_dialog()
        self._build_motor_dialog()
        self._build_zero_dialog()
        self.tabs.addTab(configuration_page, "样机配置与连接")
        self.tabs.addTab(
            self._wrap_workspace_page(aging_page, "agingPageScroll"),
            "老化测试",
        )
        self.tabs.addTab(
            self._wrap_workspace_page(manual_page, "manualPageScroll"),
            "关节控制",
        )
        self.tabs.addTab(
            self._wrap_workspace_page(self.plc_page, "plcPageScroll"),
            "PLC 配电柜",
        )
        self.quick_page = QuickVerificationPage(self.client, self._run_rest, self._render_snapshot, self,
                                                execution_context=self._execution_start_context,
                                                sample_validator=self._quick_sample_allowed)
        self.tabs.addTab(self._wrap_workspace_page(self.quick_page, "quickPageScroll"), "工厂快速验证")
        self.diagnostics_page = DiagnosticsPage(self.client, self)
        self.tabs.addTab(self.diagnostics_page, "诊断助手")
        self.module_limit_panel = ModuleLimitPanel(self)
        self.tabs.addTab(self._wrap_workspace_page(self.module_limit_panel, "moduleLimitScroll"), "姿态验证")
        self.imu_page = DeviceToolsPage("imu", self.client, self._run_rest, lambda: self._last_snapshot, self)
        self.dexhand_page = DeviceToolsPage("dexhand", self.client, self._run_rest, lambda: self._last_snapshot, self)
        self._device_close_pending = False
        for page, label in ((self.imu_page, "IMU 初始化与检查"), (self.dexhand_page, "灵巧手测试")):
            page.changed.connect(self._devices_changed)
            self.tabs.addTab(self._wrap_workspace_page(page, "deviceToolsScroll"), label)
        body_layout.addWidget(self.tabs, 1)

        shell = QWidget()
        shell.setObjectName("pageWorkspace")
        shell_layout = QHBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)
        shell_layout.addWidget(self._build_side_navigation())
        shell_layout.addWidget(body, 1)
        root_layout.addWidget(shell, 1)
        self.setCentralWidget(root)

        status = QStatusBar()
        status.setObjectName("appStatusBar")
        status.setFixedHeight(24)
        self._close_status = QLabel(status)
        self._close_status.hide()
        status.addPermanentWidget(self._close_status)
        self.setStatusBar(status)
        self.statusBar().showMessage("正在连接网关…")

    @staticmethod
    def _wrap_workspace_page(page: QWidget, object_name: str) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setObjectName(object_name)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setWidget(page)
        return scroll

    def _build_side_navigation(self) -> QFrame:
        navigation = QFrame()
        navigation.setObjectName("sideNavigation")
        navigation.setFixedWidth(216)
        layout = QVBoxLayout(navigation)
        layout.setContentsMargins(12, 18, 12, 14)
        layout.setSpacing(6)

        section = QLabel("功能导航")
        section.setObjectName("navSectionLabel")
        layout.addWidget(section)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self._nav_buttons: list[QPushButton] = []
        entries = (
            ("样机配置与连接", lambda: self._select_main_page(0)),
            ("老化测试", lambda: self._select_main_page(1)),
            ("关节控制", lambda: self._select_main_page(2)),
            ("PLC 配电柜", lambda: self._select_main_page(3)),
            ("电机监控", self._show_motor_dialog),
            ("电机标零", self._show_zero_dialog),
            ("模块参数", self._show_module_config_dialog),
        )
        for index, (label, handler) in enumerate(entries):
            if index == 4:
                separator = QFrame()
                separator.setObjectName("navSeparator")
                separator.setFrameShape(QFrame.Shape.HLine)
                layout.addSpacing(8)
                layout.addWidget(separator)
                layout.addSpacing(8)
            button = QPushButton(label)
            button.setObjectName("navButton")
            button.setCheckable(True)
            button.clicked.connect(handler)
            self._nav_group.addButton(button, index)
            self._nav_buttons.append(button)
            layout.addWidget(button)
        self.quick_nav_button = QPushButton("工厂快速验证")
        self.quick_nav_button.setObjectName("navButton")
        self.quick_nav_button.setCheckable(True)
        self._nav_group.addButton(self.quick_nav_button, 7)
        self.quick_nav_button.clicked.connect(lambda: self._select_main_page(4))
        layout.addWidget(self.quick_nav_button)
        self.limit_block_nav_button = QPushButton("姿态验证")
        self.limit_block_nav_button.setObjectName("navButton")
        self.limit_block_nav_button.setCheckable(True)
        self._nav_group.addButton(self.limit_block_nav_button, 9)
        self.limit_block_nav_button.clicked.connect(lambda: self._select_main_page(6))
        layout.addWidget(self.limit_block_nav_button)
        self.diagnostics_nav_button = QPushButton("诊断助手")
        self.diagnostics_nav_button.setObjectName("navButton")
        self.diagnostics_nav_button.setCheckable(True)
        self._nav_group.addButton(self.diagnostics_nav_button, 8)
        self.diagnostics_nav_button.clicked.connect(lambda: self._select_main_page(5))
        layout.addWidget(self.diagnostics_nav_button)
        self.device_nav_buttons = []
        for index, label in ((7, "IMU 初始化与检查"), (8, "灵巧手测试")):
            button = QPushButton(label)
            button.setObjectName("navButton")
            button.setCheckable(True)
            self._nav_group.addButton(button, index + 3)
            button.clicked.connect(lambda checked=False, i=index: self._select_main_page(i))
            self.device_nav_buttons.append(button)
            layout.addWidget(button)
        self.new_window_button = QPushButton("＋ 新开窗口")
        self.new_window_button.setObjectName("outlineButton")
        self.new_window_button.clicked.connect(self._new_module_window)
        layout.addSpacing(12)
        layout.addWidget(self.new_window_button)
        self._nav_buttons[0].setChecked(True)
        self.tabs.currentChanged.connect(self._sync_nav_to_tab)
        self.module_config_dialog.finished.connect(self._restore_page_navigation)
        self.motor_dialog.finished.connect(self._restore_page_navigation)
        self.zero_dialog.finished.connect(self._restore_page_navigation)
        layout.addStretch(1)
        return navigation

    def _select_main_page(self, index: int) -> None:
        self.tabs.setCurrentIndex(index)
        self._sync_nav_to_tab(index)

    def _sync_nav_to_tab(self, index: int) -> None:
        if hasattr(self, "device_nav_buttons") and index in {7, 8}:
            self.device_nav_buttons[index - 7].setChecked(True)
        if hasattr(self, "limit_block_nav_button") and index == 6:
            self.limit_block_nav_button.setChecked(True)
        if hasattr(self, "diagnostics_nav_button") and index == 5:
            self.diagnostics_nav_button.setChecked(True)
        if hasattr(self, "quick_nav_button") and index == 4:
            self.quick_nav_button.setChecked(True)
        if hasattr(self, "_nav_buttons") and 0 <= index < 4:
            self._nav_buttons[index].setChecked(True)

    def _activate_dialog_navigation(self, index: int) -> None:
        if hasattr(self, "_nav_buttons") and 0 <= index < len(self._nav_buttons):
            self._nav_buttons[index].setChecked(True)

    def _restore_page_navigation(self, _result: int = 0) -> None:
        self._sync_nav_to_tab(self.tabs.currentIndex())

    def _build_legacy_operation_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(12)

        heading = QLabel("样机配置与连接")
        heading.setObjectName("pageHeading")
        description = QLabel(
            "配置样机与模块参数，按既定顺序完成 CAN 连接、电机扫描和安全使能。"
        )
        description.setObjectName("pageDescription")
        page_layout.addWidget(heading)
        page_layout.addWidget(description)

        scroll = QScrollArea()
        scroll.setObjectName("operationScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        content = QWidget()
        content.setObjectName("operationContent")
        layout = QGridLayout(content)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setHorizontalSpacing(12)
        layout.setVerticalSpacing(12)
        layout.setColumnStretch(0, 1)
        layout.setColumnStretch(1, 1)
        layout.setRowStretch(0, 1)
        layout.setRowStretch(1, 1)
        layout.setRowStretch(2, 1)

        expanding = QSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )

        configure_group = QGroupBox("1  选择总成和样机")
        configure_group.setObjectName("workflowCard")
        configure_group.setMinimumHeight(154)
        configure_group.setSizePolicy(expanding)
        configure_form = QFormLayout(configure_group)
        configure_form.setContentsMargins(8, 6, 8, 6)
        configure_form.setHorizontalSpacing(8)
        configure_form.setVerticalSpacing(5)
        configure_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )
        configure_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        configure_form.setLabelAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        config_row = QHBoxLayout()
        self.config_path = QLineEdit()
        self.config_path.setPlaceholderText("选择电机 YAML 配置")
        self.config_path.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        browse_config = QPushButton("导入 YAML…")
        browse_config.setToolTip("选择本机 YAML 后上传至网关，并自动识别电机参数。")
        browse_config.clicked.connect(self._choose_config)
        config_row.addWidget(self.config_path, 1)
        config_row.addWidget(browse_config)
        self.limb = QComboBox()
        self.limb.setEditable(True)
        self.limb.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.limb.addItems(
            (
                "left_arm",
                "right_arm",
                "left_short_arm",
                "right_short_arm",
                "left_leg",
                "right_leg",
                "left_short_leg",
                "right_short_leg",
                "waist_hip",
                "biped_waist",
                "upper_body",
            )
        )
        self.limb.currentTextChanged.connect(self._suggest_config)
        self.robot_id = SampleSelector()
        self.robot_id.setPlaceholderText("模块编号或 SN（必填，保留前导零）")
        self.robot_id.textChanged.connect(
            lambda value: self.header_robot_label.setText(
                f"当前样机：{value.strip() or '未填写'}"
            )
        )
        self.robot_id.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.backend = QComboBox()
        self.backend.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.backend.addItem("真机", "motors_py")
        self.backend.addItem("仿真", "fake")
        self.configure_button = QPushButton("应用配置")
        self.configure_button.setObjectName("primaryButton")
        self.configure_button.setMinimumWidth(118)
        self.configure_button.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.configure_button.clicked.connect(self._configure)
        configure_form.addRow("网关配置路径", config_row)
        configure_form.addRow("总成", self.limb)
        configure_form.addRow("样机编号", self.robot_id)
        backend_row = QHBoxLayout()
        backend_row.setSpacing(8)
        backend_row.addWidget(self.backend, 1)
        backend_row.addWidget(self.configure_button)
        configure_form.addRow("后端", backend_row)
        self._suggest_config(self._selected_limb())

        connect_group = QGroupBox("2  CAN、电机发现与使能")
        connect_group.setObjectName("workflowCard")
        connect_group.setMinimumHeight(116)
        connect_group.setSizePolicy(expanding)
        connect_layout = QVBoxLayout(connect_group)
        connect_layout.setContentsMargins(8, 6, 8, 6)
        connect_layout.setSpacing(6)
        self.can_status_label = QLabel("CAN：未连接 | 电机：未发现 | 使能：否")
        self.can_status_label.setObjectName("infoPanel")
        self.can_status_label.setWordWrap(True)
        self.can_status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        button_grid = QGridLayout()
        button_grid.setHorizontalSpacing(8)
        button_grid.setVerticalSpacing(8)
        button_grid.setColumnStretch(0, 1)
        button_grid.setColumnStretch(1, 1)
        button_grid.setColumnStretch(2, 1)
        button_grid.setColumnStretch(3, 1)
        self.can_connect_button = QPushButton("1. 连接 CAN")
        self.can_connect_button.setObjectName("primaryButton")
        self.can_connect_button.setEnabled(False)
        self.can_connect_button.clicked.connect(self._connect_can)
        self.discover_button = QPushButton("2. 连接/扫描电机")
        self.discover_button.setEnabled(False)
        self.discover_button.clicked.connect(self._discover_motors)
        self.enable_motors_button = QPushButton("3. 确认并使能电机")
        self.enable_motors_button.setEnabled(False)
        self.enable_motors_button.clicked.connect(self._enable_motors)
        self.disconnect_button = QPushButton("断开连接")
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.clicked.connect(self._disconnect)
        for button in (
            self.can_connect_button,
            self.discover_button,
            self.enable_motors_button,
            self.disconnect_button,
        ):
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Fixed,
            )
        button_grid.addWidget(self.can_connect_button, 0, 0)
        button_grid.addWidget(self.discover_button, 0, 1)
        button_grid.addWidget(self.enable_motors_button, 0, 2)
        button_grid.addWidget(self.disconnect_button, 0, 3)
        connect_hint = QLabel("使能前必须确认物理急停、安全回路、无人区和机构无干涉。")
        connect_hint.setObjectName("muted")
        connect_hint.setWordWrap(True)
        connect_layout.addWidget(self.can_status_label)
        connect_layout.addLayout(button_grid)
        connect_layout.addWidget(connect_hint)

        import_group = QGroupBox("3  导入轨迹")
        import_group.setObjectName("workflowCard")
        import_group.setMinimumHeight(154)
        import_group.setSizePolicy(expanding)
        import_layout = QVBoxLayout(import_group)
        import_layout.setContentsMargins(8, 6, 8, 6)
        import_layout.setSpacing(6)
        import_row = QHBoxLayout()
        self.trajectory_path = QLineEdit()
        self.trajectory_path.setReadOnly(True)
        self.trajectory_path.setPlaceholderText("先完成配置，再导入 .npz 轨迹")
        self.trajectory_path.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.import_button = QPushButton("选择轨迹…")
        self.import_button.setEnabled(False)
        self.import_button.clicked.connect(self._choose_trajectory)
        import_row.addWidget(self.trajectory_path, 1)
        import_row.addWidget(self.import_button)
        self.trajectory_info = QLabel("尚未导入轨迹")
        self.trajectory_info.setObjectName("infoPanel")
        self.trajectory_info.setWordWrap(True)
        self.trajectory_info.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.trajectory_info.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        import_layout.addLayout(import_row)
        import_layout.addWidget(self.trajectory_info, 1)

        preflight_group = QGroupBox("4  预检并进入 Armed")
        preflight_group.setObjectName("workflowCard")
        preflight_group.setMinimumHeight(116)
        preflight_group.setSizePolicy(expanding)
        preflight_layout = QHBoxLayout(preflight_group)
        preflight_layout.setContentsMargins(8, 6, 8, 6)
        preflight_layout.setSpacing(8)
        self.preflight_button = QPushButton("执行预检确认")
        self.preflight_button.setEnabled(False)
        self.preflight_button.setMinimumWidth(142)
        self.preflight_button.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        self.preflight_button.clicked.connect(self._confirm_preflight)
        self.preflight_result = QLabel("等待轨迹导入")
        self.preflight_result.setObjectName("infoPanel")
        self.preflight_result.setWordWrap(True)
        self.preflight_result.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.preflight_result.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        preflight_layout.addWidget(self.preflight_button)
        preflight_layout.addWidget(self.preflight_result, 1)

        start_group = QGroupBox("5  启动老化")
        start_group.setObjectName("workflowCard")
        start_group.setMinimumHeight(132)
        start_group.setSizePolicy(expanding)
        start_layout = QGridLayout(start_group)
        start_layout.setContentsMargins(8, 6, 8, 6)
        start_layout.setHorizontalSpacing(8)
        start_layout.setVerticalSpacing(4)
        start_layout.setColumnStretch(1, 2)
        start_layout.setColumnStretch(4, 1)
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.1, 5.0)
        self.speed.setSingleStep(0.05)
        self.speed.setValue(1.0)
        self.speed.setSuffix(" ×")
        self.speed.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.cycles = QSpinBox()
        self.cycles.setRange(1, 1_000_000)
        self.cycles.setValue(1)
        self.cycles.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.duration_hours = QDoubleSpinBox()
        self.duration_hours.setRange(0.01, 10_000.0)
        self.duration_hours.setDecimals(2)
        self.duration_hours.setValue(1.0)
        self.duration_hours.setSuffix(" 小时")
        self.duration_hours.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.duration_mode = QRadioButton("按测试时长")
        self.cycles_mode = QRadioButton("按循环次数")
        self.duration_mode.setChecked(True)
        self.duration_mode.toggled.connect(self._update_run_limit_mode)
        self.record = QCheckBox("记录")
        self.record.setToolTip("记录采集数据到本机。未选择平台档案时，无需平台登录或工位编号；选择档案时校验对应的平台信息。")
        self.record.setChecked(True)
        self.record_rate_hz = QSpinBox()
        self.record_rate_hz.setRange(1, 20)
        self.record_rate_hz.setValue(20)
        self.record_rate_hz.setSuffix(" Hz")
        self.record_rate_hz.setToolTip("记录频率使用控制线程缓存反馈，最高 20 Hz。")
        self.record.toggled.connect(self.record_rate_hz.setEnabled)
        self.test_id = QLineEdit()
        self.test_id.setPlaceholderText("开始运行后自动生成")
        self.test_id.setReadOnly(True)
        self.test_id.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.start_button = QPushButton("开始运行")
        self.start_button.setObjectName("startButton")
        self.start_button.setEnabled(False)
        self.start_button.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.start_button.clicked.connect(self._start_playback)
        start_layout.addWidget(QLabel("速度"), 0, 0)
        start_layout.addWidget(self.speed, 0, 1)
        start_layout.addWidget(self.record, 0, 2, 1, 3)
        start_layout.addWidget(self.duration_mode, 1, 0)
        start_layout.addWidget(self.duration_hours, 1, 1)
        start_layout.addWidget(self.cycles_mode, 1, 2)
        start_layout.addWidget(self.cycles, 1, 3, 1, 2)
        start_layout.addWidget(QLabel("测试单号"), 2, 0)
        start_layout.addWidget(self.test_id, 2, 1, 1, 4)
        start_layout.addWidget(self.start_button, 3, 0, 1, 5)
        self._update_run_limit_mode()

        controls_group = QGroupBox("运行控制")
        controls_group.setObjectName("workflowCard")
        controls_group.setMinimumHeight(132)
        controls_group.setSizePolicy(expanding)
        controls_layout = QGridLayout(controls_group)
        controls_layout.setContentsMargins(8, 6, 8, 6)
        controls_layout.setHorizontalSpacing(8)
        controls_layout.setVerticalSpacing(6)
        controls_layout.setColumnStretch(0, 1)
        controls_layout.setColumnStretch(1, 1)
        controls_layout.setColumnStretch(2, 1)
        controls_layout.setRowStretch(2, 1)
        self.pause_button = QPushButton("暂停")
        self.resume_button = QPushButton("继续")
        self.stop_button = QPushButton("结束当前测试")
        self.reset_button = QPushButton("回默认位")
        self.disable_button = QPushButton("软件失能")
        self.disable_button.setObjectName("dangerButton")
        self.pause_button.clicked.connect(
            lambda: self._command("暂停", self.client.playback_pause)
        )
        self.resume_button.clicked.connect(
            lambda: self._command("继续", self.client.playback_resume)
        )
        self.stop_button.clicked.connect(
            lambda: self._command("请求结束当前测试", self.client.playback_stop)
        )
        self.reset_button.clicked.connect(
            lambda: self._command("回默认位", self.client.playback_reset)
        )
        self.disable_button.clicked.connect(self._software_disable)
        for button in (
            self.pause_button,
            self.resume_button,
            self.stop_button,
            self.reset_button,
            self.disable_button,
        ):
            button.setEnabled(False)
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Fixed,
            )
        controls_layout.addWidget(self.pause_button, 0, 0)
        controls_layout.addWidget(self.resume_button, 0, 1)
        controls_layout.addWidget(self.stop_button, 0, 2)
        controls_layout.addWidget(self.reset_button, 1, 0)
        self.motor_fault_reset_button = QPushButton("复位电机故障")
        self.motor_fault_reset_button.setEnabled(False)
        self.motor_fault_reset_button.clicked.connect(self._reset_motor_fault)
        controls_layout.addWidget(self.motor_fault_reset_button, 1, 1)
        controls_layout.addWidget(self.disable_button, 1, 2)

        self._operation_grid = layout
        self._operation_cards = (
            configure_group,
            import_group,
            preflight_group,
            connect_group,
            start_group,
            controls_group,
        )

        # Match the approved reference: left 1/4/5, right 3/2/controls.
        layout.addWidget(configure_group, 0, 0)
        layout.addWidget(import_group, 0, 1)
        layout.addWidget(preflight_group, 1, 0)
        layout.addWidget(connect_group, 1, 1)
        layout.addWidget(start_group, 2, 0)
        layout.addWidget(controls_group, 2, 1)

        scroll.setWidget(content)
        page_layout.addWidget(scroll, 1)
        return page

    def _build_operation_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(12)

        heading = QLabel("样机配置与连接")
        heading.setObjectName("pageHeading")
        description = QLabel(
            "配置样机与模块参数，按既定顺序完成 CAN 连接、电机扫描和安全使能。"
        )
        description.setObjectName("pageDescription")
        page_layout.addWidget(heading)
        page_layout.addWidget(description)

        scroll = QScrollArea()
        scroll.setObjectName("operationScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        content = QWidget()
        content.setObjectName("operationContent")
        layout = QGridLayout(content)
        layout.setContentsMargins(0, 2, 0, 4)
        layout.setHorizontalSpacing(16)
        layout.setVerticalSpacing(16)
        layout.setColumnStretch(0, 1)
        layout.setColumnStretch(1, 1)

        steps = QLabel(
            "模块参数与 CAN 绑定  →  应用配置  →  连接 CAN  →  扫描电机  →  确认使能"
        )
        steps.setObjectName("workflowSteps")
        steps.setAlignment(Qt.AlignmentFlag.AlignCenter)
        steps.setWordWrap(True)
        self.workflow_steps = steps
        layout.addWidget(steps, 0, 0, 1, 2)

        module_group = QGroupBox("模块与样机")
        module_group.setObjectName("workflowCard")
        module_layout = QGridLayout(module_group)
        module_layout.setContentsMargins(16, 14, 16, 16)
        module_layout.setHorizontalSpacing(12)
        module_layout.setVerticalSpacing(10)
        module_layout.setColumnStretch(1, 2)
        module_layout.setColumnStretch(3, 2)

        self.limb = QComboBox()
        for key, label in LIMB_LABELS:
            self.limb.addItem(label, key)
        self.limb.currentIndexChanged.connect(lambda _index: self._suggest_config(self._selected_limb()))
        self.robot_id = SampleSelector()
        self.robot_id.setPlaceholderText("模块编号或 SN（必填，保留前导零）")
        self.backend = QComboBox()
        self.robot_id.textChanged.connect(
            lambda value: self.header_robot_label.setText(
                f"当前样机：{value.strip() or '未填写'}"
            )
        )
        self.backend.addItem("真机", "motors_py")
        self.backend.addItem("仿真", "fake")
        self.config_path = QLineEdit()
        self.config_path.setReadOnly(True)
        self.config_path.setPlaceholderText("请打开模块参数并导入 YAML")
        self.module_config_button = QPushButton("模块参数…")
        self.module_config_button.setObjectName("outlineButton")
        self.module_config_button.clicked.connect(self._show_module_config_dialog)
        self.configure_button = QPushButton("应用模块")
        self.configure_button.setObjectName("primaryButton")
        self.configure_button.clicked.connect(self._configure)
        self.config_summary_label = QLabel("尚未载入模块参数")
        self.config_summary_label.setObjectName("summaryPanel")
        self.config_summary_label.setWordWrap(True)
        self.active_config_label = QLabel("当前生效：尚未配置")
        self.active_config_label.setObjectName("infoPanel")
        self.active_config_label.setWordWrap(True)
        self.clear_config_button = QPushButton("清除当前配置")
        self.clear_config_button.setObjectName("criticalOutlineButton")
        self.clear_config_button.setEnabled(False)
        self.clear_config_button.clicked.connect(self._clear_configuration)

        module_layout.addWidget(QLabel("总成"), 0, 0)
        module_layout.addWidget(self.limb, 0, 1)
        module_layout.addWidget(QLabel("样机编号"), 0, 2)
        module_layout.addWidget(self.robot_id, 0, 3)
        module_layout.addWidget(QLabel("后端"), 1, 0)
        module_layout.addWidget(self.backend, 1, 1)
        module_layout.addWidget(QLabel("配置文件"), 1, 2)
        module_layout.addWidget(self.config_path, 1, 3)
        module_layout.addWidget(self.config_summary_label, 2, 0, 1, 2)
        module_layout.addWidget(self.module_config_button, 2, 2)
        module_layout.addWidget(self.configure_button, 2, 3)
        module_layout.addWidget(self.active_config_label, 3, 0, 1, 3)
        module_layout.addWidget(self.clear_config_button, 3, 3)
        self._suggest_config(self._selected_limb())

        preparation_group = QGroupBox("连接与执行准备")
        preparation_group.setObjectName("workflowCard")
        preparation_layout = QGridLayout(preparation_group)
        preparation_layout.setContentsMargins(16, 14, 16, 16)
        preparation_layout.setHorizontalSpacing(12)
        preparation_layout.setVerticalSpacing(12)
        preparation_layout.setColumnStretch(0, 1)
        preparation_layout.setColumnStretch(1, 1)

        status_panel = QFrame()
        status_panel.setObjectName("phasePanel")
        status_layout = QHBoxLayout(status_panel)
        status_layout.setContentsMargins(10, 8, 10, 8)
        status_layout.setSpacing(8)
        self.can_status_label = QLabel("CAN\n未连接")
        self.motor_discovery_label = QLabel("电机\n未发现")
        self.motor_enable_label = QLabel("使能\n否")
        self.position_hold_label = QLabel("位置保持\n未运行")
        self.feedback_read_label = QLabel("状态读取\n等待连接")
        for label in (
            self.can_status_label,
            self.motor_discovery_label,
            self.motor_enable_label,
            self.position_hold_label,
            self.feedback_read_label,
        ):
            label.setObjectName("infoPanel")
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            status_layout.addWidget(label, 1)
        preparation_layout.addWidget(status_panel, 0, 0, 1, 2)

        connection_panel = QFrame()
        connection_panel.setObjectName("phasePanel")
        connection_layout = QGridLayout(connection_panel)
        connection_layout.setContentsMargins(12, 12, 12, 12)
        connection_layout.setHorizontalSpacing(10)
        connection_layout.setVerticalSpacing(10)
        connection_title = QLabel("连接与使能")
        connection_title.setObjectName("sectionTitle")
        connection_layout.addWidget(connection_title, 0, 0, 1, 4)
        self.can_connect_button = QPushButton("1. 连接 CAN")
        self.can_connect_button.setObjectName("primaryButton")
        self.can_connect_button.setEnabled(False)
        self.can_connect_button.clicked.connect(self._connect_can)
        self.discover_button = QPushButton("2. 扫描电机")
        self.discover_button.setObjectName("outlineButton")
        self.discover_button.setEnabled(False)
        self.discover_button.clicked.connect(self._discover_motors)
        self.enable_motors_button = QPushButton("3. 确认使能")
        self.enable_motors_button.setEnabled(False)
        self.enable_motors_button.clicked.connect(self._enable_motors)
        self.disconnect_button = QPushButton("断开连接")
        self.disconnect_button.setObjectName("outlineButton")
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.clicked.connect(self._disconnect)
        for column, button in enumerate(
            (
                self.can_connect_button,
                self.discover_button,
                self.enable_motors_button,
                self.disconnect_button,
            )
        ):
            connection_layout.setColumnStretch(column, 1)
            connection_layout.addWidget(button, 1, column)
        connection_hint = QLabel("使能前确认急停、安全回路、无人区和机构无干涉。")
        connection_hint.setObjectName("muted")
        connection_hint.setWordWrap(True)
        self.motor_monitor_button = QPushButton("打开电机监控…")
        self.motor_monitor_button.setObjectName("outlineButton")
        self.motor_monitor_button.clicked.connect(self._show_motor_dialog)
        self.zeroing_button = QPushButton("打开电机标零…")
        self.zeroing_button.setObjectName("outlineButton")
        self.zeroing_button.clicked.connect(self._show_zero_dialog)
        connection_layout.addWidget(self.motor_monitor_button, 2, 0, 1, 2)
        connection_layout.addWidget(self.zeroing_button, 2, 2, 1, 2)
        connection_layout.addWidget(connection_hint, 3, 0, 1, 4)

        trajectory_panel = QFrame()
        trajectory_panel.setObjectName("phasePanel")
        trajectory_layout = QVBoxLayout(trajectory_panel)
        trajectory_layout.setContentsMargins(8, 8, 8, 8)
        trajectory_layout.setSpacing(7)
        trajectory_title = QLabel("轨迹、回位与预检")
        trajectory_title.setObjectName("phaseTitle")
        trajectory_layout.addWidget(trajectory_title)
        import_row = QHBoxLayout()
        self.trajectory_path = QLineEdit()
        self.trajectory_path.setReadOnly(True)
        self.trajectory_path.setPlaceholderText("应用模块后选择 .npz 轨迹")
        self.import_button = QPushButton("选择轨迹…")
        self.import_button.setObjectName("outlineButton")
        self.import_button.setEnabled(False)
        self.import_button.clicked.connect(self._choose_trajectory)
        import_row.addWidget(self.trajectory_path, 1)
        import_row.addWidget(self.import_button)
        trajectory_layout.addLayout(import_row)
        self.trajectory_info = QLabel("尚未导入轨迹")
        self.trajectory_info.setObjectName("infoPanel")
        self.trajectory_info.setWordWrap(True)
        trajectory_layout.addWidget(self.trajectory_info)
        preflight_actions = QHBoxLayout()
        self.reset_button = QPushButton("回默认位")
        self.reset_button.setObjectName("outlineButton")
        self.reset_button.setEnabled(False)
        self.reset_button.clicked.connect(self._return_default)
        self.preflight_button = QPushButton("执行预检，通过后可以开始")
        self.preflight_button.setObjectName("primaryButton")
        self.preflight_button.setEnabled(False)
        self.preflight_button.clicked.connect(self._confirm_preflight)
        preflight_actions.addWidget(self.reset_button)
        self.motor_fault_reset_button = QPushButton("复位电机故障")
        self.motor_fault_reset_button.setObjectName("outlineButton")
        self.motor_fault_reset_button.setEnabled(False)
        self.motor_fault_reset_button.clicked.connect(self._reset_motor_fault)
        preflight_actions.addWidget(self.motor_fault_reset_button)
        preflight_actions.addWidget(self.preflight_button, 1)
        trajectory_layout.addLayout(preflight_actions)
        self.preflight_result = QLabel("等待轨迹导入")
        self.preflight_result.setObjectName("infoPanel")
        self.preflight_result.setWordWrap(True)
        trajectory_layout.addWidget(self.preflight_result)

        preparation_layout.addWidget(connection_panel, 1, 0, 1, 2)
        self._trajectory_panel = trajectory_panel

        aging_group = QGroupBox("老化运行")
        aging_group.setObjectName("workflowCard")
        aging_layout = QGridLayout(aging_group)
        aging_layout.setContentsMargins(12, 10, 12, 10)
        aging_layout.setHorizontalSpacing(10)
        aging_layout.setVerticalSpacing(8)
        aging_layout.setColumnStretch(1, 2)
        aging_layout.setColumnStretch(3, 2)
        aging_layout.setColumnStretch(4, 2)

        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.1, 5.0)
        self.speed.setSingleStep(0.05)
        self.speed.setValue(1.0)
        self.speed.setSuffix(" ×")
        self.duration_hours = QDoubleSpinBox()
        self.duration_hours.setRange(0.01, 10_000.0)
        self.duration_hours.setDecimals(2)
        self.duration_hours.setValue(1.0)
        self.duration_hours.setSuffix(" 小时")
        self.cycles = QSpinBox()
        self.cycles.setRange(1, 1_000_000)
        self.cycles.setValue(1)
        self.duration_mode = QRadioButton("按测试时长")
        self.cycles_mode = QRadioButton("按循环次数")
        self.duration_mode.setChecked(True)
        self.duration_mode.toggled.connect(self._update_run_limit_mode)
        self.record = QCheckBox("记录")
        self.record.setToolTip("记录采集数据到本机。未选择平台档案时，无需平台登录或工位编号；选择档案时校验对应的平台信息。")
        self.record.setChecked(True)
        self.record_rate_hz = QSpinBox()
        self.record_rate_hz.setRange(1, 20)
        self.record_rate_hz.setValue(20)
        self.record_rate_hz.setSuffix(" Hz")
        self.record_rate_hz.setToolTip("记录频率使用控制线程缓存反馈，最高 20 Hz。")
        self.record.toggled.connect(self.record_rate_hz.setEnabled)
        self.test_id = QLineEdit()
        self.test_id.setPlaceholderText("开始运行后自动生成")
        self.test_id.setReadOnly(True)
        self.test_id.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.start_button = QPushButton("开始运行")
        self.start_button.setObjectName("startButton")
        self.start_button.setEnabled(False)
        self.start_button.clicked.connect(self._start_playback)

        aging_layout.addWidget(QLabel("播放速度"), 0, 0)
        aging_layout.addWidget(self.speed, 0, 1)
        record_row = QHBoxLayout()
        record_row.setSpacing(5)
        record_row.addWidget(self.record)
        record_row.addWidget(QLabel("记录频率"))
        record_row.addWidget(self.record_rate_hz)
        aging_layout.addLayout(record_row, 0, 2)
        test_id_row = QHBoxLayout()
        test_id_row.setSpacing(6)
        test_id_label = QLabel("测试单号")
        test_id_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        test_id_row.addWidget(test_id_label)
        test_id_row.addWidget(self.test_id, 1)
        aging_layout.addLayout(test_id_row, 0, 3, 1, 2)
        aging_layout.addWidget(self.duration_mode, 1, 0)
        aging_layout.addWidget(self.duration_hours, 1, 1)
        aging_layout.addWidget(self.cycles_mode, 1, 2)
        aging_layout.addWidget(self.cycles, 1, 3)
        aging_layout.addWidget(self.start_button, 1, 4)

        controls = QHBoxLayout()
        self.pause_button = QPushButton("暂停")
        self.pause_button.setObjectName("outlineButton")
        self.resume_button = QPushButton("继续")
        self.resume_button.setObjectName("outlineButton")
        self.stop_button = QPushButton("结束当前测试")
        self.stop_button.setObjectName("criticalOutlineButton")
        self.disable_button = QPushButton("软件失能")
        self.disable_button.setObjectName("dangerButton")
        self.pause_button.clicked.connect(
            lambda: self._command("暂停", self.client.playback_pause)
        )
        self.resume_button.clicked.connect(
            lambda: self._command("继续", self.client.playback_resume)
        )
        self.stop_button.clicked.connect(
            lambda: self._command("请求结束当前测试", self.client.playback_stop)
        )
        self.disable_button.clicked.connect(self._software_disable)
        for button in (
            self.pause_button,
            self.resume_button,
            self.stop_button,
            self.disable_button,
        ):
            button.setEnabled(False)
            controls.addWidget(button, 1)
        aging_layout.addLayout(controls, 2, 0, 1, 5)
        self.mujoco_completion = QCheckBox("结束后按 MuJoCo 轨迹下垂，再软件失能")
        self.mujoco_completion.setObjectName("mujocoCompletion")
        self.mujoco_completion.setChecked(True)
        self.mujoco_completion.setToolTip("适用于左右 5/7 自由度手臂。开始前需确认模型姿态及撤力安全；未选择时沿用原收尾配置。")
        aging_layout.addWidget(self.mujoco_completion, 3, 0, 1, 5)
        self._update_run_limit_mode()

        self._operation_grid = layout
        self._aging_group = aging_group
        self._operation_cards = (module_group, preparation_group)
        layout.addWidget(module_group, 1, 0, 1, 2)
        layout.addWidget(preparation_group, 2, 0, 1, 2)
        layout.setRowStretch(2, 1)

        scroll.setWidget(content)
        page_layout.addWidget(scroll, 1)
        return page

    def _build_platform_login_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        self.data_domain = QComboBox()
        self.data_domain.addItem("研发模式", "RESEARCH")
        self.data_domain.addItem("工厂模式", "FACTORY")
        self.data_domain.setToolTip("自由选择本次记录分区，不受台架限制。启动后模式、SN 和台架固定在本次记录中。")
        self.data_domain.currentIndexChanged.connect(lambda _index: self._execution_mode_changed())
        self.platform_station_id = QLineEdit()
        self.platform_station_id.setObjectName("headerField")
        self.platform_station_id.setMaxLength(64)
        self.platform_station_id.setPlaceholderText("本机台架，例如 a10")
        self.platform_station_id.setFixedWidth(150)
        self.platform_station_id.setToolTip("本次实际执行测试的台架编号，独立于用例选择；正式测试需填写平台已启用的工位。")
        self.platform_station_id.editingFinished.connect(self._save_local_bench)
        self.platform_username = QLineEdit()
        self.platform_username.setObjectName("headerField")
        self.platform_username.setPlaceholderText("操作员账号")
        self.platform_username.setFixedWidth(150)
        self.platform_password = QLineEdit()
        self.platform_password.setObjectName("headerField")
        self.platform_password.setPlaceholderText("密码（仅保存在内存）")
        self.platform_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.platform_password.setFixedWidth(168)
        self.platform_password.returnPressed.connect(self._platform_login)
        self.platform_login_button = QPushButton("登录测试平台")
        self.platform_login_button.clicked.connect(self._platform_login)
        self.platform_logout_button = QPushButton("退出平台")
        self.platform_logout_button.setObjectName("headerActionButton")
        self.platform_logout_button.setEnabled(False)
        self.platform_logout_button.clicked.connect(self._platform_logout)
        self.software_update_button = QPushButton("检查更新")
        self.software_update_button.setObjectName("headerActionButton")
        self.software_update_button.setEnabled(False)
        self.software_update_button.clicked.connect(lambda: self._check_software_update(manual=True))
        self.motor_firmware_button = QPushButton("电机版本 / 固件下载")
        self.motor_firmware_button.setObjectName("headerActionButton")
        self.motor_firmware_button.clicked.connect(self._show_motor_firmware)
        self.platform_identity_label = QLabel("平台账号：未登录")
        self.platform_identity_label.setObjectName("headerMuted")
        row.addWidget(self.data_domain)
        row.addWidget(self.platform_station_id)
        row.addWidget(self.platform_username)
        row.addWidget(self.platform_password)
        row.addWidget(self.platform_login_button)
        row.addWidget(self.platform_logout_button)
        row.addWidget(self.software_update_button)
        row.addWidget(self.motor_firmware_button)
        row.addWidget(self.platform_identity_label, 1)
        return row

    def _build_aging_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 4)
        page_layout.setSpacing(12)

        heading = QLabel("老化测试")
        heading.setObjectName("pageHeading")
        description = QLabel(
            "完成轨迹导入、回位和安全预检后运行老化测试，并持续查看记录与关键结果。"
        )
        description.setObjectName("pageDescription")
        page_layout.addWidget(heading)
        page_layout.addWidget(description)

        steps = QLabel(
            "导入轨迹  →  低速回默认位  →  安全预检  →  老化运行  →  保存记录 / 下一组"
        )
        steps.setObjectName("workflowSteps")
        steps.setAlignment(Qt.AlignmentFlag.AlignCenter)
        steps.setWordWrap(True)
        page_layout.addWidget(steps)
        context_row = QHBoxLayout()
        context_row.addWidget(QLabel("用例编号"))
        self.platform_case_code = QComboBox()
        self.platform_case_code.addItem("请选择用例编号", None)
        self.platform_case_code.addItem("其他", OTHER_CASE)
        self.platform_case_code.setToolTip("必须选择用例。没有对应用例时选其他并填写名称；核实提交后归档到待归类区。")
        self.platform_case_code.currentIndexChanged.connect(self._platform_case_changed)
        context_row.addWidget(self.platform_case_code, 2)
        context_row.addWidget(QLabel("测试计划（可选）"))
        self.platform_test_profile = QComboBox()
        self.platform_test_profile.addItem("不关联计划（本地保存）", None)
        self.platform_test_profile.setToolTip("样机编号与用例独立选择，部位兼容即可运行。可选关联当前样机已有计划；不关联时先保存在本机。")
        self.platform_test_profile.currentIndexChanged.connect(self._platform_profile_changed)
        context_row.addWidget(self.platform_test_profile, 3)
        context_row.addWidget(QLabel("测试阶段"))
        self.platform_stage = QComboBox()
        self.platform_stage.addItem("测试阶段1", {"sequence_no": 1, "stage_name": "测试阶段1"})
        self.platform_stage.setToolTip("使用平台已经建好的测试阶段。")
        context_row.addWidget(self.platform_stage, 2)
        page_layout.addLayout(context_row)
        self.platform_context_status = QLabel("样机编号与用例独立选择，部位兼容即可运行；顶栏填写实际台架，测试计划可选。")
        self.platform_context_status.setObjectName("muted")
        self.platform_context_status.setWordWrap(True)
        page_layout.addWidget(self.platform_context_status)
        setup_row = QHBoxLayout()
        setup_row.setSpacing(16)
        setup_row.addWidget(self._trajectory_panel, 1)
        setup_row.addWidget(self._aging_group, 1)
        page_layout.addLayout(setup_row)

        result_group = QGroupBox("运行记录与关键结果")
        result_group.setObjectName("workflowCard")
        result_layout = QVBoxLayout(result_group)
        result_layout.setContentsMargins(16, 14, 16, 16)
        result_layout.setSpacing(10)
        self.submission_status_label = QLabel("尚未提交。核实并提交后才归档原始 CSV；批准前不进入正式统计。")
        self.submission_status_label.setObjectName("infoPanel")
        self.submission_status_label.setWordWrap(True)
        result_layout.addWidget(self.submission_status_label)
        status_row = QHBoxLayout()
        self.aging_elapsed_label = QLabel("已运行：00:00:00")
        self.aging_cycle_label = QLabel("循环：0")
        self.aging_record_label = QLabel("记录：未开始")
        self.completion_label = QLabel("收尾：未开始")
        for label in (
            self.aging_elapsed_label,
            self.aging_cycle_label,
            self.aging_record_label,
            self.completion_label,
        ):
            label.setObjectName("infoPanel")
            status_row.addWidget(label, 1)
        self.preview_curves_button = QPushButton("查看曲线")
        self.preview_curves_button.clicked.connect(self._open_preview_curves)
        status_row.addWidget(self.preview_curves_button)
        result_layout.addLayout(status_row)

        aging_headers = (
            "关节",
            "样本",
            "跟踪 RMS(°)",
            "最大误差(°)",
            "峰值力矩(N·m)",
            "当前温度(°C)",
            "温升(°C)",
            "错误样本",
        )
        self.aging_statistics_model = GridTableModel(aging_headers, self)
        self.aging_statistics_table = QTableView()
        self.aging_statistics_table.setObjectName("agingStatisticsTable")
        self.aging_statistics_table.setModel(self.aging_statistics_model)
        self.aging_statistics_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.aging_statistics_table.setAlternatingRowColors(True)
        self.aging_statistics_table.verticalHeader().setVisible(False)
        self.aging_statistics_table.verticalHeader().setDefaultSectionSize(42)
        self.aging_statistics_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        result_layout.addWidget(self.aging_statistics_table, 1)

        history_filters = QHBoxLayout()
        history_filters.addWidget(QLabel("本地记录日期"))
        self.history_period = QComboBox()
        for title, key in (("全部日期", "all"), ("今日", "today"), ("一周以内", "week"),
                           ("一月以内", "month"), ("自选时间段", "custom")):
            self.history_period.addItem(title, key)
        self.history_period.setToolTip("按执行开始时间和本机时区筛选。无原始时间的历史补录只显示在全部日期中。")
        self.history_from = QDateEdit(QDate.currentDate())
        self.history_to = QDateEdit(QDate.currentDate())
        for edit in (self.history_from, self.history_to):
            edit.setCalendarPopup(True)
            edit.setDisplayFormat("yyyy-MM-dd")
            edit.setEnabled(False)
        history_filters.addWidget(self.history_period)
        history_filters.addWidget(self.history_from)
        history_filters.addWidget(QLabel("至"))
        history_filters.addWidget(self.history_to)
        self.history_sn = QLineEdit()
        self.history_sn.setPlaceholderText("SN / 模块编号（支持部分匹配）")
        self.history_sn.setClearButtonEnabled(True)
        self.history_sn.setMaxLength(200)
        self.history_sn.setMinimumWidth(200)
        history_filters.addWidget(self.history_sn, 1)
        self.history_domain = QComboBox()
        for title, key in (("全部分区", ""), ("研发", "RESEARCH"), ("工厂", "FACTORY"), ("分区待归类", "UNCLASSIFIED")):
            self.history_domain.addItem(title, key)
        history_filters.addWidget(self.history_domain)
        self.history_bench = QLineEdit()
        self.history_bench.setPlaceholderText("台架（部分匹配）")
        self.history_bench.setMaxLength(64)
        self.history_bench.setMaximumWidth(140)
        history_filters.addWidget(self.history_bench)
        history_filters.addStretch(1)
        self.open_records_button = QPushButton("打开记录目录")
        self.open_records_button.setObjectName("outlineButton")
        self.open_records_button.setToolTip("打开所选执行的本地目录；未选中时打开全部执行记录目录。原始采集 CSV 在 telemetry/raw.csv 中。")
        self.open_records_button.clicked.connect(self._open_execution_directory)
        self.export_history_csv_button = QPushButton("导出标准记录 CSV…")
        self.export_history_csv_button.setObjectName("outlineButton")
        self.export_history_csv_button.setToolTip("按RP1标准模板的17列导出筛选范围内全部执行记录，包含所有分页。原始采样与更正审计另行保留；Excel导入时将样品编号设为文本。")
        self.export_history_csv_button.clicked.connect(self._export_history_csv)
        history_filters.addWidget(self.open_records_button)
        history_filters.addWidget(self.export_history_csv_button)
        result_layout.addLayout(history_filters)

        self.execution_history_table = QTableWidget(0, 9)
        self.execution_history_table.setHorizontalHeaderLabels(
            ("测试单号", "模块编号 / SN", "判定", "同步状态", "审批意见", "开始时间（本机）", "数据分区", "本地更正", "工厂质量")
        )
        self.execution_history_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.execution_history_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.execution_history_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        self.execution_history_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self.execution_history_table.setMaximumHeight(180)
        self.execution_history_table.currentCellChanged.connect(
            lambda *_args: self._update_execution_actions()
        )
        result_layout.addWidget(self.execution_history_table)

        history_paging = QHBoxLayout()
        self.history_count_label = QLabel("本地执行记录：待读取")
        history_paging.addWidget(self.history_count_label, 1)
        self.history_previous_button = QPushButton("上一页")
        self.history_next_button = QPushButton("下一页")
        for button in (self.history_previous_button, self.history_next_button):
            button.setObjectName("outlineButton")
            button.setEnabled(False)
            history_paging.addWidget(button)
        self.history_previous_button.clicked.connect(lambda: self._load_execution_history(max(0, self._history_offset - 100)))
        self.history_next_button.clicked.connect(lambda: self._load_execution_history(self._history_offset + 100))
        result_layout.addLayout(history_paging)
        self.history_period.currentIndexChanged.connect(self._history_period_changed)
        self.history_from.dateChanged.connect(lambda _date: self._refresh_execution_history())
        self.history_to.dateChanged.connect(lambda _date: self._refresh_execution_history())
        self._history_search_timer = QTimer(self)
        self._history_search_timer.setSingleShot(True)
        self._history_search_timer.setInterval(300)
        self._history_search_timer.timeout.connect(self._refresh_execution_history)
        self.history_sn.textChanged.connect(lambda _text: self._history_search_timer.start())
        self.history_sn.returnPressed.connect(self._refresh_execution_history)
        self.history_domain.currentIndexChanged.connect(lambda _index: self._refresh_execution_history())
        self.history_bench.textChanged.connect(lambda _text: self._history_search_timer.start())
        self.history_bench.returnPressed.connect(self._refresh_execution_history)

        action_row = QHBoxLayout()
        self.refresh_history_button = QPushButton("刷新执行记录")
        self.refresh_history_button.setObjectName("outlineButton")
        self.refresh_history_button.clicked.connect(self._refresh_execution_history)
        self.import_history_button = QPushButton("补录历史 CSV…")
        self.import_history_button.setObjectName("outlineButton")
        self.import_history_button.clicked.connect(self._import_history_csv)
        self.save_csv_button = QPushButton("保存原始采样 CSV…")
        self.save_csv_button.setObjectName("outlineButton")
        self.save_csv_button.setEnabled(False)
        self.save_csv_button.clicked.connect(self._save_current_csv)
        self.export_bundle_button = QPushButton("导出执行包…")
        self.export_bundle_button.setObjectName("outlineButton")
        self.export_bundle_button.setEnabled(False)
        self.export_bundle_button.clicked.connect(self._export_execution_bundle)
        self.submit_review_button = QPushButton("提交审批")
        self.submit_review_button.setObjectName("primaryButton")
        self.submit_review_button.setEnabled(False)
        self.submit_review_button.clicked.connect(self._submit_execution)
        self.retry_upload_button = QPushButton("重试归档")
        self.retry_upload_button.setObjectName("outlineButton")
        self.retry_upload_button.clicked.connect(self._retry_execution)
        self.review_comment_button = QPushButton("查看审批意见")
        self.review_comment_button.setObjectName("outlineButton")
        self.review_comment_button.clicked.connect(self._show_review_comment)
        self.rebuild_report_button = QPushButton("追加本地分析")
        self.rebuild_report_button.setObjectName("outlineButton")
        self.rebuild_report_button.clicked.connect(self._rebuild_execution)
        self.view_analysis_button = QPushButton("查看追加分析")
        self.view_analysis_button.setObjectName("outlineButton")
        self.view_analysis_button.clicked.connect(self._view_local_analysis)
        self.next_run_button = QPushButton("准备下一组")
        self.next_run_button.setObjectName("primaryButton")
        self.next_run_button.setEnabled(False)
        self.next_run_button.clicked.connect(self._prepare_next_run)
        for button in (
            self.refresh_history_button,
            self.import_history_button,
            self.save_csv_button,
            self.export_bundle_button,
            self.submit_review_button,
            self.retry_upload_button,
            self.review_comment_button,
            self.rebuild_report_button,
            self.view_analysis_button,
            self.next_run_button,
        ):
            action_row.addWidget(button)
        result_layout.addLayout(action_row)
        local_actions = QHBoxLayout()
        self.view_summary_button = QPushButton("查看摘要")
        self.view_summary_button.setObjectName("outlineButton")
        self.view_summary_button.setEnabled(False)
        self.view_summary_button.clicked.connect(self._view_execution_summary)
        local_actions.addWidget(self.view_summary_button)
        self.local_correction_button = QPushButton('本地更正…')
        self.local_correction_button.setObjectName('outlineButton')
        self.local_correction_button.setEnabled(False)
        self.local_correction_button.clicked.connect(self._correct_local_execution)
        local_actions.addWidget(self.local_correction_button)
        local_actions.addWidget(QLabel('只更新本机列表和台账；保留原值，不上传或审批。'))
        local_actions.addStretch()
        result_layout.addLayout(local_actions)
        page_layout.addWidget(result_group, 1)
        return page

    def _build_manual_control_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 4)
        layout.setSpacing(12)

        heading = QLabel("关节控制")
        heading.setObjectName("pageHeading")
        description = QLabel("查看当前关节角度，在安全确认后调整目标角度和移动速度。")
        description.setObjectName("pageDescription")
        layout.addWidget(heading)
        layout.addWidget(description)

        warning = QLabel(
            "关节控制仅用于已连接并使能的样机。发送前确认无人进入运动范围、"
            "目标角度无干涉。进入控制后，可直接点击或长按目标角度右侧的上下按钮，"
            "也可输入角度、拖动速度滑块；修改会自动发送，本页面不录制轨迹。"
        )
        warning.setObjectName("zeroWarning")
        warning.setWordWrap(True)
        layout.addWidget(warning)

        card = QFrame()
        card.setObjectName("contentCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 16, 16, 16)
        card_layout.setSpacing(12)
        self.manual_status_label = QLabel("等待样机配置、连接并使能")
        self.manual_status_label.setObjectName("infoPanel")
        card_layout.addWidget(self.manual_status_label)

        self.manual_joint_table = QTableWidget(0, 4)
        self.manual_joint_table.setHorizontalHeaderLabels(
            ("关节", "电机 ID", "当前角度(°)", "目标角度(°)")
        )
        self.manual_joint_table.setAlternatingRowColors(True)
        self.manual_joint_table.verticalHeader().setVisible(False)
        self.manual_joint_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch
        )
        self.manual_joint_table.horizontalHeader().setSectionResizeMode(
            0,
            QHeaderView.ResizeMode.Stretch,
        )
        self.manual_joint_table.horizontalHeader().setSectionResizeMode(
            1,
            QHeaderView.ResizeMode.ResizeToContents,
        )
        self.manual_joint_table.verticalHeader().setDefaultSectionSize(42)
        self.manual_joint_table.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection
        )
        card_layout.addWidget(self.manual_joint_table, 1)

        speed_row = QHBoxLayout()
        speed_row.addWidget(QLabel("移动速度"))
        self.manual_speed_slider = QSlider(Qt.Orientation.Horizontal)
        self.manual_speed_slider.setRange(1, 1800)
        self.manual_speed_slider.setValue(100)
        self.manual_speed_slider.setEnabled(False)
        self.manual_speed_spin = QDoubleSpinBox()
        self.manual_speed_spin.setRange(0.1, 180.0)
        self.manual_speed_spin.setSingleStep(0.5)
        self.manual_speed_spin.setValue(10.0)
        self.manual_speed_spin.setSuffix(" °/s")
        self.manual_speed_spin.setEnabled(False)
        self.manual_speed_slider.valueChanged.connect(self._manual_speed_from_slider)
        self.manual_speed_spin.valueChanged.connect(self._manual_speed_from_spin)
        speed_row.addWidget(self.manual_speed_slider, 1)
        speed_row.addWidget(self.manual_speed_spin)
        card_layout.addLayout(speed_row)

        actions = QHBoxLayout()
        self.manual_current_button = QPushButton("读取当前位置为目标")
        self.manual_current_button.setObjectName("outlineButton")
        self.manual_current_button.clicked.connect(self._manual_use_current)
        self.manual_move_button = QPushButton("进入关节控制并保持")
        self.manual_move_button.setObjectName("primaryButton")
        self.manual_move_button.setEnabled(False)
        self.manual_move_button.clicked.connect(self._manual_move)
        self.manual_stop_button = QPushButton("立即停止并保持")
        self.manual_stop_button.setObjectName("criticalOutlineButton")
        self.manual_stop_button.setEnabled(False)
        self.manual_stop_button.clicked.connect(self._manual_stop)
        self.manual_disable_button = QPushButton("软件失能")
        self.manual_disable_button.setObjectName("dangerButton")
        self.manual_disable_button.clicked.connect(self._software_disable)
        for button in (
            self.manual_current_button,
            self.manual_move_button,
            self.manual_stop_button,
            self.manual_disable_button,
        ):
            actions.addWidget(button, 1)
        card_layout.addLayout(actions)
        self.manual_command_timer = QTimer(self)
        self.manual_command_timer.setSingleShot(True)
        self.manual_command_timer.setInterval(40)
        self.manual_command_timer.timeout.connect(self._dispatch_manual_command)
        layout.addWidget(card, 1)
        return page

    def _build_config_dialog(self) -> QDialog:
        dialog = QDialog(self)
        dialog.setObjectName("moduleConfigDialog")
        dialog.setWindowTitle("模块参数")
        dialog.resize(1180, 760)
        dialog.setMinimumSize(820, 560)
        self.module_config_dialog = dialog
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(14)

        config_root = os.environ.get("RP1_HMI_STATION_CONFIG_DIR", "~/.local/state/rp1-test-hmi/config/stations")
        location_note = QLabel(
            f"本机工位配置：{config_root}。已有配置不会随安装覆盖；"
            "修改默认姿态或安全限值后需重新应用模块。"
        )
        location_note.setWordWrap(True)
        location_note.setObjectName("muted")
        layout.addWidget(location_note)

        toolbar = QFrame()
        toolbar.setObjectName("contentCard")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(12, 10, 12, 10)
        toolbar_layout.setSpacing(8)
        config_note = QLabel(
            "YAML 的 CAN 口名不直接采用；仅保留总线共享关系，"
            "接口、模式和波特率必须在本页确认。"
        )
        config_note.setObjectName("muted")
        self.upload_config_button = QPushButton("导入 YAML…")
        self.upload_config_button.clicked.connect(self._choose_config)
        self.preview_config_button = QPushButton("读取网关路径")
        self.preview_config_button.setObjectName("outlineButton")
        self.preview_config_button.clicked.connect(self._preview_config)
        self.refresh_can_button = QPushButton("刷新 CAN")
        self.refresh_can_button.setObjectName("outlineButton")
        self.refresh_can_button.clicked.connect(self._refresh_can_interfaces)
        toolbar_layout.addWidget(config_note, 1)
        toolbar_layout.addWidget(self.upload_config_button)
        toolbar_layout.addWidget(self.preview_config_button)
        toolbar_layout.addWidget(self.refresh_can_button)
        layout.addWidget(toolbar)

        motor_group = QGroupBox("YAML 电机参数（可编辑）")
        motor_group.setObjectName("workflowCard")
        motor_layout = QVBoxLayout(motor_group)
        motor_layout.setContentsMargins(12, 12, 12, 12)
        self.config_motor_table = QTableWidget(0, len(self.CONFIG_MOTOR_COLUMNS))
        self.config_motor_table.setHorizontalHeaderLabels(self.CONFIG_MOTOR_COLUMNS)
        self.config_motor_table.setAlternatingRowColors(True)
        self.config_motor_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.config_motor_table.verticalHeader().setVisible(False)
        self.config_motor_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self.config_motor_table.horizontalHeader().setSectionResizeMode(
            1,
            QHeaderView.ResizeMode.Stretch,
        )
        self.config_motor_table.horizontalHeader().setSectionResizeMode(
            0,
            QHeaderView.ResizeMode.ResizeToContents,
        )
        self.config_motor_table.verticalHeader().setDefaultSectionSize(42)
        for column, width in enumerate((56, 180, 72, 110, 100, 84, 84, 84, 72)):
            if column not in {0, 1}:
                self.config_motor_table.setColumnWidth(column, width)
        motor_layout.addWidget(self.config_motor_table)
        layout.addWidget(motor_group, 2)

        can_group = QGroupBox("CAN 总线绑定（默认从 can0 起，实际接口须确认）")
        can_group.setObjectName("workflowCard")
        can_layout = QVBoxLayout(can_group)
        can_layout.setContentsMargins(12, 12, 12, 12)
        self.can_binding_table = QTableWidget(0, len(self.CAN_BINDING_COLUMNS))
        self.can_binding_table.setHorizontalHeaderLabels(self.CAN_BINDING_COLUMNS)
        self.can_binding_table.setAlternatingRowColors(True)
        self.can_binding_table.verticalHeader().setVisible(False)
        self.can_binding_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self.can_binding_table.horizontalHeader().setSectionResizeMode(
            0,
            QHeaderView.ResizeMode.Stretch,
        )
        self.can_binding_table.horizontalHeader().setSectionResizeMode(
            len(self.CAN_BINDING_COLUMNS) - 1,
            QHeaderView.ResizeMode.Stretch,
        )
        self.can_binding_table.verticalHeader().setDefaultSectionSize(42)
        for column, width in enumerate((180, 72, 140, 100, 130, 140, 220)):
            if column not in {0, len(self.CAN_BINDING_COLUMNS) - 1}:
                self.can_binding_table.setColumnWidth(column, width)
        can_layout.addWidget(self.can_binding_table)
        layout.addWidget(can_group, 1)

        action_row = QHBoxLayout()
        self.config_validation_label = QLabel("请先导入或读取 YAML 配置")
        self.config_validation_label.setObjectName("infoPanel")
        self.apply_editor_button = QPushButton("应用模块配置")
        self.apply_editor_button.setObjectName("primaryButton")
        self.apply_editor_button.clicked.connect(self._configure)
        action_row.addWidget(self.config_validation_label, 1)
        action_row.addWidget(self.apply_editor_button)
        layout.addLayout(action_row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog

    def _build_motor_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        heading = QLabel("电机监控")
        heading.setObjectName("pageHeading")
        layout.addWidget(heading)
        card = QFrame()
        card.setObjectName("contentCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 16, 16, 16)
        card_layout.setSpacing(12)
        note = QLabel(
            "error_id 仅表示电机驱动器硬件报码；“软件诊断”显示通信超时等"
            "上位机安全诊断，并保留触发时记录。角度单位为度；"
            "“—”表示尚未收到有效反馈。固件版本为自动查询的实际读回，"
            "0x1E 列依次显示数值软件、硬件和协议读回，与固件字符串分别显示；"
            "109显示估算力矩=Iq×该电机实测Kt，保留原始Iq；108沿用原力矩反馈。"
            "读取成功不等于协议已确认。标零请使用独立的“电机标零”功能。"
        )
        note.setObjectName("muted")
        note.setWordWrap(True)
        self.motor_table_model = GridTableModel(self.MOTOR_COLUMNS, self)
        self.motor_table = QTableView()
        self.motor_table.setObjectName("motorTable")
        self.motor_table.setModel(self.motor_table_model)
        self.motor_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.motor_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.motor_table.setAlternatingRowColors(True)
        self.motor_table.setSortingEnabled(False)
        self.motor_table.horizontalHeader().setStretchLastSection(False)
        self.motor_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        self.motor_table.horizontalHeader().setSectionResizeMode(
            0,
            QHeaderView.ResizeMode.Stretch,
        )
        self.motor_table.verticalHeader().setVisible(False)
        self.motor_table.verticalHeader().setDefaultSectionSize(42)
        self.motor_table.horizontalHeader().setMinimumSectionSize(42)
        self.motor_table.horizontalHeader().setDefaultSectionSize(68)
        for column, width in enumerate(
            (130, 48, 58, 142, 124, 225, 150, 70, 70, 70, 78, 82, 72, 88, 88, 72, 200, 90, 88, 82, 70)
        ):
            if column:
                self.motor_table.setColumnWidth(column, width)
        self.motor_table.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        card_layout.addWidget(note)
        card_layout.addWidget(self.motor_table, 1)
        layout.addWidget(card, 1)
        return page

    def _build_zero_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("tabPage")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        heading = QLabel("电机标零")
        heading.setObjectName("pageHeading")
        layout.addWidget(heading)
        card = QFrame()
        card.setObjectName("contentCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 16, 16, 16)
        card_layout.setSpacing(12)
        warning = QLabel(
            "标零会永久改变电机位置基准。执行前请可靠支撑机构，并确认目标关节已经位于"
            "机械零位。单关节标零和一键标零都会先停止位置保持并失能全部电机。"
        )
        warning.setObjectName("zeroWarning")
        warning.setWordWrap(True)
        card_layout.addWidget(warning)
        toolbar = QHBoxLayout()
        batch_label = QLabel("批量危险操作")
        batch_label.setObjectName("sectionTitle")
        toolbar.addWidget(batch_label)
        toolbar.addStretch(1)
        self.zero_all_button = QPushButton("一键标零全部关节")
        self.zero_all_button.setObjectName("criticalOutlineButton")
        self.zero_all_button.setEnabled(False)
        self.zero_all_button.clicked.connect(self._zero_all_motors)
        toolbar.addWidget(self.zero_all_button)
        card_layout.addLayout(toolbar)

        self.zero_table_model = ZeroTableModel(self.ZERO_COLUMNS, self)
        self.zero_table = QTableView()
        self.zero_table.setObjectName("zeroTable")
        self.zero_table.setModel(self.zero_table_model)
        self.zero_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.zero_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.zero_table.setAlternatingRowColors(True)
        self.zero_table.setSortingEnabled(False)
        self.zero_table.verticalHeader().setVisible(False)
        self.zero_table.verticalHeader().setDefaultSectionSize(42)
        self.zero_button_delegate = ZeroButtonDelegate(self.zero_table)
        self.zero_button_delegate.activated.connect(self._zero_row_activated)
        self.zero_table.setItemDelegateForColumn(
            len(self.ZERO_COLUMNS) - 1,
            self.zero_button_delegate,
        )
        self.zero_table.horizontalHeader().setSectionResizeMode(
            0,
            QHeaderView.ResizeMode.Stretch,
        )
        for column, width in enumerate((250, 80, 100, 140, 100, 120)):
            if column:
                self.zero_table.setColumnWidth(column, width)
        card_layout.addWidget(self.zero_table, 1)
        layout.addWidget(card, 1)
        return page

    def _build_motor_dialog(self) -> QDialog:
        dialog = QDialog(self)
        dialog.setWindowTitle("电机监控")
        dialog.resize(1320, 680)
        dialog.setMinimumSize(760, 480)
        dialog.setModal(False)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(self._build_motor_page())
        self.motor_dialog = dialog
        return dialog

    def _build_zero_dialog(self) -> QDialog:
        dialog = QDialog(self)
        dialog.setWindowTitle("电机标零")
        dialog.resize(980, 600)
        dialog.setMinimumSize(760, 480)
        dialog.setModal(False)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(self._build_zero_page())
        self.zero_dialog = dialog
        return dialog

    def _show_motor_dialog(self) -> None:
        self._activate_dialog_navigation(4)
        self.motor_dialog.show()
        self.motor_dialog.raise_()
        self.motor_dialog.activateWindow()

    def _show_zero_dialog(self) -> None:
        self._activate_dialog_navigation(5)
        self.zero_dialog.show()
        self.zero_dialog.raise_()
        self.zero_dialog.activateWindow()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_operation_grid"):
            self._apply_responsive_layout(event.size().width() < 1024)

    def _apply_responsive_layout(self, compact: bool) -> None:
        if self._compact_layout is compact:
            return
        self._compact_layout = compact
        self.gateway_label.setVisible(not compact)
        self.platform_identity_label.setVisible(not compact)

        while self._operation_grid.count():
            self._operation_grid.takeAt(0)
        for column in range(2):
            self._operation_grid.setColumnStretch(column, 0)
        for row in range(6):
            self._operation_grid.setRowStretch(row, 0)

        if compact:
            self._operation_grid.setColumnStretch(0, 1)
            self._operation_grid.addWidget(self.workflow_steps, 0, 0)
            for row, card in enumerate(self._operation_cards, start=1):
                self._operation_grid.addWidget(card, row, 0)
        else:
            self._operation_grid.setColumnStretch(0, 1)
            self._operation_grid.setColumnStretch(1, 1)
            self._operation_grid.addWidget(self.workflow_steps, 0, 0, 1, 2)
            for row, card in enumerate(self._operation_cards, start=1):
                self._operation_grid.addWidget(card, row, 0, 1, 2)
            self._operation_grid.setRowStretch(2, 1)

    def _apply_style(self) -> None:
        apply_theme(self)
        return
        self.setStyleSheet(
            """
            * {
                font-family: "Noto Sans CJK SC", "Microsoft YaHei UI",
                             "Microsoft YaHei", sans-serif;
            }
            QMainWindow { background: #f3f5f8; }
            QWidget#appRoot, QWidget#appBody, QWidget#tabPage {
                background: #f3f5f8; color: #263442; font-size: 13px;
            }
            QWidget#appHeader {
                background: #183955; border-bottom: 1px solid #102b42;
            }
            QWidget#appHeader QLabel {
                background: transparent; color: #f4f8fb;
            }
            QLabel#brandLogo { background: transparent; }
            QFrame#headerDivider {
                color: #8fa5b8; background: #8fa5b8; border: none;
                min-width: 1px; max-width: 1px;
            }
            QLabel#pageTitle { font-size: 19px; font-weight: 700; color: #ffffff; }
            QLabel#headerMuted { color: #d0dce7; font-size: 12px; }
            QLabel#muted { color: #5c6874; font-size: 12px; }
            QLabel#fieldLabel { color: #334155; font-weight: 600; }
            QLabel#statusWarning {
                color: #f2f5f7; font-weight: 700; padding: 3px 6px;
                background: transparent;
            }
            QLabel#statusOk {
                color: #8ddd75; font-weight: 700; padding: 3px 6px;
                background: transparent;
            }
            QLabel#statusError {
                color: #ffb4a9; font-weight: 700; padding: 3px 6px;
                background: transparent;
            }
            QPushButton#headerActionButton {
                background: #f7fbff; color: #173a58; border: 1px solid #c7d7e5;
                min-height: 20px; max-height: 22px; padding: 4px 14px;
            }
            QPushButton#headerActionButton:hover { background: #e5f1fb; }
            QLabel#emergencyWarning {
                background: #fff5f4; border: 1px solid #f1c4c0; border-radius: 5px;
                color: #bd2c2c; font-size: 13px; font-weight: 700; padding: 8px 12px;
            }
            QLabel#faultBarOk {
                background: #f5faf5; border: 1px solid #d6e5d7; border-radius: 5px;
                border-left: 5px solid #3a9250; color: #326a3d; padding: 7px 12px;
            }
            QLabel#faultBarError {
                background: #fff5f4; border: 1px solid #f1c4c0; border-radius: 5px;
                border-left: 5px solid #d23b36; color: #9f2824; font-weight: 700;
                padding: 7px 12px;
            }
            QLabel#zeroWarning {
                background: #fff5f4; border: 1px solid #f1c4c0; border-radius: 5px;
                color: #ad332d; font-weight: 600; padding: 10px 14px;
            }
            QLabel#infoPanel {
                background: #fbfcfd; border: 1px solid #d7dfe7; border-radius: 4px;
                padding: 7px 10px; color: #3e4b58;
            }
            QLabel#summaryPanel {
                background: #eef5fb; border: 1px solid #cbdce9; border-radius: 4px;
                padding: 7px 10px; color: #244966; font-weight: 600;
            }
            QLabel#workflowSteps {
                background: #eaf1f7; border: 1px solid #cad8e4; border-radius: 6px;
                color: #234e70; font-weight: 700; padding: 8px 14px;
            }
            QLabel#flowStep {
                min-height: 36px; color: #526476; background: #f3f6f9;
                border: 1px solid #dce4eb; border-radius: 7px;
                padding: 0 10px; font-weight: 700;
            }
            QLabel#flowStep[tone="success"] {
                color: #18754f; background: #edf9f3; border-color: #bfdccf;
            }
            QLabel#flowStep[tone="warning"] {
                color: #8c5b14; background: #fff8eb; border-color: #ebd19f;
            }
            QLabel#flowStep[tone="danger"] {
                color: #a82626; background: #fff3f2; border-color: #f0c3bf;
            }
            QLabel#flowArrow { color: #8a98a8; font-size: 18px; font-weight: 700; }
            QLabel#controlHint {
                min-height: 28px; color: #607284; background: #f7f9fc;
                border-radius: 5px; padding: 4px 8px; font-size: 12px;
            }
            QFrame#contentCard {
                background: #ffffff; border: 1px solid #d7dfe7; border-radius: 5px;
            }
            QFrame#phasePanel {
                background: #f8fafc; border: 1px solid #dbe3ea; border-radius: 5px;
            }
            QFrame#channelCard {
                background: #fbfcfe; border: 1px solid #dce4eb; border-radius: 8px;
            }
            QLabel#channelTitle {
                color: #173a58; font-size: 15px; font-weight: 700;
            }
            QLabel#channelState { min-height: 23px; color: #536679; font-weight: 600; }
            QLabel#channelState[tone="success"] { color: #18754f; }
            QLabel#channelState[tone="warning"] { color: #8c5b14; }
            QLabel#channelState[tone="danger"] { color: #a82626; }
            QLabel#channelMetric {
                color: #203c55; background: #eef4f9; border-radius: 6px;
                padding: 8px; font-family: "DejaVu Sans Mono", "Noto Sans Mono CJK SC", monospace;
                font-size: 13px; font-weight: 600;
            }
            QLabel#phaseTitle { color: #173a58; font-size: 13px; font-weight: 700; }
            QDialog#moduleConfigDialog { background: #f3f5f8; color: #263442; }
            QGroupBox#workflowCard {
                background: #ffffff; border: 1px solid #d7dfe7; border-radius: 6px;
                margin-top: 10px; padding: 6px 8px 6px 8px;
                font-size: 14px; font-weight: 700; color: #173a58;
            }
            QGroupBox#workflowCard::title {
                subcontrol-origin: margin; left: 10px; padding: 0 5px;
                color: #173a58; background: #f3f5f8;
            }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
                background: #ffffff; border: 1px solid #c2cbd4; border-radius: 4px;
                padding: 3px 6px; min-height: 14px; max-height: 18px;
                selection-background-color: #2d72b8;
            }
            QTextEdit {
                background: #ffffff; border: 1px solid #c2cbd4; border-radius: 4px;
                padding: 6px; selection-background-color: #2d72b8;
            }
            QTextEdit#zeroLog {
                background: #fbfcfd; border: 1px solid #d7dfe7; border-radius: 4px;
                padding: 10px; font-family: "Consolas", "Courier New", monospace;
            }
            QPushButton {
                background: #2e73b9; border: 1px solid #2867a6; border-radius: 4px;
                padding: 4px 10px; min-height: 16px; max-height: 18px;
                font-weight: 600; color: #ffffff;
            }
            QPushButton:hover { background: #397fc4; }
            QPushButton:pressed { background: #255f99; }
            QPushButton:disabled {
                color: #95a0ac; background: #f0f3f6; border-color: #d6dde5;
            }
            QPushButton#primaryButton {
                background: #2874b9; color: white; border-color: #2367a5;
            }
            QPushButton#primaryButton:hover { background: #3381c7; }
            QPushButton#primaryButton:pressed { background: #225f99; }
            QPushButton#primaryButton:disabled {
                background: #a8c2d9; color: #eef5fb; border-color: #a8c2d9;
            }
            QPushButton#startButton {
                background: #2b8a45; color: white; border-color: #24773a;
                font-size: 14px; min-height: 18px; max-height: 22px; padding: 4px 8px;
            }
            QPushButton#startButton:hover { background: #339c50; }
            QPushButton#startButton:pressed { background: #24773a; }
            QPushButton#startButton:disabled {
                background: #9fbfab; color: #eef7f1; border-color: #9fbfab;
            }
            QPushButton#dangerButton {
                background: #c62828; color: white; border-color: #9f1f1f;
            }
            QPushButton#dangerButton:hover { background: #d32f2f; }
            QPushButton#dangerButton:pressed { background: #9f1f1f; }
            QPushButton#outlineButton {
                background: #ffffff; color: #334155; border: 1px solid #7e96aa;
            }
            QPushButton#outlineButton:hover { background: #edf4fa; color: #173a58; }
            QPushButton#criticalOutlineButton {
                background: #ffffff; color: #b22d2d; border: 1px solid #d05a55;
            }
            QPushButton#criticalOutlineButton:hover { background: #fff1f0; }
            QTabWidget#mainTabs::pane {
                border: 0; background: transparent; top: -1px;
            }
            QTabWidget#mainTabs QTabBar::tab {
                background: #f6f8fa; color: #3d4c5c; border: 1px solid #d5dde5;
                border-bottom: none; border-top-left-radius: 5px;
                border-top-right-radius: 5px; padding: 8px 24px;
                min-width: 92px; margin-right: 4px; font-weight: 600;
            }
            QTabWidget#mainTabs QTabBar::tab:selected {
                background: #245d91; color: #ffffff; border-color: #245d91;
            }
            QTabWidget#mainTabs QTabBar::tab:hover:!selected {
                background: #d7e2ec;
            }
            QTableWidget, QTableWidget#motorTable {
                background: #ffffff; alternate-background-color: #fafcfd;
                gridline-color: #dde4ea; border: 1px solid #d5dde5;
                border-radius: 4px; selection-background-color: #dbeafe;
                selection-color: #0f172a;
            }
            QHeaderView::section {
                background: #f2f5f8; color: #2f4050; padding: 7px;
                border: none; border-right: 1px solid #d8e0e7;
                border-bottom: 1px solid #d8e0e7; font-weight: 600;
            }
            QStatusBar#appStatusBar {
                background: #f8fafc; color: #475569; border-top: 1px solid #d5dee8;
            }
            QScrollArea#operationScroll, QScrollArea#operationScroll > QWidget > QWidget {
                background: transparent; border: none;
            }
            QWidget#operationContent { background: transparent; }
            """
        )

    def _setup_network(self) -> None:
        self.websocket = QWebSocket()
        if is_loopback_gateway(self.client.base_url):
            self.websocket.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.websocket.connected.connect(self._ws_connected_slot)
        self.websocket.disconnected.connect(self._ws_disconnected_slot)
        self.websocket.textMessageReceived.connect(self._ws_message)
        error_signal = getattr(self.websocket, "errorOccurred", None)
        if error_signal is not None:
            error_signal.connect(self._ws_error)

        self.reconnect_timer = QTimer(self)
        self.reconnect_timer.setSingleShot(True)
        self.reconnect_timer.setInterval(3000)
        self.reconnect_timer.timeout.connect(self._open_websocket)

        self.snapshot_timer = QTimer(self)
        self.snapshot_timer.setInterval(500)
        self.snapshot_timer.timeout.connect(self._poll_snapshot)
        self.snapshot_timer.start()

        self.feedback_freshness_timer = QTimer(self)
        self.feedback_freshness_timer.setInterval(100)
        self.feedback_freshness_timer.timeout.connect(self._refresh_feedback_freshness)
        self.feedback_freshness_timer.start()

        self.lease_timer = QTimer(self)
        self.lease_timer.setInterval(500)
        self.lease_timer.timeout.connect(self._send_lease_heartbeat)
        self.lease_timer.start()

        self._open_websocket()

    def _open_websocket(self) -> None:
        if not self._closing and not self._ws_connected:
            self.websocket.open(QUrl(self.client.status_ws_url))

    @Slot()
    def _ws_connected_slot(self) -> None:
        if self._closing:
            return
        self._ws_connected = True
        self._last_ws_status_at = time.monotonic()
        self.connection_badge.setText("● 实时状态已连接")
        self.connection_badge.setObjectName("statusOk")
        self.connection_badge.style().unpolish(self.connection_badge)
        self.connection_badge.style().polish(self.connection_badge)
        self.statusBar().showMessage("WebSocket 实时状态已连接", 3000)

    @Slot()
    def _ws_disconnected_slot(self) -> None:
        self._ws_connected = False
        if self._closing:
            return
        self.connection_badge.setText("● 实时连接断开（轮询降级）")
        self.connection_badge.setObjectName("statusWarning")
        self.connection_badge.style().unpolish(self.connection_badge)
        self.connection_badge.style().polish(self.connection_badge)
        if not self.reconnect_timer.isActive():
            self.reconnect_timer.start()
        self._poll_snapshot()

    @Slot(object)
    def _ws_error(self, _error: Any) -> None:
        self._ws_connected = False
        if self._closing:
            return
        self._set_status_stream_badge("● 实时状态异常（轮询读取）", "statusWarning")
        if not self.reconnect_timer.isActive():
            self.reconnect_timer.start()
        self._poll_snapshot()

    @Slot(str)
    def _ws_message(self, text: str) -> None:
        if self._closing:
            return
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            self.statusBar().showMessage("收到无法解析的 WebSocket 消息", 5000)
            return
        if not isinstance(message, Mapping):
            return

        kind = str(message.get("type", "")).lower()
        if kind == "snapshot":
            payload = message.get(
                "snapshot",
                message.get("data", message.get("payload", message)),
            )
            self._receive_ws_status(payload)
        elif kind == "event":
            payload = message.get("snapshot", message.get("payload"))
            self._receive_ws_status(payload)
            event_text = message.get("message") or message.get("event") or "状态事件"
            self.statusBar().showMessage(str(event_text), 5000)
        else:
            self._receive_ws_status(message)

    def _receive_ws_status(self, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return
        status = payload.get("snapshot", payload)
        if not isinstance(status, Mapping) or not (
            isinstance(status.get("state"), str)
            or isinstance(status.get("station"), Mapping)
            or any(isinstance(status.get(key), (list, Mapping)) for key in ("motors", "motor_status"))
            or isinstance(status.get("telemetry"), Mapping)
        ):
            return
        # A valid status packet proves the link is live even for a disconnected
        # station. Motor age is derived separately from the sample identity.
        self._last_ws_status_at = time.monotonic()
        self._ws_status_generation += 1
        self._snapshot_retry_at = 0.0
        self._render_snapshot(dict(status))
        self._set_status_stream_badge("● 实时状态已连接", "statusOk")

    def _set_status_stream_badge(self, message: str, tone: str) -> None:
        if self.connection_badge.text() == message and self.connection_badge.objectName() == tone:
            return
        self.connection_badge.setText(message)
        self.connection_badge.setObjectName(tone)
        self.connection_badge.style().unpolish(self.connection_badge)
        self.connection_badge.style().polish(self.connection_badge)

    def _refresh_feedback_freshness(self) -> None:
        if (not self._closing and self._can_status_expires_at is not None
                and time.monotonic() >= self._can_status_expires_at):
            self._render_can_controls(self._last_snapshot)
        if (self._closing or self._telemetry_received_at is None or not self._last_snapshot
                or self._feedback_expired_locally):
            return
        if time.monotonic() - self._telemetry_received_at >= DISPLAY_STALE_S:
            # Reuse the raw snapshot. snapshot_key prevents this render from
            # pretending a local UI refresh was a new device observation.
            self._feedback_expired_locally = True
            self._render_snapshot(dict(self._last_snapshot), refresh_state=False)

    def _poll_snapshot(self) -> None:
        if self._closing or self._snapshot_pending or time.monotonic() < self._snapshot_retry_at:
            return
        if (self._ws_connected and self._last_ws_status_at is not None
                and time.monotonic() - self._last_ws_status_at < STATUS_SILENCE_S):
            return
        if self._ws_connected:
            self._set_status_stream_badge("● 实时状态静默（轮询读取）", "statusWarning")
        self._snapshot_pending = True
        generation = self._ws_status_generation

        def accept_fallback(payload: Any) -> None:
            if generation == self._ws_status_generation:
                self._snapshot_received(payload)

        self._run_rest(
            "刷新状态",
            self.client.snapshot,
            accept_fallback,
            quiet=True,
            on_finished=lambda: setattr(self, "_snapshot_pending", False),
        )

    def _send_lease_heartbeat(self) -> None:
        self._lease_heartbeat.pulse()

    def _lease_heartbeat_failed(self, exc: Exception) -> None:
        if isinstance(exc, GatewayHTTPError) and exc.status_code in {400, 401, 403, 404, 409, 422}:
            self._lease_enabled = False
        self._rest_failed("租约心跳", exc, True)

    def _run_rest(
        self,
        label: str,
        operation: Callable[[], Any],
        on_success: Callable[[Any], None] | None = None,
        *,
        quiet: bool = False,
        on_finished: Callable[[], None] | None = None,
        on_failure: Callable[[Exception], None] | None = None,
    ) -> None:
        worker = RestWorker(operation)
        self._workers.add(worker)

        if on_success is not None:
            worker.signals.succeeded.connect(on_success)
        if not quiet:
            worker.signals.succeeded.connect(
                lambda _result, action=label: self.statusBar().showMessage(
                    f"{action}成功", 4000
                )
            )
        if on_failure is not None:
            worker.signals.failed.connect(on_failure)
        worker.signals.failed.connect(
            lambda exc, action=label, silent=quiet: self._rest_failed(
                action, exc, silent
            )
        )
        if on_finished is not None:
            worker.signals.finished.connect(on_finished)

        def release_worker(current: RestWorker = worker) -> None:
            self._workers.discard(current)
            # Destroy signal connections on the GUI event loop, after every
            # completion callback. Otherwise the callback's worker reference
            # keeps all completed requests and their connections alive.
            current.signals.deleteLater()

        worker.signals.finished.connect(release_worker)
        self.pool.start(worker)

    def _rest_failed(self, action: str, exc: Exception, quiet: bool) -> None:
        if self._closing:
            return
        detail = str(exc.detail or "") if isinstance(exc, GatewayError) else ""
        if "device cleanup quarantined" in detail:
            self._station_release_blocked = True
            if not quiet:
                self._explain_blocked_release()
            return
        primary_detail, protection_marker, protection = detail.partition("\n本次故障保护：")
        if quiet and action in {"同步状态", "刷新状态"} and detail == "尚无新鲜工位快照":
            if self._last_ws_status_at is None or time.monotonic() - self._last_ws_status_at >= STATUS_SILENCE_S:
                self._snapshot_retry_at = time.monotonic() + 2.0
                self._set_status_stream_badge("● 等待新鲜工位快照", "statusWarning")
            return
        if action == "进入 Armed":
            self._preflight_pending = False
            self._preflight_ok = False
            self.preflight_result.setText(f"预检未通过：{detail or str(exc)}")
            self.preflight_result.setStyleSheet("color: #d92d20; font-weight: 700;")
        if action == "回默认位":
            self._default_return_pending = False
            self._preflight_ok = False
            self.preflight_result.setText("回默认位未完成，请查看故障信息。")
            self.preflight_result.setStyleSheet("color: #d92d20; font-weight: 700;")
        if action == "复位电机故障":
            self._preflight_ok = False
            self.preflight_result.setText("电机故障复位未确认，请查看故障信息；禁止使能或运动。")
            self.preflight_result.setStyleSheet("color: #d92d20; font-weight: 700;")
        if action == "进入 Armed" and "first-frame delta too large" in detail:
            self._handle_first_frame_preflight_failure(detail)
            self._run_rest(
                "同步状态",
                self.client.snapshot,
                self._snapshot_received,
                quiet=True,
            )
            return
        if (action == "登录测试平台" and isinstance(exc, GatewayHTTPError)
                and isinstance(exc.detail, Mapping)
                and str(exc.detail.get("code", "")).startswith("platform_")
                and isinstance(exc.detail.get("message"), str)):
            message = exc.detail["message"]
        elif isinstance(exc, GatewayError) and exc.status_code is None:
            message = (
                f"{action}失败：本机控制服务不可用。"
                "请联系维护员检查 rp1-factory-gateway.service。"
            )
        elif action == "导入轨迹" and isinstance(exc, GatewayError):
            detail = str(exc.detail or "")
            prefix = "trajectory limb is "
            separator = ", expected "
            if detail.startswith(prefix) and separator in detail:
                actual, expected = detail[len(prefix) :].split(separator, 1)
                labels = {
                    "left_arm": "左臂",
                    "right_arm": "右臂",
                    "left_short_arm": "左短臂",
                    "right_short_arm": "右短臂",
                    "left_leg": "左腿",
                    "right_leg": "右腿",
                    "left_short_leg": "左短腿",
                    "right_short_leg": "右短腿",
                    "waist_hip": "腰髋模块",
                    "biped_waist": "双腿腰部",
                    "upper_body": "上半身",
                }
                message = (
                    f"轨迹部位不匹配：文件是{labels.get(actual, actual)}，"
                    f"当前模块是{labels.get(expected, expected)}。"
                    f"请在“模块配置”中选择{labels.get(actual, actual)}、重新应用配置，"
                    "然后再导入轨迹。"
                )
            else:
                message = f"{action}失败：{exc}"
        elif (
            "return to default interrupted by stop request" in detail
            or "motor operation interrupted by stop request" in detail
        ):
            message = f"{action}未完成：已被失能或断开请求中止。"
        elif "fresh feedback timeout" in primary_detail:
            pending = re.search(r"; pending=(.+)$", primary_detail)
            missing = f"缺少反馈：{pending.group(1)}。" if pending else ""
            safety = ("未自动清错或使能。" if detail.startswith("motor discovery:")
                      else "本次反馈确认未通过，禁止继续运动。")
            message = (
                f"{action}未完成：等待期限内未确认全部电机持续更新的反馈。"
                f"{missing}"
                f"{safety}请检查对应 CAN、电机及供电；"
                "确认状态后断开电机连接再扫描，无需把整柜断电当作必选步骤。"
            )
            if protection_marker:
                message += protection_marker + protection
        elif "CAN-FD TX " in primary_detail:
            message = f"{action}失败，主机 CAN 写入未完成。{detail}"
        elif re.search(r"\berror_id=[1-9]\d*\b", primary_detail):
            pairs = re.findall(r"\bid=(\d+):error_id=(\d+)\b", primary_detail)
            axes = "、".join(f"电机 ID {axis}（error_id={code}）" for axis, code in pairs)
            message = f"{action}失败：" + (axes + "。网关原文：" if axes else "") + detail
            if "本次故障保护：" not in detail:
                message += "。此次请求未提供失能结果，请核对工位逐轴反馈。"
        elif "disconnect the current station before configuring" in detail:
            message = (
                f"{action}失败：当前电机连接尚未断开。"
                "请先点击“断开连接”，确认 CAN 和电机均断开后再应用配置。"
            )
        elif (
            "operation requires state [disconnected], current state is connected"
            in detail
        ):
            message = (
                f"{action}失败：电机已经连接，不能重复扫描。"
                "如需重新扫描，请先点击“断开连接”。"
            )
        else:
            message = f"{action}失败：{exc}"
        self.statusBar().showMessage(message, 8000)
        if not quiet:
            QMessageBox.critical(self, f"{action}失败", message)
        if action not in {"同步状态", "刷新状态"}:
            self._run_rest(
                "同步状态",
                self.client.snapshot,
                self._snapshot_received,
                quiet=True,
            )

    def _handle_first_frame_preflight_failure(self, detail: str) -> None:
        self._preflight_ok = False
        match = re.search(
            r"motor\[(\d+)\]\s+first-frame delta too large:\s*"
            r"([0-9.eE+-]+)\s*>\s*([0-9.eE+-]+)\s*rad",
            detail,
        )
        index = int(match.group(1)) if match else -1
        delta = float(match.group(2)) if match else None
        limit = float(match.group(3)) if match else None
        motor: Mapping[str, Any] = {}
        motors = self._config_preview.get("motors")
        if isinstance(motors, list) and 0 <= index < len(motors):
            raw_motor = motors[index]
            if isinstance(raw_motor, Mapping):
                motor = raw_motor
        motor_id = motor.get("motor_id", "未知")
        joint = motor.get("joint_name", f"motor[{index}]")
        measurement = (
            f"当前位置与轨迹起点相差 {math.degrees(delta):.1f}°，"
            f"允许值为 {math.degrees(limit):.1f}°。"
            if delta is not None and limit is not None
            else "当前位置与轨迹起点差异超过安全阈值。"
        )
        message = (
            f"关节 {joint}（电机 ID {motor_id}）尚未处于轨迹起点。\n"
            f"{measurement}\n\n"
            "系统仍保持使能和当前位置保持，不会自动失能。"
        )
        self.preflight_result.setText(f"预检未通过：{joint} 未复位，禁止启动老化。")
        self.preflight_result.setStyleSheet("color: #b42318; font-weight: 700;")
        if self._preflight_recheck_after_reset:
            self._preflight_recheck_after_reset = False
            QMessageBox.critical(
                self,
                "默认位与轨迹起点不一致",
                message
                + "\n\n回默认位后仍未满足预检条件，请检查默认位配置或重新生成轨迹。",
            )
            return

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle("执行前尚未复位")
        dialog.setText(message)
        dialog.setInformativeText(
            "可立即低速回默认位；回位完成后系统会自动重新执行安全预检。"
        )
        reset_and_retry = dialog.addButton(
            "回默认位并重新预检",
            QMessageBox.ButtonRole.AcceptRole,
        )
        dialog.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(reset_and_retry)
        dialog.exec()
        if dialog.clickedButton() is reset_and_retry:
            self._start_default_return(recheck=True)

    def _health_received(self, payload: Any) -> None:
        if self._closing:
            return
        if isinstance(payload, Mapping):
            status = payload.get("status", payload.get("state", "ok"))
            connection = payload.get("platform_connection")
            if isinstance(connection, Mapping):
                origin = str(connection.get("platform_origin") or "未配置")
                trust = {
                    "workstation_ca_file": "工位证书文件",
                    "environment_ca": "进程证书配置",
                    "system_ca": "系统证书信任",
                    "not_applicable": "未使用 HTTPS",
                }.get(connection.get("ca_source"), "未知")
                tip = f"平台地址：{origin}\n证书来源：{trust}"
                self.platform_login_button.setToolTip(tip)
                self.platform_identity_label.setToolTip(tip)
            snapshot = payload.get("snapshot")
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        else:
            status = "ok"
        self.statusBar().showMessage(f"网关健康状态：{status}", 4000)

    def _snapshot_received(self, payload: Any) -> None:
        if not self._closing and isinstance(payload, Mapping):
            self._snapshot_retry_at = 0.0
            self._render_snapshot(dict(payload))

    @staticmethod
    def _pick(data: Mapping[str, Any], *keys: str, default: Any = "—") -> Any:
        for key in keys:
            value = data.get(key)
            if value is not None:
                return value
        return default

    @staticmethod
    def _format_value(value: Any, digits: int = 3) -> str:
        if value is None or value == "—":
            return "—"
        if isinstance(value, bool):
            return "是" if value else "否"
        if isinstance(value, float):
            return f"{value:.{digits}f}"
        return str(value)

    @staticmethod
    def _degrees(value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return value
        return math.degrees(float(value))

    @staticmethod
    def _software_diagnostics_by_motor(
        snapshot: Mapping[str, Any],
    ) -> dict[tuple[str, int], str]:
        fault = snapshot.get("global_fault", snapshot.get("fault"))
        diagnoses: Any = None
        if isinstance(fault, Mapping):
            diagnoses = fault.get("diagnoses")
        if not isinstance(diagnoses, list):
            diagnoses = snapshot.get("diagnostics")
        if not isinstance(diagnoses, list):
            return {}

        labels = {
            "multi_motor_bus_stale": "通信反馈超时（触发时）",
            "single_motor_stale": "通信反馈超时（触发时）",
            "motor_error": "驱动报码（触发时）",
            "tracking_error": "轨迹跟踪误差",
            "undervoltage": "母线欠压",
            "motor_overtemperature": "电机过温",
            "persistent_torque_temperature_rise": "持续负载与温升异常",
            "persistent_high_torque": "持续高力矩",
            "temperature_rise": "温升异常",
        }
        result: dict[tuple[str, int], list[str]] = {}
        for raw_diagnosis in diagnoses:
            if not isinstance(raw_diagnosis, Mapping):
                continue
            rule = str(raw_diagnosis.get("rule", "software_fault"))
            label = labels.get(rule, "软件安全诊断")
            evidence = raw_diagnosis.get("evidence", [])
            evidence_items = (
                [str(item) for item in evidence]
                if isinstance(evidence, list)
                else [str(evidence)]
            )
            age_evidence = next(
                (
                    item
                    for item in evidence_items
                    if "feedback age=" in item or "minimum feedback age=" in item
                ),
                "",
            )
            if age_evidence:
                label = f"{label}：{age_evidence.replace('minimum feedback age=', '至少 ').replace('feedback age=', '')}"

            raw_ids = raw_diagnosis.get("affected_motor_ids", [])
            motor_ids: list[int] = []
            if isinstance(raw_ids, list):
                for raw_id in raw_ids:
                    try:
                        motor_ids.append(int(raw_id))
                    except (TypeError, ValueError):
                        pass
            if not motor_ids:
                legacy = " ".join(evidence_items)
                match = re.search(r"motor_ids=([0-9, ]+)", legacy)
                if match:
                    motor_ids.extend(
                        int(item)
                        for item in match.group(1).split(",")
                        if item.strip().isdigit()
                    )
            if not motor_ids:
                suspected = str(raw_diagnosis.get("suspected_component", ""))
                match = re.search(r"motor:(\d+)", suspected)
                if match:
                    motor_ids.append(int(match.group(1)))
            bus = str(raw_diagnosis.get("bus") or "")
            if not bus and rule == "multi_motor_bus_stale":
                component = str(raw_diagnosis.get("suspected_component", ""))
                if component.startswith("communication_bus:"):
                    bus = component.split(":", 1)[1]
            for motor_id in motor_ids:
                bucket = result.setdefault((bus, motor_id), [])
                if label not in bucket:
                    bucket.append(label)
        return {motor_id: "；".join(items) for motor_id, items in result.items()}

    def _render_snapshot(self, snapshot: dict[str, Any], *, refresh_state: bool = True) -> None:
        if isinstance(snapshot.get("snapshot"), Mapping):
            snapshot = dict(snapshot["snapshot"])
        if refresh_state:
            self._last_snapshot = snapshot
            lease = snapshot.get("lease")
            if (isinstance(lease, Mapping) and lease.get("quarantined") is False
                    and snapshot.get("state") != "closing"):
                self._station_release_blocked = False
            self._render_platform_presence(snapshot.get("platform"))
        module_name = self._active_limb or self._selected_limb()
        robot_name = self.robot_id.text().strip()
        self.header_module_label.setText(f"当前模块：{limb_label(module_name)}")
        self.header_robot_label.setText(f"当前样机：{robot_name or '未填写'}")
        motors: Any = snapshot.get("motors")
        if motors is None:
            motors = snapshot.get("motor_status")
        telemetry = snapshot.get("telemetry")
        if motors is None and isinstance(telemetry, Mapping):
            motors = telemetry.get("motors")
        key = snapshot_key(snapshot, motors)
        now = time.monotonic()
        if key is not None and key != self._telemetry_snapshot_key:
            self._telemetry_snapshot_key = key
            self._telemetry_received_at = now
            self._feedback_expired_locally = False
        local_gap = max(0., now - self._telemetry_received_at) if self._telemetry_received_at is not None else 0.
        read_error = str(snapshot.get("feedback_read_error") or "")
        if isinstance(motors, Mapping):
            normalized = []
            for joint, value in motors.items():
                item = dict(value) if isinstance(value, Mapping) else {"actual": value}
                item.setdefault("joint", joint)
                normalized.append(item)
            motors = normalized
        if not isinstance(motors, list):
            motors = []
        if not motors:
            configured_motors = snapshot.get("configured_motors")
            if isinstance(configured_motors, list):
                motors = [
                    {
                        **dict(item),
                        "software_diagnosis": "等待扫描电机并接收反馈",
                    }
                    for item in configured_motors
                    if isinstance(item, Mapping)
                ]
        software_diagnostics = self._software_diagnostics_by_motor(snapshot)
        fault = snapshot.get("global_fault", snapshot.get("fault"))
        fault_stamp = finite_number(fault.get("timestamp_s")) if isinstance(fault, Mapping) else None
        station = snapshot.get("station")
        station_state = (
            str(station.get("state", "")).lower()
            if isinstance(station, Mapping)
            else str(snapshot.get("state", "")).lower()
        )
        manual_active = bool(
            station.get("manual_control_active")
            if isinstance(station, Mapping)
            else False
        )
        zero_allowed = (
            station_state == "connected"
            and self._motors_discovered
            and not manual_active
            and not self._zero_operation_pending
            and not read_error
            and all(feedback_age_s(m, snapshot.get("timestamp_s"), local_gap) <= DISPLAY_STALE_S
                    for m in motors if isinstance(m, Mapping))
        )
        if refresh_state or not zero_allowed:
            self.zero_all_button.setEnabled(zero_allowed and bool(motors))

        motor_rows: list[tuple[Any, ...]] = []
        motor_tones: dict[tuple[int, int], str] = {}
        zero_rows: list[tuple[Any, ...]] = []
        zero_tones: dict[tuple[int, int], str] = {}
        zero_metadata: list[dict[str, Any]] = []
        # Match both bus and ID: multiple buses may contain the same motor ID.
        # Ambiguous or incomplete identities must never inherit another motor's version.
        versions: dict[tuple[str, str], Mapping[str, Any] | None] = {}
        observations = snapshot.get("motor_versions")
        if isinstance(observations, list):
            for observation in observations:
                if not isinstance(observation, Mapping):
                    continue
                interface, motor_id = observation.get("interface"), observation.get("motor_id")
                if interface is None or motor_id is None or not str(interface).strip():
                    continue
                identity = (str(interface).strip(), str(motor_id).strip())
                versions[identity] = observation if identity not in versions else None
        for row, raw_motor in enumerate(motors):
            motor = raw_motor if isinstance(raw_motor, Mapping) else {}
            target = self._pick(
                motor,
                "target",
                "target_position",
                "command_position",
                "command_position_rad",
                "cmd_pos_rad",
            )
            actual = self._pick(
                motor,
                "actual",
                "actual_position",
                "position",
                "position_rad",
                "pos_rad",
            )
            measured_age = feedback_age_s(motor, snapshot.get("timestamp_s"), local_gap)
            if not math.isfinite(measured_age):
                feedback_age = "—"
            else:
                feedback_age = measured_age if refresh_state else f"≥{measured_age:.3f}"
            stale = bool(read_error) or measured_age > DISPLAY_STALE_S
            motor_id = self._pick(motor, "motor_id", "id")
            motor_bus = str(self._pick(motor, "bus", "can", "interface", default="") or "")
            live_diagnostic = str(self._pick(motor, "software_diagnosis", default="正常"))
            try:
                diagnostic = software_diagnostics.get((motor_bus, int(motor_id))) or software_diagnostics.get(
                    ("", int(motor_id)), live_diagnostic)
            except (TypeError, ValueError):
                diagnostic = live_diagnostic
            feedback_timestamp = finite_number(motor.get("timestamp_s"))
            never_received = (
                "timestamp_s" in motor and (feedback_timestamp is None or feedback_timestamp <= 0.)
            )
            if never_received:
                stale = True
                feedback_age = "—"
            if diagnostic in {"", "正常", "—"}:
                if never_received:
                    diagnostic = "未收到电机反馈"
                elif read_error:
                    diagnostic = "反馈读取失败；缓存值不可作为当前状态"
                elif not math.isfinite(measured_age):
                    diagnostic = "反馈时间无效，状态未知"
                elif stale and local_gap > DISPLAY_STALE_S:
                    diagnostic = "状态数据已过期；等待新快照"
                elif stale:
                    diagnostic = "通信反馈超时"
            elif read_error:
                diagnostic += "；反馈读取失败"
            elif stale and local_gap > DISPLAY_STALE_S:
                diagnostic += "；状态数据已过期"
            if ("通信反馈超时（触发时）" in diagnostic and not stale and feedback_timestamp is not None
                    and fault_stamp is not None and feedback_timestamp > fault_stamp):
                diagnostic += "；当前反馈已恢复"
            profile = motor.get("lro_protocol_profile")
            if profile is None and motor.get("feedback_header") is not None and not stale:
                pending = "LRO 协议待核实；显示原始反馈头"
                diagnostic = pending if diagnostic in {"", "正常", "—"} else f"{diagnostic}；{pending}"
            raw_error = motor.get("error_id")
            error_id = str(raw_error)
            displayed_error = "—" if raw_error is None else raw_error
            if stale:
                displayed_error = f"{raw_error}（上次读数）" if raw_error not in {None, 0, "0"} else "—"
            alarm_name = ({"5": "缺相或电流采样偏置", "6": "过压", "7": "其他报警 OTHER_ERROR"}.get(error_id)
                          if profile == "v1.03" else None)
            if error_id == "7" and alarm_name is None:
                alarm_name = ("驱动器故障 DRV_ERROR" if profile == "legacy"
                              else "电机报码 0x07，协议待核实")
            if alarm_name and not stale:
                warning = f"{alarm_name}；温度为上报值，故障时可能冻结"
                diagnostic = warning if diagnostic in {"", "正常", "—"} else f"{diagnostic}；{warning}"
            explicit_error = self._pick(motor, "error", "position_error", default=None)
            if (
                explicit_error is None
                and isinstance(target, (int, float))
                and isinstance(actual, (int, float))
            ):
                explicit_error = target - actual
            target = self._degrees(target)
            actual = self._degrees(actual)
            explicit_error = self._degrees(explicit_error)
            speed = self._degrees(
                self._pick(motor, "speed", "speed_rad_s", "spd_rad_s")
            )
            if stale:
                actual = "—"
                explicit_error = "—"
                speed = "—"
            torque_display = "—" if stale else self._pick(motor, "torque", "torque_nm")
            if motor.get("torque_is_estimated") and not stale:
                if isinstance(torque_display, (int, float)) and math.isfinite(torque_display):
                    torque_display = f"{torque_display:.3f}（估算）"
                else:
                    torque_display = "—（" + str(motor.get("torque_source") or "Kt待读取") + "）"
            drive_enabled = motor.get("drive_enabled")
            feedback_header = motor.get("feedback_header")
            values = (
                self._pick(motor, "joint", "joint_name", "name"),
                self._pick(motor, "motor_id", "id"),
                self._pick(motor, "can", "can_interface", "interface", "bus"),
                target,
                actual,
                explicit_error,
                speed,
                torque_display,
                (
                    "—"
                    if stale
                    else self._pick(motor, "temperature", "temperature_c", "temp_c")
                ),
                (
                    "—"
                    if stale
                    else self._pick(
                        motor,
                        "bus_voltage",
                        "bus_voltage_v",
                        "voltage",
                        "voltage_v",
                    )
                ),
                (
                    "—"
                    if stale
                    else self._pick(
                        motor,
                        "bus_current",
                        "bus_current_a",
                        "current",
                        "current_a",
                    )
                ),
                displayed_error,
                diagnostic,
                feedback_age,
                "—" if stale else self._pick(motor, "iq_current_a"),
                ("已使能" if drive_enabled else "已失能") if not stale and type(drive_enabled) is bool else "—",
                f"0x{feedback_header:02X}" if not stale and type(feedback_header) is int else "—",
                "—" if stale else motor.get("torque_kt_nm_a"),
            )
            interface = self._pick(motor, "can", "can_interface", "interface", "bus", default=None)
            identity = (str(interface).strip(), str(motor_id).strip()) if interface is not None and motor_id is not None else None
            version = versions.get(identity) if identity is not None else None
            firmware, version_status, numeric_identity, protocol_confirmation = "—", "未读取", "—", "—"
            if isinstance(version, Mapping):
                firmware = str(version.get("raw_firmware") or "—")
                status = version.get("status")
                protocol_confirmation = "待核实"
                numeric_fields = tuple(str(version.get(name) or "—") for name in
                                       ("numeric_software", "hardware", "protocol"))
                if any(value != "—" for value in numeric_fields):
                    numeric_identity = " / ".join(numeric_fields)
                errors = version.get("errors")
                firmware_error = str(errors.get("0x31") or "") if isinstance(errors, Mapping) else ""
                if firmware == "—" and firmware_error:
                    if "超时" in firmware_error or "timeout" in firmware_error.lower():
                        firmware_failure = "固件超时"
                    elif "不支持" in firmware_error:
                        firmware_failure = "固件不支持"
                    else:
                        firmware_failure = "固件读取失败"
                else:
                    firmware_failure = ""
                if status == "known":
                    version_status = firmware_failure or ("部分读取" if errors or firmware == "—" else "已读取")
                else:
                    version_status = {"timeout": "读取超时", "stale": "已过期", "unsupported": "不支持", "unknown": "未知"}.get(status, "未知")
                offline = (read_error or local_gap > DISPLAY_STALE_S or
                    (isinstance(station, Mapping) and station.get("backend_connected") is False) or
                    snapshot.get("connected") is False)
                if not offline and version.get("bound_to_enable") and version.get("active_profile"):
                    version_status = "使能前已读取"
                    protocol_confirmation = f"本次使能已核对（{version['active_profile']}）"
                elif offline or status == "stale":
                    version_status = "过期·" + firmware_failure if firmware_failure else "已过期"
                    if numeric_identity != "—":
                        numeric_identity = "过期 · " + numeric_identity
                    protocol_confirmation = "待核实（已过期）"
                elif status == "known":
                    source = version.get("protocol_confirmation_source")
                    active_profile = version.get("active_profile")
                    evidence = version.get("protocol_confirmation_evidence")
                    if (source == "local_numeric_evidence" and active_profile == "legacy"
                            and isinstance(evidence, str) and evidence.strip()):
                        protocol_confirmation = "现场核实旧协议"
                    elif source == "configured_identity" and active_profile:
                        protocol_confirmation = "配置身份已核实"
                    elif source == "firmware_readback" and active_profile:
                        protocol_confirmation = "固件读回已核实"
            formatted_values = tuple(self._format_value(value) for value in values)
            motor_rows.append((*formatted_values[:3], firmware, version_status, numeric_identity, protocol_confirmation, *formatted_values[3:]))
            try:
                has_error = int(values[11]) != 0
            except (TypeError, ValueError):
                has_error = values[11] not in (None, "", "0", "—")
            if has_error:
                motor_tones[(row, 11)] = "danger"
            if diagnostic == "未收到电机反馈":
                motor_tones[(row, 12)] = "warning"
            elif diagnostic not in {None, "", "正常", "—"}:
                motor_tones[(row, 12)] = "danger"
            else:
                motor_tones[(row, 12)] = "success"
            if stale:
                motor_tones[(row, 13)] = "warning"
            temperature = self._pick(
                motor,
                "temperature",
                "temperature_c",
                "temp_c",
                default=None,
            )
            try:
                if float(temperature) >= 70.0:
                    motor_tones[(row, 8)] = "warning"
            except (TypeError, ValueError):
                pass

            motor_index = self._pick(motor, "motor_index", "index", default=row)
            label = f"{values[0]}  |  ID {values[1]}  |  index {motor_index}"
            try:
                actual_index = int(motor_index)
            except (TypeError, ValueError):
                actual_index = row
            zero_values = (
                values[0],
                values[1],
                values[2],
                values[4],
                values[11],
                "标零中…" if self._zero_operation_pending else "标零",
            )
            zero_rows.append(tuple(self._format_value(value) for value in zero_values))
            if has_error:
                zero_tones[(row, 4)] = "danger"
            zero_metadata.append(
                {
                    "motor_index": actual_index,
                    "label": label,
                    "action_enabled": zero_allowed,
                }
            )

        motor_tones = {(row, column + 4 if column >= 3 else column): tone
                       for (row, column), tone in motor_tones.items()}
        for row, values in enumerate(motor_rows):
            if values[4] != "已读取":
                motor_tones[(row, 4)] = "warning"
        self.motor_table_model.set_rows(motor_rows, tones=motor_tones)
        self.zero_table_model.set_rows(
            zero_rows,
            tones=zero_tones,
            metadata=zero_metadata,
        )
        manual_view = snapshot
        if read_error or any(feedback_age_s(m, snapshot.get("timestamp_s"), local_gap) > DISPLAY_STALE_S
                             for m in motors if isinstance(m, Mapping)):
            manual_view = {**snapshot, "joint_positions_rad": []}
        if refresh_state:
            self._render_aging_status(snapshot)
            self._render_manual_status(manual_view, motors)
            self._render_fault(snapshot)
            self._sync_state(snapshot)
            zeroing = snapshot.get("zeroing")
            if isinstance(zeroing, Mapping):
                self._sync_zero_controls(zeroing)
        elif manual_view is not snapshot:
            # Local expiry only invalidates displayed measurements. Replaying
            # old login/control flags here could undo a newer user operation.
            for row in range(self.manual_joint_table.rowCount()):
                actual_cell = self.manual_joint_table.item(row, 2)
                if actual_cell is not None:
                    actual_cell.setText("—")

    def _render_aging_status(self, snapshot: Mapping[str, Any]) -> None:
        playback = snapshot.get("playback")
        completion = playback.get("completion", {}) if isinstance(playback, Mapping) else {}
        phase = str(completion.get("phase") or "")
        labels = {"approaching": "缓慢接近轨迹首帧（未开始计时）",
                  "approach_settling": "确认首帧到位（未开始计时）",
                  "running": "测试中", "finishing_cycle": "到时，补完当前周期",
                  "decelerating": "平滑减速", "returning": "慢回安全停放位",
                  "settling": "确认到位稳定", "needs_attention": "未确认到位，保持并报警",
                  "safe_disabled": "已确认停放并失能", "interrupted": "被保护或人工失能中断",
                  "holding": "测试已结束，保持位置，未自动失能",
                  "fault": "收尾故障"}
        if (completion.get("approach") or {}).get("position_tolerance_source") == "runtime_tracking_limit":
            labels["approach_settling"] = "确认过渡反馈与运行跟踪范围（未开始计时）"
        prefix = "准备：" if phase in {"approaching", "approach_settling"} else "收尾："
        self.completion_label.setText(prefix + labels.get(phase, "未开始") +
                                      (" · " + str(completion["alarm"]) if completion.get("alarm") else ""))
        response = snapshot.get("fault_response") or (playback.get("fault_response") if isinstance(playback, Mapping) else None)
        if response:
            self.completion_label.setText("故障：播放" + ("已停止" if response.get("playback_stop") == "stopped" else "停止请求中") +
                                          " · " + disable_result_text(response) + "；机械安全未确认")
        self.stop_button.setToolTip("请求正常结束；有收尾参数时按配置减速回位，否则保持位置。失能使用软件失能按钮。")
        self.completion_label.setToolTip(str(completion.get("evidence_path") or ""))
        if not isinstance(playback, Mapping):
            self.aging_elapsed_label.setText("已运行：00:00:00")
            self.aging_cycle_label.setText("循环：0")
            self.aging_record_label.setText("记录：未开始")
            self.aging_statistics_model.set_rows(())
            self.save_csv_button.setEnabled(False)
            self._update_execution_actions(snapshot)
            self.next_run_button.setEnabled(False)
            return

        progress = playback.get("progress")
        if not isinstance(progress, Mapping):
            progress = snapshot.get("progress")
        if not isinstance(progress, Mapping):
            progress = {}
        try:
            active_seconds = max(0, int(float(progress.get("active_seconds", 0))))
        except (TypeError, ValueError):
            active_seconds = 0
        hours, remainder = divmod(active_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        self.aging_elapsed_label.setText(
            f"已运行：{hours:02d}:{minutes:02d}:{seconds:02d}"
        )
        self.aging_cycle_label.setText(
            "循环："
            f"{self._format_value(progress.get('cycle', 0))}"
            f"（已完成 {self._format_value(progress.get('completed_cycles', 0))}）"
        )

        recording = playback.get("recording")
        if isinstance(recording, Mapping):
            if recording.get("active"):
                record_state = "记录中"
            elif recording.get("finished"):
                record_state = "已完成"
            elif recording.get("enabled"):
                record_state = "等待开始"
            else:
                record_state = "未启用"
            filename = recording.get("filename")
            row_count = recording.get("row_count", 0)
            self.aging_record_label.setText(
                f"记录：{record_state} · {row_count} 行"
                + (f" · {filename}" if filename else "")
            )
            official = str(playback.get("execution_code") or "")
            local_id = str(playback.get("test_id") or "")
            shown = str(self.test_id.property("record_id") or "")
            if official and (not shown or shown == local_id):
                self.test_id.setProperty("record_id", local_id or shown)
                self.test_id.setText(official)
                self.test_id.setToolTip(f"正式执行编号\n本地记录：{local_id}")
            self.save_csv_button.setEnabled(
                bool(recording.get("finished") and filename)
            )
        else:
            self.aging_record_label.setText("记录：未启用")
            self.save_csv_button.setEnabled(False)

        statistics = playback.get("statistics")
        joints = statistics.get("joints", []) if isinstance(statistics, Mapping) else []
        if not isinstance(joints, list):
            joints = []
        rows: list[tuple[Any, ...]] = []
        tones: dict[tuple[int, int], str] = {}
        for row, raw in enumerate(joints):
            item = raw if isinstance(raw, Mapping) else {}
            values = (
                item.get("joint_name", f"joint_{row}"),
                item.get("sample_count", 0),
                self._degrees(item.get("tracking_rms_rad")),
                self._degrees(item.get("tracking_max_rad")),
                (f"{item['torque_peak_nm']:.3f}（估算）" if item.get("torque_is_estimated") and isinstance(item.get("torque_peak_nm"), (int,float)) else item.get("torque_peak_nm")),
                item.get("temperature_current_c"),
                item.get("temperature_rise_c"),
                item.get("error_samples", 0),
            )
            rows.append(tuple(self._format_value(value) for value in values))
            try:
                if int(values[7]) > 0:
                    tones[(row, 7)] = "danger"
            except (TypeError, ValueError):
                pass
            try:
                if float(values[6]) >= 15.0:
                    tones[(row, 6)] = "warning"
            except (TypeError, ValueError):
                pass
        self.aging_statistics_model.set_rows(rows, tones=tones)
        station = snapshot.get("station")
        state = (
            str(station.get("state", ""))
            if isinstance(station, Mapping)
            else str(snapshot.get("state", ""))
        ).lower()
        next_run_ready = state == "completed"
        self.next_run_button.setText(
            "已准备下一组" if state == "connected" else "准备下一组"
        )
        self.next_run_button.setEnabled(next_run_ready)
        self._update_execution_actions(snapshot)

    def _update_execution_actions(self, snapshot: Mapping[str, Any] | None = None) -> None:
        selected = self._selected_execution()
        test_id = str((selected or {}).get("test_id") or "")
        history = next((item for item in self._execution_history if item.get("test_id") == test_id), None)
        playback = (snapshot if snapshot is not None else self._last_snapshot).get("playback")
        recording = playback.get("recording") if isinstance(playback, Mapping) else None
        # History entries are published after local report finalization. For the
        # just-finished run, the summary endpoint remains the final readiness check.
        report_ready = bool(history) or bool(
            test_id and isinstance(playback, Mapping) and playback.get("test_id") == test_id
            and isinstance(recording, Mapping) and recording.get("finished")
        )
        sync_state = str((history or {}).get("sync_state") or "local_completed")
        submitted = sync_state in {"pending_review", "approved", "uploaded", "archived", "awaiting_classification"}
        in_progress = sync_state in {"uploading", "validating", "processing_failed"}
        self.export_bundle_button.setEnabled(report_ready)
        self.view_summary_button.setEnabled(report_ready and not self._execution_summary_loading)
        self.local_correction_button.setEnabled(report_ready and not self._local_correction_pending)
        self.submit_review_button.setEnabled(
            report_ready and not submitted and not in_progress and not self._submission_review_loading
        )
        self.submit_review_button.setToolTip(
            "该记录已送审或归档，请查看审批意见" if submitted else
            "请使用重试归档恢复上传或处理" if in_progress else
            "核实所选已完成记录并提交，与当前设备使能或运行状态无关" if report_ready else
            "请选择已完成的执行记录；刚结束时可刷新执行记录"
        )

    def _render_manual_status(
        self,
        snapshot: Mapping[str, Any],
        motors: list[Any],
    ) -> None:
        configured = snapshot.get("configured_motors")
        entries = configured if isinstance(configured, list) else []
        joint_positions = snapshot.get("joint_positions_rad")
        if not isinstance(joint_positions, list):
            joint_positions = []
        manual = snapshot.get("manual")
        manual_data = manual if isinstance(manual, Mapping) else {}
        manual_targets = manual_data.get("targets_rad")
        if not isinstance(manual_targets, list):
            manual_targets = []
        server_manual_active = manual_data.get("active") is True
        was_manual_active = self._manual_mode_active

        rebuild = self.manual_joint_table.rowCount() != len(entries)
        if not rebuild:
            for row, raw in enumerate(entries):
                entry = raw if isinstance(raw, Mapping) else {}
                existing = self.manual_joint_table.item(row, 0)
                if existing is None or existing.text() != str(
                    entry.get("joint_name", f"joint_{row}")
                ):
                    rebuild = True
                    break
        if rebuild:
            self.manual_joint_table.setRowCount(len(entries))
            for row, raw in enumerate(entries):
                entry = raw if isinstance(raw, Mapping) else {}
                self.manual_joint_table.setItem(
                    row,
                    0,
                    QTableWidgetItem(str(entry.get("joint_name", f"joint_{row}"))),
                )
                motor_id = QTableWidgetItem(str(entry.get("motor_id", "—")))
                motor_id.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.manual_joint_table.setItem(row, 1, motor_id)
                actual = QTableWidgetItem("—")
                actual.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.manual_joint_table.setItem(row, 2, actual)
                target = QDoubleSpinBox()
                target.setObjectName("angleEditor")
                target.setRange(-360.0, 360.0)
                target.setDecimals(3)
                target.setSingleStep(0.1)
                target.setSuffix(" °")
                target.setAccelerated(False)
                target.setKeyboardTracking(False)
                target.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.UpDownArrows)
                target.setReadOnly(False)
                target.setEnabled(False)
                if row < len(joint_positions) and isinstance(
                    joint_positions[row], (int, float)
                ):
                    target.setValue(math.degrees(float(joint_positions[row])))
                target.valueChanged.connect(
                    lambda _value, motor_row=row: self._manual_target_changed(motor_row)
                )
                self.manual_joint_table.setCellWidget(row, 3, target)

        for row in range(min(len(entries), self.manual_joint_table.rowCount())):
            actual_value = joint_positions[row] if row < len(joint_positions) else None
            actual = self.manual_joint_table.item(row, 2)
            if actual is not None:
                actual.setText(self._format_value(self._degrees(actual_value)))
            target = self.manual_joint_table.cellWidget(row, 3)
            desired_target: Any = None
            if (
                server_manual_active
                and not was_manual_active
                and row < len(manual_targets)
            ):
                desired_target = manual_targets[row]
            elif not server_manual_active:
                desired_target = actual_value
            if isinstance(target, QDoubleSpinBox) and isinstance(
                desired_target, (int, float)
            ):
                target.blockSignals(True)
                target.setValue(math.degrees(float(desired_target)))
                target.blockSignals(False)

        station = snapshot.get("station")
        station_data = station if isinstance(station, Mapping) else {}
        state = str(station_data.get("state", snapshot.get("state", ""))).lower()
        enabled = station_data.get("motors_enabled") is True
        disable = self._motor_disable_view(snapshot)
        if self._manual_stop_requested:
            self._manual_mode_active = False
        elif not self._manual_starting or server_manual_active:
            self._manual_mode_active = server_manual_active
        manual_active = self._manual_mode_active
        moving = manual_data.get("moving") is True
        if disable["pending"]:
            status = "失能待确认 · 控制下发已阻止；可再次点击软件失能。"
            self.manual_command_timer.stop()
            self._manual_command_queued = False
        elif manual_data.get("fault"):
            status = f"关节控制故障：{manual_data.get('fault')}"
        elif manual_active and moving:
            status = "正在平滑移动；控制线程持续发送目标位置"
        elif manual_active:
            status = "目标已到达，正在保持位置"
        elif enabled and state == "connected":
            status = "已就绪：可编辑整组目标角度和移动速度"
        else:
            status = "等待样机配置、连接并使能"
        self.manual_status_label.setText(status)
        ready = bool(enabled and state == "connected" and entries and not disable["pending"])
        self.manual_current_button.setEnabled(bool(joint_positions))
        self.manual_move_button.setText(
            "关节控制已开启"
            if manual_active
            else (
                "正在进入关节控制…" if self._manual_starting else "进入关节控制并保持"
            )
        )
        self.manual_move_button.setEnabled(
            ready and not manual_active and not self._manual_starting
        )
        self.manual_stop_button.setEnabled(manual_active)
        self.manual_disable_button.setEnabled(enabled or disable["pending"])
        self._set_manual_input_enabled(manual_active and not disable["pending"])

    def _motor_background(
        self,
        motor: Mapping[str, Any],
        error_id: Any,
        feedback_age: Any,
        software_diagnosis: Any = "正常",
    ) -> QColor:
        severity = str(
            self._pick(motor, "severity", "status", "level", default="")
        ).lower()
        try:
            has_error = int(error_id) != 0
        except (TypeError, ValueError):
            has_error = error_id not in (None, "", "0", "—")
        has_software_fault = software_diagnosis not in {
            None,
            "",
            "正常",
            "—",
        }
        if (
            has_error
            or has_software_fault
            or severity in {"error", "fault", "critical", "failed"}
        ):
            return QColor("#ffd6d2")
        try:
            age_limit = 0.2 if "feedback_age_s" in motor else 200.0
            stale = float(feedback_age) > age_limit
        except (TypeError, ValueError):
            stale = False
        temperature = self._pick(
            motor, "temperature", "temperature_c", "temp_c", default=0
        )
        try:
            hot = float(temperature) >= 70.0
        except (TypeError, ValueError):
            hot = False
        if stale or hot or severity in {"warning", "warn", "degraded"}:
            return QColor("#fff0bd")
        return QColor("#e7f6e9")

    def _render_plc_fault(self, snapshot: dict[str, Any]) -> None:
        self._last_plc_fault_snapshot = snapshot
        self._render_fault(self._last_motor_fault_snapshot)

    def _render_fault(self, snapshot: Mapping[str, Any]) -> None:
        self._last_motor_fault_snapshot = dict(snapshot)
        self._refresh_site_exit(snapshot)
        fault = snapshot.get("global_fault", snapshot.get("fault"))
        if not fault:
            text, style = "●  全局故障：无", "faultBarOk"
        else:
            if isinstance(fault, Mapping):
                diagnoses = fault.get("diagnoses")
                diagnosis: Mapping[str, Any] = fault
                if isinstance(diagnoses, list):
                    candidates = [item for item in diagnoses if isinstance(item, Mapping)]
                    severity_order = {"critical": 4, "error": 3, "warning": 2, "warn": 2, "info": 1}
                    diagnosis = max(
                        candidates,
                        key=lambda item: severity_order.get(str(item.get("severity", "")).lower(), 0),
                        default=fault,
                    )
                message = str(fault.get("message") or "").strip()
                parts = [message] if message else []
                suspected = self._pick(diagnosis, "suspected_component", default="")
                evidence = self._pick(diagnosis, "evidence", default="")
                if isinstance(evidence, list):
                    evidence = "；".join(str(item) for item in evidence)
                action = self._pick(diagnosis, "action", default="")
                confidence = self._pick(diagnosis, "confidence", default="")
                for label, value in (("疑似部件", suspected), ("证据", evidence),
                                     ("处置", action), ("置信度", confidence)):
                    if value:
                        parts.append(f"{label}：{value}")
                trace = fault.get("can_trace_file")
                playback = snapshot.get("playback")
                capture = playback.get("can_trace") if isinstance(playback, Mapping) else None
                if isinstance(trace, str) and isinstance(capture, Mapping) and capture.get("file") == trace:
                    trace_state = capture.get("state")
                    if trace_state == "failed":
                        parts.append("CAN 原始帧保存失败，详情见网关日志")
                    elif trace_state in {"saved", "unavailable"}:
                        label = "CAN 原始帧" if trace_state == "saved" else "CAN 抓取不可用，详情"
                        parts.append(f"{label}：can-fault-traces/{trace}")
                    else:
                        parts.append("正在保存故障前后的 CAN 原始帧")
                text = "⚠  全局故障  |  " + "  |  ".join(parts or ["未提供故障描述"])
            else:
                text = f"⚠  全局故障：{fault}"
            style = "faultBarError"
        status = self._last_plc_fault_snapshot.get("status")
        messages = cabinet_fault_messages(status) if isinstance(status, Mapping) else []
        if messages:
            cabinet_text = "；".join(messages)
            text = (text + "\n配电柜：" if fault else "⚠  全局故障  |  ") + cabinet_text
            style = "faultBarError"
        if self.global_fault.text() != text:
            self.global_fault.setText(text)
        if self.global_fault.objectName() != style:
            self.global_fault.setObjectName(style)
            self.global_fault.style().unpolish(self.global_fault)
            self.global_fault.style().polish(self.global_fault)

    @staticmethod
    def _motor_disable_view(snapshot: Mapping[str, Any]) -> dict[str, Any]:
        report = snapshot.get("motor_disable")
        report = report if isinstance(report, Mapping) else {}
        motors = report.get("motors")
        rows = [row for row in motors if isinstance(row, Mapping)] if isinstance(motors, list) else []
        pending = [row for row in rows if row.get("request_error")
            or row.get("state") in {"unconfirmed", "request_failed", "pending"}
            or row.get("requires_confirmation") is True and row.get("state") != "confirmed"]
        legacy = [row for row in rows if row.get("requires_confirmation") is False
                  and row.get("state") == "unknown" and not row.get("request_error")]
        def label(row):
            return f"{row.get('bus') or row.get('can') or row.get('interface') or 'CAN?'}#{row.get('motor_id', '?')}"
        fresh_enabled = []
        station = snapshot.get("station")
        observed = snapshot.get("motors")
        observed = observed.values() if isinstance(observed, Mapping) else observed if isinstance(observed, list) else ()
        if (isinstance(station, Mapping) and station.get("motors_enabled") is False
                and not snapshot.get("feedback_read_error")):
            for motor in observed:
                if not isinstance(motor, Mapping):
                    continue
                stamp = finite_number(motor.get("timestamp_s"))
                age = finite_number(motor.get("feedback_age_s"))
                # The saved stop result cannot override a newer physical
                # enabled bit. Missing/expired values are never such evidence.
                if (motor.get("drive_enabled") is True and motor.get("lro_protocol_profile") == "v1.03"
                        and stamp is not None and stamp > 0 and age is not None and age >= 0
                        and feedback_age_s(motor, snapshot.get("timestamp_s"), 0.) <= .1+1.e-9):
                    fresh_enabled.append(label(motor))
        messages = []
        for row in pending:
            if label(row) in fresh_enabled:
                continue
            reason = row.get("request_error") or row.get("feedback_error")
            messages.append(label(row) + ("：发送失败" if row.get("request_error") or row.get("state") == "request_failed"
                                         else "：失能反馈待确认") + (f"（{reason}）" if reason else ""))
        for row in legacy:
            messages.append(label(row) + "：失能指令已发出；旧协议无使能位，仅记录指令发送结果")
        messages.extend(name + "：仍使能（新鲜实测反馈），失能待确认" for name in fresh_enabled)
        is_pending = bool(pending or fresh_enabled) or report.get("state") in {"pending", "unconfirmed", "request_failed"}
        confirmed = bool(rows) and all(row.get("state") == "confirmed" for row in rows) and not is_pending
        if confirmed:
            messages = ["已逐台确认失能：" + "、".join(label(row) for row in rows)]
        return {"pending": is_pending, "confirmed": confirmed,
                "legacy": bool(legacy), "fresh_enabled": fresh_enabled, "tooltip": "\n".join(messages)
                or ("工位失能反馈待确认；控制下发已阻止。" if is_pending else "")}

    def _new_motion_blocked_by_disable(self) -> bool:
        if not self._motor_disable_pending:
            return False
        self.statusBar().showMessage("失能待确认，控制下发已阻止；请再次点击软件失能。", 8000)
        return True

    def _sync_state(self, snapshot: Mapping[str, Any]) -> None:
        configured_value = snapshot.get("configured")
        if isinstance(configured_value, bool):
            self._configured = configured_value
        lease = snapshot.get("lease")
        owns_lease: bool | None = None
        if isinstance(lease, Mapping) and self.client.observe_lease({"lease": lease}):
            owns_lease = (
                lease.get("owner") == self.client.client_id
                and lease.get("expired") is not True
                and lease.get("revoked") is not True
            )
        station = snapshot.get("station")
        if isinstance(station, Mapping):
            station_state = station.get("state")
            station_connected = station.get("motors_discovered", station.get("backend_connected"))
            station_enabled = station.get("motors_enabled")
            station_hold = station.get("position_hold_active")
            active_limb = str(station.get("limb", "")).strip()
        else:
            station_state = None
            station_connected = None
            station_enabled = None
            station_hold = None
            active_limb = ""
        self._active_limb = active_limb or None
        if "trajectory" in snapshot:
            self._trajectory_imported = isinstance(snapshot["trajectory"], Mapping)
        configured_motors = snapshot.get("configured_motors")
        active_motor_count = (
            len(configured_motors) if isinstance(configured_motors, list) else 0
        )
        active_config_path = str(snapshot.get("config_path") or "").strip()
        if self._configured and self._active_limb:
            self.active_config_label.setText(
                f"当前生效：{self._active_limb} · {active_motor_count} 个电机"
                + (f"\n{active_config_path}" if active_config_path else "")
            )
        else:
            self.active_config_label.setText("当前生效：尚未配置")
        selected_limb = self._selected_limb()
        self.configure_button.setText(
            "重新应用模块"
            if self._active_limb and selected_limb == self._active_limb
            else "切换并应用模块"
        )
        state = self._current_station_state(snapshot)
        connected_value = self._pick(
            snapshot,
            "connected",
            "hardware_connected",
            default=station_connected,
        )
        if isinstance(connected_value, bool):
            self._connected = connected_value
            self._motors_discovered = connected_value
        elif state in {"connected", "armed", "running", "paused", "stopped"}:
            self._connected = True
        elif state in {"disconnected", "idle"}:
            self._connected = False
            self._motors_discovered = False
        if owns_lease is not None:
            self._lease_enabled = owns_lease

        if isinstance(station_enabled, bool):
            self._motors_enabled = station_enabled
        elif state in {"armed", "running", "paused"}:
            self._motors_enabled = True
        elif not self._motors_discovered:
            self._motors_enabled = False
        disable = self._motor_disable_view(snapshot)
        closing = state == "closing"
        self._motor_disable_pending = closing or disable["pending"]
        self._preflight_ok = bool(
            state == "armed" and self._trajectory_imported and self._motors_enabled
            and not self._preflight_pending and not self._default_return_pending
            and not self._motor_disable_pending
        )

        self._render_can_controls(snapshot)
        self.motor_discovery_label.setText(
            "电机\n"
            + (
                "关闭中 · 反馈未确认" if closing else
                "扫描中，等待上电就绪" if self._motor_discovery_pending else
                f"已发现 {active_motor_count} 台"
                if self._motors_discovered
                else "未发现"
            )
        )
        self.motor_enable_label.setText("使能\n" + (
            "关闭中 · 失能未确认" if closing else
            "失能待确认" if disable["pending"] else
            "已失能 · 已逐台确认" if disable["confirmed"] else
            "失能指令已发出" if disable["legacy"] else
            "是" if self._motors_enabled else "否"))
        self.motor_enable_label.setToolTip(disable["tooltip"])
        protection = station.get("protective_damping") if isinstance(station, Mapping) else None
        self.position_hold_label.setText(
            "位置保持\n关闭中 · 状态未知" if closing else
            "保护阻尼\nKd=1 · 承重未确认" if isinstance(protection, Mapping) and protection.get("active") is True
            else f"位置保持\n{'运行中' if station_hold is True else '未运行'}"
        )
        self.feedback_read_label.setText(
            "状态读取\n"
            + (
                "关闭中 · 无实时电机反馈" if closing else
                "失能待确认 · 控制下发已阻止" if disable["pending"] else
                "失能已逐台确认" if disable["confirmed"] else
                "旧协议无使能位 · 失能指令已发出" if disable["legacy"] else
                "正在确认反馈，保持未使能" if self._motor_discovery_pending else
                "正在读取固件与协议，保持未使能" if self._motor_protocols_pending(snapshot) else
                "只读、未施加力矩"
                if self._motors_discovered and not self._motors_enabled
                else ("实时控制反馈" if self._motors_enabled else "等待连接")
            )
        )
        self.feedback_read_label.setToolTip(disable["tooltip"])
        set_tone(
            self.motor_discovery_label,
            "success" if self._motors_discovered else "warning",
        )
        set_tone(
            self.motor_enable_label,
            "warning" if disable["pending"] or disable["legacy"] else
            "success" if self._motors_enabled or disable["confirmed"] else "warning",
        )
        set_tone(
            self.position_hold_label,
            "success" if station_hold is True else "warning",
        )
        set_tone(
            self.feedback_read_label,
            "warning" if disable["pending"] or disable["legacy"] else
            "success" if self._motors_discovered and not self._motor_protocols_pending(snapshot) else "warning",
        )
        self._refresh_configuration_buttons()
        self._sync_preflight_controls(state)
        self.pause_button.setEnabled(state == "running")
        self.resume_button.setEnabled(state == "paused" and not self._motor_disable_pending)
        self.stop_button.setEnabled(state in {"running", "paused"})
        completion = (snapshot.get("playback") or {}).get("completion") or {}
        if completion.get("active") is True:
            phase = completion.get("phase")
            self.pause_button.setEnabled(phase in {"running", "finishing_cycle"} and state == "running")
            self.resume_button.setEnabled(phase in {"running", "finishing_cycle"} and state == "paused"
                                          and not self._motor_disable_pending)
            self.stop_button.setEnabled(phase in {"running", "finishing_cycle", "approaching", "approach_settling"})
        self.reset_button.setEnabled(
            self._motors_discovered
            and self._motors_enabled
            and state in {"connected", "armed", "completed"}
            and not self._default_return_pending and not self._preflight_pending
            and not self._motor_disable_pending
        )
        self.motor_fault_reset_button.setEnabled(
            self._configured and self._can_connected and not self._motors_enabled
            and self._can_command_id is None
            and not self._motor_fault_reset_pending
            and state in {"disconnected", "connected", "fault", "armed", "completed"}
            and not self._motor_disable_pending
        )
        self.disable_button.setEnabled(self._motors_enabled or self._motor_disable_pending)
        if self._motor_disable_pending:
            self.manual_move_button.setEnabled(False)
            self.manual_disable_button.setEnabled(True)
            self._set_manual_input_enabled(False)
            self.manual_command_timer.stop()
            self._manual_command_queued = False

    def _render_can_controls(self, snapshot: Mapping[str, Any]) -> None:
        can = snapshot.get("can")
        evidence = self._can_evidence
        now = time.monotonic()
        if evidence is not None and self._can_evidence_revision != snapshot.get("config_revision"):
            self._can_evidence = evidence = None
        if evidence is not None:
            sampled = can.get("sampled_monotonic_s") if isinstance(can, Mapping) else None
            confirmed = evidence.get("sampled_monotonic_s")
            if isinstance(sampled, (int, float)) and isinstance(confirmed, (int, float)) and sampled >= confirmed:
                self._can_evidence = None
            elif isinstance(confirmed, (int, float)) and 0 <= now - confirmed < CAN_EVIDENCE_TTL_S:
                can = evidence
        fresh = isinstance(can, Mapping) and can.get("stale") is not True
        sampled = can.get("sampled_monotonic_s") if fresh else None
        self._can_status_expires_at = None
        if isinstance(sampled, (int, float)):
            fresh = 0 <= now - sampled < CAN_EVIDENCE_TTL_S
            if fresh:
                self._can_status_expires_at = sampled + CAN_EVIDENCE_TTL_S
        details = []
        if fresh:
            all_up = can.get("all_up", can.get("connected"))
            if isinstance(all_up, bool):
                self._can_connected = all_up
            interfaces = can.get("interfaces")
            for item in interfaces if isinstance(interfaces, list) else ():
                if isinstance(item, Mapping):
                    name = item.get("interface", item.get("name", "can?"))
                    state = item.get("bus_state") or ("up" if item.get("up") else "down")
                    details.append(f"{name}:{state}")
        command = self._can_command_status
        pending = self._can_command_id is not None
        if command == "pending":
            label = "正在连接，等待工位确认"
        elif command == "unknown":
            label = "结果未确认 · 请核对原请求"
        elif command == "failed":
            label = "连接未完成 · 查看原因"
        elif not fresh:
            label = "等待刷新接口状态" if not self._can_connected else "此前已连接 · 等待刷新状态"
        else:
            label = ("已连接" if self._can_connected else "未连接") + " · " + ("，".join(details) or "无接口证据")
        self.can_status_label.setText("CAN\n" + label)
        self.can_status_label.setToolTip(self._can_command_detail + (
            "。如仍未确认，请正常关闭工位后重开。" if command == "unknown" else ""))
        set_tone(self.can_status_label, "success" if fresh and self._can_connected and not command else "warning")
        self.can_connect_button.setText(
            "核对连接结果" if command == "unknown" else "连接中…" if pending else "1. 连接 CAN"
        )
        self.can_connect_button.setEnabled(
            not self._can_command_checking and (command == "unknown" or (
                not pending and self._configured and (not self._can_connected or command == "failed")))
        )
        self.discover_button.setEnabled(
            not pending and command != "failed" and fresh and self._configured and self._can_connected
            and not self._motors_discovered and not self._motor_discovery_pending
        )
        self._refresh_motor_enable_button(snapshot)
        self.disconnect_button.setEnabled(
            not pending and (self._can_connected or self._motors_discovered)
        )

    @staticmethod
    def _motor_protocols_pending(snapshot: Mapping[str, Any]) -> bool:
        station = snapshot.get("station")
        return isinstance(station, Mapping) and station.get("motor_protocols_pending") is True

    def _refresh_motor_enable_button(self, snapshot: Mapping[str, Any]) -> None:
        reading = self._motors_discovered and self._motor_protocols_pending(snapshot)
        if self._motor_enable_pending:
            label = "使能请求处理中…"
        elif reading:
            label = "读取固件与协议…"
        else:
            label = "3. 确认使能"
        self.enable_motors_button.setText(label)
        self.enable_motors_button.setEnabled(
            snapshot.get("state") != "closing" and self._can_command_id is None
            and self._motors_discovered and not self._motors_enabled and not reading and not self._motor_enable_pending
            and not self._motor_fault_reset_pending and not self._motor_discovery_pending
            and not self._motor_disable_pending
        )

    @staticmethod
    def _current_station_state(snapshot: Mapping[str, Any]) -> str:
        station = snapshot.get("station")
        if isinstance(station, Mapping) and station.get("state") is not None:
            return str(station["state"]).lower()
        return str(FactoryMainWindow._pick(
            snapshot, "state", "playback_state", "status", default=""
        )).lower()

    def _sync_preflight_controls(self, state: str) -> None:
        reason = ""
        if self._motor_disable_pending:
            reason = "失能待确认，控制下发已阻止；请再次点击软件失能。"
        elif self._default_return_pending:
            reason = "正在回默认位，请等待回位完成。"
        elif self._preflight_pending:
            reason = "正在执行安全预检，请等待网关确认。"
        elif not self._trajectory_imported:
            reason = "尚未导入轨迹，请先选择轨迹。"
        elif not self._motors_enabled:
            reason = "电机尚未使能，请在样机配置页确认使能。"
        elif state == "armed":
            reason = "运动预检已通过；样机与用例部位兼容即可运行，无需预先关联计划。"
        elif state == "completed":
            reason = "上一轮已完成，请导入下一条轨迹或回默认位后重新预检。"
        elif state in {"running", "paused", "stopping"}:
            reason = "老化运行尚未结束，当前不能执行预检。"
        elif state == "fault":
            reason = "样机处于故障状态，请先处理故障。"
        elif state != "connected":
            reason = f"等待样机就绪，当前状态：{state or '未知'}。"
        self.preflight_button.setEnabled(not reason)
        self.preflight_button.setToolTip(
            reason or "根据当前轨迹和实时电机反馈执行安全预检。"
        )
        self.start_button.setEnabled(
            self._motors_enabled and self._preflight_ok and state == "armed"
            and not self._preflight_pending and not self._default_return_pending
            and not self._motor_disable_pending
        )
        if reason:
            self.preflight_result.setText(reason)
            color = "#116329" if self._preflight_ok else "#8a5a00"
            self.preflight_result.setStyleSheet(f"color: {color}; font-weight: 700;")

    def _preflight_finished(self) -> None:
        self._preflight_pending = False
        if self._last_snapshot:
            self._sync_state(self._last_snapshot)

    def _default_return_finished(self) -> None:
        self._default_return_pending = False
        if self._last_snapshot:
            self._sync_state(self._last_snapshot)

    def _choose_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择电机配置", "", "YAML 配置 (*.yaml *.yml);;所有文件 (*)"
        )
        if path:
            limb = self._selected_limb()
            if not limb:
                QMessageBox.warning(self, "未选择部位", "请先在部位下拉框选择总成。")
                return
            self.upload_config_button.setEnabled(False)
            self._run_rest(
                "导入 YAML",
                lambda: self.client.config_upload(path, limb),
                self._config_preview_received,
                on_finished=lambda: self.upload_config_button.setEnabled(True),
            )

    def _preview_config(self) -> None:
        path = self.config_path.text().strip()
        limb = self._selected_limb()
        if not path or not limb:
            QMessageBox.warning(self, "信息不完整", "请填写网关配置路径并选择部位。")
            return
        self.preview_config_button.setEnabled(False)
        self._run_rest(
            "读取 YAML",
            lambda: self.client.config_preview(path, limb),
            self._config_preview_received,
            on_finished=lambda: self.preview_config_button.setEnabled(True),
        )

    def _config_preview_received(self, payload: Any) -> None:
        data = dict(payload) if isinstance(payload, Mapping) else {}
        result = data.get("result")
        if isinstance(result, Mapping):
            data = dict(result)
        motors = data.get("motors")
        groups = data.get("bus_groups")
        if not isinstance(motors, list) or not isinstance(groups, list):
            QMessageBox.critical(self, "YAML 无效", "网关未返回有效的电机参数。")
            return
        self._config_preview = data
        preview_limb = str(data.get("limb", "")).strip()
        if preview_limb and preview_limb != self._selected_limb():
            self.limb.setCurrentText(preview_limb)
        config_path = str(data.get("config_path", "")).strip()
        if config_path:
            self.config_path.setText(config_path)
            self.config_path.setCursorPosition(0)
        self._populate_motor_config(motors)
        self._populate_can_bindings(groups)
        self.config_validation_label.setText(
            f"已识别 {len(motors)} 个电机、{len(groups)} 个总线组；"
            "请检查参数并选择 CAN。"
        )
        self.config_summary_label.setText(
            f"待应用：{limb_label(preview_limb or self._selected_limb())} · "
            f"{len(motors)} 个电机 · {len(groups)} 个 CAN 总线组"
        )
        self._refresh_configuration_buttons()
        self._show_module_config_dialog()
        self._refresh_can_interfaces()

    def _populate_motor_config(self, motors: list[Any]) -> None:
        self.config_motor_table.setRowCount(len(motors))
        keys = (
            "index",
            "joint_name",
            "motor_id",
            "motor_type",
            "motor_model",
            "zero_offset",
            "kp",
            "kd",
            "sign",
        )
        for row, raw in enumerate(motors):
            motor = raw if isinstance(raw, Mapping) else {}
            for column, key in enumerate(keys):
                item = QTableWidgetItem(str(motor.get(key, "")))
                if column in {0, 1}:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if column != 1:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.config_motor_table.setItem(row, column, item)

    def _populate_can_bindings(self, groups: list[Any]) -> None:
        self.can_binding_table.setRowCount(len(groups))
        interface_names = [
            str(item.get("interface"))
            for item in self._available_can
            if isinstance(item, Mapping) and item.get("interface")
        ]
        if not interface_names:
            interface_names = [f"can{index}" for index in range(5)]
        for row, raw in enumerate(groups):
            group = raw if isinstance(raw, Mapping) else {}
            group_item = QTableWidgetItem(str(group.get("index", row)))
            count_item = QTableWidgetItem(str(group.get("motor_count", "")))
            group_item.setFlags(group_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            count_item.setFlags(count_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            group_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            count_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.can_binding_table.setItem(row, 0, group_item)
            self.can_binding_table.setItem(row, 1, count_item)

            interface = QComboBox()
            interface.addItems(interface_names)
            preferred_interface = str(group.get("default_interface", f"can{row}"))
            preferred_index = interface.findText(preferred_interface)
            if preferred_index >= 0:
                interface.setCurrentIndex(preferred_index)
            elif row < interface.count():
                interface.setCurrentIndex(row)
            mode = QComboBox()
            mode.addItem("CAN-FD", "canfd")
            mode.addItem("经典 CAN", "can")
            bitrate = QComboBox()
            for value in (125_000, 250_000, 500_000, 1_000_000):
                bitrate.addItem(f"{value // 1000} kbit/s", value)
            bitrate.setCurrentIndex(bitrate.count() - 1)
            dbitrate = QComboBox()
            for value in (1_000_000, 2_000_000, 4_000_000, 5_000_000):
                dbitrate.addItem(f"{value // 1_000_000} Mbit/s", value)
            dbitrate.setCurrentIndex(dbitrate.count() - 1)
            status_item = QTableWidgetItem("待刷新")
            status_item.setFlags(status_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            mode.currentIndexChanged.connect(
                lambda _index, mode=mode, data=dbitrate: data.setEnabled(
                    mode.currentData() == "canfd"
                )
            )
            interface.currentTextChanged.connect(
                lambda _name, row=row: self._update_can_binding_status(row)
            )
            self.can_binding_table.setCellWidget(row, 2, interface)
            self.can_binding_table.setCellWidget(row, 3, mode)
            self.can_binding_table.setCellWidget(row, 4, bitrate)
            self.can_binding_table.setCellWidget(row, 5, dbitrate)
            self.can_binding_table.setItem(row, 6, status_item)
            self._update_can_binding_status(row)

    def _refresh_can_interfaces(self) -> None:
        self.refresh_can_button.setEnabled(False)
        self._run_rest(
            "刷新 CAN",
            self.client.can_interfaces,
            self._can_interfaces_received,
            quiet=True,
            on_finished=lambda: self.refresh_can_button.setEnabled(True),
        )

    def _can_interfaces_received(self, payload: Any) -> None:
        try:
            selected = self._bus_bindings_from_table()
        except (TypeError, ValueError):
            selected = []
        data = dict(payload) if isinstance(payload, Mapping) else {}
        result = data.get("result")
        if isinstance(result, Mapping):
            data = dict(result)
        items = data.get("items", data.get("interfaces", []))
        self._available_can = [
            dict(item) for item in items if isinstance(item, Mapping)
        ]
        groups = self._config_preview.get("bus_groups", [])
        if isinstance(groups, list) and groups:
            self._populate_can_bindings(groups)
            for row, binding in enumerate(selected):
                if row >= self.can_binding_table.rowCount():
                    break
                for column, value in (
                    (2, binding["interface"]),
                    (3, binding["mode"]),
                    (4, binding["bitrate"]),
                    (5, binding["dbitrate"]),
                ):
                    combo = self.can_binding_table.cellWidget(row, column)
                    if not isinstance(combo, QComboBox) or value is None:
                        continue
                    index = combo.findData(value)
                    if column == 2:
                        index = combo.findText(str(value))
                    if index >= 0:
                        combo.setCurrentIndex(index)
        for row in range(self.can_binding_table.rowCount()):
            self._update_can_binding_status(row)

    def _update_can_binding_status(self, row: int) -> None:
        widget = self.can_binding_table.cellWidget(row, 2)
        item = self.can_binding_table.item(row, 6)
        if not isinstance(widget, QComboBox) or item is None:
            return
        name = widget.currentText()
        status = next(
            (
                entry
                for entry in self._available_can
                if str(entry.get("interface", "")) == name
            ),
            None,
        )
        if status is None:
            item.setText("未检测到")
            return
        owner = status.get("owner")
        state = "已开启" if status.get("up") else "未开启"
        if not status.get("exists", True):
            state = "不存在"
        if owner and owner != self.client.client_id:
            state += f" / 占用:{owner}"
        item.setText(state)

    def _motor_overrides_from_table(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row in range(self.config_motor_table.rowCount()):
            values = [
                self.config_motor_table.item(row, column).text().strip()
                for column in range(self.config_motor_table.columnCount())
            ]
            result.append(
                {
                    "index": int(values[0]),
                    "motor_id": int(values[2]),
                    "motor_type": values[3],
                    "motor_model": int(values[4]),
                    "zero_offset": float(values[5]),
                    "kp": float(values[6]),
                    "kd": float(values[7]),
                    "sign": float(values[8]),
                }
            )
        return result

    def _bus_bindings_from_table(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row in range(self.can_binding_table.rowCount()):
            interface = self.can_binding_table.cellWidget(row, 2)
            mode = self.can_binding_table.cellWidget(row, 3)
            bitrate = self.can_binding_table.cellWidget(row, 4)
            dbitrate = self.can_binding_table.cellWidget(row, 5)
            if not all(
                isinstance(widget, QComboBox)
                for widget in (interface, mode, bitrate, dbitrate)
            ):
                raise ValueError(f"CAN 总线组 {row} 尚未完成配置")
            name = interface.currentText().strip()
            is_fd = mode.currentData() == "canfd"
            result.append(
                {
                    "index": row,
                    "interface": name,
                    "mode": "canfd" if is_fd else "can",
                    "bitrate": int(bitrate.currentData()),
                    "dbitrate": int(dbitrate.currentData()) if is_fd else None,
                }
            )
        return result

    def _show_module_config_dialog(self) -> None:
        self._activate_dialog_navigation(6)
        self.module_config_dialog.show()
        self.module_config_dialog.raise_()
        self.module_config_dialog.activateWindow()

    def _new_module_window(self) -> None:
        if self._new_window_fd is None:
            self.statusBar().showMessage("请从 RP1 上位机启动器启动后再打开独立窗口。", 6000)
            return
        try:
            os.write(self._new_window_fd, b"+")
        except OSError:
            self.statusBar().showMessage("未能通知启动器打开独立窗口，请检查上位机运行状态。", 6000)
            return
        self.statusBar().showMessage("已请求打开独立窗口。", 3000)

    def _selected_limb(self) -> str:
        if not hasattr(self, "limb"):
            return ""
        data = self.limb.currentData()
        if isinstance(data, str) and data:
            return data
        return self.limb.currentText().strip()

    def _suggest_config(self, limb: str) -> None:
        suggestions = {
            "left_arm": "left_arm_motors.yaml",
            "right_arm": "right_arm_motors.yaml",
            "left_short_arm": "left_short_arm_motors.yaml",
            "right_short_arm": "right_short_arm_motors.yaml",
            "left_leg": "left_leg_motors.yaml",
            "right_leg": "right_leg_motors.yaml",
            "left_short_leg": "left_short_leg_motors.yaml",
            "right_short_leg": "right_short_leg_motors.yaml",
            "waist_hip": "waist_hip_motors.yaml",
            "biped_waist": "biped_waist_motors.yaml",
            "upper_body": "upper_body_motors.yaml",
        }
        current = self.config_path.text().strip()
        if not current or current.startswith("/etc/rp1-factory-hmi/") or (not Path(current).is_absolute() and current in {value.lstrip("/") for value in suggestions.values()}):
            self.config_path.setText(suggestions.get(limb, current).lstrip("/"))
            self.config_path.setCursorPosition(0)
        if self._config_preview and self._config_preview.get("limb") != limb:
            self._config_preview = {}
            if hasattr(self, "config_motor_table"):
                self.config_motor_table.setRowCount(0)
                self.can_binding_table.setRowCount(0)
                self.config_validation_label.setText(
                    "部位已改变，请重新导入或读取 YAML。"
                )
                self.config_summary_label.setText(f"待应用：{limb} · 参数尚未载入")
        self._refresh_sample_choices()
        self._refresh_case_choices()
        self.configure_button.setText(
            "重新应用模块"
            if self._active_limb and limb == self._active_limb
            else "切换并应用模块"
        )
        can_apply = bool(self._config_preview) and not self._configuration_pending and self._can_command_id is None
        self.configure_button.setEnabled(can_apply)
        if hasattr(self, "apply_editor_button"):
            self.apply_editor_button.setEnabled(can_apply)

    def _configure(self) -> None:
        if self._can_command_id is not None or not self._sample_selection_allowed():
            return
        config_path = self.config_path.text().strip()
        robot_id = self.robot_id.text().strip()
        limb = self._selected_limb()
        if not config_path or not robot_id or not limb:
            QMessageBox.warning(
                self, "信息不完整", "请选择配置，并填写总成和样机编号。"
            )
            return
        if not self._config_preview:
            QMessageBox.warning(
                self,
                "尚未识别 YAML",
                "请先打开“模块参数”弹窗，导入 YAML 或读取网关路径。",
            )
            self._show_module_config_dialog()
            return
        switching_live_module = self._can_connected or self._motors_discovered
        if switching_live_module:
            answer = QMessageBox.question(
                self,
                "确认切换模块",
                f"当前生效模块为 {self._active_limb or '未知'}，待应用模块为 "
                f"{limb}。\n\n切换会立即停止运动、软件失能、断开电机和 CAN，"
                "并清除旧轨迹。确认继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            bus_bindings = self._bus_bindings_from_table()
            motor_overrides = self._motor_overrides_from_table()
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "配置参数无效", str(exc))
            self._show_module_config_dialog()
            return
        self._configuration_pending = True
        self.configure_button.setEnabled(False)
        self.apply_editor_button.setEnabled(False)
        self.clear_config_button.setEnabled(False)

        def apply_configuration() -> Any:
            if switching_live_module:
                self.client.clear_configuration()
            return self.client.configure(
                config_path,
                limb,
                str(self.backend.currentData()),
                bus_bindings=bus_bindings,
                motor_overrides=motor_overrides,
            )

        self._run_rest(
            "应用配置",
            apply_configuration,
            self._configured_ok,
            on_finished=self._configuration_operation_finished,
        )

    def _configured_ok(self, payload: Any) -> None:
        from factory_hmi.core.mujoco_completion import ARM_LIMBS
        supported = self._selected_limb() in ARM_LIMBS
        self.mujoco_completion.setEnabled(supported)
        self.mujoco_completion.setChecked(supported)
        self._configured = True
        self._lease_enabled = True
        self._trajectory_imported = False
        self._preflight_ok = False
        self._can_connected = False
        self._reset_can_command()
        self._motors_discovered = False
        self._motors_enabled = False
        self.configure_button.setEnabled(True)
        self.import_button.setEnabled(True)
        self.preflight_button.setEnabled(False)
        self.can_connect_button.setEnabled(True)
        self.discover_button.setEnabled(False)
        self.enable_motors_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self._clear_trajectory_selection()
        bindings = self._bus_bindings_from_table()
        interfaces = ", ".join(str(item["interface"]) for item in bindings)
        self.config_summary_label.setText(
            f"{limb_label(self._selected_limb())} · "
            f"{self.config_motor_table.rowCount()} 个电机 · {interfaces} · 已应用"
        )
        self.module_config_dialog.accept()
        self.setWindowTitle(
            f"可靠性测试上位机 - {limb_label(self._selected_limb())} - {interfaces}"
        )
        data = dict(payload) if isinstance(payload, Mapping) else {}
        snapshot = data.get("snapshot", data.get("result"))
        if isinstance(snapshot, Mapping):
            data = dict(snapshot)
        if data:
            self._render_snapshot(data)

    def _configuration_operation_finished(self) -> None:
        self._configuration_pending = False
        self._refresh_configuration_buttons()

    def _refresh_configuration_buttons(self) -> None:
        available = (not self._configuration_pending and self._can_command_id is None
                     and self._last_snapshot.get("state") != "closing")
        can_apply = bool(self._config_preview) and available
        self.configure_button.setEnabled(can_apply)
        self.apply_editor_button.setEnabled(can_apply)
        self.clear_config_button.setEnabled(self._configured and available)

    def _clear_trajectory_selection(self) -> None:
        self._trajectory_imported = False
        self._preflight_ok = False
        self._last_trajectory = {}
        self.trajectory_path.clear()
        self.trajectory_info.setText("尚未导入轨迹")
        self.preflight_result.setText("等待轨迹导入")
        self.preflight_button.setEnabled(False)
        self.start_button.setEnabled(False)

    def _clear_configuration(self) -> None:
        if not self._configured or self._can_command_id is not None:
            return
        answer = QMessageBox.question(
            self,
            "确认清除当前配置",
            "这会立即停止运动、软件失能、断开电机和 CAN，并清除当前轨迹。确认继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._configuration_pending = True
        self.configure_button.setEnabled(False)
        self.apply_editor_button.setEnabled(False)
        self.clear_config_button.setEnabled(False)
        self._run_rest(
            "清除当前配置",
            self.client.clear_configuration,
            self._configuration_cleared_ok,
            on_finished=self._configuration_operation_finished,
        )

    def _configuration_cleared_ok(self, payload: Any) -> None:
        self._reset_can_command()
        self._configured = False
        self._lease_enabled = False
        self._can_connected = False
        self._motors_discovered = False
        self._motors_enabled = False
        self._connected = False
        self._active_limb = None
        self._clear_trajectory_selection()
        self.active_config_label.setText("当前生效：尚未配置")
        data = dict(payload) if isinstance(payload, Mapping) else {}
        result = data.get("result")
        if isinstance(result, Mapping):
            data = dict(result)
        if data:
            self._render_snapshot(data)

    def _choose_trajectory(self) -> None:
        selected_limb = self._selected_limb()
        if not self._configured or self._active_limb != selected_limb:
            QMessageBox.warning(
                self,
                "模块配置尚未生效",
                f"当前生效模块：{self._active_limb or '无'}\n"
                f"待应用模块：{selected_limb or '无'}\n\n"
                "请先点击“切换并应用模块”，确认监控表关节数量更新后再导入轨迹。",
            )
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "导入轨迹", "", "NumPy 轨迹 (*.npz);;所有文件 (*)"
        )
        if not path:
            return
        self.trajectory_path.setText(path)
        self.import_button.setEnabled(False)
        self._run_rest(
            "导入轨迹",
            lambda: self.client.trajectory_upload(path),
            self._trajectory_imported_ok,
            on_finished=lambda: self.import_button.setEnabled(True),
        )

    def _trajectory_imported_ok(self, payload: Any) -> None:
        self.import_button.setEnabled(True)
        data = dict(payload) if isinstance(payload, Mapping) else {}
        result = data.get("result")
        if isinstance(result, Mapping):
            data = dict(result)
        self._last_trajectory = data
        self._trajectory_imported = True
        self._preflight_ok = False
        preflight = data.get("preflight")
        violations = data.get("preflight_violations", data.get("violations", []))
        if not isinstance(violations, list):
            violations = [violations] if violations else []
        warnings: list[Any] = []
        if isinstance(preflight, Mapping):
            raw_warnings = preflight.get("warnings", [])
            warnings = (
                raw_warnings if isinstance(raw_warnings, list) else [raw_warnings]
            )
        sha = self._pick(data, "sha256", "hash")
        frames = self._pick(data, "frames", "frame_count")
        duration = self._pick(data, "duration", "duration_s")
        max_speed = self._pick(data, "max_speed", "max_speed_rad_s", default=None)
        if max_speed is None and isinstance(preflight, Mapping):
            max_speed = self._pick(preflight, "max_velocity_rad_s")
        violation_text = (
            "无"
            if not violations
            else "\n  • "
            + "\n  • ".join(self._format_violation(item) for item in violations)
        )
        warning_text = (
            "无"
            if not warnings
            else "\n  • "
            + "\n  • ".join(self._format_violation(item) for item in warnings)
        )
        self.trajectory_info.setText(
            f"SHA-256：{sha}\n帧数：{frames}\n时长：{duration} s\n"
            f"轨迹峰值速度（文件参考）：{max_speed}\n轨迹文件检查违规：{violation_text}\n"
            f"文件检查提示（启动仍需实时预检）：{warning_text}"
        )
        self.preflight_result.setText("轨迹已解析，请执行预检确认。")
        snapshot = payload.get("snapshot") if isinstance(payload, Mapping) else None
        if isinstance(snapshot, Mapping):
            self._render_snapshot(dict(snapshot))
        else:
            self._sync_preflight_controls(self._current_station_state(self._last_snapshot))

    @staticmethod
    def _format_violation(item: Any) -> str:
        if isinstance(item, Mapping):
            return str(
                item.get("message")
                or item.get("detail")
                or json.dumps(dict(item), ensure_ascii=False)
            )
        return str(item)

    def _confirm_preflight(self) -> None:
        if self._new_motion_blocked_by_disable():
            return
        if self._preflight_pending or self._default_return_pending:
            return
        current_state = self._current_station_state(self._last_snapshot)
        if (not self._trajectory_imported or not self._motors_enabled
                or current_state not in {"connected", "armed"}):
            self._sync_preflight_controls(current_state)
            return
        violations = self._last_trajectory.get(
            "preflight_violations",
            self._last_trajectory.get("violations", []),
        )
        preflight = self._last_trajectory.get("preflight")
        explicitly_unsafe = (
            isinstance(preflight, Mapping) and preflight.get("safe") is False
        )
        if violations or explicitly_unsafe:
            self._preflight_ok = False
            self.preflight_result.setText("预检不通过：必须解决全部违规后重新导入。")
            self.preflight_result.setStyleSheet("color: #b42318; font-weight: 700;")
            QMessageBox.critical(
                self, "预检不通过", "轨迹存在预检违规，禁止连接和启动。"
            )
            return
        if current_state == "armed":
            self._preflight_ok = True
            self.preflight_result.setText("✓ 预检通过，当前已经处于 Armed 状态。")
            self.preflight_result.setStyleSheet("color: #116329; font-weight: 700;")
            self.preflight_button.setEnabled(False)
            self.start_button.setEnabled(True)
            return
        self._preflight_ok = False
        self._preflight_pending = True
        self.preflight_result.setText("正在执行实时安全预检，等待网关确认…")
        self.preflight_result.setStyleSheet("color: #8a5a00; font-weight: 700;")
        self.preflight_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self._run_rest(
            "进入 Armed",
            self.client.arm,
            self._armed_ok,
            on_finished=self._preflight_finished,
        )

    def _armed_ok(self, payload: Any) -> None:
        self._preflight_pending = False
        self._preflight_ok = True
        self._preflight_recheck_after_reset = False
        self.preflight_result.setText("✓ 预检通过，已进入 Armed 状态。")
        self.preflight_result.setStyleSheet("color: #116329; font-weight: 700;")
        self.preflight_button.setEnabled(False)
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload)
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
                approach = ((snapshot.get("trajectory") or {}).get("preflight") or {}).get("approach")
                if isinstance(approach, Mapping) and approach.get("required"):
                    distance = math.degrees(float(approach.get("max_distance_rad") or 0))
                    condition = ("按工位运行跟踪范围确认，实际起点偏差会保留在记录中。"
                        if approach.get("position_tolerance_source") == "runtime_tracking_limit"
                        else "按明确配置的到位条件确认后开始测试计时。")
                    self.preflight_result.setText(
                        f"✓ 预检通过；点击开始后先缓慢接近首帧，最大移动{distance:.1f}°，"
                        f"计划约{float(approach.get('duration_s') or 0):.1f}秒，" + condition)
        else:
            self._poll_snapshot()

    def _connect_can(self) -> None:
        if self._can_command_checking:
            return
        if self._can_command_id is not None:
            if self._can_command_status == "unknown":
                self._poll_can_command()
            return
        if self._configuration_pending or self._motor_discovery_pending:
            return
        revision = self._last_snapshot.get("config_revision")
        generation = self.client.lease_generation
        if not revision or not generation or not self._lease_enabled:
            self.statusBar().showMessage("请刷新工位配置和控制状态后再连接 CAN。", 5000)
            self._poll_snapshot()
            return
        try:
            bindings = self._bus_bindings_from_table()
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "CAN 配置无效", str(exc))
            return
        command_id = uuid.uuid4().hex
        self._can_command_id = command_id
        self._can_command_generation = generation
        self._can_command_started = time.monotonic()
        self._can_evidence = None
        self._show_can_command("pending", "正在配置并核对 CAN 接口")
        self._can_command_timer.start()
        self._check_can_command(command_id, lambda: self.client.can_connect(
            bindings, command_id=command_id, expected_config_revision=revision,
            expected_lease_generation=generation,
        ), submitting=True)

    def _poll_can_command(self) -> None:
        command_id = self._can_command_id
        if command_id is not None:
            self._check_can_command(command_id, lambda: self.client.can_connect_receipt(command_id))

    def _check_can_command(self, command_id: str, operation: Callable[[], Any], *, submitting=False) -> None:
        if self._closing or self._can_command_checking:
            return
        self._can_command_checking = True
        self._render_can_controls(self._last_snapshot)

        def accept(payload: Any) -> None:
            if self._closing or command_id != self._can_command_id:
                return
            receipt = payload.get("result") if isinstance(payload, Mapping) else None
            if not isinstance(receipt, Mapping) or receipt.get("command_id") != command_id:
                self._show_can_command("unknown", "未收到匹配的工位回执；只查询原编号")
                return
            status = receipt.get("status")
            detail = str(receipt.get("error") or "")
            if status == "connected":
                result = receipt.get("result")
                evidence = result.get("can") if isinstance(result, Mapping) else None
                if not isinstance(evidence, Mapping) or evidence.get("all_up") is not True:
                    self._show_can_command("unknown", "回执缺少接口核验信息")
                    return
                generation = self._can_command_generation
                self._reset_can_command()
                if (self._lease_enabled and self.client.lease_generation == generation
                        and result.get("config_revision") == self._last_snapshot.get("config_revision")):
                    self._can_evidence = evidence
                    self._can_evidence_revision = result.get("config_revision")
                self._show_can_command("", "")
                self.statusBar().showMessage("CAN 连接已确认。", 5000)
                self._poll_snapshot()
            elif status == "failed":
                self._reset_can_command()
                self._show_can_command("failed", detail or "请检查接口和工位配置")
            elif status == "pending" and time.monotonic() - self._can_command_started < CAN_RECEIPT_TIMEOUT_S:
                self._show_can_command("pending", "工位仍在处理此连接请求")
                if not self._can_command_timer.isActive():
                    self._can_command_timer.start()
            elif status == "not_found" and time.monotonic() - self._can_command_started < CAN_RECEIPT_APPEARANCE_S:
                # The POST response may have been lost before the receipt appeared.
                return
            else:
                self._show_can_command("unknown", detail or "工位没有返回最终结果；未重发连接")

        def failed(exc: Exception) -> None:
            if self._closing or command_id != self._can_command_id:
                return
            if (submitting and isinstance(exc, GatewayHTTPError)
                    and exc.status_code in {400, 401, 403, 409, 410, 422, 429}):
                self._reset_can_command()
                self._show_can_command("failed", str(exc.detail or exc))
            elif not submitting and isinstance(exc, GatewayHTTPError) and exc.status_code == 404:
                self._show_can_command("unknown", "网关不支持查询连接回执，请核对运行版本；未重发连接")
            elif time.monotonic() - self._can_command_started >= CAN_RECEIPT_TIMEOUT_S:
                self._show_can_command("unknown", "暂时无法读取工位回执；未重发连接")
            elif self._can_command_status == "pending":
                self._show_can_command("pending", "暂未读到回执，继续核对原请求")

        def finished() -> None:
            self._can_command_checking = False
            if not self._closing:
                self._render_can_controls(self._last_snapshot)

        self._run_rest("核对 CAN 连接", operation, accept, quiet=True, on_failure=failed, on_finished=finished)

    def _reset_can_command(self) -> None:
        self._can_command_timer.stop()
        self._can_command_id = None
        self._can_command_generation = None
        self._can_command_status = ""
        self._can_command_detail = ""
        self._can_evidence = None

    def _show_can_command(self, status: str, detail: str) -> None:
        self._can_command_status = status
        self._can_command_detail = detail
        if status != "pending":
            self._can_command_timer.stop()
        self._render_can_controls(self._last_snapshot)
        self._refresh_configuration_buttons()
        if status == "failed":
            self.statusBar().showMessage("CAN 连接未完成：" + detail, 8000)
        if self._can_command_id is not None:
            self.motor_fault_reset_button.setEnabled(False)

    def _discover_motors(self) -> None:
        if self._motor_discovery_pending or self._can_command_id is not None:
            return
        if self._can_status_expires_at is not None and time.monotonic() >= self._can_status_expires_at:
            self._render_can_controls(self._last_snapshot)
            return
        if self._motors_discovered:
            QMessageBox.information(
                self,
                "电机已连接",
                "电机已经连接，无需重复扫描。如需重新扫描，请先断开连接。",
            )
            return
        self._motor_discovery_pending = True
        self.discover_button.setEnabled(False)
        self.enable_motors_button.setEnabled(False)
        self.motor_discovery_label.setText("电机\n扫描中，等待上电就绪")
        self.feedback_read_label.setText("状态读取\n正在确认反馈，保持未使能")
        self._run_rest(
            "连接/扫描电机",
            self.client.discover_motors,
            self._motors_discovered_ok,
            on_finished=self._motor_discovery_finished,
        )

    def _motor_discovery_finished(self) -> None:
        self._motor_discovery_pending = False
        self.discover_button.setEnabled(
            self._can_connected and not self._motors_discovered
        )
        if not self._motors_discovered:
            self.motor_discovery_label.setText("电机\n扫描未完成")
            self.feedback_read_label.setText("状态读取\n请查看缺失反馈并保持未使能")

    def _motors_discovered_ok(self, payload: Any) -> None:
        self._motor_discovery_pending = False
        self._motors_discovered = True
        self._connected = True
        self._lease_enabled = True
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload)
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        self._refresh_motor_enable_button(self._last_snapshot)
        self.disconnect_button.setEnabled(True)

    def _enable_motors(self) -> None:
        self._refresh_motor_enable_button(self._last_snapshot)
        if not self.enable_motors_button.isEnabled():
            return
        answer = QMessageBox.question(
            self,
            "电机使能安全确认",
            "确认物理急停有效、测试区域无人、机构无干涉？\n"
            "继续将使能全部已发现电机；任一电机失败会回滚全部使能。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        # A fresh snapshot can arrive while the confirmation dialog is open.
        self._refresh_motor_enable_button(self._last_snapshot)
        if not self.enable_motors_button.isEnabled():
            return
        self._motor_enable_pending = True
        self._refresh_motor_enable_button(self._last_snapshot)
        self._run_rest(
            "确认并使能电机",
            lambda: self.client.enable_motors(physical_estop_confirmed=True),
            self._motors_enabled_ok,
            on_finished=self._motor_enable_finished,
        )

    def _motor_enable_finished(self) -> None:
        self._motor_enable_pending = False
        self._refresh_motor_enable_button(self._last_snapshot)

    def _motors_enabled_ok(self, payload: Any) -> None:
        self._motors_enabled = True
        if isinstance(payload, Mapping):
            self._render_snapshot(dict(payload))
        self.enable_motors_button.setEnabled(False)
        self.disconnect_button.setEnabled(True)
        self.preflight_button.setEnabled(self._trajectory_imported and not self._motor_disable_pending)
        self.pause_button.setEnabled(False)
        self.resume_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.reset_button.setEnabled(not self._motor_disable_pending)
        self.disable_button.setEnabled(True)
        self._poll_snapshot()

    def _disconnect(self) -> None:
        if self._release_blocked(self._last_snapshot):
            self._explain_blocked_release()
            return
        protection = ((self._last_snapshot or {}).get("station") or {}).get("protective_damping") or {}
        protected = protection.get("active") is True
        revoked = ((self._last_snapshot or {}).get("lease") or {}).get("revoked") is True
        if protected:
            answer = QMessageBox.warning(self,"断开将撤去保护阻尼","确认机构已可靠支撑？继续将失能并断开电机连接。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Yes:return
        def disconnect_all() -> dict[str, Any]:
            results: dict[str, Any] = {}
            if protected and revoked:
                return self.client.disable_protective_stop(mechanical_support_confirmed=True)
            # Always ask the gateway to close the motor transport first. This
            # remains safe and idempotent when the desktop missed a fault-state
            # transition and its local flags are stale.
            results["motors"] = self.client.disconnect()
            results["can"] = self.client.can_disconnect()
            return results

        self._run_rest("断开连接", disconnect_all, self._disconnected_ok)

    def _disconnected_ok(self, _payload: Any) -> None:
        self._reset_can_command()
        self._can_status_expires_at = None
        self._can_connected = False
        self._motors_discovered = False
        self._motors_enabled = False
        self._connected = False
        self._lease_enabled = False
        self.can_connect_button.setEnabled(self._configured)
        self.can_connect_button.setText("1. 连接 CAN")
        self.discover_button.setEnabled(False)
        self.enable_motors_button.setEnabled(False)
        self.disconnect_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.motor_fault_reset_button.setEnabled(False)
        for button in (
            self.pause_button,
            self.resume_button,
            self.stop_button,
            self.reset_button,
            self.disable_button,
        ):
            button.setEnabled(False)
        self._refresh_configuration_buttons()
        self._poll_snapshot()

    def _manual_speed_from_slider(self, value: int) -> None:
        speed = float(value) / 10.0
        if abs(self.manual_speed_spin.value() - speed) >= 0.001:
            self.manual_speed_spin.blockSignals(True)
            self.manual_speed_spin.setValue(speed)
            self.manual_speed_spin.blockSignals(False)
        self._schedule_manual_command()

    def _manual_speed_from_spin(self, value: float) -> None:
        slider_value = int(round(float(value) * 10.0))
        if self.manual_speed_slider.value() != slider_value:
            self.manual_speed_slider.blockSignals(True)
            self.manual_speed_slider.setValue(slider_value)
            self.manual_speed_slider.blockSignals(False)
        self._schedule_manual_command()

    def _set_manual_input_enabled(self, enabled: bool) -> None:
        enabled = enabled and not self._motor_disable_pending
        self.manual_speed_slider.setEnabled(enabled)
        self.manual_speed_spin.setEnabled(enabled)
        for row in range(self.manual_joint_table.rowCount()):
            target = self.manual_joint_table.cellWidget(row, 3)
            if isinstance(target, QDoubleSpinBox):
                target.setEnabled(enabled)

    def _manual_target_changed(self, _row: int) -> None:
        self._schedule_manual_command()

    def _schedule_manual_command(self) -> None:
        if (
            not self._manual_mode_active
            or self._manual_starting
            or self._manual_stop_requested
            or self._motor_disable_pending
        ):
            return
        self.manual_command_timer.start()

    def _manual_targets(self) -> list[float]:
        targets: list[float] = []
        for row in range(self.manual_joint_table.rowCount()):
            target = self.manual_joint_table.cellWidget(row, 3)
            if not isinstance(target, QDoubleSpinBox):
                raise ValueError(f"第 {row + 1} 行缺少目标角度")
            targets.append(target.value())
        if not targets:
            raise ValueError("当前模块没有可控制的关节")
        return targets

    def _dispatch_manual_command(self) -> None:
        if self._new_motion_blocked_by_disable():
            self._manual_command_queued = False
            return
        if not self._manual_mode_active or self._manual_stop_requested:
            return
        if self._manual_command_pending:
            self._manual_command_queued = True
            return
        try:
            targets = self._manual_targets()
        except ValueError as exc:
            self.statusBar().showMessage(str(exc), 8000)
            return
        speed = self.manual_speed_spin.value()
        self._manual_command_pending = True
        self._run_rest(
            "更新关节目标",
            lambda: self.client.manual_move(targets, speed),
            quiet=True,
            on_finished=self._manual_command_finished,
        )

    def _manual_command_finished(self) -> None:
        self._manual_command_pending = False
        if self._manual_stop_requested:
            self._send_manual_stop()
            return
        if self._manual_command_queued and self._manual_mode_active:
            self._manual_command_queued = False
            self.manual_command_timer.setInterval(40)
            self.manual_command_timer.start()

    def _manual_use_current(self) -> None:
        positions = self._last_snapshot.get("joint_positions_rad")
        if not isinstance(positions, list) or not positions:
            QMessageBox.warning(self, "无有效反馈", "尚未读取到当前关节角度。")
            return
        for row, value in enumerate(positions):
            target = self.manual_joint_table.cellWidget(row, 3)
            if isinstance(target, QDoubleSpinBox) and isinstance(value, (int, float)):
                target.blockSignals(True)
                target.setValue(math.degrees(float(value)))
                target.blockSignals(False)
        self._schedule_manual_command()

    def _manual_move(self) -> None:
        if self._new_motion_blocked_by_disable():
            return
        try:
            targets = self._manual_targets()
        except ValueError as exc:
            QMessageBox.warning(self, "目标无效", str(exc))
            return
        answer = QMessageBox.question(
            self,
            "确认进入关节控制",
            "将持续保持当前位置。进入后可直接输入目标角度、点击或长按上下按钮，"
            f"并可随时调整移动速度（当前 {self.manual_speed_spin.value():.1f} °/s）。\n"
            "确认测试区域无人、机构运动路径无干涉？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if self._new_motion_blocked_by_disable():
            return
        self._manual_starting = True
        self.manual_move_button.setEnabled(False)
        self._run_rest(
            "进入关节控制",
            lambda: self.client.manual_move(
                targets,
                self.manual_speed_spin.value(),
            ),
            self._manual_started,
            on_finished=self._manual_start_finished,
        )

    def _manual_started(self, payload: Any) -> None:
        self._manual_mode_active = True
        self._manual_stop_requested = False
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload.get("result"))
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        self._set_manual_input_enabled(True)
        self.manual_move_button.setText("关节控制已开启")
        self.manual_move_button.setEnabled(False)
        self.manual_stop_button.setEnabled(True)

    def _manual_start_finished(self) -> None:
        self._manual_starting = False
        if not self._manual_mode_active:
            self.manual_move_button.setText("进入关节控制并保持")
            self.manual_move_button.setEnabled(self._motors_enabled and not self._motor_disable_pending)

    def _manual_stop(self) -> None:
        self.manual_command_timer.stop()
        self._manual_command_queued = False
        self._manual_stop_requested = True
        self._manual_mode_active = False
        self._set_manual_input_enabled(False)
        self.manual_stop_button.setEnabled(False)
        if not self._manual_command_pending:
            self._send_manual_stop()

    def _send_manual_stop(self) -> None:
        self._run_rest(
            "停止关节移动",
            self.client.manual_stop,
            self._manual_stopped,
            on_finished=lambda: setattr(self, "_manual_stop_requested", False),
        )

    def _manual_stopped(self, payload: Any) -> None:
        self._manual_mode_active = False
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload.get("result"))
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        self.manual_move_button.setText("进入关节控制并保持")
        self.manual_move_button.setEnabled(self._motors_enabled and not self._motor_disable_pending)

    def _save_current_csv(self) -> None:
        playback = self._last_snapshot.get("playback")
        recording = playback.get("recording") if isinstance(playback, Mapping) else None
        filename = (
            str(recording.get("filename", "factory_record.csv"))
            if isinstance(recording, Mapping)
            else "factory_record.csv"
        )
        destination, _ = QFileDialog.getSaveFileName(
            self,
            "保存老化测试 CSV",
            filename,
            "CSV 文件 (*.csv);;所有文件 (*)",
        )
        if not destination:
            return
        self.save_csv_button.setEnabled(False)
        self._run_rest(
            "保存 CSV",
            lambda: self.client.download_current_record(destination),
            lambda path: self.statusBar().showMessage(
                f"CSV 已保存：{path}",
                8000,
            ),
            on_finished=lambda: self.save_csv_button.setEnabled(True),
        )

    def _refresh_local_bench(self) -> None:
        self._run_rest(
            "读取本机台架",
            self.client.platform_bench,
            self._local_bench_received,
            quiet=True,
        )

    def _local_bench_received(self, payload: Any) -> None:
        result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        code = str(result.get("bench_code") or "") if isinstance(result, Mapping) else ""
        if code and not self.platform_station_id.text().strip():
            self.platform_station_id.setText(code)

    def _save_local_bench(self) -> None:
        code = self.platform_station_id.text().strip()
        if code and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", code):
            return
        self._run_rest(
            "保存本机台架",
            lambda: self.client.set_platform_bench(code),
            lambda _payload: None,
            quiet=True,
        )

    def _platform_login(self) -> None:
        username = self.platform_username.text().strip()
        password = self.platform_password.text()
        if not username or not password:
            QMessageBox.warning(self, "信息不完整", "请输入操作员账号和密码。")
            return
        self.diagnostics_page.revoke()
        station_id = self.platform_station_id.text().strip()

        def login():
            if station_id and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", station_id):
                self.client.set_platform_bench(station_id)
            return self.client.platform_login(username, password, station_id=station_id)

        self.platform_login_button.setEnabled(False)
        self._run_rest(
            "登录测试平台",
            login,
            self._platform_login_ok,
            on_finished=lambda: self.platform_login_button.setEnabled(True),
        )

    def _refresh_platform_options(self) -> None:
        self._run_rest(
            "加载平台测试选项",
            self.client.platform_options,
            self._platform_options_received,
            quiet=True,
        )

    def _sample_catalog_online(self) -> bool:
        return bool(self._platform_operator and self._samples_online and time.monotonic()-self._samples_checked_at<15)

    def _execution_start_context(self) -> dict[str, str]:
        return {"data_domain": str(self.data_domain.currentData()),
                "bench_id": self.platform_station_id.text().strip().upper(),
                "operator_id": self._platform_operator}

    def _execution_mode_changed(self) -> None:
        if hasattr(self, "robot_id"):
            self._refresh_sample_choices()
        if hasattr(self, "platform_case_code"):
            self._platform_case_changed(self.platform_case_code.currentIndex())

    def _quick_sample_allowed(self, sample: str, limb: str) -> bool:
        if self.data_domain.currentData() == "FACTORY" or not self._sample_catalog_online():
            return True
        from factory_hmi.desktop.sample_selector import sample_choices
        return any(str(item.get("code") or "") == sample and not item.get("running")
                   for item in sample_choices(self._platform_samples, limb))

    def _refresh_sample_choices(self) -> None:
        self.robot_id.update_choices(self._platform_samples, self._selected_limb(), self._sample_catalog_online(),
                                     hasattr(self, "data_domain") and self.data_domain.currentData() == "FACTORY")

    def _refresh_platform_samples(self) -> None:
        self._refresh_sample_choices()
        if not self._platform_operator or self._samples_pending:
            return
        self._samples_pending = True
        self._run_rest("刷新样机编号", self.client.platform_samples, self._platform_samples_received,
            quiet=True, on_failure=lambda _exc: self._platform_samples_received({"online": False}),
            on_finished=lambda: setattr(self, "_samples_pending", False))

    def _platform_samples_received(self, payload: Any) -> None:
        result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        result = result if isinstance(result, Mapping) else {}
        self._samples_online = bool(result.get("online"))
        self._samples_checked_at = time.monotonic()
        self._platform_samples = [dict(item) for item in result.get("samples", []) if isinstance(item, Mapping)]
        self._refresh_sample_choices()

    def _sample_selection_allowed(self) -> bool:
        self._refresh_sample_choices()
        if self.robot_id.selection_allowed():
            return True
        QMessageBox.warning(self, "样机不可选", "请选择当前部位的后台样机编号；标记“在运行”的样机不可选择。")
        return False

    def _render_platform_presence(self, platform: Any) -> None:
        if not isinstance(platform, Mapping):
            return
        operator = str(platform.get("operator") or "")
        changed = self._platform_operator != operator
        self._platform_operator = operator
        if changed:
            self.diagnostics_page.revoke()
            if not operator:
                self._samples_online = False
            self._refresh_platform_samples()
        self.platform_logout_button.setEnabled(bool(operator))
        self.software_update_button.setEnabled(bool(operator) and not self._update_pending and not self._update_download_pending)
        presence = platform.get("presence")
        if not operator:
            label = "平台账号：未登录"
        elif isinstance(presence, Mapping):
            status = "监控在线" if presence.get("online") else "监控未连接，请检查网络或重新登录"
            label = f"平台账号：{operator}（{status}）"
        else:
            label = f"平台账号：{operator}（已登录）"
        self.platform_identity_label.setText(label)

    def _platform_logout(self) -> None:
        self.diagnostics_page.revoke()
        self._update_generation += 1
        self.platform_logout_button.setEnabled(False)
        self._run_rest(
            "退出测试平台",
            self.client.platform_logout,
            lambda _payload: self._render_platform_presence({"operator": ""}),
            on_finished=lambda: (
                self.platform_logout_button.setEnabled(bool(self._platform_operator)),
                self._refresh_platform_options(),
            ),
        )

    def _platform_options_received(self, payload: Any) -> None:
        result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        if not isinstance(result, Mapping):
            return
        profiles = result.get("profiles")
        items = [dict(raw) for raw in profiles if isinstance(raw, Mapping)] if isinstance(profiles, list) else []
        self._platform_profiles = items
        self._platform_cases = [dict(row) for row in result.get("cases", []) if isinstance(row, Mapping)]
        self._platform_catalog_loaded = bool(result.get("case_catalog_available",
            "cases" in result and not result.get("case_error")))
        self._platform_stations = [dict(item) for item in result.get("stations", []) if isinstance(item, Mapping)]
        self._refresh_case_choices(result)

    def _refresh_case_choices(self, result: Mapping[str, Any] | None = None) -> None:
        if not hasattr(self, "platform_case_code"):
            return
        limb = self._selected_limb() if hasattr(self, "limb") else ""
        previous = self.platform_case_code.currentData()
        visible = [profile for profile in self._platform_profiles if profile_matches_limb(profile, limb)]
        catalog = [row for row in self._platform_cases if row.get("enabled") and row.get("version_id")
                   and profile_matches_limb({"case_code": row.get("code")}, limb)]
        codes: list[str] = []
        seen: set[str] = set()
        for row in catalog:
            code = str(row.get("code") or "").strip()
            if code and code not in seen:
                seen.add(code)
                codes.append(code)
        for profile in visible:
            if self._platform_catalog_loaded:
                break
            code = str(profile.get("case_code") or profile.get("test_case_id") or "").strip()
            if code and code not in seen:
                seen.add(code)
                codes.append(code)
        self.platform_case_code.blockSignals(True)
        self.platform_case_code.clear()
        self.platform_case_code.addItem("请选择用例编号", None)
        for code in codes:
            self.platform_case_code.addItem(code, code)
        self.platform_case_code.addItem("其他", OTHER_CASE)
        restore = self.platform_case_code.findData(previous) if previous else -1
        if restore >= 0:
            self.platform_case_code.setCurrentIndex(restore)
        self.platform_case_code.blockSignals(False)
        self._platform_case_changed(self.platform_case_code.currentIndex())
        if not hasattr(self, "platform_context_status"):
            return
        mode = str((result or {}).get("mode") or "")
        error = str((result or {}).get("context_error") or "")
        case_error = str((result or {}).get("case_error") or "")
        if hasattr(self, "submit_review_button"):
            self.submit_review_button.setText("提交审批")
        if not codes:
            status = "请选择用例编号；没有对应用例时选其他"
        else:
            shown_limb = limb_label(limb) if limb else "未选总成"
            status = f"总成 {shown_limb}；兼容用例 {len(codes)}；样机独立记录，测试计划可选"
            if mode:
                status = f"接口模式：{mode}；{status}"
        if case_error:
            status += f"；目录暂不可用：{case_error}"
        if error:
            status += f"；可选计划暂不可用：{error}"
        self.platform_context_status.setText(status)

    def _platform_case_changed(self, _index: int) -> None:
        previous_profile = self.platform_test_profile.currentData()
        code = self.platform_case_code.currentData()
        limb = self._selected_limb() if hasattr(self, "limb") else ""
        if code == OTHER_CASE:
            self.platform_test_profile.blockSignals(True)
            self.platform_test_profile.clear()
            self.platform_test_profile.addItem("其他用例不绑定平台样品", None)
            self.platform_test_profile.setEnabled(False)
            self.platform_test_profile.blockSignals(False)
            self.platform_context_status.setText("已选其他，必须填写临时名称。核实提交后归档到待归类区，补齐正式用例后送审。")
            self._platform_profile_changed(0)
            return
        self.platform_test_profile.setEnabled(True)
        matches = [
            profile for profile in self._platform_profiles
            if profile_matches_limb(profile, limb)
            and str(profile.get("case_code") or profile.get("test_case_id") or "") == code
            and (not self._sample_catalog_online() or not self.robot_id.text()
                 or str(profile.get("sample_id") or "") == self.robot_id.text())
        ] if code else []
        self.platform_test_profile.blockSignals(True)
        self.platform_test_profile.clear()
        self.platform_test_profile.addItem("不关联计划（本地保存）", None)
        for profile in matches:
            suffix = "" if profile.get("ready") else " [上下文不完整]"
            self.platform_test_profile.addItem(
                f"{profile.get('sample_id') or profile.get('asset_code') or '样品'} · "
                f"{profile.get('campaign_code') or profile.get('test_case_version') or '测试上下文'}{suffix}",
                profile,
            )
        for index, profile in enumerate(matches, 1):
            if isinstance(previous_profile, Mapping) and profile == previous_profile:
                self.platform_test_profile.setCurrentIndex(index)
                break
        self.platform_test_profile.blockSignals(False)
        self._platform_profile_changed(self.platform_test_profile.currentIndex())

    def _platform_profile_changed(self, _index: int) -> None:
        # A plan never changes the actual sample identity selected in the header.
        selected = self.platform_test_profile.currentData()
        stages = selected.get("stages") if isinstance(selected, Mapping) else None
        stage_items = stages if isinstance(stages, list) and stages else [
            {"sequence_no": 1, "stage_name": "测试阶段1"}
        ]
        self.platform_stage.blockSignals(True)
        self.platform_stage.clear()
        for stage in stage_items:
            if not isinstance(stage, Mapping):
                continue
            name = str(stage.get("stage_name") or "测试阶段1")
            self.platform_stage.addItem(name, {"sequence_no": int(stage.get("sequence_no") or 1), "stage_name": name})
        if self.platform_stage.count() == 0:
            self.platform_stage.addItem("测试阶段1", {"sequence_no": 1, "stage_name": "测试阶段1"})
        self.platform_stage.blockSignals(False)
    def _platform_login_ok(self, payload: Any) -> None:
        self.diagnostics_page.activate()
        self._update_generation += 1
        result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        operator = (
            str(result.get("operator") or self.platform_username.text().strip())
            if isinstance(result, Mapping)
            else self.platform_username.text().strip()
        )
        self._platform_operator = operator
        self._samples_online = True
        self._samples_checked_at = time.monotonic()
        self._refresh_platform_samples()
        self.platform_password.clear()
        self.platform_identity_label.setText(f"平台账号：{operator}（已登录）")
        self.platform_logout_button.setEnabled(True)
        self.statusBar().showMessage("平台登录信息仅保存在网关内存中。", 8000)
        self._refresh_platform_options()
        self._refresh_execution_history()

        self.software_update_button.setEnabled(True)
        self._check_software_update(manual=False)

    def _show_motor_firmware(self) -> None:
        from .motor_firmware_dialog import MotorFirmwareDialog
        dialog = MotorFirmwareDialog(self.client, self._run_rest,
            lambda: self._last_snapshot.get("motor_versions", []),
            lambda: (self._platform_operator, self._update_generation) if self._platform_operator else None, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    def _check_software_update(self, *, manual: bool = True) -> None:
        if self._update_pending or self._update_download_pending or not self._platform_operator:
            return
        self._update_pending = True
        self.software_update_button.setEnabled(False)
        generation = self._update_generation

        def received(payload: Any) -> None:
            if generation != self._update_generation or not self._platform_operator:
                return
            result = payload.get("result", {}) if isinstance(payload, Mapping) else {}
            reason = str(result.get("reason") or "")
            if reason or not result.get("available"):
                message = reason or f"当前版本 {result.get('current_version') or '未知'}，暂无兼容的新版本。"
                self.statusBar().showMessage(message, 10000)
                if manual:
                    QMessageBox.information(self, "软件更新", message)
                return
            release = result.get("release") or {}
            manifest = release.get("manifest") or {}
            can_update = result.get("can_update") is True
            dialog = QMessageBox(self)
            dialog.setTextFormat(Qt.TextFormat.PlainText)
            dialog.setWindowTitle("有可用更新")
            dialog.setText(f"当前版本：{result.get('current_version') or '未知'}\n新版本：{manifest.get('version', '')}\n\n{str(manifest.get('notes') or '')[:4000]}")
            dialog.setInformativeText("点击后下载并校验安装包。安装前还需停止测试、核实设备状态并正常退出旧实例。" if can_update else "当前账号可查看更新，执行员或管理员可下载更新。")
            download = dialog.addButton("下载更新", QMessageBox.ButtonRole.AcceptRole) if can_update else None
            dialog.addButton("稍后", QMessageBox.ButtonRole.RejectRole)
            dialog.exec()
            if download is not None and dialog.clickedButton() is download:
                self._download_software_update(str(manifest.get("release_id") or ""))

        def finished() -> None:
            self._update_pending = False
            self.software_update_button.setEnabled(bool(self._platform_operator) and not self._update_download_pending)

        self._run_rest("检查软件更新", self.client.software_update_check, received,
                       quiet=True, on_finished=finished)

    def _download_software_update(self, release_id: str) -> None:
        if self._update_download_pending:
            return
        self._update_download_pending = True
        self.software_update_button.setEnabled(False)
        self.software_update_button.setText("正在下载更新…")
        generation = self._update_generation

        def staged(payload: Any) -> None:
            if generation != self._update_generation or not self._platform_operator:
                return
            result = payload.get("result", {}) if isinstance(payload, Mapping) else {}
            self._show_software_download(result, release_id)

        def finished() -> None:
            self._update_download_pending = False
            self.software_update_button.setText("检查更新")
            self.software_update_button.setEnabled(bool(self._platform_operator) and not self._update_pending)

        self._run_rest("下载软件更新", lambda: self.client.software_update_download(release_id),
                       staged, on_finished=finished)

    def _show_software_download(self, result: Mapping[str, Any], release_id: str) -> None:
        try:
            if result.get("status") != "staged":
                raise ValueError("尚未取得下载并校验完成的回执，请重新下载。")
            package_path = validated_package_path(result.get("package_path"))
        except ValueError as exc:
            QMessageBox.warning(self, "下载未完成", str(exc))
            return
        dialog = QDialog(self)
        dialog.setObjectName("softwareDownloadDialog")
        dialog.setWindowTitle("更新包已校验")
        dialog.resize(700, 270)
        layout = QVBoxLayout(dialog)
        verification_text = (
            "平台已验证发布签名；下载文件SHA256和DEB信息已校验，尚未安装。"
            if result.get("release_authentication") == "authenticated_https_platform"
            else "安装包签名和 SHA256 已校验，尚未安装。"
        )
        layout.addWidget(QLabel(verification_text, dialog))
        layout.addWidget(QLabel("保存位置（上位机网关所在电脑）：", dialog))
        location = QLineEdit(package_path, dialog)
        location.setObjectName("softwareDownloadPath")
        location.setReadOnly(True)
        location.setCursorPosition(0)
        location.setToolTip(package_path)
        layout.addWidget(location)
        hint = QLabel("安装包已保存。当前尚未接通可信设备停机证明，自动安装不可用；请由维护人员按受保护更新流程处理。检查或下载失败不影响正常测试。", dialog)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        actions = QHBoxLayout()
        copy_command = QPushButton("复制安装包路径", dialog)
        copy_command.setObjectName("copySoftwarePackagePath")

        def copied() -> None:
            QApplication.clipboard().setText(package_path)
            hint.setText("安装包路径已复制，仅用于定位文件，不是安装授权。维护人员需先核实安全停机及可恢复条件。")
            self.statusBar().showMessage("安装包路径已复制；未安装、未停止测试。", 12000)

        copy_command.clicked.connect(copied)
        actions.addWidget(copy_command)
        open_directory = QPushButton("打开下载目录", dialog)
        open_directory.setObjectName("openSoftwareDownloadDirectory")

        def open_download_directory() -> None:
            directory = Path(package_path).parent if package_path else None
            if directory is None or not Path(package_path).is_absolute() or not directory.is_dir():
                QMessageBox.warning(dialog, "目录不可访问", "当前电脑无法访问，请在网关所在电脑打开：\n" + package_path)
            elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
                QMessageBox.warning(dialog, "打开目录失败", "系统文件管理器未能打开：\n" + str(directory))

        open_directory.clicked.connect(open_download_directory)
        actions.addWidget(open_directory)
        layout.addLayout(actions)
        buttons = QDialogButtonBox(dialog)
        check = buttons.addButton("检查安装条件", QDialogButtonBox.ButtonRole.AcceptRole)
        later = buttons.addButton("稍后安装", QDialogButtonBox.ButtonRole.RejectRole)
        check.clicked.connect(dialog.accept)
        later.clicked.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._run_rest("检查安装条件", self.client.software_update_readiness,
                           self._software_installation_readiness, quiet=True)
        dialog.deleteLater()

    def _software_installation_readiness(self, payload: Any) -> None:
        result = payload.get("result", {}) if isinstance(payload, Mapping) else {}
        reasons = "\n".join(str(item) for item in result.get("reasons", []))
        QMessageBox.information(self, "安装准备", reasons + "\n\n" + str(result.get("next_step") or ""))

    def _refresh_execution_history(self) -> None:
        self._load_execution_history(0)

    def _history_period_changed(self, _index: int) -> None:
        period = self.history_period.currentData()
        today = QDate.currentDate()
        start = today.addDays(-6) if period == "week" else today.addMonths(-1) if period == "month" else today
        for edit, value in ((self.history_from, start), (self.history_to, today)):
            edit.blockSignals(True)
            if period != "custom":
                edit.setDate(value)
            edit.setEnabled(period == "custom")
            edit.blockSignals(False)
        self._refresh_execution_history()

    def _history_date_query(self) -> dict[str, str]:
        query = {"sn": self.history_sn.text().strip()} if self.history_sn.text().strip() else {}
        if self.history_domain.currentData():
            query["data_domain"] = str(self.history_domain.currentData())
        if self.history_bench.text().strip():
            query["bench"] = self.history_bench.text().strip()
        if self.history_period.currentData() == "all":
            return query
        first, last = self.history_from.date(), self.history_to.date()
        if first > last:
            raise ValueError("开始日期不能晚于结束日期。")
        # Convert each local midnight independently, including the whole final
        # day. Do not assume every calendar day has exactly 24 hours (DST).
        return {**query, "start_at": datetime.combine(first.toPython(), day_time.min).astimezone().isoformat(),
                "end_at": datetime.combine(last.addDays(1).toPython(), day_time.min).astimezone().isoformat()}

    def _load_execution_history(self, offset: int) -> None:
        self._history_search_timer.stop()
        try:
            filters = self._history_date_query()
        except ValueError as exc:
            self._history_generation += 1
            self.history_count_label.setText(str(exc))
            self.export_history_csv_button.setEnabled(False)
            self.refresh_history_button.setEnabled(True)
            self.history_previous_button.setEnabled(False)
            self.history_next_button.setEnabled(False)
            return
        self._history_generation += 1
        generation = self._history_generation
        self.refresh_history_button.setEnabled(False)
        self.export_history_csv_button.setEnabled(False)
        self.history_previous_button.setEnabled(False)
        self.history_next_button.setEnabled(False)

        def received(payload: Any) -> None:
            if generation != self._history_generation:
                return
            self._history_filters = filters
            self._history_offset = offset
            self._execution_history_received(payload)

        def finished() -> None:
            if generation != self._history_generation:
                return
            self.refresh_history_button.setEnabled(True)
            self.export_history_csv_button.setEnabled(self._history_total > 0 and not self._history_export_pending)
            self.history_previous_button.setEnabled(self._history_offset > 0)
            self.history_next_button.setEnabled(self._history_offset + len(self._execution_history) < self._history_total)

        self._run_rest(
            "刷新执行记录",
            lambda: self.client.execution_history(limit=100, offset=offset, **filters),
            received,
            quiet=True,
            on_finished=finished,
        )

    def _execution_history_received(self, payload: Any) -> None:
        selected_test_id = self._selected_test_id()
        items = payload.get("items", []) if isinstance(payload, Mapping) else []
        self._execution_history = [
            dict(item) for item in items if isinstance(item, Mapping)
        ]
        self._history_total = int(payload.get("total", len(self._execution_history))) if isinstance(payload, Mapping) else 0
        table = self.execution_history_table
        table.blockSignals(True)
        table.setRowCount(len(self._execution_history))
        for row, item in enumerate(self._execution_history):
            sync_state = str(item.get("sync_state") or "local_completed")
            sync_label = SYNC_LABELS.get(sync_state, sync_state)
            started = instant(item.get("started_at"))
            correction = item.get('local_correction') or {}
            factory_record = item.get("data_domain") == "FACTORY"
            values = (
                display_code(item),
                item.get("sample_id", ""),
                item.get("verdict", ""),
                sync_label,
                item.get("review_reason", ""),
                started.astimezone().strftime("%Y-%m-%d %H:%M:%S") if started else "时间未知",
                {"RESEARCH": "研发", "FACTORY": "工厂", "UNCLASSIFIED": "分区待归类"}.get(str(item.get("data_domain")), "分区待归类"),
                f"本地已更正 · v{correction['revision']}" if correction else ('更正记录异常' if item.get('local_correction_error') else ''),
                quality_status_label(str(item.get("factory_quality_status")), item.get("factory_quality_basis"))
                if factory_record or item.get("factory_quality_status") else "—",
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                cell.setToolTip(str(value))
                table.setItem(row, column, cell)
            table.item(row, 8).setToolTip(str(item.get("factory_quality_reason") or (
                "暂无工厂质量判定" if factory_record else "")))
            if correction:
                audit = (f"本地更正v{correction['revision']}；原始SN：{correction['original'].get('sample_id', '')}\n"
                         f"操作人：{correction['actor']}；时间：{correction['recorded_at']}\n原因：{correction['reason']}\n仅本机生效，平台关联和审批状态未改变。")
                table.item(row, 1).setToolTip(audit); table.item(row, 7).setToolTip(audit)
            elif item.get('local_correction_error'):
                table.item(row, 7).setToolTip(item['local_correction_error'])
            code_item = table.item(row, 0)
            code_item.setToolTip(
                ("平台正式单号" if item.get("execution_code_confirmed") else "审批前预编号；正式单号以批准发布回执为准")
                + f"\n本地记录：{item.get('test_id', '')}"
                if item.get("execution_code") else f"本地记录：{item.get('test_id', '')}"
            )
            if 'display_test_code' in item:
                code_item.setToolTip('本地更正显示单号：' + str(item['display_test_code'])
                    + '\n' + code_item.toolTip() + '\n内部记录ID及平台正式单号未被替换。')
            if item.get("test_id") == self.test_id.property("record_id"):
                self.test_id.setText(str(item.get("execution_code") or item.get("test_id") or ""))
                self.test_id.setToolTip(code_item.toolTip())
        selected_row = next((row for row, item in enumerate(self._execution_history)
            if item.get("test_id") == selected_test_id), -1)
        table.setCurrentCell(selected_row, 0 if selected_row >= 0 else -1)
        if selected_row >= 0:
            table.selectRow(selected_row)
        table.blockSignals(False)
        self._update_execution_actions()
        first = self._history_offset + 1 if self._execution_history else 0
        last = self._history_offset + len(self._execution_history)
        period = "全部日期" if not self._history_filters.get("start_at") else f"{self.history_from.date().toString('yyyy-MM-dd')} 至 {self.history_to.date().toString('yyyy-MM-dd')}（本机日期）"
        if self._history_filters.get("sn"):
            period += f" · SN 包含 {self._history_filters['sn']}"
        self.history_count_label.setText(f"{period} · 共 {self._history_total} 条，显示 {first}–{last} 条")
        ledger_error = str(payload.get("ledger_error") or "") if isinstance(payload, Mapping) else ""
        ledger_path = str(payload.get("ledger_path") or "") if isinstance(payload, Mapping) else ""
        self.history_count_label.setToolTip(f"完整本地执行台账：{ledger_path}" + (f"\n台账写入失败：{ledger_error}" if ledger_error else ""))
        if ledger_error:
            self.history_count_label.setText(self.history_count_label.text() + " · 台账写入失败")
        self.statusBar().showMessage(
            f"执行记录已刷新，筛选结果共 {self._history_total} 条。", 4000
        )

    def _open_preview_curves(self) -> None:
        def opened(result):
            url = QUrl(str(result.get("url") or ""))
            if url.scheme() not in {"http", "https"} or url.host() not in {"127.0.0.1", "localhost", "::1"}:
                QMessageBox.warning(self, "曲线未打开", "本机曲线地址无效，请重试")
                return
            if not QDesktopServices.openUrl(url):
                QMessageBox.warning(self, "曲线未打开", "系统浏览器无法打开曲线页面，请重试")
        self._run_rest("打开本机曲线", self.client.preview_launch, opened, quiet=True)

    def _open_execution_directory(self) -> None:
        row = self.execution_history_table.currentRow()
        test_id = str(self._execution_history[row].get("test_id") or "") if 0 <= row < len(self._execution_history) else ""

        def received(payload: Any) -> None:
            result = payload.get("result", {}) if isinstance(payload, Mapping) else {}
            directory = str(result.get("directory") or "")
            if not directory or not Path(directory).is_dir():
                QMessageBox.warning(self, "目录不可访问", f"当前电脑无法访问记录目录，请在运行网关的电脑上打开：\n{directory}")
                return
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(directory)):
                QMessageBox.warning(self, "打开目录失败", f"系统文件管理器未能打开：\n{directory}")

        self.open_records_button.setEnabled(False)
        self._run_rest("读取记录目录", lambda: self.client.execution_location(test_id), received,
                       on_finished=lambda: self.open_records_button.setEnabled(True))

    def _export_history_csv(self) -> None:
        filters = dict(self._history_filters)
        filename = "RP1标准测试记录_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".csv"
        destination, _ = QFileDialog.getSaveFileName(self, "按标准模板导出全部筛选记录", filename, "CSV 文件 (*.csv)")
        if not destination:
            return
        self._history_export_pending = True
        self.export_history_csv_button.setEnabled(False)

        def finished() -> None:
            self._history_export_pending = False
            self.export_history_csv_button.setEnabled(self._history_total > 0 and self.refresh_history_button.isEnabled())

        self._run_rest("导出本地执行记录", lambda: self.client.export_execution_history(destination, **filters),
                       lambda path: self.statusBar().showMessage(f"筛选范围的全部执行记录已导出：{path}", 8000), on_finished=finished)

    def _selected_execution(self) -> dict[str, Any] | None:
        row = self.execution_history_table.currentRow()
        if 0 <= row < len(self._execution_history):
            return self._execution_history[row]
        if self._history_filters or self._history_offset:
            # With an explicit query/page, record actions must not silently
            # target a current run which is absent from the visible results.
            return None
        test_id = str(self.test_id.property("record_id") or self.test_id.text()).strip()
        return next((item for item in self._execution_history if item.get("test_id") == test_id),
            {"test_id": test_id} if test_id else None)

    def _selected_test_id(self) -> str:
        item = self._selected_execution()
        return str(item.get("test_id") or "") if item else ""

    def _export_execution_bundle(self) -> None:
        test_id = self._selected_test_id()
        if not test_id:
            QMessageBox.warning(self, "未选择记录", "请选择一条执行记录。")
            return
        destination, _ = QFileDialog.getSaveFileName(
            self,
            "导出标准执行包",
            f"{test_id}.tar.gz",
            "执行包 (*.tar.gz);;所有文件 (*)",
        )
        if not destination:
            return
        self.export_bundle_button.setEnabled(False)
        self._run_rest(
            "导出执行包",
            lambda: self.client.download_execution_bundle(test_id, destination),
            lambda path: self.statusBar().showMessage(
                f"执行包已导出：{path}",
                8000,
            ),
            on_finished=lambda: self.export_bundle_button.setEnabled(True),
        )

    def _import_history_csv(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择本机历史采集文件（仅补录，不上传）", "", "CSV (*.csv)")
        if not paths:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("历史 CSV 补录信息")
        form = QFormLayout(dialog)
        name, actual_object, tester = QLineEdit(), QLineEdit(), QLineEdit()
        station = QLineEdit(self.platform_station_id.text().strip().upper())
        form.addRow(QLabel(f"已选择 {len(paths)} 个文件。信息只用于本批本地补录；每条记录仍需核实后提交。"))
        form.addRow("测试名称（必填）", name)
        form.addRow("实际测试对象（必填）", actual_object)
        form.addRow("实际测试人（必填）", tester)
        form.addRow("工位（必填）", station)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        metadata = {"test_name": name.text().strip(), "actual_object": actual_object.text().strip(),
            "operator_id": tester.text().strip(), "bench_id": station.text().strip()}
        if not all(metadata.values()):
            QMessageBox.warning(self, "信息不完整", "必须填写测试名称、实际测试对象、实际测试人和工位。")
            return
        self._run_rest("补录历史 CSV", lambda: self.client.import_execution_history(paths, metadata),
            lambda _result: self._submission_action_ok("历史记录已补录到本机。请选择记录核实并提交，缺少用例关联时进入待归类区。"))

    def _run_local_correction(self, label, operation, received):
        self._local_correction_generation += 1
        token = self._local_correction_generation
        account_generation = self._update_generation
        self._local_correction_pending = True
        self._update_execution_actions()
        def success(value):
            if token == self._local_correction_generation and account_generation == self._update_generation:
                received(value.get('result', value))
        def finished():
            if token == self._local_correction_generation:
                self._local_correction_pending = False
                self._update_execution_actions()
        self._run_rest(label, operation, success, on_finished=finished)

    def _correct_local_execution(self):
        test_id = self._selected_test_id()
        if not test_id or self._local_correction_pending:
            return
        def received(state):
            if self._selected_test_id() != test_id:
                return
            from .local_correction_dialog import LocalCorrectionDialog
            dialog = LocalCorrectionDialog(state, self)
            account_generation = self._update_generation
            try:
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                payload = dict(dialog.payload)
            finally:
                dialog.deleteLater()
            if account_generation != self._update_generation:
                self.statusBar().showMessage('账号状态已变化，请重新核对本地更正。', 8000)
                return
            def saved(result):
                message = '本地更正已保存，列表和台账已更新；未上传、未提交审批。'
                if result.get('ledger_error'):
                    message = '本地更正已保存；台账写入失败，请刷新重试：' + result['ledger_error']
                self._submission_action_ok(message)
            self._run_local_correction('仅保存本地更正',
                lambda: self.client.save_local_correction(test_id, payload), saved)
        self._run_local_correction('读取本地更正与原值',
            lambda: self.client.execution_local_corrections(test_id), received)

    def _view_execution_summary(self) -> None:
        test_id = self._selected_test_id()
        if not test_id or self._execution_summary_loading:
            return
        self._execution_summary_loading = True
        self._update_execution_actions()

        def finished() -> None:
            self._execution_summary_loading = False
            self._update_execution_actions()

        self._run_rest("读取本机摘要", lambda: self.client.execution_summary(test_id),
            lambda payload: self._show_execution_summary(test_id, payload), on_finished=finished)

    def _show_execution_summary(self, test_id: str, payload: Any) -> None:
        summary = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        if not isinstance(summary, Mapping) or "timing" not in summary:
            QMessageBox.information(self, "摘要暂不可用", "请刷新执行记录后重试。")
            return
        quality = summary.get("factory_quality")
        quality = quality if isinstance(quality, Mapping) else {}
        profile = quality.get("profile")
        profile = profile if isinstance(profile, Mapping) else {}
        label = quality_status_label(str(quality.get("status")), profile.get("basis_kind"))
        lines = [f"本地记录 {test_id}"]
        if quality:
            lines.extend(["", f"工厂质量筛查：{label}", str(quality.get("reason") or "暂无工厂质量判定")])
        if profile:
            lines.append(f"判据：{profile.get('label') or profile.get('id') or '未记录'}（{quality.get('schema_version', '')}）")
            lines.extend(str(profile[key]) for key in ("basis", "scope_note") if profile.get(key))
        if quality.get("execution_checks"):
            lines.extend(["", "判定前提"])
            for check in quality["execution_checks"]:
                actual, target = execution_check_values(check)
                lines.append(f"  {check['label']}：{actual}；要求 {target}；{'满足' if check['passed'] else '未满足'}")
        if quality.get("metrics"):
            lines.extend(["", "逐电机实测与上限"])
        for metric in quality.get("metrics") or []:
            if not isinstance(metric, Mapping):
                continue
            motor_label = metric.get("motor_label") or metric.get("joint_name") or "电机"
            motor_id = format_quality_value(metric.get("motor_id"))
            count = metric.get("sample_count")
            coverage = (f" · 有效测量 {format_quality_value(metric.get('valid_metric_sample_count'))}"
                        f"/{format_quality_value(count)}" if count is not None else "")
            lines.append(f"{motor_label}（ID {motor_id}）{coverage}")
            for check in metric.get("checks") or []:
                if not isinstance(check, Mapping):
                    continue
                result = {True: "满足", False: "超限"}.get(check.get("passed"), "未比较")
                name = check.get("label") or check.get("key") or "指标"
                unit = str(check.get("unit") or "")
                value = format_quality_value(check.get("value"), unit)
                limit = format_quality_value(check.get("limit"), unit)
                excess = check.get("exceedance")
                detail = f"（超出 {format_quality_value(excess, unit)}）" if excess is not None else ""
                lines.append(f"  {name}：实测 {value}；上限 {limit}；{result}{detail}")
        if quality:
            lines.extend(["", "通用记录分析（独立于工厂质量筛查）"])
        lines.append(analysis_text(summary))
        dialog = QDialog(self)
        dialog.setWindowTitle("本地执行摘要")
        dialog.resize(760, 600)
        layout = QVBoxLayout(dialog)
        text = QTextEdit(dialog)
        text.setReadOnly(True)
        text.setPlainText("\n".join(lines))
        layout.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def _submit_execution(self) -> None:
        test_id = self._selected_test_id()
        if not test_id:
            QMessageBox.warning(self, "未选择记录", "请选择一条执行记录。")
            return
        self._submission_review_loading = True
        self._update_execution_actions()
        self._run_rest(
            "读取本机摘要",
            lambda: self.client.execution_summary(test_id),
            lambda payload: self._open_submission_review(test_id, payload),
            on_finished=self._submission_review_finished,
        )

    def _submission_review_finished(self) -> None:
        self._submission_review_loading = False
        self._update_execution_actions()

    def _open_submission_review(self, test_id: str, payload: Any) -> None:
        summary = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        if not isinstance(summary, Mapping) or "timing" not in summary:
            QMessageBox.warning(self, "摘要不可用", "本机摘要未读取，不能提交。请检查原始封存报告；追加分析不能修复或替换基线。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("核实并提交")
        dialog.resize(720, 560)
        form = QFormLayout(dialog)
        selected = next((item for item in self._execution_history if item.get("test_id") == test_id), {})
        correction = selected.get('local_correction') or {}
        if correction:
            original_sn = correction['original'].get('sample_id', '')
            note = QLabel(f"本地更正v{correction['revision']}仅本机生效。\n原始执行关联SN：{original_sn}；本机显示SN：{selected.get('sample_id', '')}。\n归档仍使用原始SN关联，请重新核实以下人员、工位、名称、对象和备注。")
            note.setTextFormat(Qt.TextFormat.PlainText); note.setWordWrap(True); form.addRow(note)
        tester = QLineEdit(str(selected.get("operator_id") or ""))
        tester.setPlaceholderText("实际执行测试的人，与当前提交账号分开保存")
        bench = QComboBox()
        bench.addItem("请选择有效工位", None)
        for station in self._platform_stations:
            if not station.get("active", True):
                continue
            bench.addItem(str(station.get("code") or station.get("name") or station.get("id")), str(station.get("id")))
        expected_station = '' if correction and selected.get('bench_id') != correction['original'].get('bench_id') else str(selected.get("station_id") or "")
        expected_code = str(selected.get("bench_id") or self.platform_station_id.text()).strip().upper()
        for index in range(1, bench.count()):
            if bench.itemData(index) == expected_station or bench.itemText(index).upper() == expected_code:
                bench.setCurrentIndex(index)
                break
        name = QLineEdit(str(selected.get("test_name") or ""))
        actual_object = QLineEdit(str(selected.get("actual_object") or selected.get("sample_id") or ""))
        outcome = QComboBox()
        outcome.addItems(("请选择人工结论", "成功", "失败", "中止"))
        data = QTextEdit(measured_lines(summary or None))
        data.setReadOnly(True)
        analysis = QTextEdit(analysis_text(summary))
        analysis.setReadOnly(True)
        notes = QTextEdit()
        notes.setPlainText(str(selected.get('notes') or ''))
        notes.setPlaceholderText("必填：本次测试的相关备注，无补充事项请填写“无”")
        discrepancy = QTextEdit()
        discrepancy.setPlaceholderText("人工结论与自动判定不一致时必填；未配置判据时说明人工判断依据")

        def refresh_analysis() -> None:
            try:
                package = review_package(
                    tester=tester.text(),
                    bench=bench.currentText(), station_id=str(bench.currentData() or ""),
                    outcome=outcome.currentText(),
                    notes=notes.toPlainText(),
                    summary=summary or None,
                    discrepancy_reason=discrepancy.toPlainText(), test_name=name.text(), actual_object=actual_object.text(),
                )
            except ValueError:
                analysis.setPlainText(analysis_text(summary))
                return
            analysis.setPlainText(package["analysis"])

        tester.textChanged.connect(lambda _text: refresh_analysis())
        bench.currentIndexChanged.connect(lambda _index: refresh_analysis())
        outcome.currentTextChanged.connect(lambda _text: refresh_analysis())
        notes.textChanged.connect(refresh_analysis)
        refresh_analysis()
        form.addRow("测试人", tester)
        form.addRow("工位", bench)
        form.addRow("测试名称", name)
        form.addRow("实际测试对象", actual_object)
        form.addRow("结果", outcome)
        form.addRow("测得数据", data)
        form.addRow("测试结果分析", analysis)
        form.addRow("测试员记录", notes)
        form.addRow("差异原因", discrepancy)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_button is not None:
            ok_button.setText("确认按原始SN关联提交" if correction and selected.get('sample_id') != correction['original'].get('sample_id') else "确认提交")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            package = review_package(
                tester=tester.text(),
                bench=bench.currentText(), station_id=str(bench.currentData() or ""),
                outcome=outcome.currentText(),
                notes=notes.toPlainText(),
                summary=summary or None,
                discrepancy_reason=discrepancy.toPlainText(), test_name=name.text(), actual_object=actual_object.text(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "核实信息不完整", str(exc))
            return
        self._run_rest(
            "提交核实",
            lambda: self.client.submit_execution(
                test_id,
                package["submission_reason"],
                verified_status=package["verified_status"],
                operator_summary=package["operator_summary"],
                review=package,
            ),
            lambda result: self._submission_action_ok(self._review_saved_message(result)),
        )

    @staticmethod
    def _review_saved_message(payload: Any) -> str:
        result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        return "核实版本已保存，原始 CSV 已加入归档队列。待归类或批准前不进入正式统计；工位保留本地副本。"

    def _retry_execution(self) -> None:
        selected = self._selected_execution()
        if selected and selected.get("sync_state") in {"rejected", "needs_verification"}:
            self._submit_execution()
            return
        test_id = self._selected_test_id()
        if not test_id:
            QMessageBox.warning(self, "未选择记录", "请选择一条执行记录。")
            return
        self._run_rest(
            "重试归档",
            lambda: self.client.retry_execution(test_id),
            lambda _payload: self._submission_action_ok("已恢复归档队列，保留原始证据与核实版本"),
        )

    def _rebuild_execution(self) -> None:
        test_id = self._selected_test_id()
        if not test_id:
            QMessageBox.warning(self, "未选择记录", "请选择一条执行记录。")
            return
        reason, accepted = QInputDialog.getText(self, "追加本地分析", "原因（1 至 300 字；仅供本地查看，核实/上传仍使用原始基线）：")
        if not accepted:
            return
        reason = reason.strip()
        if not reason or len(reason) > 300:
            QMessageBox.warning(self, "原因无效", "请输入 1 至 300 字的追加分析原因。")
            return
        def completed(payload: Any) -> None:
            result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
            revision = result.get("analysis_revision") or {}
            self._submission_action_ok(f"本地分析 v{revision.get('revision', '')} 已追加；核实/上传仍绑定原始基线，原执行包保持封存")
            self._show_local_analysis({"items": [{**revision, "report_text": result.get("report_text", "")}]})
        self._run_rest("追加本地分析", lambda: self.client.rebuild_execution(test_id, reason), completed)

    def _view_local_analysis(self) -> None:
        test_id = self._selected_test_id()
        if not test_id:
            QMessageBox.warning(self, "未选择记录", "请选择一条执行记录。")
            return
        self._run_rest("读取追加分析", lambda: self.client.execution_analysis_versions(test_id), self._show_local_analysis)

    def _show_local_analysis(self, payload: Any) -> None:
        items = payload.get("items", []) if isinstance(payload, Mapping) else []
        if not items:
            QMessageBox.information(self, "追加分析", "暂无追加分析。核实、上传和执行包导出均使用原始封存基线。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("本地追加分析 · 仅查看")
        dialog.resize(760, 600)
        layout = QVBoxLayout(dialog)
        note = QLabel("以下版本仅供本地查看。核实、上传与执行包导出仍绑定原始封存基线 baseline-v1；不会替换已审批证据。")
        note.setWordWrap(True); layout.addWidget(note)
        versions = QComboBox(dialog)
        for item in items:
            versions.addItem(f"v{item['revision']} · {item['created_at']} · {item['actor']} · {item['reason']}")
        layout.addWidget(versions)
        text = QTextEdit(dialog); text.setReadOnly(True); layout.addWidget(text)
        def select(index: int) -> None:
            item = items[index]
            text.setPlainText(f"本地分析 v{item['revision']}\n账号：{item['actor']}\n原因：{item['reason']}\n版本 SHA256：{item['version_sha256']}\n\n{item.get('report_text', '')}")
        versions.currentIndexChanged.connect(select)
        versions.setCurrentIndex(len(items) - 1); select(len(items) - 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=dialog)
        buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        dialog.exec()

    def _submission_action_ok(self, message: str) -> None:
        self.submission_status_label.setText(message)
        self.statusBar().showMessage(message, 8000)
        self._refresh_execution_history()

    def _show_review_comment(self) -> None:
        item = self._selected_execution()
        if item is None:
            QMessageBox.information(self, "审批意见", "请选择一条执行记录。")
            return
        state = str(item.get("sync_state") or "local_completed")
        reason = str(item.get("review_reason") or "暂无审批意见")
        error = str(item.get("sync_error") or "")
        message = f"状态：{state}\n审批意见：{reason}"
        if error:
            message += f"\n同步错误：{error}"
        QMessageBox.information(self, "审批意见", message)

    def _prepare_next_run(self) -> None:
        answer = QMessageBox.question(
            self,
            "准备下一组老化",
            "将清除当前轨迹和预检状态，保留样机配置、CAN 连接及位置保持。确认继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.next_run_button.setEnabled(False)
        self._run_rest(
            "准备下一组",
            self.client.playback_next,
            self._next_run_ready,
        )

    def _next_run_ready(self, payload: Any) -> None:
        self._clear_trajectory_selection()
        self.next_run_button.setText("已准备下一组")
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload.get("result", payload))
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        self.statusBar().showMessage("已准备下一组，请导入新轨迹并执行预检。", 8000)

    def _start_playback(self) -> None:
        if self._new_motion_blocked_by_disable():
            return
        if not self._sample_selection_allowed():
            return
        robot_id = self.robot_id.text().strip()
        if not robot_id:
            QMessageBox.warning(self, "信息不完整", "样机编号不能为空。")
            return
        case_code = self.platform_case_code.currentData()
        run_context = self._execution_start_context()
        factory_mode = run_context["data_domain"] == "FACTORY"
        context = self.platform_test_profile.currentData()
        online = self._sample_catalog_online()
        context = dict(context) if online and not factory_mode and isinstance(context, Mapping) and case_code != OTHER_CASE else {}
        if context and str(context.get("sample_id") or context.get("asset_code") or "") not in {"", robot_id}:
            # Never attach ARM-001's identifiers to a record measured on ARM-003.
            context = {}
        if case_code and case_code != OTHER_CASE and not profile_matches_limb(
                {"case_code": str(case_code)}, self._active_limb or self._selected_limb()):
            QMessageBox.warning(self, "用例部位不匹配", "请选择与当前模块部位兼容的测试用例。")
            return
        stage = self.platform_stage.currentData()
        if context and isinstance(stage, Mapping):
            context["stage_code"] = str(stage.get("sequence_no") or 1)
            context["stage_name"] = str(stage.get("stage_name") or "测试阶段1")
        if factory_mode:
            decision = "need_bench" if not run_context["bench_id"] else "local_other" if not case_code or case_code == OTHER_CASE else "local_factory"
        elif not online:
            decision = "local_offline"
        else:
            decision = start_decision(saved_bench=run_context["bench_id"],
                                      case_code=None if case_code is None else str(case_code),
                                      has_context=bool(context))
        if decision == "need_case":
            QMessageBox.warning(self, "未选择用例", "请先选择用例编号。没有对应用例时选其他。")
            return
        temporary_name = ""
        if decision == "local_other":
            temporary_name, accepted = QInputDialog.getText(self, "其他用例", "临时测试名称（必填，后续可在后台归入正式用例）：")
            temporary_name = temporary_name.strip()
            if not accepted:
                return
            if not temporary_name:
                QMessageBox.warning(self, "缺少测试名称", "其他用例必须填写临时测试名称。")
                return
        elif decision == "need_bench":
            QMessageBox.warning(self, "未填写台架", "请先在顶栏填写本机台架，例如 a10。")
            return
        if context:
            try:
                context = profile_at_bench(context, self.platform_station_id.text(), self._platform_stations)
            except ValueError as exc:
                QMessageBox.warning(self, "台架不可用", str(exc))
                return
            if not context.get("ready"):
                missing = "、".join(str(item) for item in context.get("missing") or [])
                QMessageBox.warning(self, "平台上下文不完整", f"当前测试上下文缺少：{missing}。请刷新平台选项或由管理员补齐。")
                return
        # Online monitoring also supports local-only runs without an upload profile.
        completion_mode, parking_confirmed = "configured", False
        from factory_hmi.core.mujoco_completion import ARM_LIMBS
        if self.mujoco_completion.isChecked() and (self._active_limb or self._selected_limb()) in ARM_LIMBS:
            from factory_hmi.core.mujoco_completion import pose_description
            try:
                description = pose_description(self._active_limb or self._selected_limb())
            except ValueError as exc:
                QMessageBox.warning(self, "下垂预设不可用", str(exc))
                return
            answer = QMessageBox.question(self, "确认本次下垂收尾", description,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if answer != QMessageBox.StandardButton.Yes:
                return
            completion_mode, parking_confirmed = "mujoco_hanging", True
        self._save_local_bench()
        catalog_case = next((row for row in self._platform_cases if row.get("code") == case_code), {})
        case_version = context.get("test_case_version") or context.get("version") or catalog_case.get("version")
        if not case_version:
            case_version = next((row.get("test_case_version") or row.get("version")
                for row in self._platform_profiles
                if str(row.get("case_code") or row.get("test_case_id") or "") == case_code), None)
        use_duration = self.duration_mode.isChecked()
        # Freeze this draft on the UI thread. Later edits belong to the next run.
        start_payload = dict(
                expected_config_revision=self._last_snapshot.get("config_revision"),
                speed=self.speed.value(),
                loop=True,
                cycles=0 if use_duration else self.cycles.value(),
                duration_hours=(self.duration_hours.value() if use_duration else None),
                record=self.record.isChecked(),
                recording_scope="platform" if context else "local",
                data_domain=run_context["data_domain"],
                record_rate_hz=self.record_rate_hz.value(),
                test_id=None,
                robot_id=robot_id,
                campaign_id=context.get("campaign_id"),
                cycle_id=context.get("cycle_id"),
                segment_id=context.get("segment_id"),
                asset_id=context.get("asset_id"),
                configuration_id=context.get("configuration_id"),
                test_case_version_id=context.get("test_case_version_id"),
                test_case_id=(
                    context.get("test_case_id")
                    if context
                    else (OTHER_CASE if decision == "local_other" else str(case_code) if case_code else self._active_limb or self._selected_limb())
                ),
                test_case_version=case_version,
                test_name=temporary_name or str(context.get("test_case_id") or case_code or ""),
                bench_id=context.get("bench_id") or run_context["bench_id"],
                station_id=context.get("station_id") or None,
                operator_id=run_context["operator_id"] or None,
                stage_code=context.get("stage_code") or (str(stage.get("sequence_no") or 1) if isinstance(stage, Mapping) else None),
                stage_name=context.get("stage_name") or (str(stage.get("stage_name") or "测试阶段1") if isinstance(stage, Mapping) else None),
                subject_map=context.get("subject_map") or {},
                completion_mode=completion_mode,
                parking_pose_confirmed=parking_confirmed,
        )
        if self._new_motion_blocked_by_disable():
            return
        self._run_rest("开始请求", lambda: self.client.playback_start(**start_payload), self._playback_started)


    def _playback_started(self, payload: Any) -> None:
        result = payload.get("result", payload) if isinstance(payload, Mapping) else {}
        snapshot = result.get("snapshot", result) if isinstance(result, Mapping) else {}
        playback = snapshot.get("playback", {}) if isinstance(snapshot, Mapping) else {}
        test_id = (
            str(playback.get("test_id") or "") if isinstance(playback, Mapping) else ""
        )
        if test_id:
            self.test_id.setProperty("record_id", test_id)
            execution_code = str(playback.get("execution_code") or "")
            self.test_id.setText(execution_code or test_id)
            self.test_id.setToolTip(
                f"审批前预编号；正式单号以批准发布回执为准\n本地记录：{test_id}"
                if execution_code else f"本地记录：{test_id}"
            )
        current = payload.get("snapshot") if isinstance(payload, Mapping) and payload.get("start_receipt_recovered") else snapshot
        if isinstance(current, Mapping):
            self._render_snapshot(dict(current))

    def _update_run_limit_mode(self) -> None:
        use_duration = self.duration_mode.isChecked()
        self.duration_hours.setEnabled(use_duration)
        self.cycles.setEnabled(not use_duration)

    def _command(self, label: str, operation: Callable[[], Any]) -> None:
        self._run_rest(label, operation)

    def _return_default(self) -> None:
        if self._new_motion_blocked_by_disable():
            return
        answer = QMessageBox.question(
            self,
            "确认回默认位",
            "确认测试区域无人、机构运动路径无干涉？\n"
            "机械臂将以半 KP 平滑回默认位 1 秒，再以正常 KP 保持 2 秒；KD 不变。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._start_default_return(recheck=False)

    def _reset_motor_fault(self) -> None:
        if self._new_motion_blocked_by_disable():
            return
        if self._motor_fault_reset_pending:
            return
        answer = QMessageBox.question(
            self,
            "确认复位电机故障",
            "确认已停止运动、完成现场故障检查，并已失能电机？\n"
            "将重新建立通信、读取故障、发送清错并等待新反馈确认。\n"
            "成功后保持失能，需要重新确认使能、导入轨迹和预检。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.motor_fault_reset_button.setEnabled(False)
        self.enable_motors_button.setEnabled(False)
        self._motor_fault_reset_pending = True
        self._preflight_ok = False
        self.preflight_result.setText("正在复位电机故障并等待新反馈确认…")
        self._run_rest(
            "复位电机故障", self.client.reset_motor_fault, self._motor_fault_reset_ok,
            on_finished=lambda: setattr(self, "_motor_fault_reset_pending", False),
        )

    def _motor_fault_reset_ok(self, payload: Any) -> None:
        self._motors_enabled = False
        self._trajectory_imported = False
        self._preflight_ok = False
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload)
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        self.preflight_result.setText("电机故障复位已确认，保持失能。请重新确认使能、导入轨迹并预检。")
        self.preflight_result.setStyleSheet("color: #116329; font-weight: 700;")

    def _start_default_return(self, *, recheck: bool) -> None:
        if self._new_motion_blocked_by_disable():
            return
        if self._default_return_pending or self._preflight_pending:
            return
        self._default_return_pending = True
        self._preflight_ok = False
        self.start_button.setEnabled(False)
        self.reset_button.setEnabled(False)
        self.preflight_button.setEnabled(False)
        self.preflight_result.setText("回默认位：半 KP 1 秒 → 正常 KP 2 秒，请勿进入运动范围。")
        self.preflight_result.setStyleSheet("color: #8a5a00; font-weight: 700;")
        self._run_rest(
            "回默认位",
            self.client.playback_reset,
            lambda payload: self._default_returned(payload, recheck=recheck),
            on_finished=self._default_return_finished,
        )

    def _default_returned(self, payload: Any, *, recheck: bool) -> None:
        self._default_return_pending = False
        self._preflight_ok = False
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot", payload)
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        self.preflight_result.setText(
            "已回默认位并恢复位置保持。"
            + (" 正在重新执行安全预检…" if recheck else " 请执行安全预检。")
        )
        self.preflight_result.setStyleSheet("color: #116329; font-weight: 700;")
        if recheck:
            self._preflight_recheck_after_reset = True
            QTimer.singleShot(0, self._confirm_preflight)

    def _software_disable(self) -> None:
        if self._release_blocked(self._last_snapshot):
            self._explain_blocked_release()
            return
        protection = ((self._last_snapshot or {}).get("station") or {}).get("protective_damping") or {}
        protected = protection.get("active") is True
        revoked = ((self._last_snapshot or {}).get("lease") or {}).get("revoked") is True
        answer = QMessageBox.warning(
            self,
            "确认软件失能",
            ("当前处于保护阻尼。确认机构已可靠支撑？\n继续将撤去阻尼、失能并断开电机连接。"
             if protected else "软件失能不能替代物理急停。\n确认向网关发送软件失能命令？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._run_rest(
                "软件失能",
                (lambda: self.client.disable_protective_stop(mechanical_support_confirmed=True)) if protected and revoked else self.client.disable_motors,
                self._software_disabled_ok,
            )

    def _software_disabled_ok(self, payload: Any) -> None:
        self._motors_enabled = False
        self._preflight_ok = False
        if isinstance(payload, Mapping):
            self._render_snapshot(dict(payload))
        self._refresh_motor_enable_button(self._last_snapshot)
        self.start_button.setEnabled(False)

    def _extract_zeroing(self, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, Mapping):
            return None
        data = dict(payload)
        result = data.get("result")
        if isinstance(result, Mapping):
            nested = result.get("zeroing")
            if isinstance(nested, Mapping):
                return dict(nested)
            if "state" in result and (
                "zeroed_indices" in result or "current_index" in result
            ):
                return dict(result)
        snapshot = data.get("snapshot")
        if isinstance(snapshot, Mapping):
            zeroing = snapshot.get("zeroing")
            if isinstance(zeroing, Mapping):
                return dict(zeroing)
        zeroing = data.get("zeroing")
        if isinstance(zeroing, Mapping):
            return dict(zeroing)
        if "state" in data and ("zeroed_indices" in data or "current_index" in data):
            return data
        return None

    def _sync_zero_controls(self, zeroing: Mapping[str, Any] | None) -> None:
        if not hasattr(self, "zero_status_label"):
            return
        if not zeroing:
            self.zero_status_label.setText("等待从电机监控表选择电机。")
            self.zero_read_button.setEnabled(False)
            self.zero_confirm_button.setEnabled(False)
            self.zero_abort_button.setEnabled(False)
            return

        state = str(zeroing.get("state", "")).lower()
        current = zeroing.get("current_index")
        if state == "reading":
            if self._zero_selected_index != current:
                self._zero_selected_index = (
                    int(current) if current is not None else None
                )
                self._zero_selected_label = (
                    f"index {current}" if current is not None else "未知电机"
                )
            self.zero_motor_label.setText(f"当前标零电机：{self._zero_selected_label}")
            self.zero_status_label.setText(
                "所选电机已解除控制。请将该电机移动到机械零位，"
                "读取并核对当前位置后再确认标零。"
            )
        elif state in {"prepared", "completed"} and zeroing.get("pending_reboot_indices"):
            self.zero_status_label.setText("标零指令已提交。等待该电机重新上电后，在机械零位核验反馈。")
        elif state == "prepared":
            self.zero_status_label.setText(
                "当前电机标零已完成。可关闭窗口，然后在电机监控表选择任意电机。"
            )
        elif state == "completed":
            self.zero_status_label.setText(
                "当前电机标零已完成。可在电机监控表继续选择任意电机。"
            )
        elif state == "aborted":
            reason = zeroing.get("abort_reason") or "operator abort"
            self.zero_status_label.setText(f"本次标零已取消（{reason}）。")
        else:
            self.zero_status_label.setText("等待开始所选电机的标零。")

        reading = state == "reading"
        self.zero_read_button.setEnabled(reading)
        self.zero_confirm_button.setEnabled(reading)
        self.zero_abort_button.setEnabled(reading)

    def _zero_row_activated(self, row: int) -> None:
        metadata = self.zero_table_model.metadata(row)
        index = metadata.get("motor_index")
        label = metadata.get("label")
        if isinstance(index, int) and isinstance(label, str):
            self._start_zero_for_motor(index, label)

    def _start_zero_for_motor(self, motor_index: int, label: str) -> None:
        if not self._motors_discovered:
            QMessageBox.warning(
                self,
                "尚未扫描电机",
                "请先连接 CAN 并扫描电机。",
            )
            return
        station = self._last_snapshot.get("station")
        state = (
            str(station.get("state", "")).lower()
            if isinstance(station, Mapping)
            else str(self._last_snapshot.get("state", "")).lower()
        )
        if state != "connected":
            QMessageBox.warning(
                self,
                "当前不能标零",
                "电机标零只允许在 Connected 状态执行。"
                "请先停止老化或关节控制，再进行标零。",
            )
            return

        if self._zero_operation_pending:
            return
        answer = QMessageBox.warning(
            self,
            "确认单关节标零",
            (
                f"确认将当前姿态写为该关节的零位？\n\n{label}\n\n"
                "标零前会停止位置保持并失能全部电机，完成后保持失能。"
                "请先可靠支撑机构，并确认所选关节已位于机械零位。"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._zero_operation_pending = True
        self._render_snapshot(dict(self._last_snapshot))
        self._run_rest(
            f"标零 {label}",
            lambda: self.client.zero_motor(int(motor_index)),
            lambda payload: self._direct_zero_succeeded(payload, label),
            on_finished=self._direct_zero_finished,
        )

    def _zero_all_motors(self) -> None:
        if self._zero_operation_pending or not self._motors_discovered:
            return
        answer = QMessageBox.warning(
            self,
            "确认一键标零全部关节",
            (
                "确认将所有关节的当前位置同时写为零位？\n\n"
                "该操作不可撤销。系统会停止位置保持、失能全部电机并逐个写入零位，"
                "完成后继续保持失能。请先可靠支撑整个机构，并确认每个关节均已在机械零位。"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._zero_operation_pending = True
        self._render_snapshot(dict(self._last_snapshot))
        self._run_rest(
            "一键标零全部关节",
            self.client.zero_all_motors,
            lambda payload: self._direct_zero_succeeded(payload, "全部关节"),
            on_finished=self._direct_zero_finished,
        )

    def _direct_zero_succeeded(self, payload: Any, label: str) -> None:
        warnings: list[Any] = []
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot")
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
            result = payload.get("result")
            if isinstance(result, Mapping):
                raw_warnings = result.get("warnings")
                if isinstance(raw_warnings, list):
                    warnings = raw_warnings
        if warnings:
            QMessageBox.warning(
                self,
                "标零命令已发送，请复查",
                (
                    f"{label}的置零命令已发送，但驱动反馈角度未立即回到零位附近。\n"
                    "这与终端标零脚本显示的 warning 含义一致，不代表 CAN 发送失败。"
                    "请重新使能并读取角度，确认零位是否生效；未生效时不要继续运动。\n\n"
                    "当前全部电机保持失能。"
                ),
            )
        else:
            QMessageBox.information(
                self,
                "标零完成",
                (
                    f"{label}标零完成。\n"
                    "当前全部电机保持失能；需要运动前，请重新执行“使能电机”。"
                ),
            )

    def _direct_zero_finished(self) -> None:
        self._zero_operation_pending = False
        if self._last_snapshot:
            self._render_snapshot(dict(self._last_snapshot))

    def _prepare_selected_zero(self) -> None:
        motor_index = self._zero_selected_index
        if motor_index is None:
            return
        self.zero_motor_label.setText(f"准备标零电机：{self._zero_selected_label}")
        self.zero_status_label.setText("正在解除所选电机控制并准备标零…")
        self._zero_command(
            f"prepare motor {motor_index}",
            lambda: self.client.zero_prepare(int(motor_index)),
            on_success=self._zero_prepared,
        )

    def _zero_prepared(self, _payload: Any) -> None:
        self._show_zero_dialog()

    def _zero_confirm(self) -> None:
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Warning)
        dialog.setWindowTitle("二次确认标零")
        dialog.setText(
            f"确认当前位置就是该电机的机械零位？\n{self._zero_selected_label}"
        )
        dialog.setInformativeText(
            "此操作会写入零位。故障态下默认且始终不允许确认（allow_on_fault=false）。"
        )
        dialog.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if dialog.exec() == QMessageBox.StandardButton.Yes:
            self._zero_command(
                "confirm (allow_on_fault=false)",
                lambda: self.client.zero_confirm(allow_on_fault=False),
            )

    def _zero_command(
        self,
        label: str,
        operation: Callable[[], Any],
        *,
        on_success: Callable[[Any], None] | None = None,
    ) -> None:
        def succeeded(payload: Any) -> None:
            self._zero_result(label, payload)
            if on_success is not None:
                on_success(payload)

        self._run_rest(
            f"标零 {label}",
            operation,
            succeeded,
        )

    def _zero_result(self, action: str, payload: Any) -> None:
        zeroing = self._extract_zeroing(payload)
        display: Any = zeroing
        if display is None and isinstance(payload, Mapping):
            result = payload.get("result")
            display = result if result is not None else payload
        if isinstance(display, (dict, list)):
            rendered = json.dumps(display, ensure_ascii=False, indent=2)
        else:
            rendered = str(display)
        self.zero_log.append(f"[{action}]\n{rendered}\n")
        self._sync_zero_controls(zeroing)
        if isinstance(payload, Mapping):
            snapshot = payload.get("snapshot")
            if isinstance(snapshot, Mapping):
                self._render_snapshot(dict(snapshot))
        if action.startswith("confirm"):
            if zeroing and zeroing.get("pending_reboot_indices"):
                QMessageBox.information(self, "标零指令已提交", "等待该电机重新上电后，在机械零位核验反馈。")
            else:
                QMessageBox.information(self, "标零完成", f"已完成所选电机标零：\n{self._zero_selected_label}")
            self.zero_dialog.accept()
        elif action == "abort":
            self.zero_dialog.reject()

    def _devices_changed(self) -> None:
        if not self._device_close_pending:
            return
        pages = (self.imu_page, self.dexhand_page)
        if any(p.state.get("phase") == "cleanup_failed" for p in pages if p.owned()):
            self._device_close_pending = False
            for page in pages: page.closing_requested = False
            QMessageBox.warning(self, "设备尚未安全停止", "设备收尾失败，窗口保持打开。请检查设备状态并重试停止 / 断开。")
            return
        for page in pages: page.request_close()
        if not any(page.active() for page in pages):
            self._device_close_pending = False
            QTimer.singleShot(0, self.close)

    def closeEvent(self, event: Any) -> None:
        if self._close_verified:
            self._finish_window_close(event)
            return
        event.ignore()
        if self._close_reply is not None or self._site_exit_pending:
            return
        protection = ((self._last_snapshot or {}).get("station") or {}).get("protective_damping") or {}
        if protection.get("active") is True:
            QMessageBox.warning(self,"保护阻尼仍在运行","请先可靠支撑机构并点击软件失能，再关闭窗口。关闭控制进程无法保证持续阻尼。")
            return
        if any(page.active() for page in (self.imu_page, self.dexhand_page)):
            event.ignore()
            self._device_close_pending = True
            self._devices_changed()
            return
        if self._new_window_fd is None and self._last_snapshot.get("state") != "closing" and not (
                self._lease_enabled or self._motors_enabled or self._motors_discovered
                or self._can_connected or self._can_command_id is not None):
            event.accept()
            self._finish_window_close(event)
            return

        self._request_station_close()

    def _release_blocked(self, snapshot: Mapping[str, Any]) -> bool:
        lease = snapshot.get("lease")
        return self._station_release_blocked or (
            isinstance(lease, Mapping) and lease.get("quarantined") is True
        )

    def _refresh_site_exit(self, snapshot: Mapping[str, Any]) -> None:
        if not self._release_blocked(snapshot):
            self.site_exit_button.hide()
            return
        available = (self._new_window_fd is not None and is_loopback_gateway(self.client.base_url)
                     and bool(os.environ.get("RP1_HMI_LAUNCHER_PATH")))
        self.site_exit_button.setVisible(available)
        self.site_exit_button.setEnabled(not self._site_exit_pending and self._close_reply is None)

    def _explain_blocked_release(self) -> None:
        self._refresh_site_exit(self._last_snapshot)
        self._show_station_close_status("工位释放失败。恢复反馈后可重试关闭，现场隔离确认后可退出上位机。")
        QMessageBox.warning(
            self, "工位释放未确认",
            "上次关闭未确认电机失能，网关仍保留工位。恢复电机反馈后，可再次关闭窗口。\n"
            "若已按现场流程隔离共享柜及受影响工位，请在本机使用「现场隔离后退出上位机」。",
        )

    def _confirm_site_exit(self) -> None:
        if (self._site_exit_pending or self._close_reply is not None
                or not self._release_blocked(self._last_snapshot)):
            return
        command = site_exit_command(self.client.base_url, self._new_window_fd is not None)
        if command is None:
            self._show_station_close_status("请在运行上位机的现场电脑上确认并退出。")
            return
        answer = QMessageBox.warning(
            self, "确认现场隔离后退出",
            "该操作会退出本机上位机及其全部窗口。请逐项确认以下现场状态。\n\n"
            "• 共享配电柜及所有受影响工位均已停测，电机已失能。\n"
            "• 手臂及其他机械负载已可靠支撑。\n"
            "• 柜内、外部及独立供电均已切断，残余能量已释放。\n\n"
            "只有全部确认后才选择 Yes，否则选择 Cancel。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._site_exit_pending = True
        self._refresh_site_exit(self._last_snapshot)
        self._show_station_close_status("现场隔离退出已请求，正在等待上位机释放工位…")
        self._run_rest("现场隔离退出", lambda: request_site_exit(command), quiet=True,
                       on_failure=self._site_exit_failed, on_finished=self._site_exit_finished)

    def _site_exit_failed(self, exc: Exception) -> None:
        self._show_station_close_status(f"现场隔离退出未完成：{exc}")
        QMessageBox.warning(self, "现场隔离退出未完成", str(exc))

    def _site_exit_finished(self) -> None:
        self._site_exit_pending = False
        self._refresh_site_exit(self._last_snapshot)

    def _request_station_close(self) -> None:
        self._show_station_close_status("正在核实本窗口工位已停止并释放…")
        request = QNetworkRequest(QUrl(self.client.base_url + "/api/v1/station/close"))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setRawHeader(b"Content-Type", b"application/json")
        request.setRawHeader(b"X-RP1-Client-ID", self.client.client_id.encode())
        generation = self.client.lease_generation
        if generation is not None:
            request.setRawHeader(b"X-RP1-Lease-Generation", str(generation).encode())
        if self.client.operator_token:
            request.setRawHeader(b"X-RP1-Operator-Token", self.client.operator_token.encode())
        try:
            # This manager already uses loopback direct connections and keeps
            # asynchronous network events on the owning Qt event loop.
            reply = self._lease_heartbeat.manager.post(request, b"{}")
        except RuntimeError:
            self._show_station_close_status("无法发送工位释放请求，窗口保持打开。")
            return
        self._close_reply = reply
        self._refresh_site_exit(self._last_snapshot)
        reply.finished.connect(lambda: self._station_close_finished(reply))
        self._close_timer.start()

    def _show_station_close_status(self, message: str) -> None:
        self._close_status.setText(message)
        self._close_status.show()

    @Slot()
    def _station_close_timed_out(self) -> None:
        reply, self._close_reply = self._close_reply, None
        if reply is not None:
            self._show_station_close_status("关窗确认超时，窗口保持打开。再次关闭可核对释放结果。")
            reply.abort()
            reply.deleteLater()
            self._refresh_site_exit(self._last_snapshot)

    def _station_close_finished(self, reply: QNetworkReply) -> None:
        if self._close_reply is not reply:
            return
        self._close_reply = None
        self._close_timer.stop()
        try:
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            try:
                payload = json.loads(bytes(reply.readAll()))
            except (UnicodeDecodeError, ValueError):
                payload = None
            result = payload.get("result") if isinstance(payload, Mapping) else None
            if (reply.error() == QNetworkReply.NetworkError.NoError and status == 200
                    and isinstance(result, Mapping) and payload.get("ok") is True
                    and result.get("released") is True):
                self._close_verified = True
                self._station_release_blocked = False
                self._lease_enabled = False
            else:
                detail = payload.get("detail") if isinstance(payload, Mapping) else None
                if isinstance(detail, Mapping):
                    detail = detail.get("message") or detail.get("detail")
                reason = detail[:120] if isinstance(detail, str) and status in {409, 503} else ""
                if status == 409 and isinstance(detail, str) and (
                        "失能反馈未确认" in detail or "device cleanup quarantined" in detail):
                    self._station_release_blocked = True
                self._show_station_close_status("工位释放未确认，窗口保持打开。" + (" " + reason if reason else ""))
        finally:
            reply.deleteLater()
        self._refresh_site_exit(self._last_snapshot)
        if self._close_verified:
            QTimer.singleShot(0, self, self.close)

    def _finish_window_close(self, event: Any) -> None:
        self._closing = True
        self.imu_page.shutdown()
        self.dexhand_page.shutdown()
        self.module_limit_panel.shutdown()
        self._can_command_timer.stop()
        self.diagnostics_page.stop()
        self._lease_enabled = False
        self._lease_heartbeat.stop()
        self.plc_page.shutdown()
        self.quick_page.stop()
        self.sample_timer.stop()
        self.reconnect_timer.stop()
        self.snapshot_timer.stop()
        if hasattr(self, "feedback_freshness_timer"):
            self.feedback_freshness_timer.stop()
        self.lease_timer.stop()
        self.websocket.close()
        super().closeEvent(event)


def launcher_window_fd() -> int | None:
    try:
        fd = int(os.environ.get("RP1_HMI_NEW_WINDOW_FD", ""))
        if fd >= 3 and stat.S_ISFIFO(os.fstat(fd).st_mode) and not os.get_blocking(fd):
            # Keep the private control channel in this desktop process only.
            os.set_inheritable(fd, False)
            return fd
    except (OSError, ValueError, OverflowError):
        pass
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="可靠性测试 PySide6 桌面客户端")
    parser.add_argument(
        "--gateway-url",
        default="http://127.0.0.1:8765",
        help="网关基地址（默认：http://127.0.0.1:8765）",
    )
    parser.add_argument(
        "--operator-token",
        default=None,
        help="可选网关操作令牌",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    qt_args = list(sys.argv if argv is None else [sys.argv[0], *argv])
    qt_args[0] = "rp1-test-hmi"
    QApplication.setApplicationName("rp1-test-hmi")
    app = QApplication(qt_args)
    app.setApplicationDisplayName("rp1-test-hmi")
    app.setDesktopFileName("rp1-test-hmi")
    app_icon = Path(__file__).resolve().parent / "assets" / "rp1-factory-hmi.png"
    if app_icon.is_file():
        app.setWindowIcon(QIcon(str(app_icon)))
    window = FactoryMainWindow(
        args.gateway_url,
        operator_token=args.operator_token,
        new_window_fd=launcher_window_fd(),
    )
    from .activation import install_activation, restore_window
    activation_address = os.environ.get("RP1_HMI_ACTIVATION_SOCKET", "")
    if activation_address:
        try:
            window._activation_server = install_activation(window, activation_address)
        except RuntimeError as exc:
            print(f"{exc}；窗口仍正常打开。", file=sys.stderr, flush=True)
    restore_window(window)
    QTimer.singleShot(0, lambda: restore_window(window))
    return app.exec()


__all__ = ["FactoryMainWindow", "build_parser", "main"]
