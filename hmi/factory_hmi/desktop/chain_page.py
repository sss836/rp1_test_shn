"""Bench diagnostics for individual motor IDs. No motor SDK in the Qt process."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from factory_hmi.motor_ota_policy import MODEL_NAMES
from scripts.rp1_limb_common import RP_MODELS

from .feedback_freshness import feedback_age_s, finite_number

IDS = tuple(range(1, 8))


def number(lo, hi, value, decimals=1):
    edit = QDoubleSpinBox()
    edit.setRange(lo, hi)
    edit.setDecimals(decimals)
    edit.setValue(value)
    edit.setKeyboardTracking(False)
    return edit


def button(text, callback, style="outlineButton"):
    widget = QPushButton(text)
    widget.setObjectName(style)
    widget.clicked.connect(callback)
    return widget


def card(layout):
    frame = QFrame()
    frame.setObjectName("contentCard")
    row = QHBoxLayout(frame)
    row.setContentsMargins(12, 10, 12, 10)
    row.setSpacing(8)
    layout.addWidget(frame)
    return row


def values(items):
    combo = QComboBox()
    for text, data in items:
        combo.addItem(text, data)
    return combo


def show_value(value):
    value = finite_number(value)
    return "—" if value is None else f"{value:.2f}"


class ChainPage(QWidget):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.client = host.client
        self.snapshot = {}
        self.revision = None
        self.info = {}
        self.online = {}
        self.measured_at = 0.0
        self.last_frame = None
        self.busy = self.polling = self.closed = False
        self.targets_loaded = False
        self.config = {i: {"kp": 10.0, "kd": 1.0, "zero_offset": 0.0, "sign": 1} for i in IDS}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)
        heading = QHBoxLayout()
        title = QLabel("电机串联测试")
        title.setObjectName("pageHeading")
        heading.addWidget(title)
        self.state = QLabel("未接入")
        self.state.setObjectName("muted")
        heading.addWidget(self.state)
        heading.addStretch()
        self.online_count = QLabel("在线  — / 7")
        self.online_count.setObjectName("sectionTitle")
        heading.addWidget(self.online_count)
        layout.addLayout(heading)
        line = card(layout)
        self.kind = values([("雷赛 LRO", "LRO"), ("自研 RP", "RP")])
        self.interface = values([(f"can{i}", f"can{i}") for i in range(8)])
        self.interface.setEditable(True)
        self.transport = values([("真机", "motors_py"), ("模拟", "fake")])
        self.sim = QLineEdit("2,6")
        self.sim.setPlaceholderText("模拟 ID")
        self.sim.setToolTip("模拟在线 ID，用英文逗号分隔。留空模拟全部离线。")
        self.sim.setMaximumWidth(105)
        self.sim.hide()
        self.timing = button("总线设置", self._timing)
        self.bitrate, self.dbitrate = 1000000, 5000000
        self.open = button("开始读取", self._connect, "primaryButton")
        self.reset = button("返回扫描", lambda: self._action("rescan", "返回扫描"))
        self.close_bus = button("断开", self._disconnect)
        for widget in (QLabel("CAN-FD"), self.interface, self.kind, self.transport, self.sim, self.timing):
            line.addWidget(widget)
        line.addStretch()
        for widget in (self.open, self.reset, self.close_bus):
            line.addWidget(widget)
        select = QHBoxLayout()
        self.all_online = button("勾选在线", self._check_online)
        self.join = button("接入所选", self._select, "primaryButton")
        self.zero = button("依次标零", self._zero)
        self.params = button("电机配置参数", self._parameters)
        self.read_group = button("重读所选", lambda: self._action("discover", "重读所选"))
        for widget in (self.all_online, self.join, self.read_group, self.zero, self.params):
            select.addWidget(widget)
        select.addStretch()
        self.note = QLabel("只读扫描  ·  无应答可跳过")
        self.note.setObjectName("muted")
        select.addWidget(self.note)
        layout.addLayout(select)
        self.table = QTableWidget(7, 11)
        self.table.setHorizontalHeaderLabels(
            [
                "选择",
                "ID",
                "状态",
                "型号",
                "角度 °",
                "速度 °/s",
                "温度 °C",
                "故障码",
                "使能位",
                "目标 °",
                "调试参数",
            ]
        )
        self.table.verticalHeader().hide()
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setMinimumHeight(7 * 41 + 44)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 50), (1, 43), (2, 90), (3, 145), (9, 113), (10, 86)):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(col, width)
        self.checks, self.models, self.angles, self.tune = {}, {}, {}, {}
        for i in IDS:
            row = i - 1
            pick = QCheckBox()
            pick.setAccessibleName(f"选择电机 {i}")
            holder = QWidget()
            wrap = QHBoxLayout(holder)
            wrap.setContentsMargins(0, 0, 0, 0)
            wrap.addWidget(pick, 0, Qt.AlignmentFlag.AlignCenter)
            self.table.setCellWidget(row, 0, holder)
            self.checks[i] = pick
            self.models[i] = QComboBox()
            self.angles[i] = number(-180.0, 180.0, 0.0, 2)
            self.tune[i] = button("设置", lambda _=False, n=i: self._tune(n))
            for col, widget in ((3, self.models[i]), (9, self.angles[i]), (10, self.tune[i])):
                cell = QWidget()
                center = QHBoxLayout(cell)
                center.setContentsMargins(3, 0, 3, 0)
                center.addWidget(widget, 1, Qt.AlignmentFlag.AlignVCenter)
                self.table.setCellWidget(row, col, cell)
            for j in (1, 2, 4, 5, 6, 7, 8):
                item = QTableWidgetItem(str(i) if j == 1 else "—")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(row, j, item)
            pick.toggled.connect(self._buttons)
        layout.addWidget(self.table, 1)
        control = card(layout)
        self.speed = number(0.1, 30.0, 5.0)
        self.enable = button("确认使能", self._enable)
        self.load = button("读取当前位置", self._load)
        self.move = button("执行目标角度", self._move, "primaryButton")
        self.stop = button("停止并保持", self._stop)
        self.disable = button("软件失能", self._disable, "criticalButton")
        control.addWidget(QLabel("速度 °/s"))
        control.addWidget(self.speed)
        control.addStretch()
        for widget in (self.enable, self.load, self.move, self.stop, self.disable):
            control.addWidget(widget)
        self.message = QLabel("选择独立台架的 CAN 口和电机类型，再开始读取。接入前请核对型号、方向和增益。")
        self.message.setWordWrap(True)
        self.message.setObjectName("infoPanel")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.message)
        self.transport.currentIndexChanged.connect(self._defaults)
        self.kind.currentIndexChanged.connect(self._defaults)
        self._defaults()
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self._buttons()

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.update_snapshot(self.host._last_snapshot)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def shutdown(self):
        self.closed = True
        self.timer.stop()

    def _defaults(self):
        fake = self.transport.currentData() == "fake"
        self.sim.setVisible(fake)
        names = list(MODEL_NAMES.values()) if self.kind.currentData() == "LRO" else RP_MODELS
        for i, combo in self.models.items():
            combo.clear()
            combo.addItem("选择型号", None)
            for n, name in enumerate(names):
                combo.addItem(name, n)
            if fake:
                combo.setCurrentIndex(1)
            self.config[i] = {"kp": 10.0, "kd": 1.0, "zero_offset": 0.0, "sign": 1}
        self.targets_loaded = False

    def _timing(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("CAN-FD 总线设置")
        form = QFormLayout(dialog)
        radios = []
        for title, rates, current in (
            ("仲裁段 kbit/s", (125, 250, 500, 1000), self.bitrate),
            ("数据段 kbit/s", (1000, 2000, 4000, 5000), self.dbitrate),
        ):
            combo = values([(str(n), n * 1000) for n in rates])
            combo.setCurrentIndex(combo.findData(current))
            form.addRow(title, combo)
            radios.append(combo)
        if self._confirm_dialog(dialog, form):
            self.bitrate, self.dbitrate = (combo.currentData() for combo in radios)

    def _confirm_dialog(self, dialog, form):
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确定")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def _tune(self, i):
        dialog = QDialog(self)
        dialog.setWindowTitle(f"ID {i} · 台架调试参数")
        form = QFormLayout(dialog)
        form.addRow(QLabel("仅用于本次接入，不写入电机。"))
        editors = {}
        for name, title, lo, hi in (
            ("kp", "Kp", 1, 100),
            ("kd", "Kd", 0.1, 10),
            ("zero_offset", "零偏 rad", -3.14, 3.14),
        ):
            field = number(lo, hi, self.config[i][name], 5)
            form.addRow(title, field)
            editors[name] = field
        sign = values([("正向", 1), ("反向", -1)])
        sign.setCurrentIndex(sign.findData(self.config[i]["sign"]))
        form.addRow("方向", sign)
        if self._confirm_dialog(dialog, form):
            self.config[i] = {k: v.value() for k, v in editors.items()} | {"sign": sign.currentData()}

    def _check_online(self):
        for i in IDS:
            self.checks[i].setChecked(i in self.online and self.checks[i].isEnabled())

    def _selected(self):
        return [i for i in IDS if self.checks[i].isChecked() and i in self.online]

    def _confirm(self, title, detail):
        return (
            QMessageBox.question(
                self,
                title,
                detail,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _connect(self):
        if self.info:

            def reconnect():
                self.client.can_connect()
                return self.client.snapshot()

            self._job("连接 CAN", reconnect)
            return
        backend, kind = self.transport.currentData(), self.kind.currentData()
        binding = {
            "index": 0,
            "interface": self.interface.currentText().strip(),
            "mode": "canfd",
            "bitrate": self.bitrate,
            "dbitrate": self.dbitrate,
        }
        ids = None
        if backend == "fake":
            try:
                ids = [int(s) for s in self.sim.text().replace("，", ",").split(",") if s.strip()]
            except ValueError:
                self.message.setText("模拟 ID 应为 1～7 的整数，以逗号分隔。")
                return
        elif not self._confirm(
            "连接独立台架",
            f"确认 {binding['interface']} 是独立的 {kind} 测试总线，"
            "无其他控制器或运行任务，所有机构已可靠支撑？本次仅连接并查询。",
        ):
            return

        def connect():
            self.client.chain_configure(binding, backend, kind, ids)
            self.client.can_connect([binding])
            return self.client.snapshot()

        self._job("开始读取", connect)

    def _select(self):
        revision = self.revision
        rows = []
        for i in self._selected():
            model = self.models[i].currentData()
            if model is None:
                self.message.setText(f"请先选择 ID {i} 的实际型号。")
                return
            rows.append(dict(motor_id=i, motor_model=model, **self.config[i]))
        if not rows:
            return
        summary = "\n".join(
            f"ID {r['motor_id']}   {self.models[r['motor_id']].currentText()}   "
            f"Kp {r['kp']}   Kd {r['kd']}   方向 {r['sign']:+d}   零偏 {r['zero_offset']:g}"
            for r in rows
        )
        wired_ids = []
        selected = [r["motor_id"] for r in rows]
        if self.info.get("motor_type") == "RP" and self.snapshot.get("backend") != "fake":
            text, accepted = QInputDialog.getText(
                self,
                "RP 独占总线核对",
                "RP 对整条总线广播，未响应的设备也可能收到指令。禁止带电插拔。\n"
                "请逐一核对实物，输入这条总线全部已接电机 ID，按升序用逗号分隔。",
            )
            if not accepted:
                return
            try:
                wired_ids = [int(s) for s in text.replace("，", ",").split(",")]
            except ValueError:
                wired_ids = []
            if wired_ids != selected or sorted(self.online) != selected:
                self.message.setText("RP 实际接线、所选和在线 ID 必须完全相同，请重新核对。")
                return
        if not self._confirm(
            "核对接入电机",
            f"{summary}\n\n确认型号和接线，接入后只检查所选组。"
            "请确保总线独占，全部电机均已失能，操作中禁止插拔。",
        ):
            return
        if revision != self.revision or selected != self._selected():
            self.message.setText("在线状态或选择已改变，请重新核对。")
            return
        self._action("select", "接入所选", rows=rows, wired_ids=wired_ids)

    def _enable(self):
        revision = self.revision
        ids = self.info.get("ids", [])
        if (
            self._confirm(
                "确认使能",
                f"将使能 {self.info.get('interface')} 上已接入的全部 ID {ids} 并保持当前位置。"
                "确认机构可靠支撑、物理急停有效、运行区域无人且无干涉？",
            )
            and revision == self.revision
        ):
            self.targets_loaded = False
            self._action("enable", "使能并保持", confirmed=True)

    def _load(self):
        if not self._healthy():
            return
        for i in self.info["ids"]:
            self.angles[i].setValue(self.online[i]["pos_deg"])
        self.targets_loaded = True
        self.message.setText("已填入当前角度。请修改目标值，点击执行并确认。目标为绝对角度。")
        self._buttons()

    def _move(self):
        revision = self.revision
        ids = self.info.get("ids", [])
        targets = [self.angles[i].value() for i in ids]
        speed = self.speed.value()
        text = "   ".join(f"ID {i} → {t:g}°" for i, t in zip(ids, targets, strict=True))
        if (
            self._confirm("执行目标角度", f"{text}\n速度上限 {speed:g} °/s。确认全部路径安全？")
            and revision == self.revision
            and self.targets_loaded
            and self._healthy()
        ):
            self._action("move", "发送目标", ids=ids, targets_deg=targets, speed_deg_s=speed)

    def _zero(self):
        ids = self._selected()
        if self.info.get("motor_type") == "RP":
            from .rp_zero_dialog import open_rp_zero
            motors = self.snapshot.get("configured_motors") or []
            selected = [m["index"] for m in motors if m["motor_id"] in ids and m["motor_type"] == "RP"]
            if not ids or len(selected) != len(ids) or self.info.get("scan_only"):
                self.message.setText("请先接入并勾选需要标零的 RP 电机")
                return
            self.targets_loaded = False
            open_rp_zero(self.host, self.snapshot, selected)
            return
        revision = self.revision
        if not ids or not self._confirm(
            "依次标零",
            f"仅对 ID {ids} 按升序写入零位。此操作不可撤销。"
            "确认已失能、机构支撑可靠，且所选电机均已处于机械零位？",
        ):
            return
        if revision == self.revision and all(i in self.online for i in ids):
            self._action("zero", "依次标零", ids=ids, confirmed=True)
        else:
            self.message.setText("电机状态有变化，未发送标零指令，请重新核对。")

    def _parameters(self):
        from .motor_parameters_dialog import MotorParametersDialog

        ids = self._selected()
        if len(ids) != 1:
            self.message.setText("请选择一台已接入的雷赛电机，再读取或修改电机参数。")
            return
        row = next((r for r in self.snapshot.get("configured_motors", []) if r["motor_id"] == ids[0]), None)
        if not row or row.get("motor_type") != "LRO":
            return
        key = (row["index"], row["bus"], row["motor_id"], MODEL_NAMES[row["motor_model"]])
        dialog = MotorParametersDialog(
            self.client,
            self.host._run_rest,
            lambda: (
                (self.host._platform_operator, self.host._update_generation)
                if self.host._platform_operator
                else None
            ),
            self,
            selected_motor=key,
            start_local=True,
        )
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.show()

    def _stop(self):
        self._job("停止并保持", self.client.manual_stop)

    def _disable(self):
        self.targets_loaded = False
        self.host._run_rest("软件失能", self.client.disable_motors, self._received, on_failure=self._failed)

    def _disconnect(self):
        if self.info:
            self._job("断开串联测试", self.client.clear_configuration)

    def _action(self, command, label, **data):
        revision = self.revision
        self._job(label, lambda: self.client.chain_action(command, revision, **data))

    def _job(self, label, fn):
        if self.busy or self.closed:
            return
        self.busy = True
        self.message.setText(label + "…")
        self._buttons()
        self.host._run_rest(
            label, fn, self._received, quiet=True, on_failure=self._failed, on_finished=self._finished
        )

    def _failed(self, exc):
        self.targets_loaded = False
        self.message.setText(str(exc)[:230] + "  请核对实际状态，写入操作不会自动重试。")

    def _received(self, reply):
        if self.closed:
            return
        snap = reply if "lease" in reply else reply.get("snapshot", {})
        if "lease" in snap:
            self.host._render_snapshot(snap)
        result = reply.get("result")
        if isinstance(result, dict) and "zeroed" in result:
            rows = result["zeroed"] + result.get("pending_reboot", [])
            self.message.setText(
                result.get("error")
                or "   ".join(
                    f"ID {row['motor_id']} · "
                    + (
                        "已回读接近零位"
                        if row.get("acknowledged")
                        else "待重新上电核验"
                        if row in result.get("pending_reboot", [])
                        else "未确认"
                    )
                    for row in rows
                )
            )
        else:
            self.message.setText(
                "扫描仅查询，不使能。按实物选型号，再接入需要操作的 ID。"
                if self.info.get("scan_only")
                else "RP 使用整条总线广播。断开后请返回扫描，重新核对实际接线。"
                if self.info.get("motor_type") == "RP"
                else "请以当前电机反馈为准。标零仅处理勾选 ID，参数维护请单选一台。"
                if self.info
                else "已断开串联测试。"
            )

    def _finished(self):
        self.busy = False
        self._buttons()

    def _healthy(self):
        return bool(
            self.info
            and not self.info["scan_only"]
            and time.monotonic() - self.measured_at < 0.6
            and all(
                i in self.online
                and self.online[i]["error_id"] == 0
                and self.online[i]["pos_deg"] is not None
                and abs(self.online[i]["pos_deg"]) <= 180.0
                for i in self.info["ids"]
            )
        )

    def _buttons(self, *_):
        active = bool(self.info)
        scan = active and self.info["scan_only"]
        group = active and not scan
        station = self.snapshot.get("station") or {}
        connected = station.get("motors_discovered") is True
        enabled = station.get("motors_enabled") is True
        pending = station.get("motor_protocols_pending") is True
        # Normal software disable fences movement until the next explicit enable.
        inhibited = (enabled and station.get("commands_inhibited") is True) or bool(
            station.get("control_stop_error")
        )
        disabled_pending = self.host._motor_disable_view(self.snapshot)["pending"]
        idle = not self.busy and not enabled and not disabled_pending
        free = not self.snapshot.get("configured") and not self.busy
        ready = (
            self._healthy()
            and connected
            and not pending
            and not inhibited
            and not disabled_pending
            and station.get("state") == "connected"
        )
        live_can = station.get("can_connected") is True
        for w in (self.interface, self.kind, self.transport, self.sim, self.timing):
            w.setEnabled(free)
        self.open.setEnabled(free or (scan and idle and not live_can))
        self.open.setText("连接 CAN" if scan and not live_can else "开始读取")
        self.reset.setEnabled(group and idle)
        self.close_bus.setEnabled(active and idle)
        self.read_group.setEnabled(
            group
            and idle
            and not connected
            and (self.info.get("motor_type") != "RP" or self.snapshot.get("backend") == "fake")
        )
        self.join.setEnabled(scan and idle and bool(self._selected()))
        self.all_online.setEnabled(active and idle and bool(self.online))
        lro = self.info.get("motor_type") == "LRO"
        self.zero.setText("依次标零" if lro or not group else "RP 标零与复核")
        self.zero.setEnabled(group and idle and ready and bool(self._selected()))
        self.params.setEnabled(
            group and idle and lro and not pending and connected and len(self._selected()) == 1
        )
        self.enable.setEnabled(group and idle and ready)
        self.load.setEnabled(group and enabled and ready and not self.busy)
        self.move.setEnabled(self.load.isEnabled() and self.targets_loaded)
        self.disable.setEnabled(group and (enabled or self.busy or connected or disabled_pending))
        self.stop.setEnabled(
            group and enabled and station.get("manual_control_active") is True and not self.busy
        )
        for i in IDS:
            self.models[i].setEnabled(not group and idle and (not scan or i in self.online))
            self.tune[i].setEnabled(self.models[i].isEnabled())
            self.angles[i].setEnabled(self.load.isEnabled() and self.targets_loaded and i in self.online)
            self.checks[i].setEnabled(idle and i in self.online)
        self.note.setText(
            "失能待核实，请核对实际反馈"
            if disabled_pending
            else "使能与转角作用于接入组，勾选仅用于标零和参数"
            if group and lro
            else "RP 按勾选 ID 标零，需重上电复核"
            if group
            else "只读扫描  ·  无应答可跳过"
        )
        self.state.setText(
            ("模拟  ·  " if self.snapshot.get("backend") == "fake" else "")
            + (
                "扫描中"
                if scan and live_can
                else "等待连接"
                if scan
                else "使能指令已发 · 核对反馈"
                if group and enabled
                else "已接入"
                if group
                else "请先结束原模块并清除配置"
                if self.snapshot.get("configured")
                else "未接入"
            )
        )

    def _paint(self, rows):
        self.online = {r["motor_id"]: r for r in rows if r.get("online")}
        self.online_count.setText(f"在线  {len(self.online)} / 7")
        for i in IDS:
            r = self.online.get(i, {})
            if not r:
                self.checks[i].setChecked(False)
            active = i in self.info.get("ids", [])
            status = "故障" if r.get("error_id") else "在线" if r else "未响应" if active else "—"
            fields = (
                status,
                show_value(r.get("pos_deg")),
                show_value(r.get("speed_deg_s")),
                show_value(r.get("temperature_c")),
                str(r["error_id"]) if r.get("error_id") is not None else "—",
                {True: "是", False: "否", None: "—"}.get(r.get("drive_enabled"), "—"),
            )
            for col, value in zip((2, 4, 5, 6, 7, 8), fields, strict=True):
                item = self.table.item(i - 1, col)
                if item.text() != value:
                    item.setText(value)
            item = self.table.item(i - 1, 2)
            item.setForeground(QColor("#bd3542" if r.get("error_id") else "#087c56" if r else "#75869c"))
            item.setToolTip(r.get("detail", ""))
        if not self._healthy():
            self.targets_loaded = False
        self._buttons()

    def _tick(self):
        if self.closed or not self.info:
            return
        if time.monotonic() - self.measured_at > 0.6 and self.online:
            self._paint([])
        if (
            not self.info["scan_only"]
            or self.busy
            or self.polling
            or not (self.snapshot.get("station") or {}).get("can_connected")
        ):
            return
        revision = self.revision
        self.polling = True

        def success(reply):
            if revision == self.revision and not self.closed and not self.busy and self.isVisible():
                self.measured_at = time.monotonic()
                self._paint(reply["result"])

        def failed(exc):
            if self.revision == revision and not self.closed:
                self._paint([])
                self.message.setText(f"扫描暂停 · {str(exc)[:160]}")

        self.host._run_rest(
            "读取 1～7 号电机",
            lambda: self.client.chain_action("scan", revision),
            success,
            quiet=True,
            on_failure=failed,
            on_finished=lambda: setattr(self, "polling", False),
        )

    def update_snapshot(self, snap):
        if self.closed:
            return
        self.snapshot = snap
        info = snap.get("chain") or {}
        rev = snap.get("config_revision") if info else None
        if rev != self.revision:
            self.revision = rev
            self.info = info
            self.last_frame = None
            self.measured_at = 0.0
            self.targets_loaded = False
            self._paint([])
        if not self.isVisible():
            return
        if not info or info["scan_only"]:
            self._buttons()
            return
        rows = []
        motors = snap.get("motors") or []
        positions = snap.get("joint_positions_rad") or []
        signs = info.get("directions") or []
        if len(motors) != len(signs) or [m.get("motor_id") for m in motors] != info["ids"]:
            self._paint([])
            return
        for index, m in enumerate(motors):
            fresh = (
                not snap.get("feedback_read_error")
                and feedback_age_s(m, snap.get("timestamp_s"), 0) < 0.2
                and finite_number(m.get("position_rad")) is not None
            )
            if fresh:
                speed = finite_number(m.get("speed_rad_s"))
                # Use signed coordinates for both the displayed angle and manual_move.
                position = finite_number(positions[index]) if len(positions) == len(motors) else None
                rows.append(
                    {
                        "online": True,
                        "motor_id": m["motor_id"],
                        "pos_deg": None if position is None else math.degrees(position),
                        "speed_deg_s": None if speed is None else math.degrees(speed) * signs[index],
                        "temperature_c": m.get("temperature_c"),
                        "error_id": m.get("error_id"),
                        "drive_enabled": m.get("drive_enabled"),
                    }
                )
        frame = tuple((m.get("motor_id"), m.get("timestamp_s")) for m in snap.get("motors", []))
        if frame != self.last_frame:
            self.last_frame = frame
            self.measured_at = time.monotonic()
        if not (snap.get("station") or {}).get("motors_enabled"):
            self.targets_loaded = False
        self._paint(rows if time.monotonic() - self.measured_at < 0.6 else [])
